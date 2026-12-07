// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The metric list for somebody whose roles only read. Creating, importing and
 * deleting are asked under `manageMetric`, exporting under `viewSource` (it
 * returns every metric's SQL and source tables): a data analyst has neither, a
 * platform viewer exports and nothing else, a data steward has all four.
 */
import React from "react";
import { render, screen } from "@testing-library/react";
import type { GrantSummary } from "@coa/control-plane-client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { OwnGrantsFixture } from "@components/OwnGrants";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { MetricList } from "./MetricList";

const listed = vi.hoisted(() => ({ metrics: [] as unknown[] }));

vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: { pages: [{ metrics: listed.metrics, nextToken: undefined }] },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    isFetching: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
  }),
  useImportOsiFile: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
  }),
  useExportOsi: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
  useGetImportJob: () => ({ data: undefined }),
  useBulkDeleteMetrics: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
  }),
}));

vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map<string, string>(),
}));

const METRIC = {
  name: "revenue_total",
  description: "Total revenue",
  dataSourceId: "ds-1",
  sourceTable: "orders",
  expression: { dialects: [{ dialect: "TRINO" }] },
};

const holding = (role: string, namespaceId?: string): GrantSummary[] =>
  [{ grantId: "g", role, namespaceId }] as GrantSummary[];

function open(grants: readonly GrantSummary[] | undefined, metrics = [METRIC]) {
  listed.metrics = metrics;
  window.localStorage.setItem("console.language", "en");
  render(
    <LocaleProvider>
      <QueryClientProvider client={new QueryClient()}>
        <OwnGrantsFixture grants={grants}>
          <MemoryRouter initialEntries={["/namespaces/ns/metrics"]}>
            <Routes>
              <Route
                path="/namespaces/:namespaceId/metrics"
                element={<MetricList />}
              />
            </Routes>
          </MemoryRouter>
        </OwnGrantsFixture>
      </QueryClientProvider>
    </LocaleProvider>,
  );
  // A closed dialog keeps its buttons in the document: the page's own only.
  const offered = (name: RegExp) =>
    screen
      .queryAllByRole("button", { name })
      .some((button) => !button.closest('[role="dialog"]'));
  return {
    create: offered(/^Create metric$/),
    bringIn: offered(/^Import OSI$/),
    remove: offered(/^Delete/),
    takeOut: offered(/^Export OSI$/),
    ticks: document.querySelectorAll('input[type="checkbox"]').length,
  };
}

describe("MetricList for somebody who only reads", () => {
  it("shows a data analyst the metrics and none of the four actions, nor a box to tick", () => {
    const shown = open(holding("data-analyst", "ns"));
    expect(screen.getByText("revenue_total")).toBeInTheDocument();
    expect(shown).toEqual({
      create: false,
      bringIn: false,
      remove: false,
      takeOut: false,
      ticks: 0,
    });
  });

  it("lets a platform viewer export, and nothing else", () => {
    const shown = open(holding("platform-viewer"));
    expect(shown).toMatchObject({
      create: false,
      bringIn: false,
      remove: false,
      takeOut: true,
      ticks: 0,
    });
  });

  it("offers all four to a data steward, with the boxes to tick", () => {
    const shown = open(holding("data-steward", "ns"));
    expect(shown).toMatchObject({
      create: true,
      bringIn: true,
      remove: true,
      takeOut: true,
    });
    expect(shown.ticks).toBeGreaterThan(0);
  });

  it("offers them while the roles are not known: the service decides", () => {
    expect(open(undefined)).toMatchObject({
      create: true,
      bringIn: true,
      remove: true,
      takeOut: true,
    });
  });

  it("tells an analyst that there are no metrics without telling them to import one", () => {
    open(holding("data-analyst", "ns"), []);
    expect(
      screen.getByText("No metrics have been defined yet."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Import an OSI file/)).toBeNull();
  });
});
