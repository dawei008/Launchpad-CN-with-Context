// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { buildProxyEnv, CA_FILE_PLACEHOLDER } from "./mcp-proxy-env";

describe("buildProxyEnv", () => {
  it("stock deployment: region and SSM prefix, in that order, nothing else", () => {
    const env = buildProxyEnv(
      { region: "us-east-1", clientId: "c", authority: "https://issuer" },
      "coa",
    );
    expect(Object.entries(env)).toEqual([
      ["AWS_REGION", "us-east-1"],
      ["RESOURCE_PREFIX", "coa"],
    ]);
  });

  it("entry deployment: the three addresses and the CA file, no AWS settings", () => {
    const origin = "https://203.0.113.10:8443";
    const env = buildProxyEnv(
      {
        region: "cn-northwest-1",
        clientId: "coa-web",
        authority: `${origin}/idp/realms/coa`,
        mcpEndpoint: `${origin}/agentcore/mcp/`,
        entryCaCertificateUrl: `${origin}/downloads/coa-entry-ca.pem`,
      },
      "coa",
    );
    expect(env).toEqual({
      SCL_CLIENT_ID: "coa-web",
      SCL_ISSUER: `${origin}/idp/realms/coa`,
      SCL_RUNTIME_URL: `${origin}/agentcore/mcp/`,
      SCL_CA_FILE: CA_FILE_PLACEHOLDER,
    });
  });

  it("entry with a publicly trusted certificate: no CA file", () => {
    const env = buildProxyEnv(
      {
        region: "eu-west-1",
        clientId: "c",
        authority: "https://issuer",
        mcpEndpoint: "https://entry.example.com/agentcore/mcp/",
      },
      "coa",
    );
    expect(env).not.toHaveProperty("SCL_CA_FILE");
    expect(env.SCL_RUNTIME_URL).toBe(
      "https://entry.example.com/agentcore/mcp/",
    );
  });
});
