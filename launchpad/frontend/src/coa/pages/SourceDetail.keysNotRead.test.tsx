// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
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

function setSource() {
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
          tablesDiscovered: 3,
          tablesApproved: 0,
          metadataEnrichmentEnabled: true,
          lastScanAt: "2026-01-02T00:00:00Z",
          lastScanJobId: "2026-01-02T00:00:00Z",
          jdbcConfiguration: {
            engine: "SQLSERVER",
            host: "db.example.com",
            port: 1433,
            databaseName: "retail",
            credentialSecretArn:
              "arn:aws:secretsmanager:us-east-1:123456789012:secret:retail-AbCdEf",
          },
        },
      },
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
}

const HEADER = "The last scan could not read some keys from the database";

// A scan that cannot read a schema's keys still succeeds, and the tables then
// show inferred keys (or none). The steward must be told before reviewing: on
// the page, an inferred key and a read one otherwise look like the same schema.
describe("SourceDetail — keys the last scan could not read", () => {
  beforeEach(() => {
    mockGetSource.mockReset();
    mockGetSourceScanJob.mockReset();
    setSource();
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("names each schema and which kind of key was not read", () => {
    mockGetSourceScanJob.mockReturnValue({
      data: {
        status: "COMPLETED",
        keysNotRead: [
          { schema: "sales", primaryKeys: true, foreignKeys: true },
          { schema: "crm", primaryKeys: false, foreignKeys: true },
          { schema: "hr", primaryKeys: true, foreignKeys: false },
        ],
      },
    });
    render(page());

    expect(screen.getByText(HEADER)).toBeInTheDocument();
    expect(
      screen.getByText(
        "Schema sales: the primary keys and the foreign keys were not read.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Schema crm: the foreign keys were not read."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Schema hr: the primary keys were not read."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/do not come from the database: they are inferred/),
    ).toBeInTheDocument();
  });

  it("says nothing when the scan read every key", () => {
    mockGetSourceScanJob.mockReturnValue({ data: { status: "COMPLETED" } });
    render(page());

    expect(screen.queryByText(HEADER)).not.toBeInTheDocument();
  });

  it("ignores entries it cannot read and entries that name no kind of key", () => {
    mockGetSourceScanJob.mockReturnValue({
      data: {
        status: "COMPLETED",
        keysNotRead: [
          "sales",
          { schema: 7, primaryKeys: true },
          { schema: "crm", primaryKeys: false, foreignKeys: false },
        ],
      },
    });
    render(page());

    expect(screen.queryByText(HEADER)).not.toBeInTheDocument();
  });

  it("says it in Chinese", async () => {
    mockGetSourceScanJob.mockReturnValue({
      data: {
        status: "COMPLETED",
        keysNotRead: [{ schema: "sales", primaryKeys: true, foreignKeys: true }],
      },
    });
    render(page("zh-CN"));

    expect(
      await screen.findByText("上次扫描没能从数据库读出一部分主键或外键"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("schema sales：主键和外键都没有读出来。"),
    ).toBeInTheDocument();
  });
});
