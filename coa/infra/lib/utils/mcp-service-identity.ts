// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Service identities of the MCP endpoint (docs/cn/interfaces/mcp-service-identity.md).
 *
 * A service identity is an unattended caller: one IAM role (a gateway's) that may
 * invoke one extra MCP runtime, which acts for one configured principal in
 * the namespaces it is pinned to. None is configured by default, and then no
 * stack contains anything of this: no runtime, no table, no seed role, no
 * extra audience.
 *
 * Configuration is the context key `mcp_service_identities`: a JSON array (in
 * `cdk.json`, or as a string with `-c`), one object per identity:
 *
 * ```json
 * [{
 *   "name": "launchpad",
 *   "principal": "<sub returned by the add-service-identity action>",
 *   "callerRoleArn": "arn:<partition>:iam::<ACCOUNT_ID>:role/<gateway role>"
 * }]
 * ```
 *
 * Optional per identity: `callsPerMinute`, `callsPerDay`, `maxResults`,
 * `defaultMaxResults` (not above `maxResults`),
 * `maxTimeoutMs`, `maxConcurrentCalls`, `cmSessions`, `idleSessionTimeoutSeconds`,
 * `maxLifetimeSeconds`, `dailyCallsAlarmThreshold` (positive integers),
 * `defaultIncludeProperties` (true or false) and `allowedModes` (strings). Anything
 * else is refused: a misspelt limit must not silently leave the default in place.
 *
 * WHICH NAMESPACES a service runtime serves (its pin) is not configuration of
 * the deployment: an operator sets it afterwards, in the identity's control
 * item, with the initializer's `set-service-identity-namespaces` action, and
 * may change it without a deployment. The runtime reads it at every tool call
 * and refuses every call while there is none.
 *
 * WHO MAY INVOKE a service runtime is not in any template: the CloudFormation
 * type for AgentCore resource policies does not exist in `aws-cn`,
 * so the policy is put and verified by
 * `scripts/cn_service_runtime_policy.py`. Until that has run and an operator has
 * enabled the identity, the runtime refuses every tool call.
 */

import { IConstruct } from "constructs";
import { prefixed, resolveContext } from "../context";
import { DeploymentSwitches } from "./deployment-switches";

export const MCP_SERVICE_IDENTITIES_KEY = "mcp_service_identities";

/** `aud` of a service identity's token. Accepted by the serve runtime only. */
export const MCP_SERVICE_AUDIENCE = "coa-mcp-service";

/** Read-only role a namespace owner grants to people (seeded only with a service identity). */
export const MCP_SERVICE_READER_ROLE = "mcp-service-reader";

/** Table name (before the deployment prefix) of the call counters and the disabled flag. */
export const MCP_SERVICE_RATE_TABLE = "mcp-service-calls";

/** Name prefix of the Secrets Manager secrets holding service identities' client credentials. */
export function mcpServiceSecretPrefix(scope: IConstruct): string {
  return `${prefixed(scope.node, "idp")}/service/`;
}

/** Full name of the table holding the call counters and the disabled flag. */
export function mcpServiceRateTableName(scope: IConstruct): string {
  return prefixed(scope.node, MCP_SERVICE_RATE_TABLE);
}

export interface McpServiceIdentity {
  /** Short name: part of the runtime's name and of the credentials secret's name. */
  readonly name: string;
  /** `sub` of the identity's Keycloak service account. */
  readonly principal: string;
  /** The one IAM role that may invoke the runtime. */
  readonly callerRoleArn: string;
  /** Optional limits, as `MCP_SERVICE_*` variables. Absent: the server's defaults. */
  readonly limits: Record<string, string>;
  /** Seconds after which an idle session (microVM) of the runtime is ended. */
  readonly idleSessionTimeoutSeconds: number;
  /** Seconds after which a session is ended whatever it is doing. */
  readonly maxLifetimeSeconds: number;
  /** Tool calls in a day that raise the identity's volume alarm. */
  readonly dailyCallsAlarmThreshold: number;
  /**
   * The key a user's access token is encrypted under before it reaches the
   * runtime (`coa_mcp.sealed_token`): who may encrypt with it, and the alias it
   * carries. Absent: no key is made and the runtime opens no sealed token.
   */
  readonly userTokenKey?: McpServiceUserTokenKey;
}

export interface McpServiceUserTokenKey {
  /**
   * The one IAM role that may ENCRYPT with the key: the calling console's
   * host. The key's policy names it in a condition, so the role need not exist
   * when the key is made; the role itself needs an IAM statement as well.
   */
  readonly sealerRoleArn: string;
  /**
   * The alias the key carries. Nothing resolves it: it is what the calling
   * console's IAM statement is limited by (`kms:ResourceAliases`).
   */
  readonly alias: string;
}

/** What a ciphertext of the key is: its policy allows no other use (`coa_mcp.sealed_token.USE`). */
export const MCP_SERVICE_USER_TOKEN_USE = "coa-user-token/1";
/** The variable that names the runtime's key(s) (`coa_mcp.service_mode.USER_TOKEN_KEYS_ENV`). */
export const MCP_SERVICE_USER_TOKEN_KEYS_ENV = "MCP_SERVICE_USER_TOKEN_KEYS";

/** Volume alarm threshold when an identity does not set its own. */
export const MCP_SERVICE_DAILY_CALLS_ALARM_THRESHOLD = 1000;

/**
 * Lifecycle defaults of a service runtime. A gateway without MCP sessions opens
 * a new runtime session per call, and sessions held ≈ call rate × idle timeout:
 * at one call a second, the service default of 900 s would hold about 900
 * sessions against an account-wide quota of 2500. 60 s is the smallest value
 * the CDK construct accepts; whether the service accepts it in `aws-cn` is
 * not verified.
 */
export const MCP_SERVICE_IDLE_SESSION_TIMEOUT_SECONDS = 60;
export const MCP_SERVICE_MAX_LIFETIME_SECONDS = 3600;
const LIFECYCLE_MIN_SECONDS = 60;
const LIFECYCLE_MAX_SECONDS = 28800;

/** SSM parameter prefix under which the MCP stack records each deployed service runtime. */
export function mcpServiceParameterPrefix(scope: IConstruct): string {
  return `${resolveContext(scope.node).ssmPrefix}/mcp/service/`;
}

const NAME = /^[a-z][a-z0-9]{1,15}$/;
const PRINCIPAL =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const MODE = /^[a-z][a-z0-9-]{0,31}$/;
// An IAM role ARN, never a session ARN (sts:assumed-role) and never a pattern.
const ROLE_ARN =
  /^arn:([a-z-]+):iam::\d{12}:role\/(?:[\w+=,.@-]+\/)*[\w+=,.@-]+$/;

const NUMERIC_LIMITS: Record<string, { variable: string; max: number }> = {
  callsPerMinute: { variable: "MCP_SERVICE_CALLS_PER_MINUTE", max: 6000 },
  callsPerDay: { variable: "MCP_SERVICE_CALLS_PER_DAY", max: 1_000_000 },
  maxResults: { variable: "MCP_SERVICE_MAX_RESULTS", max: 10_000 },
  defaultMaxResults: {
    variable: "MCP_SERVICE_DEFAULT_MAX_RESULTS",
    max: 10_000,
  },
  maxTimeoutMs: { variable: "MCP_SERVICE_MAX_TIMEOUT_MS", max: 120_000 },
  maxConcurrentCalls: {
    variable: "MCP_SERVICE_MAX_CONCURRENT_CALLS",
    max: 64,
  },
  cmSessions: { variable: "MCP_SERVICE_CM_SESSIONS", max: 4 },
};
/** The server's cap when an identity names no `maxResults` (`DEFAULT_MAX_RESULTS` in `coa_mcp.service_mode`). */
const MAX_RESULTS_WHEN_UNSET = 200;
const REQUIRED = ["name", "principal", "callerRoleArn"];
// An alias of ours: never one of AWS's own (`alias/aws/…`).
const KEY_ALIAS = /^alias\/(?!aws\/)[A-Za-z0-9/_-]{1,240}$/;
const KNOWN = new Set([
  ...REQUIRED,
  ...Object.keys(NUMERIC_LIMITS),
  "allowedModes",
  "defaultIncludeProperties",
  "idleSessionTimeoutSeconds",
  "maxLifetimeSeconds",
  "dailyCallsAlarmThreshold",
  "userTokenSealerRoleArn",
  "userTokenKeyAlias",
]);

function parseOne(
  raw: unknown,
  index: number,
  partition: string,
): McpServiceIdentity {
  const where = `${MCP_SERVICE_IDENTITIES_KEY}[${index}]`;
  const fail = (why: string): never => {
    throw new Error(`${where}: ${why}`);
  };
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return fail("must be an object");
  }
  const entry = raw as Record<string, unknown>;
  for (const key of Object.keys(entry)) {
    if (!KNOWN.has(key)) fail(`unknown key "${key}"`);
  }
  for (const key of REQUIRED) {
    if (!(key in entry)) fail(`"${key}" is required`);
  }
  const { name, principal, callerRoleArn } = entry;
  if (typeof name !== "string" || !NAME.test(name)) {
    fail(
      '"name" must be 2 to 16 characters: a lower-case letter, then a-z or 0-9',
    );
  }
  if (typeof principal !== "string" || !PRINCIPAL.test(principal)) {
    fail(
      '"principal" must be the sub returned by add-service-identity (a lower-case UUID)',
    );
  }
  const arn = typeof callerRoleArn === "string" ? callerRoleArn : "";
  const match = ROLE_ARN.exec(arn);
  if (!match) {
    fail(
      '"callerRoleArn" must be one IAM role ARN (arn:<partition>:iam::<account>:role/<name>), ' +
        "not a session ARN and not a pattern",
    );
  } else if (match[1] !== partition) {
    fail(
      `"callerRoleArn" is in partition "${match[1]}", the deployment in "${partition}"`,
    );
  }
  const limits: Record<string, string> = {};
  for (const [key, spec] of Object.entries(NUMERIC_LIMITS)) {
    if (!(key in entry)) continue;
    const value = entry[key];
    if (
      typeof value !== "number" ||
      !Number.isInteger(value) ||
      value < 1 ||
      value > spec.max
    ) {
      fail(`"${key}" must be an integer from 1 to ${spec.max}`);
    }
    limits[spec.variable] = String(value);
  }
  // The size describe_schema and graph_traversal return when the caller names
  // none. Absent, no variable is set and the server's own default applies (25,
  // or the cap if that is smaller). The server refuses to start on a default
  // above the cap, so it is refused here, before a deployment.
  if ("defaultMaxResults" in entry) {
    const cap =
      "maxResults" in entry
        ? (entry.maxResults as number)
        : MAX_RESULTS_WHEN_UNSET;
    if ((entry.defaultMaxResults as number) > cap) {
      fail(`"defaultMaxResults" must not exceed "maxResults" (${cap})`);
    }
  }
  // What describe_schema's `includeProperties` is when the caller does not say.
  // Absent, no variable is set and the server's own default applies (true),
  // so a configuration without the key adds nothing to the
  // template. Which value an identity should have is its owner's
  // decision (docs/cn/interfaces/mcp-service-identity.md §2).
  if ("defaultIncludeProperties" in entry) {
    const value = entry.defaultIncludeProperties;
    if (typeof value !== "boolean") {
      fail('"defaultIncludeProperties" must be true or false');
    }
    limits.MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES = String(value);
  }
  if ("allowedModes" in entry) {
    const modes = entry.allowedModes;
    if (
      !Array.isArray(modes) ||
      modes.some((m) => typeof m !== "string" || !MODE.test(m))
    ) {
      fail('"allowedModes" must be a list of mode names');
    }
    limits.MCP_SERVICE_ALLOWED_MODES = (modes as string[]).join(",");
  }
  const lifecycle = (key: string, fallback: number): number => {
    if (!(key in entry)) return fallback;
    const value = entry[key];
    if (
      typeof value !== "number" ||
      !Number.isInteger(value) ||
      value < LIFECYCLE_MIN_SECONDS ||
      value > LIFECYCLE_MAX_SECONDS
    ) {
      fail(
        `"${key}" must be an integer from ${LIFECYCLE_MIN_SECONDS} to ${LIFECYCLE_MAX_SECONDS}`,
      );
    }
    return value as number;
  };
  const idleSessionTimeoutSeconds = lifecycle(
    "idleSessionTimeoutSeconds",
    MCP_SERVICE_IDLE_SESSION_TIMEOUT_SECONDS,
  );
  const maxLifetimeSeconds = lifecycle(
    "maxLifetimeSeconds",
    MCP_SERVICE_MAX_LIFETIME_SECONDS,
  );
  let dailyCallsAlarmThreshold = MCP_SERVICE_DAILY_CALLS_ALARM_THRESHOLD;
  if ("dailyCallsAlarmThreshold" in entry) {
    const value = entry.dailyCallsAlarmThreshold;
    if (
      typeof value !== "number" ||
      !Number.isInteger(value) ||
      value < 1 ||
      value > NUMERIC_LIMITS.callsPerDay.max
    ) {
      fail(
        `"dailyCallsAlarmThreshold" must be an integer from 1 to ${NUMERIC_LIMITS.callsPerDay.max}`,
      );
    }
    dailyCallsAlarmThreshold = value as number;
  }
  if (maxLifetimeSeconds < idleSessionTimeoutSeconds) {
    fail('"maxLifetimeSeconds" must not be below "idleSessionTimeoutSeconds"');
  }
  // The key a user's token is sealed under: both keys or neither. The role is
  // written into the key's policy as it stands, so it is one role of this
  // partition and nothing wider.
  let userTokenKey: McpServiceUserTokenKey | undefined;
  if ("userTokenSealerRoleArn" in entry || "userTokenKeyAlias" in entry) {
    const sealer = entry.userTokenSealerRoleArn;
    const alias = entry.userTokenKeyAlias;
    const sealerMatch = ROLE_ARN.exec(typeof sealer === "string" ? sealer : "");
    if (!sealerMatch) {
      fail(
        '"userTokenSealerRoleArn" must be one IAM role ARN (arn:<partition>:iam::<account>:role/<name>), ' +
          'not a session ARN and not a pattern; it goes with "userTokenKeyAlias"',
      );
    } else if (sealerMatch[1] !== partition) {
      fail(
        `"userTokenSealerRoleArn" is in partition "${sealerMatch[1]}", the deployment in "${partition}"`,
      );
    }
    if (typeof alias !== "string" || !KEY_ALIAS.test(alias)) {
      fail(
        '"userTokenKeyAlias" must be a key alias of your own (alias/<name>); it goes with "userTokenSealerRoleArn"',
      );
    }
    userTokenKey = {
      sealerRoleArn: sealer as string,
      alias: alias as string,
    };
  }
  return {
    name: name as string,
    principal: principal as string,
    callerRoleArn: arn,
    limits,
    idleSessionTimeoutSeconds,
    maxLifetimeSeconds,
    dailyCallsAlarmThreshold,
    ...(userTokenKey ? { userTokenKey } : {}),
  };
}

/**
 * The configured service identities; empty when the context key is absent.
 * Throws on anything malformed.
 *
 * A service runtime authenticates its caller by IAM, and its principal is a
 * client of COA's own identity provider.
 */
export function resolveMcpServiceIdentities(
  scope: IConstruct,
  switches: DeploymentSwitches,
): McpServiceIdentity[] {
  let raw: unknown = scope.node.tryGetContext(MCP_SERVICE_IDENTITIES_KEY);
  if (raw === undefined || raw === null) return [];
  if (typeof raw === "string") {
    if (raw.trim() === "") return [];
    try {
      raw = JSON.parse(raw);
    } catch {
      throw new Error(`${MCP_SERVICE_IDENTITIES_KEY} is not valid JSON`);
    }
  }
  if (!Array.isArray(raw)) {
    throw new Error(`${MCP_SERVICE_IDENTITIES_KEY} must be a JSON array`);
  }
  if (raw.length === 0) return [];
  const identities = raw.map((entry, index) =>
    parseOne(entry, index, switches.partition),
  );
  for (const key of ["name", "principal"] as const) {
    const values = identities.map((identity) => identity[key]);
    if (new Set(values).size !== values.length) {
      throw new Error(
        `${MCP_SERVICE_IDENTITIES_KEY}: two identities share a ${key}`,
      );
    }
  }
  // One key per identity (a key shared by two would let one runtime open what
  // was sealed for the other), and an alias names one key.
  const aliases = identities.flatMap((identity) =>
    identity.userTokenKey ? [identity.userTokenKey.alias] : [],
  );
  if (new Set(aliases).size !== aliases.length) {
    throw new Error(
      `${MCP_SERVICE_IDENTITIES_KEY}: two identities share a userTokenKeyAlias`,
    );
  }
  return identities;
}
