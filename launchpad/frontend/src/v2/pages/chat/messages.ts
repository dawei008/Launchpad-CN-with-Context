import type { ChatAttachmentMetadata } from "../../../lib/api";
import type { PolicyDeny } from "../../../lib/policy-deny";
import type { AuthAsk } from "../../../lib/user-grants";

export { retryPromptFor } from "../../../lib/user-grants";
export { markTruncated } from "../../../lib/chat";
// the Chat page's one delta reducer (the page-load replay must
// build its rows exactly as a just-sent turn does)
export { appendDelta } from "../../../lib/chat-turn";

export interface ChatMessage {
  kind: "user" | "agent" | "tool" | "memory" | "error" | "auth" | "policy";
  text: string;
  name?: string;
  streaming?: boolean;
  /** kind "agent", while streaming: the connection dropped and the link is reattaching
   *  to the turn that keeps running server-side */
  reconnecting?: boolean;
  attachments?: ChatAttachmentMetadata[];
  /** kind "auth": the as_user consent ask */
  auth?: AuthAsk;
  /** kind "agent": the runtime closed this answer at the model's token limit */
  truncated?: boolean;
  /** kind "agent": the turn ended without rendering anything — the row is the
   *  thread's placeholder, not an empty bubble */
  emptyTurn?: boolean;
  /** kind "agent": the turn's sender stopped it — what had streamed is the answer
   *  (possibly nothing) */
  stopped?: boolean;
  /** kind "policy": a call the self-hosted Cedar policy denied */
  deny?: PolicyDeny;
  /** kind "tool": the runtime's tool-use id — what `tool_input` / `tool_result`
   *  frames are matched on */
  toolId?: string | null;
  /** kind "tool": the call's arguments (≤ 512 chars) and the bounded result summary */
  toolInput?: string;
  toolResult?: string;
  toolStatus?: string;
}

/** A `tool_input` / `tool_result` frame, as the page's reducer sees it. */
export interface ToolDetailFrame {
  id?: string | null;
  name?: string;
  input?: string;
  summary?: string;
  status?: string;
}

/**
 * Complete the tool row a `tool_input` / `tool_result` frame belongs to: the newest tool
 * row with the frame's id, else (no id on either side) the newest tool row of that name,
 * else the newest tool row. A frame nothing matches is dropped — a row is never invented
 * (history does the same: `update_tool_message`).
 */
export function applyToolDetail(messages: ChatMessage[], frame: ToolDetailFrame): ChatMessage[] {
  let index = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg.kind !== "tool") continue;
    if (frame.id) {
      if (msg.toolId === frame.id) { index = i; break; }
      continue;
    }
    if (frame.name && msg.name !== frame.name) continue;
    index = i;
    break;
  }
  if (index < 0) return messages;
  const current = messages[index];
  const next: ChatMessage = { ...current };
  if (frame.input !== undefined) next.toolInput = frame.input;
  if (frame.summary !== undefined) next.toolResult = frame.summary;
  if (frame.status) next.toolStatus = frame.status;
  return messages.map((msg, i) => (i === index ? next : msg));
}

/**
 * `done {empty_turn: true}` — the turn streamed nothing the thread draws. The
 * open answer bubble of THIS turn (a whitespace-only delta may have opened one; consent /
 * policy cards after it do not close it) becomes the placeholder row; without one, a
 * placeholder row is appended. A finished bubble of an earlier turn is never touched.
 */
export function markEmptyTurn(messages: ChatMessage[]): ChatMessage[] {
  let i = messages.length - 1;
  while (i >= 0 && (messages[i].kind === "auth" || messages[i].kind === "policy")) i -= 1;
  if (i >= 0 && messages[i].kind === "agent" && messages[i].streaming) {
    const next = [...messages];
    next[i] = { ...next[i], text: "", emptyTurn: true };
    return next;
  }
  return [...messages, { kind: "agent", text: "", emptyTurn: true }];
}

/**
 * `done {stopped: true}` — the turn's sender stopped it. The open answer bubble of THIS
 * turn keeps what had streamed and carries the mark; when nothing had been written (stopped
 * while the model was thinking, or right after a tool call) a marked empty row is appended,
 * exactly the row the server keeps. A finished bubble of an earlier turn is never touched.
 */
export function markStopped(messages: ChatMessage[]): ChatMessage[] {
  let i = messages.length - 1;
  while (i >= 0 && (messages[i].kind === "auth" || messages[i].kind === "policy")) i -= 1;
  if (i >= 0 && messages[i].kind === "agent" && messages[i].streaming) {
    const next = [...messages];
    next[i] = { ...next[i], stopped: true };
    return next;
  }
  return [...messages, { kind: "agent", text: "", stopped: true }];
}
