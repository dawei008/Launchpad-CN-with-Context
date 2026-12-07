// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { SourceDetail } from "./SourceDetail";

const mockGetSource = vi.hoisted(() => vi.fn());
const mockGetSourceScanJob = vi.hoisted(() => vi.fn());

vi.mock("@api-hooks", () => ({
  useGetSource: mockGetSource,
  useDeleteSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRescanSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useListSourceTables: () => ({ data: { items: [] }, isLoading: false }),
  useApproveSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useRejectSource: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useGetSourceScanJob: mockGetSourceScanJob,
  // Re-scan review hooks the page calls unconditionally. Not exercised by these
  // cases, but the mock must expose every hook the
  // component imports or the render throws before reaching the assertion.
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

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/namespaces/ns-1/sources/src-1"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/sources/:sourceId"
          element={children}
        />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

const user = userEvent.setup({ delay: null });

const JDBC_CONFIG = {
  engine: "POSTGRESQL",
  host: "db.example.com",
  port: 5432,
  databaseName: "sales_db",
  credentialSecretArn:
    "arn:aws:secretsmanager:us-east-1:123456789012:secret:sales-AbCdEf",
};

function setSource(overrides: Record<string, unknown> = {}) {
  mockGetSource.mockReturnValue({
    data: {
      body: {
        sourceId: "src-1",
        name: "Sales database",
        sourceType: "DATABASE",
        sourceSubType: "JDBC_DATABASE",
        status: "PENDING_REVIEW",
        createdAt: "2026-01-01T00:00:00Z",
        databaseDetails: {
          tablesDiscovered: 5,
          tablesApproved: 0,
          metadataEnrichmentEnabled: true,
          lastScanAt: "2026-01-02T00:00:00Z",
          lastScanJobId: "2026-01-02T00:00:00Z",
          jdbcConfiguration: JDBC_CONFIG,
        },
        ...overrides,
      },
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
}

// A filter written as a regular expression matches nothing (filters are globs)
// and the scan still succeeds. The steward must be told before reviewing.
describe("SourceDetail — filter warnings of the last scan", () => {
  beforeEach(() => {
    mockGetSource.mockReset();
    mockGetSourceScanJob.mockReset();
    mockGetSourceScanJob.mockReturnValue({ data: undefined });
  });

  it("shows the scan's filter warnings when a filter had no effect", () => {
    setSource();
    mockGetSourceScanJob.mockReturnValue({
      data: {
        status: "COMPLETED",
        filterWarnings: [
          "table_exclude_filter matched nothing, so it had no effect.",
        ],
      },
    });
    render(<SourceDetail />, { wrapper });

    expect(
      screen.getByText(/A filter had no effect on the last scan/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "table_exclude_filter matched nothing, so it had no effect.",
      ),
    ).toBeInTheDocument();
  });

  it("shows no filter warning when the scan reports none", () => {
    setSource();
    mockGetSourceScanJob.mockReturnValue({ data: { status: "COMPLETED" } });
    render(<SourceDetail />, { wrapper });

    expect(
      screen.queryByText(/A filter had no effect/i),
    ).not.toBeInTheDocument();
  });

  it("lists the completed scan in the activity log with its table count", async () => {
    setSource();
    mockGetSourceScanJob.mockReturnValue({ data: { status: "COMPLETED" } });
    render(<SourceDetail />, { wrapper });

    await user.click(screen.getByRole("tab", { name: /scan history/i }));

    expect(screen.getByText("Scanned 5 tables.")).toBeInTheDocument();
  });
});
