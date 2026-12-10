// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import {
  DEEP_REASONING_RESPONSE,
  TIER2_SQL_RESPONSE,
  TIMEOUT_RESPONSE,
} from "../app-types/query-trace.fixtures";
import { LocaleProvider } from "../i18n/LocaleProvider";

const invokeMock = vi.fn();
vi.mock("@utils/invoke-agentcore", async (orig) => {
  const actual = await orig<typeof import("@utils/invoke-agentcore")>();
  return { ...actual, invokeAgentCore: (o: unknown) => invokeMock(o) };
});

import type { TraceStep } from "@app-types";
import { QueryTraceDetail } from "./QueryTraceDetail";
import { TraceTable } from "./TraceDetail";

const NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c";
const REQ = "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11";

const CTX = {
  region: "cn-northwest-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  agentCoreEndpoint: "https://app.example.com/agentcore/serve/",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
} as RuntimeContext;

type Wire = Record<string, unknown>;

/**
 * The example of query-trace-history.md §10.1 as a viewer without `viewSource` gets it:
 * `sql` absent, no step has `detail`, withheld names both.
 */
function withheldVariant(): Wire {
  const trace = { ...(TIER2_SQL_RESPONSE.trace as Wire) };
  delete trace.sql;
  trace.steps = (trace.steps as Wire[]).map((s) => {
    const step = { ...s };
    delete step.detail;
    return step;
  });
  return { ...TIER2_SQL_RESPONSE, trace, withheld: ["steps.detail", "sql"] };
}

function serverError(error: string, statusCode: number, extra = {}) {
  return { error, message: "fixed text", requestId: "r", statusCode, ...extra };
}

/** Lets a test move to another record, or another row of the same id. */
function Jump() {
  const navigate = useNavigate();
  return (
    <button
      onClick={() =>
        navigate(`/query-history/${NS}/${REQ}?ts=2026-11-30T08%3A00%3A00.000Z`)
      }
    >
      other row
    </button>
  );
}

function renderDetail(requestId = REQ, search = "") {
  return render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={CTX}>
        <MemoryRouter
          initialEntries={[`/query-history/${NS}/${requestId}${search}`]}
        >
          <Routes>
            <Route
              path="/query-history/:namespaceId/:requestId"
              element={
                <>
                  <Jump />
                  <QueryTraceDetail />
                </>
              }
            />
            <Route path="/query-history" element={<div>LIST</div>} />
          </Routes>
        </MemoryRouter>
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
}

beforeEach(() => {
  invokeMock.mockReset();
});

describe("QueryTraceDetail — contract example 10.1 (owner sees everything)", () => {
  beforeEach(() => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
  });

  it("asks serve for the record named in the URL", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(invokeMock).toHaveBeenCalledTimes(1);
    expect(invokeMock.mock.calls[0][0].payload).toEqual({
      action: "getQueryTrace",
      namespace: NS,
      traceRequestId: REQ,
      profile: {},
    });
  });

  it("shows question, answer preview, entry, principal, tier, status and total time", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(
      screen.getByText("上个月各地区的退货率是多少？"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("query-trace-answer")).toHaveTextContent(
      "华东 4.2%，华北 3.9%，华南 3.1%，西部 2.8%。",
    );
    expect(screen.getByText("MCP (an Agent, as the asker)")).toBeInTheDocument();
    expect(screen.getByTestId("query-trace-service-asker")).toHaveTextContent(
      "Service identity 9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    );
    expect(screen.getByText("Tier 2 — NL→SQL")).toBeInTheDocument();
    expect(screen.getByText("Answered")).toBeInTheDocument();
    expect(screen.getByText("Standard")).toBeInTheDocument();
    expect(screen.getAllByText("3,412 ms").length).toBeGreaterThan(0);
    expect(screen.getByText(REQ)).toBeInTheDocument();
  });

  it("shows the generated SQL and no SPARQL block", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.getByTestId("query-trace-sql")).toHaveTextContent(
      "SELECT r.region_name",
    );
    expect(screen.queryByTestId("query-trace-sparql")).toBeNull();
  });

  it("shows no withheld, truncated or estimated-time note", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.queryByTestId("query-trace-withheld")).toBeNull();
    expect(screen.queryByTestId("query-trace-truncated")).toBeNull();
    expect(screen.queryByTestId("timeline-estimated-note")).toBeNull();
    expect(screen.queryByTestId("timeline-deep-reasoning-note")).toBeNull();
    expect(screen.queryByText("Hidden for your role")).toBeNull();
  });

  it("lists the steps with their details in the step table", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(
      screen.getByRole("columnheader", { name: "Detail" }),
    ).toBeInTheDocument();
    const detail = screen.getByText(
      /rowCount: 4, tables: \["orders","regions"\]/,
    );
    // The whole text is in the page and may wrap, also inside one unbroken
    // run; nothing is cut at the edge.
    expect(detail).toHaveTextContent(
      'rowCount: 4, tables: ["orders","regions"], truncated: false, shot: 1, engine: athena, deterministicEmpty: false, userValueFilter: false',
    );
    expect(detail).toHaveClass("coa-break-anywhere");
  });

  it("draws one timeline row per step and highlights the answering tier", async () => {
    renderDetail();
    await screen.findByText("Summary");
    const timeline = screen.getByRole("region", { name: "Step timeline" });
    expect(within(timeline).getAllByRole("row")).toHaveLength(8); // header + 7
    expect(within(timeline).getAllByText("Answering tier")).toHaveLength(4);
    expect(screen.getByTestId("timeline-bar-5")).toHaveAttribute(
      "data-answering",
      "true",
    );
    expect(screen.getByTestId("timeline-bar-0")).not.toHaveAttribute(
      "data-answering",
    );
  });

  it("goes back to the list", async () => {
    renderDetail();
    await screen.findByText("Summary");
    fireEvent.click(screen.getByTestId("query-trace-back"));
    expect(await screen.findByText("LIST")).toBeInTheDocument();
  });

  it("shows no caller reference for a record that has none", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.queryByText("Calling agent (self-reported)")).toBeNull();
    expect(screen.queryByText("Caller's conversation")).toBeNull();
    expect(screen.queryByText("Caller's turn")).toBeNull();
  });
});

describe("QueryTraceDetail — a query a Launchpad agent made for a signed-in user", () => {
  const PERSON = "3a2b1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d";

  function recordWith(callerRef: Record<string, unknown>) {
    return {
      ...TIER2_SQL_RESPONSE,
      trace: {
        ...TIER2_SQL_RESPONSE.trace,
        entry: "mcp-service",
        principal: PERSON,
        principalLabel: "analyst@example.com",
        callerRef,
      },
    };
  }

  it("names the person, not a service identity, and shows the agent, the conversation and the turn", async () => {
    invokeMock.mockResolvedValue(
      recordWith({ agentId: "agt1f3c", sessionId: "ses_88a0", turn: "t-5c1e" }),
    );
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.getByText("MCP (an Agent, as the asker)")).toBeInTheDocument();
    expect(screen.getByText("analyst@example.com")).toHaveAttribute(
      "title",
      PERSON,
    );
    expect(screen.queryByTestId("query-trace-service-asker")).toBeNull();
    expect(
      screen.getByText("Calling agent (self-reported)"),
    ).toBeInTheDocument();
    expect(screen.getByText("agt1f3c")).toBeInTheDocument();
    expect(screen.getByText("Caller's conversation")).toBeInTheDocument();
    expect(screen.getByText("ses_88a0")).toBeInTheDocument();
    expect(screen.getByText("Caller's turn")).toBeInTheDocument();
    expect(screen.getByText("t-5c1e")).toBeInTheDocument();
  });

  it("shows a numbered turn too, and only the parts the record carries", async () => {
    invokeMock.mockResolvedValue(
      recordWith({ agentId: "hr-assistant", turn: 417 }),
    );
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.getByText("hr-assistant")).toBeInTheDocument();
    expect(screen.getByText("Caller's turn")).toBeInTheDocument();
    expect(screen.getByText("417")).toBeInTheDocument();
    expect(screen.queryByText("Caller's conversation")).toBeNull();
  });
});

describe("QueryTraceDetail — records that share a request id", () => {
  const TS = "2026-11-30T09:02:11.418Z";

  it("opened from a list row: sends the row's ts with the id", async () => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    renderDetail(REQ, `?ts=${encodeURIComponent(TS)}`);
    await screen.findByText("Summary");
    expect(invokeMock.mock.calls[0][0].payload).toEqual({
      action: "getQueryTrace",
      namespace: NS,
      traceRequestId: REQ,
      ts: TS,
      profile: {},
    });
  });

  it("opened by id alone (the Playground link, a deep link): sends no ts", async () => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    renderDetail();
    await screen.findByText("Summary");
    expect(invokeMock.mock.calls[0][0].payload).not.toHaveProperty("ts");
    expect(screen.queryByTestId("query-trace-same-id")).toBeNull();
  });

  it("loads the record again when only the ts in the URL changes", async () => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    renderDetail(REQ, `?ts=${encodeURIComponent(TS)}`);
    await screen.findByText("Summary");
    fireEvent.click(screen.getByRole("button", { name: "other row" }));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(invokeMock.mock.calls[1][0].payload).toMatchObject({
      traceRequestId: REQ,
      ts: "2026-11-30T08:00:00.000Z",
    });
  });

  it("says this is the newest of N when opened by id alone", async () => {
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      sameRequestIdCount: 3,
    });
    renderDetail();
    expect(await screen.findByTestId("query-trace-same-id")).toHaveTextContent(
      "3 records share this request ID. This is the newest; open another from the query list.",
    );
  });

  it("shows no note for a count of one", async () => {
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      sameRequestIdCount: 1,
    });
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.queryByTestId("query-trace-same-id")).toBeNull();
  });

  it("reports a malformed ts in the URL as the server's ValidationError", async () => {
    invokeMock.mockResolvedValue(
      serverError("ValidationError", 400, {
        details: [{ field: "ts", type: "datetime_format" }],
      }),
    );
    renderDetail(REQ, "?ts=yesterday");
    expect(await screen.findByTestId("query-trace-error")).toHaveTextContent(
      "The request was not accepted: ts is not valid.",
    );
    expect(invokeMock.mock.calls[0][0].payload).toMatchObject({
      ts: "yesterday",
    });
  });

  it("reports a ts that matches no record as not found", async () => {
    invokeMock.mockResolvedValue(serverError("QueryTraceNotFound", 404));
    renderDetail(REQ, `?ts=${encodeURIComponent(TS)}`);
    expect(await screen.findByTestId("query-trace-error")).toHaveTextContent(
      "This query record does not exist, has expired, or is not visible to you.",
    );
  });
});

describe("QueryTraceDetail — a request nobody waits for is aborted", () => {
  function signal(call: number): AbortSignal {
    return (invokeMock.mock.calls[call][0] as { signal: AbortSignal }).signal;
  }

  it("when the page is left", async () => {
    invokeMock.mockImplementation(() => new Promise(() => undefined));
    const view = renderDetail();
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(1));
    expect(signal(0).aborted).toBe(false);
    view.unmount();
    expect(signal(0).aborted).toBe(true);
  });

  it("when another record is opened before the answer came", async () => {
    invokeMock.mockImplementation(() => new Promise(() => undefined));
    renderDetail();
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "other row" }));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(signal(0).aborted).toBe(true);
    expect(signal(1).aborted).toBe(false);
  });
});

describe("QueryTraceDetail — a follow-up restated before it was answered", () => {
  const RESTATED = "2026 年 11 月华东区的退货率是多少？";

  it("shows what the question was restated as, under the question", async () => {
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      trace: { ...(TIER2_SQL_RESPONSE.trace as Wire), interpretedQuestion: RESTATED },
    });
    renderDetail();
    const restated = await screen.findByTestId("query-trace-restated");
    expect(restated).toHaveTextContent(RESTATED);
    expect(screen.getByText("Restated question")).toBeInTheDocument();
    // Question, then the restated question, then the answer
    const labels = ["Question", "Restated question", "Answer preview"].map((label) =>
      screen.getByText(label),
    );
    expect(
      labels[0].compareDocumentPosition(labels[1]) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      labels[1].compareDocumentPosition(labels[2]) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByTestId("query-trace-withheld")).toBeNull();
  });

  it.each([
    ["the record has none (a question that was not a follow-up)", undefined],
    ["it is empty", "  "],
    ["it is not text", 7],
  ])("shows no such row when %s", async (_why, value) => {
    const trace = { ...(TIER2_SQL_RESPONSE.trace as Wire) };
    if (value !== undefined) trace.interpretedQuestion = value;
    invokeMock.mockResolvedValue({ ...TIER2_SQL_RESPONSE, trace });
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.queryByText("Restated question")).toBeNull();
    expect(screen.queryByTestId("query-trace-restated")).toBeNull();
  });

  it("says it is hidden for a role that may not read it, and names it in the note", async () => {
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      withheld: ["interpretedQuestion"],
    });
    renderDetail();
    const note = await screen.findByTestId("query-trace-withheld");
    expect(note).toHaveTextContent("Hidden for your role: restated question.");
    const label = screen.getByText("Restated question");
    // the value next to that label is the note, not an empty cell
    expect(label.closest("dt")?.parentElement).toHaveTextContent(
      "Restated questionHidden for your role",
    );
    expect(screen.queryByTestId("query-trace-restated")).toBeNull();
    expect(screen.queryByText(RESTATED)).toBeNull();
  });
});

describe("QueryTraceDetail — withheld fields (10.1 for a viewer without viewSource)", () => {
  beforeEach(() => {
    invokeMock.mockResolvedValue(withheldVariant());
  });

  it("names what is hidden for the viewer's role", async () => {
    renderDetail();
    const note = await screen.findByTestId("query-trace-withheld");
    expect(note).toHaveTextContent(
      "Hidden for your role: step details, generated SQL.",
    );
  });

  it("shows a hidden note in place of the SQL, not an empty block", async () => {
    renderDetail();
    await screen.findByTestId("query-trace-withheld");
    const sql = screen.getByTestId("query-trace-sql");
    expect(sql).toHaveTextContent("Hidden for your role");
    expect(sql.querySelector("pre")).toBeNull();
    expect(screen.queryByText(/SELECT r\.region_name/)).toBeNull();
  });

  it("leaves the detail column out of the step table", async () => {
    renderDetail();
    await screen.findByTestId("query-trace-withheld");
    expect(screen.queryByRole("columnheader", { name: "Detail" })).toBeNull();
    // Name, status and timing are still there.
    const timeline = screen.getByRole("region", { name: "Step timeline" });
    expect(within(timeline).getAllByRole("row")).toHaveLength(8);
  });

  it("still shows what every viewer may see", async () => {
    renderDetail();
    await screen.findByTestId("query-trace-withheld");
    expect(
      screen.getByText("上个月各地区的退货率是多少？"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("query-trace-answer")).toBeInTheDocument();
  });

  it("shows a hidden note for a withheld answer preview and SPARQL", async () => {
    const body = withheldVariant();
    const trace = { ...(body.trace as Wire) };
    delete trace.answerPreview;
    invokeMock.mockResolvedValue({
      ...body,
      trace,
      withheld: ["steps.detail", "sql", "sparql", "answerPreview"],
    });
    renderDetail();
    const note = await screen.findByTestId("query-trace-withheld");
    expect(note).toHaveTextContent(
      "Hidden for your role: step details, generated SQL, generated SPARQL, answer preview.",
    );
    expect(screen.queryByTestId("query-trace-answer")).toBeNull();
    expect(screen.getByTestId("query-trace-sparql")).toHaveTextContent(
      "Hidden for your role",
    );
    // answer preview + SPARQL + SQL
    expect(screen.getAllByText("Hidden for your role")).toHaveLength(3);
  });
});

describe("QueryTraceDetail — contract example 10.2 (Deep Reasoning, a failed step)", () => {
  beforeEach(() => {
    invokeMock.mockResolvedValue(DEEP_REASONING_RESPONSE);
  });

  it("shows the mode, the asker's label, the session and the partial note", async () => {
    renderDetail("7c1d2e3f-4a5b-4c6d-8e7f-90a1b2c3d4e5");
    await screen.findByText("Summary");
    expect(screen.getAllByText("Deep Reasoning").length).toBeGreaterThan(0);
    expect(screen.getByText("analyst@example.com")).toBeInTheDocument();
    expect(screen.getByText("Playground")).toBeInTheDocument();
    expect(screen.getByText("01JDXK4T6Q8Z3M5N7P9R2S4V6W")).toBeInTheDocument();
    expect(screen.getByTestId("query-trace-partial")).toBeInTheDocument();
    expect(screen.getAllByText("31.2 s").length).toBeGreaterThan(0);
  });

  it("has no generated-statements section when there is no SQL or SPARQL", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.queryByText("Generated statements")).toBeNull();
  });

  it("explains how Deep Reasoning bars are placed and marks the failed step", async () => {
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.getByTestId("timeline-order-note")).toBeInTheDocument();
    // The answer is attributed to Deep Reasoning as a whole, in words.
    expect(
      screen.getByTestId("timeline-deep-reasoning-note"),
    ).toHaveTextContent("The answer came from Deep Reasoning as a whole");
    expect(screen.queryByText("Answering tier")).toBeNull();
    const failed = screen.getByTestId("timeline-bar-9");
    expect(failed).toHaveAttribute("data-tone", "problem");
    const row = screen.getByTestId("timeline-row-9");
    expect(row).toHaveTextContent("Nl To Sql");
    expect(row).toHaveTextContent("Error");
    expect(row).toHaveTextContent("9,871 ms");
    expect(row).toHaveTextContent("30.0 s");
  });
});

// An answer of rows is not kept in a record; how many there were is. A record
// whose status is "answered" does not say "No answer" under "Answer preview".
describe("QueryTraceDetail — an answer of rows", () => {
  function rowsAnswer(extra: Wire = {}, withheld: string[] = []) {
    const trace = { ...(TIER2_SQL_RESPONSE.trace as Wire), ...extra };
    delete trace.answerPreview;
    return { ...TIER2_SQL_RESPONSE, trace, withheld };
  }

  it("says how many rows the asker received, and that they are not kept", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    invokeMock.mockResolvedValue(rowsAnswer({ rowCount: 2 }));
    renderDetail();
    expect(await screen.findByTestId("query-trace-answer")).toHaveTextContent(
      "返回了 2 行结果。记录里不保存结果数据。",
    );
    expect(screen.queryByText("无回答")).toBeNull();
    window.localStorage.clear();
  });

  it("says so for a record from before the row count was kept", async () => {
    invokeMock.mockResolvedValue(rowsAnswer());
    renderDetail();
    expect(await screen.findByTestId("query-trace-answer")).toHaveTextContent(
      "The answer was rows of results, which the record does not keep.",
    );
    expect(screen.queryByText("No answer")).toBeNull();
  });

  it("hides the row count where the answer is hidden", async () => {
    invokeMock.mockResolvedValue(rowsAnswer({}, ["rowCount"]));
    renderDetail();
    const note = await screen.findByTestId("query-trace-withheld");
    expect(note).toHaveTextContent("Hidden for your role: row count.");
    expect(screen.queryByTestId("query-trace-answer")).toBeNull();
  });
});

describe("QueryTraceDetail — contract example 10.3 (timed out)", () => {
  it("shows the status, the error type, no answer, and the closing marker", async () => {
    invokeMock.mockResolvedValue(TIMEOUT_RESPONSE);
    renderDetail();
    await screen.findByText("Summary");
    expect(screen.getByText("TimeoutError")).toBeInTheDocument();
    expect(screen.getAllByText("Timed out").length).toBeGreaterThan(0);
    expect(screen.getAllByText("No answer")).toHaveLength(2);
    const marker = screen.getByTestId("timeline-bar-2");
    expect(marker).toHaveAttribute("data-marker", "true");
    expect(screen.getByTestId("timeline-row-2")).toHaveTextContent(
      "Query ended without an answer",
    );
    expect(screen.getByTestId("timeline-row-2")).toHaveTextContent("120.0 s");
  });
});

describe("TraceTable with its two options off (the Playground's trace page)", () => {
  const steps = (TIER2_SQL_RESPONSE.trace as { steps: TraceStep[] }).steps;

  /** Rendered HTML with the per-render ids and marks Cloudscape generates blanked. */
  function html(element: React.ReactElement): string {
    const { container, unmount } = render(
      <LocaleProvider>{element}</LocaleProvider>,
    );
    const out = container.innerHTML.replace(
      /(id|for|aria-[a-z]+|data-analytics-[a-z-]+)="[^"]*"/g,
      '$1=""',
    );
    unmount();
    return out;
  }

  it("renders the same whether the options are left out or given as false", () => {
    expect(
      html(<TraceTable trace={steps} hideDetail={false} wrapDetail={false} />),
    ).toBe(html(<TraceTable trace={steps} />));
  });

  it("does not wrap its rows: no wrapping cell, header or detail text", () => {
    const plain = html(<TraceTable trace={steps} />);
    // Cloudscape marks wrapping cells and headers with these classes.
    expect(plain).not.toMatch(/awsui_body-cell-wrap_/);
    expect(plain).not.toMatch(/awsui_header-cell-text-wrap_/);
    expect(plain).not.toContain("coa-break-anywhere");
    // A status that is told not to wrap is rendered with an ellipsis class.
    expect(plain).not.toMatch(/awsui_overflow-ellipsis_/);
    // The same table asked to wrap has all three, so the check can fail.
    const wrapped = html(<TraceTable trace={steps} wrapDetail />);
    expect(wrapped).toMatch(/awsui_body-cell-wrap_/);
    expect(wrapped).toMatch(/awsui_header-cell-text-wrap_/);
    expect(wrapped).toContain("coa-break-anywhere");
    expect(wrapped).toMatch(/awsui_overflow-ellipsis_/);
  });

  it("keeps the Detail column unless asked to leave it out", () => {
    expect(html(<TraceTable trace={steps} />)).toContain("rowCount: 4");
    expect(html(<TraceTable trace={steps} hideDetail />)).not.toContain(
      "rowCount: 4",
    );
  });
});

describe("TraceTable — the closing step of a stored record", () => {
  it.each([
    ["no_result", "No result"],
    ["cancelled", "Cancelled"],
    ["timeout", "Timed out"],
  ])("shows the query status %s as %s, not raw", (status, label) => {
    render(
      <LocaleProvider>
        <TraceTable
          trace={[{ step: "query.aborted", status, durationMs: 0 }]}
        />
      </LocaleProvider>,
    );
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText(status)).toBeNull();
  });

  // The icon follows the query's status too: a step vocabulary would give
  // "no_result" and "cancelled" the info icon.
  it.each([
    ["no_result", "stopped"],
    ["cancelled", "stopped"],
    ["timeout", "warning"],
    ["denied", "error"],
  ])("gives the query status %s the %s icon", (status, icon) => {
    const { container } = render(
      <LocaleProvider>
        <TraceTable
          trace={[{ step: "query.aborted", status, durationMs: 0 }]}
        />
      </LocaleProvider>,
    );
    const classes = [...container.querySelectorAll("[class*='awsui_status-']")]
      .map((e) => e.className)
      .join(" ");
    expect(classes).toMatch(new RegExp(`awsui_status-${icon}_`));
    if (icon !== "info") expect(classes).not.toMatch(/awsui_status-info_/);
  });

  it("leaves an ordinary step's unknown status as it was", () => {
    render(
      <LocaleProvider>
        <TraceTable
          trace={[{ step: "t1.execute", status: "no_result", durationMs: 0 }]}
        />
      </LocaleProvider>,
    );
    expect(screen.getByText("no_result")).toBeInTheDocument();
  });
});

describe("QueryTraceDetail — a denied query", () => {
  it("says step details are not stored instead of showing an empty column", async () => {
    const trace = { ...(TIMEOUT_RESPONSE.trace as Wire) };
    trace.status = "denied";
    trace.errorType = "AccessDeniedError";
    trace.steps = [
      { step: "t2.sql.authorize", status: "denied", durationMs: 12, atMs: 300 },
      { step: "query.aborted", status: "denied", durationMs: 0, atMs: 310 },
    ];
    invokeMock.mockResolvedValue({ trace, withheld: [], statusCode: 200 });
    renderDetail();
    expect(
      await screen.findByTestId("query-trace-denied-note"),
    ).toHaveTextContent(
      "Step details are not stored for a query that was denied",
    );
    expect(screen.queryByRole("columnheader", { name: "Detail" })).toBeNull();
    expect(screen.queryByTestId("query-trace-withheld")).toBeNull();
    expect(screen.getByTestId("timeline-bar-0")).toHaveAttribute(
      "data-tone",
      "problem",
    );
    expect(screen.getByTestId("timeline-row-1")).toHaveTextContent("Denied");
  });
});

describe("QueryTraceDetail — truncated records", () => {
  it("says how many steps were kept", async () => {
    const trace = {
      ...(TIER2_SQL_RESPONSE.trace as Wire),
      truncated: true,
      originalStepCount: 140,
    };
    invokeMock.mockResolvedValue({ ...TIER2_SQL_RESPONSE, trace });
    renderDetail();
    expect(
      await screen.findByTestId("query-trace-truncated"),
    ).toHaveTextContent("7 of 140 steps are kept");
  });

  it("says the record was cut when no steps were dropped", async () => {
    const trace = { ...(TIER2_SQL_RESPONSE.trace as Wire), truncated: true };
    invokeMock.mockResolvedValue({ ...TIER2_SQL_RESPONSE, trace });
    renderDetail();
    expect(
      await screen.findByTestId("query-trace-truncated"),
    ).toHaveTextContent(
      "This record was cut to fit the storage limit: details or long texts may be shortened or missing.",
    );
  });
});

describe("QueryTraceDetail — steps recorded without atMs", () => {
  it("falls back to cumulative durations and says so", async () => {
    const trace = { ...(TIER2_SQL_RESPONSE.trace as Wire) };
    trace.steps = (trace.steps as Wire[]).map((s) => {
      const step = { ...s };
      delete step.atMs;
      return step;
    });
    invokeMock.mockResolvedValue({ ...TIER2_SQL_RESPONSE, trace });
    renderDetail();
    expect(
      await screen.findByTestId("timeline-estimated-note"),
    ).toHaveTextContent("Positions are estimated");
    // t2.sql.execute: 180 + 95 + 1240 + 12 + 8 = 1,535 ms in.
    expect(screen.getByTestId("timeline-row-5")).toHaveTextContent("1,535 ms");
  });
});

describe("QueryTraceDetail — errors of the contract", () => {
  const cases: Array<[string, unknown, string, boolean]> = [
    [
      "400 ValidationError",
      serverError("ValidationError", 400, {
        details: [{ field: "traceRequestId", type: "malformed" }],
      }),
      "The request was not accepted: traceRequestId is not valid.",
      false,
    ],
    [
      "403 AccessDeniedError",
      serverError("AccessDeniedError", 403),
      "You do not have access to the query history of this namespace.",
      false,
    ],
    [
      "404 QueryTraceHistoryDisabled",
      serverError("QueryTraceHistoryDisabled", 404),
      "Query history is turned off in this deployment.",
      false,
    ],
    [
      "404 QueryTraceNotFound",
      serverError("QueryTraceNotFound", 404),
      "This query record does not exist, has expired, or is not visible to you.",
      false,
    ],
    [
      "404 NamespaceNotFoundError",
      serverError("NamespaceNotFoundError", 404),
      "This namespace does not exist.",
      false,
    ],
    [
      "502 DataSourceUnavailableError",
      serverError("DataSourceUnavailableError", 502),
      "Query history could not be read. Try again.",
      true,
    ],
    [
      "a transport failure",
      null,
      "The server could not be reached. Try again.",
      true,
    ],
  ];

  it.each(cases)("%s", async (_name, body, text, retryable) => {
    invokeMock.mockResolvedValue(body);
    renderDetail();
    const status = await screen.findByTestId("query-trace-error");
    expect(status).toHaveTextContent(text);
    expect(screen.queryByText("fixed text")).toBeNull();
    expect(screen.queryByText("Summary")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" }) !== null).toBe(
      retryable,
    );
    // The way back is always there.
    expect(screen.getByTestId("query-trace-back")).toBeInTheDocument();
  });

  it("retries after a 502", async () => {
    invokeMock
      .mockResolvedValueOnce(serverError("DataSourceUnavailableError", 502))
      .mockResolvedValueOnce(TIER2_SQL_RESPONSE);
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Summary")).toBeInTheDocument();
    expect(invokeMock).toHaveBeenCalledTimes(2);
  });
});

describe("QueryTraceDetail — Chinese", () => {
  it("renders its own copy in the selected language", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      invokeMock.mockResolvedValue(withheldVariant());
      renderDetail();
      expect(
        await screen.findByTestId("query-trace-withheld"),
      ).toHaveTextContent("对你的角色隐藏：步骤详情, 生成的 SQL。");
    } finally {
      window.localStorage.removeItem("console.language");
    }
  });
});
