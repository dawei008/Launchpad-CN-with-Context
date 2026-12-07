import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { MessageAttachments } from "../../../components/chat/AttachmentViews";
import { TruncatedNotice } from "../../../components/chat/TruncatedNotice";
import { Icon } from "../../../components/Icon";
import { Markdown } from "../../../components/Markdown";
import { Alert, Spin, Tag } from "../../ui";
import { copyBrowserText } from "../../../lib/browser-compat";
import { dataIdentityRefusal } from "../../../lib/data-identity";
import { AuthCard } from "./AuthCard";
import { DataIdentityNotice } from "./DataIdentityNotice";
import { type ChatMessage, retryPromptFor } from "./messages";
import { PolicyDenyCard } from "./PolicyDenyCard";
import { toolText } from "./toolText";

export type { ChatMessage } from "./messages";

/** a failed tool card whose denial card (same tool name) follows it in the same
 *  turn keeps its raw English result text collapsed — the Chinese 「被策略拦截」 card is the
 *  thing to read. */
function deniedAfter(messages: ChatMessage[], index: number): boolean {
  const tool = messages[index];
  if (tool.kind !== "tool" || tool.toolStatus !== "error") return false;
  for (let i = index + 1; i < messages.length; i++) {
    const msg = messages[i];
    if (msg.kind === "user") return false;
    if (msg.kind === "policy" && (msg.deny?.tool ?? msg.name) === tool.name) return true;
  }
  return false;
}

/** The recorded arguments or result of a call: one clamped line while the card is
 *  closed, the whole record — JSON laid out, Chinese as Chinese — once it is opened, and a
 *  sentence where the platform's record stops short of what the tool said. */
function ToolText({ raw, open }: { raw: string; open: boolean }) {
  const { t } = useTranslation();
  const shown = toolText(raw);
  return (
    <span className="v2-chat-tool-text">
      {open ? <pre>{shown.full}</pre> : <code>{shown.line}</code>}
      {shown.cut !== null && (
        <span className="v2-chat-tool-cut" data-testid="tool-cut">
          {t("v2.chat.toolCut", { count: shown.cut })}
        </span>
      )}
    </span>
  );
}

/** One tool call: its name, how it ended, and the bounded call summary the runtime streamed
 *  — closed to one line each, opened by the card's toggle.
 *  The raw English result is collapsed when a card in the console's language says what it
 *  means: a deny card that follows (`denied`), or the notice drawn right under a
 *  failed data call that named no person (`lib/data-identity.ts`; when the gateway refused
 *  it, the notice stands in the deny card's place instead). */
function ToolCard({ message: msg, denied }: { message: ChatMessage; denied: boolean }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const refusal = msg.toolStatus === "error" && !denied ? dataIdentityRefusal(msg.toolResult) : null;
  const hasDetail = msg.toolInput !== undefined || msg.toolResult !== undefined;
  return (
    <>
      <div className={`v2-chat-tool${open ? " open" : ""}`} data-testid="tool-call">
        <div className="v2-chat-tool-head">
          <Icon name="tool" size={14} />
          <span className="mono">{msg.name}</span>
          <Tag tone={msg.toolStatus === "error" ? "red" : "green"}>
            {t(msg.toolStatus === "error" ? "v2.chat.toolFailed" : "v2.chat.toolCalled")}
          </Tag>
          {hasDetail && (
            <button
              type="button"
              className="v2-link v2-chat-tool-toggle"
              aria-expanded={open}
              onClick={() => setOpen((v) => !v)}
              data-testid="tool-toggle"
            >
              {t(open ? "v2.chat.toolCollapse" : "v2.chat.toolExpand")}
              <Icon name={open ? "angle-up" : "angle-down"} size={12} />
            </button>
          )}
        </div>
        {/* the bounded call summary the runtime streamed (≤ 512 / 256 chars) */}
        {msg.toolInput !== undefined && (
          <div className="v2-chat-tool-detail" data-testid="tool-input">
            <span className="v2-chat-tool-label">{t("v2.chat.toolInput")}</span>
            <ToolText raw={msg.toolInput} open={open} />
          </div>
        )}
        {msg.toolResult !== undefined && (denied || refusal) ? (
          <details className="v2-chat-tool-detail v2-chat-policy-raw" data-testid="tool-result-collapsed">
            <summary>{t(refusal ? "v2.chat.toolResultNoIdentity" : "v2.chat.toolResultDenied")}</summary>
            {/* the tool's own words, verbatim: this disclosure exists to show the original */}
            <code data-testid="tool-result">{msg.toolResult}</code>
          </details>
        ) : msg.toolResult !== undefined ? (
          <div className="v2-chat-tool-detail" data-testid="tool-result">
            <span className="v2-chat-tool-label">{t("v2.chat.toolResult")}</span>
            <ToolText raw={msg.toolResult} open={open} />
          </div>
        ) : null}
      </div>
      {refusal ? <DataIdentityNotice reason={refusal} tool={msg.name} /> : null}
    </>
  );
}

/** Copy a message's text: the question as typed, the answer as written (its Markdown
 *  source). The control says what happened for a moment — copied, or that the browser did
 *  not allow it — and never claims a copy that did not happen. */
function CopyMessage({ text }: { text: string }) {
  const { t } = useTranslation();
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const label = t(
    state === "copied" ? "v2.chat.copiedMessage" : state === "failed" ? "v2.chat.copyFailed" : "v2.chat.copyMessage",
  );
  return (
    <div className="v2-chat-msg-actions">
      <button
        type="button"
        className={`v2-link v2-chat-copy${state === "idle" ? "" : " said"}`}
        aria-label={label}
        title={label}
        onClick={() => {
          void copyBrowserText(text).then((ok) => {
            setState(ok ? "copied" : "failed");
            window.clearTimeout(timer.current);
            timer.current = window.setTimeout(() => setState("idle"), 2000);
          });
        }}
        data-testid="message-copy"
      >
        <Icon name={state === "copied" ? "check" : "copy"} size={13} />
        {state !== "idle" && <span>{label}</span>}
      </button>
    </div>
  );
}

/** The conversation: user / agent bubbles, tool calls, consent cards, policy
 *  denials, memory writes and errors. */
export function Thread({
  messages,
  userLabel,
  agentLabel,
  restoring,
  omitted = 0,
  onRetry,
  retryDisabled = false,
}: {
  messages: ChatMessage[];
  userLabel: string;
  agentLabel: string;
  restoring: boolean;
  /** how many earlier rows of a restored conversation the history did not return */
  omitted?: number;
  /** re-send a prompt (an auth card's retry) */
  onRetry?: (prompt: string) => void;
  retryDisabled?: boolean;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.scrollTo({ top: ref.current.scrollHeight });
  }, [messages]);

  return (
    <div className="v2-chat-thread" ref={ref} data-testid="thread">
      {restoring && messages.length === 0 && <Spin />}
      {!restoring && messages.length === 0 && (
        <div className="v2-chat-empty">
          <Icon name="chat" size={36} />
          <div>{t("v2.chat.emptyThread")}</div>
        </div>
      )}
      {omitted > 0 && messages.length > 0 && (
        <div className="v2-chat-memline" data-testid="thread-omitted">
          <span>{t("v2.chat.historyOmitted", { n: omitted })}</span>
        </div>
      )}
      {messages.map((msg, i) =>
        msg.kind === "user" ? (
          <div key={i} className="v2-chat-msg user">
            <div className="v2-chat-who">{userLabel}</div>
            <div className="v2-chat-bub">
              {msg.text && <div className="v2-chat-text">{msg.text}</div>}
              <MessageAttachments files={msg.attachments} />
            </div>
            {msg.text && <CopyMessage text={msg.text} />}
          </div>
        ) : msg.kind === "agent" ? (
          <div key={i} className="v2-chat-msg agent">
            <div className="v2-chat-who">
              {agentLabel}
              {msg.streaming && (
                <Tag tone={msg.reconnecting ? "orange" : "blue"} dot>
                  {t(msg.reconnecting ? "chatPage.turnReconnecting" : "v2.chat.streaming")}
                </Tag>
              )}
            </div>
            {msg.stopped && !msg.text.trim() ? (
              // stopped before anything was written — say so, not an empty bubble
              <div className="v2-chat-bub v2-chat-empty-turn" data-testid="turn-stopped">
                {t("v2.chat.stoppedEmpty")}
              </div>
            ) : msg.emptyTurn && !msg.text.trim() ? (
              // the turn ended without rendering anything — a visible placeholder,
              // not an empty bubble (the model may answer on the next turn; nothing is auto-sent)
              <div className="v2-chat-bub v2-chat-empty-turn" data-testid="empty-turn">
                {t("v2.chat.emptyTurn")}
              </div>
            ) : (
              <div className="v2-chat-bub">
                <Markdown text={msg.text} />
                {msg.streaming && <span className="v2-chat-caret" />}
                <TruncatedNotice truncated={msg.truncated} className="v2-chat-truncated" />
                {msg.stopped && (
                  <div className="v2-chat-stopped" data-testid="turn-stopped">
                    {t("v2.chat.stopped")}
                  </div>
                )}
              </div>
            )}
            {!msg.streaming && msg.text.trim() && <CopyMessage text={msg.text} />}
          </div>
        ) : msg.kind === "tool" ? (
          <ToolCard key={i} message={msg} denied={deniedAfter(messages, i)} />
        ) : msg.kind === "auth" && msg.auth ? (
          <AuthCard
            key={i}
            ask={msg.auth}
            retryPrompt={retryPromptFor(messages, i)}
            retryDisabled={retryDisabled || !onRetry}
            onRetry={(prompt) => onRetry?.(prompt)}
          />
        ) : msg.kind === "policy" && msg.deny && dataIdentityRefusal(msg.deny.reason) ? (
          // the gateway refused the data call for want of a person's token: not a policy's doing
          <DataIdentityNotice key={i} reason={dataIdentityRefusal(msg.deny.reason)!} tool={msg.deny.tool} raw={msg.deny.reason} />
        ) : msg.kind === "policy" && msg.deny ? (
          <PolicyDenyCard key={i} deny={msg.deny} />
        ) : msg.kind === "memory" ? (
          <div key={i} className="v2-chat-memline">
            <Icon name="memory" size={13} />
            <span>{t("v2.chat.memorySaved")}</span>
            <code>memory.create_event</code>
          </div>
        ) : (
          <div key={i} className="v2-chat-error">
            <Alert tone="error">{msg.text}</Alert>
          </div>
        ),
      )}
    </div>
  );
}
