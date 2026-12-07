// Chat helpers of the Chat page (`v2/pages/chat`).
import type { AgentInfo, ChatMemorySummary, ChatStreamPayload } from "./api";

/** Parse a `text/event-stream` body into `{event, data}` frames. */
export async function* sseEvents(
  res: Response,
): AsyncGenerator<{ event: string; data: ChatStreamPayload }> {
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
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) yield { event, data: JSON.parse(data) as ChatStreamPayload };
    }
  }
}

/**
 * An externally-owned, imported managed Harness has no session-stop operation.
 * The self-built Harness (`method === "harness"`) is Runtime-backed like every
 * other method and stops a session the same way.
 */
export function isHarnessAgent(agent: AgentInfo | undefined): boolean {
  if (!agent) return false;
  const discovery = agent.spec.discovery as { resource_type?: string } | undefined;
  return agent.method === "discovered_runtime" && discovery?.resource_type === "harness";
}

/**
 * What the console can truthfully say about an agent's memory.
 *
 * The console never writes memory itself — the deployed agent does, driven by
 * `spec.memory` for the methods Launchpad renders or configures. BYOC code and
 * discovered agents decide on their own, so their spec says nothing reliable.
 */
export type AgentMemoryState = "on" | "off" | "agent-defined";

export function agentMemoryState(agent: AgentInfo | undefined): AgentMemoryState {
  if (!agent || agent.method === "byoc" || agent.method === "discovered_runtime") {
    return "agent-defined";
  }
  const memory = agent.spec.memory as { short_term?: boolean; long_term?: boolean } | undefined;
  if (!memory) return "agent-defined";
  return memory.short_term || memory.long_term ? "on" : "off";
}

/** Agents the chat console can talk to: active and invoke-eligible. */
export function chatEligible(agents: AgentInfo[]): AgentInfo[] {
  return agents.filter((a) => a.status === "active" && a.invoke_capability.eligible);
}

/**
 * An agent that WAS running and is being re-published. A re-publish sets the ledger
 * row `deploying` (and the row's spec to the new one) until the new version is up, exactly
 * like a first deploy, and the server refuses a turn meanwhile (409 `agent.not_active`) —
 * so the agent would drop out of the picker for those minutes, with its conversations.
 * Which of the two it is, is the server's word (`redeploying`: the running job updates an
 * existing resource); an agent deployed for the first time is nobody's conversation
 * partner yet.
 */
export function isRedeploying(agent: AgentInfo | undefined): boolean {
  return Boolean(agent && agent.status === "deploying" && agent.redeploying);
}

/**
 * What the 对话 picker offers. System-managed presets (the eval worker —
 * `system.managed`, set only by the server) are not conversation
 * partners for a member: they are hidden unless the viewer is an administrator. Visibility
 * of other members' agents stays the workspace's rule (the list API already applied it).
 * An agent being re-published stays listed, in its place (`isRedeploying`); the page
 * says that it cannot be talked to for now.
 */
export function playgroundAgents(agents: AgentInfo[], isAdmin: boolean): AgentInfo[] {
  const listed = agents.filter(
    (a) => (a.status === "active" && a.invoke_capability.eligible) || isRedeploying(a),
  );
  return isAdmin ? listed : listed.filter((a) => !a.system?.managed);
}

/** the picker's default — the viewer's own agent (`created_by === userId`, the
 *  newest first in the list order the server gave) when one is listed, else the first.
 *  among the agents that can be talked to now; one being re-published only when
 *  nothing else is listed. */
export function defaultPlaygroundAgent(agents: AgentInfo[], userId: string | null): AgentInfo | undefined {
  const ready = agents.filter((a) => !isRedeploying(a));
  const pool = ready.length ? ready : agents;
  if (userId) {
    const own = pool.find((a) => a.created_by === userId);
    if (own) return own;
  }
  return pool[0];
}

/** Why a deep-linked agent is not in the picker: the notice says
 *  "still deploying" / "not active" for an agent the list has, "no longer exists" only
 *  when it really has no such id. */
export type StaleAgentState = "deploying" | "inactive" | "missing";

export function staleAgentState(id: string, all: AgentInfo[]): StaleAgentState {
  const found = all.find((a) => a.id === id);
  if (!found || found.status === "deleted") return "missing";
  return found.status === "deploying" ? "deploying" : "inactive";
}

export interface MemoryPollOptions {
  /** Total fetches, first one immediate. */
  attempts?: number;
  /** Pause between fetches. */
  delayMs?: number;
  /** Injected for tests; defaults to a real timer. */
  sleep?: (ms: number) => Promise<void>;
  /** Called with every summary that arrives, so a rail can update progressively. */
  onUpdate?: (summary: ChatMemorySummary) => void;
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * Re-read a session's memory summary until the turn that just finished is
 * visible.
 *
 * The runtime writes the short-term event (`memory.create_event`) after it has
 * streamed `done`, so one fetch right after the stream usually still sees the
 * pre-turn count. Fetch until `event_count` exceeds `previous` or the attempts
 * run out; a failed fetch counts as "not yet" and is retried. Resolves with the
 * last summary read (or `null` when every fetch failed) — never throws, the rail
 * is best-effort.
 */
export async function pollMemorySummary(
  fetchSummary: () => Promise<ChatMemorySummary>,
  previous: number,
  { attempts = 4, delayMs = 1500, sleep = defaultSleep, onUpdate }: MemoryPollOptions = {},
): Promise<ChatMemorySummary | null> {
  let last: ChatMemorySummary | null = null;
  for (let i = 0; i < attempts; i++) {
    if (i > 0) await sleep(delayMs);
    try {
      last = await fetchSummary();
      onUpdate?.(last);
      if (last.event_count > previous) return last;
    } catch {
      /* not written yet / transient — retry */
    }
  }
  return last;
}

/**
 * Flag the open agent bubble (the one the `truncated: true` marker closes —
 * skipping consent cards that may sit after it) as truncated. Pure.
 * No open agent bubble → the list is returned unchanged.
 */
export function markTruncated<T extends { kind: string; truncated?: boolean }>(messages: T[]): T[] {
  let i = messages.length - 1;
  // consent asks and policy deny cards sit after the open bubble without closing it
  // (mirror of lib/chat-turn.ts::appendDelta)
  while (i >= 0 && (messages[i].kind === "auth" || messages[i].kind === "policy")) i -= 1;
  if (i < 0 || messages[i].kind !== "agent" || messages[i].truncated) return messages;
  const next = [...messages];
  next[i] = { ...next[i], truncated: true };
  return next;
}
