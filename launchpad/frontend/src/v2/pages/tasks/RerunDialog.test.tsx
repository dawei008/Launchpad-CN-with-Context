// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { ScorecardAgent, ScorecardRun } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { V2ToastProvider } from "../../ui";
import { RerunDialog } from "./RerunDialog";
import { defaultRunName } from "./runName";

const rerun = vi.hoisted(() => vi.fn());

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api, rerunEvaluationRun: rerun, v2Evaluators: () => Promise.resolve([]) } };
});

const agent = { key: "agent-a", agent_id: "agent-a", name: "aftersales", method: "harness", log_source: null, deleted: false, current_seq: 3, versions: [] } as ScorecardAgent;
const source = {
  id: "run-1", name: "first run", agent_key: "agent-a", status: "completed", error: null, created_at: null, updated_at: null,
  evaluators: ["Builtin.Helpfulness"], scores: [], sessions: 4, scope: "window", dataset_name: "window:24h", dataset_version: null,
  benchmark: { kind: "window", label: "24h", size: null }, snapshot: null, created_by_name: null,
} as unknown as ScorecardRun;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  rerun.mockReset();
  rerun.mockImplementation((_id: string, body: { name: string }) => Promise.resolve({ id: "run-2", name: body.name }));
});
afterEach(cleanup);

function open() {
  render(
    <MemoryRouter>
      <V2ToastProvider>
        <RerunDialog agent={agent} source={source} onClose={() => undefined} onStarted={() => undefined} />
      </V2ToastProvider>
    </MemoryRouter>,
  );
  return screen.getByTestId("v2-scorecard-rerun-name") as HTMLInputElement;
}

describe("the name of a re-run", () => {
  it("is an empty box that shows the default name in grey", () => {
    const box = open();
    expect(box.value).toBe("");
    expect(box.placeholder).toBe(defaultRunName(i18next.t, "24h", 3));
    expect(box.placeholder).toMatch(/ · #3 · \d\d-\d\d$/);
  });

  it("is what was typed, not the default with the typing after it", async () => {
    const box = open();
    await userEvent.setup().type(box, "after the prompt change");
    fireEvent.click(screen.getByTestId("v2-scorecard-rerun-confirm"));
    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(1));
    expect(rerun.mock.calls[0][1]).toEqual({ name: "after the prompt change" });
  });

  it("is the default name when the box is left empty or holds only spaces", async () => {
    const box = open();
    fireEvent.change(box, { target: { value: "   " } });
    fireEvent.click(screen.getByTestId("v2-scorecard-rerun-confirm"));
    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(1));
    expect(rerun.mock.calls[0][1]).toEqual({ name: box.placeholder });
    expect(screen.queryByText(en.v2.tasks.errName)).toBeNull();
  });

  it("says so under the box, in both languages", async () => {
    open();
    expect(screen.getByText(en.v2.scorecard.rerun.nameHint)).toBeTruthy();
    expect(zh.v2.scorecard.rerun.nameHint).toMatch(/默认名/);
  });
});

describe("the name of a run nobody named", () => {
  it("says what it ran on, the Agent's version and the day, within the backend's limit", () => {
    expect(defaultRunName(i18next.t, "售后黄金测试", 3)).toMatch(/^售后黄金测试 · #3 · \d\d-\d\d$/);
    expect(defaultRunName(i18next.t, "售后黄金测试", null)).toMatch(/^售后黄金测试 · \d\d-\d\d$/);
    expect(defaultRunName(i18next.t, "x".repeat(100), 3).length).toBe(64);
  });
});
