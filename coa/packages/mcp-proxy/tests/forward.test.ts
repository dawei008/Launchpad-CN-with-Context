// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The loopback forwarder between the bridge and the entry: it puts the person's current token on every request
 * and renews it with the cached refresh token, so a client that keeps one connection open for hours goes on
 * working; when the sign-in itself has ended it answers with a sentence that says so.
 *
 * One plain-HTTP server stands in for the identity provider (discovery, token endpoint) and for the entry's MCP
 * route (a token it does not know, or no longer accepts, gets the entry's own 401). Certificates are made at test
 * time with the deployment's issuer code.
 */

import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { mkdtempSync } from "node:fs";
import { createServer as createHttpServer, request as httpRequest, type IncomingMessage, type Server } from "node:http";
import { createServer as createHttpsServer } from "node:https";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  createCertificateAuthority,
  issueServerCertificate,
} from "../../../infra/lib/constructs/cn/entry/lambda/x509";

const DIR = mkdtempSync(join(tmpdir(), "coa-mcp-proxy-forward-"));
process.env.SCL_CACHE_DIR = join(DIR, "cache");

const { saveCache, renewSignIn } = await import("../src/auth.js");
const { SignIn } = await import("../src/session.js");
const { startForwarder, SIGN_IN_EXPIRED, FORWARDER_ERROR_CODE } = await import("../src/forward.js");
const { setTrustedCa } = await import("../src/trust.js");

const CLIENT = "coa-mcp-cli";

/** A token shaped like the provider's: three base64url parts, `exp` in the middle one. */
function jwt(name: string, expiresInSeconds: number): string {
  const part = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");
  return `${part({ alg: "RS256" })}.${part({ name, exp: Math.floor(Date.now() / 1000) + expiresInSeconds })}.c2ln`;
}

const nameOf = (token: string) => JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString()).name;

interface Stand {
  /** Tokens the entry accepts. */
  valid: Set<string>;
  /** What the token endpoint does with a refresh token: answer, refuse, fail, or accept and never answer. */
  refresh: "issue" | "expired" | "down" | "hang";
  issued: number;
  refreshCalls: string[];
  entryCalls: Array<{ token: string; status: number; session?: string; body: string; host?: string }>;
  /** A status the entry answers every MCP request with, instead of looking at the token. */
  entryStatus?: number;
  /** The body of that answer, instead of the entry's JSON message. */
  entryBody?: string;
  /** The entry starts an event-stream answer and then drops the connection. */
  entryCuts?: boolean;
}

/** Answers held open by a provider that never answers; ended after each test. */
const hanging: Array<import("node:http").ServerResponse> = [];
/** The refresh token the cache starts with, and the ones the stand-in provider issues. */
const refreshValue = (n: number) => `refresh-token-value-${n}`;

let stand: Stand;
let server: Server;
let origin: string;

function handle(req: IncomingMessage, body: string, res: import("node:http").ServerResponse): void {
  const url = req.url ?? "";
  if (url === "/idp/.well-known/openid-configuration") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ token_endpoint: `${origin}/idp/token`, authorization_endpoint: `${origin}/idp/auth` }));
    return;
  }
  if (url === "/idp/token") {
    stand.refreshCalls.push(new URLSearchParams(body).get("refresh_token") ?? "");
    if (stand.refresh === "hang") {
      hanging.push(res);
      return;
    }
    if (stand.refresh === "down") {
      res.writeHead(503).end();
      return;
    }
    if (stand.refresh === "expired") {
      res.writeHead(400, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "invalid_grant", error_description: "Token is not active" }));
      return;
    }
    stand.issued += 1;
    const token = jwt(`tok-${stand.issued + 1}`, 3600);
    stand.valid.add(token);
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ access_token: "access", id_token: token, refresh_token: refreshValue(stand.issued + 1) }));
    return;
  }
  if (url === "/agentcore/mcp/") {
    const token = (req.headers.authorization ?? "").replace(/^Bearer /, "");
    const session = req.headers["mcp-session-id"] as string | undefined;
    const status = stand.entryStatus ?? (stand.valid.has(token) ? 200 : 401);
    stand.entryCalls.push({ token, status, session, body, host: req.headers.host });
    if (status === 401) {
      res.writeHead(401, { "Content-Type": "application/json", "WWW-Authenticate": 'Bearer error="invalid_token"' });
      res.end(JSON.stringify({ message: "A valid token is required." }));
      return;
    }
    if (status !== 200) {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(stand.entryBody ?? JSON.stringify({ message: "The service is busy." }));
      return;
    }
    if (stand.entryCuts) {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write("event: message\ndata: {\"jsonrpc\": \"2.0\"");
      setTimeout(() => res.socket?.destroy(), 50);
      return;
    }
    const message = JSON.parse(body);
    if (message.id === undefined) {
      res.writeHead(202).end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json", "Mcp-Session-Id": session ?? "s-1" });
    res.end(JSON.stringify({ jsonrpc: "2.0", id: message.id, result: { method: message.method, as: nameOf(token) } }));
    return;
  }
  res.writeHead(404).end();
}

beforeAll(async () => {
  server = createHttpServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => handle(req, body, res));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

afterAll(() => new Promise<void>((resolve) => server.close(() => resolve())));

const stops: Array<() => Promise<void>> = [];

beforeEach(() => {
  stand = { valid: new Set(), refresh: "issue", issued: 0, refreshCalls: [], entryCalls: [] };
  saveCache({ access_token: "access", id_token: "", refresh_token: refreshValue(1) });
});

afterEach(async () => {
  while (hanging.length) hanging.pop()!.destroy();
  vi.restoreAllMocks();
  setTrustedCa(undefined);
  while (stops.length) await stops.pop()!();
});

/** A forwarder to the stand-in entry, signed in with `first`. */
let stderr: ReturnType<typeof vi.spyOn>;
/** Everything the forwarder wrote to stderr in this test. */
const stderrText = () => stderr.mock.calls.map((call: unknown[]) => String(call[0])).join("");

async function forwarderFor(
  first: string,
  upstream = `${origin}/agentcore/mcp/`,
  connectTimeoutMs?: number,
  renewalTimeoutMs?: number,
) {
  stderr = vi.spyOn(process.stderr, "write").mockReturnValue(true);
  const signIn = new SignIn(() => renewSignIn(CLIENT, `${origin}/idp`, renewalTimeoutMs), first);
  const forwarder = await startForwarder(upstream, signIn, connectTimeoutMs);
  stops.push(() => forwarder.close());
  return forwarder;
}

interface Answer {
  status: number;
  headers: Record<string, string | string[] | undefined>;
  body: string;
}

/** What the bridge does: POST one JSON-RPC message to the address it was given, with the bearer it was given. */
function post(
  forwarder: { url: string; secret: string },
  message: object,
  headers: Record<string, string> = {},
  bearer = forwarder.secret,
): Promise<Answer> {
  return new Promise((resolve, reject) => {
    const req = httpRequest(
      forwarder.url,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json, text/event-stream",
          Authorization: `Bearer ${bearer}`,
          ...headers,
        },
      },
      (res) => {
        let body = "";
        res.on("data", (chunk) => (body += chunk));
        res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body }));
        res.on("error", reject);
        res.on("aborted", () => reject(new Error("the answer was cut off")));
      },
    );
    req.on("error", reject);
    req.end(JSON.stringify(message));
  });
}

const call = (id: number) => ({ jsonrpc: "2.0", id, method: "tools/call", params: { name: "query", arguments: {} } });

describe("a connection that stays open past the token's expiry", () => {
  it("goes on answering: the entry's refusal of the old token is met by a renewal and the request is sent again", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);

    const init = await post(forwarder, { jsonrpc: "2.0", id: 1, method: "initialize", params: {} });
    expect(init.status).toBe(200);
    expect(JSON.parse(init.body).result.as).toBe("tok-1");
    const session = init.headers["mcp-session-id"] as string;
    expect(session).toBe("s-1");

    // The hour is up: the entry no longer takes the first token.
    stand.valid.delete(first);

    const later = await post(forwarder, call(2), { "Mcp-Session-Id": session });
    expect(later.status).toBe(200);
    expect(JSON.parse(later.body)).toEqual({ jsonrpc: "2.0", id: 2, result: { method: "tools/call", as: "tok-2" } });
    // One renewal, with the cached refresh token; the same MCP session on both attempts.
    expect(stand.refreshCalls).toEqual([refreshValue(1)]);
    expect(stand.entryCalls.slice(-2).map((c) => [nameOf(c.token), c.status, c.session])).toEqual([
      ["tok-1", 401, "s-1"],
      ["tok-2", 200, "s-1"],
    ]);

    // From now on the renewed token is used without asking the provider again.
    const third = await post(forwarder, call(3), { "Mcp-Session-Id": session });
    expect(JSON.parse(third.body).result.as).toBe("tok-2");
    expect(stand.refreshCalls).toHaveLength(1);
  });

  it("renews ahead of time without making the request wait, so the entry never refuses a token", async () => {
    const first = jwt("tok-1", 30);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);

    // Within a minute of its expiry: the request goes on with the token it has, the renewal runs beside it.
    expect(JSON.parse((await post(forwarder, call(1))).body).result.as).toBe("tok-1");
    await vi.waitFor(() => expect(stand.refreshCalls).toHaveLength(1));
    await vi.waitFor(async () => expect(JSON.parse((await post(forwarder, call(2))).body).result.as).toBe("tok-2"));
    expect(stand.entryCalls.every((c) => c.status === 200)).toBe(true);
    expect(stand.refreshCalls).toHaveLength(1);
  });

  it("asks the provider once when several requests find the token expired together", async () => {
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const answers = await Promise.all([1, 2, 3].map((id) => post(forwarder, call(id))));
    expect(answers.map((a) => JSON.parse(a.body).result.as)).toEqual(["tok-2", "tok-2", "tok-2"]);
    expect(stand.refreshCalls).toHaveLength(1);
  });

  it("keeps the renewed sign-in in the cache file, so the next start needs no browser", async () => {
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    await post(forwarder, call(1));
    const { loadCache } = await import("../src/auth.js");
    expect(loadCache()?.refresh_token).toBe(refreshValue(2));
    expect(nameOf(loadCache()?.id_token ?? "")).toBe("tok-2");
  });
});

describe("a sign-in that has ended", () => {
  it("is answered with a JSON-RPC error that says to reconnect, not with a 401, a time-out or an exit", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", 3600)); // not known to the entry: refused with 401

    const started = Date.now();
    const answer = await post(forwarder, call(7));
    expect(Date.now() - started).toBeLessThan(5000);
    expect(answer.status).toBe(200);
    const body = JSON.parse(answer.body);
    expect(body.id).toBe(7);
    expect(body.error.message).toContain("登录已过期，请重新连接这个连接器以重新登录");
    expect(body.error.message).toBe(SIGN_IN_EXPIRED);
    expect(body.result).toBeUndefined();
  });

  it("is answered the same way, without calling the entry, when the token has already run out", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const body = JSON.parse((await post(forwarder, call(8))).body);
    expect(body.error.message).toBe(SIGN_IN_EXPIRED);
    expect(stand.entryCalls).toHaveLength(0);
  });

  it("works again once the person has signed in anew in another client (a fresh cache file)", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    expect(JSON.parse((await post(forwarder, call(1))).body).error.message).toBe(SIGN_IN_EXPIRED);

    stand.refresh = "issue";
    saveCache({ access_token: "access", id_token: "", refresh_token: "r-new" });
    expect(JSON.parse((await post(forwarder, call(2))).body).result.as).toBe("tok-2");
    expect(stand.refreshCalls.at(-1)).toBe("r-new");
  });

  it("is treated as ended when the cache file was removed to force a new sign-in", async () => {
    const { rmSync } = await import("node:fs");
    rmSync(join(DIR, "cache", "tokens.json"));
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    expect(JSON.parse((await post(forwarder, call(1))).body).error.message).toBe(SIGN_IN_EXPIRED);
    expect(stand.refreshCalls).toHaveLength(0);
  });

  it("accepts a notification without passing it on (it has no answer to carry the error)", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const answer = await post(forwarder, { jsonrpc: "2.0", method: "notifications/initialized" });
    expect(answer.status).toBe(202);
    expect(stand.entryCalls).toHaveLength(0);
  });
});

describe("other failures reach the client as a sentence, and the connection survives them", () => {
  it("a provider that does not answer: try again later, and the same forwarder works when it is back", async () => {
    stand.refresh = "down";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const failed = JSON.parse((await post(forwarder, call(1))).body);
    expect(failed.error.message).toMatch(/稍后再试/);
    expect(failed.error.message).not.toBe(SIGN_IN_EXPIRED);

    stand.refresh = "issue";
    expect(JSON.parse((await post(forwarder, call(2))).body).result.as).toBe("tok-2");
  });

  it("a token that has not run out is still used while the provider is down", async () => {
    stand.refresh = "down";
    const first = jwt("tok-1", 30); // inside the renewal margin, still good
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);
    expect(JSON.parse((await post(forwarder, call(1))).body).result.as).toBe("tok-1");
    // The renewal beside the request ends in this test, not in the next one's stand-in.
    await vi.waitFor(() => expect(stderrText()).toContain("Token renewal failed"));
  });

  it("an entry error other than 401 becomes a JSON-RPC error with the entry's message", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    stand.entryStatus = 503;
    const forwarder = await forwarderFor(first);
    const answer = await post(forwarder, call(4));
    expect(answer.status).toBe(200);
    const body = JSON.parse(answer.body);
    expect(body.id).toBe(4);
    expect(body.error.message).toContain("503");
    expect(body.error.message).toContain("The service is busy.");
    expect(stand.refreshCalls).toHaveLength(0);
  });

  it("an entry error on a notification is accepted and goes no further (the bridge would end on it)", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    stand.entryStatus = 503;
    const forwarder = await forwarderFor(first);
    const answer = await post(forwarder, { jsonrpc: "2.0", method: "notifications/initialized" });
    expect(answer.status).toBe(202);
    expect(stand.entryCalls).toHaveLength(1);
  });

  it("an entry that cannot be reached becomes a JSON-RPC error", async () => {
    const closed = createHttpServer();
    await new Promise<void>((resolve) => closed.listen(0, "127.0.0.1", resolve));
    const port = (closed.address() as AddressInfo).port;
    await new Promise<void>((resolve) => closed.close(() => resolve()));
    const forwarder = await forwarderFor(jwt("tok-1", 3600), `http://127.0.0.1:${port}/agentcore/mcp/`);
    const body = JSON.parse((await post(forwarder, call(5))).body);
    expect(body.id).toBe(5);
    expect(body.error.message).toMatch(/连不上入口/);
  });

  it("an entry that does not accept the connection is answered before the bridge's own 30 s run out", async () => {
    // TEST-NET-3 (RFC 5737): nothing answers there, whether the packets are dropped or refused.
    const forwarder = await forwarderFor(jwt("tok-1", 3600), "http://203.0.113.1:8443/agentcore/mcp/", 500);
    const started = Date.now();
    const body = JSON.parse((await post(forwarder, call(6))).body);
    expect(Date.now() - started).toBeLessThan(5000);
    expect(body.error.message).toMatch(/连不上入口/);
  });
});

describe("the forwarder itself", () => {
  it("listens on the loopback address only", async () => {
    const forwarder = await forwarderFor(jwt("tok-1", 3600));
    expect(new URL(forwarder.url).hostname).toBe("127.0.0.1");
    expect(new URL(forwarder.url).protocol).toBe("http:");
  });

  it("refuses a request without its secret and passes nothing on (another account of the machine)", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);
    for (const bearer of ["", "wrong", forwarder.secret.slice(1), `${forwarder.secret}x`]) {
      expect((await post(forwarder, call(1), {}, bearer)).status).toBe(401);
    }
    expect(stand.entryCalls).toHaveLength(0);
  });

  it("forwards to the one MCP address only", async () => {
    const forwarder = await forwarderFor(jwt("tok-1", 3600));
    const other = { url: `${forwarder.url}other`, secret: forwarder.secret };
    expect((await post(other, call(1))).status).toBe(404);
    expect(stand.entryCalls).toHaveLength(0);
  });

  it("never sends its own secret to the entry, only the person's token", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);
    await post(forwarder, call(1));
    expect(stand.entryCalls[0].token).toBe(first);
    expect(JSON.stringify(stand.entryCalls)).not.toContain(forwarder.secret);
  });

  it("makes a new secret for every start", async () => {
    const a = await forwarderFor(jwt("tok-1", 3600));
    const b = await forwarderFor(jwt("tok-1", 3600));
    expect(a.secret).not.toBe(b.secret);
    expect(a.secret.length).toBeGreaterThanOrEqual(43);
  });
});

describe("an entry with a certificate from a private CA", () => {
  const ca = createCertificateAuthority({ commonName: "COA entry test CA", validityDays: 2 });
  const otherCa = createCertificateAuthority({ commonName: "Some other CA", validityDays: 2 });
  const leaf = issueServerCertificate({
    caCertificatePem: ca.certificatePem,
    caPrivateKeyPem: ca.privateKeyPem,
    ipAddresses: ["127.0.0.1"],
    validityDays: 1,
  });

  async function tlsEntry(): Promise<string> {
    const entry = createHttpsServer({ cert: leaf.certificatePem, key: leaf.privateKeyPem }, (req, res) => {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => handle(req, body, res));
    });
    await new Promise<void>((resolve) => entry.listen(0, "127.0.0.1", resolve));
    stops.push(() => new Promise<void>((resolve) => entry.close(() => resolve())));
    return `https://127.0.0.1:${(entry.address() as AddressInfo).port}/agentcore/mcp/`;
  }

  it("is reached once its CA is trusted", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const upstream = await tlsEntry();
    setTrustedCa(ca.certificatePem);
    const forwarder = await forwarderFor(first, upstream);
    expect(JSON.parse((await post(forwarder, call(1))).body).result.as).toBe("tok-1");
  });

  it("is refused, and the token is not sent, when the certificate is from another CA", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const upstream = await tlsEntry();
    setTrustedCa(otherCa.certificatePem);
    const forwarder = await forwarderFor(first, upstream);
    const body = JSON.parse((await post(forwarder, call(1))).body);
    expect(body.error.message).toMatch(/连不上入口/);
    expect(stand.entryCalls).toHaveLength(0);
  });

  it("is refused without any CA configured (public roots only)", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const upstream = await tlsEntry();
    const forwarder = await forwarderFor(first, upstream);
    expect(JSON.parse((await post(forwarder, call(1))).body).error.message).toMatch(/连不上入口/);
    expect(stand.entryCalls).toHaveLength(0);
  });
});


describe("what the review's changed copies got through", () => {
  it("accepts no connection on another address of the machine (it listens on 127.0.0.1, not on all addresses)", async () => {
    const forwarder = await forwarderFor(jwt("tok-1", 3600));
    const { connect } = await import("node:net");
    // 127.0.0.2 is a loopback address too: a server listening on every address takes it, one on 127.0.0.1 does not.
    const outcome = await new Promise<string>((resolve) => {
      const socket = connect({ host: "127.0.0.2", port: Number(new URL(forwarder.url).port) });
      socket.on("connect", () => {
        socket.destroy();
        resolve("connected");
      });
      socket.on("error", (err: NodeJS.ErrnoException) => resolve(err.code ?? "error"));
    });
    expect(outcome).not.toBe("connected");
  });

  it("sends a request again once after a 401, never more, and then answers with the entry's refusal", async () => {
    stand.entryStatus = 401;
    const forwarder = await forwarderFor(jwt("tok-1", 3600));
    const body = JSON.parse((await post(forwarder, call(1))).body);
    expect(stand.entryCalls).toHaveLength(2);
    expect(stand.refreshCalls).toHaveLength(1);
    expect(body.error.message).toContain("HTTP 401");
    // The entry's sentence ends with a full stop; the answer does not print two.
    expect(body.error.message).not.toMatch(/\.\.|\.）/);
  });

  it("answers with the forwarder's own error code, not one the MCP SDK uses for its time-out", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const body = JSON.parse((await post(forwarder, call(1))).body);
    expect(body.error.code).toBe(FORWARDER_ERROR_CODE);
    expect(body.error.code).not.toBe(-32001);
    expect(body.error.code).not.toBe(-32002);
  });

  it("puts no token, refresh token or secret into an answer or onto stderr", async () => {
    const first = jwt("tok-1", -10);
    const forwarder = await forwarderFor(first);
    const answers: string[] = [];
    answers.push((await post(forwarder, call(1))).body); // renewed: tok-2, refresh token 2
    stand.entryStatus = 503;
    answers.push((await post(forwarder, call(2))).body); // the entry's error
    stand.entryStatus = undefined;
    stand.valid.clear();
    stand.refresh = "expired";
    answers.push((await post(forwarder, call(3))).body); // refused, renewal refused
    stand.refresh = "down";
    answers.push((await post(forwarder, call(4))).body); // provider down
    const issued = [...stand.entryCalls.map((c) => c.token), first];
    const secrets = [...issued, refreshValue(1), refreshValue(2), forwarder.secret];
    const seen = answers.join("\n") + stderrText();
    for (const value of secrets) expect(seen).not.toContain(value);
    expect(stderrText()).toContain("Token renewed");
  });

  it("passes on the entry's own short message only, not whatever its error body holds", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    stand.entryStatus = 500;
    stand.entryBody = "Traceback: something internal at https://10.0.0.5:9000/x";
    const forwarder = await forwarderFor(first);
    let body = JSON.parse((await post(forwarder, call(1))).body);
    expect(body.error.message).toContain("HTTP 500");
    expect(body.error.message).not.toContain("Traceback");

    stand.entryBody = JSON.stringify({ message: "x".repeat(1000) });
    body = JSON.parse((await post(forwarder, call(2))).body);
    expect(body.error.message).toContain("x".repeat(300));
    expect(body.error.message).not.toContain("x".repeat(301));
  });

  it("sends the entry its own host name, not the forwarder's", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first);
    await post(forwarder, call(1), { Host: "127.0.0.1:1" });
    expect(stand.entryCalls[0].host).toBe(new URL(origin).host);
  });

  it("names no address in an error the client sees; stderr has the details", async () => {
    const closed = createHttpServer();
    await new Promise<void>((resolve) => closed.listen(0, "127.0.0.1", resolve));
    const port = (closed.address() as AddressInfo).port;
    await new Promise<void>((resolve) => closed.close(() => resolve()));
    const forwarder = await forwarderFor(jwt("tok-1", 3600), `http://127.0.0.1:${port}/agentcore/mcp/`);
    const message = JSON.parse((await post(forwarder, call(1))).body).error.message;
    expect(message).toContain("连接被拒绝");
    expect(message).not.toContain("127.0.0.1");
    expect(message).not.toContain(String(port));
    expect(stderrText()).toContain(`127.0.0.1:${port}`);

    const unknown = await forwarderFor(jwt("tok-1", 3600), "http://no-such-host.invalid/agentcore/mcp/");
    const named = JSON.parse((await post(unknown, call(2))).body).error.message;
    expect(named).toContain("地址解析不了");
    expect(named).not.toContain("no-such-host");
  });

  it("does not send a provider's error description to the client", async () => {
    stand.refresh = "expired";
    const forwarder = await forwarderFor(jwt("tok-1", -10));
    const message = JSON.parse((await post(forwarder, call(1))).body).error.message;
    expect(message).not.toContain("Token is not active");
    expect(stderrText()).toContain("Token is not active");
  });

  it("cuts the bridge's answer off when the entry cuts its own, instead of leaving the bridge waiting", async () => {
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    stand.entryCuts = true;
    const forwarder = await forwarderFor(first);
    const started = Date.now();
    await expect(post(forwarder, call(1))).rejects.toThrow();
    expect(Date.now() - started).toBeLessThan(3000);
  });
});

describe("a provider that accepts the connection and never answers", () => {
  it("does not hold a request whose token is still good", async () => {
    stand.refresh = "hang";
    const first = jwt("tok-1", 30);
    stand.valid.add(first);
    const forwarder = await forwarderFor(first, undefined, undefined, 500);
    const started = Date.now();
    expect(JSON.parse((await post(forwarder, call(1))).body).result.as).toBe("tok-1");
    expect(Date.now() - started).toBeLessThan(400);
    await vi.waitFor(() => expect(stderrText()).toContain("Token renewal failed"), { timeout: 3000 });
  });

  it("answers a request whose token has run out within the renewal's time limit", async () => {
    stand.refresh = "hang";
    const forwarder = await forwarderFor(jwt("tok-1", -10), undefined, undefined, 500);
    const started = Date.now();
    const message = JSON.parse((await post(forwarder, call(1))).body).error.message;
    expect(Date.now() - started).toBeLessThan(3000);
    expect(message).toContain("没有按时回答");
    expect(message).toMatch(/稍后再试/);
  });
});

describe("a cache file that cannot be written", () => {
  // root writes into a read-only directory all the same
  it.skipIf(process.getuid?.() === 0)("does not fail the request: the renewed token is used from memory, and stderr says so", async () => {
    const { chmodSync } = await import("node:fs");
    const cache = join(DIR, "cache");
    chmodSync(cache, 0o500);
    try {
      const forwarder = await forwarderFor(jwt("tok-1", -10));
      const answer = await post(forwarder, call(1));
      expect(answer.status).toBe(200);
      expect(JSON.parse(answer.body).result.as).toBe("tok-2");
      expect(stderrText()).toContain("Could not write the sign-in cache");
      // And the next request goes on with it, without asking the provider again.
      expect(JSON.parse((await post(forwarder, call(2))).body).result.as).toBe("tok-2");
      expect(stand.refreshCalls).toHaveLength(1);
    } finally {
      chmodSync(cache, 0o700);
    }
  });
});

describe("NODE_TLS_REJECT_UNAUTHORIZED=0 in the environment", () => {
  const ca = createCertificateAuthority({ commonName: "COA entry test CA", validityDays: 2 });
  const leaf = issueServerCertificate({
    caCertificatePem: ca.certificatePem,
    caPrivateKeyPem: ca.privateKeyPem,
    ipAddresses: ["127.0.0.1"],
    validityDays: 1,
  });

  it("does not switch verification off for the entry: an untrusted certificate is refused and no token is sent", async () => {
    const entry = createHttpsServer({ cert: leaf.certificatePem, key: leaf.privateKeyPem }, (req, res) => {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", () => handle(req, body, res));
    });
    await new Promise<void>((resolve) => entry.listen(0, "127.0.0.1", resolve));
    stops.push(() => new Promise<void>((resolve) => entry.close(() => resolve())));
    const first = jwt("tok-1", 3600);
    stand.valid.add(first);
    const saved = process.env.NODE_TLS_REJECT_UNAUTHORIZED;
    process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";
    try {
      const upstream = `https://127.0.0.1:${(entry.address() as AddressInfo).port}/agentcore/mcp/`;
      const forwarder = await forwarderFor(first, upstream);
      const message = JSON.parse((await post(forwarder, call(1))).body).error.message;
      expect(message).toContain("证书不受信任");
      expect(stand.entryCalls).toHaveLength(0);
    } finally {
      if (saved === undefined) delete process.env.NODE_TLS_REJECT_UNAUTHORIZED;
      else process.env.NODE_TLS_REJECT_UNAUTHORIZED = saved;
    }
  });
});
