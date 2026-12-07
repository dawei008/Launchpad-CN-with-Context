// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { MemoryRecord } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { LongTermTab } from "./LongTermTab";
import { recordState, strategyDisplayName } from "./common";

/**
 * the long-term tab hides superseded records by default; the
 * "Show superseded" toggle re-lists with `include_superseded` and a State column.
 */

const ACTOR = "agent1__river";
const rec = (over: Partial<MemoryRecord>): MemoryRecord => ({
  record_id: "r1",
  text: "User works at Globex",
  structured: null,
  raw_text: "User works at Globex",
  strategy_id: "semantic",
  namespaces: [`/facts/${ACTOR}`],
  created_at: "2026-10-18T12:00:00Z",
  score: null,
  metadata: {},
  ...over,
});

// what the listing says about deleting; a test flips it
let canDelete = true;
const memoryRecordDelete = vi.fn(async (recordId: string, actorId: string) => ({
  record_id: recordId, actor_id: actorId, namespace: null, strategy_id: null, deleted: true,
}));
// the actor's newest extraction jobs and whether any record exists; a test sets them
let jobs: { status: string; failure_code?: string }[] = [];
let noRecords = false;
const memoryRecords = vi.fn(async (params: { include_superseded?: boolean }) => ({
  namespace: `/facts/${ACTOR}`,
  next_token: null,
  can_delete: canDelete,
  items: noRecords ? [] : params.include_superseded
    ? [rec({ active: true }), rec({ record_id: "r0", text: "User works at Acme", superseded_by: "r1", active: false })]
    : [rec({ active: true })],
}));

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      memoryNamespaces: vi.fn(async () => ({
        items: [
          {
            strategy_id: "semantic",
            strategy_name: "Semantic facts",
            strategy_type: "SEMANTIC",
            template: "/facts/{actorId}",
            namespace: `/facts/${ACTOR}`,
            resolvable: true,
            prefix: false,
          },
        ],
      })),
      memoryRecords: (params: { include_superseded?: boolean }) => memoryRecords(params),
      memoryRecordDelete: (recordId: string, actorId: string) => memoryRecordDelete(recordId, actorId),
      memoryExtractionJobs: async () => ({ items: jobs, next_token: null }),
    },
  };
});
vi.mock("../../hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../hooks")>()),
  useV2Toast: () => () => undefined,
}));

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en",
    fallbackLng: "en",
    resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

afterEach(async () => {
  cleanup();
  await i18next.changeLanguage("en");
  canDelete = true;
  jobs = [];
  noRecords = false;
  memoryRecordDelete.mockClear();
});

const tab = () => (
  <LongTermTab
    actors={{ items: [], token: null, loading: false, error: null, loadMore: () => undefined, reload: () => undefined }}
    strategies={[]}
    actorId={ACTOR}
    strategyId="semantic"
    onSelectActor={() => undefined}
    onSelectStrategy={() => undefined}
  />
);

describe("LongTermTab delete follows the server's word", () => {
  it("deletes a record the listing says is the caller's to delete", async () => {
    render(tab());
    await screen.findByText("User works at Globex");
    const button = screen.getByTestId("v2-memory-record-delete-r1") as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    fireEvent.click(button);
    fireEvent.click(await screen.findByTestId("v2-confirm-ok"));
    await waitFor(() => expect(memoryRecordDelete).toHaveBeenCalledWith("r1", ACTOR));
  });

  it("shows the action disabled, with the reason, where the caller may not delete", async () => {
    canDelete = false;
    render(tab());
    await screen.findByText("User works at Globex");
    const button = screen.getByTestId("v2-memory-record-delete-r1") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.title).toBe(en.memoryPage.long.deleteNotYours);
    fireEvent.click(button);
    expect(screen.queryByTestId("v2-confirm-ok")).toBeNull();
    // the record's detail carries the same disabled action
    fireEvent.click(screen.getByText("User works at Globex"));
    const inDrawer = (await screen.findByTestId("v2-memory-record-delete")) as HTMLButtonElement;
    expect(inDrawer.disabled).toBe(true);
    expect(inDrawer.title).toBe(en.memoryPage.long.deleteNotYours);
    expect(memoryRecordDelete).not.toHaveBeenCalled();
  });
});

describe("LongTermTab show-superseded toggle", () => {
  it("lists active records only, then the superseded ones with their state", async () => {
    render(
      <LongTermTab
        actors={{ items: [], token: null, loading: false, error: null, loadMore: () => undefined, reload: () => undefined }}
        strategies={[]}
        actorId={ACTOR}
        strategyId="semantic"
        onSelectActor={() => undefined}
        onSelectStrategy={() => undefined}
      />,
    );
    await screen.findByText("User works at Globex");
    expect(memoryRecords).toHaveBeenLastCalledWith(expect.objectContaining({ include_superseded: false }));
    expect(screen.queryByText("User works at Acme")).toBeNull();
    expect(screen.queryByText("Superseded")).toBeNull();

    fireEvent.click(screen.getByTestId("v2-memory-show-superseded"));
    await screen.findByText("User works at Acme");
    expect(memoryRecords).toHaveBeenLastCalledWith(expect.objectContaining({ include_superseded: true }));
    await waitFor(() => expect(screen.getByText("Superseded")).toBeTruthy());
    expect(screen.getByText("Active")).toBeTruthy();
  });

  it("derives the state from the op-history fields; a legacy record is active", () => {
    expect(recordState(rec({}))).toBe("active");
    expect(recordState(rec({ superseded_by: "x" }))).toBe("superseded");
    expect(recordState(rec({ deleted_at: "2026-10-18T00:00:00Z" }))).toBe("deleted");
    expect(recordState(rec({ expired_at: "2026-10-18T00:00:00Z" }))).toBe("expired");
  });
});

/**
 * "Semantic facts / User preferences / Session summaries" are the backend's names
 * for its three built-in strategies. The strategy picker says them in the console's
 * language, as the overview tab does;
 * a strategy the console has no word for keeps the name it came with.
 */
describe("LongTermTab names the built-in strategies in the console's language", () => {
  it("says 语义事实 for the semantic strategy in the picker and on the records", async () => {
    await i18next.changeLanguage("zh-CN");
    render(
      <LongTermTab
        actors={{ items: [], token: null, loading: false, error: null, loadMore: () => undefined, reload: () => undefined }}
        strategies={[]}
        actorId={ACTOR}
        strategyId="semantic"
        onSelectActor={() => undefined}
        onSelectStrategy={() => undefined}
      />,
    );
    await screen.findByText("User works at Globex");
    const picker = screen.getByTestId("v2-memory-strategy");
    expect(picker.textContent).toContain("语义事实");
    expect(document.body.textContent).not.toContain("Semantic facts");
  });

  it("keeps the given name of a strategy it has no word for", () => {
    expect(strategyDisplayName(i18next.t, "custom_notes", "Team notes")).toBe("Team notes");
    expect(strategyDisplayName(i18next.t, "semantic", "Semantic facts")).toBe("Semantic facts");
  });
});

describe("LongTermTab says why nothing was extracted", () => {
  it("names the reason when the newest extraction failed, instead of asking to wait", async () => {
    await i18next.changeLanguage("zh-CN");
    noRecords = true;
    // the turns before long-term memory was switched on are SKIPPED and say nothing
    jobs = [{ status: "FAILED", failure_code: "model_resolution" }, { status: "SKIPPED" }];
    render(tab());
    const notice = await screen.findByTestId("v2-memory-extraction-failed");
    expect(notice.textContent).toContain(zh.memoryPage.long.extractionFailed.model_resolution);
    expect(notice.textContent).toContain("记忆抽取");
    expect(await screen.findByText(zh.memoryPage.long.noRecords)).toBeTruthy();
    expect(screen.queryByText(zh.memoryPage.long.pendingExtraction)).toBeNull();
  });

  it("says a failure it has no words for without printing the job's own text", async () => {
    noRecords = true;
    jobs = [{ status: "FAILED", failure_code: "something_new" }];
    render(tab());
    const notice = await screen.findByTestId("v2-memory-extraction-failed");
    expect(notice.textContent).toBe(en.memoryPage.long.extractionFailed.other);
  });

  it.each([
    ["no job yet", []],
    ["the newest job completed", [{ status: "COMPLETED" }, { status: "FAILED", failure_code: "model_resolution" }]],
    ["only skipped jobs", [{ status: "SKIPPED" }]],
  ])("keeps the wait message when %s", async (_name, list) => {
    noRecords = true;
    jobs = list;
    render(tab());
    expect(await screen.findByText(en.memoryPage.long.pendingExtraction)).toBeTruthy();
    expect(screen.queryByTestId("v2-memory-extraction-failed")).toBeNull();
  });
});
