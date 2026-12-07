// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";

const invokeMock = vi.fn();
vi.mock("@utils/invoke-agentcore", async (orig) => {
  const actual = await orig<typeof import("@utils/invoke-agentcore")>();
  return { ...actual, invokeAgentCore: (o: unknown) => invokeMock(o) };
});

import { useQueryTraceScopeState } from "./use-query-traces";

const CTX = {
  region: "cn-northwest-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  agentCoreEndpoint: "https://app.example.com/agentcore/serve/",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
} as RuntimeContext;

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <RuntimeConfigContext.Provider value={CTX}>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </RuntimeConfigContext.Provider>
  );
}

function scope(namespaceId: string, enabled: boolean) {
  return renderHook(() => useQueryTraceScopeState(namespaceId, enabled), {
    wrapper,
  });
}

beforeEach(() => {
  invokeMock.mockReset();
});

describe("useQueryTraceScopeState", () => {
  it("is not settled while the question is in flight, and settled with the answer", async () => {
    let answer: (value: unknown) => void = () => undefined;
    invokeMock.mockImplementation(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const { result } = scope("ns-1", true);
    expect(result.current).toEqual({ scope: undefined, settled: false });
    await waitFor(() => expect(invokeMock).toHaveBeenCalledTimes(1));
    answer({ scope: "own", retentionDays: 30, statusCode: 200 });
    await waitFor(() =>
      expect(result.current).toEqual({ scope: "own", settled: true }),
    );
  });

  it("is settled without a scope when the question fails", async () => {
    invokeMock.mockResolvedValue(null);
    const { result } = scope("ns-1", true);
    await waitFor(() => expect(result.current.settled).toBe(true));
    expect(result.current.scope).toBeUndefined();
  });

  // A question that is never asked has nothing to wait for: a page that
  // waited for it would show "Checking your access" for ever.
  it.each([
    ["it is not enabled", "ns-1", false],
    ["there is no namespace", "", true],
  ])("is settled at once, and asks nothing, when %s", async (_n, ns, on) => {
    const { result } = scope(ns, on);
    expect(result.current).toEqual({ scope: undefined, settled: true });
    await new Promise((r) => setTimeout(r, 20));
    expect(invokeMock).not.toHaveBeenCalled();
  });
});
