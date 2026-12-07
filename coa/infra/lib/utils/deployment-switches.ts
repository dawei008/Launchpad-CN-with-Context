// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Deployment settings of the CDK app, and the facts every stack shares about
 * the partition it deploys to.
 *
 * COA deploys to the China partition. What that fixes is fixed in the stacks
 * themselves: the model provider is an OpenAI-compatible gateway, the catalog
 * is a DynamoDB table, the vector store is a managed OpenSearch domain, the
 * identity provider and the entry are COA's own, the REST API is private and
 * the AgentCore runtimes take IAM inbound authentication. None of that is a
 * setting.
 *
 * The settings that remain are the switches below. Each resolves the same way:
 *   1. an explicit CDK context value wins (`-c <key>=<value>`, fed by the
 *      `SCL_*` variables in scripts/lib/cdk-context.sh);
 *   2. otherwise the switch's default applies.
 *
 * Stacks get the resolved set as `this.switches` (SCLStack); `bin/app.ts`
 * calls `resolveDeploymentSwitches(app)`. The shell scripts mirror the table in
 * scripts/lib/deployment-switches.sh; infra/test/utils/deployment-switches.test.ts
 * keeps the two equal.
 *
 * Interface: docs/cn/interfaces/switches.md.
 */

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { IConstruct, Node } from "constructs";
import { AwsPartition, awsPartition } from "@coa/shared";

/** The resolved switch set of one deployment. */
export interface DeploymentSwitches {
  /** Region the switches were resolved for (the stack's concrete region, else `CDK_DEFAULT_REGION`, else `cn-northwest-1`). */
  readonly deployRegion: string;
  /** Partition of `deployRegion`, for the partition helpers (ARNs, DNS suffixes, endpoint service names). */
  readonly partition: AwsPartition;

  /** Neptune primary instance class. */
  readonly neptuneInstanceClass: string;
  /**
   * Keep a record of every query serve resolves (question, answer preview,
   * steps) for the "Query history" page: a DynamoDB table in the serve stack,
   * the serve runtime's access to it, the cleanup in the namespace deletion
   * pipeline and the flag in runtime-config.json. Off unless set: a deployment that does
   * not set it has none of these (docs/cn/interfaces/query-trace-history.md).
   */
  readonly queryTraceHistory: boolean;
}

type SwitchName = Exclude<
  keyof DeploymentSwitches,
  "deployRegion" | "partition"
>;

interface SwitchSpec {
  /** CDK context key. */
  readonly contextKey: string;
  /** `SCL_*` variable the deploy scripts map onto the context key. */
  readonly envVar: string;
  /** Allowed values; `boolean` accepts true/false/on/off/yes/no/1/0; `string` any non-empty value. */
  readonly values: "boolean" | "string";
  /** Value when the context key is not set. */
  readonly default: string;
}

/**
 * Every switch: context key, script variable, allowed values and default.
 * scripts/lib/deployment-switches.sh carries the same table.
 */
export const DEPLOYMENT_SWITCH_SPECS: Readonly<Record<SwitchName, SwitchSpec>> =
  {
    neptuneInstanceClass: {
      // Ningxia offers no r8g; r7g is the closest class.
      contextKey: "neptune_instance_class",
      envVar: "SCL_NEPTUNE_INSTANCE_CLASS",
      values: "string",
      default: "db.r7g.large",
    },
    queryTraceHistory: {
      // An owner turns it on per deployment, knowing that questions and answer
      // previews are then stored (docs/cn/interfaces/query-trace-history.md).
      contextKey: "query_trace_history",
      envVar: "SCL_QUERY_TRACE_HISTORY",
      values: "boolean",
      default: "false",
    },
  };

/**
 * Whether a URI's host is an IP literal: a bracketed IPv6 address, or a host
 * made only of numbers and dots in any form a client resolves as an IPv4
 * address (dotted decimal, fewer than four parts, a single decimal or
 * hexadecimal number, a trailing dot), with or without user info, port and path.
 */
export function hasIpLiteralHost(uri: string): boolean {
  const match =
    /^[a-z][a-z0-9+.-]*:\/\/(?:[^/?#@]*@)?(\[[^\]/?#]*\]|[^:/?#]*)/i.exec(
      uri.trim(),
    );
  if (!match) return false;
  const host = match[1].toLowerCase();
  if (host.startsWith("[")) return true;
  return /^(0x[0-9a-f]+|\d+)(\.(0x[0-9a-f]+|\d+)){0,3}\.?$/.test(host);
}

const TRUE_WORDS = new Set(["true", "on", "yes", "1"]);
const FALSE_WORDS = new Set(["false", "off", "no", "0"]);

/**
 * The region the CDK CLI resolved for this app (`CDK_DEFAULT_REGION`). A
 * credentialless synth that names none is for `cn-northwest-1`.
 */
export function resolveDeployRegion(): string {
  return process.env.CDK_DEFAULT_REGION || "cn-northwest-1";
}

/**
 * The region `scope` deploys to: its stack's region when that is concrete (an
 * explicit `env`, e.g. a unit test), otherwise the
 * app-wide deploy region. COA stacks are environment-agnostic by default, so
 * the usual answer is `resolveDeployRegion()`.
 */
function deployRegionOf(scope: IConstruct): string {
  const stack = [...scope.node.scopes].reverse().find(cdk.Stack.isStack);
  if (stack && !cdk.Token.isUnresolved(stack.region)) return stack.region;
  return resolveDeployRegion();
}

function resolveRaw(node: Node, name: SwitchName): string {
  const spec = DEPLOYMENT_SWITCH_SPECS[name];
  const raw: unknown = node.tryGetContext(spec.contextKey);
  if (spec.values === "string") {
    // A free-form value passes through as given: only an absent key takes the
    // default (a blank string stays a blank string).
    return raw === undefined || raw === null ? spec.default : String(raw);
  }
  const explicit =
    raw === undefined || raw === null ? "" : String(raw).trim().toLowerCase();
  if (explicit === "") return spec.default;
  if (TRUE_WORDS.has(explicit)) return "true";
  if (FALSE_WORDS.has(explicit)) return "false";
  throw new Error(
    `${spec.contextKey} (${spec.envVar}) must be true or false, got "${String(raw).trim()}"`,
  );
}

/**
 * Resolve every switch for `scope` (the app, a stack, or any construct in one).
 *
 * Throws at synth on a value outside a switch's allowed set, and on a
 * `graph_base_uri` whose host is an IP address.
 */
export function resolveDeploymentSwitches(
  scope: IConstruct,
): DeploymentSwitches {
  const deployRegion = deployRegionOf(scope);

  // Ontology IRIs are built on graph_base_uri and travel in the query string
  // and body of many API requests; the API's web ACL (GenericRFI rules) matches
  // URLs that contain an IP address, so an IP-literal host here would make each
  // such request a 403.
  const baseUri: unknown = scope.node.tryGetContext("graph_base_uri");
  if (typeof baseUri === "string" && hasIpLiteralHost(baseUri)) {
    throw new Error(
      `graph_base_uri "${baseUri.trim()}" is refused: its host is an IP address. ` +
        "Ontology IRIs built on it appear in API requests, and the API's web ACL blocks " +
        "URLs that contain an IP address (GenericRFI rules). Use a host name; it need not resolve.",
    );
  }

  return {
    deployRegion,
    partition: awsPartition(deployRegion),
    neptuneInstanceClass: resolveRaw(scope.node, "neptuneInstanceClass"),
    queryTraceHistory: resolveRaw(scope.node, "queryTraceHistory") === "true",
  };
}

// ── Query trace history (query_trace_history) ──────────────────────────────

/** Logical name of the trace table; the table is `<prefix>-<env>-query-traces`. */
export const QUERY_TRACES_TABLE_NAME = "query-traces";
/** Context key of the retention period, in days. */
export const QUERY_TRACE_RETENTION_DAYS_KEY = "query_trace_retention_days";
export const QUERY_TRACE_RETENTION_DAYS_DEFAULT = 30;
export const QUERY_TRACE_RETENTION_DAYS_MIN = 1;
export const QUERY_TRACE_RETENTION_DAYS_MAX = 90;

/**
 * Days a query trace is kept (`query_trace_retention_days`,
 * `SCL_QUERY_TRACE_RETENTION_DAYS`): a whole number from 1 to 90, default 30.
 * A value outside that fails synth, whether or not the switch is on, so a
 * typing error is not found only on the day the feature is enabled.
 */
export function resolveQueryTraceRetentionDays(scope: IConstruct): number {
  const raw: unknown = scope.node.tryGetContext(QUERY_TRACE_RETENTION_DAYS_KEY);
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return QUERY_TRACE_RETENTION_DAYS_DEFAULT;
  }
  const text = String(raw).trim();
  const days = /^\d{1,3}$/.test(text) ? Number(text) : NaN;
  if (
    !Number.isInteger(days) ||
    days < QUERY_TRACE_RETENTION_DAYS_MIN ||
    days > QUERY_TRACE_RETENTION_DAYS_MAX
  ) {
    throw new Error(
      `${QUERY_TRACE_RETENTION_DAYS_KEY} (SCL_QUERY_TRACE_RETENTION_DAYS) must be a whole number of days from ` +
        `${QUERY_TRACE_RETENTION_DAYS_MIN} to ${QUERY_TRACE_RETENTION_DAYS_MAX}, got "${text}"`,
    );
  }
  return days;
}

// ── Fixed properties ───────────────────────────────────────────────────────
// Values several stacks need that the China partition fixes. Kept here so each
// is written once.

/**
 * Full PostgreSQL version of the self-hosted identity provider's database
 * when context `idp_postgres_version` is not set. RDS does not create an
 * instance from a bare major version; this is the version RDS offers in
 * cn-northwest-1 as the default for major 16.
 */
export const IDP_POSTGRES_VERSION_DEFAULT = "16.13";

/**
 * Environment that turns off the usage telemetry of third-party libraries
 * (`DO_NOT_TRACK`, the convention the `unstructured` library honours), for a
 * compute unit that bundles such a library: a deployment must not depend on,
 * or call, anything outside AWS but the model gateway.
 */
export const TELEMETRY_OPT_OUT_ENVIRONMENT: Readonly<Record<string, string>> = {
  DO_NOT_TRACK: "1",
};

/**
 * Resource types that do not inherit the stack-level tags, for
 * `cdk.Tags.of(...).add(key, value, { excludeResourceTypes })`. Whether Lambda
 * event source mappings take tags in the China partition is not verified, so
 * they are left untagged.
 */
export const TAG_EXCLUDED_RESOURCE_TYPES: readonly string[] = [
  "AWS::Lambda::EventSourceMapping",
];

/**
 * `platformVersion` prop of an AgentCore `Runtime`, to spread into its props.
 * AgentCore Runtime accepts only platform version V2 in the China partition.
 */
export const AGENTCORE_PLATFORM_VERSION_PROPS: {
  readonly platformVersion: bedrockagentcore.PlatformVersion;
} = {
  platformVersion: bedrockagentcore.PlatformVersion.of("V2"),
};

/**
 * `installLatestAwsSdk` prop of an `AwsCustomResource`, to spread into its
 * props; also the options argument of an `events-targets` `CloudWatchLogGroup`,
 * which forwards it to the custom resource it creates. The custom-resource
 * Lambda must not reach the public npm registry at execution time.
 */
export const CUSTOM_RESOURCE_SDK_PROPS: {
  readonly installLatestAwsSdk: boolean;
} = {
  installLatestAwsSdk: false,
};

// ── Model provider ─────────────────────────────────────────────────────────

/** Where the OpenAI-compatible model gateway is, and which secret holds its key. */
export interface ModelGateway {
  /** Endpoint root including the version segment (`https://<host>/v1`). */
  readonly baseUrl: string;
  /** ARN of the Secrets Manager secret holding the bearer key. Never the key. */
  readonly apiKeySecretArn: string;
  /**
   * True when the two values are stand-ins of a credentialless synth. A stack
   * that renders them must also block its own deployment.
   */
  readonly placeholder: boolean;
}

const MODEL_GATEWAY_URL_KEY = "llm_base_url";
const MODEL_GATEWAY_URL_ENV = "SCL_LLM_BASE_URL";
const MODEL_GATEWAY_SECRET_KEY = "llm_api_key_secret_arn";
const MODEL_GATEWAY_SECRET_ENV = "SCL_LLM_API_KEY_SECRET_ARN";

function trimmedContext(node: Node, key: string): string | undefined {
  const raw: unknown = node.tryGetContext(key);
  if (raw === undefined || raw === null) return undefined;
  const text = String(raw).trim();
  return text === "" ? undefined : text;
}

function validatedGatewayUrl(value: string): string {
  const problem = (why: string): Error =>
    new Error(
      `${MODEL_GATEWAY_URL_KEY} (${MODEL_GATEWAY_URL_ENV}) must be the gateway's endpoint root, ` +
        `such as https://<host>/v1: ${why}.`,
    );
  if (/\s/.test(value)) throw problem("it contains blanks");
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw problem("it is not a URL");
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") {
    throw problem("the scheme must be http or https");
  }
  if (!url.hostname) throw problem("it has no host");
  // A key belongs in the secret, never in the address: the address is written
  // into templates and logs.
  if (url.username || url.password) {
    throw problem("it must not carry credentials");
  }
  if (url.search || url.hash) {
    throw problem("it must not carry a query string or a fragment");
  }
  return value.replace(/\/+$/, "");
}

function validatedGatewaySecretArn(value: string, partition: string): string {
  // The partition comes from the deploy region; region and account of the
  // secret may differ from the deployment's.
  const pattern = new RegExp(
    `^arn:${partition}:secretsmanager:[a-z0-9-]+:\\d{12}:secret:[A-Za-z0-9/_+=.@-]+$`,
  );
  if (!pattern.test(value)) {
    // The value is not quoted: it may be a key pasted in by mistake.
    throw new Error(
      `${MODEL_GATEWAY_SECRET_KEY} (${MODEL_GATEWAY_SECRET_ENV}) must be the ARN of a Secrets Manager ` +
        `secret in the ${partition} partition (arn:${partition}:secretsmanager:<region>:<account>:secret:<name>). ` +
        "The value given is not one and is not shown here. Pass the secret's ARN, never the key itself.",
    );
  }
  return value;
}

/**
 * The model gateway of the deployment, from the CDK context keys
 * `llm_base_url` and `llm_api_key_secret_arn` (`SCL_LLM_BASE_URL`,
 * `SCL_LLM_API_KEY_SECRET_ARN`).
 *
 * Both are validated here. The secret is referenced by ARN only: its value is
 * read by the services at run time and never enters a template.
 *
 * An account-bound synth (`CDK_DEFAULT_ACCOUNT` set: every deploy) requires
 * both. A credentialless synth (tests, lint, CI) gets marked placeholders.
 */
export function resolveModelGateway(scope: IConstruct): ModelGateway {
  const switches = resolveDeploymentSwitches(scope);

  const url = trimmedContext(scope.node, MODEL_GATEWAY_URL_KEY);
  const secretArn = trimmedContext(scope.node, MODEL_GATEWAY_SECRET_KEY);
  const baseUrl = url === undefined ? undefined : validatedGatewayUrl(url);
  const apiKeySecretArn =
    secretArn === undefined
      ? undefined
      : validatedGatewaySecretArn(secretArn, switches.partition);
  if (baseUrl !== undefined && apiKeySecretArn !== undefined) {
    return { baseUrl, apiKeySecretArn, placeholder: false };
  }
  if (process.env.CDK_DEFAULT_ACCOUNT) {
    throw new Error(
      "The deployment needs the model gateway: set " +
        `${MODEL_GATEWAY_URL_KEY} (${MODEL_GATEWAY_URL_ENV}) to its endpoint root and ` +
        `${MODEL_GATEWAY_SECRET_KEY} (${MODEL_GATEWAY_SECRET_ENV}) to the ARN of the ` +
        "Secrets Manager secret that holds its key.",
    );
  }
  return {
    baseUrl: baseUrl ?? "https://model-gateway-not-configured.invalid/v1",
    apiKeySecretArn:
      apiKeySecretArn ??
      `arn:${switches.partition}:secretsmanager:${switches.deployRegion}:000000000000:secret:model-gateway-key-not-configured`,
    placeholder: true,
  };
}

/**
 * Run-time variables that tell a service where the model gateway is
 * (docs/cn/interfaces/model-provider.md §1, §2). Spread into every unit that
 * calls a model: the gateway's address and the ARN of its key secret. There
 * is no other provider, so nothing names one.
 */
export function modelProviderEnvironment(
  gateway: ModelGateway,
): Record<string, string> {
  return {
    COA_LLM_BASE_URL: gateway.baseUrl,
    COA_LLM_API_KEY_SECRET_ARN: gateway.apiKeySecretArn,
  };
}

/**
 * IAM resources for `secretsmanager:GetSecretValue` on the gateway's key
 * secret: the ARN as given, and the same with the six-character suffix
 * Secrets Manager appends, so both a complete and a partial ARN work.
 */
export function modelGatewaySecretResources(gateway: ModelGateway): string[] {
  return [gateway.apiKeySecretArn, `${gateway.apiKeySecretArn}-??????`];
}

// ── VPC endpoint service names ─────────────────────────────────────────────

/**
 * Interface endpoint services whose name carries the `cn.` prefix in
 * cn-northwest-1 (`cn.com.amazonaws.cn-northwest-1.<service>`), from
 * `ec2 describe-vpc-endpoint-services`. Every other service COA
 * uses there is `com.amazonaws.cn-northwest-1.<service>`. Not verified for
 * cn-north-1.
 *
 * CDK has the same knowledge, but only applies it when the stack's region is
 * concrete; COA stacks are environment-agnostic.
 */
const CHINA_PREFIXED_ENDPOINT_SERVICES: ReadonlySet<string> = new Set([
  "athena",
  "ecr.api",
  "ecr.dkr",
  "execute-api",
  "lambda",
  "monitoring",
  "s3",
  "sqs",
  "states",
  "sync-states",
  "sts",
  "xray",
]);

/**
 * Full interface endpoint service name for `shortName` (e.g. `ecr.api`) in
 * `region`, which may be a token.
 */
export function interfaceEndpointServiceName(
  switches: DeploymentSwitches,
  shortName: string,
  region: string,
): string {
  const prefix =
    switches.partition === "aws-cn" &&
    CHINA_PREFIXED_ENDPOINT_SERVICES.has(shortName)
      ? "cn.com.amazonaws"
      : "com.amazonaws";
  return `${prefix}.${region}.${shortName}`;
}

/**
 * The interface endpoint service to create for a CDK constant: in the China
 * partition an explicitly named service, because CDK cannot pick the `cn.`
 * prefix for an environment-agnostic stack; elsewhere the constant itself.
 */
export function interfaceEndpointService(
  switches: DeploymentSwitches,
  stock: ec2.InterfaceVpcEndpointAwsService,
  region: string,
): ec2.IInterfaceVpcEndpointService {
  if (switches.partition !== "aws-cn") return stock;
  return new ec2.InterfaceVpcEndpointService(
    interfaceEndpointServiceName(switches, stock.shortName, region),
    stock.port,
  );
}
