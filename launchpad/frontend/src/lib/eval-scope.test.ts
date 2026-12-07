import i18next from "i18next";
import { beforeAll, describe, expect, it } from "vitest";

import en from "../locales/en/common.json";
import zhCN from "../locales/zh-CN/common.json";
import { scopedFigure } from "./eval-scope";
import { serviceDetailText } from "./service-detail";

const i18n = i18next.createInstance();

beforeAll(async () => {
  await i18n.init({
    lng: "en",
    fallbackLng: "en",
    resources: { en: { common: en }, "zh-CN": { common: zhCN } },
    defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

/** A figure over evaluations says which evaluations it covers — the server names the scope. */
describe("scopedFigure", () => {
  it("prints a member's scope in front of the figure", () => {
    const t = i18n.getFixedT("en");
    expect(scopedFigure(t, "own", "3 runs")).toBe("evaluations you can open · 3 runs");
    expect(scopedFigure(i18n.getFixedT("zh-CN"), "own", "3 次运行")).toBe("你可查看的评估 · 3 次运行");
  });

  it("prints an administrator's scope in front of the figure", () => {
    expect(scopedFigure(i18n.getFixedT("en"), "environment", "15 runs")).toBe("whole workspace · 15 runs");
    expect(scopedFigure(i18n.getFixedT("zh-CN"), "environment", "15 次运行")).toBe("本环境全部评估 · 15 次运行");
  });

  it("leaves the text alone when the server names no scope (an older server), and never invents one", () => {
    const t = i18n.getFixedT("en");
    expect(scopedFigure(t, undefined, "3 runs")).toBe("3 runs");
    expect(scopedFigure(t, null, "3 runs")).toBe("3 runs");
    expect(scopedFigure(t, "everybody" as never, "3 runs")).toBe("3 runs");
  });

  it("the service row's evaluation detail carries the scope too", () => {
    const detail = { gateway: "", memory: "", registry: "", observability: "", evaluation: { runs: 15, pass_rate: 0.85 } };
    expect(serviceDetailText(i18n.getFixedT("en"), "evaluation", detail, "own")).toBe(
      "evaluations you can open · 15 runs · 85 % pass",
    );
    expect(serviceDetailText(i18n.getFixedT("zh-CN"), "evaluation", detail, "environment")).toBe(
      "本环境全部评估 · 15 次运行 · 通过率 85 %",
    );
    expect(serviceDetailText(i18n.getFixedT("en"), "evaluation", detail)).toBe("15 runs · 85 % pass");
  });
});
