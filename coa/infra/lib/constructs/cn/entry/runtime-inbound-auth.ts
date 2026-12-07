// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Inbound authentication of an AgentCore runtime, as one value.
 *
 * Three settings of a runtime have to agree: who AgentCore authenticates (the
 * authorizer), which request header it hands to the container (the allow-list),
 * and what the code in the container expects (its environment). Applied
 * separately they can disagree, and the dangerous disagreement is silent: an IAM
 * authorizer in front of code that still expects AgentCore to have verified a
 * user lets a caller name any user in the request body. So the three are
 * produced together here, and {@link assertRuntimeInboundAuthConsistent}
 * checks a synthesized template for the same agreement.
 *
 * A runtime takes IAM inbound authentication: its callers sign the call and
 * forward the user's token in a custom header, which the runtime verifies
 * itself. This is the only supported way to wire a runtime's inbound
 * authentication (docs/cn/interfaces/entry.md §8).
 */

import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import {
  AGENTCORE_INBOUND_AUTH_ENV,
  FORWARDED_USER_TOKEN_HEADER,
} from "./entry-contract";
import { OIDC_INTERNAL_JWKS_DOMAINS_ENV, assertJwksUri } from "../idp";

/** Partition in which a runtime must carry `AWS_REGION`: its code derives the partition from it (`coa_common.agentcore_inbound`). */
const PARTITION_REQUIRING_REGION = "aws-cn";

/** Set on a service runtime only (packages/mcp-server, `coa_mcp.service_mode`). */
const SERVICE_PRINCIPAL_ENV = "MCP_SERVICE_PRINCIPAL";

/** What a runtime needs to know about the identity provider. */
export interface RuntimeInboundAuthProps {
  /**
   * The runtime's own environment variables. They are returned merged with the
   * ones this helper owns, so that spreading the result into
   * `new Runtime(...)` cannot leave the helper's variables out. Setting
   * `AGENTCORE_INBOUND_AUTH` here is an error.
   */
  readonly environmentVariables?: Record<string, string>;
  /** Public issuer, without a trailing slash; compared with the token's `iss` as a string. */
  readonly issuerUrl: string;
  /**
   * Client ids accepted in the token's `aud`: the audience the runtime's own
   * verifier requires (`JWT_CLIENT_ID`).
   */
  readonly allowedAudience: string[];
  /**
   * JWKS URL of the identity provider inside the VPC (`oidcSettings.jwksUri`, the
   * JWKS-only listener). Required (synth fails without it): the runtime verifies
   * tokens itself and must not depend on the public entry to fetch keys.
   */
  readonly jwksUri?: string;
  /**
   * Domain under which the runtime's verifier accepts a plain-`http` `jwksUri`
   * (`idp.internalJwksDomain`; `coa_common.auth` reads it from
   * `COA_OIDC_INTERNAL_JWKS_DOMAINS`, see idp.md §6). Required when `jwksUri`
   * is an `http://` URL on a host name.
   */
  readonly internalJwksDomain?: string;
}

/**
 * The three settings. Spread the whole value LAST into
 * `new bedrockagentcore.Runtime(...)`, having passed the runtime's own variables
 * in through `props.environmentVariables`:
 *
 *     new Runtime(this, "Serve", { ...other, ...agentCoreRuntimeInboundAuth({ ...idp, environmentVariables }) })
 *
 * Writing `{ ...auth, environmentVariables: {...} }` instead would drop the
 * mode; {@link assertRuntimeInboundAuthConsistent} and the runtime itself both
 * refuse that result.
 */
export interface RuntimeInboundAuth {
  readonly authorizerConfiguration: bedrockagentcore.RuntimeAuthorizerConfiguration;
  readonly requestHeaderConfiguration: {
    readonly allowlistedHeaders: string[];
  };
  /**
   * `props.environmentVariables` plus, last, the variables this helper owns:
   * the mode and the verifier's issuer, audience and JWKS URL.
   */
  readonly environmentVariables: Record<string, string>;
}

/**
 * Authorizer, header allow-list and environment for one runtime: the IAM
 * authorizer, the allow-list with only the forwarded-token header (AgentCore
 * accepts `Authorization` on the list only together with a JWT authorizer),
 * and the environment that makes the runtime verify that token.
 */
export function agentCoreRuntimeInboundAuth(
  props: RuntimeInboundAuthProps,
): RuntimeInboundAuth {
  if (
    props.allowedAudience.length === 0 ||
    props.allowedAudience.some(
      (id) => typeof id !== "string" || !id.trim() || id.includes(","),
    )
  ) {
    throw new Error(
      "agentCoreRuntimeInboundAuth: allowedAudience needs at least one client id, none blank or containing a comma",
    );
  }
  const own = props.environmentVariables ?? {};
  if (AGENTCORE_INBOUND_AUTH_ENV in own) {
    throw new Error(
      `agentCoreRuntimeInboundAuth: ${AGENTCORE_INBOUND_AUTH_ENV} is set by this helper, not by the caller`,
    );
  }
  if (!props.issuerUrl) {
    throw new Error("agentCoreRuntimeInboundAuth: issuerUrl is required");
  }
  if (!props.jwksUri) {
    throw new Error(
      "agentCoreRuntimeInboundAuth: jwksUri is required with IAM inbound " +
        "(the runtime verifies the forwarded token itself; pass oidcSettings.jwksUri)",
    );
  }
  // The identity provider node's own synth-time rule (same as the run-time one in coa_common.auth): plain http
  // only to an internal host. A mistake fails the synth instead of every request.
  assertJwksUri(props.jwksUri, props.internalJwksDomain);
  return {
    authorizerConfiguration:
      bedrockagentcore.RuntimeAuthorizerConfiguration.usingIAM(),
    requestHeaderConfiguration: {
      allowlistedHeaders: [FORWARDED_USER_TOKEN_HEADER],
    },
    environmentVariables: {
      ...own,
      [AGENTCORE_INBOUND_AUTH_ENV]: "iam",
      JWT_ISSUER_URL: props.issuerUrl,
      JWT_CLIENT_ID: props.allowedAudience.join(","),
      JWT_JWKS_URI: props.jwksUri,
      ...(props.internalJwksDomain
        ? { [OIDC_INTERNAL_JWKS_DOMAINS_ENV]: props.internalJwksDomain }
        : {}),
    },
  };
}

/** A synthesized template: `Template.fromStack(stack).toJSON()` or the `Template` itself. */
type TemplateLike =
  | { toJSON(): Record<string, unknown> }
  | Record<string, unknown>;

interface RuntimeResource {
  Type?: string;
  Properties?: {
    AuthorizerConfiguration?: { CustomJWTAuthorizer?: unknown };
    RequestHeaderConfiguration?: { RequestHeaderAllowlist?: unknown };
    EnvironmentVariables?: Record<string, unknown>;
  };
}

/** A deploy-time value (an intrinsic) counts as set; a string must have content. */
const isSet = (value: unknown): boolean =>
  typeof value === "string"
    ? value.trim() !== ""
    : value !== undefined && value !== null;

/** What a service runtime needs to verify a user's token from the request's `_meta` (coa_mcp.end_user). */
const SERVICE_USER_VERIFIER_VARIABLES = [
  "MCP_SERVICE_USER_ISSUER",
  "MCP_SERVICE_USER_JWKS_URI",
  "MCP_SERVICE_USER_USERINFO_URL",
  "MCP_SERVICE_USER_AUDIENCE",
  "MCP_SERVICE_USER_AUTHORIZED_PARTIES",
];

/** `JWT_CLIENT_ID` as the runtimes read it: comma-separated, trimmed, blanks dropped; at least one must remain. */
const namesAnAudience = (value: unknown): boolean =>
  typeof value === "string"
    ? value.split(",").some((part) => part.trim() !== "")
    : isSet(value);

/**
 * Check every AgentCore runtime of a synthesized template for consistent inbound
 * authentication, and throw with one line per problem:
 *
 * - every runtime has the IAM authorizer (no `CustomJWTAuthorizer`);
 * - its allow-list is exactly the forwarded-token header, and its environment
 *   has `AGENTCORE_INBOUND_AUTH=iam` with `JWT_ISSUER_URL`, `JWT_CLIENT_ID` and
 *   `JWT_JWKS_URI` set;
 * - in `aws-cn` every runtime sets `AWS_REGION`: the runtime code derives its
 *   partition from it;
 * - a service runtime (`MCP_SERVICE_PRINCIPAL` set): IAM authorizer, NO header
 *   allow-list, `AGENTCORE_INBOUND_AUTH=iam`, none of the `JWT_*` variables, and
 *   all five `MCP_SERVICE_USER_*` variables: it verifies a user's token from the
 *   request body itself, for one audience of its own.
 *
 * `options.partition` is the deployment's partition (`switches.partition`).
 *
 * Returns the number of runtimes checked; a template without any runtime is an
 * error unless `allowNone` is set, so a test cannot pass by looking at the
 * wrong stack.
 *
 * For jest:
 * `assertRuntimeInboundAuthConsistent(Template.fromStack(stack), { partition: "aws-cn" })`.
 */
export function assertRuntimeInboundAuthConsistent(
  template: TemplateLike,
  options: {
    partition: string;
    allowNone?: boolean;
  },
): number {
  const json = (
    typeof (template as { toJSON?: unknown }).toJSON === "function"
      ? (template as { toJSON(): Record<string, unknown> }).toJSON()
      : template
  ) as { Resources?: Record<string, RuntimeResource> };
  const runtimes = Object.entries(json.Resources ?? {}).filter(
    ([, resource]) => resource.Type === "AWS::BedrockAgentCore::Runtime",
  );
  const problems: string[] = [];
  if (runtimes.length === 0 && !options.allowNone) {
    problems.push("the template contains no AWS::BedrockAgentCore::Runtime");
  }
  for (const [id, resource] of runtimes) {
    const properties = resource.Properties ?? {};
    const authorizer = properties.AuthorizerConfiguration?.CustomJWTAuthorizer
      ? "JWT"
      : "IAM";
    const allowlist =
      properties.RequestHeaderConfiguration?.RequestHeaderAllowlist;
    const environment = properties.EnvironmentVariables ?? {};
    const mode = environment[AGENTCORE_INBOUND_AUTH_ENV];
    const expectedAllowlist = [FORWARDED_USER_TOKEN_HEADER];
    const say = (text: string) =>
      problems.push(`${id} (${authorizer} authorizer): ${text}`);

    if (isSet(environment[SERVICE_PRINCIPAL_ENV])) {
      // A service runtime (docs/cn/interfaces/mcp-service-identity.md): who may
      // call it is configuration, so no header may reach it. The one token it
      // verifies is a user's, from the request body, against settings of its
      // own (the same document, section 3a). Its own rules
      // replace the ones below.
      if (authorizer !== "IAM") {
        say("a service runtime must use the IAM authorizer");
      }
      if (allowlist !== undefined) {
        say(
          `a service runtime must have no header allow-list, found ${JSON.stringify(allowlist)}`,
        );
      }
      if (mode !== "iam") {
        say(
          `${AGENTCORE_INBOUND_AUTH_ENV} must be "iam" on a service runtime, found ${JSON.stringify(mode)}`,
        );
      }
      for (const name of ["JWT_ISSUER_URL", "JWT_CLIENT_ID", "JWT_JWKS_URI"]) {
        if (isSet(environment[name]))
          say(
            `${name} must not be set on a service runtime (no forwarded-token header reaches it; its verifier reads MCP_SERVICE_USER_*)`,
          );
      }
      for (const name of SERVICE_USER_VERIFIER_VARIABLES) {
        if (!isSet(environment[name]))
          say(
            `${name} must be set on a service runtime (it verifies the user's token in the request itself)`,
          );
      }
      if (!isSet(environment.AWS_REGION)) {
        say(
          "AWS_REGION must be set (the runtime derives its partition from it)",
        );
      }
      continue;
    }

    if (authorizer !== "IAM") {
      say(
        "the runtime must use the IAM authorizer (its callers sign the call and forward the user's token)",
      );
    }
    if (
      options.partition === PARTITION_REQUIRING_REGION &&
      !isSet(environment.AWS_REGION)
    ) {
      // The runtime code decides its partition from AWS_REGION; without it the two run-time checks that depend
      // on the partition do not apply.
      say(
        `AWS_REGION must be set in ${PARTITION_REQUIRING_REGION} (the runtime derives its partition from it)`,
      );
    }
    if (JSON.stringify(allowlist) !== JSON.stringify(expectedAllowlist)) {
      say(
        `header allow-list must be exactly ${JSON.stringify(expectedAllowlist)}, found ${JSON.stringify(allowlist)}`,
      );
    }
    if (mode !== "iam") {
      say(
        `${AGENTCORE_INBOUND_AUTH_ENV} must be "iam", found ${JSON.stringify(mode)} — ` +
          "the runtime would take the caller's identity from the request body",
      );
    }
    for (const name of ["JWT_ISSUER_URL", "JWT_CLIENT_ID", "JWT_JWKS_URI"]) {
      if (!isSet(environment[name]))
        say(
          `${name} must be set (the runtime verifies the forwarded token itself)`,
        );
    }
    if (
      isSet(environment.JWT_CLIENT_ID) &&
      !namesAnAudience(environment.JWT_CLIENT_ID)
    ) {
      say(
        "JWT_CLIENT_ID must name at least one audience (the runtime refuses every token otherwise)",
      );
    }
  }
  if (!options.partition) {
    problems.push("options.partition is required (pass switches.partition)");
  }
  if (problems.length > 0) {
    throw new Error(
      `Inconsistent AgentCore inbound authentication:\n- ${problems.join("\n- ")}`,
    );
  }
  return runtimes.length;
}
