// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest";

import i18n from "../i18n";
import { localizedMessage } from "./api";

/**
 * What a person reads when a recommendation route refuses: the console's own sentence for
 * the code, in the reader's language, with the names the answer's `detail` carries — never
 * the backend's English on a Chinese page. (That every code the routes raise has such a
 * sentence is held by the backend's scan, `test_recommendation_refusal_words.py`.)
 */

afterEach(async () => {
  await i18n.changeLanguage("en");
});

const BACKEND = "Builtin.Correctness cannot be a recommendation's optimization target: it needs dataset ground truth";

describe("a refusal of the recommendation routes", () => {
  it("is said in Chinese, naming the evaluator the answer names", async () => {
    await i18n.changeLanguage("zh-CN");
    const said = localizedMessage("recommendation.evaluator_ground_truth", BACKEND, { evaluator: "Builtin.Correctness", reason: "ground_truth" });
    expect(said).toBe("Builtin.Correctness 不能作为优化目标：它需要数据集的参考答案，而优化建议读取的链路不带参考答案。请换一个评估器。");
  });

  it("is the console's English sentence on the English console", () => {
    const said = localizedMessage("recommendation.provider_disabled", "the harness_optimizer provider is disabled in this workspace (Settings…)", { provider: "harness_optimizer" });
    expect(said).toBe("The harness_optimizer optimizer is not enabled in this workspace. Choose another optimizer, or ask an administrator to enable it.");
  });

  it("is not thrown off by a status in the answer", async () => {
    await i18n.changeLanguage("zh-CN");
    expect(localizedMessage("recommendation.agent_not_active", "the agent must be active…", { status: "deploying" }))
      .toBe("Agent 要处于运行中才能发布新版本。请等它部署完成，或先把它修好。");
    expect(localizedMessage("recommendation.not_completed", "…", { status: "IN_PROGRESS" })).toMatch(/还没有生成出提示词/);
  });

  it("stays the backend's sentence for a code the console has no words for", () => {
    expect(localizedMessage("recommendation.something_new", "a sentence from the backend")).toBe("a sentence from the backend");
  });
});
