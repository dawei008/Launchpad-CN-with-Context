// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Environment the MCP page tells users to give the proxy
 * (packages/mcp-proxy/src/config.ts reads exactly these names).
 */

/** Where the user saved the entry's CA certificate; they replace it with their own path. */
export const CA_FILE_PLACEHOLDER = "/absolute/path/to/coa-entry-ca.pem";

/**
 * Stock deployments: the region and the SSM prefix; the proxy discovers the rest
 * from SSM with the user's AWS credentials.
 *
 * Deployments reached through a self-built entry (`mcpEndpoint` set): the three
 * addresses and the CA certificate file. Users there need no AWS credentials, and
 * the entry's certificate is not publicly trusted.
 */
export function buildProxyEnv(
  ctx: {
    region: string;
    clientId: string;
    authority: string;
    mcpEndpoint?: string;
    entryCaCertificateUrl?: string;
  },
  ssmResourcePrefix: string,
): Record<string, string> {
  if (!ctx.mcpEndpoint) {
    return { AWS_REGION: ctx.region, RESOURCE_PREFIX: ssmResourcePrefix };
  }
  return {
    SCL_CLIENT_ID: ctx.clientId,
    SCL_ISSUER: ctx.authority,
    SCL_RUNTIME_URL: ctx.mcpEndpoint,
    ...(ctx.entryCaCertificateUrl ? { SCL_CA_FILE: CA_FILE_PLACEHOLDER } : {}),
  };
}
