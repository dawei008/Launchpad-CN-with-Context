// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { MemoryActor, MemoryEvent, MemorySessionRow } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import type { TokenPaged } from "./common";
import { ShortTermTab } from "./ShortTermTab";

/**
 * The Chat page links here with the id IT knows a conversation by. With the principal
 * carrier on, the conversation's events are stored under a derived runtime session
 * (`lpp-…`): the list shows that row, naming its conversation, and `GET /api/memory/events`
 * answers for the conversation id. The tab must show the events, mark the row, and link
 * back to the CONVERSATION — not to a runtime session the Chat page cannot open.
 */

const ACTOR = "agent1__ada";
const CONVERSATION = "sess-ada-conversation-0001";
const DERIVED = "lpp-0a1b2c3d4e5f60718293a4b5c6d7e8f9";
const PLAIN = "sess-ada-before-the-carrier-01";

const ledger = { agent_id: "agent1", agent_name: "hr-bot", human_actor: "ada", turns: 1, message_count: 2 };
const rows: MemorySessionRow[] = [
  { session_id: DERIVED, actor_id: ACTOR, created_at: "2026-12-01T08:00:00Z", ledger, conversation_session_id: CONVERSATION },
  { session_id: PLAIN, actor_id: ACTOR, created_at: "2026-11-30T08:00:00Z", ledger },
];
const event: MemoryEvent = {
  event_id: "e1", at: "2026-12-01T08:00:01Z", branch: null, metadata: {},
  payload: [{ kind: "conversational", role: "USER", text: "my favourite colour is teal", parts: [], blob_bytes: null }],
};

const memoryEvents = vi.fn(async (...args: [string, string, string?]) => ({ items: [event], next_token: null, asked: args.length }));
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      memorySessions: vi.fn(async () => ({ items: rows, next_token: null })),
      memoryEvents: (actor: string, session: string, token?: string) => memoryEvents(actor, session, token),
    },
  };
});

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
afterEach(() => { cleanup(); memoryEvents.mockClear(); });

const actors: TokenPaged<MemoryActor> = {
  items: [{ actor_id: ACTOR, agent_id: "agent1", agent_name: "hr-bot", human_actor: "ada", scoped: true }],
  token: null, loading: false, error: null, loadMore: () => undefined, reload: () => undefined,
} as unknown as TokenPaged<MemoryActor>;

function mount(sessionId: string) {
  render(
    <MemoryRouter>
      <ShortTermTab actors={actors} actorId={ACTOR} sessionId={sessionId} onSelectActor={() => undefined} onSelectSession={() => undefined} />
    </MemoryRouter>,
  );
}
const selected = () => Array.from(document.querySelectorAll(".v2-memory-sessions .v2-memory-item.on, .v2-memory-item.on"))
  .map((el) => (el.getAttribute("data-testid") ?? "").replace("v2-memory-session-", ""))
  .filter((id) => id === DERIVED || id === PLAIN);

describe("ShortTermTab opened with the conversation's id (the Chat page's link)", () => {
  it("shows the events, marks the conversation's runtime session and links back to the conversation", async () => {
    mount(CONVERSATION);
    await waitFor(() => expect(screen.getAllByTestId("v2-memory-event")).toHaveLength(1));
    // the read names the conversation: the server resolves where its events are stored
    expect(memoryEvents.mock.calls.map((call) => call.slice(0, 2))).toEqual([[ACTOR, CONVERSATION]]);
    expect(screen.getByText("my favourite colour is teal")).toBeTruthy();
    expect(selected()).toEqual([DERIVED]);
    const link = screen.getByTestId("v2-memory-open-chat").getAttribute("href") ?? "";
    expect(link).toBe(`/v2/chat?agent=agent1&session=${CONVERSATION}`);
    expect(link).not.toContain("lpp-");
  });

  it("links a derived runtime session picked from the list back to its conversation too", async () => {
    mount(DERIVED);
    await waitFor(() => expect(screen.getAllByTestId("v2-memory-event")).toHaveLength(1));
    expect(memoryEvents.mock.calls.map((call) => call.slice(0, 2))).toEqual([[ACTOR, DERIVED]]);
    expect(selected()).toEqual([DERIVED]);
    expect(screen.getByTestId("v2-memory-open-chat").getAttribute("href")).toBe(`/v2/chat?agent=agent1&session=${CONVERSATION}`);
  });

  it("leaves a session without a derived one exactly as it was", async () => {
    mount(PLAIN);
    await waitFor(() => expect(screen.getAllByTestId("v2-memory-event")).toHaveLength(1));
    expect(selected()).toEqual([PLAIN]);
    expect(screen.getByTestId("v2-memory-open-chat").getAttribute("href")).toBe(`/v2/chat?agent=agent1&session=${PLAIN}`);
  });
});

/**
 * The Chat page and the session list of
 * 运行监控 call a conversation by one id, which is not its runtime session's (`lpp-…`).
 * The list and the context line show the conversation's id — the runtime session's beside it.
 */
describe("ShortTermTab shows a conversation under the id the other pages use", () => {
  it("lists the derived runtime session under its conversation's id, the runtime id kept beside it", async () => {
    mount(CONVERSATION);
    await waitFor(() => expect(screen.getAllByTestId("v2-memory-event")).toHaveLength(1));
    const row = screen.getByTestId(`v2-memory-session-${DERIVED}`);
    const shown = row.querySelector(".v2-memory-item-main")?.textContent ?? "";
    expect(shown.startsWith(CONVERSATION.slice(0, 12))).toBe(true);
    expect(shown).not.toContain("lpp-");
    expect(screen.getByTestId(`v2-memory-session-runtime-${DERIVED}`).textContent).toContain("lpp-");
    // both ids in full for whoever needs to copy one
    expect(row.getAttribute("title")).toContain(CONVERSATION);
    expect(row.getAttribute("title")).toContain(DERIVED);
    // the context line above the events names the conversation as well
    expect(screen.getByTestId("v2-memory-context").textContent).toContain(CONVERSATION.slice(0, 12));
    expect(screen.getByTestId("v2-memory-context").textContent).not.toContain("lpp-");
  });

  it("a session that is its own conversation shows one id", async () => {
    mount(PLAIN);
    await waitFor(() => expect(screen.getAllByTestId("v2-memory-event")).toHaveLength(1));
    const shown = screen.getByTestId(`v2-memory-session-${PLAIN}`).querySelector(".v2-memory-item-main")?.textContent ?? "";
    expect(shown.startsWith(PLAIN.slice(0, 12))).toBe(true);
    expect(screen.queryByTestId(`v2-memory-session-runtime-${PLAIN}`)).toBeNull();
  });
});
