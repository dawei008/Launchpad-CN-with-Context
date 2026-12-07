// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The dialect picker of the metric form. It offers the engines a data
 * source can be: Snowflake and Databricks are not offered, because no data source of
 * either kind can be added, and SQL Server is deliberately absent, because the
 * expression is read as Trino SQL whatever is chosen. A metric that was saved
 * with a dialect no longer offered keeps it.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  MetricForm,
  dialectOption,
  normalizeLoadedDialect,
} from "./MetricForm";

const mockUpdate = vi.fn();
// Stable reference, like React Query's cached data: a fresh object per render
// would re-run the form's load effect forever.
let mockData: { metric: Record<string, unknown> } | undefined;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: mockData, isLoading: false, error: null }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: mockUpdate, isPending: false }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: { pages: [{ items: [] }] },
    isLoading: false,
    error: null,
  }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({
    data: { items: [] },
    isFetching: false,
    error: null,
  }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({
  searchEntities: vi.fn().mockResolvedValue([]),
}));

function renderForm(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/metrics/new"
          element={<MetricForm />}
        />
        <Route
          path="/namespaces/:namespaceId/metrics/:metricName"
          element={<MetricForm />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

/** The dialect picker of the first expression row. */
function dialectPicker() {
  return createWrapper()
    .findAttributeEditor()!
    .findRow(1)!
    .findField(1)!
    .findControl()!
    .findSelect()!;
}

describe("MetricForm dialect picker", () => {
  beforeEach(() => {
    mockUpdate.mockReset();
    mockData = undefined;
  });

  it("offers PostgreSQL, Trino, Redshift and MySQL, and nothing else", () => {
    renderForm("/namespaces/ns/metrics/new");
    const picker = dialectPicker();
    picker.openDropdown();

    const offered = picker
      .findDropdown()
      .findOptions()
      .map((option) => option.findLabel().getElement().textContent);
    expect(offered).toEqual(["PostgreSQL", "Trino", "Redshift", "MySQL"]);
    expect(screen.queryByText(/Snowflake|Databricks|Oracle/)).toBeNull();
  });

  it("says how an expression is read, SQL Server included", () => {
    renderForm("/namespaces/ns/metrics/new");
    const said = screen.getByText(/checked and run as Trino SQL/).textContent;
    expect(said).toContain(
      "A metric on a SQL Server data source is written in Trino syntax as well.",
    );
    expect(said).not.toMatch(/Oracle/);
  });

  it("shows a metric's stored dialect that is no longer offered, and keeps it on save", () => {
    mockData = {
      metric: {
        name: "revenue",
        description: "Total revenue",
        expression: {
          dialects: [
            { dialect: "DATABRICKS", expression: "SELECT SUM(x) FROM orders" },
          ],
        },
        dataSourceId: "ds-1",
        sourceTable: "orders",
      },
    };
    renderForm("/namespaces/ns/metrics/revenue");

    // Not "PostgreSQL", the first option, which an unmatched value would show.
    expect(dialectPicker().findTrigger().getElement().textContent).toBe(
      "DATABRICKS",
    );
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(mockUpdate).toHaveBeenCalledTimes(1);
    expect(mockUpdate.mock.calls[0][0].expression.dialects).toEqual([
      { dialect: "DATABRICKS", expression: "SELECT SUM(x) FROM orders" },
    ]);
  });
});

describe("dialectOption", () => {
  it("shows an offered dialect by its name", () => {
    expect(dialectOption("TRINO")).toEqual({ value: "TRINO", label: "Trino" });
    expect(dialectOption("MYSQL")).toEqual({ value: "MYSQL", label: "MySQL" });
  });

  it("shows a stored dialect that is not offered as itself, not as the first option", () => {
    expect(dialectOption("DATABRICKS")).toEqual({
      value: "DATABRICKS",
      label: "DATABRICKS",
    });
    expect(dialectOption("SNOWFLAKE").label).toBe("SNOWFLAKE");
  });

  it("leaves a mis-cased dialect that is not offered as it was stored", () => {
    expect(normalizeLoadedDialect("snowflake")).toBe("snowflake");
    expect(normalizeLoadedDialect("Databricks")).toBe("Databricks");
  });
});
