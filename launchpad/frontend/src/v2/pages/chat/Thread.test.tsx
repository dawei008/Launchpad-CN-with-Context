// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import identity from "../../../../../backend/tests/fixtures/data_identity_refusals.json";
import { livePolicyDeny } from "../../../lib/policy-deny";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { type ChatMessage, Thread } from "./Thread";

/**
 * A member's forbidden tool call is denied by the
 * Gateway interceptor and reaches the hub as the tool's result text. The hub derives the
 * `policy_denied` frame; the thread shows the Chinese 「被策略拦截」 card naming the policies and
 * COLLAPSES the paired failed tool card's raw English result behind a details toggle.
 */
const RAW = "Tool execution failed: Tool Execution Denied: Tool call not allowed due to policy enforcement [Policy evaluation denied due to pol_0a1b2c3d4e5f, pol_1b2c3d4e5f6a]";

beforeAll(async () => {
  Element.prototype.scrollTo = () => undefined;
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(async () => {
  cleanup();
  await i18next.changeLanguage("zh-CN");
});

const deny = livePolicyDeny({
  tool: "hr-database___create_payout", reason: RAW, policy_id: "pol_0a1b2c3d4e5f",
  policy_ids: ["pol_0a1b2c3d4e5f", "pol_1b2c3d4e5f6a"],
  policy_names: { pol_0a1b2c3d4e5f: "hr_users_call_tools", pol_1b2c3d4e5f6a: "test_payout_admin_only" },
  policy_name: "hr_users_call_tools", source: "gateway", stage: null,
});
const turn: ChatMessage[] = [
  { kind: "user", text: "给 EMP-1 发 800" },
  { kind: "tool", text: "hr-database___create_payout", name: "hr-database___create_payout", toolId: "t-1", toolStatus: "error", toolResult: RAW },
  { kind: "policy", text: RAW, name: "hr-database___create_payout", deny },
  { kind: "agent", text: "这次发薪被策略拒绝了。" },
];

const mount = (messages: ChatMessage[]) =>
  render(<MemoryRouter><Thread messages={messages} userLabel="我" agentLabel="助手" restoring={false} /></MemoryRouter>);

describe("Thread — a Gateway-denied tool call", () => {
  it("collapses the failed tool card's English result and shows the Chinese deny card naming both policies", () => {
    mount(turn);
    const collapsed = screen.getByTestId("tool-result-collapsed") as HTMLDetailsElement;
    expect(collapsed.open).toBe(false);
    expect(collapsed.querySelector("summary")?.textContent).toBe(zh.v2.chat.toolResultDenied);
    expect(screen.getByTestId("tool-result").textContent).toBe(RAW);
    // the card is Chinese, names BOTH policies, keeps the English text under its own toggle
    expect(screen.getByTestId("policy-deny-card").textContent).toContain(zh.v2.chat.policyDeny.title);
    expect(screen.getByTestId("policy-deny-summary").textContent).toBe("由策略「hr_users_call_tools、test_payout_admin_only」拒绝。");
    expect(screen.getByTestId("policy-deny-policy").textContent).toContain("pol_1b2c3d4e5f6a");
    expect((screen.getByTestId("policy-deny-raw") as HTMLDetailsElement).open).toBe(false);
    expect(screen.getByTestId("policy-deny-reason").textContent).toBe(RAW);
    // no generic error row: the denial is a card, not a red line
    expect(document.querySelector(".v2-chat-error")).toBeNull();
  });

  it("keeps a failed tool card expanded when no denial follows it, or when the denial is for another tool", () => {
    mount([turn[0], turn[1]]);
    expect(screen.queryByTestId("tool-result-collapsed")).toBeNull();
    expect(screen.getByTestId("tool-result").textContent).toContain(RAW);
    cleanup();
    mount([turn[0], turn[1], { ...turn[2], name: "other", deny: { ...deny, tool: "other" } }]);
    expect(screen.queryByTestId("tool-result-collapsed")).toBeNull();
    cleanup();
    // a denial in the NEXT turn does not reach back
    mount([turn[0], turn[1], { kind: "user", text: "again" }, turn[2]]);
    expect(screen.queryByTestId("tool-result-collapsed")).toBeNull();
  });
});

/** a turn that rendered nothing (a reasoning-only `end_turn`) is a visible,
 *  localized placeholder row — not an empty agent bubble and not an error. */
describe("Thread — the empty turn", () => {
  it("renders the placeholder text in place of an empty bubble", () => {
    mount([
      { kind: "user", text: "帮我查 INC-1001" },
      { kind: "agent", text: "", emptyTurn: true },
    ]);
    const row = screen.getByTestId("empty-turn");
    expect(row.textContent).toBe(zh.v2.chat.emptyTurn);
    expect(row.className).toContain("v2-chat-empty-turn");
    expect(document.querySelector(".v2-chat-error")).toBeNull();
    // exactly one agent bubble, and it is the placeholder
    expect(document.querySelectorAll(".v2-chat-msg.agent .v2-chat-bub")).toHaveLength(1);
  });

  it("keeps an ordinary answer as a normal bubble", () => {
    mount([{ kind: "user", text: "hi" }, { kind: "agent", text: "你好" }]);
    expect(screen.queryByTestId("empty-turn")).toBeNull();
    expect(screen.getByText("你好")).toBeTruthy();
  });
});

describe("Thread — a restored conversation longer than its history answer", () => {
  const rows: ChatMessage[] = [{ kind: "user", text: "hi" }, { kind: "agent", text: "你好" }];
  const thread = (omitted?: number) =>
    render(<MemoryRouter><Thread messages={rows} userLabel="我" agentLabel="助手" restoring={false} omitted={omitted} /></MemoryRouter>);

  it("says how many earlier messages are not shown, above the first row", () => {
    thread(96);
    const line = screen.getByTestId("thread-omitted");
    expect(line.textContent).toBe("这段对话更早的 96 条消息没有在这里显示。");
    expect(screen.getByTestId("thread").firstElementChild).toBe(line);
  });

  it("says nothing for a conversation that was answered whole", () => {
    thread(0);
    expect(screen.queryByTestId("thread-omitted")).toBeNull();
    cleanup();
    thread();
    expect(screen.queryByTestId("thread-omitted")).toBeNull();
  });
});

/**
 * An agent's data tool call that named no person.
 * The tool's error says why — in English, in the tool card — and the agent's model may tell
 * the person to "try again in an authorised session". The thread says, in the console's
 * language and by the refusal's own reason, what happened and what to do. The texts are the
 * frozen real ones (`backend/tests/fixtures/data_identity_refusals.json`).
 */
describe("Thread — a data tool call that named no person", () => {
  const MODEL_SAID = "当前会话未携带用户身份，无法读取订单数据。请在已授权的会话中重试。";

  it("COA refused it for a gateway without its interceptor: the notice says what the environment is missing and whom to ask", () => {
    mount([
      { kind: "user", text: "状态为 PAID 的订单总金额是多少？" },
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-1", toolStatus: "error", toolResult: identity.coa.interceptor_missing.tool_result },
      { kind: "agent", text: MODEL_SAID },
    ]);
    const notice = screen.getByTestId("data-identity-notice");
    expect(notice.getAttribute("data-reason")).toBe("interceptor_missing");
    const text = screen.getByTestId("data-identity-text").textContent ?? "";
    expect(text).toBe(zh.v2.chat.dataIdentity.reason.interceptor_missing);
    expect(text).toContain("网关没有挂载拦截器");
    expect(text).toContain("请联系管理员");
    expect(screen.getByTestId("tool-call").nextElementSibling).toBe(notice);
  });

  it("COA refused it (a runtime that cannot carry the identity): the notice follows the tool card and says how the agent has to be published", () => {
    const raw = identity.coa.unsupported_runtime.tool_result;
    mount([
      { kind: "user", text: "状态为 PAID 的订单总金额是多少？" },
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-1", toolStatus: "error", toolResult: raw },
      { kind: "agent", text: MODEL_SAID },
    ]);
    const notice = screen.getByTestId("data-identity-notice");
    expect(notice.getAttribute("data-reason")).toBe("unsupported_runtime");
    expect(notice.textContent).toContain("没有读到数据");
    const text = screen.getByTestId("data-identity-text").textContent ?? "";
    expect(text).toBe(zh.v2.chat.dataIdentity.reason.unsupported_runtime);
    expect(text).toContain("换一个对话都没有用");
    expect(text).toContain("改用平台的模板发布（Harness 方式或 Strands 方式）。");
    // it stands right under the failed tool card, whose English result is collapsed, not gone
    expect(screen.getByTestId("tool-call").nextElementSibling).toBe(notice);
    const collapsed = screen.getByTestId("tool-result-collapsed") as HTMLDetailsElement;
    expect(collapsed.open).toBe(false);
    expect(collapsed.querySelector("summary")?.textContent).toBe(zh.v2.chat.toolResultNoIdentity);
    expect(screen.getByTestId("tool-result").textContent).toBe(raw);
    expect(screen.queryByTestId("policy-deny-card")).toBeNull();
  });

  it("the gateway refused it (interceptor): the notice stands in the deny card's place, once", () => {
    const row = identity.gateway.agent_to_agent;
    const refused = livePolicyDeny({ tool: identity.tool, reason: row.policy_denied_reason, source: "gateway", stage: null });
    mount([
      { kind: "user", text: "状态为 PAID 的订单总金额是多少？" },
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-1", toolStatus: "error", toolResult: row.tool_result },
      { kind: "policy", text: row.policy_denied_reason, name: identity.tool, deny: refused },
      { kind: "agent", text: MODEL_SAID },
    ]);
    // "refused by policy" would send the person to the wrong place as well
    expect(screen.queryByTestId("policy-deny-card")).toBeNull();
    expect(screen.getAllByTestId("data-identity-notice")).toHaveLength(1);
    expect(screen.getByTestId("data-identity-text").textContent).toBe(zh.v2.chat.dataIdentity.reason.agent_to_agent);
    expect((screen.getByTestId("data-identity-raw") as HTMLDetailsElement).open).toBe(false);
    expect(screen.getByTestId("data-identity-raw").querySelector("code")?.textContent).toBe(row.policy_denied_reason);
  });

  it.each(Object.entries(identity.gateway))("says the sentence of its reason, in the reader's language: %s", async (reason, row) => {
    const messages: ChatMessage[] = [
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-1", toolStatus: "error", toolResult: row.tool_result },
    ];
    mount(messages);
    expect(screen.getByTestId("data-identity-text").textContent).toBe(zh.v2.chat.dataIdentity.reason[reason as keyof typeof zh.v2.chat.dataIdentity.reason]);
    cleanup();
    await i18next.changeLanguage("en");
    mount(messages);
    expect(screen.getByTestId("data-identity-text").textContent).toBe(en.v2.chat.dataIdentity.reason[reason as keyof typeof en.v2.chat.dataIdentity.reason]);
  });

  it("leaves every other failed tool call and a data call that worked as they were", () => {
    mount([
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-1", toolStatus: "error", toolResult: "Error executing tool query: coa.identity.not_authorized: the user may not do this in this data domain" },
      { kind: "tool", text: identity.tool, name: identity.tool, toolId: "t-2", toolStatus: "success", toolResult: identity.coa.unsupported_runtime.tool_result },
    ]);
    expect(screen.queryByTestId("data-identity-notice")).toBeNull();
    expect(screen.queryByTestId("tool-result-collapsed")).toBeNull();
    expect(screen.getAllByTestId("tool-result")).toHaveLength(2);
  });
});

/**
 * a tool call is not one line of cut-off raw JSON with Chinese as `\\uXXXX` escapes:
 * it opens into the whole recorded call; and a message can be copied.
 */
describe("Thread — a tool call that can be read", () => {
  const ESCAPED = '{"rows": [{"status": "PAID", "note": "\\u5f53\\u524d\\u5171 16 \\u5355"}], "total": 14746.5}';

  it("shows Chinese as Chinese and opens into the whole recorded call, laid out", () => {
    mount([
      { kind: "user", text: "PAID 的订单总金额" },
      { kind: "tool", text: "coa___query", name: "coa___query", toolId: "t-1", toolStatus: "success",
        toolInput: '{"question": "\\u72b6\\u6001\\u4e3a PAID"}', toolResult: ESCAPED },
    ]);
    const card = screen.getByTestId("tool-call");
    expect(card.textContent).toContain("当前共 16 单");
    expect(card.textContent).toContain("状态为 PAID");
    expect(card.textContent).not.toContain("\\u5f53");
    const toggle = screen.getByTestId("tool-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toContain(zh.v2.chat.toolExpand);
    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(toggle.textContent).toContain(zh.v2.chat.toolCollapse);
    // opened: one key per line
    const result = screen.getByTestId("tool-result");
    expect(result.querySelector("pre")?.textContent).toBe(
      JSON.stringify({ rows: [{ status: "PAID", note: "当前共 16 单" }], total: 14746.5 }, null, 2),
    );
  });

  it("says in words that the record was cut, instead of a marker in the text", () => {
    mount([
      { kind: "user", text: "q" },
      { kind: "tool", text: "coa___query", name: "coa___query", toolId: "t-1", toolStatus: "success",
        toolResult: '{"message": "\\u672a\\u627e\\u5230\\u8fd9\\u5f20\\u8868… [+16 chars]' },
    ]);
    const result = screen.getByTestId("tool-result");
    expect(result.textContent).toContain("未找到这张表");
    expect(result.textContent).not.toContain("[+16 chars]");
    expect(screen.getByTestId("tool-cut").textContent).toBe(
      zh.v2.chat.toolCut.replace("{{count}}", "16"),
    );
  });

  it("has nothing to open on a call that recorded neither arguments nor a result", () => {
    mount([{ kind: "tool", text: "search", name: "search", toolId: "t-1" }]);
    expect(screen.queryByTestId("tool-toggle")).toBeNull();
  });
});

describe("Thread — copy a message", () => {
  it("copies the text of a question and of an answer, and says so", async () => {
    const writeText = vi.fn<(text: string) => Promise<void>>(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    mount([
      { kind: "user", text: "三天成都怎么玩" },
      { kind: "agent", text: "**第一天**：宽窄巷子。" },
      { kind: "agent", text: "还在写", streaming: true },
    ]);
    const buttons = screen.getAllByTestId("message-copy");
    // one per finished message that has text; none on the bubble still being written
    expect(buttons).toHaveLength(2);
    expect(buttons[1].getAttribute("aria-label")).toBe(zh.v2.chat.copyMessage);
    fireEvent.click(buttons[1]);
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("**第一天**：宽窄巷子。"));
    await waitFor(() => expect(buttons[1].getAttribute("aria-label")).toBe(zh.v2.chat.copiedMessage));
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith("三天成都怎么玩"));
  });
});

describe("Thread — a turn its sender stopped", () => {
  it("marks the answer that was cut short, and shows a placeholder when nothing was written", () => {
    mount([
      { kind: "user", text: "q" },
      { kind: "agent", text: "写到一半", stopped: true },
      { kind: "user", text: "q2" },
      { kind: "agent", text: "", stopped: true },
    ]);
    const notes = screen.getAllByTestId("turn-stopped");
    expect(notes).toHaveLength(2);
    expect(notes[0].textContent).toBe(zh.v2.chat.stopped);
    expect(notes[1].textContent).toBe(zh.v2.chat.stoppedEmpty);
  });
});
