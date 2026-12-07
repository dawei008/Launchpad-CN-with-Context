// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Somebody whose roles in the namespace only read is not offered what they
 * cannot do: the detail page of a metric shows no Edit and no Delete to a data
 * analyst. A role that manages metrics has both, and so has anybody whose
 * roles the console cannot judge (not read yet, or a role it does not know):
 * the service decides then, as it always does.
 */
import { cleanup, render, screen } from "@testing-library/react";
import type { GrantSummary } from "@coa/control-plane-client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { OwnGrantsFixture } from "@components/OwnGrants";
import { MetricDetail } from "./MetricDetail";

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({
    data: {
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
    },
    isLoading: false,
    error: null,
  }),
  useDeleteMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map<string, string>(),
}));

const holding = (role: string, namespaceId = "ns"): GrantSummary[] =>
  [{ grantId: "g", role, namespaceId }] as GrantSummary[];

function open(grants: readonly GrantSummary[] | undefined, pending = false) {
  render(
    <OwnGrantsFixture grants={grants} pending={pending}>
      <MemoryRouter initialEntries={["/namespaces/ns/metrics/revenue_total"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName"
            element={<MetricDetail />}
          />
        </Routes>
      </MemoryRouter>
    </OwnGrantsFixture>,
  );
  // The page's own actions: the confirmation dialog keeps its buttons in the
  // document while it is closed.
  const offered = (name: string) =>
    screen
      .queryAllByRole("button", { name })
      .find((button) => !button.closest('[role="dialog"]')) ?? null;
  return { edit: offered("Edit"), remove: offered("Delete") };
}

describe("MetricDetail for somebody who only reads", () => {
  it("offers a data analyst neither Edit nor Delete", () => {
    const { edit, remove } = open(holding("data-analyst"));
    expect(screen.getByRole("heading", { level: 1 })).toBeInTheDocument();
    expect(edit).toBeNull();
    expect(remove).toBeNull();
  });

  it("offers them to a data steward", () => {
    const { edit, remove } = open(holding("data-steward"));
    expect(edit).toBeEnabled();
    expect(remove).toBeEnabled();
  });

  it("offers them while the person's roles are not known, and under a role it does not know", () => {
    let shown = open(undefined);
    expect(shown.edit).toBeEnabled();
    expect(shown.remove).toBeEnabled();
    cleanup();
    shown = open(holding("regional-curator"));
    expect(shown.edit).toBeEnabled();
    expect(shown.remove).toBeEnabled();
  });

  it("offers neither while the person's roles are still being read", () => {
    const { edit, remove } = open(undefined, true);
    expect(screen.getByRole("heading", { level: 1 })).toBeInTheDocument();
    expect(edit).toBeNull();
    expect(remove).toBeNull();
  });

  it("does not take a role on another namespace for one on this", () => {
    const { edit, remove } = open(holding("data-steward", "other"));
    expect(edit).toBeNull();
    expect(remove).toBeNull();
  });
});
