// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { DataSource, KBDocument } from "../../../lib/knowledgeBases";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { SourcePanel } from "./KbDocuments";

/** A document between its first and last ingestion slice is
 *  listed `INDEXING` — the console says 「索引中」 / "Indexing"; the other statuses are worded too. */

const documents = vi.fn<() => Promise<{ documents: KBDocument[]; next_token: string | null }>>();

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, v2KnowledgeApi: { ...actual.v2KnowledgeApi, documents: () => documents() } };
});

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
});

const source = { ds_id: "DS1", name: "DS1", status: "AVAILABLE", bucket: "bkt", prefix: "kb/KB1/DS1/" } as DataSource;

function doc(name: string, status: string): KBDocument {
  return { name, uri: `s3://bkt/kb/KB1/DS1/${name}`, status, status_reason: null, indexed_at: null, size_bytes: 10, uploaded_at: null } as KBDocument;
}

describe("document status labels", () => {
  // every status is worded, in both languages
  it.each([
    ["en", "Indexing", "Indexed", "Failed"],
    ["zh-CN", "索引中", "已索引", "失败"],
  ])("labels every document status in %s", async (lng, label, indexed, failed) => {
    await i18next.changeLanguage(lng);
    documents.mockResolvedValue({ documents: [doc("a.md", "INDEXING"), doc("b.md", "INDEXED"), doc("c.md", "FAILED")], next_token: null });
    render(<SourcePanel kbId="KB1" source={source} />);
    await waitFor(() => expect(screen.getByTestId("v2-kb-docs").textContent).toContain("a.md"));
    const table = screen.getByTestId("v2-kb-docs").textContent ?? "";
    expect(table).toContain(label);
    expect(table).toContain(indexed);
    expect(table).toContain(failed);
    // the rows only (the en header reads "INDEXED AT")
    const rows = screen.getByTestId("v2-kb-docs").querySelector("tbody")?.textContent ?? "";
    for (const raw of ["INDEXING", "INDEXED", "FAILED"]) expect(rows).not.toContain(raw);
  });
});

/**
 * After a file is added the documents need no refresh by hand, and the source row above
 * does not keep saying 启动中 once the documents read 已索引: the panel reads its documents
 * again whenever the source's latest ingestion job changes, and its own 刷新 also asks the
 * page to read the source row again.
 */
describe("the documents follow the ingestion job", () => {
  const withJob = (status: string, jobId = "ij-1"): DataSource =>
    ({ ...source, ingestion_jobs: [{ job_id: jobId, status, started_at: "2026-12-04T00:07:20+08:00" }] }) as DataSource;

  it("reads the documents again when the job finishes, without a click", async () => {
    documents.mockReset();
    documents.mockResolvedValueOnce({ documents: [doc("c.md", "INDEXING")], next_token: null });
    documents.mockResolvedValue({ documents: [doc("c.md", "INDEXED")], next_token: null });
    const view = render(<SourcePanel kbId="KB1" source={withJob("STARTING")} />);
    await waitFor(() => expect(screen.getByTestId("v2-kb-docs").textContent).toContain("Indexing"));
    expect(documents).toHaveBeenCalledTimes(1);
    // the page's poll sees the job done and hands the panel the new source
    view.rerender(<SourcePanel kbId="KB1" source={withJob("COMPLETE")} />);
    await waitFor(() => expect(screen.getByTestId("v2-kb-docs").textContent).toContain("Indexed"));
    expect(documents).toHaveBeenCalledTimes(2);
    // nothing changed → no further read
    view.rerender(<SourcePanel kbId="KB1" source={withJob("COMPLETE")} />);
    await new Promise((r) => setTimeout(r, 20));
    expect(documents).toHaveBeenCalledTimes(2);
  });

  it("reads them again when a new job starts (a file was added)", async () => {
    documents.mockReset();
    documents.mockResolvedValue({ documents: [doc("a.md", "INDEXED")], next_token: null });
    const view = render(<SourcePanel kbId="KB1" source={withJob("COMPLETE")} />);
    await waitFor(() => expect(documents).toHaveBeenCalledTimes(1));
    view.rerender(<SourcePanel kbId="KB1" source={withJob("STARTING", "ij-2")} />);
    await waitFor(() => expect(documents).toHaveBeenCalledTimes(2));
  });

  it("its own refresh also asks the page to read the source row again", async () => {
    documents.mockReset();
    documents.mockResolvedValue({ documents: [doc("a.md", "INDEXED")], next_token: null });
    const onRefresh = vi.fn();
    render(<SourcePanel kbId="KB1" source={withJob("STARTING")} onRefresh={onRefresh} />);
    await waitFor(() => expect(documents).toHaveBeenCalledTimes(1));
    screen.getByTestId("v2-kb-docs-refresh").click();
    await waitFor(() => expect(documents).toHaveBeenCalledTimes(2));
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });
});
