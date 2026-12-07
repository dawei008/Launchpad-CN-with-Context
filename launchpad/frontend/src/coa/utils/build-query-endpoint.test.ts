// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { buildQueryEndpoint } from "./build-query-endpoint";

describe("buildQueryEndpoint", () => {
  const arn =
    "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa-serve-abc123";

  it("is agentCoreEndpoint of the runtime configuration", () => {
    const here = "https://203.0.113.10:8443/api/coa/agentcore/serve/";
    expect(buildQueryEndpoint({ agentCoreEndpoint: here })).toBe(here);
  });

  it("is never an address derived from a runtime ARN", () => {
    // Such an address is another host: a question, with whatever authorizes it, would
    // leave this origin.
    const stale = { region: "cn-northwest-1", serveRuntimeArn: arn };
    expect(buildQueryEndpoint(stale)).toBeUndefined();
    expect(
      buildQueryEndpoint({ ...stale, agentCoreEndpoint: "" }),
    ).toBeUndefined();
  });

  it("returns undefined without a context", () => {
    expect(buildQueryEndpoint(undefined)).toBeUndefined();
    expect(buildQueryEndpoint({})).toBeUndefined();
  });
});
