// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { readFileSync } from "node:fs";
import { resolve as resolvePath } from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { resolveConfig } from "../src/config.js";

// The variables the proxy reads, and the ones an earlier version read to look its settings up with AWS credentials.
const ENV_KEYS = [
  "SCL_CLIENT_ID",
  "SCL_ISSUER",
  "SCL_RUNTIME_URL",
  "SCL_CA_FILE",
  "AWS_REGION",
  "RESOURCE_PREFIX",
  "SCL_PREFIX",
  "SCL_RUNTIME_ARN",
];

describe("resolveConfig", () => {
  let saved: Record<string, string | undefined>;

  beforeEach(() => {
    saved = {};
    for (const k of ENV_KEYS) {
      saved[k] = process.env[k];
      delete process.env[k];
    }
  });

  afterEach(() => {
    for (const k of ENV_KEYS) {
      if (saved[k] === undefined) delete process.env[k];
      else process.env[k] = saved[k];
    }
  });

  function setAll(): void {
    process.env.SCL_CLIENT_ID = "cid";
    process.env.SCL_ISSUER = "https://entry.example:8443/idp/realms/r";
    process.env.SCL_RUNTIME_URL = "https://entry.example:8443/agentcore/mcp/";
  }

  it("reads the three addresses from the environment", async () => {
    setAll();

    const cfg = await resolveConfig();

    expect(cfg).toEqual({
      clientId: "cid",
      issuer: "https://entry.example:8443/idp/realms/r",
      runtimeUrl: "https://entry.example:8443/agentcore/mcp/",
    });
  });

  it("gives the CA certificate's path as an absolute path", async () => {
    setAll();
    process.env.SCL_CA_FILE = "ca.pem";

    const cfg = await resolveConfig();

    expect(cfg.caFile).toBe(resolvePath("ca.pem"));
  });

  it.each(["SCL_CLIENT_ID", "SCL_ISSUER", "SCL_RUNTIME_URL"])("stops when %s is missing and names it", async (name) => {
    setAll();
    delete process.env[name];

    await expect(resolveConfig()).rejects.toThrow(new RegExp(`${name} is not set`));
  });

  it("does not look the address up from a deployment's name or a runtime ARN", async () => {
    // The MCP runtime takes only calls signed with AWS credentials, which the entry makes after it has checked
    // the token. An address built from a runtime ARN is refused there, so the proxy asks for the entry's address.
    process.env.SCL_CLIENT_ID = "cid";
    process.env.SCL_ISSUER = "iss";
    process.env.RESOURCE_PREFIX = "acme";
    process.env.SCL_PREFIX = "/acme";
    process.env.SCL_RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/abc";
    process.env.AWS_REGION = "cn-northwest-1";

    await expect(resolveConfig()).rejects.toThrow(/SCL_RUNTIME_URL is not set/);
  });

  it("ships without an AWS SDK", () => {
    const pkg = JSON.parse(readFileSync(resolvePath(import.meta.dirname, "../package.json"), "utf-8")) as {
      dependencies?: Record<string, string>;
    };
    expect(Object.keys(pkg.dependencies ?? {}).filter((name) => name.startsWith("@aws-sdk/"))).toEqual([]);
  });
});
