// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it } from "vitest";

import type { MemoryOverview, MemoryStrategy } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { OverviewTab } from "./OverviewTab";

/**
 * The long-term tab says the three built-in strategies in the console's language, and so
 * does the overview's "长期记忆策略" table — never the backend's names ("Semantic facts /
 * User preferences / Session summaries").
 */

const strategy = (over: Partial<MemoryStrategy>): MemoryStrategy => ({
  strategy_id: "semantic",
  name: "Semantic facts",
  description: null,
  type: "SEMANTIC",
  status: "ACTIVE",
  namespaces: [],
  namespace_templates: ["/facts/{actorId}"],
  created_at: null,
  updated_at: null,
  ...over,
});

const overview = (strategies: MemoryStrategy[]): MemoryOverview =>
  ({
    configured: true,
    memory: { id: "mem-1", name: "mem", status: "ACTIVE", event_expiry_days: 30 },
    strategies,
    actor_count: 0,
    actor_count_truncated: false,
    other_memories: [],
  }) as unknown as MemoryOverview;

const BUILT_IN = [
  strategy({}),
  strategy({ strategy_id: "user_preference", name: "User preferences", type: "USER_PREFERENCE" }),
  strategy({ strategy_id: "summarization", name: "Session summaries", type: "SUMMARIZATION" }),
];

function renderOverview(strategies: MemoryStrategy[]) {
  render(
    <MemoryRouter>
      <OverviewTab overview={overview(strategies)} onReload={() => undefined} />
    </MemoryRouter>,
  );
  return screen.getByTestId("v2-memory-strategies");
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN",
    fallbackLng: "en",
    resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

describe("the overview's strategy table names the built-in strategies in the console's language", () => {
  it("says 语义事实 / 用户偏好 / 会话摘要 in Chinese", async () => {
    await i18next.changeLanguage("zh-CN");
    const table = renderOverview(BUILT_IN);
    for (const said of ["语义事实", "用户偏好", "会话摘要"]) expect(table.textContent).toContain(said);
    for (const name of ["Semantic facts", "User preferences", "Session summaries"]) expect(table.textContent).not.toContain(name);
    // the id stays what it is: it is what a namespace and the API are written with
    expect(table.textContent).toContain("ID: user_preference");
  });

  it("keeps the English names in English", async () => {
    await i18next.changeLanguage("en");
    const table = renderOverview(BUILT_IN);
    for (const name of ["Semantic facts", "User preferences", "Session summaries"]) expect(table.textContent).toContain(name);
  });

  it("keeps the given name of a strategy it has no word for, and a dash for none", async () => {
    await i18next.changeLanguage("zh-CN");
    const table = renderOverview([
      strategy({ strategy_id: "team_notes", name: "Team notes", type: "CUSTOM" }),
      strategy({ strategy_id: null, name: null, type: "CUSTOM" }),
    ]);
    expect(table.textContent).toContain("Team notes");
    expect(table.textContent).toContain("—");
  });
});
