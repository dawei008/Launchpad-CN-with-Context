// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { SourceDetail } from "./SourceDetail";

// After a re-scan, approving every table one by one leaves the source in
// "Re-scan review": questions are answered, and creating a metric on it is
// refused (400) until somebody approves the SOURCE. The review notice says that
// this second approval is still owed and carries the button.
const approveMock = vi.hoisted(() => vi.fn());
const mockGetSource = vi.hoisted(() => vi.fn());
const mockTables = vi.hoisted(() => vi.fn());

vi.mock("@api-hooks", () => ({
  useGetSource: mockGetSource,
  useDeleteSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRescanSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useListSourceTables: mockTables,
  useApproveSource: () => ({
    mutate: approveMock,
    isPending: false,
    error: null,
  }),
  useRejectSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useGetSourceScanJob: () => ({ data: undefined }),
  useListSourceScanJobs: () => ({ data: undefined }),
  useKeepRescanRemoval: () => ({ mutate: vi.fn(), isPending: false }),
  usePutSourceRescanSchedule: () => ({ mutate: vi.fn(), isPending: false }),
  usePutSourceEventRescan: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("@coa/control-plane-client", () => ({
  ReviewDecision: { APPROVED: "APPROVED", REJECTED: "REJECTED" },
  ReviewStatus: {
    APPROVED: "APPROVED",
    PENDING_REVIEW: "PENDING_REVIEW",
    REJECTED: "REJECTED",
  },
  SourceStatus: {
    PENDING_REVIEW: "PENDING_REVIEW",
    APPROVED: "APPROVED",
    APPROVING: "APPROVING",
    REJECTING: "REJECTING",
    SCANNING: "SCANNING",
    ENRICHING: "ENRICHING",
    COMPLETED: "COMPLETED",
    DELETING: "DELETING",
    RESCAN_REVIEW: "RESCAN_REVIEW",
    SCAN_FAILED: "SCAN_FAILED",
    APPROVAL_FAILED: "APPROVAL_FAILED",
    REJECTION_FAILED: "REJECTION_FAILED",
  },
  ReviewSourceTableCommand: class {
    input: Record<string, unknown>;
    constructor(input: Record<string, unknown>) {
      this.input = input;
    }
  },
}));

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: vi.fn() }),
}));

const user = userEvent.setup({ delay: null });

function page(locale?: "zh-CN") {
  const routed = (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/namespaces/ns-1/sources/src-1"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/sources/:sourceId"
            element={<SourceDetail />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  if (!locale) return routed;
  window.localStorage.setItem("console.language", locale);
  return <LocaleProvider>{routed}</LocaleProvider>;
}

function setSource(status: string) {
  mockGetSource.mockReturnValue({
    data: {
      body: {
        sourceId: "src-1",
        name: "Sales warehouse",
        sourceType: "DATABASE",
        sourceSubType: "JDBC_DATABASE",
        status,
        createdAt: "2026-01-01T00:00:00Z",
        databaseDetails: {
          tablesDiscovered: 1,
          tablesApproved: 1,
          metadataEnrichmentEnabled: true,
        },
      },
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
}

const SECOND_APPROVAL =
  "Approving tables one by one does not end the review. The source stays in Re-scan review until you approve the source (or reject it): questions are answered as before, and no new metric can be created on this source until then.";

describe("SourceDetail — the approval a re-scan review still owes", () => {
  beforeEach(() => {
    approveMock.mockReset();
    mockGetSource.mockReset();
    // Every table of the source is approved already.
    mockTables.mockReturnValue({
      data: {
        items: [
          {
            tableId: "sales.orders",
            tableName: "orders",
            databaseName: "sales",
            reviewStatus: "APPROVED",
            columnCount: 3,
          },
        ],
      },
      isLoading: false,
    });
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("says that approving tables does not end the review and what waits for it", () => {
    setSource("RESCAN_REVIEW");
    render(page());

    expect(screen.getByText(SECOND_APPROVAL)).toBeInTheDocument();
  });

  it("carries the button that ends the review", async () => {
    setSource("RESCAN_REVIEW");
    render(page());

    await user.click(screen.getByTestId("rescan-review-approve-source"));

    expect(approveMock).toHaveBeenCalledTimes(1);
  });

  it("says it in Chinese", async () => {
    setSource("RESCAN_REVIEW");
    render(page("zh-CN"));

    expect(
      await screen.findByText(
        "逐张批准表不会结束这次审核。在点“批准数据源”（或“拒绝数据源”）之前，数据源一直停在“重新扫描审核”：提问照常回答，但不能在这个数据源上新建指标。",
      ),
    ).toBeInTheDocument();
  });

  it.each(["APPROVED", "PENDING_REVIEW"])(
    "says nothing of it for a source that is %s",
    (status) => {
      setSource(status);
      render(page());

      expect(screen.queryByText(SECOND_APPROVAL)).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("rescan-review-approve-source"),
      ).not.toBeInTheDocument();
    },
  );
});
