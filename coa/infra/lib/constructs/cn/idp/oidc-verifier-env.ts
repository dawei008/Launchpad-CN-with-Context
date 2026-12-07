// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { Token } from "aws-cdk-lib";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";

/**
 * Environment for server-side token verifiers when the identity provider sits
 * behind a private CA and/or has an explicit JWKS URI.
 *
 * `coa_common.auth.resolve_oidc_ca_bundle()` reads `COA_OIDC_CA_BUNDLE_PEM`;
 * the API authorizer reads `JWKS_URI`; the MCP server reads `JWT_JWKS_URI`.
 * In v0.3.11 `oidcSettings.jwksUri` is written to SSM `/jwks-uri` and nothing
 * reads it; these helpers are how it reaches the verifiers.
 *
 * Each function returns `{}` when nothing is configured, so spreading the
 * result into an existing environment leaves a commercial deployment unchanged.
 */

/** Environment variable holding the CA certificate(s) as PEM text. */
export const OIDC_CA_BUNDLE_PEM_ENV = "COA_OIDC_CA_BUNDLE_PEM";

/**
 * Environment variable listing DNS suffixes under which a plain-HTTP JWKS URI
 * is acceptable (the deployment's private service-discovery namespace).
 */
export const OIDC_INTERNAL_JWKS_DOMAINS_ENV = "COA_OIDC_INTERNAL_JWKS_DOMAINS";

/** Inputs shared by every verifier. */
export interface OidcVerifierTrust {
  /** `oidcSettings.jwksUri`; verifiers skip discovery when it is set. */
  readonly jwksUri?: string;
  /**
   * Private DNS namespace the JWKS host lives under (e.g. `coa.local`). Required
   * for an `http://` `jwksUri` whose host is a name: the verifier refuses plain
   * HTTP to any host that is neither a private address nor under this suffix.
   */
  readonly internalJwksDomain?: string;
  /** CA certificate (PEM) that signed the identity provider's certificate. */
  readonly caCertificatePem?: string;
}

const PRIVATE_IPV4 =
  /^(10\.|127\.|169\.254\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)\d+\.\d+(\.\d+)?$/;

/**
 * Same rule as `coa_common.auth.validate_jwks_uri`, applied at synth time so a
 * mistake fails the synth instead of every request: `https://` always; `http://`
 * only to `localhost`, a private IPv4 literal, or a name under `internalJwksDomain`.
 * Deploy-time values cannot be inspected and are left to the runtime check.
 */
export function assertJwksUri(
  jwksUri: string,
  internalJwksDomain?: string,
): void {
  if (Token.isUnresolved(jwksUri)) return;
  let url: URL;
  try {
    url = new URL(jwksUri);
  } catch {
    throw new Error(`jwksUri is not a URL: "${jwksUri}"`);
  }
  if (url.protocol === "https:" && url.hostname) return;
  if (url.protocol !== "http:" || !url.hostname) {
    throw new Error(
      `jwksUri must be https (or http to an internal host): "${jwksUri}"`,
    );
  }
  const host = url.hostname.toLowerCase().replace(/\.$/, "");
  if (host === "localhost" || PRIVATE_IPV4.test(host)) return;
  const suffix = (internalJwksDomain ?? "")
    .toLowerCase()
    .replace(/^\.|\.$/g, "");
  if (suffix && (host === suffix || host.endsWith(`.${suffix}`))) return;
  throw new Error(
    `jwksUri uses plain http to "${host}", which is neither a private address nor under internalJwksDomain ("${suffix}"); use https`,
  );
}

function jwksEnvironment(
  trust: OidcVerifierTrust,
  variable: string,
): Record<string, string> {
  if (!trust.jwksUri) return {};
  assertJwksUri(trust.jwksUri, trust.internalJwksDomain);
  return {
    [variable]: trust.jwksUri,
    ...(trust.internalJwksDomain
      ? { [OIDC_INTERNAL_JWKS_DOMAINS_ENV]: trust.internalJwksDomain }
      : {}),
  };
}

function caEnvironment(trust: OidcVerifierTrust): Record<string, string> {
  return trust.caCertificatePem
    ? { [OIDC_CA_BUNDLE_PEM_ENV]: trust.caCertificatePem }
    : {};
}

/** Variables for the API Gateway authorizer Lambda (packages/control-plane). */
export function apiAuthorizerOidcEnvironment(
  trust: OidcVerifierTrust,
): Record<string, string> {
  return {
    ...jwksEnvironment(trust, "JWKS_URI"),
    ...caEnvironment(trust),
  };
}

/** Variables for the MCP server container (packages/mcp-server). */
export function mcpServerOidcEnvironment(
  trust: OidcVerifierTrust,
): Record<string, string> {
  return {
    ...jwksEnvironment(trust, "JWT_JWKS_URI"),
    ...caEnvironment(trust),
  };
}

/**
 * Where a service runtime of the MCP endpoint fetches the issuer's keys to verify
 * a user's token from the request's `_meta` (packages/mcp-server, `coa_mcp.end_user`).
 */
export function mcpServiceUserOidcEnvironment(
  trust: OidcVerifierTrust,
): Record<string, string> {
  return jwksEnvironment(trust, "MCP_SERVICE_USER_JWKS_URI");
}

/** Variables for any other verifier that only needs the CA (serve runtime, entry service). */
export function oidcCaEnvironment(
  trust: OidcVerifierTrust,
): Record<string, string> {
  return caEnvironment(trust);
}

/**
 * The CA certificate as a deploy-time value read from an SSM parameter.
 *
 * CloudFormation resolves the parameter when the consuming stack deploys, so
 * the parameter must exist before that stack is deployed (it is written by the
 * first deployment phase). A rotated CA takes effect on the next deployment of
 * each consuming stack.
 */
export function caCertificatePemFromSsm(
  scope: Construct,
  parameterName: string,
): string {
  return ssm.StringParameter.valueForStringParameter(scope, parameterName);
}
