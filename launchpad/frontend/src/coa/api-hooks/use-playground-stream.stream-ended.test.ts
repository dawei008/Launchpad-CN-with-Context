// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  PLAYGROUND_STREAM_ENDED_MESSAGE,
  usePlaygroundStream,
} from "./use-playground-stream";

/** A 200 `text/event-stream` answer carrying `events`, then a clean end. */
function streamOf(events: object[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const event of events) {
        controller.enqueue(
          encoder.encode(`data: ${JSON.stringify(event)}\n\n`),
        );
      }
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

const STEP = {
  type: "step",
  requestId: "r1",
  timestamp: "2026-12-01T00:00:00Z",
  payload: { step: "retrieve", status: "success", durationMs: 1 },
};
const DONE = {
  type: "done",
  requestId: "r1",
  timestamp: "2026-12-01T00:00:01Z",
  payload: { result: {} },
};
const ERROR = {
  type: "error",
  requestId: "r1",
  timestamp: "2026-12-01T00:00:01Z",
  payload: { error: "TimeoutError", message: "timed out", statusCode: 504 },
};

async function ask(answer: Response) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => answer),
  );
  const onEvent = vi.fn();
  const { result } = renderHook(() =>
    usePlaygroundStream({ queryEndpoint: "/api/coa/serve", onEvent }),
  );
  await act(async () => {
    result.current.submit({ query: "q", namespace: "ns", requestId: "r1" });
  });
  await waitFor(() => expect(result.current.isStreaming).toBe(false));
  return onEvent.mock.calls.map((call) => call[0]);
}

describe("usePlaygroundStream when the stream ends", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    ["with no event at all", [], 0],
    ["after steps but before the answer", [STEP, STEP], 2],
  ])(
    "ends the request with an interrupted error when it closes %s",
    async (_label, sent, forwarded) => {
      const events = await ask(streamOf(sent));
      expect(events).toHaveLength(forwarded + 1);
      expect(events.slice(0, forwarded)).toEqual(sent);
      const last = events[events.length - 1];
      expect(last.type).toBe("error");
      expect(last.requestId).toBe("r1");
      expect(last.payload).toEqual({
        error: "StreamEnded",
        message: PLAYGROUND_STREAM_ENDED_MESSAGE,
        statusCode: 0,
      });
    },
  );

  it.each([
    ["the answer", [STEP, DONE]],
    ["an error of the query service", [STEP, ERROR]],
  ])("adds nothing after %s", async (_label, sent) => {
    expect(await ask(streamOf(sent))).toEqual(sent);
  });
});
