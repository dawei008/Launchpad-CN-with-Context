// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The form's "Source table" list holds the tables and views a steward approved.
 * A rejected relation, or one still waiting for review, is not one a metric can
 * be written over, so the form asks the service for the approved ones only. A
 * metric saved earlier over a table that is no longer approved still shows the
 * table it has: an empty field would read as "no table" and the save would
 * still send the stored one.
 */
import { act, render } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import { MetricForm } from "./MetricForm";

interface MockState {
  data?: { metric: Record<string, unknown> };
  tables: Array<Record<string, unknown>>;
  listTables: Mock;
}

const mocks = vi.hoisted(
  (): MockState => ({
    data: undefined,
    tables: [],
    listTables: vi.fn(),
  }),
);

vi.mock("@api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: mocks.data, isLoading: false, error: null }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("@api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        { items: [{ sourceId: "ds-1", name: "sales", status: "APPROVED" }] },
      ],
    },
    isLoading: false,
    error: null,
  }),
}));

// Answers as the service does: with a review status, only the tables in it.
vi.mock("@api-hooks/use-list-source-tables", () => ({
  useListSourceTables: (
    namespaceId: string,
    sourceId: string,
    reviewStatus?: string,
  ) => {
    mocks.listTables(namespaceId, sourceId, reviewStatus);
    const items = reviewStatus
      ? mocks.tables.filter((t) => t.reviewStatus === reviewStatus)
      : mocks.tables;
    return { data: { items }, isFetching: false, error: null };
  },
}));

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));

vi.mock("../services/ontology-engine", () => ({
  searchEntities: vi.fn().mockResolvedValue([]),
}));

function storedMetric(sourceTable: string) {
  return {
    name: "revenue_total",
    description: "Total revenue",
    dataSourceId: "ds-1",
    sourceTable,
    expression: {
      dialects: [{ dialect: "TRINO", expression: "SELECT SUM(x) FROM orders" }],
    },
  };
}

function renderEditForm() {
  return render(
    <MemoryRouter
      initialEntries={["/namespaces/ns/metrics/revenue_total/edit"]}
    >
      <Routes>
        <Route
          path="/namespaces/:namespaceId/metrics/:metricName/edit"
          element={<MetricForm />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

function tableSelect() {
  // The second select of the form: data source, then source table.
  return createWrapper().findAllSelects()[1];
}

function offeredTables(): string[] {
  const select = tableSelect();
  act(() => select.openDropdown());
  return select
    .findDropdown()
    .findOptions()
    .map((option) => option.getElement().textContent ?? "");
}

describe("MetricForm source table list", () => {
  beforeEach(() => {
    mocks.listTables.mockReset();
    mocks.tables = [
      { name: "orders", reviewStatus: "APPROVED" },
      { name: "orders_rejected_view", reviewStatus: "REJECTED" },
      { name: "orders_waiting", reviewStatus: "PENDING_REVIEW" },
    ];
  });

  it("offers the approved tables and views only", () => {
    mocks.data = { metric: storedMetric("orders") };
    renderEditForm();

    expect(offeredTables()).toEqual(["orders"]);
    expect(mocks.listTables).toHaveBeenLastCalledWith("ns", "ds-1", "APPROVED");
  });

  it("still shows the table a saved metric has when it is no longer approved", () => {
    mocks.data = { metric: storedMetric("orders_rejected_view") };
    renderEditForm();

    expect(tableSelect().findTrigger().getElement().textContent).toContain(
      "orders_rejected_view",
    );
    expect(offeredTables()).toEqual(["orders"]);
  });
});
