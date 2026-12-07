/**
 * Turn link — the connection is not the turn.
 *
 * A turn runs server-side to its terminal row whatever happens to the browser's
 * connection (phone lock, app background, scope change, reload). This module is the
 * domain-neutral client half: the SSE frame parser and the reconnecting stream driver —
 * open (or reattach), consume, and on a close without a terminal event reattach from the
 * last seen `seq` with exponential backoff until the server's claim TTL has passed.
 * Nothing here renders; DOM wake-ups are injected (`domWait`). The Chat page drives it
 * through `lib/chat-turn.ts` with its own reattach endpoint and refusal codes.
 */
import { ApiError } from "./api";

// ─── SSE turn stream ──────────────────────────────────────────────────────

export interface SseFrame {
  event: string;
  data: never;
  /** the `id:` field — a turn's event-log `seq`; absent otherwise */
  seq?: number;
}

/** Parse a `text/event-stream` response body into `{event, data, seq?}` frames. */
export async function* sseEvents(res: Response): AsyncGenerator<SseFrame> {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop() ?? "";
    for (const frame of frames) {
      let event = "message";
      let data = "";
      let seq: number | undefined;
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        if (line.startsWith("data:")) data += line.slice(5).trim();
        if (line.startsWith("id:")) {
          const n = Number(line.slice(3).trim());
          if (Number.isFinite(n)) seq = n;
        }
      }
      if (data) yield { event, data: JSON.parse(data) as never, ...(seq !== undefined ? { seq } : {}) };
    }
  }
}

export const isUnauthorized = (err: unknown) =>
  err instanceof ApiError &&
  (err.code === "http.401" ||
    err.code === "http.403" ||
    err.code === "auth.required" ||
    err.code === "workspace.forbidden" ||
    err.code === "auth.permission_required");

export type TurnEvent = SseFrame;

/** First retry after 1 s, doubling, never longer than 30 s between attempts. */
export const TURN_RECONNECT_BASE_MS = 1000;
export const TURN_RECONNECT_CAP_MS = 30_000;
/** Backend `TURN_CLAIM_TTL_S`: past it the claim is an orphan and the turn will never
 *  end on its own — stop reattaching and show the interrupted copy. */
export const TURN_RECONNECT_GIVE_UP_MS = 1_800_000;

export function reconnectDelay(attempt: number): number {
  return Math.min(TURN_RECONNECT_BASE_MS * 2 ** Math.max(0, attempt), TURN_RECONNECT_CAP_MS);
}

// ─── reconnecting stream driver ───────────────────────────────────────────

export type TurnLinkStatus = "streaming" | "reconnecting" | "reattached";

export interface TurnOutcome {
  /** `done`/`error` = the turn's terminal event was received; `aborted` = the caller's
   *  signal fired (the turn keeps running server-side); `gave_up` = no terminal event
   *  within the claim TTL after the first disconnect */
  kind: "done" | "error" | "aborted" | "gave_up";
  turn: number | null;
  lastSeq: number;
  completed: boolean;
  error: ApiError | null;
}

export interface TurnLinkOptions {
  /** the first connection: the response of the POST that starts the turn, or a reattach on
   *  page load */
  open: (signal: AbortSignal) => Promise<Response>;
  /** the turn's reattach endpoint, from the last seen `seq` */
  reattach: (turn: number, fromSeq: number, signal: AbortSignal) => Promise<Response>;
  signal: AbortSignal;
  onEvent: (evt: TurnEvent) => void;
  onStatus?: (status: TurnLinkStatus, attempt: number) => void;
  /** sleep before a retry; resolves early on abort or a host wake-up (`domWait`) */
  wait?: (ms: number, signal: AbortSignal) => Promise<void>;
  now?: () => number;
  giveUpMs?: number;
  /** known when `open` is itself a reattach (page load with `live_turn`) */
  turn?: number | null;
  fromSeq?: number;
  /** refusals of the reattach itself that end the link — see `lib/chat-turn.ts` */
  isFinalError: (err: unknown) => boolean;
  /** error code thrown when the stream closed before `meta` (no turn to come back to) */
  lostCode: string;
  /** error code of a terminal `error` event that carries none */
  failedCode: string;
}

const isTerminal = (evt: TurnEvent) => evt.event === "done" || evt.event === "error";

/**
 * Consume a turn to its terminal event, reattaching across connection losses. The
 * first `open` failing (e.g. a 409 before the stream) throws — the
 * caller handles it like any refused request. Once a `meta` was seen, a close without a
 * terminal event is a reconnect, never an interruption.
 */
export async function runTurnLink(opts: TurnLinkOptions): Promise<TurnOutcome> {
  const { signal } = opts;
  const now = opts.now ?? (() => Date.now());
  const wait = opts.wait ?? defaultWait;
  const giveUpMs = opts.giveUpMs ?? TURN_RECONNECT_GIVE_UP_MS;
  const isFinal = opts.isFinalError;
  let turn: number | null = opts.turn ?? null;
  let lastSeq = opts.fromSeq ?? 0;
  let completed = false;
  let error: ApiError | null = null;
  let attempt = 0;
  let disconnectedAt: number | null = null;
  let first = true;
  const outcome = (kind: TurnOutcome["kind"]): TurnOutcome =>
    ({ kind, turn, lastSeq, completed, error });

  for (;;) {
    if (signal.aborted) return outcome("aborted");
    const reattaching = !first;
    let received = false;
    try {
      const res = reattaching
        ? await opts.reattach(turn as number, lastSeq, signal)
        : await opts.open(signal);
      if (reattaching) opts.onStatus?.("reattached", attempt);
      for await (const evt of sseEvents(res)) {
        if (signal.aborted) return outcome("aborted");
        received = true;
        if (evt.seq !== undefined) lastSeq = Math.max(lastSeq, evt.seq);
        const data = evt.data as Record<string, unknown>;
        if (evt.event === "meta" && typeof data.turn === "number") turn = data.turn;
        else if (evt.event === "error") {
          const code = typeof data.code === "string" ? data.code : null;
          error = new ApiError(code ?? opts.failedCode, String(data.message ?? ""), null);
        } else if (evt.event === "done") completed = true;
        opts.onEvent(evt);
        if (isTerminal(evt)) return outcome(error ? "error" : "done");
      }
      // the stream closed without a terminal event: the connection went away
    } catch (err) {
      if (signal.aborted) return outcome("aborted");
      if (first && turn === null) throw err; // the POST itself was refused
      if (isFinal(err)) throw err;
      // a network failure or a transient server error: retry below
    }
    first = false;
    if (turn === null) {
      // closed before `meta`: there is no turn number to come back to
      throw new ApiError(opts.lostCode, "the stream closed before the turn started", null);
    }
    if (received) {
      // a live stream that dropped again: the budget restarts from this disconnect
      attempt = 0;
      disconnectedAt = null;
    }
    disconnectedAt ??= now();
    if (now() - disconnectedAt > giveUpMs) return outcome("gave_up");
    opts.onStatus?.("reconnecting", attempt);
    await wait(reconnectDelay(attempt), signal);
    attempt += 1;
  }
}

function defaultWait(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done);
  });
}

/** Browser wait: the backoff sleep ends early when the page becomes visible again
 *  (phone unlocked, app foregrounded), the network comes back, or the signal aborts. */
export function domWait(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(done, ms);
    function onVisible() {
      if (document.visibilityState === "visible") done();
    }
    function done() {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("online", done);
      signal.removeEventListener("abort", done);
      resolve();
    }
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("online", done);
    signal.addEventListener("abort", done);
  });
}
