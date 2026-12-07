// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** Shared utility for invoking the AgentCore /invocations endpoint. */
import { currentSessionUser, dataFetch } from "@auth";
import { deriveRuntimeSessionId } from "./runtime-session-id";

export interface AgentCoreRequestOptions {
  queryEndpoint: string;
  payload: Record<string, unknown>;
  signal?: AbortSignal;
  /** Timeout in milliseconds (default: 30000). */
  timeoutMs?: number;
}

/** Error thrown when the server returns 401: the sign-in is over. */
export class AuthExpiredError extends Error {
  constructor() {
    super("AuthExpired");
    this.name = "AuthExpiredError";
  }
}

/**
 * Invoke the question-answering endpoint and parse the answer's first SSE frame.
 *
 * - Sends the payload as POST through `dataFetch` (@auth): this origin, the console's
 *   session, no token
 * - Parses the first SSE `data: {json}` frame from the response
 * - Throws AuthExpiredError on 401
 * - Returns null on network errors or empty responses
 */
export async function invokeAgentCore(
  options: AgentCoreRequestOptions,
): Promise<unknown> {
  const {
    queryEndpoint,
    payload,
    signal,
    timeoutMs = 30000,
  } = options;

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

  if (signal) {
    if (signal.aborted) {
      clearTimeout(timeoutId);
      return null;
    }
    signal.addEventListener("abort", () => controller.abort(), { once: true });
  }

  try {
    // One runtime session per person: keyed on the console account, which is all the
    // browser knows of who is signed in.
    const runtimeSessionId = deriveRuntimeSessionId(currentSessionUser());

    let response: Response;
    try {
      response = await dataFetch(queryEndpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(runtimeSessionId && {
            "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": runtimeSessionId,
          }),
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
    } catch {
      return null;
    }

    if (!response.ok) {
      if (response.status === 401) {
        throw new AuthExpiredError();
      }
      return null;
    }

    return await parseFirstSseFrame(response);
  } finally {
    clearTimeout(timeoutId);
  }
}

/**
 * Parse the first SSE `data: {json}` frame from a Response body.
 * Falls back to parsing the entire body as raw JSON if no SSE frame is found.
 */
export async function parseFirstSseFrame(response: Response): Promise<unknown> {
  const reader = response.body?.getReader();
  if (!reader) return null;

  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
  }

  const lines = buffer.split("\n");
  for (const line of lines) {
    if (line.startsWith("data: ")) {
      try {
        return JSON.parse(line.slice(6));
      } catch {
        // continue to next line
      }
    }
  }
  try {
    return JSON.parse(buffer.trim());
  } catch {
    return null;
  }
}
