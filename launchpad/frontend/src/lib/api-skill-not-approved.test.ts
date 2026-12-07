// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import en from "../locales/en/common.json";
import zhCN from "../locales/zh-CN/common.json";
import { api, ApiError, localizedMessage } from "./api";

/**
 * An Agent attaches only published Registry skills: the server
 * refuses a publish that names another one with 422 `agent.skill_not_approved` and says in
 * `detail` which skill and what state its record is in. The console's copy for this code
 * is not one fixed sentence: it names the skill and has a sentence per state — with the
 * Registry's own word for the state and what to do about it — in the reader's language.
 */

const REFUSAL = {
  code: "agent.skill_not_approved",
  message: "skills: skill 'notes-writer' is PENDING_APPROVAL in the Registry, not APPROVED",
  detail: {
    field: "skills",
    value: "s3://bucket/skills/notes-writer/",
    kind: "skill",
    skill: "notes-writer",
    status: "PENDING_APPROVAL",
    record_id: "rec-1",
    decided_by: "administrator",
    how_to_fix: "ask a console administrator to approve it",
  },
};

const refused = () =>
  new Response(JSON.stringify(REFUSAL), { status: 422, headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(refused()));
});

afterEach(async () => {
  vi.unstubAllGlobals();
  await i18n.changeLanguage("en");
});

function localizedMessageIn(language: string, detail: Record<string, string>): string {
  const before = i18n.language;
  void i18n.changeLanguage(language);
  try {
    return localizedMessage("agent.skill_not_approved", "fallback", detail);
  } finally {
    void i18n.changeLanguage(before);
  }
}

async function publishRefusal(): Promise<ApiError> {
  const error = await api.createAgent({} as never).then(
    () => null,
    (e: unknown) => e,
  );
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe("a publish refused for a skill that is not published", () => {
  it("names the skill, its state in the Registry's word, and who decides — in English", async () => {
    const error = await publishRefusal();
    expect(error.code).toBe("agent.skill_not_approved");
    expect(error.message).toContain("“notes-writer”");
    expect(error.message).toContain(`“${en.v2.registry.status.PENDING_APPROVAL}”`);
    expect(error.message).toContain("console administrator");
    expect(error.message).not.toMatch(/\{\{|PENDING_APPROVAL/);
    expect(error.detail).toEqual(REFUSAL.detail);
  });

  it("and in Chinese", async () => {
    await i18n.changeLanguage("zh-CN");
    const error = await publishRefusal();
    expect(error.message).toContain("“notes-writer”");
    expect(error.message).toContain(`“${zhCN.v2.registry.status.PENDING_APPROVAL}”`);
    expect(error.message).toContain("管理员");
    expect(error.message).not.toMatch(/\{\{|PENDING_APPROVAL/);
  });

  it.each(["DRAFT", "PENDING_APPROVAL", "REJECTED", "DEPRECATED"] as const)(
    "has its own copy for %s, with the Registry's word for it, in both locales",
    (status) => {
      for (const [language, catalogue] of [["en", en], ["zh-CN", zhCN]] as const) {
        const text = localizedMessageIn(language, { skill: "x", status });
        expect(text).toBe(catalogue.apiErrors[`agent.skill_not_approved_${status}`].replace("{{skill}}", "x"));
        expect(text).toContain(`“${catalogue.v2.registry.status[status]}”`);
        expect(text).not.toBe(localizedMessageIn(language, { skill: "x" }));
      }
    },
  );

  it("a state the console has no copy for reads as the general sentence", () => {
    for (const [language, catalogue] of [["en", en], ["zh-CN", zhCN]] as const) {
      const general = catalogue.apiErrors["agent.skill_not_approved"].replace("{{skill}}", "x");
      expect(localizedMessageIn(language, { skill: "x", status: "SOMETHING_NEW" })).toBe(general);
      expect(localizedMessageIn(language, { skill: "x" })).toBe(general);
      expect(general).toContain(`“${catalogue.v2.registry.status.APPROVED}”`);
    }
  });

  it("a value that looks like a nested key is shown as text, never resolved", () => {
    const text = localizedMessage("agent.skill_not_approved", "fallback", {
      skill: "$t(apiErrors.network)",
      status: "DRAFT",
    });
    expect(text).toContain("$t(apiErrors.network)");
    expect(text).not.toContain(en.apiErrors.network);
  });

  it("a copy that names nothing reads the same with or without a detail", () => {
    const fixed = en.apiErrors["agent.reference_missing"];
    expect(localizedMessage("agent.reference_missing", "fallback")).toBe(fixed);
    expect(localizedMessage("agent.reference_missing", "fallback", { field: "skills", value: 7 })).toBe(fixed);
    expect(localizedMessage("agent.reference_missing", "fallback", ["a"])).toBe(fixed);
    expect(localizedMessage("no.such.code", "fallback", { skill: "x" })).toBe("fallback");
  });
});
