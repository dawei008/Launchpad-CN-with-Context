// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { useRegisteredViews } from "./use-registered-views";

type Input = Record<string, unknown>;
const sendMock = vi.fn();

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: sendMock }),
}));

// The commands are input carriers, so the stand-in service can answer by request.
vi.mock("@coa/control-plane-client", () => ({
  ListSourcesCommand: class {
    kind = "sources";
    constructor(public input: Input) {}
  },
  ListSourceTablesCommand: class {
    kind = "tables";
    constructor(public input: Input) {}
  },
  ReviewStatus: { APPROVED: "APPROVED" },
  SourceType: { DATABASE: "DATABASE" },
}));

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client }, children);
}

const table = (name: string, isView?: boolean) => ({
  tableId: `sales.${name}`,
  name,
  database: "sales",
  reviewStatus: "APPROVED",
  ...(isView && { isView }),
});

/** A data service with the given sources, each a list of table pages. */
function service(
  tables: Record<string, Array<Record<string, unknown>>>,
  sources = Object.keys(tables),
) {
  sendMock.mockImplementation(
    async (command: { kind: string; input: Input }) => {
      if (command.kind === "sources") {
        return {
          items: sources.map((id) => ({ sourceId: id, name: `${id} name` })),
        };
      }
      const pages = tables[command.input.sourceId as string] ?? [];
      const index = command.input.nextToken
        ? Number(command.input.nextToken)
        : 0;
      const page = pages[index] ?? { items: [] };
      return {
        ...page,
        ...(index + 1 < pages.length && { nextToken: String(index + 1) }),
      };
    },
  );
}

const tableRequests = () =>
  sendMock.mock.calls
    .map(([command]) => command as { kind: string; input: Input })
    .filter((command) => command.kind === "tables");

describe("useRegisteredViews", () => {
  beforeEach(() => {
    sendMock.mockReset();
  });

  it("returns the approved views of every database source, and no table", async () => {
    service({
      "ds-1": [
        { items: [table("customers"), table("customers_v", true)] },
        { items: [table("orders_v", true)] },
      ],
      "ds-2": [{ items: [table("payments"), table("audit_v", true)] }],
    });

    const { result } = renderHook(() => useRegisteredViews("ns", true), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data).toEqual({
      complete: true,
      views: [
        {
          sourceId: "ds-2",
          sourceName: "ds-2 name",
          database: "sales",
          name: "audit_v",
          entry: "sales.audit_v",
        },
        {
          sourceId: "ds-1",
          sourceName: "ds-1 name",
          database: "sales",
          name: "customers_v",
          entry: "sales.customers_v",
        },
        {
          sourceId: "ds-1",
          sourceName: "ds-1 name",
          database: "sales",
          name: "orders_v",
          entry: "sales.orders_v",
        },
      ],
    });
  });

  it("asks for approved tables only: a view under review is one nobody can be let into yet", async () => {
    service({ "ds-1": [{ items: [] }] });

    const { result } = renderHook(() => useRegisteredViews("ns", true), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(tableRequests().map((c) => c.input.reviewStatus)).toEqual([
      "APPROVED",
    ]);
  });

  it("says the list may miss views when the service could not read some tables", async () => {
    service({
      "ds-1": [{ items: [table("customers_v", true)], skippedAssets: 2 }],
    });

    const { result } = renderHook(() => useRegisteredViews("ns", true), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.complete).toBe(false);
    expect(result.current.data?.views.map((v) => v.entry)).toEqual([
      "sales.customers_v",
    ]);
  });

  it("is an error, not a shorter list, when one source cannot be listed", async () => {
    sendMock.mockImplementation(
      async (command: { kind: string; input: Input }) => {
        if (command.kind === "sources")
          return { items: [{ sourceId: "ds-1" }, { sourceId: "ds-2" }] };
        if (command.input.sourceId === "ds-2") throw new Error("403");
        return { items: [table("customers_v", true)] };
      },
    );

    const { result } = renderHook(() => useRegisteredViews("ns", true), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
  });

  it("asks nothing until it is enabled", () => {
    renderHook(() => useRegisteredViews("ns", false), {
      wrapper: makeWrapper(),
    });

    expect(sendMock).not.toHaveBeenCalled();
  });
});
