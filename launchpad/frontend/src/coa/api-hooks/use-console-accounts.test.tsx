// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useConsoleAccounts } from "./use-console-accounts";

// The console's account list, as its administrator's API answers it (or refuses).
const list = vi.hoisted(() => ({
  accounts: [] as Array<{ username: string; email: string; state: string }>,
  refused: false,
  calls: [] as Array<{ limit?: number; offset?: number }>,
}));

vi.mock("../../lib/api", () => ({
  api: {
    listUsers: (params: { limit?: number; offset?: number }) => {
      list.calls.push(params);
      if (list.refused) return Promise.reject(new Error("forbidden"));
      const offset = params.offset ?? 0;
      return Promise.resolve({
        items: list.accounts.slice(offset, offset + (params.limit ?? 50)),
        total: list.accounts.length,
        limit: params.limit ?? 50,
        offset,
      });
    },
  },
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);

const account = (username: string, state = "active") => ({
  username,
  email: `${username}@platform.invalid`,
  state,
});

describe("the console's accounts, for the members page", () => {
  beforeEach(() => {
    list.accounts = [];
    list.refused = false;
    list.calls = [];
  });

  it("resolves a login name to the account's principal, whatever its case, and back", async () => {
    list.accounts = [account("zhang-san"), account("li-si")];
    const { result } = renderHook(() => useConsoleAccounts(), { wrapper });
    await waitFor(() => expect(result.current.known).toBe(true));
    expect(result.current.principalOf(" Zhang-San ")).toBe(
      "zhang-san@platform.invalid",
    );
    expect(result.current.loginOf("LI-SI@platform.invalid")).toBe("li-si");
    expect(result.current.principalOf("nobody")).toBeUndefined();
  });

  // A pending or disabled account's name must not resolve like anybody's,
  // and the page says which it is.
  it.each(["pending", "expired", "disabled"])(
    "does not grant by name to an account that is %s, and still shows whose principal it is",
    async (state) => {
      list.accounts = [account("zhang-san"), account("wang-wu", state)];
      const { result } = renderHook(() => useConsoleAccounts(), { wrapper });
      await waitFor(() => expect(result.current.known).toBe(true));
      expect(result.current.principalOf("wang-wu")).toBeUndefined();
      expect(result.current.loginOf("wang-wu@platform.invalid")).toBe("wang-wu");
    },
  );

  it("reads every page of the list", async () => {
    list.accounts = Array.from({ length: 450 }, (_, i) => account(`user-${i}`));
    const { result } = renderHook(() => useConsoleAccounts(), { wrapper });
    await waitFor(() => expect(result.current.known).toBe(true));
    expect(list.calls.map((call) => call.offset)).toEqual([0, 200, 400]);
    expect(result.current.principalOf("user-449")).toBe(
      "user-449@platform.invalid",
    );
  });

  it("knows nobody for somebody who may not read the list", async () => {
    list.refused = true;
    const { result } = renderHook(() => useConsoleAccounts(), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.known).toBe(false);
    expect(result.current.principalOf("zhang-san")).toBeUndefined();
    expect(result.current.loginOf("zhang-san@platform.invalid")).toBeUndefined();
  });
});
