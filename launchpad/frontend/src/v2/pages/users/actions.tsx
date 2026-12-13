import { useState } from "react";
import { useTranslation } from "react-i18next";

import { type AgentPermission, api, ApiError, type ConsoleUser, errorMessage, type UserPatchBody } from "../../../lib/api";
import { hasFeature, useFeatures } from "../../../lib/capabilities";
import { useWorkspace } from "../../../workspace/workspace-context";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Confirm, Field, Modal } from "../../ui";
import { approvalPermissionChips, clampDays, DEFAULT_GRANT, DEFAULT_VALID_DAYS, MAX_EXTEND_DAYS } from "./common";
import { grantOnApproval, useDataCreator } from "./dataCreator";
import { DataCreatorApprovalField } from "./DataRole";
import { GrantChip } from "./tags";

/** Account actions that change access, so each one asks first. */
export type ConfirmKind = "delete" | "disable" | "reject" | "role";

/**
 * Every account write of the page (list and detail share it): the PATCH/DELETE
 * calls with busy + toast handling, and the dialogs they need — approve with
 * workspace grants, custom extension and confirmations. Credentials belong to the
 * identity provider, so there is no password to reset and no lockout to clear here.
 */
/** Which data domains a delete was refused for (`409 users.sole_data_owner`): the person is
 *  the only owner of each. The data service names them by id; the console keeps no names. */
function soleOwnerOf(err: unknown, t: (key: string, options?: Record<string, unknown>) => string): string {
  if (!(err instanceof ApiError) || err.code !== "users.sole_data_owner") return "";
  const detail = (err.detail ?? {}) as { namespaces?: unknown; total?: unknown };
  const namespaces = Array.isArray(detail.namespaces) ? detail.namespaces.filter((id) => typeof id === "string") : [];
  if (namespaces.length === 0) return "";
  const total = typeof detail.total === "number" ? detail.total : namespaces.length;
  const key = total > namespaces.length ? "usersPage.soleDataOwnerMore" : "usersPage.soleDataOwnerOf";
  return ` ${t(key, { namespaces: namespaces.join(", "), total })}`;
}

export function useUserActions(onChanged: () => void) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { workspaces } = useWorkspace();
  const [busyId, setBusyId] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<{ kind: ConfirmKind; user: ConsoleUser } | null>(null);
  // Whether deleting an account here deletes it at the identity provider too
  // (`/api/users/stats` `deletes_identity`); null until the delete dialog has asked. The
  // dialog says which of the two will happen, and cannot be confirmed before it knows.
  const [deletesIdentity, setDeletesIdentity] = useState<boolean | null>(null);
  // why the last delete was refused: kept in the dialog, a toast is gone in three seconds
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [extendTarget, setExtendTarget] = useState<ConsoleUser | null>(null);
  const [extendDays, setExtendDays] = useState("14");
  const [approveTarget, setApproveTarget] = useState<ConsoleUser | null>(null);
  const [approveGrants, setApproveGrants] = useState<string[]>([]);
  // nothing is ticked when the dialog opens: a new account is a business user
  const [approvePermissions, setApprovePermissions] = useState<AgentPermission[]>([]);
  // how long the account is valid from the approval on: the server's default, editable
  const [approveDays, setApproveDays] = useState(String(DEFAULT_VALID_DAYS));
  // the data service's creator role (`dataCreator.ts`): off when the dialog opens; whether
  // this administrator can grant it is asked when the dialog opens
  const [approveDataCreator, setApproveDataCreator] = useState(false);
  const dataRole = useDataCreator(null, approveTarget !== null).value;
  const policyOn = hasFeature(useFeatures().features, "policy");

  const patch = async (user: ConsoleUser, body: UserPatchBody, successKey: string) => {
    setBusyId(user.id);
    try {
      await api.updateUser(user.id, body);
      toast("success", t(successKey, { username: user.username }));
      onChanged();
      return true;
    } catch (err) {
      toast("error", t("usersPage.actionFailed", { msg: errorMessage(err) }));
      return false;
    } finally {
      setBusyId(null);
    }
  };

  const remove = async (user: ConsoleUser) => {
    setBusyId(user.id);
    setDeleteError(null);
    try {
      const { identity, data_grants_revoked: revoked, memory } = await api.deleteUser(user.id);
      // what became of the account at the identity provider is part of the answer
      const key =
        identity === "deleted"
          ? "usersPage.deletedBoth"
          : identity === "absent"
            ? "usersPage.deletedAbsent"
            : "usersPage.deletedConsoleOnly";
      // and so is what became of the person's grants in the data service, when there were any
      const grants = revoked ? ` ${t("usersPage.deletedDataGrants", { count: revoked })}` : "";
      // and what agents remembered about the person: removed with the account, or — the
      // account is gone all the same — what could not be removed, which is said as an error
      const kept = memory?.failed.length
        ? ` ${t("usersPage.deletedMemoryKept", { detail: memory.failed.join("; ") })}`
        : "";
      const remembered =
        memory && memory.actors > 0 && !kept ? ` ${t("usersPage.deletedMemory", { count: memory.actors })}` : "";
      toast(kept ? "error" : "success", `${t(key, { username: user.username })}${grants}${remembered}${kept}`);
      onChanged();
      return true;
    } catch (err) {
      const message = `${errorMessage(err)}${soleOwnerOf(err, t)}`;
      setDeleteError(message);
      toast("error", t("usersPage.actionFailed", { msg: message }));
      return false;
    } finally {
      setBusyId(null);
    }
  };

  const toggleStatus = (user: ConsoleUser) =>
    user.status === "active"
      ? setConfirm({ kind: "disable", user })
      : void patch(user, { status: "active" }, "usersPage.enabled");

  const openExtend = (user: ConsoleUser) => {
    setExtendDays("14");
    setExtendTarget(user);
  };

  // Approval decides the account's environments too, so it asks instead of
  // granting the hub silently.
  const openApprove = (user: ConsoleUser) => {
    setApproveGrants(user.workspaces.length > 0 ? user.workspaces : [DEFAULT_GRANT]);
    setApprovePermissions([]);
    setApproveDataCreator(false);
    setApproveDays(String(DEFAULT_VALID_DAYS));
    setApproveTarget(user);
    // the server's own default replaces the placeholder unless the administrator typed first
    void api
      .userStats()
      .then((stats) => setApproveDays((shown) => (shown === String(DEFAULT_VALID_DAYS) ? String(stats.valid_days) : shown)))
      .catch(() => undefined);
  };

  const ask = (kind: ConfirmKind, user: ConsoleUser) => {
    setDeleteError(null);
    setConfirm({ kind, user });
    if (kind !== "delete") return;
    setDeletesIdentity(null);
    void api
      .userStats()
      .then((stats) => setDeletesIdentity(stats.deletes_identity === true))
      // not known: the dialog then promises the lesser thing (the console account only)
      .catch(() => setDeletesIdentity(false));
  };

  const runConfirm = async (onDeleted?: () => void) => {
    if (!confirm) return;
    const { kind, user } = confirm;
    let ok = false;
    if (kind === "delete") {
      ok = await remove(user);
      if (ok) onDeleted?.();
    } else if (kind === "disable") {
      ok = await patch(user, { status: "disabled" }, "usersPage.disabled");
    } else if (kind === "reject") {
      ok = await patch(user, { status: "disabled" }, "usersPage.rejected");
    } else {
      ok = await patch(
        user,
        { role: user.role === "admin" ? "member" : "admin" },
        "v2.users.roleUpdated",
      );
    }
    if (ok) setConfirm(null);
  };

  const confirmCopy = (kind: ConfirmKind, user: ConsoleUser) => {
    const username = user.username;
    switch (kind) {
      case "delete":
        return {
          title: t("usersPage.deleteTitle"),
          body:
            deletesIdentity === null
              ? t("usersPage.deleteBodyChecking", { username })
              : t(deletesIdentity ? "usersPage.deleteBody" : "usersPage.deleteBodyConsoleOnly", { username }),
          label: t("v2.users.action.delete"),
          danger: true,
        };
      case "disable":
        return {
          title: t("v2.users.confirm.disableTitle"),
          body: t("v2.users.confirm.disableBody", { username }),
          label: t("v2.users.action.disable"),
          danger: true,
        };
      case "reject":
        return {
          title: t("v2.users.confirm.rejectTitle"),
          body: t("v2.users.confirm.rejectBody", { username }),
          label: t("v2.users.action.reject"),
          danger: true,
        };
      default:
        return user.role === "admin"
          ? {
              title: t("v2.users.confirm.demoteTitle"),
              body: t("v2.users.confirm.demoteBody", { username }),
              label: t("v2.users.action.makeMember"),
              danger: true,
            }
          : {
              title: t("v2.users.confirm.promoteTitle"),
              body: t("v2.users.confirm.promoteBody", { username }),
              label: t("v2.users.action.makeAdmin"),
              danger: false,
            };
    }
  };

  const renderDialogs = (opts: { onDeleted?: () => void } = {}) => {
    const copy = confirm ? confirmCopy(confirm.kind, confirm.user) : null;
    return (
      <>
        <Confirm
          open={copy !== null}
          title={copy?.title ?? ""}
          body={
            <>
              <span data-testid="v2-confirm-body">{copy?.body ?? ""}</span>
              {confirm?.kind === "delete" && deleteError && (
                <Alert tone="error" testId="v2-confirm-error">
                  {deleteError}
                </Alert>
              )}
            </>
          }
          confirmLabel={copy?.label ?? ""}
          danger={copy?.danger}
          busy={busyId !== null || (confirm?.kind === "delete" && deletesIdentity === null)}
          onConfirm={() => void runConfirm(opts.onDeleted)}
          onClose={() => setConfirm(null)}
        />

        <Modal
          open={extendTarget !== null}
          title={t("usersPage.extendTitle")}
          onClose={() => setExtendTarget(null)}
          testId="v2-users-extend"
          footer={
            <>
              <Button onClick={() => setExtendTarget(null)}>{t("v2.common.cancel")}</Button>
              <Button
                kind="primary"
                disabled={busyId !== null}
                testId="v2-users-extend-ok"
                onClick={() => {
                  const target = extendTarget;
                  if (!target) return;
                  setExtendTarget(null);
                  void patch(target, { extend_days: clampDays(extendDays) }, "usersPage.extended");
                }}
              >
                {t("v2.users.action.extend")}
              </Button>
            </>
          }
        >
          <p className="v2-users-dialog-body">
            {t("usersPage.extendBody", { username: extendTarget?.username ?? "" })}
          </p>
          <Field label={t("v2.users.extendDays")} hint={t("v2.users.extendHint", { max: MAX_EXTEND_DAYS })}>
            <input
              className="v2-input"
              type="number"
              min={1}
              max={MAX_EXTEND_DAYS}
              value={extendDays}
              onChange={(e) => setExtendDays(e.target.value)}
              data-testid="v2-users-extend-days"
            />
          </Field>
        </Modal>

        <Modal
          open={approveTarget !== null}
          title={t("usersPage.approveTitle")}
          onClose={() => setApproveTarget(null)}
          testId="v2-users-approve"
          footer={
            <>
              <Button onClick={() => setApproveTarget(null)}>{t("v2.common.cancel")}</Button>
              <Button
                kind="primary"
                disabled={busyId !== null}
                testId="v2-users-approve-ok"
                onClick={() => {
                  const target = approveTarget;
                  if (!target) return;
                  const withDataCreator = approveDataCreator && dataRole?.state === "off";
                  setApproveTarget(null);
                  void patch(
                    target,
                    {
                      status: "active",
                      workspace_ids: approveGrants,
                      // the window starts now and is exactly this long
                      extend_days: clampDays(approveDays),
                      // only what was ticked is sent; everything else stays at its default (off)
                      ...(approvePermissions.length > 0
                        ? { permissions: Object.fromEntries(approvePermissions.map((key) => [key, true])) }
                        : {}),
                    },
                    "usersPage.approved",
                  ).then((approved) => {
                    if (approved && withDataCreator) return grantOnApproval(target, toast, t);
                  });
                }}
              >
                {t("v2.users.action.approve")}
              </Button>
            </>
          }
        >
          <p className="v2-users-dialog-body">
            {t("usersPage.approveBody", { username: approveTarget?.username ?? "" })}
          </p>
          <Field label={t("v2.users.col.workspaces")} hint={t("v2.users.approveHint")}>
            <div className="v2-users-chips" data-testid="v2-users-approve-workspaces">
              {workspaces.map((ws) => {
                const on = approveGrants.includes(ws.id);
                return (
                  <GrantChip
                    key={ws.id}
                    on={on}
                    title={ws.name}
                    testId={`v2-users-approve-ws-${ws.id}`}
                    onClick={() =>
                      setApproveGrants((prev) =>
                        on ? prev.filter((id) => id !== ws.id) : [...prev, ws.id],
                      )
                    }
                  >
                    {ws.id}
                  </GrantChip>
                );
              })}
              {workspaces.length === 0 && <span className="v2-muted">—</span>}
            </div>
          </Field>
          {approveGrants.length === 0 && <Alert tone="warn">{t("v2.users.approveNoGrant")}</Alert>}
          <Field label={t("v2.users.approveDays")} hint={t("v2.users.extendHint", { max: MAX_EXTEND_DAYS })}>
            <input
              type="number"
              min={1}
              max={MAX_EXTEND_DAYS}
              className="v2-input"
              value={approveDays}
              onChange={(e) => setApproveDays(e.target.value)}
              data-testid="v2-users-approve-days"
            />
          </Field>
          <Field label={t("v2.users.permTitle")} hint={t("v2.users.approvePermHint")}>
            <div className="v2-users-chips" data-testid="v2-users-approve-permissions">
              {approvalPermissionChips(policyOn).map((key) => {
                const on = approvePermissions.includes(key);
                return (
                  <GrantChip
                    key={key}
                    on={on}
                    title={key}
                    testId={`v2-users-approve-perm-${key}`}
                    onClick={() =>
                      setApprovePermissions((prev) =>
                        on ? prev.filter((k) => k !== key) : [...prev, key],
                      )
                    }
                  >
                    {t(`v2.users.perm.${key.replace(".", "_")}`)}
                  </GrantChip>
                );
              })}
            </div>
          </Field>
          <DataCreatorApprovalField
            availability={dataRole}
            on={approveDataCreator}
            onChange={setApproveDataCreator}
            testId="v2-users-approve-data-role"
          />
        </Modal>
      </>
    );
  };

  return { busyId, patch, ask, toggleStatus, openExtend, openApprove, renderDialogs };
}
