// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * COA MCP Proxy
 *
 * Stdio bridge to AgentCore MCP Runtime with OIDC PKCE auth.
 * Reads its settings from the environment. Caches the refresh token for the length of the sign-in and renews the
 * token with it while it runs.
 */

import { spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";

import { getToken, renewSignIn } from "./auth.js";
import { resolveConfig } from "./config.js";
import { startForwarder } from "./forward.js";
import { SignIn } from "./session.js";
import { ignoreTlsSwitch, loadCaFile, setTrustedCa } from "./trust.js";

/**
 * Where uvx is looked for: the places uv's installers and Homebrew put it, then every absolute directory of PATH. Some
 * clients start a local command with a short PATH of their own, so the usual places come first.
 */
export function uvxSearchDirs(path = process.env.PATH ?? ""): string[] {
  const home = homedir();
  const dirs = [join(home, ".local/bin"), "/usr/local/bin", "/opt/homebrew/bin", join(home, ".cargo/bin")];
  for (const dir of path.split(":")) {
    // Only absolute directories: a relative one (".", "bin") is the client's working directory, and a program of
    // that name there would be started with the forwarder's secret.
    if (isAbsolute(dir) && !dirs.includes(dir)) dirs.push(dir);
  }
  return dirs;
}

export function findUvx(path?: string): string | null {
  for (const dir of uvxSearchDirs(path)) {
    const candidate = join(dir, "uvx");
    if (existsSync(candidate)) return candidate;
  }
  return null;
}

export function uvxNotFound(dirs: string[]): string {
  return (
    `ERROR: uvx (part of uv) was not found. Looked in: ${dirs.join(", ")}.\n` +
    "Install uv (https://docs.astral.sh/uv/getting-started/installation/). If it is installed somewhere else, " +
    "add the directory that holds uvx to PATH in this connector's environment.\n"
  );
}

/**
 * uvx arguments for the stdio-to-HTTP bridge. mcp-proxy 0.13.x declares
 * `mcp>=1.30.0,<2` itself (the v2 SDK removed the `request_ctx` API it uses),
 * so the SDK version is resolved by mcp-proxy and not pinned here.
 *
 * The bridge talks to the loopback forwarder ({@link startForwarder}), never to the entry: the forwarder holds
 * the person's token and the TLS connection to the entry. No credential is among the arguments: a command line
 * is readable by every account of the machine (`ps`).
 */
export function buildProxyArgs(forwarderUrl: string): string[] {
  const url = new URL(forwarderUrl);
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1") {
    throw new Error("The bridge is only ever pointed at the forwarder on the loopback address");
  }
  return ["mcp-proxy==0.13.3", "--transport", "streamablehttp", forwarderUrl];
}

/** `value` with `127.0.0.1` added to a comma-separated host list. */
function withLoopback(value: string | undefined): string {
  const hosts = (value ?? "").split(",").map((h) => h.trim()).filter(Boolean);
  return [...new Set([...hosts, "127.0.0.1"])].join(",");
}

/**
 * The bridge's environment: `base` plus the forwarder's secret under `API_ACCESS_TOKEN`, which mcp-proxy sends
 * as `Authorization: Bearer <value>` (0.13.3, `__main__.py`). A process's environment is readable by its own
 * account only. The loopback address is added to NO_PROXY, so that a proxy server configured for the machine
 * never sees the secret. `base` is not changed.
 */
export function buildProxyEnv(secret: string, base: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  return {
    ...base,
    API_ACCESS_TOKEN: secret,
    NO_PROXY: withLoopback(base.NO_PROXY),
    no_proxy: withLoopback(base.no_proxy),
  };
}

/** Start the bridge: the forwarder's secret in its environment, never on its command line. */
export function launchBridge(uvxPath: string, forwarder: { url: string; secret: string }): ChildProcess {
  return spawn(uvxPath, buildProxyArgs(forwarder.url), {
    stdio: "inherit",
    env: buildProxyEnv(forwarder.secret, process.env),
  });
}

export function buildPath(): string {
  const home = homedir();
  const extra = [
    join(home, ".local/bin"),
    join(home, ".toolbox/bin"),
    "/usr/local/bin",
    "/opt/homebrew/bin",
  ];
  const current = process.env.PATH || "/usr/bin:/bin";
  const parts = new Set(current.split(":"));
  for (const p of extra) {
    if (existsSync(p)) parts.add(p);
  }
  return [...parts].join(":");
}

/* v8 ignore start -- stdio bridge: spawns the uvx child, wires process signals
   and exit codes; exercised end-to-end at runtime, not unit-testable without a
   real child process. The helpers above (findUvx, buildPath, launchBridge) and the
   forwarder are covered. */
async function main(): Promise<void> {
  // Enrich PATH for child processes (uvx, credential helpers)
  process.env.PATH = buildPath();

  // Certificates are always verified: a client that passes NODE_TLS_REJECT_UNAUTHORIZED=0 on does not change that.
  if (ignoreTlsSwitch()) {
    process.stderr.write("NODE_TLS_REJECT_UNAUTHORIZED is ignored: the proxy always verifies certificates.\n");
  }

  const config = await resolveConfig();
  // Before the sign-in: nobody should sign in in the browser only to learn that the bridge cannot start.
  const uvxPath = findUvx();
  if (!uvxPath) {
    process.stderr.write(uvxNotFound(uvxSearchDirs()));
    process.exit(1);
  }
  if (config.caFile) {
    // Fails here, before any network call, if the file is missing or is not a certificate.
    setTrustedCa(loadCaFile(config.caFile));
    process.stderr.write(`Trusting the CA certificate in ${config.caFile}\n`);
  }

  process.stderr.write("Authenticating...\n");
  const first = await getToken(config.clientId, config.issuer);
  process.stderr.write("Authenticated.\n");

  const signIn = new SignIn(() => renewSignIn(config.clientId, config.issuer), first);
  const forwarder = await startForwarder(config.runtimeUrl, signIn);
  const child = launchBridge(uvxPath, forwarder);

  child.on("exit", (code) => process.exit(code ?? 1));
  child.on("error", (err) => {
    process.stderr.write(`Failed to launch mcp-proxy: ${err.message}\n`);
    process.exit(1);
  });
}

// Only auto-run when executed directly (not when imported by tests).
if (process.argv[1] && import.meta.url === `file://${process.argv[1]}`) {
  main().catch((err) => {
    process.stderr.write(`ERROR: ${err.message}\n`);
    process.exit(1);
  });
}
/* v8 ignore stop */
