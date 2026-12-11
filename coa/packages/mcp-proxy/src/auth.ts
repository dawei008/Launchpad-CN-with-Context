// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * OIDC PKCE authentication with token caching.
 *
 * First run: opens browser for login, caches refresh token.
 * Subsequent runs: refreshes silently using cached refresh token.
 */

import { createServer } from "node:http";
import { randomBytes, createHash } from "node:crypto";
import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { spawn } from "node:child_process";

import { BRIEF, describeFailure, detailOf, status, type Brief } from "./failure.js";
import { http, type HttpResponse } from "./trust.js";

/**
 * The directory of the token cache: `~/.scl`, or SCL_CACHE_DIR (used by tests to avoid touching the real cache).
 *
 * Some clients start a local command with only part of their own environment, sometimes without HOME. Node then
 * takes the home directory from the account database, so the cache is found all the same; only an account that
 * has none ends up here with a sentence instead of a stack trace.
 */
export function cacheDir(): string {
  if (process.env.SCL_CACHE_DIR) return process.env.SCL_CACHE_DIR;
  let home: string;
  try {
    home = homedir();
  } catch (err) {
    throw new Error(
      "Cannot find the home directory for the sign-in cache (~/.scl): HOME is not set and the account has none " +
        `(${err instanceof Error ? err.message : String(err)}). Set HOME in this connector's environment.`,
    );
  }
  return join(home, ".scl");
}

export function cacheFile(): string {
  return join(cacheDir(), "tokens.json");
}
const CALLBACK_PORT = 9876;
const CALLBACK_PATH = "/oauth/callback";

interface TokenCache {
  access_token: string;
  id_token: string;
  refresh_token: string;
  cached_at: number;
}

interface OidcConfig {
  token_endpoint: string;
  authorization_endpoint: string;
}

interface TokenResponse {
  access_token: string;
  id_token?: string;
  refresh_token?: string;
}

/** Narrow `unknown` to an indexable record without a type assertion. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/** Narrow an unknown JSON body to a TokenResponse (requires a string access_token). */
function isTokenResponse(value: unknown): value is TokenResponse {
  return isRecord(value) && typeof value.access_token === "string";
}

function parseTokenResponse(value: unknown): TokenResponse {
  if (!isTokenResponse(value)) {
    throw new Error("Malformed token response: missing access_token");
  }
  return value;
}

export async function getToken(clientId: string, issuerUrl: string): Promise<string> {
  const cached = loadCache();

  if (cached?.refresh_token) {
    const token = await refreshToken(clientId, issuerUrl, cached.refresh_token);
    if (token) return token;
  } else {
    process.stderr.write(`No sign-in is cached in ${cacheFile()}.\n`);
  }

  return pkceFlow(clientId, issuerUrl);
}

/**
 * What a renewal with the cached refresh token came to.
 *
 * `expired`: the provider refused the refresh token (24 hours without use, 30 days after the sign-in, signed out,
 * disabled), or no sign-in is cached; only a new sign-in helps. `unreachable`: the provider could not be asked, or
 * answered with an error of its own; asking again later may help.
 */
export type Renewal =
  | { kind: "token"; token: string }
  | { kind: "expired"; reason: string }
  | { kind: "unreachable"; reason: string; brief: Brief };

/**
 * How long a renewal may take, discovery and token call together. A provider that accepts the connection and never
 * answers would otherwise hold the request until the bridge's own read limit (300 s) ends the bridge.
 */
export const RENEWAL_TIMEOUT_MS = 10_000;

/** Renew with the refresh token in the cache file, read anew each time: another client may have signed in since. */
export async function renewSignIn(
  clientId: string,
  issuerUrl: string,
  timeoutMs = RENEWAL_TIMEOUT_MS,
): Promise<Renewal> {
  const cached = loadCache();
  if (!cached?.refresh_token) return { kind: "expired", reason: `no sign-in is cached in ${cacheFile()}` };
  return exchangeRefreshToken(clientId, issuerUrl, cached.refresh_token, timeoutMs);
}

const unreachable = (err: unknown): Renewal => ({
  kind: "unreachable",
  reason: detailOf(err),
  brief: describeFailure(err),
});

/** `error` and `error_description` of an OAuth error answer (RFC 6749 §5.2), when the body has them. */
async function oauthError(resp: HttpResponse): Promise<string> {
  try {
    const body: unknown = await resp.json();
    if (isRecord(body) && typeof body.error === "string") {
      const description = typeof body.error_description === "string" ? `: ${body.error_description}` : "";
      return `${body.error}${description}`.slice(0, 200);
    }
  } catch {
    // no JSON body: the status says enough
  }
  return `HTTP ${resp.status}`;
}

export async function exchangeRefreshToken(
  clientId: string,
  issuerUrl: string,
  refreshTokenValue: string,
  timeoutMs = RENEWAL_TIMEOUT_MS,
): Promise<Renewal> {
  const signal = AbortSignal.timeout(timeoutMs);
  let resp: HttpResponse;
  try {
    const { token_endpoint } = await discoverEndpoints(issuerUrl, signal);
    resp = await http(token_endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "refresh_token",
        client_id: clientId,
        refresh_token: refreshTokenValue,
      }),
      signal,
    });
  } catch (err) {
    return unreachable(err);
  }

  if (!resp.ok) {
    // A refresh token that has expired, was revoked or belongs to a session that ended is refused with 400
    // (`invalid_grant`; RFC 6749 §5.2); 401 is a client the provider no longer knows. Either way only a new
    // sign-in helps. Any other status is the provider's own trouble.
    const reason = await oauthError(resp);
    return resp.status === 400 || resp.status === 401
      ? { kind: "expired", reason }
      : { kind: "unreachable", reason, brief: status(resp.status) };
  }

  let data: TokenResponse;
  try {
    data = parseTokenResponse(await resp.json());
  } catch (err) {
    return { kind: "unreachable", reason: detailOf(err), brief: BRIEF.malformed };
  }
  try {
    saveCache({
      access_token: data.access_token,
      id_token: data.id_token || "",
      refresh_token: data.refresh_token || refreshTokenValue,
    });
  } catch (err) {
    // The renewed token works all the same; the next start may need the browser.
    process.stderr.write(
      `Could not write the sign-in cache ${cacheFile()}: ${detailOf(err)}. The renewed token is used from memory.\n`,
    );
  }
  return { kind: "token", token: data.id_token || data.access_token };
}

function isOidcConfig(value: unknown): value is OidcConfig {
  return (
    isRecord(value) &&
    typeof value.token_endpoint === "string" &&
    typeof value.authorization_endpoint === "string"
  );
}

export async function discoverEndpoints(issuerUrl: string, signal?: AbortSignal): Promise<OidcConfig> {
  const url = `${issuerUrl}/.well-known/openid-configuration`;
  const resp = await (signal === undefined ? http(url) : http(url, { signal }));
  if (!resp.ok) throw new Error(`OIDC discovery failed: ${resp.status}`);
  const body: unknown = await resp.json();
  if (!isOidcConfig(body)) {
    throw new Error("Malformed OIDC discovery document: missing token/authorization endpoint");
  }
  return body;
}

/** The renewal at start: a token, or `null` (with the reason on stderr) to sign in through the browser instead. */
export async function refreshToken(
  clientId: string,
  issuerUrl: string,
  refreshTokenValue: string,
): Promise<string | null> {
  const renewal = await exchangeRefreshToken(clientId, issuerUrl, refreshTokenValue);
  if (renewal.kind === "token") return renewal.token;
  process.stderr.write(`Token refresh failed, falling back to browser login: ${renewal.reason}\n`);
  return null;
}

/**
 * True when `raw` is a well-formed absolute http(s) URL safe to pass to the OS
 * browser opener.
 *
 * Rejects any other scheme — `file:`, `javascript:`, and the `cmd:`-style
 * schemes Windows shell handlers may act on — plus quote and newline
 * characters, which are the building blocks of argument-splitting attacks
 * against command-line parsers. Percent-encoding is allowed: the query string
 * legitimately contains `%` (e.g. the encoded `redirect_uri`).
 */
export function isSafeBrowserUrl(raw: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    return false;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
  return !/["'\r\n]/.test(raw);
}

/**
 * The `[command, argv]` pair used to open `url` in the platform browser.
 * The URL is always its own argv entry and no shell is involved: `cmd /c start`
 * re-parses arguments, and PowerShell treats the `&` in OAuth URLs as an operator.
 */
export function browserOpenCommand(platform: string, url: string): [string, string[]] {
  if (platform === "darwin") return ["open", [url]];
  if (platform === "win32") return ["rundll32.exe", ["url.dll,FileProtocolHandler", url]];
  return ["xdg-open", [url]];
}

/* v8 ignore start -- interactive browser + local-callback-server OAuth flow;
   exercised by integration/manual login, not unit-testable without a real
   browser and loopback HTTP server. The pure token helpers above are covered. */

/** Open `url` in the platform browser without going through a shell. */
function openInBrowser(url: string): void {
  const [command, args] = browserOpenCommand(process.platform, url);
  spawn(command, args, { detached: true, stdio: "ignore" }).unref();
}
async function pkceFlow(clientId: string, issuerUrl: string): Promise<string> {
  const verifier = randomBytes(64).toString("base64url").slice(0, 128);
  const challenge = createHash("sha256").update(verifier).digest("base64url");
  const state = randomBytes(32).toString("base64url");
  const redirectUri = `http://localhost:${CALLBACK_PORT}${CALLBACK_PATH}`;

  const { authorization_endpoint, token_endpoint } = await discoverEndpoints(issuerUrl);

  // Start local callback server and wait for the auth code
  const code = await new Promise<string>((resolve, reject) => {
    const server = createServer((req, res) => {
      const url = new URL(req.url!, `http://localhost:${CALLBACK_PORT}`);
      if (url.pathname !== CALLBACK_PATH) {
        res.writeHead(404);
        res.end();
        return;
      }

      const reqState = url.searchParams.get("state");
      const reqCode = url.searchParams.get("code");
      const error = url.searchParams.get("error");

      if (error) {
        res.writeHead(400);
        res.end("Authentication failed");
        server.close();
        reject(new Error(`OAuth error: ${error}`));
        return;
      }

      if (reqCode && reqState === state) {
        res.writeHead(200, { "Content-Type": "text/html" });
        res.end("<html><body><h1>Login successful!</h1><p>You can close this tab.</p></body></html>");
        server.close();
        resolve(reqCode);
      } else {
        res.writeHead(400);
        res.end("Invalid callback");
        server.close();
        reject(new Error("State mismatch"));
      }
    });

    server.listen(CALLBACK_PORT, "localhost", () => {
      const params = new URLSearchParams({
        response_type: "code",
        client_id: clientId,
        redirect_uri: redirectUri,
        scope: "openid email profile",
        state,
        code_challenge: challenge,
        code_challenge_method: "S256",
      });
      const loginUrl = `${authorization_endpoint}?${params}`;

      process.stderr.write("Opening browser for login...\n");
      process.stderr.write(`If browser doesn't open, visit: ${loginUrl}\n`);

      // Only hand the URL to the OS opener once it is a validated http(s) URL.
      // `authorization_endpoint` comes from the remote OIDC discovery document,
      // so it is untrusted input on this command line.
      if (isSafeBrowserUrl(loginUrl)) {
        openInBrowser(loginUrl);
      } else {
        process.stderr.write("Refusing to open a non-http(s) authorization URL.\n");
      }
    });

    setTimeout(() => {
      server.close();
      reject(new Error("Login timeout (120s)"));
    }, 120_000);
  });

  // Exchange code for tokens
  const resp = await http(token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: clientId,
      code,
      redirect_uri: redirectUri,
      code_verifier: verifier,
    }),
  });

  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`Token exchange failed: ${resp.status} ${body}`);
  }

  const data = parseTokenResponse(await resp.json());
  saveCache({
    access_token: data.access_token,
    id_token: data.id_token || "",
    refresh_token: data.refresh_token || "",
  });

  return data.id_token || data.access_token;
}
/* v8 ignore stop */

function isTokenCache(value: unknown): value is TokenCache {
  return (
    isRecord(value) &&
    typeof value.access_token === "string" &&
    typeof value.id_token === "string" &&
    typeof value.refresh_token === "string" &&
    typeof value.cached_at === "number"
  );
}

export function loadCache(): TokenCache | null {
  const file = cacheFile();
  // A missing cache file is the normal first-run case — stay silent.
  if (!existsSync(file)) return null;
  try {
    const parsed: unknown = JSON.parse(readFileSync(file, "utf-8"));
    return isTokenCache(parsed) ? parsed : null;
  } catch (err) {
    // The file exists but is unreadable/corrupt — that is unexpected, so surface it.
    process.stderr.write(
      `Token cache at ${file} could not be read: ${err instanceof Error ? err.message : String(err)}\n`,
    );
    return null;
  }
}

/**
 * Write the cache file: to a file of this process's own first, readable by this account only, then renamed over
 * the old one. Another proxy reading the cache at that moment sees the old file or the new one, never half of one,
 * and a cache file that was readable by others before is not any more.
 */
export function saveCache(tokens: Omit<TokenCache, "cached_at">): void {
  mkdirSync(cacheDir(), { recursive: true, mode: 0o700 });
  const file = cacheFile();
  const partial = `${file}.${process.pid}.tmp`;
  try {
    writeFileSync(partial, JSON.stringify({ ...tokens, cached_at: Date.now() }), { mode: 0o600 });
    chmodSync(partial, 0o600);
    renameSync(partial, file);
  } catch (err) {
    rmSync(partial, { force: true });
    throw err;
  }
}
