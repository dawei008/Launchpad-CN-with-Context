// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../../auth/auth-context";
import type { RegistryRecordOut, RegistrySearchResult } from "../../../lib/api";
import zh from "../../../locales/zh-CN/common.json";
import { RecordList } from "./RecordList";

/**
 * A search that matches letters is not called 语义搜索.
 * The server answers which search ran (`mode`, `reason`) and how each
 * record was found; the page says exactly that — it never calls a literal search 语义.
 */
const record = (id: string, name: string, description: string): RegistryRecordOut => ({
  record_id: id, name, description, type: "AGENT_SKILLS", status: "APPROVED", status_reason: null,
  version: "1.0.0-skill", created_at: "2026-12-03T00:00:00Z", updated_at: "2026-12-03T00:00:00Z",
  created_by: "u-bob", created_by_name: "bob",
});
const SKILL: RegistryRecordOut = {
  ...record("r1", "notice-rewriter", "把一句通知改写成‘青禾体’公文"),
  descriptors: { agentSkills: { skillDefinition: { inlineContent: JSON.stringify({ name: "notice-rewriter", version: "0.1.0" }) } } },
};
const OTHER = record("r2", "expense-report-writer", "Draft expense reports");
let ANSWER: RegistrySearchResult;
const asked: string[] = [];

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      registryRecords: () => Promise.resolve({ records: [SKILL, OTHER] }),
      registryDiscoverable: () => Promise.resolve({ records: [], count: 0 }),
      registrySearch: (q: string) => {
        asked.push(q);
        return Promise.resolve(ANSWER);
      },
    },
  };
});

const AUTH: AuthContextValue = {
  authRequired: true, username: "bob", userId: "u-bob", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => true, logout: async () => undefined,
};

async function searchFor(q: string) {
  render(
    <AuthContext.Provider value={AUTH}>
      <MemoryRouter initialEntries={["/v2/registry?status=all"]}>
        <RecordList />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
  await waitFor(() => expect(screen.getByTestId("v2-registry-open-r1")).toBeTruthy());
  fireEvent.change(screen.getByTestId("v2-registry-search"), { target: { value: q } });
  fireEvent.click(screen.getByTestId("v2-registry-search-run"));
  await waitFor(() => expect(screen.getByTestId("v2-registry-search-summary")).toBeTruthy());
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "zh-CN", resources: { "zh-CN": { common: zh } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
afterEach(() => {
  cleanup();
  asked.length = 0;
});

describe("catalogue search says which search ran", () => {
  it("a paraphrase: the record found by meaning is listed with its similarity", async () => {
    ANSWER = {
      mode: "semantic", reason: null, keyword_count: 0, semantic_count: 2,
      records: [{ ...SKILL, match: "semantic", score: 0.8123 }, { ...OTHER, match: "semantic", score: 0.2 }],
    };
    await searchFor("改写公文");
    expect(asked).toEqual(["改写公文"]);
    const summary = screen.getByTestId("v2-registry-search-summary").textContent ?? "";
    expect(summary).toContain("改写公文");
    expect(summary).toContain("字面命中 0 条");
    expect(summary).toContain("语义相近 2 条");
    expect(screen.getByTestId("v2-registry-match-r1").textContent).toContain("语义相近");
    expect(screen.getByTestId("v2-registry-match-r1").textContent).toContain("0.81");
    // nearest first, as the server ordered them
    const names = screen.getAllByTestId(/^v2-registry-open-/).map((el) => el.textContent);
    expect(names).toEqual(["notice-rewriter", "expense-report-writer"]);
  });

  it("a literal hit is marked as one", async () => {
    ANSWER = {
      mode: "semantic", reason: null, keyword_count: 1, semantic_count: 1,
      records: [{ ...SKILL, match: "keyword", score: null }, { ...OTHER, match: "semantic", score: 0.3 }],
    };
    await searchFor("青禾体");
    expect(screen.getByTestId("v2-registry-match-r1").textContent).toContain("字面命中");
  });

  it("without an embedding model it is called a keyword search, with what is missing", async () => {
    ANSWER = { mode: "keyword", reason: "no_embedding_model", keyword_count: 0, semantic_count: 0, records: [] };
    await searchFor("改写公文");
    const summary = screen.getByTestId("v2-registry-search-summary").textContent ?? "";
    expect(summary).toContain("关键词搜索");
    expect(summary).not.toContain("语义搜索结果");
    expect(summary).toContain("向量模型");
    expect(summary).toContain("管理员");
  });

  it("the search button names the search by what it covers, whichever search answers", () => {
    const registry = (zh as unknown as { v2: { registry: Record<string, string> } }).v2.registry;
    expect(registry.searchRun).toBe("搜索全部记录");
  });
});

describe("the list shows a skill's own version", () => {
  it("the version its package states, the record's number as the smaller line", async () => {
    render(
      <AuthContext.Provider value={AUTH}>
        <MemoryRouter initialEntries={["/v2/registry?status=all"]}>
          <RecordList />
        </MemoryRouter>
      </AuthContext.Provider>,
    );
    await waitFor(() => expect(screen.getByTestId("v2-registry-open-r1")).toBeTruthy());
    expect(screen.getByTestId("v2-registry-version-r1").textContent).toContain("0.1.0");
    expect(screen.getByTestId("v2-registry-version-r1").textContent).toContain("1.0.0-skill");
    // no package version on record: the record's number alone
    expect(screen.getByTestId("v2-registry-version-r2").textContent).toBe("1.0.0-skill");
  });
});
