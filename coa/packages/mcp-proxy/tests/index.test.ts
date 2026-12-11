// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Mock fs + os before importing the module under test. index.ts imports these
// at module load; findUvx/buildPath call them at invocation.
const existsSyncMock = vi.fn();
vi.mock("node:fs", () => ({ existsSync: (p: string) => existsSyncMock(p) }));
vi.mock("node:os", () => ({ homedir: () => "/home/tester" }));
// getToken/resolveConfig/spawn are only used by main() (guarded, not run under test),
// but the imports must resolve — stub them so importing index.ts is side-effect free.
vi.mock("../src/auth.js", () => ({ getToken: vi.fn(), renewSignIn: vi.fn() }));
vi.mock("../src/config.js", () => ({ resolveConfig: vi.fn() }));
vi.mock("node:child_process", () => ({ spawn: vi.fn() }));

const { findUvx, uvxSearchDirs, uvxNotFound, buildPath, buildProxyArgs, buildProxyEnv, launchBridge } = await import(
  "../src/index.js"
);

describe("findUvx", () => {
  beforeEach(() => existsSyncMock.mockReset());

  it("returns the first candidate that exists (~/.local/bin/uvx)", () => {
    existsSyncMock.mockImplementation((p: string) => p === "/home/tester/.local/bin/uvx");
    expect(findUvx()).toBe("/home/tester/.local/bin/uvx");
  });

  it("falls through to a later candidate when earlier ones are absent", () => {
    existsSyncMock.mockImplementation((p: string) => p === "/opt/homebrew/bin/uvx");
    expect(findUvx()).toBe("/opt/homebrew/bin/uvx");
  });

  it("returns null when uvx is nowhere on the candidate list", () => {
    existsSyncMock.mockReturnValue(false);
    expect(findUvx()).toBeNull();
  });

  it("also finds uv's older install place and any directory of PATH", () => {
    existsSyncMock.mockImplementation((p: string) => p === "/home/tester/.cargo/bin/uvx");
    expect(findUvx("/usr/bin")).toBe("/home/tester/.cargo/bin/uvx");
    existsSyncMock.mockImplementation((p: string) => p === "/opt/tools/uv/bin/uvx");
    expect(findUvx("/usr/bin:/opt/tools/uv/bin")).toBe("/opt/tools/uv/bin/uvx");
  });

  it("never looks in the working directory: an empty or relative PATH entry is skipped", () => {
    expect(uvxSearchDirs(".:bin:./node_modules/.bin::/usr/bin")).toEqual([
      "/home/tester/.local/bin",
      "/usr/local/bin",
      "/opt/homebrew/bin",
      "/home/tester/.cargo/bin",
      "/usr/bin",
    ]);
    // A program of that name lies in the working directory and nowhere else: it is not found.
    existsSyncMock.mockImplementation((p: string) => ["uvx", "bin/uvx", "node_modules/.bin/uvx"].includes(p));
    expect(findUvx(".:bin:./node_modules/.bin")).toBeNull();
  });

  it("looks in the usual places first, then PATH, each once", () => {
    expect(uvxSearchDirs("/usr/bin:/usr/local/bin::/opt/x")).toEqual([
      "/home/tester/.local/bin",
      "/usr/local/bin",
      "/opt/homebrew/bin",
      "/home/tester/.cargo/bin",
      "/usr/bin",
      "/opt/x",
    ]);
  });

  it("says where it looked and what to do when uvx is missing", () => {
    const message = uvxNotFound(uvxSearchDirs("/usr/bin"));
    expect(message).toContain("uvx (part of uv) was not found");
    expect(message).toContain("/home/tester/.local/bin, /usr/local/bin, /opt/homebrew/bin, /home/tester/.cargo/bin, /usr/bin");
    expect(message).toContain("https://docs.astral.sh/uv/");
    expect(message).toContain("add the directory that holds uvx to PATH in this connector's environment");
  });
});

describe("buildPath", () => {
  let savedPath: string | undefined;

  beforeEach(() => {
    existsSyncMock.mockReset();
    savedPath = process.env.PATH;
  });
  afterEach(() => {
    if (savedPath === undefined) delete process.env.PATH;
    else process.env.PATH = savedPath;
  });

  it("prepends existing extra dirs and preserves the current PATH entries", () => {
    process.env.PATH = "/usr/bin:/bin";
    // Only the toolbox + homebrew extras "exist".
    existsSyncMock.mockImplementation(
      (p: string) => p === "/home/tester/.toolbox/bin" || p === "/opt/homebrew/bin",
    );
    const parts = buildPath().split(":");
    expect(parts).toContain("/usr/bin");
    expect(parts).toContain("/bin");
    expect(parts).toContain("/home/tester/.toolbox/bin");
    expect(parts).toContain("/opt/homebrew/bin");
    // A non-existent extra is not added.
    expect(parts).not.toContain("/home/tester/.local/bin");
  });

  it("adds all extra dirs when they all exist", () => {
    process.env.PATH = "/usr/bin";
    existsSyncMock.mockReturnValue(true);
    const parts = new Set(buildPath().split(":"));
    for (const d of [
      "/home/tester/.local/bin",
      "/home/tester/.toolbox/bin",
      "/usr/local/bin",
      "/opt/homebrew/bin",
      "/usr/bin",
    ]) {
      expect(parts.has(d)).toBe(true);
    }
  });

  it("deduplicates when an extra dir is already on PATH", () => {
    process.env.PATH = "/usr/local/bin:/usr/bin";
    existsSyncMock.mockImplementation((p: string) => p === "/usr/local/bin");
    const parts = buildPath().split(":");
    expect(parts.filter((p) => p === "/usr/local/bin")).toHaveLength(1);
  });

  it("falls back to a sane default PATH when the env var is unset", () => {
    delete process.env.PATH;
    existsSyncMock.mockReturnValue(false);
    const parts = buildPath().split(":");
    expect(parts).toContain("/usr/bin");
    expect(parts).toContain("/bin");
  });
});

const FORWARDER = "http://127.0.0.1:41234/";

describe("buildProxyArgs", () => {
  it("runs mcp-proxy 0.13.3 over streamablehttp against the loopback forwarder and names no credential", () => {
    expect(buildProxyArgs(FORWARDER)).toEqual(["mcp-proxy==0.13.3", "--transport", "streamablehttp", FORWARDER]);
  });

  it("leaves the mcp SDK version to mcp-proxy instead of pinning it", () => {
    expect(buildProxyArgs(FORWARDER)).not.toContain("--with");
  });

  it.each([
    "https://203.0.113.10:8443/agentcore/mcp/",
    "http://203.0.113.10:8443/agentcore/mcp/",
    "https://127.0.0.1:41234/",
    "http://localhost:41234/",
    "http://0.0.0.0:41234/",
  ])("refuses any address but the forwarder's (%s)", (url) => {
    expect(() => buildProxyArgs(url)).toThrow(/forwarder on the loopback address/);
  });

  it("gives the bridge no certificate option: TLS to the entry is the forwarder's", () => {
    const args = buildProxyArgs(FORWARDER);
    expect(args).not.toContain("--verify-ssl");
    expect(args).not.toContain("--no-verify-ssl");
  });
});

// On a shared machine a command line is readable by every account (`ps`), so neither the person's token nor the
// forwarder's secret may be on the bridge's command line. A process's environment is readable by its own account
// only. The token itself never leaves this process: the bridge has the secret, which is good only at the forwarder.
describe("neither the token nor the forwarder's secret reaches a command line", () => {
  const SECRET = "the-forwarders-secret-for-this-start";

  it("the secret goes to the bridge in its environment, under the name the bridge reads", () => {
    const env = buildProxyEnv(SECRET, { PATH: "/usr/bin", HOME: "/home/tester" });
    expect(env.API_ACCESS_TOKEN).toBe(SECRET);
    // What the bridge needs to start is kept.
    expect(env.PATH).toBe("/usr/bin");
    expect(env.HOME).toBe("/home/tester");
  });

  it("does not put the secret into the proxy's own environment", () => {
    const own = { PATH: "/usr/bin" };
    buildProxyEnv(SECRET, own);
    expect(own).toEqual({ PATH: "/usr/bin" });
  });

  it("keeps a proxy server configured for the machine away from the loopback address", () => {
    expect(buildProxyEnv(SECRET, {}).NO_PROXY).toBe("127.0.0.1");
    expect(buildProxyEnv(SECRET, {}).no_proxy).toBe("127.0.0.1");
    const env = buildProxyEnv(SECRET, { NO_PROXY: "corp.example, .internal", no_proxy: "127.0.0.1" });
    expect(env.NO_PROXY).toBe("corp.example,.internal,127.0.0.1");
    expect(env.no_proxy).toBe("127.0.0.1");
  });

  it("starts the bridge with no argument that holds the secret", async () => {
    const { spawn } = await import("node:child_process");
    const spawnMock = vi.mocked(spawn);
    spawnMock.mockReset();
    spawnMock.mockReturnValue({ on: vi.fn() } as never);

    launchBridge("/usr/local/bin/uvx", { url: FORWARDER, secret: SECRET });

    expect(spawnMock).toHaveBeenCalledTimes(1);
    const [command, args, options] = spawnMock.mock.calls[0] as [string, string[], { env: NodeJS.ProcessEnv }];
    expect(command).toBe("/usr/local/bin/uvx");
    expect(args.join(" ")).not.toContain(SECRET);
    expect(args.join(" ")).not.toMatch(/Bearer|Authorization/);
    expect(options.env.API_ACCESS_TOKEN).toBe(SECRET);
    // The proxy's own environment does not keep it.
    expect(process.env.API_ACCESS_TOKEN).toBeUndefined();
    expect(JSON.stringify(process.env)).not.toContain(SECRET);
  });
});
