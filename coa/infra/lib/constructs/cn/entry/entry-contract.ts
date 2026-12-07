// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Names and values shared between the unified entry and everything wired to it.
 * Pure functions and constants: no construct is created here.
 *
 * Contract: docs/cn/interfaces/entry-contract.md and docs/cn/interfaces/entry.md.
 */

import * as s3 from "aws-cdk-lib/aws-s3";
import { IConstruct } from "constructs";
import { resolveContext } from "../../../context";

/** The one port of the self-built entry that is open to the internet. */
export const ENTRY_DEFAULT_PORT = 8443;

/**
 * Request header in which a verified user's ID token travels to an AgentCore
 * runtime whose inbound authentication is IAM.
 *
 * AgentCore passes custom request headers to the runtime only when they are
 * allow-listed, refuses every `x-amz-*` / `x-amzn-*` name except this prefix, and
 * exposes only this prefix (and `Authorization`) in `context.request_headers`.
 */
export const FORWARDED_USER_TOKEN_HEADER =
  "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token";

/** Environment variable that tells run-time code how callers authenticate to the runtimes. */
export const AGENTCORE_INBOUND_AUTH_ENV = "AGENTCORE_INBOUND_AUTH";

/** Path prefixes of the entry (fixed by the entry contract). */
export const ENTRY_PATHS = {
  api: "/api",
  agentCoreServe: "/agentcore/serve/",
  agentCoreMcp: "/agentcore/mcp/",
  caCertificate: "/downloads/coa-entry-ca.pem",
  health: "/healthz",
} as const;

/** `https://<ip>:<port>`: the only self-built origin browsers and MCP clients see. */
export function entryOrigin(
  ipAddress: string,
  port: number = ENTRY_DEFAULT_PORT,
): string {
  return `https://${ipAddress}:${port}`;
}

/** Names of the SSM parameters of the entry contract. */
export interface EntryParameterNames {
  /** `/{prefix}/{env}/entry`: what the entry service gets as `ENTRY_SSM_PREFIX`. */
  readonly prefix: string;
  /** Invoke URL of the private API (through the `execute-api` VPC endpoint), stage included. */
  readonly apiInvokeUrl: string;
  /** ARN of the serve runtime. */
  readonly serveRuntimeArn: string;
  /** ARN of the MCP runtime. */
  readonly mcpRuntimeArn: string;
  /** CA certificate (public part), PEM. */
  readonly caCertificate: string;
  /** ARN of the API's authorizer function (entry-iam mode; api-auth.md §7.4). */
  readonly authorizerFunctionArn: string;
  /** Name of the ontology artifacts bucket (download store `ontology`). */
  readonly downloadBucketOntology: string;
  /** Name of the metric OSI bucket (download store `metric`). */
  readonly downloadBucketMetric: string;
}

/** SSM parameter names for the deployment `scope` belongs to. */
export function entryParameterNames(scope: IConstruct): EntryParameterNames {
  const { ssmPrefix, envName } = resolveContext(scope.node);
  const prefix = `${ssmPrefix}/${envName}/entry`;
  return {
    prefix,
    apiInvokeUrl: `${prefix}/api-invoke-url`,
    serveRuntimeArn: `${prefix}/serve-runtime-arn`,
    mcpRuntimeArn: `${prefix}/mcp-runtime-arn`,
    caCertificate: `${prefix}/ca-certificate`,
    authorizerFunctionArn: `${prefix}/authorizer-function-arn`,
    downloadBucketOntology: `${prefix}/download-bucket-ontology`,
    downloadBucketMetric: `${prefix}/download-bucket-metric`,
  };
}

/**
 * `runtime-config.json` keys of a deployment behind the entry. All are paths
 * of the entry's origin, so the file does not need the Elastic IP.
 * Spread over the stock keys: `{ ...buildRuntimeConfig(...), ...entryRuntimeConfig() }`.
 */
export function entryRuntimeConfig(): {
  apiEndpoint: string;
  agentCoreEndpoint: string;
  mcpEndpoint: string;
  entryCaCertificateUrl: string;
} {
  return {
    apiEndpoint: ENTRY_PATHS.api,
    agentCoreEndpoint: ENTRY_PATHS.agentCoreServe,
    mcpEndpoint: ENTRY_PATHS.agentCoreMcp,
    entryCaCertificateUrl: ENTRY_PATHS.caCertificate,
  };
}

/**
 * Environment for run-time code that CALLS a runtime without being one (the
 * data-layer Lambda): the runtimes take IAM inbound authentication.
 * A runtime itself is wired with `agentCoreRuntimeInboundAuth` (runtime-inbound-auth.ts),
 * which returns authorizer, allow-list and environment together.
 */
export const AGENTCORE_INBOUND_AUTH_ENVIRONMENT: Readonly<
  Record<string, string>
> = { [AGENTCORE_INBOUND_AUTH_ENV]: "iam" };

/**
 * CORS rule a bucket needs so the browser, on the entry's origin, can use its
 * presigned URLs. `origin` includes the port (`https://<ip>:8443`).
 */
export function entryCorsRule(
  origin: string,
  methods: s3.HttpMethods[],
  options: { allowedHeaders?: string[]; exposedHeaders?: string[] } = {},
): s3.CorsRule {
  return {
    allowedOrigins: [origin],
    allowedMethods: methods,
    allowedHeaders: options.allowedHeaders ?? ["*"],
    exposedHeaders: options.exposedHeaders,
    maxAge: 3600,
  };
}
