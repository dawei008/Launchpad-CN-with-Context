// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Environment the MCP page tells users to give the proxy
 * (packages/mcp-proxy/src/config.ts reads exactly these names).
 */

/** Where the user saved the entry's CA certificate; they replace it with their own path. */
export const CA_FILE_PLACEHOLDER = "/absolute/path/to/coa-entry-ca.pem";

/**
 * The three addresses of the entry and, when the entry's certificate comes from
 * the deployment's own CA, the CA certificate file. Users need no AWS credentials.
 */
export function buildProxyEnv(ctx: {
  clientId: string;
  authority: string;
  mcpEndpoint: string;
  entryCaCertificateUrl?: string;
}): Record<string, string> {
  return {
    SCL_CLIENT_ID: ctx.clientId,
    SCL_ISSUER: ctx.authority,
    SCL_RUNTIME_URL: ctx.mcpEndpoint,
    ...(ctx.entryCaCertificateUrl ? { SCL_CA_FILE: CA_FILE_PLACEHOLDER } : {}),
  };
}
