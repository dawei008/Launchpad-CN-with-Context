// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { LIST_RESPONSE } from "../app-types/query-trace.fixtures";
import { LocaleProvider } from "../i18n/LocaleProvider";

const invokeMock = vi.fn();
vi.mock("@utils/invoke-agentcore", async (orig) => {
  const actual = await orig<typeof import("@utils/invoke-agentcore")>();
  return { ...actual, invokeAgentCore: (o: unknown) => invokeMock(o) };
});

const NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c";
let mockNamespace = {
  current: { namespaceId: NS, name: "retail", displayName: "Retail Demo" },
  namespaceId: NS,
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
  unavailable: undefined,
};
vi.mock("@components/NamespaceProvider", () => ({
  useCurrentNamespace: () => mockNamespace,
}));

// What the navigation's scopeOnly question answered for this namespace. The
// page reads it before it asks for the list.
let mockAccess: { scope: "namespace" | "own" | undefined; settled: boolean } = {
  scope: "namespace",
  settled: true,
};
vi.mock("@api-hooks/use-query-traces", async (orig) => {
  const actual = await orig<typeof import("@api-hooks/use-query-traces")>();
  return { ...actual, useQueryTraceScopeState: () => mockAccess };
});

import { filtersFromDraft, QueryHistory } from "./QueryHistory";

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

const NOW = new Date("2026-11-30T12:00:00.000Z");
const ITEM = (LIST_RESPONSE.items as Record<string, unknown>[])[0];

function page(overrides: Record<string, unknown> = {}) {
  return { ...LIST_RESPONSE, ...overrides };
}

function item(n: number, overrides: Record<string, unknown> = {}) {
  return {
    ...ITEM,
    requestId: `req-${n}`,
    question: `question ${n}`,
    ...overrides,
  };
}

function serverError(error: string, statusCode: number, extra = {}) {
  return { error, message: "fixed text", requestId: "r", statusCode, ...extra };
}

function payloads(): Record<string, unknown>[] {
  return invokeMock.mock.calls.map(
    (c) => (c[0] as { payload: Record<string, unknown> }).payload,
  );
}

function lastPayload(): Record<string, unknown> {
  return payloads().at(-1)!;
}

/** Where a followed link landed: the path and the query string. */
function Arrived() {
  const location = useLocation();
  return (
    <div data-testid="arrived">
      DETAIL {location.pathname}
      {location.search}
    </div>
  );
}

function renderPage() {
  return render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={CTX}>
        <MemoryRouter initialEntries={["/query-history"]}>
          <Routes>
            <Route path="/query-history" element={<QueryHistory />} />
            <Route
              path="/query-history/:namespaceId/:requestId"
              element={<Arrived />}
            />
            <Route path="/playground" element={<div>PLAYGROUND</div>} />
          </Routes>
        </MemoryRouter>
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
}

async function renderLoaded() {
  const view = renderPage();
  await screen.findByTestId("query-history-summary");
  return view;
}

function selectByValue(testId: string, value: string) {
  const select = createWrapper().findSelect(`[data-testid="${testId}"]`)!;
  act(() => select.openDropdown());
  act(() => select.selectOptionByValue(value));
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  invokeMock.mockReset();
  invokeMock.mockResolvedValue(page());
  mockAccess = { scope: "namespace", settled: true };
  mockNamespace = {
    current: { namespaceId: NS, name: "retail", displayName: "Retail Demo" },
    namespaceId: NS,
    namespaces: [],
    setNamespace: vi.fn(),
    isLoading: false,
    unavailable: undefined,
  };
});

afterEach(() => {
  vi.useRealTimers();
});

describe("QueryHistory — first request", () => {
  it("asks for the last 24 hours of the current namespace, 50 per page", async () => {
    await renderLoaded();
    expect(invokeMock).toHaveBeenCalledTimes(1);
    expect(lastPayload()).toEqual({
      action: "listQueryTraces",
      namespace: NS,
      from: "2026-11-29T12:00:00.000Z",
      to: "2026-11-30T12:00:00.000Z",
      limit: 50,
      nextToken: null,
      profile: {},
    });
  });

  it("calls the deployment's serve endpoint, and passes no sign-in settings along", async () => {
    await renderLoaded();
    expect(invokeMock.mock.calls[0][0]).toMatchObject({
      queryEndpoint: CTX.agentCoreEndpoint,
    });
    expect(invokeMock.mock.calls[0][0]).not.toHaveProperty("oidcConfig");
  });

  it("makes no request without a namespace", () => {
    mockNamespace = { ...mockNamespace, namespaceId: "", current: undefined! };
    renderPage();
    expect(
      screen.getByText("Please select or create a namespace first."),
    ).toBeInTheDocument();
    expect(invokeMock).not.toHaveBeenCalled();
  });
});

describe("QueryHistory — list rendering (contract example §4.2)", () => {
  it("shows the row with human labels for the enumerations", async () => {
    await renderLoaded();
    const table = createWrapper().findTable()!;
    expect(table.findRows()).toHaveLength(1);
    const row = table.findRows()[0].getElement();
    expect(row).toHaveTextContent("上个月各地区的退货率是多少？");
    expect(row).toHaveTextContent("MCP (an Agent, as the asker)");
    expect(row).toHaveTextContent("Tier 2 — NL→SQL");
    expect(row).toHaveTextContent("Answered");
    expect(row).toHaveTextContent("3,412 ms");
    // scope "namespace": the asker is shown; a service identity by a label
    // in front of its id, not as a bare id.
    expect(row).toHaveTextContent(
      "Service identity 9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    );
    expect(
      screen.getByRole("columnheader", { name: "Asked by" }),
    ).toBeInTheDocument();
  });

  it("links the question to that row's record: request id and the row's ts", async () => {
    await renderLoaded();
    const link = screen.getByRole("link", {
      name: "上个月各地区的退货率是多少？",
    });
    expect(link).toHaveAttribute(
      "href",
      `/query-history/${NS}/0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11?ts=2026-11-30T09%3A02%3A11.418Z`,
    );
    // Following it goes where the href says, the row's ts included.
    fireEvent.click(link);
    expect(await screen.findByTestId("arrived")).toHaveTextContent(
      `DETAIL /query-history/${NS}/0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11?ts=2026-11-30T09%3A02%3A11.418Z`,
    );
  });

  it("states how many records were read and how long they are kept", async () => {
    await renderLoaded();
    const summary = screen.getByTestId("query-history-summary");
    expect(summary).toHaveTextContent("1 shown, 412 records read.");
    expect(summary).toHaveTextContent(
      "More records remain in this time range.",
    );
    expect(summary).toHaveTextContent("Records are kept for 30 days.");
  });

  it("shows a long question shortened, with the full text as a tooltip", async () => {
    const long = "x".repeat(260);
    invokeMock.mockResolvedValue(
      page({ items: [item(1, { question: long })] }),
    );
    await renderLoaded();
    expect(screen.getByText(`${"x".repeat(200)}…`)).toBeInTheDocument();
    // The shown part wraps, also inside one unbroken run.
    expect(screen.getByTitle(long)).toHaveClass("coa-break-anywhere");
  });

  it("shows unknown enumeration values raw and a dash for no answering tier", async () => {
    invokeMock.mockResolvedValue(
      page({
        items: [
          item(1, {
            entry: "batch",
            answeredBy: "none",
            status: "timeout",
            errorType: "TimeoutError",
          }),
        ],
        nextToken: null,
      }),
    );
    await renderLoaded();
    const row = createWrapper().findTable()!.findRows()[0].getElement();
    expect(row).toHaveTextContent("batch");
    expect(row).toHaveTextContent("Timed out");
    expect(row).not.toHaveTextContent("No answer");
  });

  it("marks a partial Deep Reasoning answer", async () => {
    invokeMock.mockResolvedValue(
      page({
        items: [
          item(1, {
            answeredBy: "deep-reasoning",
            mode: "deep-reasoning",
            partial: true,
          }),
        ],
      }),
    );
    await renderLoaded();
    const row = createWrapper().findTable()!.findRows()[0].getElement();
    expect(row).toHaveTextContent("Deep Reasoning");
    expect(row).toHaveTextContent("Partial");
  });
});

describe("QueryHistory — each filter's request", () => {
  it.each([
    ["query-history-entry", "entry", "playground"],
    ["query-history-entry", "entry", "mcp"],
    ["query-history-entry", "entry", "mcp-service"],
    ["query-history-entry", "entry", "api"],
    ["query-history-answered-by", "answeredBy", "tier1"],
    ["query-history-answered-by", "answeredBy", "tier2-sql"],
    ["query-history-answered-by", "answeredBy", "tier2-vkg"],
    ["query-history-answered-by", "answeredBy", "tier2-sparql"],
    ["query-history-answered-by", "answeredBy", "tier3"],
    ["query-history-answered-by", "answeredBy", "deep-reasoning"],
    ["query-history-answered-by", "answeredBy", "none"],
    ["query-history-status", "status", "ok"],
    ["query-history-status", "status", "no_result"],
    ["query-history-status", "status", "denied"],
    ["query-history-status", "status", "timeout"],
    ["query-history-status", "status", "error"],
    ["query-history-status", "status", "cancelled"],
  ])("%s → %s: %s", async (testId, field, value) => {
    await renderLoaded();
    selectByValue(testId, value);
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toEqual({
      action: "listQueryTraces",
      namespace: NS,
      from: "2026-11-29T12:00:00.000Z",
      to: "2026-11-30T12:00:00.000Z",
      [field]: value,
      limit: 50,
      nextToken: null,
      profile: {},
    });
  });

  it("goes back to all when the filter is cleared", async () => {
    await renderLoaded();
    selectByValue("query-history-status", "denied");
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    selectByValue("query-history-status", "");
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(3));
    expect(lastPayload()).not.toHaveProperty("status");
  });

  it("combines filters", async () => {
    await renderLoaded();
    selectByValue("query-history-entry", "mcp-service");
    selectByValue("query-history-status", "timeout");
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(3));
    expect(lastPayload()).toMatchObject({
      entry: "mcp-service",
      status: "timeout",
    });
  });

  it("sends the trimmed text search on Search, not on every keystroke", async () => {
    await renderLoaded();
    const input = createWrapper().findInput(
      '[data-testid="query-history-question"]',
    )!;
    act(() => input.setInputValue("  退货率 "));
    expect(invokeMock).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("query-history-search"));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({ questionContains: "退货率" });
  });

  it("refuses a text search over 200 characters without calling serve", async () => {
    await renderLoaded();
    const input = createWrapper().findInput(
      '[data-testid="query-history-question"]',
    )!;
    act(() => input.setInputValue("a".repeat(201)));
    expect(
      screen.getByText("Enter at most 200 characters."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("query-history-search")).toBeDisabled();
    expect(invokeMock).toHaveBeenCalledTimes(1);
  });

  it("sends mine: true for Only my queries", async () => {
    await renderLoaded();
    const box = createWrapper().findCheckbox(
      '[data-testid="query-history-mine"]',
    )!;
    act(() => box.findNativeInput().click());
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({ mine: true });
  });

  it("sends a chosen relative time range as from / to", async () => {
    await renderLoaded();
    const picker = createWrapper().findDateRangePicker()!;
    act(() => picker.findTrigger().click());
    const dropdown = picker.findDropdown()!;
    act(() =>
      dropdown
        .findRelativeRangeRadioGroup()!
        .findInputByValue("last-7-days")!
        .click(),
    );
    act(() => dropdown.findApplyButton().click());
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({
      from: "2026-11-23T12:00:00.000Z",
      to: "2026-11-30T12:00:00.000Z",
    });
  });

  it("re-resolves the relative range against the clock on Refresh", async () => {
    await renderLoaded();
    vi.setSystemTime(new Date("2026-11-30T12:05:00.000Z"));
    fireEvent.click(screen.getByTestId("query-history-refresh"));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({
      from: "2026-11-29T12:05:00.000Z",
      to: "2026-11-30T12:05:00.000Z",
      nextToken: null,
    });
  });
});

describe("QueryHistory — a relative range is resolved again on every load", () => {
  const LATER = new Date("2026-11-30T13:00:00.000Z");
  const LATER_RANGE = {
    from: "2026-11-29T13:00:00.000Z",
    to: "2026-11-30T13:00:00.000Z",
  };

  it("after a namespace switch", async () => {
    const view = await renderLoaded();
    expect(lastPayload()).toMatchObject({
      namespace: NS,
      to: "2026-11-30T12:00:00.000Z",
    });
    // The page has been open for an hour; the admin picks another namespace.
    vi.setSystemTime(LATER);
    mockNamespace = {
      ...mockNamespace,
      namespaceId: "ns-other",
      current: {
        namespaceId: "ns-other",
        name: "other",
        displayName: "Other",
      },
    };
    view.rerender(
      <LocaleProvider>
        <RuntimeConfigContext.Provider value={CTX}>
          <MemoryRouter initialEntries={["/query-history"]}>
            <Routes>
              <Route path="/query-history" element={<QueryHistory />} />
            </Routes>
          </MemoryRouter>
        </RuntimeConfigContext.Provider>
      </LocaleProvider>,
    );
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({
      namespace: "ns-other",
      ...LATER_RANGE,
      nextToken: null,
    });
  });

  it("on Retry", async () => {
    invokeMock
      .mockResolvedValueOnce(serverError("DataSourceUnavailableError", 502))
      .mockResolvedValueOnce(page());
    renderPage();
    const retry = await screen.findByRole("button", { name: "Retry" });
    vi.setSystemTime(LATER);
    fireEvent.click(retry);
    await screen.findByTestId("query-history-summary");
    expect(lastPayload()).toMatchObject(LATER_RANGE);
  });

  it("but not for a further page of the same list", async () => {
    await renderLoaded();
    vi.setSystemTime(LATER);
    fireEvent.click(screen.getByTestId("query-history-more"));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(lastPayload()).toMatchObject({
      from: "2026-11-29T12:00:00.000Z",
      to: "2026-11-30T12:00:00.000Z",
    });
  });

  it("and an absolute range stays as typed whenever it is resolved", () => {
    const draft = {
      range: {
        type: "absolute" as const,
        startDate: "2026-11-28T00:00:00+08:00",
        endDate: "2026-11-28T23:59:59+08:00",
      },
      entry: "" as const,
      answeredBy: "" as const,
      status: "" as const,
      question: "",
      mine: false,
    };
    const typed = {
      from: "2026-11-27T16:00:00.000Z",
      to: "2026-11-28T15:59:59.000Z",
    };
    expect(filtersFromDraft(draft, NOW)).toEqual(typed);
    expect(filtersFromDraft(draft, LATER)).toEqual(typed);
  });
});

describe("QueryHistory — requests nobody waits for are aborted", () => {
  function signals(): AbortSignal[] {
    return invokeMock.mock.calls.map(
      (c) => (c[0] as { signal: AbortSignal }).signal,
    );
  }

  it("when the filters change", async () => {
    invokeMock.mockImplementation(() => new Promise(() => undefined));
    renderPage();
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(1));
    expect(signals()[0].aborted).toBe(false);
    selectByValue("query-history-status", "denied");
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(signals()[0].aborted).toBe(true);
    expect(signals()[1].aborted).toBe(false);
  });

  it("when the page is left, for the first page and for a further page", async () => {
    invokeMock
      .mockResolvedValueOnce(page({ items: [item(1)], nextToken: "t1" }))
      .mockImplementation(() => new Promise(() => undefined));
    const view = renderPage();
    await screen.findByText("question 1");
    fireEvent.click(screen.getByTestId("query-history-more"));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    expect(signals()[1].aborted).toBe(false);
    view.unmount();
    expect(signals()[1].aborted).toBe(true);
  });
});

describe("QueryHistory — Refresh", () => {
  it("reloads the list on screen and keeps the message while the typed text is too long", async () => {
    await renderLoaded();
    const input = createWrapper().findInput(
      '[data-testid="query-history-question"]',
    )!;
    act(() => input.setInputValue("a".repeat(201)));
    vi.setSystemTime(new Date("2026-11-30T12:05:00.000Z"));
    fireEvent.click(screen.getByTestId("query-history-refresh"));
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(2));
    // The applied filters are sent again, without the unsent text.
    expect(lastPayload()).not.toHaveProperty("questionContains");
    expect(lastPayload()).toMatchObject({ to: "2026-11-30T12:05:00.000Z" });
    expect(
      screen.getByText("Enter at most 200 characters."),
    ).toBeInTheDocument();
  });
});

describe("QueryHistory — the Time column", () => {
  it("says the times are local", async () => {
    await renderLoaded();
    expect(
      screen.getByRole("columnheader", { name: "Time (local)" }),
    ).toBeInTheDocument();
  });
});

describe("QueryHistory — errors are announced", () => {
  it("in a live region that is in the page before the error is", async () => {
    await renderLoaded();
    const region = document.querySelector('[aria-live="polite"]');
    expect(region).not.toBeNull();
    expect(region).toBeEmptyDOMElement();
    invokeMock.mockResolvedValue(
      serverError("DataSourceUnavailableError", 502),
    );
    fireEvent.click(screen.getByTestId("query-history-refresh"));
    const alert = await screen.findByTestId("query-history-error");
    expect(region).toContainElement(alert);
  });
});

describe("QueryHistory — paging", () => {
  it("sends the token with the same range and filters, and appends the page", async () => {
    invokeMock
      .mockResolvedValueOnce(page({ items: [item(1)], nextToken: "t1" }))
      .mockResolvedValueOnce(page({ items: [item(2)], nextToken: "t2" }))
      .mockResolvedValueOnce(
        page({ items: [item(3)], nextToken: null, scanned: 7 }),
      );
    renderPage();
    await screen.findByText("question 1");
    // A status filter restarts the list.
    selectByValue("query-history-status", "ok");
    await screen.findByText("question 2");
    // Time passes; the next page must still carry the range of this list.
    vi.setSystemTime(new Date("2026-11-30T13:00:00.000Z"));
    fireEvent.click(screen.getByTestId("query-history-more"));
    await screen.findByText("question 3");

    expect(payloads()[2]).toEqual({
      ...payloads()[1],
      nextToken: "t2",
    });
    expect(payloads()[1]).toMatchObject({ status: "ok", nextToken: null });
    expect(screen.getByText("question 2")).toBeInTheDocument();
    expect(screen.queryByText("question 1")).toBeNull();
    // Finished: no button, and the read counts of both pages add up.
    expect(screen.queryByTestId("query-history-more")).toBeNull();
    const summary = screen.getByTestId("query-history-summary");
    expect(summary).toHaveTextContent("2 shown, 419 records read.");
    expect(summary).toHaveTextContent("End of this time range.");
  });

  it("labels the button Load more when rows are shown", async () => {
    await renderLoaded();
    expect(screen.getByTestId("query-history-more")).toHaveTextContent(
      "Load more",
    );
  });
});

describe("QueryHistory — a response that arrives after the filters changed", () => {
  it("is dropped: the list shows the answer to the current filters", async () => {
    let releaseFirst: (value: unknown) => void = () => undefined;
    invokeMock
      .mockImplementationOnce(
        () => new Promise((resolve) => (releaseFirst = resolve)),
      )
      .mockResolvedValueOnce(page({ items: [item(2)], nextToken: null }));
    renderPage();
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(1));
    selectByValue("query-history-status", "denied");
    await screen.findByText("question 2");
    await act(async () => {
      releaseFirst(page({ items: [item(1)] }));
    });
    expect(screen.queryByText("question 1")).toBeNull();
    expect(screen.getByText("question 2")).toBeInTheDocument();
  });
});

describe("QueryHistory — an empty page that still has a token", () => {
  it("says the search is not finished and offers to keep searching", async () => {
    invokeMock.mockResolvedValue(
      page({ items: [], nextToken: "t1", scanned: 2000 }),
    );
    await renderLoaded();
    expect(
      screen.getByTestId("query-history-still-searching"),
    ).toHaveTextContent(
      "No match in the 2000 records searched so far. The search is not finished.",
    );
    expect(screen.queryByTestId("query-history-empty")).toBeNull();
    expect(
      screen.queryByText("No queries match in this time range."),
    ).toBeNull();
    expect(screen.getByTestId("query-history-more")).toHaveTextContent(
      "Keep searching",
    );
  });

  it("keeps searching page after page until the token is null", async () => {
    invokeMock
      .mockResolvedValueOnce(
        page({ items: [], nextToken: "t1", scanned: 2000 }),
      )
      .mockResolvedValueOnce(
        page({ items: [], nextToken: "t2", scanned: 2000 }),
      )
      .mockResolvedValueOnce(
        page({ items: [], nextToken: null, scanned: 300 }),
      );
    await renderLoaded();

    fireEvent.click(screen.getByTestId("query-history-more"));
    await waitFor(() =>
      expect(
        screen.getByTestId("query-history-still-searching"),
      ).toHaveTextContent("No match in the 4000 records"),
    );
    expect(lastPayload()).toMatchObject({ nextToken: "t1" });
    expect(screen.queryByTestId("query-history-empty")).toBeNull();

    fireEvent.click(screen.getByTestId("query-history-more"));
    expect(await screen.findByTestId("query-history-empty")).toHaveTextContent(
      "No queries match in this time range.",
    );
    expect(lastPayload()).toMatchObject({ nextToken: "t2" });
    expect(screen.queryByTestId("query-history-more")).toBeNull();
    expect(screen.getByTestId("query-history-summary")).toHaveTextContent(
      "0 shown, 4300 records read.",
    );
  });

  it("shows no results only when the token is null", async () => {
    invokeMock.mockResolvedValue(page({ items: [], nextToken: null }));
    await renderLoaded();
    expect(screen.getByTestId("query-history-empty")).toHaveTextContent(
      "No queries match in this time range.",
    );
    expect(screen.queryByTestId("query-history-more")).toBeNull();
  });
});

describe("QueryHistory — errors of the contract", () => {
  const cases: Array<[string, unknown, string, boolean]> = [
    [
      "400 ValidationError",
      serverError("ValidationError", 400, {
        details: [{ field: "from", type: "malformed" }],
      }),
      "The request was not accepted: from is not valid.",
      false,
    ],
    [
      "400 ValidationError on nextToken",
      serverError("ValidationError", 400, {
        details: [{ field: "nextToken", type: "malformed" }],
      }),
      "This position in the list is no longer valid. Refresh the list.",
      false,
    ],
    [
      "401 Unauthorized",
      serverError("Unauthorized", 401),
      "Your session has expired. Sign in again.",
      false,
    ],
    [
      "403 AccessDeniedError",
      serverError("AccessDeniedError", 403),
      "You do not have access to the query history of this namespace.",
      false,
    ],
    [
      "404 NamespaceNotFoundError",
      serverError("NamespaceNotFoundError", 404),
      "This namespace does not exist.",
      false,
    ],
    [
      "404 QueryTraceHistoryDisabled",
      serverError("QueryTraceHistoryDisabled", 404),
      "Query history is turned off in this deployment.",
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
    [
      "an unknown error that is the caller's",
      serverError("Mystery", 400),
      "The server returned an unexpected response.",
      false,
    ],
    [
      "500 InternalError while serve starts (not in the contract)",
      serverError("InternalError", 500),
      "The server returned an unexpected response.",
      true,
    ],
    [
      "503 InternalError while serve is not ready",
      serverError("InternalError", 503),
      "The server returned an unexpected response.",
      true,
    ],
  ];

  it.each(cases)("%s", async (_name, body, text, retryable) => {
    invokeMock.mockResolvedValue(body);
    renderPage();
    const alert = await screen.findByTestId("query-history-error");
    expect(alert).toHaveTextContent(text);
    // The server's own message is never shown.
    expect(alert).not.toHaveTextContent("fixed text");
    expect(
      screen.queryByText("No queries match in this time range."),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" }) !== null).toBe(
      retryable,
    );
  });

  it("retries the first page with the same filters", async () => {
    invokeMock
      .mockResolvedValueOnce(serverError("DataSourceUnavailableError", 502))
      .mockResolvedValueOnce(page());
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await screen.findByTestId("query-history-summary");
    expect(payloads()[1]).toEqual(payloads()[0]);
    expect(screen.queryByTestId("query-history-error")).toBeNull();
  });

  it("keeps the rows and retries the same page when a later page fails", async () => {
    invokeMock
      .mockResolvedValueOnce(page({ items: [item(1)], nextToken: "t1" }))
      .mockResolvedValueOnce(serverError("DataSourceUnavailableError", 502))
      .mockResolvedValueOnce(page({ items: [item(2)], nextToken: null }));
    renderPage();
    await screen.findByText("question 1");
    fireEvent.click(screen.getByTestId("query-history-more"));
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await screen.findByText("question 2");
    expect(screen.getByText("question 1")).toBeInTheDocument();
    expect(payloads()[2]).toEqual(payloads()[1]);
    expect(payloads()[2]).toMatchObject({ nextToken: "t1" });
  });
});

describe("QueryHistory — a caller who may only see their own queries", () => {
  // such a caller gets the list, not a paragraph: they can find a question they asked
  it("lists their own queries, without a column or a filter about who asked", async () => {
    mockAccess = { scope: "own", settled: true };
    invokeMock.mockResolvedValue(
      page({
        items: [item(1), item(2)],
        nextToken: null,
        scanned: 2,
        scope: "own",
      }),
    );
    renderPage();
    expect(await screen.findByText("question 1")).toBeInTheDocument();
    expect(screen.getByText("question 2")).toBeInTheDocument();
    expect(screen.getByTestId("query-history-own-note")).toHaveTextContent(
      "These are the questions you asked in this namespace. The queries of everyone in it are for platform administrators and its owners and maintainers.",
    );
    // Whose queries they are needs no saying, and cannot be narrowed further.
    expect(screen.queryByTestId("query-history-mine")).toBeNull();
    expect(
      screen.queryByRole("columnheader", { name: "Asked by" }),
    ).toBeNull();
    // The filters work on one's own list as on anyone's.
    expect(screen.getByTestId("query-history-search")).toBeInTheDocument();
    expect(screen.queryByTestId("query-history-own-scope")).toBeNull();
  });

  it("says where to start when they have asked nothing yet", async () => {
    mockAccess = { scope: "own", settled: true };
    invokeMock.mockResolvedValue(
      page({ items: [], nextToken: null, scanned: 0, scope: "own" }),
    );
    renderPage();
    expect(await screen.findByTestId("query-history-empty")).toHaveTextContent(
      "You have asked nothing in this namespace in this time range. Ask a question in the Playground and it will be listed here.",
    );
  });

  it("waits for the scope answer before showing or asking anything", async () => {
    mockAccess = { scope: undefined, settled: false };
    renderPage();
    expect(screen.getByText("Checking your access")).toBeInTheDocument();
    expect(screen.queryByTestId("query-history-search")).toBeNull();
    await new Promise((r) => setTimeout(r, 20));
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it("asks for the list when the scope question failed, and reports the list's own error", async () => {
    mockAccess = { scope: undefined, settled: true };
    invokeMock.mockResolvedValue(serverError("AccessDeniedError", 403));
    renderPage();
    expect(await screen.findByTestId("query-history-error")).toHaveTextContent(
      "You do not have access to the query history of this namespace.",
    );
  });

  it("follows the list's own answer when the scope question failed", async () => {
    mockAccess = { scope: undefined, settled: true };
    invokeMock.mockResolvedValue(
      page({ items: [item(1)], nextToken: null, scanned: 1, scope: "own" }),
    );
    renderPage();
    expect(await screen.findByText("question 1")).toBeInTheDocument();
    expect(screen.getByTestId("query-history-own-note")).toBeInTheDocument();
    expect(screen.queryByTestId("query-history-mine")).toBeNull();
  });
});
