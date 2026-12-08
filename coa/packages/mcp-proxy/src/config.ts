// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Configuration resolver: the deployment's three addresses and its CA certificate, from the environment.
 *
 * There is no lookup with AWS credentials. The MCP runtime takes only calls signed with AWS credentials, which the
 * entry makes after it has checked the user's token, so the proxy always talks to the entry's address.
 */

import { resolve as resolvePath } from "node:path";

export interface ProxyConfig {
  clientId: string;
  issuer: string;
  runtimeUrl: string;
  /**
   * Path of a CA certificate (PEM) to trust in addition to the public roots, from
   * `SCL_CA_FILE`. For deployments whose entry uses a certificate from a private
   * CA. Absent when not configured.
   */
  caFile?: string;
}

function required(name: string): string {
  const value = process.env[name] || "";
  if (!value) {
    throw new Error(`${name} is not set. The console's MCP Server page shows the value for your environment.`);
  }
  return value;
}

export async function resolveConfig(): Promise<ProxyConfig> {
  const clientId = required("SCL_CLIENT_ID");
  const issuer = required("SCL_ISSUER");
  const runtimeUrl = required("SCL_RUNTIME_URL");
  // Always an absolute path: the bridge reads some bare words ("off", "false", "0", "no") given to its
  // --verify-ssl option as "do not verify", and a file may be named like that.
  const caFile = process.env.SCL_CA_FILE ? resolvePath(process.env.SCL_CA_FILE) : undefined;
  return { clientId, issuer, runtimeUrl, ...(caFile ? { caFile } : {}) };
}
