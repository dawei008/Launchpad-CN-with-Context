// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from "vitest";

// An account without a home directory and no HOME in the environment: Node's homedir() throws.
vi.mock("node:os", async (original) => ({
  ...(await original<typeof import("node:os")>()),
  homedir: () => {
    throw new Error("ENOENT: no such file or directory, uv_os_homedir");
  },
}));

const { cacheFile, loadCache } = await import("../src/auth.js");

describe("no home directory at all", () => {
  it("says what is missing and what to set, instead of a stack trace", () => {
    delete process.env.SCL_CACHE_DIR;
    expect(() => cacheFile()).toThrow(
      /Cannot find the home directory for the sign-in cache \(~\/\.scl\): HOME is not set .* Set HOME in this connector's environment/,
    );
    expect(() => loadCache()).toThrow(/Set HOME/);
  });
});
