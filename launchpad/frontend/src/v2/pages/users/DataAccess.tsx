import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { api, type ConsoleUser } from "../../../lib/api";
import { platformRolesPath } from "../../accessPaths";
import { useLoad, useV2Toast } from "../../hooks";
import { Alert, Button, Card, type Column, Confirm, Field, LinkButton, Modal, Select, Spin, Table, Tag } from "../../ui";
import { useDataRoleText } from "../access/roleText";
import "../access/access.css";
import {
  type Domain,
  type DomainRole,
  type DomainRoleChoice,
  grantDomainRole,
  grantPlatformRole,
  type HeldRole,
  type PlatformRoleId,
  readDomainRoleChoices,
  revokeDomainGrant,
  revokePlatformGrant,
  usePersonAccess,
  useViewerStanding,
  type Via,
} from "./dataAccess";
import { failureText } from "./dataCreator";
import { GrantChip } from "./tags";

/** The platform roles this card grants and takes back. The third, `namespace-creator`, is
 *  ticked on the card above (`DataRole.tsx`); here it is listed when a group gives it. */
const TOGGLED: PlatformRoleId[] = ["platform-admin", "platform-viewer"];

type Pending =
  | { kind: "grant-platform"; role: PlatformRoleId }
  | { kind: "revoke-platform"; role: PlatformRoleId; grantId: string }
  | { kind: "revoke-domain"; row: DomainRole; domain: string };

function ViaTag({ via }: { via: Via }) {
  const { t } = useTranslation();
  if (via.kind === "direct") return <Tag tone="gray">{t("v2.access.person.direct")}</Tag>;
  return <Tag tone="blue">{t("v2.access.person.viaGroup", { group: via.group })}</Tag>;
}

/** Where the tables and columns of a grant are set: the data domain's own page. */
function permissionsPage(namespaceId: string): string {
  return `/namespaces/${encodeURIComponent(namespaceId)}/permissions`;
}

/**
 * On an account's page: what the account may reach in the data service — its platform
 * roles and its role on each data domain, whether granted to the account or to a group it
 * is in — and the controls that grant or take a role back. Renders nothing where the
 * deployment has no data pages. An account that is not approved yet is not shown one.
 */
export function DataAccessCard({ user }: { user: ConsoleUser }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const roleText = useDataRoleText();
  // the account's groups at the identity provider: a role granted to one of them is the
  // account's too. Not known (no directory, an outage) = only what is granted to the account
  const membership = useLoad(() => api.userGroups(user.id), ["user-groups", user.id].join(":"));
  const groups = membership.data ? membership.data.groups : membership.loading ? null : [];
  const groupsKnown = membership.data?.known === true;
  const { value, reload } = usePersonAccess(user.email, groups);
  const viewer = useViewerStanding();
  const [pending, setPending] = useState<Pending | null>(null);
  const [granting, setGranting] = useState(false);
  const [busy, setBusy] = useState(false);

  if (value?.state === "absent") return null;
  const title = t("v2.access.person.title");
  const sub = t("v2.access.person.sub");
  if (!value || !viewer) {
    return (
      <Card title={title} sub={sub} testId="v2-users-data-access">
        <Spin />
      </Card>
    );
  }
  if (value.state === "problem") {
    return (
      <Card title={title} sub={sub} testId="v2-users-data-access">
        <Alert tone="info" testId="v2-users-data-access-why">
          {t(`v2.access.person.why.${value.why}`, { msg: value.message ?? "—" })}
        </Alert>
      </Card>
    );
  }

  const run = async (work: () => Promise<void>, done: string) => {
    setBusy(true);
    try {
      await work();
      toast("success", done);
    } catch (err) {
      toast("error", t("usersPage.actionFailed", { msg: failureText(err, t) }));
    } finally {
      setBusy(false);
      setPending(null);
      reload();
    }
  };

  const confirm = () => {
    if (!pending) return;
    const who = { username: user.username };
    if (pending.kind === "grant-platform")
      void run(() => grantPlatformRole(user.email, pending.role), t("v2.access.person.granted", { ...who, role: roleText.name(pending.role) }));
    else if (pending.kind === "revoke-platform")
      void run(() => revokePlatformGrant(pending.grantId), t("v2.access.person.revoked", { ...who, role: roleText.name(pending.role) }));
    else
      void run(
        () => revokeDomainGrant(pending.row.namespaceId, pending.row.grantId),
        t("v2.access.person.revokedIn", { ...who, role: roleText.name(pending.row.role), domain: pending.domain }),
      );
  };

  const platform = Array.isArray(value.platform) ? value.platform : null;
  const domainName = new Map(value.domains.map((domain) => [domain.id, domain.name]));
  const rows = [...value.domainRoles].sort((a, b) =>
    (domainName.get(a.namespaceId) ?? "").localeCompare(domainName.get(b.namespaceId) ?? ""),
  );
  // where this administrator may grant a role: everywhere as a platform administrator of
  // the data service, else in the data domains they own or maintain
  const grantable = value.domains.filter((domain) => viewer.platformAdmin || viewer.grantsIn.has(domain.id));
  const mayChange = (namespaceId: string) => viewer.platformAdmin || viewer.grantsIn.has(namespaceId);

  const columns: Column<DomainRole>[] = [
    {
      key: "domain",
      title: t("v2.access.person.col.domain"),
      className: "v2-users-nowrap",
      render: (row) => domainName.get(row.namespaceId) ?? row.namespaceId,
    },
    {
      key: "role",
      title: t("v2.access.person.col.role"),
      render: (row) => (
        <span className="v2-row">
          {roleText.name(row.role)}
          {row.narrowed && (
            <Tag tone="orange" title={t("v2.access.person.narrowedHint")}>
              {t("v2.access.person.narrowed")}
            </Tag>
          )}
        </span>
      ),
    },
    { key: "via", title: t("v2.access.person.col.via"), className: "v2-users-nowrap", render: (row) => <ViaTag via={row.via} /> },
    {
      key: "allows",
      title: t("v2.access.person.col.allows"),
      className: "v2-access-allows",
      render: (row) => roleText.allows(row.role) ?? "—",
    },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (row) => (
        <div className="v2-actions">
          <Link className="v2-link" to={permissionsPage(row.namespaceId)} data-testid={`v2-users-data-domain-open-${row.grantId}`}>
            {t("v2.access.person.openPermissions")}
          </Link>
          {row.via.kind === "direct" && (
            <LinkButton
              danger
              disabled={busy || !mayChange(row.namespaceId)}
              title={mayChange(row.namespaceId) ? undefined : t("v2.access.person.notYoursToChange")}
              onClick={() => setPending({ kind: "revoke-domain", row, domain: domainName.get(row.namespaceId) ?? row.namespaceId })}
              testId={`v2-users-data-domain-take-${row.grantId}`}
            >
              {t("v2.access.person.revoke")}
            </LinkButton>
          )}
        </div>
      ),
    },
  ];

  return (
    <Card title={title} sub={sub} testId="v2-users-data-access">
      {groupsKnown ? (
        <p className="v2-access-note" data-testid="v2-users-data-groups" style={{ marginTop: 0 }}>
          {groups && groups.length > 0
            ? t("v2.access.person.groups", { groups: groups.join(t("v2.access.listSeparator")) })
            : t("v2.access.person.noGroups")}
        </p>
      ) : (
        <Alert tone="info" testId="v2-users-data-groups-unknown">
          {t("v2.access.person.groupsUnknown")}
        </Alert>
      )}

      <h3 className="v2-access-sub">
        {t("v2.access.person.platformTitle")}
        <span className="end">
          <Link className="v2-link" to={platformRolesPath(true)} data-testid="v2-users-data-platform-all">
            {t("v2.access.person.platformAll")}
          </Link>
        </span>
      </h3>
      {platform === null ? (
        <p className="v2-access-note" data-testid="v2-users-data-platform-unread">
          {t("v2.access.person.platformUnread")}
        </p>
      ) : (
        <>
          <ul className="v2-access-rows" data-testid="v2-users-data-platform">
            {TOGGLED.map((role) => (
              <PlatformRow
                key={role}
                role={role}
                held={platform.filter((grant) => grant.role === role)}
                mayChange={viewer.platformAdmin}
                busy={busy}
                onAsk={setPending}
              />
            ))}
            {platform
              .filter((grant) => !TOGGLED.includes(grant.role as PlatformRoleId) && grant.via.kind === "group")
              .map((grant) => (
                <li key={grant.grantId} data-testid={`v2-users-data-platform-${grant.role}`}>
                  <span className="name">
                    {roleText.name(grant.role)}
                    <ViaTag via={grant.via} />
                  </span>
                  <span className="what">{roleText.allows(grant.role) ?? "—"}</span>
                </li>
              ))}
          </ul>
          {!viewer.platformAdmin && (
            <p className="v2-access-note" data-testid="v2-users-data-platform-readonly">
              {t("v2.access.person.platformReadOnly")}
            </p>
          )}
        </>
      )}

      <h3 className="v2-access-sub">
        {t("v2.access.person.domainsTitle")}
        <span className="end">
          <Button
            size="sm"
            disabled={busy || grantable.length === 0}
            title={grantable.length === 0 ? t("v2.access.person.nowhereToGrant") : undefined}
            onClick={() => setGranting(true)}
            testId="v2-users-data-domain-grant"
          >
            {t("v2.access.person.grantInDomain")}
          </Button>
        </span>
      </h3>
      {value.domainsRefused ? (
        <p className="v2-access-note" data-testid="v2-users-data-domains-refused">
          {t("v2.access.person.domainsRefused")}
        </p>
      ) : (
        <>
          <Table
            columns={columns}
            rows={rows}
            rowKey={(row) => row.grantId}
            empty={t("v2.access.person.noDomainRoles", { count: value.domains.length })}
            testId="v2-users-data-domains"
          />
          {!viewer.readsAll && (
            <p className="v2-access-note" data-testid="v2-users-data-domains-partial">
              {t("v2.access.person.domainsPartial", { count: value.domains.length })}
            </p>
          )}
          {value.unread.length > 0 && (
            <p className="v2-access-note" data-testid="v2-users-data-domains-unread">
              {t("v2.access.person.domainsUnread", { domains: value.unread.map((domain) => domain.name).join(t("v2.access.listSeparator")) })}
            </p>
          )}
          {value.more && <p className="v2-access-note">{t("v2.access.person.domainsMore", { count: value.domains.length })}</p>}
        </>
      )}
      <p className="v2-access-note">{t("v2.access.person.narrowIsElsewhere")}</p>

      <Confirm
        open={pending !== null}
        title={pending ? t(`v2.access.person.confirm.${pending.kind}.title`) : ""}
        body={
          pending && (
            <p className="v2-users-dialog-body">
              {pending.kind === "revoke-domain"
                ? t(pending.row.narrowed ? "v2.access.person.confirm.revoke-domain.bodyNarrowed" : "v2.access.person.confirm.revoke-domain.body", {
                    username: user.username,
                    role: roleText.name(pending.row.role),
                    domain: pending.domain,
                  })
                : t(`v2.access.person.confirm.${pending.kind}.body`, {
                    username: user.username,
                    role: roleText.name(pending.role),
                    allows: roleText.allows(pending.role) ?? "",
                  })}
            </p>
          )
        }
        confirmLabel={pending ? t(`v2.access.person.confirm.${pending.kind}.ok`) : ""}
        danger={pending !== null && pending.kind !== "grant-platform"}
        busy={busy}
        onConfirm={confirm}
        onClose={() => setPending(null)}
      />

      {granting && (
        <GrantDomainRole
          user={user}
          domains={grantable}
          onClose={() => setGranting(false)}
          onGranted={() => {
            setGranting(false);
            reload();
          }}
        />
      )}
    </Card>
  );
}

/** One platform role: whether the account holds it (and through what), to grant or take back. */
function PlatformRow({
  role,
  held,
  mayChange,
  busy,
  onAsk,
}: {
  role: PlatformRoleId;
  held: HeldRole[];
  mayChange: boolean;
  busy: boolean;
  onAsk: (pending: Pending) => void;
}) {
  const { t } = useTranslation();
  const roleText = useDataRoleText();
  const direct = held.find((grant) => grant.via.kind === "direct");
  const throughGroups = held.filter((grant) => grant.via.kind === "group");
  // a role a group gives is not taken back from one member: the chip then only shows it
  const onlyByGroup = !direct && throughGroups.length > 0;
  return (
    <li data-testid={`v2-users-data-platform-${role}`}>
      <span className="name">
        <GrantChip
          on={held.length > 0}
          disabled={busy || !mayChange || onlyByGroup}
          title={onlyByGroup ? t("v2.access.person.groupGives") : role}
          testId={`v2-users-data-platform-toggle-${role}`}
          onClick={() => onAsk(direct ? { kind: "revoke-platform", role, grantId: direct.grantId } : { kind: "grant-platform", role })}
        >
          {roleText.name(role)}
        </GrantChip>
        {throughGroups.map((grant) => (
          <ViaTag key={grant.grantId} via={grant.via} />
        ))}
      </span>
      <span className="what">{roleText.allows(role)}</span>
    </li>
  );
}

/** Grant the account a role on one data domain: the role only, nothing narrowed. */
function GrantDomainRole({
  user,
  domains,
  onClose,
  onGranted,
}: {
  user: ConsoleUser;
  domains: Domain[];
  onClose: () => void;
  onGranted: () => void;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const roleText = useDataRoleText();
  const [domain, setDomain] = useState(domains.length === 1 ? domains[0].id : "");
  const [choices, setChoices] = useState<DomainRoleChoice[] | null>(null);
  const [role, setRole] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // the roles of the chosen data domain, as the data service lists them
  useEffect(() => {
    setChoices(null);
    setRole("");
    setError(null);
    if (!domain) return;
    let live = true;
    readDomainRoleChoices(domain).then(
      (roles) => {
        if (live) setChoices(roles);
      },
      (err: unknown) => {
        if (live) setError(failureText(err, t));
      },
    );
    return () => {
      live = false;
    };
  }, [domain, t]);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await grantDomainRole(domain, user.email, role);
      const name = domains.find((item) => item.id === domain)?.name ?? domain;
      toast("success", t("v2.access.person.grantedIn", { username: user.username, role: roleText.name(role), domain: name }));
      onGranted();
    } catch (err) {
      setError(failureText(err, t));
    } finally {
      setBusy(false);
    }
  };

  const allows = role ? roleText.allows(role) : undefined;
  return (
    <Modal
      open
      title={t("v2.access.person.grantDialog.title", { username: user.username })}
      onClose={onClose}
      testId="v2-users-data-domain-dialog"
      footer={
        <>
          <Button onClick={onClose} testId="v2-users-data-domain-cancel">
            {t("v2.common.cancel")}
          </Button>
          <Button kind="primary" disabled={busy || !domain || !role} onClick={() => void submit()} testId="v2-users-data-domain-submit">
            {t("v2.access.person.grantDialog.ok")}
          </Button>
        </>
      }
    >
      {error && <Alert tone="error">{error}</Alert>}
      <Field label={t("v2.access.person.col.domain")} required full>
        <Select
          value={domain}
          options={domains.map((item) => ({ value: item.id, label: item.name }))}
          placeholder={t("v2.access.person.grantDialog.pickDomain")}
          onChange={setDomain}
          ariaLabel={t("v2.access.person.col.domain")}
          testId="v2-users-data-domain-pick"
        />
      </Field>
      <Field label={t("v2.access.person.col.role")} required full hint={allows}>
        <Select
          value={role}
          options={(choices ?? []).map((choice) => ({ value: choice.id, label: roleText.name(choice.id, choice.name) }))}
          placeholder={t("v2.access.person.grantDialog.pickRole")}
          disabled={!domain || choices === null}
          onChange={setRole}
          ariaLabel={t("v2.access.person.col.role")}
          testId="v2-users-data-role-pick"
        />
      </Field>
      <p className="v2-access-note">
        {t("v2.access.person.grantDialog.note")}{" "}
        {domain && (
          <Link className="v2-link" to={permissionsPage(domain)} data-testid="v2-users-data-domain-dialog-open">
            {t("v2.access.person.openPermissions")}
          </Link>
        )}
      </p>
    </Modal>
  );
}
