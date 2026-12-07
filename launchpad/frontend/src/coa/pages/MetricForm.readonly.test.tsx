// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The metric form reached by its address by somebody whose role does not
 * include `manageMetric` (the list and the detail page do not lead there).
 * The page says so and leads back; it is not a form to fill in and have
 * refused on Save. A role that manages metrics gets the form.
 */
import { cleanup, render, screen } from "@testing-library/react";
import type { GrantSummary } from "@coa/control-plane-client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import { OwnGrantsFixture } from "@components/OwnGrants";
import { MetricForm } from "./MetricForm";

interface MockState {
  data?: { metric: Record<string, unknown> };
  update: Mock;
  create: Mock;
  sources: Array<Record<string, unknown>>;
  tables: Array<Record<string, unknown>>;
}

const mocks = vi.hoisted((): MockState => ({
  data: undefined,
  update: vi.fn(),
  create: vi.fn(),
  sources: [],
  tables: [],
}));

vi.mock("@api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: mocks.data, isLoading: false, error: null }),
  useCreateMetric: () => ({ mutate: mocks.create, isPending: false }),
  useUpdateMetric: () => ({ mutate: mocks.update, isPending: false }),
}));

vi.mock("@api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: { pages: [{ items: mocks.sources }] },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("@api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({
    data: { items: mocks.tables },
    isFetching: false,
    error: null,
  }),
}));

const { apiClient } = vi.hoisted(() => ({ apiClient: { get: vi.fn() } }));

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

vi.mock("../services/ontology-engine", () => ({
  searchEntities: vi.fn().mockResolvedValue([]),
}));

const holding = (role: string, namespaceId?: string): GrantSummary[] =>
  [{ grantId: "own", role, namespaceId }] as GrantSummary[];

function open(
  path: string,
  grants: readonly GrantSummary[] | undefined,
  pending = false,
) {
  render(
    <OwnGrantsFixture grants={grants} pending={pending}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/create"
            element={<MetricForm />}
          />
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName/edit"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>
    </OwnGrantsFixture>,
  );
  return {
    notice: screen.queryByTestId("action-not-in-role"),
    fields: screen.queryAllByRole("textbox").length,
    back: screen.queryByRole("link", { name: /^Back to/ }),
  };
}

const REASON =
  "Your role in this namespace does not include creating or changing metrics. If you need to, ask the namespace's owner.";

describe("the metric form for somebody whose role does not manage metrics", () => {
  beforeEach(() => {
    mocks.data = {
      metric: {
        name: "revenue_total",
        description: "Total revenue",
        dataSourceId: "ds-1",
        sourceTable: "orders",
        expression: {
          dialects: [
            { dialect: "TRINO", expression: "SELECT SUM(x) FROM orders" },
          ],
        },
      },
    };
  });

  it("says a data analyst cannot create a metric and leads back to the list, with no form", () => {
    const shown = open(
      "/namespaces/ns/metrics/create",
      holding("data-analyst", "ns"),
    );
    expect(shown.notice).toHaveTextContent("You cannot create a metric");
    expect(shown.notice).toHaveTextContent(REASON);
    expect(shown.fields).toBe(0);
    expect(
      screen.queryByRole("button", { name: /Create metric|Save/ }),
    ).toBeNull();
    expect(shown.back).toHaveAttribute("href", "/namespaces/ns/metrics");
  });

  it("says they cannot change one and leads back to the metric", () => {
    const shown = open(
      "/namespaces/ns/metrics/revenue_total/edit",
      holding("data-analyst", "ns"),
    );
    expect(shown.notice).toHaveTextContent("You cannot change this metric");
    expect(shown.fields).toBe(0);
    expect(shown.back).toHaveAttribute(
      "href",
      "/namespaces/ns/metrics/revenue_total",
    );
  });

  it("is the same for a platform viewer", () => {
    const shown = open(
      "/namespaces/ns/metrics/create",
      holding("platform-viewer"),
    );
    expect(shown.notice).not.toBeNull();
    expect(shown.fields).toBe(0);
  });

  it("is neither the form nor the sentence while the person's roles are still being read", () => {
    const shown = open("/namespaces/ns/metrics/create", undefined, true);
    expect(shown.notice).toBeNull();
    expect(shown.fields).toBe(0);
    expect(screen.getByTestId("reading-own-roles")).toBeInTheDocument();
  });

  it("is the form for a data steward, and while the roles are not known", () => {
    let shown = open(
      "/namespaces/ns/metrics/create",
      holding("data-steward", "ns"),
    );
    expect(shown.notice).toBeNull();
    expect(shown.fields).toBeGreaterThan(0);
    cleanup();
    shown = open("/namespaces/ns/metrics/create", undefined);
    expect(shown.notice).toBeNull();
    expect(shown.fields).toBeGreaterThan(0);
  });
});
