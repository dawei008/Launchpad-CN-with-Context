import { describe, expect, it } from "vitest";

import fixture from "../../../backend/tests/fixtures/data_identity_refusals.json";
import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { DATA_IDENTITY_REASONS, dataIdentityRefusal } from "./data-identity";

/**
 * A data tool call that named no person. The texts
 * are the ones the backend freezes from the real refusals
 * (`backend/tests/fixtures/data_identity_refusals.json`: the gateway half by
 * `tests/coa_delegation/test_refusal_words.py`, COA's half by
 * `integration/tests/test_data_identity_refusal_words.py`) — as the console gets them, cut
 * to 256 characters. None is written by hand here.
 */
describe("dataIdentityRefusal", () => {
  it.each(Object.entries(fixture.gateway))("reads the gateway's refusal: %s", (reason, row) => {
    expect(dataIdentityRefusal(row.tool_result)).toBe(reason);
    expect(dataIdentityRefusal(row.policy_denied_reason)).toBe(reason);
  });

  it.each(Object.entries(fixture.coa))("reads COA's own refusal: %s", (reason, row) => {
    expect(dataIdentityRefusal(row.tool_result)).toBe(reason);
    expect(dataIdentityRefusal(row.text)).toBe(reason);
  });

  it("still reads the one the verification met after the hub cut it short", () => {
    const row = fixture.coa.unsupported_runtime;
    expect(row.tool_result).not.toContain("Harness"); // the advice itself is past the cut
    expect(dataIdentityRefusal(row.tool_result)).toBe("unsupported_runtime");
  });

  it("has a sentence in both languages for every reason either side names, and for no other", () => {
    const named = [...new Set([...Object.keys(fixture.gateway), ...Object.keys(fixture.coa)])].sort();
    expect([...DATA_IDENTITY_REASONS].sort()).toEqual(named);
    expect(Object.keys(zh.v2.chat.dataIdentity.reason).sort()).toEqual(named);
    expect(Object.keys(en.v2.chat.dataIdentity.reason).sort()).toEqual(named);
  });

  it("reads a refusal written before the reason word existed, or with a word it does not know, as not stated", () => {
    // texts without a reason word: COA's, and the interceptor's inside the gateway's denial
    expect(dataIdentityRefusal("Error executing tool list_metrics: coa.identity.no_user: this call names no user, and this endpoint reads data only as the person a call is made for (this agent's runtime cannot carry a person's identity)")).toBe("not_stated");
    expect(dataIdentityRefusal("Tool execution failed: Tool Execution Denied: Tool call not allowed due to policy enforcement [coa_identity_required: this call to the data service is made for a person but carries no token of that person (the console issued none for this turn)]")).toBe("not_stated");
    expect(dataIdentityRefusal("coa.identity.no_user: no data was read (reason: a_later_word). …")).toBe("not_stated");
  });

  it("is not every failed tool call", () => {
    expect(dataIdentityRefusal(undefined)).toBeNull();
    expect(dataIdentityRefusal("")).toBeNull();
    expect(dataIdentityRefusal("Error executing tool query: coa.identity.not_authorized: the user may not do this in this data domain")).toBeNull();
    expect(dataIdentityRefusal("Error executing tool query: coa.identity.token_expired: the user token has expired")).toBeNull();
    expect(dataIdentityRefusal("Tool execution failed: Tool Execution Denied: Tool call not allowed due to policy enforcement [Policy evaluation denied due to pol_0a1b2c3d4e5f]")).toBeNull();
    expect(dataIdentityRefusal("Tool Execution Denied: Tool call not allowed due to policy enforcement [principal_invalid:expired]")).toBeNull();
    // another code that merely begins like one of the two
    expect(dataIdentityRefusal("coa.identity.no_user_grant: …")).toBeNull();
    expect(dataIdentityRefusal("xcoa_identity_required_later: …")).toBeNull();
  });
});

// A data tool TRIED in the console and refused for the same want (`POST /api/tools/call`,
// 403 / 503 `gateway.data_identity_required`, `detail.reason`): whatever shows that error
// reads the Chat notice's own sentence for the reason — one set of sentences, not a second.
describe("the console's copy for a tried data tool that named no person", () => {
  it.each(["en", "zh-CN"] as const)("is the Chat notice's sentence for the reason (%s)", async (language) => {
    const { default: i18n } = await import("../i18n");
    const { localizedMessage } = await import("./api");
    const before = i18n.language;
    await i18n.changeLanguage(language);
    try {
      for (const reason of DATA_IDENTITY_REASONS) {
        const shown = localizedMessage("gateway.data_identity_required", "the server's English", { reason, tool: "coa___query" });
        const sentence = i18n.t(`v2.chat.dataIdentity.reason.${reason}`);
        expect(sentence).not.toContain("dataIdentity");
        expect(shown).toBe(sentence);
      }
    } finally {
      await i18n.changeLanguage(before);
    }
  });
});
