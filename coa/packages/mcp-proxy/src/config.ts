// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Configuration resolver. Tries env vars first, falls back to SSM.
 */

import { resolve as resolvePath } from "node:path";

import { SSMClient, GetParameterCommand } from "@aws-sdk/client-ssm";

export interface ProxyConfig {
  clientId: string;
  issuer: string;
  runtimeArn: string;
  runtimeUrl: string;
  region: string;
  /**
   * Path of a CA certificate (PEM) to trust in addition to the public roots, from
   * `SCL_CA_FILE`. For deployments whose entry uses a certificate from a private
   * CA. Absent when not configured.
   */
  caFile?: string;
}

/**
 * DNS suffix of the region's partition (amazonaws.com.cn in the China partition).
 *
 * The proxy ships on its own, without the workspace's `@coa/shared`, so it carries
 * this copy of `awsDnsSuffix` from libs/ts-shared/src/partition.ts;
 * tests/config.test.ts checks the two agree.
 */
export function awsDnsSuffix(region: string): string {
  return region.toLowerCase().startsWith("cn-")
    ? "amazonaws.com.cn"
    : "amazonaws.com";
}

export async function resolveConfig(): Promise<ProxyConfig> {
  const region = process.env.AWS_REGION || "us-east-1";
  // RESOURCE_PREFIX (or SCL_PREFIX) names the deployment whose SSM parameters are read.
  // There is no default: the deployments of an account sit side by side, and a guessed
  // prefix would connect this client to another deployment's runtime.
  const resourcePrefix = process.env.RESOURCE_PREFIX || "";
  const prefix = process.env.SCL_PREFIX || (resourcePrefix ? `/${resourcePrefix}` : "");

  let clientId = process.env.SCL_CLIENT_ID || "";
  let issuer = process.env.SCL_ISSUER || "";
  let runtimeArn = process.env.SCL_RUNTIME_ARN || "";
  let runtimeUrl = process.env.SCL_RUNTIME_URL || "";

  if (!clientId || !issuer || (!runtimeArn && !runtimeUrl)) {
    if (!prefix) {
      throw new Error(
        "Cannot discover the configuration from SSM: set RESOURCE_PREFIX (the deployment's resource prefix) " +
          "or SCL_PREFIX (its SSM parameter prefix). There is no default deployment.",
      );
    }
    process.stderr.write("Discovering configuration from SSM...\n");
    const ssm = new SSMClient({ region });

    const getParam = async (name: string): Promise<string> => {
      try {
        const resp = await ssm.send(new GetParameterCommand({ Name: name }));
        return resp.Parameter?.Value || "";
      } catch (err) {
        // Missing param / access-denied / network fault — return empty so the
        // caller can try the next source, but surface why SSM discovery failed
        // (otherwise the final "could not resolve" error hides the real cause).
        process.stderr.write(
          `SSM parameter ${name} unavailable: ${err instanceof Error ? err.message : String(err)}\n`,
        );
        return "";
      }
    };

    if (!clientId) clientId = await getParam(`${prefix}/mcp-client-id`);
    if (!issuer) issuer = await getParam(`${prefix}/issuer`);
    if (!runtimeArn && !runtimeUrl) runtimeArn = await getParam(`${prefix}/mcp/runtime-arn`);
  }

  if (!clientId) throw new Error("Could not resolve SCL_CLIENT_ID (set env var or check SSM)");
  if (!issuer) throw new Error("Could not resolve SCL_ISSUER (set env var or check SSM)");
  if (!runtimeArn && !runtimeUrl) throw new Error("Could not resolve runtime ARN (set env var or check SSM)");

  if (!runtimeUrl) {
    const encodedArn = encodeURIComponent(runtimeArn);
    runtimeUrl = `https://bedrock-agentcore.${region}.${awsDnsSuffix(region)}/runtimes/${encodedArn}/invocations?qualifier=DEFAULT`;
  }

  // Always an absolute path: the bridge reads some bare words ("off", "false", "0", "no") given to its
  // --verify-ssl option as "do not verify", and a file may be named like that.
  const caFile = process.env.SCL_CA_FILE ? resolvePath(process.env.SCL_CA_FILE) : undefined;
  return { clientId, issuer, runtimeArn, runtimeUrl, region, ...(caFile ? { caFile } : {}) };
}
