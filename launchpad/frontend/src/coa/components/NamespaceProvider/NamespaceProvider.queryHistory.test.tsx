// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Switching the namespace from a query history page stays in query history
 * (the list is about the current namespace); everywhere else it still opens
 * the chosen namespace's sources. A record's address names the namespace the
 * record belongs to, and that one is current while the record is open. None
 * of it depends on a key of the runtime configuration.
 */
import React from "react";
import { act, render, screen } from "@testing-library/react";
import { Link, MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

const NAMESPACES = [
  { namespaceId: "ns-a", name: "alpha" },
  { namespaceId: "ns-b", name: "beta" },
];

vi.mock("@api-hooks", () => ({
  useListNamespaces: () => ({
    data: { pages: [{ namespaces: NAMESPACES }] },
    isLoading: false,
    hasNextPage: false,
    isFetching: false,
    isFetchNextPageError: false,
    fetchNextPage: vi.fn(),
  }),
  useGetNamespace: () => ({
    isSuccess: false,
    isError: false,
    isLoading: false,
    data: undefined,
    error: undefined,
  }),
}));

import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import {
  namespaceIdFromPath,
  NamespaceProvider,
  useCurrentNamespace,
} from "./index";

function Probe() {
  const { namespaceId, setNamespace } = useCurrentNamespace();
  const location = useLocation();
  return (
    <div>
      <span data-testid="path">{location.pathname}</span>
      <span data-testid="namespace-id">{namespaceId}</span>
      <button onClick={() => setNamespace("ns-b")}>pick beta</button>
      <Link to="/query-history">to the list</Link>
    </div>
  );
}

/** What the console's host writes (infra/ec2/data-pages.sh), and no more. */
const CONSOLE = {
  region: "cn-northwest-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
} as RuntimeContext;

function renderAt(path: string, ...given: [(RuntimeContext | undefined)?]) {
  // An explicit `undefined` means "no runtime configuration", not the default.
  const ctx = given.length > 0 ? given[0] : CONSOLE;
  render(
    <RuntimeConfigContext.Provider value={ctx}>
      <MemoryRouter initialEntries={[path]}>
        <NamespaceProvider>
          <Probe />
        </NamespaceProvider>
      </MemoryRouter>
    </RuntimeConfigContext.Provider>,
  );
}

async function pickBeta() {
  await act(async () => screen.getByText("pick beta").click());
}

const text = (id: string) => screen.getByTestId(id).textContent;

describe("NamespaceProvider — switching from query history", () => {
  it("stays on the list and changes the namespace", async () => {
    renderAt("/query-history");
    expect(text("namespace-id")).toBe("ns-a");
    await pickBeta();
    expect(text("path")).toBe("/query-history");
    expect(text("namespace-id")).toBe("ns-b");
  });

  it("goes from a record to the list of the chosen namespace", async () => {
    renderAt("/query-history/ns-a/req-1");
    await pickBeta();
    expect(text("path")).toBe("/query-history");
    expect(text("namespace-id")).toBe("ns-b");
  });

  it("still opens the namespace's sources from any other page", async () => {
    renderAt("/mcp");
    await pickBeta();
    expect(text("path")).toBe("/namespaces/ns-b/sources");
  });

  it("still stays on the Playground", async () => {
    renderAt("/playground");
    await pickBeta();
    expect(text("path")).toBe("/playground");
    expect(text("namespace-id")).toBe("ns-b");
  });

  it("does not treat a path that merely starts alike as query history", async () => {
    renderAt("/query-history-x");
    await pickBeta();
    expect(text("path")).toBe("/namespaces/ns-b/sources");
  });
});

describe("NamespaceProvider — query history is not behind a runtime-config key", () => {
  it.each([
    ["no runtime configuration", undefined],
    [
      "a configuration that says the feature is off",
      { ...CONSOLE, queryTraceHistoryEnabled: false } as RuntimeContext,
    ],
  ])("switching on the list stays on the list (%s)", async (_name, ctx) => {
    renderAt("/query-history", ctx);
    await pickBeta();
    expect(text("path")).toBe("/query-history");
    expect(text("namespace-id")).toBe("ns-b");
  });
});

describe("NamespaceProvider — a record belongs to its namespace", () => {
  it("makes the record's namespace current, not the default one", () => {
    // ns-a is the first of the list, which is what a page without a namespace
    // in its address gets
    renderAt("/query-history/ns-b/req-1");
    expect(text("namespace-id")).toBe("ns-b");
  });

  it("keeps that namespace on the list reached from the record", async () => {
    renderAt("/query-history/ns-b/req-1");
    await act(async () => screen.getByText("to the list").click());
    expect(text("path")).toBe("/query-history");
    expect(text("namespace-id")).toBe("ns-b");
  });

  it("reads the id as the path encodes it", () => {
    expect(namespaceIdFromPath("/query-history/ns%20b/req-1")).toBe("ns b");
    expect(namespaceIdFromPath("/query-history/ns-b/req%2F1")).toBe("ns-b");
    expect(namespaceIdFromPath("/namespaces/ns-b/sources")).toBe("ns-b");
  });

  it.each([
    "/query-history",
    "/query-history/",
    "/query-history/ns-b",
    "/query-history-x/ns-b/req-1",
    "/query-history/%E0%A4%A/req-1",
    "/namespaces/create",
    "/playground",
  ])("%s names no namespace", (path) => {
    expect(namespaceIdFromPath(path)).toBeUndefined();
  });
});
