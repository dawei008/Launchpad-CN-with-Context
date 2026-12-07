// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Runtime configuration delivered to the frontend at deploy time.
 *
 * - **CloudFront mode**: written as `runtime-config.json` to S3.
 * - **ECS mode**: passed as the `RUNTIME_CONFIG_JSON` environment variable.
 *
 * The web-app fetches this at startup; CDK writes it during deployment.
 */
export interface RuntimeConfig {
  readonly region: string;
  readonly stage: string;
  /** OIDC / Cognito authority URL. */
  readonly authority: string;
  /** OIDC / Cognito client ID. */
  readonly clientId: string;
  /** Backend API endpoint (set once API stack is wired). */
  readonly apiEndpoint?: string;
  /** AgentCore Runtime ARN for SSE streaming queries. Frontend constructs the invocations URL. */
  readonly serveRuntimeArn?: string;
  /** AgentCore Runtime ARN for the MCP Server. Frontend derives the MCP endpoint URL from this + region. */
  readonly mcpRuntimeArn?: string;
  /**
   * URL the Playground posts to instead of the AgentCore data-plane URL derived from
   * `serveRuntimeArn` + `region`. Absolute, or a path on the web app's own origin
   * (`/agentcore/serve/`). Set only where a server-side entry signs the AgentCore
   * call on the browser's behalf; absent means the stock direct call.
   */
  readonly agentCoreEndpoint?: string;
  /** Same, for the MCP endpoint shown to users (`/agentcore/mcp/`). */
  readonly mcpEndpoint?: string;
  /**
   * Where the CA certificate of a self-signed entry can be downloaded
   * (`/downloads/coa-entry-ca.pem`). Shown on the MCP page; absent in deployments
   * with a publicly trusted certificate.
   */
  readonly entryCaCertificateUrl?: string;
  /** Monorepo version (repo-root VERSION file) surfaced in the UI. E.g. "0.2.2". */
  readonly version?: string;
  /** Set to true only when the deployment turns on graph sources (`graph_sources`); absent means off. */
  readonly graphSourcesEnabled?: boolean;
  /**
   * Set to true only when the deployment keeps query traces (`query_trace_history`); absent means off.
   * The web app then shows the "Query history" page (docs/cn/interfaces/query-trace-history.md).
   */
  readonly queryTraceHistoryEnabled?: boolean;
}
