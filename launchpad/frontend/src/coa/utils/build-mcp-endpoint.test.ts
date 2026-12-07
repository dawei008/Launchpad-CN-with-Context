// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, expect, it } from "vitest";
import { buildMcpEndpoint } from "./build-mcp-endpoint";

describe("buildMcpEndpoint", () => {
  const arn =
    "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/coa-mcp-abc123";

  it("builds the AgentCore invocations URL from ARN + region", () => {
    const url = buildMcpEndpoint({ region: "us-east-1", mcpRuntimeArn: arn });
    expect(url).toBe(
      `https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/${encodeURIComponent(arn)}/invocations?qualifier=DEFAULT`,
    );
  });

  it("URL-encodes the ARN so the colons/slashes are safe in the path", () => {
    const url = buildMcpEndpoint({ region: "us-east-1", mcpRuntimeArn: arn });
    expect(url).toContain(encodeURIComponent(arn));
    expect(url).not.toContain(`/runtimes/${arn}/`);
  });

  it("returns undefined when the ARN is missing", () => {
    expect(buildMcpEndpoint({ region: "us-east-1" })).toBeUndefined();
    expect(
      buildMcpEndpoint({ region: "us-east-1", mcpRuntimeArn: "" }),
    ).toBeUndefined();
  });

  it("returns undefined for undefined context", () => {
    expect(buildMcpEndpoint(undefined)).toBeUndefined();
  });

  it("rejects a malformed region (URL-injection guard)", () => {
    expect(
      buildMcpEndpoint({
        region: "evil.example.com/",
        mcpRuntimeArn: arn,
      }),
    ).toBeUndefined();
  });

  it("uses the China DNS suffix in a cn- region", () => {
    const cnArn =
      "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa-mcp-abc123";
    const url = buildMcpEndpoint({
      region: "cn-northwest-1",
      mcpRuntimeArn: cnArn,
    });
    expect(url).toBe(
      `https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/${encodeURIComponent(cnArn)}/invocations?qualifier=DEFAULT`,
    );
  });

  it("accepts other well-formed regions", () => {
    const url = buildMcpEndpoint({ region: "eu-west-1", mcpRuntimeArn: arn });
    expect(url).toContain("bedrock-agentcore.eu-west-1.amazonaws.com");
  });

  it("uses mcpEndpoint from runtime-config.json instead of the derived URL", () => {
    const viaEntry = "https://203.0.113.10:8443/agentcore/mcp/";
    expect(
      buildMcpEndpoint({ region: "cn-northwest-1", mcpEndpoint: viaEntry }),
    ).toBe(viaEntry);
    expect(
      buildMcpEndpoint({
        region: "cn-northwest-1",
        mcpRuntimeArn:
          "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/mcp-1",
        mcpEndpoint: viaEntry,
      }),
    ).toBe(viaEntry);
  });
});
