import { Icon } from "../../../components/Icon";
import { copyBrowserText } from "../../../lib/browser-compat";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import {
  type ChatMemorySummary,
  type ChatTraceInfo,
  errorMessage,
} from "../../../lib/api";
import type { AgentMemoryState } from "../../../lib/chat";
import { useV2Toast } from "../../hooks";
import { Kpi, LinkButton, SubTabs } from "../../ui";
import { classicMemoryToV2 } from "../memory/classicUrl";
import { TracePanel } from "./TracePanel";

export type InspectorTab = "trace" | "memory" | "api";

async function copy(text: string, toast: ReturnType<typeof useV2Toast>, done: string) {
  try {
    if (await copyBrowserText(text)) toast("success", done);
  } catch (err) {
    toast("error", errorMessage(err));
  }
}

/** Right-hand debug rail: session trace, session memory, the equivalent API call. */
export function Inspector({
  tab,
  onTab,
  agentId,
  sessionId,
  memory,
  memoryState,
  trace,
  traceBusy,
  traceError,
  onLoadTrace,
}: {
  tab: InspectorTab;
  onTab: (tab: InspectorTab) => void;
  agentId: string;
  sessionId: string | null;
  memory: ChatMemorySummary | null;
  memoryState: AgentMemoryState;
  /** `GET /api/traces/{session_id}` for the current session, null until loaded. */
  trace: ChatTraceInfo | null;
  traceBusy: boolean;
  traceError?: string | null;
  onLoadTrace: () => void;
}) {
  const { t } = useTranslation();
  return (
    <>
      <div className="v2-chat-inspector-tabs">
        <SubTabs
          value={tab}
          onChange={onTab}
          tabs={[
            { value: "trace", label: t("v2.chat.tabTrace") },
            { value: "memory", label: t("v2.chat.tabMemory") },
            { value: "api", label: t("v2.chat.tabApi") },
          ]}
        />
      </div>
      <div className="v2-chat-inspector-body">
        {tab === "trace" && (
          <TracePanel sessionId={sessionId} trace={trace} busy={traceBusy} error={traceError} onLoad={onLoadTrace} />
        )}
        {tab === "memory" && <MemoryPanel sessionId={sessionId} memory={memory} memoryState={memoryState} />}
        {tab === "api" && <ApiPanel agentId={agentId} sessionId={sessionId} />}
      </div>
    </>
  );
}

function MemoryPanel({
  sessionId,
  memory,
  memoryState,
}: {
  sessionId: string | null;
  memory: ChatMemorySummary | null;
  memoryState: AgentMemoryState;
}) {
  const { t } = useTranslation();
  return (
    <div className="v2-stack" data-testid="memory-panel">
      {memoryState === "off" && (
        <div className="v2-chat-rail-empty" data-testid="memory-disabled-note">
          {t("v2.chat.memoryDisabledNote")}
        </div>
      )}
      <div className="v2-chat-kpis">
        <Kpi label={t("chatPage.shortTermEvents")} value={memory?.event_count ?? 0} />
        <Kpi label={t("chatPage.longTermRecords")} value={memory?.records.length ?? 0} />
      </div>
      {sessionId && memory?.actor_id && (
        <a
          className="v2-chat-extlink"
          href={classicMemoryToV2(
            `?view=short-term&actor=${encodeURIComponent(memory.actor_id)}&session=${encodeURIComponent(sessionId)}`,
          )}
          target="_blank"
          rel="noreferrer"
          data-testid="open-in-memory"
        >
          {t("v2.chat.openInMemory")}
          <Icon name="external" size={12} />
        </a>
      )}
      {!sessionId && <div className="v2-chat-rail-empty">{t("v2.chat.memoryPlaceholder")}</div>}
      {memory && memory.records.length > 0 && (
        <div className="v2-chat-records">
          {memory.records.map((r, i) => (
            <div key={i} className="v2-chat-record">
              <span className="v2-chat-record-ns mono">{r.namespace}</span>
              <span>{r.text}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function ApiPanel({ agentId, sessionId }: { agentId: string; sessionId: string | null }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const origin = window.location.origin;
  const id = agentId || "<id>";

  // the helper pairs by itself; any other program sends the credential in a header
  const helper = `python3 lpapi.py --server ${origin} --ca-file ca.pem \\
  invoke ${id} "…"`;
  const snippet = `curl -N -X POST \\
  ${origin}/v1/agents/${id}/invoke-stream \\
  -H "Authorization: Bearer lpat_…" \\
  -H "Content-Type: application/json" \\
  -d '{"prompt":"…","session_id":${sessionId ? `"${sessionId}"` : "null"}}'`;

  return (
    <div className="v2-stack" data-testid="api-panel">
      <div className="v2-sub-title v2-chat-sub">
        {t("v2.chat.apiTitle")}
        <LinkButton onClick={() => void copy(snippet, toast, t("v2.chat.copied"))} testId="api-copy">
          <Icon name="copy" size={12} /> {t("v2.chat.copy")}
        </LinkButton>
      </div>
      <div className="v2-muted">{t("v2.chat.apiHint")}</div>
      <pre className="v2-pre v2-chat-snippet" data-testid="api-helper">{helper}</pre>
      <pre className="v2-pre v2-chat-snippet" data-testid="api-snippet">{snippet}</pre>
      <div className="v2-muted">{t("v2.chat.apiCredentialHint")}</div>
      <Link className="v2-link" to="/v2/api-access" data-testid="api-access-link">
        <Icon name="terminal" size={13} /> {t("v2.chat.apiCredentialLink")}
      </Link>
    </div>
  );
}
