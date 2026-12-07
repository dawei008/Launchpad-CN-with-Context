// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";

import i18n from "../i18n";
import en from "../locales/en/common.json";
import zhCN from "../locales/zh-CN/common.json";
import { localizedMessage } from "./api";

/**
 * A feature that needs a model role and finds none is refused before it does anything, with
 * 422 `model.default_unset` and `detail.role` — the code of every "no model named
 * and no default chosen" refusal; the ones without a role keep their sentence. The console says which role in the words
 * of the Model roles tab, in the reader's language — never the back end's English sentence.
 */

const ENGLISH = "the Memory extraction model role has no model and neither has the Agent default role it follows";

afterEach(async () => {
  await i18n.changeLanguage("en");
});

describe("model.default_unset names the role as the Model roles tab does", () => {
  it.each(["judge", "memory_extract", "agent_default"] as const)("%s, in Chinese", async (role) => {
    await i18n.changeLanguage("zh-CN");
    const said = localizedMessage("model.default_unset", ENGLISH, { role, follows: "agent_default" });
    const label = zhCN.modelProviders.roles.role[role].label;
    expect(said).toContain(`给“${label}”指定模型`);
    expect(said).toContain("配置中心 → 模型 → 模型角色");
    expect(said).not.toContain("{{");
    expect(said).not.toContain(ENGLISH);
  });

  it("keeps the sentence about choosing a model where the refusal names no role", async () => {
    await i18n.changeLanguage("zh-CN");
    const said = localizedMessage("model.default_unset", "model_id: no model was named …", undefined);
    expect(said).toBe(zhCN.apiErrors["model.default_unset"]);
    expect(said).toContain("配置中心 → 模型 → 模型角色"); // the path in the navigation
  });

  it("in English", () => {
    const said = localizedMessage("model.default_unset", ENGLISH, { role: "judge", follows: "agent_default" });
    expect(said).toContain(`“${en.modelProviders.roles.role.judge.label}”`);
    expect(said).toContain("Model roles");
  });
});
