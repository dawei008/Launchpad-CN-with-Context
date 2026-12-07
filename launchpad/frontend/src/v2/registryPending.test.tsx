// @vitest-environment jsdom
import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { RESTART_RETRY_BUDGET_MS } from "../lib/api";
import { useRegistryPendingCount } from "./registryPending";

/**
 * the registry badge's count read is cancelled when the shell unmounts or
 * re-reads. Without that, a read that failed during a restart would keep retrying for up
 * to 20 s after its shell was gone; in a test suite that late retry lands in the NEXT
 * test as a "member read the count".
 */

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.useFakeTimers();
  fetchMock = vi.fn(async () => { throw new TypeError("Failed to fetch"); });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("registry pending count read lifetime", () => {
  it("stops retrying once the shell is gone", async () => {
    const { unmount } = renderHook(() => useRegistryPendingCount(true, "k"));
    await vi.advanceTimersByTimeAsync(10);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    unmount();
    await vi.advanceTimersByTimeAsync(RESTART_RETRY_BUDGET_MS + 5_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("a re-read supersedes the one in flight instead of running beside it", async () => {
    const { rerender, unmount } = renderHook(({ k }) => useRegistryPendingCount(true, k), { initialProps: { k: "a" } });
    await vi.advanceTimersByTimeAsync(10);
    rerender({ k: "b" });
    await vi.advanceTimersByTimeAsync(10);
    expect(fetchMock).toHaveBeenCalledTimes(2); // one per key
    await vi.advanceTimersByTimeAsync(600); // only the current read retries
    expect(fetchMock).toHaveBeenCalledTimes(3);
    unmount();
  });
});
