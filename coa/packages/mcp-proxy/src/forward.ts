// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A forwarder on the loopback address between the bridge and the entry.
 *
 * The bridge (`mcp-proxy`) sends every request with the one bearer value it was started with, and it ends when an
 * answer is not 2xx: a 401 for an expired token raises inside its task group, the client's request is never
 * answered and the bridge exits. So the bridge is pointed here instead of at the entry. It is given a secret made
 * for this start, which is good only here; the forwarder checks it, puts the person's current token in its place
 * and sends the request on to the entry. When the entry refuses the token, the forwarder renews it with the cached
 * refresh token and sends the request once more. When it gets no answer the bridge can carry (the sign-in has
 * ended, the provider or the entry cannot be reached, the entry answers with an error), it answers each JSON-RPC
 * request with a JSON-RPC error that says what happened, so the client shows a sentence and the connection stays.
 *
 * The person's token stays in this process: the bridge has only the secret, in its environment (never on a
 * command line), and the listener takes connections from this machine only.
 */

import { randomBytes, timingSafeEqual } from "node:crypto";
import {
  createServer,
  request as httpRequest,
  type IncomingHttpHeaders,
  type IncomingMessage,
  type OutgoingHttpHeaders,
  type ServerResponse,
} from "node:http";
import { request as httpsRequest } from "node:https";
import type { AddressInfo } from "node:net";

import type { Renewal } from "./auth.js";
import { describeFailure, detailOf, type Brief } from "./failure.js";
import { caOptions } from "./trust.js";

export const SIGN_IN_EXPIRED =
  "登录已过期，请重新连接这个连接器以重新登录。(Your sign-in has expired: reconnect this connector to sign in again.)";

// What goes back to the client names the kind of failure, never an address: the error's own text, which does,
// goes to stderr (failure.ts).
const providerUnreachable = (brief: Brief) =>
  `令牌已到期，续期时连不上统一登录（${brief.zh}），请稍后再试。` +
  `(The token has expired and could not be renewed: ${brief.en}. Try again shortly.)`;

const entryUnreachable = (brief: Brief) =>
  `连不上入口（${brief.zh}），请稍后再试。(Cannot reach the entry: ${brief.en}. Try again shortly.)`;

const entryError = (status: number, message: string) => {
  const said = message.replace(/[.。\s]+$/, "");
  return (
    `入口拒绝了这次请求（HTTP ${status}${said ? `：${said}` : ""}）。` +
    `(The entry answered HTTP ${status}${said ? `: ${said}` : ""}.)`
  );
};

/**
 * The JSON-RPC error code of the forwarder's answers, in the range JSON-RPC leaves to servers. Not -32001, which
 * the MCP TypeScript SDK uses for its own request time-out, and not -32002 (MCP: resource not found).
 */
export const FORWARDER_ERROR_CODE = -32050;

/** The token holder the forwarder asks. {@link SignIn} is the real one. */
export interface Credential {
  token(): Promise<Renewal>;
  refused(used: string): Promise<Renewal>;
}

export interface Forwarder {
  /** The address to give the bridge (plain HTTP on the loopback address). */
  url: string;
  /** The bearer value the bridge must send; made for this start. */
  secret: string;
  close(): Promise<void>;
}

/** A JSON-RPC message from the client is a few kilobytes; nothing near this. */
const REQUEST_LIMIT_BYTES = 4 * 1024 * 1024;
/** An error answer of the entry is a short JSON body; only its start is read. */
const ERROR_BODY_LIMIT_BYTES = 16 * 1024;
/**
 * How long a new connection to the entry may take. The bridge allows 30 s to connect and to send, and 300 s to
 * read an answer; a request it gives up on before the answer's headers ends the bridge. So an entry that does not
 * accept the connection is answered well before that. An answer itself has no limit here: a query may take
 * minutes.
 */
const CONNECT_TIMEOUT_MS = 10_000;

/** Hop-by-hop headers (RFC 9110 §7.6.1), and the ones the forwarder sets itself. */
const NOT_FORWARDED = new Set([
  "authorization",
  "connection",
  "content-length",
  "host",
  "keep-alive",
  "proxy-authorization",
  "proxy-connection",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

function forwardable(headers: IncomingHttpHeaders): OutgoingHttpHeaders {
  const out: OutgoingHttpHeaders = {};
  for (const [name, value] of Object.entries(headers)) {
    if (value !== undefined && !NOT_FORWARDED.has(name)) out[name] = value;
  }
  return out;
}

type JsonRpcId = string | number | null;

/** The ids of the JSON-RPC requests in a body: none for a notification, a response, or something else. */
export function requestIds(body: Buffer): { ids: JsonRpcId[]; batch: boolean } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(body.toString("utf-8"));
  } catch {
    return { ids: [], batch: false };
  }
  const idOf = (message: unknown): JsonRpcId[] => {
    if (typeof message !== "object" || message === null || !("method" in message) || !("id" in message)) return [];
    const id = message.id;
    return typeof id === "string" || typeof id === "number" || id === null ? [id] : [];
  };
  return Array.isArray(parsed) ? { ids: parsed.flatMap(idOf), batch: true } : { ids: idOf(parsed), batch: false };
}

function sameSecret(header: string | undefined, secret: string): boolean {
  const given = Buffer.from(header ?? "");
  const expected = Buffer.from(`Bearer ${secret}`);
  return given.length === expected.length && timingSafeEqual(given, expected);
}

function readBody(req: IncomingMessage, limit: number): Promise<Buffer | undefined> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    req.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > limit) {
        resolve(undefined);
        req.resume();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => resolve(size > limit ? undefined : Buffer.concat(chunks)));
    req.on("error", reject);
  });
}

/** The entry's own short message from an error answer (`{"message": …}`), if it has one. */
async function entryMessage(res: IncomingMessage): Promise<string> {
  const body = await readBody(res, ERROR_BODY_LIMIT_BYTES).catch(() => undefined);
  if (body === undefined) return "";
  try {
    const parsed: unknown = JSON.parse(body.toString("utf-8"));
    if (typeof parsed === "object" && parsed !== null && "message" in parsed && typeof parsed.message === "string") {
      return parsed.message.slice(0, 300);
    }
  } catch {
    // not the entry's JSON: the status alone
  }
  return "";
}

function answerWithError(res: ServerResponse, request: { ids: JsonRpcId[]; batch: boolean }, message: string): void {
  if (request.ids.length === 0) {
    // A notification has no answer to carry the error; it is accepted and goes no further.
    res.writeHead(202).end();
    return;
  }
  const errors = request.ids.map((id) => ({ jsonrpc: "2.0", id, error: { code: FORWARDER_ERROR_CODE, message } }));
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify(request.batch ? errors : errors[0]));
}

function failureMessage(outcome: Exclude<Renewal, { kind: "token" }>): string {
  return outcome.kind === "expired" ? SIGN_IN_EXPIRED : providerUnreachable(outcome.brief);
}

export async function startForwarder(
  upstream: string,
  credential: Credential,
  connectTimeoutMs = CONNECT_TIMEOUT_MS,
): Promise<Forwarder> {
  const target = new URL(upstream);
  const send = target.protocol === "https:" ? httpsRequest : httpRequest;
  const secret = randomBytes(32).toString("base64url");

  function forward(req: IncomingMessage, body: Buffer, token: string): Promise<IncomingMessage> {
    return new Promise((resolve, reject) => {
      const out = send(
        target,
        {
          method: req.method,
          headers: { ...forwardable(req.headers), authorization: `Bearer ${token}`, "content-length": body.length },
          ...(target.protocol === "https:" ? caOptions() : {}),
        },
        resolve,
      );
      out.on("error", reject);
      out.on("socket", (socket) => {
        if (!socket.connecting) return; // a kept-alive connection
        const timer = setTimeout(
          () => out.destroy(new Error(`no connection within ${connectTimeoutMs / 1000} s`)),
          connectTimeoutMs,
        );
        socket.once("connect", () => clearTimeout(timer));
        out.once("close", () => clearTimeout(timer));
      });
      out.end(body);
    });
  }

  async function handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    if (!sameSecret(req.headers.authorization, secret)) {
      res.writeHead(401).end();
      return;
    }
    if (req.url !== "/") {
      res.writeHead(404).end();
      return;
    }
    const body = await readBody(req, REQUEST_LIMIT_BYTES);
    if (body === undefined) {
      res.writeHead(413).end();
      return;
    }
    // Only a POST carries JSON-RPC requests that can take an error answer; GET and DELETE get a status.
    const request = req.method === "POST" ? requestIds(body) : undefined;
    const fail = (status: number, message: string) => {
      if (request) answerWithError(res, request, message);
      else res.writeHead(status).end();
    };

    let outcome: Renewal;
    try {
      outcome = await credential.token();
    } catch (err) {
      process.stderr.write(`Token lookup failed: ${detailOf(err)}\n`);
      return fail(503, providerUnreachable(describeFailure(err)));
    }
    if (outcome.kind !== "token") return fail(503, failureMessage(outcome));
    try {
      let answer = await forward(req, body, outcome.token);
      if (answer.statusCode === 401) {
        answer.resume();
        outcome = await credential.refused(outcome.token);
        if (outcome.kind !== "token") return fail(503, failureMessage(outcome));
        answer = await forward(req, body, outcome.token);
      }
      const status = answer.statusCode ?? 502;
      // 404 is the entry's word that the MCP session is gone; the bridge answers that itself and goes on. Any
      // other error status would end the bridge, a notification's included.
      if (request && (status < 200 || status > 299) && status !== 404) {
        return answerWithError(res, request, entryError(status, await entryMessage(answer)));
      }
      res.writeHead(status, forwardable(answer.headers));
      answer.pipe(res);
      // The bridge gave up on the answer (its own time limit, or it is ending): stop reading it.
      res.on("close", () => answer.destroy());
      // The entry cut the answer off: cut the bridge's too, so that it does not wait for the rest.
      answer.on("close", () => {
        if (!answer.complete) res.destroy();
      });
    } catch (err) {
      process.stderr.write(`Entry request failed: ${detailOf(err)}\n`);
      fail(502, entryUnreachable(describeFailure(err)));
    }
  }

  const server = createServer((req, res) => {
    handle(req, res).catch((err: unknown) => {
      process.stderr.write(`Forwarder error: ${err instanceof Error ? err.message : String(err)}\n`);
      if (!res.headersSent) res.writeHead(500);
      res.end();
    });
  });
  // The bridge keeps an idle connection for 5 s; this side keeps it longer, so that the bridge never sends on one
  // this side has just closed.
  server.keepAliveTimeout = 65_000;
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const { port } = server.address() as AddressInfo;
  return {
    url: `http://127.0.0.1:${port}/`,
    secret,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}
