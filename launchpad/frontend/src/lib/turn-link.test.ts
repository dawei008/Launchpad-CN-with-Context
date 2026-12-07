import { describe, expect, it } from "vitest";

import { ApiError } from "./api";
import {
  reconnectDelay,
  runTurnLink,
  TURN_RECONNECT_CAP_MS,
  type TurnEvent,
  type TurnLinkStatus,
} from "./turn-link";

/**
 * the connection is not the turn. A stream that closes without a
 * terminal event is a reconnect (from the last seen `seq`), never an interruption; the
 * link gives up only once the server's claim TTL has passed; an abort by the page
 * (scope change, unmount) ends the subscription and nothing else.
 */

const frame = (event: string, data: unknown, seq?: number) =>
  `${seq !== undefined ? `id: ${seq}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

/** An SSE response body made of the given frames; `hang` keeps it open until aborted. */
function sse(frames: string[], opts: { hang?: boolean; signal?: AbortSignal } = {}): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const f of frames) controller.enqueue(encoder.encode(f));
      if (!opts.hang) controller.close();
      else opts.signal?.addEventListener("abort", () => controller.error(new DOMException("aborted", "AbortError")));
    },
  });
  return new Response(stream, { headers: { "content-type": "text/event-stream" } });
}

const noWait = async () => undefined;

/** What every consumer supplies: its own refusal codes (here a made-up `demo.*` domain). */
const DOMAIN = {
  isFinalError: (err: unknown) => err instanceof ApiError && err.code === "demo.turn_not_yours",
  lostCode: "demo.turn_lost",
  failedCode: "demo.turn_failed",
};

describe("reconnectDelay", () => {
  it("doubles from 1 s and caps at 30 s", () => {
    expect([0, 1, 2, 3, 4, 5, 6].map(reconnectDelay)).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000]);
    expect(reconnectDelay(99)).toBe(TURN_RECONNECT_CAP_MS);
  });
});

describe("runTurnLink", () => {
  it("close without a terminal event → reconnecting → reattached from the last seq → done", async () => {
    const statuses: [TurnLinkStatus, number][] = [];
    const events: TurnEvent[] = [];
    const reattaches: [number, number][] = [];
    const outcome = await runTurnLink({
      open: async () => sse([frame("meta", { turn: 3 }, 1), frame("delta", { text: "hel" }, 2)]),
      reattach: async (turn, from) => {
        reattaches.push([turn, from]);
        return sse([frame("delta", { text: "lo" }, 3), frame("tool", { name: "search" }, 4), frame("done", { turn: 3 }, 5)]);
      },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: (e) => events.push(e),
      onStatus: (s, a) => statuses.push([s, a]),
      wait: noWait,
    });
    expect(reattaches).toEqual([[3, 2]]);
    expect(statuses).toEqual([["reconnecting", 0], ["reattached", 1]]);
    expect(events.map((e) => e.event)).toEqual(["meta", "delta", "delta", "tool", "done"]);
    expect(outcome).toMatchObject({ kind: "done", turn: 3, lastSeq: 5, completed: true, error: null });
  });

  it("retries a failed reattach with exponential backoff and keeps the seq", async () => {
    const waits: number[] = [];
    let calls = 0;
    const outcome = await runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1), frame("delta", { text: "a" }, 2)]),
      reattach: async (_turn, from) => {
        calls += 1;
        if (calls < 4) throw new TypeError("Failed to fetch");
        expect(from).toBe(2);
        return sse([frame("done", { turn: 1 }, 3)]);
      },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: async (ms) => { waits.push(ms); },
    });
    expect(waits).toEqual([1000, 2000, 4000, 8000]);
    expect(outcome.kind).toBe("done");
  });

  it("gives up once the claim TTL has passed since the first disconnect", async () => {
    let clock = 0;
    const statuses: TurnLinkStatus[] = [];
    const outcome = await runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1)]),
      reattach: async () => { throw new TypeError("offline"); },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      onStatus: (s) => statuses.push(s),
      wait: async (ms) => { clock += ms; },
      now: () => clock,
      giveUpMs: 5000,
    });
    expect(outcome.kind).toBe("gave_up");
    expect(outcome.turn).toBe(1);
    expect(statuses.every((s) => s === "reconnecting")).toBe(true);
    expect(statuses.length).toBeGreaterThan(1);
  });

  it("an abort ends the subscription only — no error, no give-up", async () => {
    const controller = new AbortController();
    let reattached = 0;
    const promise = runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1)]),
      reattach: async (_turn, _from, signal) => {
        reattached += 1;
        return sse([frame("delta", { text: "more" }, 2)], { hang: true, signal }); // a live tail
      },
      ...DOMAIN,
      signal: controller.signal,
      onEvent: () => undefined,
      wait: noWait,
    });
    setTimeout(() => controller.abort(), 20); // the page bumps its generation / unmounts
    const outcome = await promise;
    expect(outcome).toMatchObject({ kind: "aborted", turn: 1, lastSeq: 2 });
    expect(reattached).toBe(1);
  });

  it("an abort during the backoff sleep reattaches nothing", async () => {
    const controller = new AbortController();
    let reattached = 0;
    const promise = runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1)]),
      reattach: async () => { reattached += 1; throw new TypeError("offline"); },
      ...DOMAIN,
      signal: controller.signal,
      onEvent: () => undefined,
      wait: (_ms, signal) => new Promise((r) => signal.addEventListener("abort", () => r())),
    });
    setTimeout(() => controller.abort(), 5);
    const outcome = await promise;
    expect(outcome.kind).toBe("aborted");
    expect(reattached).toBe(0);
  });

  it("a refusal of the reattach itself is final", async () => {
    await expect(runTurnLink({
      open: async () => sse([frame("meta", { turn: 2 }, 1)]),
      reattach: async () => { throw new ApiError("demo.turn_not_yours", "another member", null); },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    })).rejects.toMatchObject({ code: "demo.turn_not_yours" });
  });

  it("the initial POST being refused throws", async () => {
    await expect(runTurnLink({
      open: async () => { throw new ApiError("demo.turn_in_progress", "busy", null); },
      reattach: async () => sse([]),
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    })).rejects.toMatchObject({ code: "demo.turn_in_progress" });
  });

  it("an error event is terminal", async () => {
    const outcome = await runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1), frame("error", { code: "agent.runtime_error", message: "the agent's runtime reported an error" }, 2)]),
      reattach: async () => { throw new Error("must not reattach after a terminal event"); },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    });
    expect(outcome.kind).toBe("error");
    expect(outcome.error?.code).toBe("agent.runtime_error");
  });

  it("an error event without a code carries the consumer's failed code", async () => {
    const outcome = await runTurnLink({
      open: async () => sse([frame("meta", { turn: 1 }, 1), frame("error", { message: "boom" }, 2)]),
      reattach: async () => { throw new Error("must not reattach after a terminal event"); },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    });
    expect(outcome.error?.code).toBe("demo.turn_failed");
  });

  it("a stream that closes before `meta` throws the consumer's lost code", async () => {
    await expect(runTurnLink({
      open: async () => sse([]),
      reattach: async () => sse([]),
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    })).rejects.toMatchObject({ code: "demo.turn_lost" });
  });

  it("page-load reattach: open is the reattach itself, from the plan's turn", async () => {
    const outcome = await runTurnLink({
      turn: 4,
      fromSeq: 0,
      open: async () => sse([frame("meta", { turn: 4 }, 1), frame("delta", { text: "x" }, 2), frame("done", { turn: 4 }, 3)]),
      reattach: async () => { throw new Error("unused"); },
      ...DOMAIN,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      wait: noWait,
    });
    expect(outcome).toMatchObject({ kind: "done", turn: 4, lastSeq: 3 });
  });
});
