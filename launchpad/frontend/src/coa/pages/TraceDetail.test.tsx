// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { TraceDetail } from "./TraceDetail";
import type { TraceStep } from "@app-types";

const useTraceDataMock = vi.fn();
vi.mock("../api-hooks/use-trace-data", () => ({
  useTraceData: () => useTraceDataMock(),
}));

const setNamespaceMock = vi.fn();
vi.mock("../components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({
    setNamespace: setNamespaceMock,
    namespaceId: "",
    namespaces: [],
    current: undefined,
    isLoading: false,
  }),
}));

function traceData(overrides: {
  trace?: TraceStep[];
  namespace?: string;
  tier?: number;
  executionMode?: "standard" | "deep-reasoning";
}) {
  return {
    trace: overrides.trace ?? [],
    tier: overrides.tier ?? 3,
    content: "Answer",
    executionMode: overrides.executionMode,
    metadata: overrides.namespace ? { namespace: overrides.namespace } : {},
    requestId: "req-abc",
    userQuery: "What is the SLA?",
  };
}

function renderTraceDetail() {
  return render(
    <MemoryRouter initialEntries={["/playground/trace/session-1/req-abc"]}>
      <Routes>
        <Route
          path="/playground/trace/:sessionId/:requestId"
          element={<TraceDetail />}
        />
        <Route path="/playground" element={<div>PLAYGROUND</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("TraceDetail — Back to Playground", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
    setNamespaceMock.mockReset();
  });

  it("renders a back-navigation control on the success path", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [] }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(
      screen.getByRole("button", { name: /Back to Playground/i }),
    ).toBeInTheDocument();
  });

  it("preserves the namespace via setNamespace before navigating to /playground", async () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [], namespace: "insurance-prod" }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    await userEvent.click(
      screen.getByRole("button", { name: /Back to Playground/i }),
    );
    expect(setNamespaceMock).toHaveBeenCalledWith("insurance-prod");
    expect(screen.getByText("PLAYGROUND")).toBeInTheDocument();
  });

  it("navigates to /playground without setNamespace when metadata.namespace is missing", async () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [] }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    await userEvent.click(
      screen.getByRole("button", { name: /Back to Playground/i }),
    );
    expect(setNamespaceMock).not.toHaveBeenCalled();
    expect(screen.getByText("PLAYGROUND")).toBeInTheDocument();
  });
});

const NL_TO_SQL_TRACE: TraceStep[] = [
  { step: "t1.metric_match", status: "miss", durationMs: 20 },
  { step: "t2.sql.generate", status: "success", durationMs: 5800 },
  { step: "t2.sql.execute", status: "success", durationMs: 1900 },
];

const VKG_TRACE: TraceStep[] = [
  { step: "t2.vkg.translate", status: "success", durationMs: 900 },
  { step: "t2.vkg.execute", status: "success", durationMs: 700 },
];

function renderWith(data: ReturnType<typeof traceData>) {
  useTraceDataMock.mockReturnValue({
    data,
    loading: false,
    error: null,
    retry: () => {},
  });
  renderTraceDetail();
}

describe("TraceDetail — Tier outcome names the Tier 2 strategy that ran", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
  });

  it("labels an NL→SQL answer as a structured query, not ontology", () => {
    renderWith(traceData({ tier: 2, trace: NL_TO_SQL_TRACE }));
    expect(
      screen.getByText("Tier 2 — Structured Query (NL→SQL)"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Tier 2 — ontology/)).not.toBeInTheDocument();
  });

  it("labels an Ontop answer with the VKG strategy", () => {
    renderWith(traceData({ tier: 2, trace: VKG_TRACE }));
    expect(
      screen.getByText("Tier 2 — Structured Query (VKG (Ontop))"),
    ).toBeInTheDocument();
  });

  it("names both strategies when NL→SQL and VKG both ran", () => {
    renderWith(
      traceData({ tier: 2, trace: [...NL_TO_SQL_TRACE, ...VKG_TRACE] }),
    );
    expect(
      screen.getByText("Tier 2 — Structured Query (NL→SQL + VKG (Ontop))"),
    ).toBeInTheDocument();
  });

  it("keeps the Tier 1 label", () => {
    renderWith(traceData({ tier: 1 }));
    expect(screen.getByText("Tier 1 — metric")).toBeInTheDocument();
  });

  it("keeps the Tier 3 label", () => {
    renderWith(traceData({ tier: 3 }));
    expect(screen.getByText("Tier 3 — knowledge")).toBeInTheDocument();
  });

  it("labels a Deep Reasoning answer by mode, not by its tier", () => {
    renderWith(traceData({ tier: 3, executionMode: "deep-reasoning" }));
    expect(screen.getByText("Deep Reasoning")).toBeInTheDocument();
    expect(screen.queryByText("Tier 3 — knowledge")).not.toBeInTheDocument();
  });

  it("keeps the tier label for a standard-mode tier 3 answer", () => {
    renderWith(traceData({ tier: 3, executionMode: "standard" }));
    expect(screen.getByText("Tier 3 — knowledge")).toBeInTheDocument();
    expect(screen.queryByText("Deep Reasoning")).not.toBeInTheDocument();
  });
});

describe("TraceDetail — Tier outcome in Chinese", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
    window.localStorage.setItem("console.language", "zh-CN");
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  function renderChinese(data: ReturnType<typeof traceData>) {
    useTraceDataMock.mockReturnValue({
      data,
      loading: false,
      error: null,
      retry: () => {},
    });
    return render(
      <LocaleProvider>
        <MemoryRouter initialEntries={["/playground/trace/session-1/req-abc"]}>
          <Routes>
            <Route
              path="/playground/trace/:sessionId/:requestId"
              element={<TraceDetail />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>,
    );
  }

  it("names the Tier 2 strategies through the shared localized title", async () => {
    renderChinese(
      traceData({ tier: 2, trace: [...NL_TO_SQL_TRACE, ...VKG_TRACE] }),
    );
    expect(
      await screen.findByText("第 2 层（结构化查询）— NL→SQL + VKG（Ontop）"),
    ).toBeInTheDocument();
  });

  it("localizes the Tier 1 and Tier 3 labels", async () => {
    const { unmount } = renderChinese(traceData({ tier: 1 }));
    expect(await screen.findByText("第 1 层（指标匹配）")).toBeInTheDocument();
    unmount();
    renderChinese(traceData({ tier: 3 }));
    expect(await screen.findByText("第 3 层（知识检索）")).toBeInTheDocument();
  });
});
