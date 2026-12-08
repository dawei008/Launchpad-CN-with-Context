// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * COA MCP Proxy
 *
 * Stdio bridge to AgentCore MCP Runtime with OIDC PKCE auth.
 * Reads its settings from the environment. Caches the refresh token for the length of the sign-in.
 */

import { spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";

import { getToken } from "./auth.js";
import { resolveConfig } from "./config.js";
import { loadCaFile, setTrustedCa } from "./trust.js";

export function findUvx(): string | null {
  const home = homedir();
  const candidates = [
    join(home, ".local/bin/uvx"),
    "/usr/local/bin/uvx",
    "/opt/homebrew/bin/uvx",
  ];
  for (const p of candidates) {
    if (existsSync(p)) return p;
  }
  return null;
}

/**
 * uvx arguments for the stdio-to-HTTP bridge. mcp-proxy 0.13.x declares
 * `mcp>=1.30.0,<2` itself (the v2 SDK removed the `request_ctx` API it uses),
 * so the SDK version is resolved by mcp-proxy and not pinned here.
 *
 * No credential is among them: a command line is readable by every account of
 * the machine (`ps`). The token goes to the bridge in its environment
 * ({@link buildProxyEnv}).
 */
export function buildProxyArgs(runtimeUrl: string, caFile?: string): string[] {
  if (caFile !== undefined && !isAbsolute(caFile)) {
    // --verify-ssl takes a path or a boolean word; only an absolute path can never be read as "disable".
    throw new Error("The CA file must be given to the bridge as an absolute path");
  }
  return [
    "mcp-proxy==0.13.3",
    "--transport", "streamablehttp",
    // A private CA to verify the server against. The bridge is never told to skip verification.
    ...(caFile ? ["--verify-ssl", caFile] : []),
    runtimeUrl,
  ];
}

/**
 * The bridge's environment: `base` plus the signed-in person's token under
 * `API_ACCESS_TOKEN`, which mcp-proxy sends as `Authorization: Bearer <token>`
 * (0.13.3, `__main__.py`). A process's environment is readable by its own
 * account only. `base` is not changed: the token is in the bridge's environment
 * and nowhere else.
 */
export function buildProxyEnv(token: string, base: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  return { ...base, API_ACCESS_TOKEN: token };
}

/** Start the bridge: the token in its environment, never on its command line. */
export function launchBridge(
  uvxPath: string,
  token: string,
  config: { runtimeUrl: string; caFile?: string },
): ChildProcess {
  return spawn(uvxPath, buildProxyArgs(config.runtimeUrl, config.caFile), {
    stdio: "inherit",
    env: buildProxyEnv(token, process.env),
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
   real child process. The helpers above (findUvx, buildPath, launchBridge) are covered. */
async function main(): Promise<void> {
  // Enrich PATH for child processes (uvx, credential helpers)
  process.env.PATH = buildPath();

  const config = await resolveConfig();
  if (config.caFile) {
    // Fails here, before any network call, if the file is missing or is not a certificate.
    setTrustedCa(loadCaFile(config.caFile));
    process.stderr.write(`Trusting the CA certificate in ${config.caFile}\n`);
  }

  process.stderr.write("Authenticating...\n");
  const token = await getToken(config.clientId, config.issuer);
  process.stderr.write("Authenticated.\n");

  const uvxPath = findUvx();
  if (!uvxPath) {
    process.stderr.write("ERROR: uvx not found. Install uv: https://docs.astral.sh/uv/\n");
    process.exit(1);
  }

  const child = launchBridge(uvxPath, token, config);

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
