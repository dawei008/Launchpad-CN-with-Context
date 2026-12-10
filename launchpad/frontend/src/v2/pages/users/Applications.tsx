import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { Icon } from "../../../components/Icon";
import {
  type AccountApplication,
  type AccountApplicationList,
  type AgentPermission,
  api,
  ApiError,
  errorMessage,
} from "../../../lib/api";
import { hasFeature, useFeatures } from "../../../lib/capabilities";
import { useWorkspace } from "../../../workspace/workspace-context";
import { fmtTime } from "../../format";
import { useV2Toast } from "../../hooks";
import {
  Alert,
  Button,
  Card,
  type Column,
  Confirm,
  Field,
  LinkButton,
  Modal,
  Pager,
  SearchInput,
  Table,
  Tag,
} from "../../ui";
import { approvalPermissionChips, clampDays, DEFAULT_GRANT, DEFAULT_VALID_DAYS, MAX_EXTEND_DAYS } from "./common";
import { grantOnApproval, useDataCreator } from "./dataCreator";
import { DataCreatorApprovalField } from "./DataRole";
import { GrantChip } from "./tags";

/** The backend's answer when this identity provider has no applications to decide. */
const NOT_SUPPORTED = "applications.not_supported";
/** One page of applications; the provider pages and counts them, so a page costs the same
 *  however many wait. Also the most "reject selected" sends in one call. */
const PAGE_SIZE = 50;
/** how long typing in the search box rests before the list is asked again */
const SEARCH_REST_MS = 300;

type Loaded =
  | { state: "loading" }
  | { state: "absent" } // accounts are not applied for through this console
  | { state: "failed"; message: string }
  // ``q``: the search the list was read for (the box may already hold the next one)
  | { state: "ready"; list: AccountApplicationList; q: string };

/**
 * Applications for an account, above the account list: people who filled in the identity
 * provider's registration page and wait for an administrator. They are not console
 * accounts yet — an applicant cannot sign in anywhere — so they come from the provider,
 * not from the account table below. Approving asks for the same choices as approving a
 * pending account (environments, validity, permissions) plus the provider's groups to
 * join, and creates the console account in the same step; rejecting deletes the
 * application. Renders nothing where accounts are not applied for through the console.
 *
 * The list is one page at a time, by login name, with how many wait in all: nothing limits
 * how many people apply, and a page reads the same however many do. The applications on a
 * page can be selected and rejected in one step, which is how an administrator clears a
 * flood of them; each is still checked by the provider as one rejection is.
 *
 * The login name and the contact address are what a stranger typed: shown as text, and
 * the address is labelled as unverified.
 */
export function AccountApplications({
  onDecided,
  onCount,
}: {
  onDecided: () => void;
  /** how many applications wait: a number once the list is read, `"absent"` where accounts
   *  are not applied for through the console, `null` while it is not known */
  onCount?: (waiting: number | "absent" | null) => void;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { workspaces } = useWorkspace();
  const policyOn = hasFeature(useFeatures().features, "policy");
  const [loaded, setLoaded] = useState<Loaded>({ state: "loading" });
  const [nonce, setNonce] = useState(0);
  const [busy, setBusy] = useState(false);
  const [page, setPage] = useState(1);
  const [typed, setTyped] = useState("");
  const [query, setQuery] = useState("");
  // ids selected on the page shown; another page or another search starts with none
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [rejectingSelected, setRejectingSelected] = useState(false);
  const [rejecting, setRejecting] = useState<AccountApplication | null>(null);
  const [approving, setApproving] = useState<AccountApplication | null>(null);
  const [grants, setGrants] = useState<string[]>([]);
  const [groups, setGroups] = useState<string[]>([]);
  const [permissions, setPermissions] = useState<AgentPermission[]>([]);
  const [days, setDays] = useState(String(DEFAULT_VALID_DAYS));
  // the data service's creator role: not ticked when the dialog opens, like every permission;
  // whether this administrator can grant it is asked when the dialog opens
  const [dataCreator, setDataCreator] = useState(false);
  const dataRole = useDataCreator(null, approving !== null).value;

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQuery(typed.trim().toLowerCase());
      setPage(1);
    }, SEARCH_REST_MS);
    return () => window.clearTimeout(timer);
  }, [typed]);

  useEffect(() => {
    let live = true;
    setSelected(new Set());
    api
      .listAccountApplications({ offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE, q: query || undefined })
      .then((list) => {
        if (!live) return;
        // the last page emptied by a decision: show the one before it
        if (list.items.length === 0 && list.total > 0 && page > 1) {
          setPage(Math.max(1, Math.ceil(list.total / PAGE_SIZE)));
          return;
        }
        setLoaded({ state: "ready", list, q: query });
      })
      .catch((err: unknown) => {
        if (!live) return;
        if (err instanceof ApiError && err.code === NOT_SUPPORTED) setLoaded({ state: "absent" });
        else setLoaded({ state: "failed", message: errorMessage(err) });
      });
    return () => {
      live = false;
    };
  }, [nonce, page, query]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  // how many wait in all, not how many a search kept
  const [waitingInAll, setWaitingInAll] = useState<number | null>(null);
  useEffect(() => {
    if (loaded.state === "ready" && !query) setWaitingInAll(loaded.list.total);
  }, [loaded, query]);
  const waiting = loaded.state === "absent" ? "absent" : waitingInAll;
  useEffect(() => onCount?.(waiting), [onCount, waiting]);

  if (loaded.state === "loading" || loaded.state === "absent") return null;

  const list = loaded.state === "ready" ? loaded.list : null;
  const offeredGroups = list?.groups ?? [];
  const shown = list?.items ?? [];
  const pages = Math.max(1, Math.ceil((list?.total ?? 0) / PAGE_SIZE));
  const allSelected = shown.length > 0 && shown.every((a) => selected.has(a.id));
  const toggle = (id: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const openApprove = (application: AccountApplication) => {
    setGrants([DEFAULT_GRANT]);
    // every group the provider offers is ticked: the group of the console's users is what
    // a data domain's owner grants access to once for all of them
    setGroups(offeredGroups);
    setPermissions([]);
    setDataCreator(false);
    setDays(String(DEFAULT_VALID_DAYS));
    setApproving(application);
    void api
      .userStats()
      .then((stats) => setDays((shown) => (shown === String(DEFAULT_VALID_DAYS) ? String(stats.valid_days) : shown)))
      .catch(() => undefined);
  };

  /** Runs a decision; answers what it returned, or null when it failed (already said). */
  const decide = async <T,>(work: () => Promise<T>, successKey: string, username: string): Promise<T | null> => {
    setBusy(true);
    try {
      const result = await work();
      // an approval also says what the data service still had granted to this login name,
      // left by an earlier account of it: taken back before the applicant was let in
      const left = (result as { data_grants_revoked?: number } | null)?.data_grants_revoked;
      const leftovers = left ? ` ${t("usersPage.approvedLeftovers", { count: left })}` : "";
      toast("success", `${t(successKey, { username })}${leftovers}`);
      onDecided();
      return result;
    } catch (err) {
      toast("error", t("usersPage.actionFailed", { msg: errorMessage(err) }));
      return null;
    } finally {
      setBusy(false);
      reload();
    }
  };

  const rejectSelected = async () => {
    const named = shown.filter((a) => selected.has(a.id)).map((a) => ({ id: a.id, username: a.username }));
    if (named.length === 0) return;
    setBusy(true);
    try {
      const result = await api.rejectAccountApplications(named);
      if (result.rejected.length > 0) toast("success", t("usersPage.applications.rejectedMany", { count: result.rejected.length }));
      if (result.refused.length > 0) {
        toast(
          "error",
          t("usersPage.applications.keptMany", {
            count: result.refused.length,
            names: result.refused.map((a) => a.username).join("、"),
            why: result.refused[0].why,
          }),
        );
      }
      if (result.rejected.length > 0) onDecided();
    } catch (err) {
      toast("error", t("usersPage.actionFailed", { msg: errorMessage(err) }));
    } finally {
      setBusy(false);
      reload();
    }
  };

  const columns: Column<AccountApplication>[] = [
    {
      key: "select",
      width: 32,
      title: (
        <input
          type="checkbox"
          checked={allSelected}
          disabled={busy || shown.length === 0}
          onChange={() => setSelected(allSelected ? new Set() : new Set(shown.map((a) => a.id)))}
          aria-label={t("usersPage.applications.selectPage")}
          data-testid="v2-applications-select-page"
        />
      ),
      render: (a) => (
        <input
          type="checkbox"
          checked={selected.has(a.id)}
          disabled={busy}
          onChange={() => toggle(a.id)}
          aria-label={t("usersPage.applications.selectOne", { username: a.username })}
          data-testid={`v2-applications-select-${a.id}`}
        />
      ),
    },
    {
      key: "user",
      title: t("usersPage.applications.col.username"),
      render: (a) => (
        <>
          <b data-testid={`v2-applications-name-${a.id}`}>{a.username}</b>
          {!a.approvable && (
            <span className="sub">
              <Tag tone="orange" title={a.problem ?? undefined}>
                {t("usersPage.applications.notApprovable")}
              </Tag>
            </span>
          )}
        </>
      ),
    },
    {
      key: "contact",
      title: t("usersPage.applications.col.contact"),
      render: (a) => (
        <>
          {a.contact_email || "—"}
          <span className="sub">{t("usersPage.applications.unverified")}</span>
        </>
      ),
    },
    {
      key: "applied",
      className: "v2-users-nowrap",
      title: t("usersPage.applications.col.applied"),
      render: (a) => (a.applied_at ? fmtTime(a.applied_at) : "—"),
    },
    {
      key: "source",
      title: t("usersPage.applications.col.source"),
      render: (a) => a.source ?? <span className="v2-muted">{t("usersPage.applications.sourceUnknown")}</span>,
    },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (a) => (
        <div className="v2-actions">
          <LinkButton
            disabled={busy || !a.approvable}
            title={a.approvable ? undefined : t("usersPage.applications.notApprovableHint")}
            onClick={() => openApprove(a)}
            testId={`v2-applications-approve-${a.id}`}
          >
            {t("v2.users.action.approve")}
          </LinkButton>
          <LinkButton danger disabled={busy} onClick={() => setRejecting(a)} testId={`v2-applications-reject-${a.id}`}>
            {t("v2.users.action.reject")}
          </LinkButton>
        </div>
      ),
    },
  ];

  return (
    <>
      <Card
        title={t("usersPage.applications.title", { count: waitingInAll ?? list?.total ?? 0 })}
        sub={t("usersPage.applications.sub")}
        testId="v2-applications"
      >
        <div className="v2-toolbar">
          <SearchInput
            value={typed}
            onChange={setTyped}
            placeholder={t("usersPage.applications.search")}
            testId="v2-applications-search"
          />
          <Button onClick={reload} testId="v2-applications-refresh">
            <Icon name="refresh" size={14} />
            {t("v2.common.refresh")}
          </Button>
          {selected.size > 0 && (
            <Button
              kind="danger"
              disabled={busy}
              onClick={() => setRejectingSelected(true)}
              testId="v2-applications-reject-selected"
            >
              {t("usersPage.applications.rejectSelected", { count: selected.size })}
            </Button>
          )}
        </div>
        {loaded.state === "failed" && (
          <Alert tone="warn" testId="v2-applications-failed">
            {t("usersPage.applications.loadFailed", { msg: loaded.message })}
          </Alert>
        )}
        {list && !list.registration.open && (
          <Alert tone="info" testId="v2-applications-closed">
            {t("usersPage.applications.closed")}
          </Alert>
        )}
        {list && (list.unclassified_total ?? 0) > 0 && (
          <Alert tone="warn" testId="v2-applications-unclassified">
            {t("usersPage.applications.unclassified", {
              n: list.unclassified_total ?? 0,
              names: (list.unclassified ?? []).join("、"),
            })}
          </Alert>
        )}
        {list && query && loaded.state === "ready" && loaded.q === query && list.total > 0 && (
          // the title counts every application waiting; this, what the search found
          <div className="v2-muted" data-testid="v2-applications-matched">
            {t("usersPage.applications.matched", { count: list.total })}
          </div>
        )}
        {list && (
          <Table
            columns={columns}
            rows={list.items}
            rowKey={(a) => a.id}
            empty={t(query ? "usersPage.applications.noMatch" : "usersPage.applications.empty")}
            testId="v2-applications-table"
          />
        )}
        {list && list.total > PAGE_SIZE && (
          <Pager page={Math.min(page, pages)} pages={pages} total={list.total} onPage={setPage} testId="v2-applications-pager" />
        )}
      </Card>

      <Confirm
        open={rejectingSelected}
        title={t("usersPage.applications.rejectManyTitle")}
        body={t("usersPage.applications.rejectManyBody", { count: selected.size })}
        confirmLabel={t("v2.users.action.reject")}
        danger
        busy={busy}
        onConfirm={() => {
          setRejectingSelected(false);
          void rejectSelected();
        }}
        onClose={() => setRejectingSelected(false)}
      />

      <Confirm
        open={rejecting !== null}
        title={t("usersPage.applications.rejectTitle")}
        body={t("usersPage.applications.rejectBody", { username: rejecting?.username ?? "" })}
        confirmLabel={t("v2.users.action.reject")}
        danger
        busy={busy}
        onConfirm={() => {
          const target = rejecting;
          if (!target) return;
          setRejecting(null);
          void decide(() => api.rejectAccountApplication(target.id), "usersPage.rejected", target.username);
        }}
        onClose={() => setRejecting(null)}
      />

      <Modal
        open={approving !== null}
        title={t("usersPage.approveTitle")}
        onClose={() => setApproving(null)}
        testId="v2-applications-approve"
        footer={
          <>
            <Button onClick={() => setApproving(null)} testId="v2-applications-approve-cancel">
              {t("v2.common.cancel")}
            </Button>
            <Button
              kind="primary"
              disabled={busy}
              testId="v2-applications-approve-ok"
              onClick={() => {
                const target = approving;
                if (!target) return;
                const withDataCreator = dataCreator && dataRole?.state === "off";
                setApproving(null);
                void decide(
                  () =>
                    api.approveAccountApplication(target.id, {
                      groups,
                      workspace_ids: grants,
                      extend_days: clampDays(days),
                      ...(permissions.length > 0
                        ? { permissions: Object.fromEntries(permissions.map((key) => [key, true])) }
                        : {}),
                    }),
                  "usersPage.approved",
                  target.username,
                ).then((account) => {
                  // the role is granted to the account the approval made, by its own principal
                  if (account && withDataCreator) return grantOnApproval(account, toast, t);
                });
              }}
            >
              {t("v2.users.action.approve")}
            </Button>
          </>
        }
      >
        <p className="v2-users-dialog-body">
          {t("usersPage.applications.approveBody", { username: approving?.username ?? "" })}
        </p>
        <Alert tone="warn">{t("usersPage.applications.approveCheck", { contact: approving?.contact_email || "—" })}</Alert>
        <Field label={t("v2.users.col.workspaces")} hint={t("v2.users.approveHint")}>
          <div className="v2-users-chips" data-testid="v2-applications-approve-workspaces">
            {workspaces.map((ws) => {
              const on = grants.includes(ws.id);
              return (
                <GrantChip
                  key={ws.id}
                  on={on}
                  title={ws.name}
                  testId={`v2-applications-approve-ws-${ws.id}`}
                  onClick={() => setGrants((prev) => (on ? prev.filter((id) => id !== ws.id) : [...prev, ws.id]))}
                >
                  {ws.id}
                </GrantChip>
              );
            })}
            {workspaces.length === 0 && <span className="v2-muted">—</span>}
          </div>
        </Field>
        {grants.length === 0 && <Alert tone="warn">{t("v2.users.approveNoGrant")}</Alert>}
        <Field label={t("v2.users.approveDays")} hint={t("v2.users.extendHint", { max: MAX_EXTEND_DAYS })}>
          <input
            type="number"
            min={1}
            max={MAX_EXTEND_DAYS}
            className="v2-input"
            value={days}
            onChange={(e) => setDays(e.target.value)}
            data-testid="v2-applications-approve-days"
          />
        </Field>
        {offeredGroups.length > 0 && (
          <Field label={t("usersPage.applications.groups")} hint={t("usersPage.applications.groupsHint")}>
            <div className="v2-users-chips" data-testid="v2-applications-approve-groups">
              {offeredGroups.map((group) => {
                const on = groups.includes(group);
                return (
                  <GrantChip
                    key={group}
                    on={on}
                    title={group}
                    testId={`v2-applications-approve-group-${group}`}
                    onClick={() => setGroups((prev) => (on ? prev.filter((g) => g !== group) : [...prev, group]))}
                  >
                    <span className="mono">{group}</span>
                  </GrantChip>
                );
              })}
            </div>
          </Field>
        )}
        <Field label={t("v2.users.permTitle")} hint={t("v2.users.approvePermHint")}>
          <div className="v2-users-chips" data-testid="v2-applications-approve-permissions">
            {approvalPermissionChips(policyOn).map((key) => {
              const on = permissions.includes(key);
              return (
                <GrantChip
                  key={key}
                  on={on}
                  title={key}
                  testId={`v2-applications-approve-perm-${key}`}
                  onClick={() => setPermissions((prev) => (on ? prev.filter((k) => k !== key) : [...prev, key]))}
                >
                  {t(`v2.users.perm.${key.replace(".", "_")}`)}
                </GrantChip>
              );
            })}
          </div>
        </Field>
        <DataCreatorApprovalField
          availability={dataRole}
          on={dataCreator}
          onChange={setDataCreator}
          testId="v2-applications-approve-data-role"
        />
      </Modal>
    </>
  );
}
