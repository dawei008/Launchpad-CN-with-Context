// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import {
  resolveOriginPath,
  resolveRuntimeEndpoints,
  resolveShownAddress,
} from "./runtime-endpoints";

const ORIGIN = "https://203.0.113.10:8443";

describe("resolveOriginPath: an address a request goes to", () => {
  it("makes a path on this origin absolute", () => {
    expect(resolveOriginPath("/api/coa/data", ORIGIN)).toBe(
      `${ORIGIN}/api/coa/data`,
    );
    expect(resolveOriginPath("/api/coa/agentcore/serve/", ORIGIN)).toBe(
      `${ORIGIN}/api/coa/agentcore/serve/`,
    );
  });

  it.each([
    ["an absolute address of another host", "https://evil.example/api"],
    ["an absolute address of THIS origin", `${ORIGIN}/api/coa/data`],
    ["a protocol-relative address", "//evil.example/api"],
    ["a backslash a browser reads as a slash", "/\\evil.example/api"],
    ["a relative path", "api/coa/data"],
    ["an empty string", ""],
    ["plain http on localhost", "http://localhost:8080/api"],
    ["a javascript: address", "javascript:alert(1)"],
    ["not a string", 42],
    ["nothing", undefined],
    ["null", null],
  ])("drops %s", (_label, value) => {
    expect(resolveOriginPath(value, ORIGIN)).toBeUndefined();
  });
});

describe("resolveShownAddress: an address that is only shown", () => {
  it("keeps an absolute https address of another host as it is", () => {
    expect(
      resolveShownAddress("https://203.0.113.20:8443/agentcore/mcp/", ORIGIN),
    ).toBe("https://203.0.113.20:8443/agentcore/mcp/");
  });

  it("makes a path on this origin absolute", () => {
    expect(resolveShownAddress("/agentcore/mcp/", ORIGIN)).toBe(
      `${ORIGIN}/agentcore/mcp/`,
    );
  });

  it.each([
    "http://203.0.113.20/agentcore/mcp/",
    "https://user:secret@203.0.113.20/agentcore/mcp/",
    "//evil.example/mcp",
    "javascript:alert(1)",
    "agentcore/mcp/",
    "",
    7,
  ])("drops %s", (value) => {
    expect(resolveShownAddress(value, ORIGIN)).toBeUndefined();
  });
});

describe("resolveRuntimeEndpoints", () => {
  const HOST = {
    region: "cn-northwest-1",
    apiEndpoint: "/api/coa/data",
    agentCoreEndpoint: "/api/coa/agentcore/serve/",
    entryCaCertificateUrl: "/downloads/coa-entry-ca.pem",
    mcpEndpoint: "https://203.0.113.20:8443/agentcore/mcp/",
    authority: "https://203.0.113.20:8443/idp/realms/platform",
    clientId: "coa-web",
  };

  it("resolves the file the console's host generates", () => {
    expect(resolveRuntimeEndpoints(HOST, ORIGIN)).toEqual({
      ...HOST,
      apiEndpoint: `${ORIGIN}/api/coa/data`,
      agentCoreEndpoint: `${ORIGIN}/api/coa/agentcore/serve/`,
      entryCaCertificateUrl: `${ORIGIN}/downloads/coa-entry-ca.pem`,
    });
  });

  it.each(["apiEndpoint", "agentCoreEndpoint", "entryCaCertificateUrl"])(
    "drops %s when it is not a path on this origin: nothing is requested there",
    (key) => {
      for (const value of [
        "https://evil.example/x",
        `${ORIGIN}/x`,
        "//evil.example/x",
        "x",
        42,
      ]) {
        const resolved = resolveRuntimeEndpoints(
          { ...HOST, [key]: value },
          ORIGIN,
        );
        expect(resolved).not.toHaveProperty(key);
      }
    },
  );

  it("drops a serve runtime ARN from the configuration", () => {
    const resolved = resolveRuntimeEndpoints(
      {
        ...HOST,
        serveRuntimeArn:
          "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/s",
      },
      ORIGIN,
    );
    expect(resolved).not.toHaveProperty("serveRuntimeArn");
  });

  it("leaves a file without endpoints as it is, and does not modify its argument", () => {
    const bare = { region: "cn-northwest-1" };
    expect(resolveRuntimeEndpoints(bare, ORIGIN)).toEqual(bare);
    const copy = { ...HOST };
    resolveRuntimeEndpoints(HOST, ORIGIN);
    expect(HOST).toEqual(copy);
  });
});
