// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { Token } from "aws-cdk-lib";

/**
 * Fixed values of the self-hosted identity provider and the configuration
 * derived from them. Pure functions: usable at synth time, in scripts and in
 * tests. The contract is docs/cn/interfaces/idp.md.
 *
 * This directory is the one place of the infrastructure code that knows the
 * identity provider is Keycloak: its realm, its paths, its ports. Everything
 * outside it takes an issuer, addresses and names as values, which is what an
 * OpenID Connect provider that is not deployed with the product
 * (`identity_provider=external`, docs/cn/interfaces/external-idp.md) gives
 * instead. `test/constructs/cn/idp/provider-boundary.test.ts` keeps it so.
 */

/** Path prefix the entry service forwards to the identity provider, unchanged. */
export const IDP_PATH_PREFIX = "/idp";
/**
 * Name of the realm. The realm belongs to the environment, not to one product:
 * every application of the environment signs its users in through it. The name
 * is fixed, not a setting: it is part of the issuer, and a second name on a
 * deployed environment would be a second, empty set of accounts beside the
 * first. The initializer (`idp/init/idp_init.py` `REALM`), the entry
 * (`coa_entry.routing.IDP_REALM`) and the JWKS listener's template hold the
 * same literal; `entry/tests/test_idp_contract.py` keeps them equal.
 */
export const IDP_REALM = "platform";
/**
 * The one public client of the realm: the MCP command-line proxy's
 * (`DEFAULT_CLIENT_ID` in `idp/init/idp_init.py`). Its code goes to a loopback
 * address on the person's own machine; no page of any origin signs in through
 * it. Its ID token is accepted by the MCP endpoint (and the serve runtime
 * behind it) and refused for the API, the question service and downloads.
 */
export const IDP_MCP_CLIENT_ID = "coa-mcp-cli";
/**
 * Audience of the access token the Launchpad console's back end puts on the
 * requests of COA's pages that its host forwards to the entry
 * (`CONSOLE_AUDIENCE` in `idp/init/idp_init.py`; the console's client gets it
 * only by asking for the scope of that name). The entry accepts it for the API,
 * the question service and downloads; the API's authorizer and the serve
 * runtime verify it again. No browser holds such a token
 * (docs/cn/interfaces/entry.md).
 */
export const IDP_CONSOLE_AUDIENCE = "coa-console";
/** Name of the ID-token claim that carries group names (a JSON array). */
export const IDP_GROUP_CLAIM = "groups";
/** Group the first administrator belongs to. */
export const IDP_ADMIN_GROUP = "Admin";
/** Role the administrators' group is mapped to. */
export const IDP_ADMIN_ROLE = "platform-admin";
/**
 * Client of the Launchpad console in the same realm: a confidential client whose
 * back end exchanges the code. The initializer creates it.
 */
export const LAUNCHPAD_CLIENT_ID = "launchpad-web";
/**
 * `aud` of the access token that client's users are handed on to COA with
 * (`DELEGATED_AUDIENCE` in `idp/init/idp_init.py`; a test keeps the two equal).
 * Accepted by a service runtime of the MCP endpoint and by the serve runtime
 * behind it, and by no other verifier
 * (docs/cn/interfaces/mcp-service-identity.md section 3a).
 */
export const DELEGATED_AUDIENCE = "coa-mcp-delegated";
/** Path of the Launchpad back end's OIDC callback, under its origin. */
export const LAUNCHPAD_OIDC_CALLBACK_PATH = "/api/auth/oidc/callback";

/** `oidcSettings` as `/{prefix}/config` expects it. */
export interface SelfHostedOidcSettings {
  readonly issuerUrl: string;
  /** The audience of a user's token on the API and the question service: {@link IDP_CONSOLE_AUDIENCE}. */
  readonly clientId: string;
  /** The MCP proxy's client: {@link IDP_MCP_CLIENT_ID}. */
  readonly mcpClientId: string;
  readonly groupClaim: string;
  readonly jwksUri?: string;
}

/** One `claimsMappings` entry. */
export interface SelfHostedClaimsMapping {
  readonly groupValue: string;
  readonly mappedRoles: string[];
}

function assertOrigin(origin: string, name = "entryOrigin"): void {
  // A deploy-time value cannot be inspected at synth time.
  if (Token.isUnresolved(origin)) return;
  if (!/^https:\/\/[^/]+$/.test(origin)) {
    throw new Error(
      `${name} must be "https://host[:port]" without a path or trailing slash, got "${origin}"`,
    );
  }
}

/**
 * The one redirect URI of the Launchpad client:
 * `<Launchpad origin>/api/auth/oidc/callback`.
 */
export function launchpadRedirectUri(launchpadOrigin: string): string {
  assertOrigin(launchpadOrigin, "launchpadOrigin");
  return `${launchpadOrigin}${LAUNCHPAD_OIDC_CALLBACK_PATH}`;
}

/**
 * Address and port of the Launchpad console, from its origin. The identity
 * provider calls the console there (back-channel logout), and its security
 * group names exactly that address, so the origin must be known at synth and
 * its host must be an IPv4 address.
 */
export function launchpadEndpoint(launchpadOrigin: string): {
  ipAddress: string;
  port: number;
} {
  const match = Token.isUnresolved(launchpadOrigin)
    ? null
    : /^https:\/\/(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3}):([1-9]\d{0,4})$/.exec(
        launchpadOrigin,
      );
  const port = match ? Number(match[5]) : 0;
  if (
    !match ||
    match.slice(1, 5).some((octet) => Number(octet) > 255) ||
    port > 65535
  ) {
    throw new Error(
      'launchpadOrigin must be "https://<IPv4 address>:<port>", known at synth: the identity provider\'s ' +
        `security group admits its back-channel logout call to that address only. Got "${launchpadOrigin}"`,
    );
  }
  return { ipAddress: match.slice(1, 5).map(Number).join("."), port };
}

/**
 * Login name and e-mail of the first administrator, as the deployment gives
 * them: a login name that is not an e-mail address (`admin`), an e-mail, or
 * both. The initializer applies the same rules (idp/init/idp_init.py,
 * `first_administrator`); checking them here stops a wrong value at synth
 * instead of failing the stack's custom resource minutes into a deployment.
 *
 * With a login name alone the initializer gives the account the address
 * `<login name>@<realm>.invalid`; with an e-mail alone the e-mail is the login
 * name too.
 */
export function firstAdministrator(
  username: string | undefined,
  email: string | undefined,
): { username?: string; email?: string } {
  const login = (username ?? "").trim().toLowerCase();
  const address = (email ?? "").trim().toLowerCase();
  if (!login && !address) {
    throw new Error(
      "The first administrator needs a login name (idp_admin_username, SCL_IDP_ADMIN_USERNAME) " +
        "or an e-mail address (idp_admin_email, SCL_IDP_ADMIN_EMAIL)",
    );
  }
  const isEmail = (value: string) => /^[^@\s]+@[^@\s]+$/.test(value);
  if (address && !isEmail(address)) {
    throw new Error(
      `idp_admin_email (SCL_IDP_ADMIN_EMAIL) must be an e-mail address, got "${email}". ` +
        "A login name that is not an e-mail address goes into idp_admin_username (SCL_IDP_ADMIN_USERNAME); " +
        "the e-mail is then optional.",
    );
  }
  if (login && !isEmail(login) && !/^[a-z0-9][a-z0-9._-]{2,31}$/.test(login)) {
    throw new Error(
      "idp_admin_username (SCL_IDP_ADMIN_USERNAME) must be 3 to 32 characters: a letter or a digit, then " +
        `letters, digits, ".", "_" or "-" (or an e-mail address), got "${username}"`,
    );
  }
  return {
    ...(login && { username: login }),
    ...(address && { email: address }),
  };
}

/** Public base URL of the identity provider: `<origin>/idp`. */
export function idpPublicBaseUrl(entryOrigin: string): string {
  assertOrigin(entryOrigin);
  return `${entryOrigin}${IDP_PATH_PREFIX}`;
}

/** The issuer: `<origin>/idp/realms/platform`, no trailing slash. */
export function idpIssuerUrl(entryOrigin: string): string {
  return `${idpPublicBaseUrl(entryOrigin)}/realms/${IDP_REALM}`;
}

/** Discovery document URL. */
export function idpDiscoveryUrl(entryOrigin: string): string {
  return `${idpIssuerUrl(entryOrigin)}/.well-known/openid-configuration`;
}

/** JWKS URL as published in the discovery document. */
export function idpJwksUrl(entryOrigin: string): string {
  return `${idpIssuerUrl(entryOrigin)}/protocol/openid-connect/certs`;
}

/**
 * JWKS URL inside the VPC, on the identity provider's JWKS-only listener
 * (`jwksOrigin` is `http://idp.<namespace>:8081`). This is the value for
 * `oidcSettings.jwksUri`: verifiers in private subnets fetch the keys directly,
 * without going out through NAT to the public entry and without the entry's CA,
 * and that listener serves nothing but this document.
 * The token's `iss` is still compared with the public issuer.
 */
export function idpInternalJwksUrl(jwksOrigin: string): string {
  return `${jwksOrigin}${IDP_PATH_PREFIX}/realms/${IDP_REALM}/protocol/openid-connect/certs`;
}

/**
 * `userinfo` endpoint of the bundled provider at its public address, from its
 * issuer: where a verifier outside the entry asks whether a user's token is
 * still good.
 */
export function idpUserinfoUrl(issuerUrl: string): string {
  return `${issuerUrl}/protocol/openid-connect/userinfo`;
}

/**
 * The same endpoint inside the VPC, on Keycloak's own port (`internalOrigin`
 * is `http://idp.<namespace>:8080`): where the entry asks. The entry says which
 * public origin it stands for in the forwarding headers, as on every request
 * it forwards there.
 */
export function idpInternalUserinfoUrl(internalOrigin: string): string {
  return `${internalOrigin}${IDP_PATH_PREFIX}/realms/${IDP_REALM}/protocol/openid-connect/userinfo`;
}

/**
 * `oidcSettings` for SSM `/{prefix}/config`.
 *
 * `groupClaim` is always set: the authentication stack refuses a config
 * without one.
 * `jwksUri` is only included when given; verifiers then skip discovery.
 */
export function selfHostedOidcSettings(
  entryOrigin: string,
  options: { jwksUri?: string } = {},
): SelfHostedOidcSettings {
  return {
    issuerUrl: idpIssuerUrl(entryOrigin),
    clientId: IDP_CONSOLE_AUDIENCE,
    mcpClientId: IDP_MCP_CLIENT_ID,
    groupClaim: IDP_GROUP_CLAIM,
    ...(options.jwksUri ? { jwksUri: options.jwksUri } : {}),
  };
}

/** `claimsMappings` for SSM `/{prefix}/config`: the admin group becomes `platform-admin`. */
export function selfHostedClaimsMappings(
  adminGroup: string = IDP_ADMIN_GROUP,
): SelfHostedClaimsMapping[] {
  return [{ groupValue: adminGroup, mappedRoles: [IDP_ADMIN_ROLE] }];
}
