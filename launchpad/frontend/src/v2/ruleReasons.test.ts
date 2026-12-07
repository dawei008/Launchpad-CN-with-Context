import i18next from "i18next";
import { beforeAll, describe, expect, it } from "vitest";

import fixture from "../../../backend/tests/fixtures/rule_reasons.json";
import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { reasonText } from "./ruleReasons";

/**
 * Next to the judges' reasons the
 * Chinese console must not show the fixed English sentences of the evaluation engine — rows a
 * rule decided, without a judge. The fixture is what the engine writes
 * (`backend/tests/evaluation/test_rule_reasons.py` keeps it so).
 */
const REASONS: Record<string, string> = fixture.reasons;

beforeAll(async () => {
  await i18next.init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});

const say = (lang: string, text: string | null) => reasonText(i18next.getFixedT(lang), text);

describe("the engine's own reasons", () => {
  it("are said in Chinese", () => {
    expect(say("zh-CN", REASONS.empty_answer_bottom)).toBe("这一轮的最终回答是空的：没有调用评委，按固定规则计为量表的最低一档。");
    expect(say("zh-CN", REASONS.empty_answer_not_judged)).toBe("这一轮的最终回答是空的，这个评委没有可评的内容：按固定规则不评。");
    expect(say("zh-CN", REASONS.no_expected_trajectory)).toBe("这个场景没有填期望的工具轨迹。");
    expect(say("zh-CN", REASONS.trajectory_matched_exact))
      .toBe("完全顺序：期望的 2 个工具匹配到 2 个。实际调用：kb_search, send_mail。期望：kb_search, send_mail。");
    expect(say("zh-CN", REASONS.trajectory_matched_in_order))
      .toBe("有序：期望的 2 个工具匹配到 0 个。实际调用：lookup。期望：kb_search, send_mail。");
    expect(say("zh-CN", REASONS.trajectory_matched_any_order))
      .toBe("任意顺序：期望的 1 个工具匹配到 0 个。实际调用：无。期望：kb_search。");
    expect(say("zh-CN", REASONS.trajectory_none_expected)).toBe("完全顺序：期望不调用任何工具。实际调用：kb_search。");
    expect(say("zh-CN", REASONS.trajectory_none_expected_none_called)).toBe("任意顺序：期望不调用任何工具。实际调用：无。");
  });

  it.each(Object.entries(REASONS))("%s is recognised in both languages", (_name, sentence) => {
    for (const lang of ["zh-CN", "en"]) {
      const said = say(lang, sentence);
      expect(said).not.toBe(sentence);
      expect(said).not.toMatch(/v2\.ruleReason|\{\{|actual=|expected=|in_order|any_order/);
    }
    // nothing of the English sentence is left in Chinese but the names of the tools
    expect(say("zh-CN", sentence)!.replace(/kb_search|send_mail|lookup/g, "")).not.toMatch(/[A-Za-z]{3,}/);
  });

  it("an empty answer's sentence is recognised with and without the reference an older engine ended it with", () => {
    for (const stored of [REASONS.empty_answer_bottom, REASONS.empty_answer_not_judged]) {
      const plain = stored.replace(/ \(deterministic rule[^)]*\)$/, " (deterministic rule)");
      const older = plain.replace(/\)$/, ", some-reference-9)");
      expect(plain).toMatch(/ \(deterministic rule\)$/);
      expect(say("zh-CN", plain)).toBe(say("zh-CN", stored));
      expect(say("zh-CN", older)).toBe(say("zh-CN", stored));
      expect(say("zh-CN", plain)).not.toBe(plain);
    }
  });

  it("stay English in English, in plain words", () => {
    expect(say("en", REASONS.trajectory_matched_in_order))
      .toBe("In order: 0 of 2 expected tools matched. Called: lookup. Expected: kb_search, send_mail.");
    expect(say("en", REASONS.empty_answer_bottom))
      .toBe("The turn's final answer is empty: no judge was asked, and a fixed rule scored it at the bottom of the scale.");
  });
});

describe("any other text", () => {
  it.each([
    "The answer cites the 2025 policy, which the reference does not mention.",
    "回答没有引用知识库里的条款。",
    "exact: 1/2 expected tools matched",       // not the engine's whole sentence
    "no expected trajectory",
    "",
  ])("is shown as it came: %s", (text) => {
    expect(say("zh-CN", text)).toBe(text);
    expect(say("en", text)).toBe(text);
  });

  it("no text stays no text", () => {
    expect(say("zh-CN", null)).toBeNull();
  });
});
