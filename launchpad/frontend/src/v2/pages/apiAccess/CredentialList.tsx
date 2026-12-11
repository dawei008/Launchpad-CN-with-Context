import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useAuth } from "../../../auth/auth-context";
import { browserNavigation } from "../../../auth/AuthGate";
import { Icon } from "../../../components/Icon";
import { apiAccessApi, type ApiCredentialInfo, type ApiCredentialNotice } from "../../../lib/api";
import { useWorkspace } from "../../../workspace/workspace-context";
import { fmtTime } from "../../format";
import { useLoad, useV2Toast } from "../../hooks";
import {
  Alert,
  Button,
  Card,
  type Column,
  Confirm,
  Field,
  Modal,
  PageHeader,
  Segmented,
  Table,
  Tag,
} from "../../ui";
import { caughtText, days } from "./common";

/** The notes about ended credentials this browser's reader has put away. */
const SEEN_NOTICES_KEY = "launchpad.apiAccess.endedSeen";

function readSeen(): string[] {
  try {
    const raw = JSON.parse(localStorage.getItem(SEEN_NOTICES_KEY) ?? "[]") as unknown;
    return Array.isArray(raw) ? raw.filter((id): id is string => typeof id === "string") : [];
  } catch {
    return [];
  }
}

/**
 * The caller's access credentials — an administrator may switch to everyone's. Each row
 * says what a person needs to recognise it and to notice one that is not theirs: its name,
 * which machine and address it was paired from, when, and when it was last used.
 */
export function CredentialList() {
  const { t } = useTranslation();
  const { isAdmin, userId } = useAuth();
  const { workspaces, current } = useWorkspace();
  const toast = useV2Toast();
  const [everyone, setEveryone] = useState(false);
  const list = useLoad(() => apiAccessApi.list(everyone), `api-credentials:${everyone}`);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<ApiCredentialInfo | null>(null);
  const [revokingAll, setRevokingAll] = useState(false);
  const [seenNotices, setSeenNotices] = useState<string[]>(readSeen);

  const data = list.data;
  const rows = data?.credentials ?? [];
  const policy = data?.policy;
  const workspaceName = (id: string) => workspaces.find((w) => w.id === id)?.name ?? id;
  // the caller's credentials an administrator ended: shown until the reader puts each away
  const ended = (everyone ? [] : data?.ended_by_administrator ?? []).filter(
    (note: ApiCredentialNotice) => !seenNotices.includes(note.id),
  );
  const putAway = (id: string) => {
    const next = [...seenNotices, id].slice(-50);
    setSeenNotices(next);
    try {
      localStorage.setItem(SEEN_NOTICES_KEY, JSON.stringify(next));
    } catch {
      // per-browser convenience only
    }
  };
  // somebody else's (an administrator looking at everyone's): the dialog says whose
  const othersOwner =
    revoking && revoking.user_id !== userId ? revoking.username ?? revoking.user_id : null;

  const submit = async () => {
    if (!current) {
      setFormError(t("apiAccess.create.noWorkspace"));
      return;
    }
    setBusy(true);
    setFormError(null);
    try {
      const { redirect } = await apiAccessApi.request(name.trim(), current.id);
      // the identity provider's password page: a navigation, never a fetch
      browserNavigation.assign(redirect);
    } catch (err) {
      setFormError(caughtText(t, err));
      setBusy(false);
    }
  };

  const revoke = async () => {
    if (!revoking) return;
    setBusy(true);
    try {
      await apiAccessApi.remove(revoking.id);
      toast("success", t("apiAccess.revoked"));
      list.reload();
    } catch (err) {
      toast("error", caughtText(t, err));
    } finally {
      setBusy(false);
      setRevoking(null);
    }
  };

  const revokeAll = async () => {
    setBusy(true);
    try {
      const { deleted } = await apiAccessApi.removeAll();
      toast("success", t("apiAccess.revokeAllDone", { count: deleted }));
      list.reload();
    } catch (err) {
      toast("error", caughtText(t, err));
    } finally {
      setBusy(false);
      setRevokingAll(false);
    }
  };

  const columns: Column<ApiCredentialInfo>[] = [
    {
      key: "name",
      title: t("apiAccess.col.name"),
      render: (c) => (
        <>
          <b>{c.name}</b>
          <span className="sub mono">{c.prefix}</span>
        </>
      ),
    },
    ...(everyone
      ? [{ key: "owner", title: t("apiAccess.col.owner"), render: (c: ApiCredentialInfo) => c.username ?? "—" }]
      : []),
    {
      key: "source",
      title: t("apiAccess.col.source"),
      render: (c) => (
        <>
          <Tag tone={c.origin === "console" ? "gray" : "blue"}>{t(`apiAccess.origin.${c.origin}`)}</Tag>
          {c.channel ? (
            <span className="sub">
              {t("apiAccess.channelSource", { name: c.channel.name, sender: c.channel.sender })}
            </span>
          ) : (
            c.client_host && <span className="sub">{t("apiAccess.machine", { host: c.client_host })}</span>
          )}
        </>
      ),
    },
    { key: "workspace", title: t("apiAccess.col.workspace"), render: (c) => workspaceName(c.workspace_id) },
    { key: "created", title: t("apiAccess.col.created"), render: (c) => fmtTime(c.created_at) },
    {
      key: "lastUsed",
      title: t("apiAccess.col.lastUsed"),
      render: (c) => (c.last_used_at ? fmtTime(c.last_used_at) : <span className="v2-muted">{t("apiAccess.neverUsed")}</span>),
    },
    {
      key: "expires",
      title: t("apiAccess.col.expires"),
      render: (c) => (
        <>
          {fmtTime(c.expires_at)}
          <span className="sub">{t("apiAccess.idleEnds", { time: fmtTime(c.idle_expires_at) })}</span>
        </>
      ),
    },
    {
      key: "actions",
      title: "",
      render: (c) => (
        <Button size="sm" kind="danger" onClick={() => setRevoking(c)} testId={`v2-api-access-revoke-${c.id}`}>
          {t("apiAccess.revoke")}
        </Button>
      ),
    },
  ];

  // "revoke all" is about the caller's own: it is offered on the caller's own list only
  const mine = everyone ? [] : rows;
  return (
    <>
      <PageHeader
        title={t("apiAccess.title")}
        desc={t("apiAccess.desc")}
        end={
          data?.available && (
            <>
              <Button
                kind="danger"
                disabled={mine.length === 0}
                onClick={() => setRevokingAll(true)}
                testId="v2-api-access-revoke-all"
              >
                <Icon name="delete" size={14} /> {t("apiAccess.revokeAll")}
              </Button>
              <Button kind="primary" onClick={() => setCreating(true)} testId="v2-api-access-new">
                <Icon name="add" size={14} /> {t("apiAccess.new")}
              </Button>
            </>
          )
        }
      />
      {data && !data.available && (
        <Alert tone="warn" testId="v2-api-access-unavailable">{t("apiAccess.noIdentity")}</Alert>
      )}
      {/* said where the credentials are, not only in the rules below: signing out of the
          console is the one ordinary action that ends them all */}
      {data?.available && mine.length > 0 && (
        <Alert tone="warn" testId="v2-api-access-signout-note">{t("apiAccess.signOutEnds")}</Alert>
      )}
      {ended.map((note) => (
        <Alert tone="warn" key={note.id} testId={`v2-api-access-ended-${note.id}`}>
          {t("apiAccess.endedByAdministrator", {
            by: note.ended_by,
            time: fmtTime(note.ended_at),
            name: note.name,
            prefix: note.prefix,
          })}{" "}
          <button
            type="button"
            className="v2-link"
            onClick={() => putAway(note.id)}
            data-testid={`v2-api-access-ended-dismiss-${note.id}`}
          >
            {t("v2.common.close")}
          </button>
        </Alert>
      ))}
      <Card
        flush
        testId="v2-api-access-list"
        title={
          isAdmin ? (
            <Segmented
              value={everyone ? "everyone" : "mine"}
              options={[
                { value: "mine", label: t("apiAccess.mine") },
                { value: "everyone", label: t("apiAccess.everyone") },
              ]}
              onChange={(value) => setEveryone(value === "everyone")}
            />
          ) : undefined
        }
      >
        <Table
          columns={columns}
          rows={rows}
          rowKey={(c) => c.id}
          loading={list.loading}
          error={list.error}
          onRetry={list.reload}
          empty={t("apiAccess.none")}
          testId="v2-api-access-table"
        />
      </Card>
      <div className="v2-api-access-notes">
        {policy && (
          <Card title={t("apiAccess.rules.title")} testId="v2-api-access-rules">
            <ul className="v2-api-access-rules">
              <li>{t("apiAccess.rules.ttl", { days: days(policy.ttl_seconds) })}</li>
              <li>{t("apiAccess.rules.idle", { days: days(policy.idle_seconds) })}</li>
              <li>{t("apiAccess.rules.signOut")}</li>
              {policy.calls_per_minute > 0 && (
                <li>{t("apiAccess.rules.rate", { count: policy.calls_per_minute })}</li>
              )}
              <li>{t("apiAccess.rules.max", { count: policy.max_per_user })}</li>
            </ul>
          </Card>
        )}
        <Card title={t("apiAccess.how.title")} testId="v2-api-access-how">
          <p>{t("apiAccess.how.body")}</p>
          <pre className="v2-api-access-code">
            {`python3 lpapi.py --server ${window.location.origin} --ca-file ca.pem agents`}
          </pre>
          <p>{t("apiAccess.how.header")}</p>
          <pre className="v2-api-access-code">Authorization: Bearer lpat_…</pre>
        </Card>
      </div>

      <Modal
        open={creating}
        title={t("apiAccess.create.title")}
        onClose={() => !busy && setCreating(false)}
        testId="v2-api-access-create"
        footer={
          <>
            <Button onClick={() => setCreating(false)} disabled={busy} testId="v2-api-access-create-cancel">
              {t("v2.common.cancel")}
            </Button>
            <Button
              kind="primary"
              disabled={busy || !name.trim()}
              onClick={() => void submit()}
              testId="v2-api-access-create-submit"
            >
              {t("apiAccess.create.submit")}
            </Button>
          </>
        }
      >
        <div className="v2-form">
          <Field label={t("apiAccess.create.name")} required hint={t("apiAccess.create.nameHint")} error={formError}>
            <input
              className="v2-input"
              value={name}
              maxLength={64}
              onChange={(e) => setName(e.target.value)}
              data-testid="v2-api-access-create-name"
            />
          </Field>
          <Field label={t("apiAccess.create.workspace")}>
            <span data-testid="v2-api-access-create-workspace">{current?.name ?? "—"}</span>
          </Field>
        </div>
        <Alert tone="info">{t("apiAccess.create.notice")}</Alert>
      </Modal>

      <Confirm
        open={revoking !== null}
        title={t("apiAccess.revokeTitle")}
        body={
          othersOwner
            ? t(revoking?.client_host ? "apiAccess.revokeBodyOtherMachine" : "apiAccess.revokeBodyOther", {
                owner: othersOwner,
                name: revoking?.name ?? "",
                prefix: revoking?.prefix ?? "",
                host: revoking?.client_host ?? "",
              })
            : t("apiAccess.revokeBody", { name: revoking?.name ?? "", prefix: revoking?.prefix ?? "" })
        }
        confirmLabel={t("apiAccess.revoke")}
        danger
        busy={busy}
        onConfirm={() => void revoke()}
        onClose={() => setRevoking(null)}
      />
      <Confirm
        open={revokingAll}
        title={t("apiAccess.revokeAllTitle")}
        body={t("apiAccess.revokeAllBody", { count: mine.length })}
        confirmLabel={t("apiAccess.revokeAll")}
        danger
        busy={busy}
        onConfirm={() => void revokeAll()}
        onClose={() => setRevokingAll(false)}
      />
    </>
  );
}
