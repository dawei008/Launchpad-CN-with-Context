// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../auth/auth-context";
import type { AgentInfo, ChatSessionInfo } from "../../lib/api";
import en from "../../locales/en/common.json";
import { ToastContext } from "../hooks";
import { V2Chat } from "./Chat";

/**
 * What a person must not meet on the Chat page:
 *  - an ENDED session opened from the history that offers a message box: a message sent in
 *    it would be refused ("this session was ended") although ending promises that the next
 *    message opens a new session. The page offers "start a new session" there;
 *  - an answer being written that nothing can stop: "stop generating" asks the server to
 *    end the turn, and what has streamed stays as the answer, marked.
 */

const agent: AgentInfo = {
  id: "a1", name: "helper", method: "harness", status: "active", arn: null, resource_id: null,
  version: null, created_by: "u-ada", created_by_name: "ada", error: null, spec: {},
  invoke_capability: { eligible: true, reason: null, reason_code: null },
} as AgentInfo;

const SID = "s".repeat(40);
const frame = (event: string, data: unknown, seq: number) =>
  `id: ${seq}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

/** A response whose frames the test feeds one by one — a turn that is still being written. */
function liveSse() {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({ start: (c) => { controller = c; } });
  return {
    response: new Response(stream, { headers: { "content-type": "text/event-stream" } }),
    push: (text: string) => controller.enqueue(encoder.encode(text)),
    end: () => controller.close(),
  };
}

let agentsList: AgentInfo[] = [agent];
let sessions: ChatSessionInfo[] = [];
let history: unknown = { messages: [], live_turn: null };
let live = liveSse();
const stopTurn = vi.fn(async (...asked: [agent: string, session: string, turn: number]) => ({
  session_id: asked[1], turn: asked[2], stopping: true,
}));

vi.mock("../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listAgents: () => Promise.resolve({ agents: agentsList }),
      listChatSessions: () => Promise.resolve({ sessions }),
    },
    chatApi: {
      ...actual.chatApi,
      stream: async () => live.response,
      history: async () => history,
      stopTurn: (a: string, s: string, n: number) => stopTurn(a, s, n),
      memory: () => Promise.reject(new Error("no memory in this test")),
    },
  };
});

const auth: AuthContextValue = {
  authRequired: true, username: "ada", userId: "u-ada", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => true, logout: async () => undefined,
};

function mount(path: string) {
  return render(
    <ToastContext.Provider value={() => undefined}>
      <AuthContext.Provider value={auth}>
        <MemoryRouter initialEntries={[path]}>
          <V2Chat />
        </MemoryRouter>
      </AuthContext.Provider>
    </ToastContext.Provider>,
  );
}

beforeAll(async () => {
  Element.prototype.scrollTo = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  agentsList = [agent];
  sessions = [];
  history = { messages: [], live_turn: null };
  live = liveSse();
  stopTurn.mockClear();
});

describe("V2Chat — an ended session", () => {
  it("offers a new session instead of a message box, and says why", async () => {
    sessions = [{
      session_id: SID, actor_id: "ada", turns: 1, last_at: "2026-12-03T10:00:00+08:00",
      ended_at: "2026-12-03T10:05:00+08:00", preview: "Plan a trip", source: "console",
    } as ChatSessionInfo];
    history = {
      messages: [
        { role: "user", text: "Plan a trip", name: null, attachments: [], at: null },
        { role: "agent", text: "Three days in Chengdu.", name: null, attachments: [], at: null },
      ],
      live_turn: null,
      ended_at: "2026-12-03T10:05:00+08:00",
    };
    mount(`/v2/chat?agent=a1&session=${SID}`);
    await screen.findByText("Three days in Chengdu.");
    const notice = await screen.findByTestId("chat-ended-notice");
    expect(notice.textContent).toContain(en.chatPage.endedNotice);
    // no message box to type into an ended session
    expect(screen.queryByTestId("chat-input")).toBeNull();
    expect(screen.queryByTestId("chat-send")).toBeNull();

    fireEvent.click(screen.getByTestId("chat-ended-new-session"));
    const input = (await screen.findByTestId("chat-input")) as HTMLTextAreaElement;
    expect(input.disabled).toBe(false);
    expect(screen.queryByText("Three days in Chengdu.")).toBeNull();
    expect(screen.queryByTestId("chat-ended-notice")).toBeNull();
  });

  it("knows a session is ended from its history alone (a row the list no longer shows)", async () => {
    history = {
      messages: [{ role: "user", text: "An old one", name: null, attachments: [], at: null }],
      live_turn: null,
      ended_at: "2026-11-01T10:05:00+08:00",
    };
    mount(`/v2/chat?agent=a1&session=${SID}`);
    await screen.findByText("An old one");
    expect(await screen.findByTestId("chat-ended-notice")).toBeTruthy();
  });

  it("the confirmation and the notice speak of a new session", () => {
    for (const text of [en.v2.chat.confirmEndBody, en.chatPage.ended, en.chatPage.endedAlready]) {
      expect(text).toMatch(/new session/i);
    }
  });
});

describe("V2Chat — stop generating", () => {
  it("asks the server to end the turn and keeps what was written, marked as stopped", async () => {
    mount("/v2/chat?agent=a1");
    const input = (await screen.findByTestId("chat-input")) as HTMLTextAreaElement;
    await waitFor(() => expect(input.disabled).toBe(false));
    // nothing to stop while nothing is being generated
    expect(screen.queryByTestId("chat-stop")).toBeNull();
    fireEvent.change(input, { target: { value: "Write a long essay" } });
    fireEvent.click(screen.getByTestId("chat-send"));

    live.push(frame("meta", { session_id: SID, agent: "helper", mode: "stream", turn: 1 }, 1));
    live.push(frame("delta", { text: "Once upon a time" }, 2));
    await screen.findByText("Once upon a time");
    const stop = (await screen.findByTestId("chat-stop")) as HTMLButtonElement;
    await waitFor(() => expect(stop.disabled).toBe(false));
    expect(stop.textContent).toContain(en.v2.chat.stop);
    expect(screen.queryByTestId("chat-send")).toBeNull();

    fireEvent.click(stop);
    await waitFor(() => expect(stopTurn).toHaveBeenCalledWith("a1", SID, 1));
    // told once; the button says so until the turn's end arrives
    await waitFor(() => expect((screen.getByTestId("chat-stop") as HTMLButtonElement).disabled).toBe(true));
    expect(screen.getByTestId("chat-stop").textContent).toContain(en.v2.chat.stopping);

    live.push(frame("done", { stopped: true }, 3));
    live.end();
    const note = await screen.findByTestId("turn-stopped");
    expect(note.textContent).toContain(en.v2.chat.stopped);
    // the answer so far stays; it is not an error, and the prompt is not put back
    expect(screen.getByText("Once upon a time")).toBeTruthy();
    expect(document.querySelector(".v2-chat-error")).toBeNull();
    await waitFor(() => expect(screen.queryByTestId("chat-stop")).toBeNull());
    const after = screen.getByTestId("chat-input") as HTMLTextAreaElement;
    expect(after.disabled).toBe(false);
    expect(after.value).toBe("");
    expect(stopTurn).toHaveBeenCalledTimes(1);
  });

  it("replays a stopped answer from the history with the same mark", async () => {
    history = {
      messages: [
        { role: "user", text: "Write a long essay", name: null, attachments: [], at: null },
        { role: "agent", text: "Once upon a time", name: null, attachments: [], at: null, stopped: true },
      ],
      live_turn: null,
      ended_at: null,
    };
    mount(`/v2/chat?agent=a1&session=${SID}`);
    await screen.findByText("Once upon a time");
    expect((await screen.findByTestId("turn-stopped")).textContent).toContain(en.v2.chat.stopped);
    // the session goes on: the message box is there
    expect(screen.getByTestId("chat-input")).toBeTruthy();
  });
});

describe("V2Chat — an agent that is being re-published", () => {
  const republishing: AgentInfo = {
    ...agent, id: "a2", name: "xiaoyou", status: "deploying", redeploying: true,
    invoke_capability: { eligible: false, reason: "agent is not active", reason_code: "not-active" },
  } as AgentInfo;

  it("stays in the picker, says why it cannot be talked to, and comes back by itself", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    agentsList = [agent, republishing];
    mount("/v2/chat?agent=a2");
    // selected from the link like any listed agent — not the "no such agent" notice
    const notice = await screen.findByTestId("chat-redeploying-notice");
    expect(notice.textContent).toContain(en.chatPage.redeploying);
    expect(screen.queryByText(/still deploying/i)).toBeNull();
    // listed under its name with the state said in the option
    fireEvent.click(screen.getByTestId("agent-select"));
    const label = en.chatPage.redeployingOption.replace("{{name}}", "xiaoyou");
    await waitFor(() => expect(screen.getAllByText(label).length).toBeGreaterThanOrEqual(1));
    // no message can be sent meanwhile, and the control says why
    const input = screen.getByTestId("chat-input") as HTMLTextAreaElement;
    expect(input.disabled).toBe(true);
    expect((screen.getByTestId("chat-send") as HTMLButtonElement).title).toBe(en.chatPage.redeployingShort);

    // the new version is up: the page finds out on its own
    agentsList = [agent, { ...republishing, status: "active", redeploying: false, invoke_capability: { eligible: true, reason: null, reason_code: null } } as AgentInfo];
    await vi.advanceTimersByTimeAsync(9000);
    await waitFor(() => expect(screen.queryByTestId("chat-redeploying-notice")).toBeNull());
    await waitFor(() => expect((screen.getByTestId("chat-input") as HTMLTextAreaElement).disabled).toBe(false));
  });
});
