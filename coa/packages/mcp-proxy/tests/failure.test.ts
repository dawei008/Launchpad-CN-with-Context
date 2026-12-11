// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import { BRIEF, describeFailure, detailOf } from "../src/failure.js";

const withCode = (code: string, message = `connect ${code} 203.0.113.10:8443`) =>
  Object.assign(new Error(message), { code });

describe("describeFailure", () => {
  it.each([
    ["ECONNREFUSED", BRIEF.refused],
    ["ETIMEDOUT", BRIEF.timeout],
    ["ENOTFOUND", BRIEF.name],
    ["EAI_AGAIN", BRIEF.name],
    ["ECONNRESET", BRIEF.cut],
    ["UNABLE_TO_VERIFY_LEAF_SIGNATURE", BRIEF.certificate],
    ["DEPTH_ZERO_SELF_SIGNED_CERT", BRIEF.certificate],
    ["SELF_SIGNED_CERT_IN_CHAIN", BRIEF.certificate],
    ["ERR_TLS_CERT_ALTNAME_INVALID", BRIEF.certificate],
    ["CERT_HAS_EXPIRED", BRIEF.certificate],
    ["EWHATEVER", BRIEF.other],
  ])("%s", (code, brief) => {
    expect(describeFailure(withCode(code))).toEqual(brief);
  });

  it("reads fetch's cause and an aborted signal", () => {
    expect(describeFailure(new TypeError("fetch failed", { cause: withCode("ECONNREFUSED") }))).toEqual(BRIEF.refused);
    expect(describeFailure(Object.assign(new Error("aborted"), { name: "TimeoutError" }))).toEqual(BRIEF.timeout);
    expect(describeFailure(new Error("no connection within 10 s"))).toEqual(BRIEF.timeout);
    expect(describeFailure("nonsense")).toEqual(BRIEF.other);
  });

  it("never puts the error's text, with its address, into what the client reads", () => {
    for (const brief of Object.values(BRIEF)) expect(`${brief.zh}${brief.en}`).not.toMatch(/\d+\.\d+|:\d/);
    expect(detailOf(new TypeError("fetch failed", { cause: withCode("ECONNREFUSED") }))).toContain("203.0.113.10:8443");
  });
});
