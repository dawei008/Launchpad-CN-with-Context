// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What kind of network failure an error was, in words a client may show.
 *
 * The text of a Node error names the address it failed on (`connect ECONNREFUSED 203.0.113.10:8443`, the name in
 * a certificate). A sentence that goes back to an MCP client becomes part of a conversation, so it carries only
 * the kind of failure; the error's own text goes to stderr.
 */

export interface Brief {
  zh: string;
  en: string;
}

export const BRIEF = {
  refused: { zh: "连接被拒绝", en: "the connection was refused" },
  timeout: { zh: "没有按时回答", en: "no answer in time" },
  name: { zh: "地址解析不了", en: "the name does not resolve" },
  certificate: { zh: "证书不受信任", en: "the certificate is not trusted" },
  cut: { zh: "连接被断开", en: "the connection was cut" },
  malformed: { zh: "回答的格式不对", en: "the answer was malformed" },
  other: { zh: "网络出错", en: "a network error" },
} satisfies Record<string, Brief>;

export function status(code: number): Brief {
  return { zh: `HTTP ${code}`, en: `HTTP ${code}` };
}

function codeOf(err: unknown): string {
  if (typeof err !== "object" || err === null) return "";
  if ("name" in err && (err.name === "TimeoutError" || err.name === "AbortError")) return "TIMEOUT";
  if ("code" in err && typeof err.code === "string") return err.code;
  // fetch: `TypeError: fetch failed` with the socket's error as its cause
  return "cause" in err ? codeOf(err.cause) : "";
}

export function describeFailure(err: unknown): Brief {
  const code = codeOf(err);
  if (code === "ECONNREFUSED") return BRIEF.refused;
  if (code === "TIMEOUT" || code === "ETIMEDOUT" || code === "UND_ERR_CONNECT_TIMEOUT") return BRIEF.timeout;
  if (code === "ENOTFOUND" || code === "EAI_AGAIN") return BRIEF.name;
  if (code === "ECONNRESET" || code === "EPIPE" || code === "UND_ERR_SOCKET") return BRIEF.cut;
  if (
    code.startsWith("CERT_") ||
    code.startsWith("ERR_TLS_") ||
    code.includes("CERT") ||
    code === "UNABLE_TO_VERIFY_LEAF_SIGNATURE"
  ) {
    return BRIEF.certificate;
  }
  if (err instanceof Error && /timed out|within \d+ s/.test(err.message)) return BRIEF.timeout;
  return BRIEF.other;
}

/** An error's own text, for stderr only. */
export function detailOf(err: unknown): string {
  if (!(err instanceof Error)) return String(err);
  const cause = err.cause instanceof Error ? ` (${err.cause.message})` : "";
  return `${err.message}${cause}`;
}
