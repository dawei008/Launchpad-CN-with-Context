// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Namespace permissions page — manage role grants for a single namespace.
 *
 * Route: /namespaces/:namespaceId/permissions
 *
 * Tabs: Members (grant and revoke) and Roles.
 */
import React, { useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCollection } from "@cloudscape-design/collection-hooks";
import Alert from "@cloudscape-design/components/alert";
import Badge, { type BadgeProps } from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import type { SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import TextFilter from "@cloudscape-design/components/text-filter";
import type { TableProps } from "@cloudscape-design/components/table";
import { useGetNamespace } from "@api-hooks/use-get-namespace";
import { useListNamespaceRoles } from "@api-hooks/use-list-namespace-roles";
import { useListNamespaceGrants } from "@api-hooks/use-list-namespace-grants";
import { useCreateGrant } from "@api-hooks/use-create-grant";
import { useGrantByLogin } from "@api-hooks/use-grant-by-login";
import { useDeleteGrant } from "@api-hooks/use-delete-grant";
import type { GrantSummary } from "@api-hooks/use-list-namespace-grants";
import type { RoleSummary } from "@coa/control-plane-client";
import { PrincipalType } from "@coa/control-plane-client";
import { TokenInput } from "@components/TokenInput";
import {
  ColumnDenylistEditor,
  type ColumnDenylistRow,
} from "@components/ColumnDenylistEditor";
import { columnDenylistRowsToMap } from "@utils/grant-overrides";
import { granteeLabel } from "@utils/person";
import { localizePrincipalType } from "@utils/principal-type";
import {
  grantRoleName,
  localizeRoleDescription,
  localizeRoleName,
} from "@utils/role-text";
import { matchesFilteringText } from "@utils/collection-filter";
import { useDataPermission } from "@api-hooks/use-data-permission";
import {
  useRegisteredViews,
  type RegisteredView,
} from "@api-hooks/use-registered-views";
import {
  useConsoleAccounts,
  type ConsoleAccounts,
} from "@api-hooks/use-console-accounts";
import { GrantModalFrame, RevokeGrantsModal } from "@components/MemberGrants";
import {
  grantedColumns,
  groupPrincipal,
  matchCount,
  namespacePerson,
  noSuchLogin,
  personField,
  selectGrantLabel,
  useNextPageAtEnd,
  useRoleNameMap,
  useRoleOptions,
  type PersonGrant,
} from "@components/MemberGrants/grants";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";

type Translate = ReturnType<typeof useAppI18n>["t"];

/** Muted "state" label used when a restriction is absent (e.g. "All", "None"). */
function unrestrictedLabel(label: string): React.ReactNode {
  return (
    <Box variant="small" color="text-status-inactive">
      {label}
    </Box>
  );
}

/** Renders a list of values as wrapping Cloudscape badges. */
function renderBadgeList(
  values: string[] | undefined,
  color: BadgeProps["color"],
  emptyLabel: string,
  noneLabel: string,
): React.ReactNode {
  // Absent = unrestricted. An explicitly EMPTY list is a deny-all restriction
  // (enforced by the SQL firewall) and must not render as the unrestricted
  // label — "All" for a grant that permits nothing would be actively wrong.
  if (!values) return unrestrictedLabel(emptyLabel);
  if (!values.length) return <Badge color="red">{noneLabel}</Badge>;
  return (
    <SpaceBetween direction="horizontal" size="xxs">
      {values.map((v) => (
        <Badge key={v} color={color}>
          {v}
        </Badge>
      ))}
    </SpaceBetween>
  );
}

/**
 * Renders the per-table column denylist as grouped rows of red chips.
 *
 * An entry without a column is shown too, as one that denies nothing: it is
 * what opens a view to the principal, and it makes the grant a restricted one.
 */
function renderDeniedColumns(
  map: Record<string, string[]> | undefined,
  noneLabel: string,
  noColumnLabel: string,
): React.ReactNode {
  const entries = map ? Object.entries(map) : [];
  if (!entries.length) return unrestrictedLabel(noneLabel);
  return (
    <SpaceBetween size="xxs">
      {entries.map(([table, cols]) => (
        <SpaceBetween key={table} direction="horizontal" size="xxs">
          <Box variant="awsui-key-label">{table}</Box>
          {cols.length
            ? cols.map((c) => (
                <Badge key={`${table}.${c}`} color="red">
                  {c}
                </Badge>
              ))
            : unrestrictedLabel(noColumnLabel)}
        </SpaceBetween>
      ))}
    </SpaceBetween>
  );
}

export const NamespacePermissions: React.FC = () => {
  const navigate = useNavigate();
  const { namespaceId = "" } = useParams<{ namespaceId: string }>();
  const { data: nsData } = useGetNamespace(namespaceId);
  const { t } = useAppI18n();
  const ns = nsData?.namespace;
  const title = ns?.displayName ?? ns?.name ?? namespaceId;

  useBreadcrumbTrail([
    { text: title, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Permissions") },
  ]);

  return (
    <SpaceBetween size="m">
      <Header
        variant="h1"
        actions={
          <Button onClick={() => navigate(`/namespaces/${namespaceId}`)}>
            {t("Back to namespace")}
          </Button>
        }
      >
        {t("{name} — Permissions", { name: title })}
      </Header>
      <PermissionsTabs namespaceId={namespaceId} />
    </SpaceBetween>
  );
};

const PermissionsTabs: React.FC<{ namespaceId: string }> = ({
  namespaceId,
}) => {
  const { locale, t } = useAppI18n();
  const mayGrant = useDataPermission("grantPermissions", namespaceId);
  // A person is granted to by login name where the console's accounts can be read.
  const accounts = useConsoleAccounts({ enabled: !mayGrant.withheld });
  const {
    data: rolesData,
    isLoading: rolesLoading,
    error: rolesError,
  } = useListNamespaceRoles(namespaceId);
  const {
    data: grantsData,
    isLoading: grantsLoading,
    error: grantsError,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    refetch: refetchGrants,
    isFetching: isFetchingGrants,
  } = useListNamespaceGrants(namespaceId);
  const deleteGrant = useDeleteGrant();

  const [grantModalVisible, setGrantModalVisible] = useState(false);
  const [confirmRevokeVisible, setConfirmRevokeVisible] = useState(false);
  const [selected, setSelected] = useState<GrantSummary[]>([]);

  const roles: RoleSummary[] = useMemo(
    () => rolesData?.roles ?? [],
    [rolesData],
  );
  const grants: GrantSummary[] = useMemo(
    () => grantsData?.pages.flatMap((p) => p.grants ?? []) ?? [],
    [grantsData],
  );

  const roleNameMap = useRoleNameMap(roles);

  const memberColumns = useMemo(
    () => makeMemberColumns(roleNameMap, locale, t),
    [locale, roleNameMap, t],
  );

  const {
    items: memberItems,
    collectionProps,
    filterProps,
    filteredItemsCount,
    paginationProps,
  } = useCollection(grants, {
    filtering: {
      // Also match the principal type as shown (e.g. ユーザー in Japanese),
      // not only the raw API value.
      filteringFunction: (g, filteringText) =>
        matchesFilteringText(g, filteringText, [
          localizePrincipalType(g.principalType, t),
        ]),
      empty: grantsError ? (
        <StatusIndicator type="error">
          {t("Failed to load members: {message}", {
            message: grantsError.message,
          })}
        </StatusIndicator>
      ) : (
        <Box textAlign="center" color="text-body-secondary">
          {t("No members in this namespace.")}
        </Box>
      ),
      noMatch: (
        <Box textAlign="center" color="text-body-secondary">
          {t("No members match the filter.")}
        </Box>
      ),
    },
    pagination: { pageSize: 10 },
    selection: {},
  });

  useNextPageAtEnd(paginationProps, {
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  });

  const roleColumns: TableProps.ColumnDefinition<RoleSummary>[] = [
    {
      id: "name",
      header: t("Role"),
      isRowHeader: true,
      cell: (r) => localizeRoleName(r.roleId, r.name, t),
    },
    { id: "scope", header: t("Scope"), cell: (r) => r.scope ?? "—" },
    {
      id: "description",
      header: t("Description"),
      cell: (r) => localizeRoleDescription(r.roleId, r.description, t) ?? "—",
    },
    {
      id: "builtIn",
      header: t("Built-in"),
      cell: (r) => (
        <StatusIndicator type={r.isBuiltIn ? "info" : "success"}>
          {r.isBuiltIn ? t("Yes") : t("No")}
        </StatusIndicator>
      ),
    },
  ];

  return (
    <>
      <Tabs
        tabs={[
          {
            id: "members",
            label: t("Members ({count})", { count: grants.length }),
            content: (
              <Table<GrantSummary>
                {...collectionProps}
                items={memberItems}
                trackBy="grantId"
                loading={grantsLoading}
                loadingText={t("Loading members…")}
                selectionType={mayGrant.withheld ? undefined : "multi"}
                selectedItems={selected}
                onSelectionChange={({ detail }) =>
                  setSelected(detail.selectedItems as GrantSummary[])
                }
                columnDefinitions={memberColumns}
                variant="container"
                ariaLabels={{
                  tableLabel: t("Namespace members"),
                  selectionGroupLabel: t("Member selection"),
                  allItemsSelectionLabel: ({ selectedItems }) =>
                    t("{count} members selected", {
                      count: selectedItems.length,
                    }),
                  itemSelectionLabel: (_s, g) => selectGrantLabel(g, t),
                }}
                header={
                  <Header
                    variant="h2"
                    counter={`(${grants.length})`}
                    actions={
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button
                          iconName="refresh"
                          loading={isFetchingGrants}
                          onClick={() => refetchGrants()}
                        >
                          {t("Refresh")}
                        </Button>
                        {!mayGrant.withheld && (
                          <Button
                            disabled={selected.length === 0}
                            loading={deleteGrant.isPending}
                            onClick={() => setConfirmRevokeVisible(true)}
                          >
                            {t("Revoke")}
                          </Button>
                        )}
                        {!mayGrant.withheld && (
                          <Button
                            variant="primary"
                            onClick={() => setGrantModalVisible(true)}
                            data-testid="namespace-grant-access"
                          >
                            {t("Grant access")}
                          </Button>
                        )}
                      </SpaceBetween>
                    }
                  >
                    {t("Users with access to this namespace")}
                  </Header>
                }
                filter={
                  <TextFilter
                    {...filterProps}
                    filteringAriaLabel={t("Filter members")}
                    filteringPlaceholder={t("Find members")}
                    countText={matchCount(filteredItemsCount ?? 0, t)}
                  />
                }
                pagination={
                  <Pagination {...paginationProps} openEnd={hasNextPage} />
                }
              />
            ),
          },
          {
            id: "roles",
            label: t("Roles ({count})", { count: roles.length }),
            content: (
              <Table<RoleSummary>
                variant="container"
                items={roles}
                trackBy="roleId"
                loading={rolesLoading}
                loadingText={t("Loading roles…")}
                columnDefinitions={roleColumns}
                header={
                  <Header variant="h2" counter={`(${roles.length})`}>
                    {t("Namespace roles")}
                  </Header>
                }
                empty={
                  rolesError ? (
                    <StatusIndicator type="error">
                      {t("Failed to load roles: {message}", {
                        message: rolesError.message,
                      })}
                    </StatusIndicator>
                  ) : (
                    <Box textAlign="center" color="text-body-secondary">
                      {t("No roles defined for this namespace.")}
                    </Box>
                  )
                }
              />
            ),
          },
        ]}
      />

      <CreateGrantModal
        namespaceId={namespaceId}
        accounts={accounts}
        roles={roles}
        rolesError={rolesError}
        visible={grantModalVisible}
        onDismiss={() => setGrantModalVisible(false)}
      />

      <RevokeGrantsModal
        visible={confirmRevokeVisible}
        grants={selected}
        question={t(
          selected.length === 1
            ? "Are you sure you want to revoke access for {count} principal?"
            : "Are you sure you want to revoke access for {count} principals?",
          { count: selected.length },
        )}
        roleNameMap={roleNameMap}
        revoke={(g) =>
          deleteGrant.mutateAsync({ namespaceId, grantId: g.grantId })
        }
        pending={deleteGrant.isPending}
        onDismiss={() => setConfirmRevokeVisible(false)}
        onRevoked={() => {
          setSelected([]);
          setConfirmRevokeVisible(false);
        }}
      />
    </>
  );
};

function makeMemberColumns(
  roleNameMap: Map<string, string>,
  locale: string,
  t: Translate,
): TableProps.ColumnDefinition<GrantSummary>[] {
  return [
    {
      id: "principalId",
      header: t("Principal"),
      cell: (g) => granteeLabel(g),
      isRowHeader: true,
    },
    {
      id: "principalType",
      header: t("Type"),
      cell: (g) => localizePrincipalType(g.principalType, t),
    },
    {
      id: "role",
      header: t("Role"),
      cell: (g) => grantRoleName(g.role, roleNameMap, t),
    },
    ...grantedColumns<GrantSummary>(locale, t),
    {
      id: "allowedTables",
      header: t("Allowed tables"),
      cell: (g) =>
        renderBadgeList(g.tableAllowlist, "blue", t("All"), t("None")),
    },
    {
      id: "allowedMetrics",
      header: t("Allowed metrics"),
      cell: (g) =>
        renderBadgeList(g.allowedMetrics, "blue", t("All"), t("None")),
    },
    {
      id: "deniedColumns",
      header: t("Denied columns"),
      cell: (g) =>
        renderDeniedColumns(g.columnDenylist, t("None"), t("no column denied")),
    },
  ];
}

/**
 * The columns the denylist being written denies on `view`, or `null` when no
 * entry names the view (it then stays closed to the principal).
 *
 * As the data service reads it: an entry opens a view only when it is the
 * view's registered name, `schema.view`, character for character, with or
 * without a catalog in front. A bare name, another case, quotes or another
 * schema name another relation and open nothing. (Whether a catalog in front
 * is the catalog of this view's source is the service's to decide.)
 */
function deniedOnView(
  denylist: Record<string, string[]>,
  view: RegisteredView,
): string[] | null {
  let denied: string[] | null = null;
  for (const [key, columns] of Object.entries(denylist)) {
    if (key === view.entry || key.endsWith(`.${view.entry}`))
      denied = [...(denied ?? []), ...columns];
  }
  return denied && Array.from(new Set(denied));
}

interface RegisteredViewsNoticeProps {
  namespaceId: string;
  denylist: Record<string, string[]>;
  onAddEntry: (view: RegisteredView) => void;
}

/**
 * The registered views of the data domain, beside a column denylist that is
 * being written: which are closed to the principal, which the denylist opens.
 *
 * The scan records that a relation is a view, not which tables it reads. So
 * every registered view is listed, not only those over a restricted table, and
 * the text says that each may return a denied column under another name.
 */
const RegisteredViewsNotice: React.FC<RegisteredViewsNoticeProps> = ({
  namespaceId,
  denylist,
  onAddEntry,
}) => {
  const { t } = useAppI18n();
  const { data, isLoading, isError } = useRegisteredViews(namespaceId, true);
  const title = t("Views registered in this data domain");
  // One row per entry: an entry names a view by schema and name, in whichever
  // source holds it, so a view two sources hold under one name is one row
  // that names both sources.
  const views = useMemo(() => {
    const byEntry = new Map<string, RegisteredView & { sources: string[] }>();
    for (const view of data?.views ?? []) {
      const key = view.entry.toLowerCase();
      const row = byEntry.get(key);
      if (row) row.sources.push(view.sourceName);
      else byEntry.set(key, { ...view, sources: [view.sourceName] });
    }
    return [...byEntry.values()];
  }, [data]);

  let body: React.ReactNode;
  if (isError) {
    body = t(
      "The registered views could not be listed. Every registered view stays closed to this principal unless you add an entry for it by name.",
    );
  } else if (isLoading || !data) {
    body = (
      <StatusIndicator type="loading">
        {t("Loading the registered views")}
      </StatusIndicator>
    );
  } else {
    body = (
      <SpaceBetween size="xs">
        {views.length ? (
          <Box>
            {t(
              "The principal cannot read any of these views until the column denylist has an entry for it. The scan does not record which tables a view reads, so treat every view as one that may return the columns you deny under other names. Before you open a view, check its definition in the database and deny, by the view's own column names, the columns that carry restricted data.",
            )}
          </Box>
        ) : (
          <Box>{t("No view is registered in this data domain.")}</Box>
        )}
        {!data.complete && (
          <Box>
            {t(
              "Some tables could not be read, so views may be missing from this list. A view that is not listed stays closed all the same.",
            )}
          </Box>
        )}
        {views.map((view) => {
          const denied = deniedOnView(denylist, view);
          return (
            <SpaceBetween
              key={view.entry.toLowerCase()}
              direction="horizontal"
              size="xs"
              alignItems="center"
            >
              <Box variant="code">{view.entry}</Box>
              <Box variant="small" color="text-body-secondary">
                {view.sources.join(" · ")}
              </Box>
              {denied === null ? (
                <StatusIndicator type="stopped">
                  {t("Closed to this principal")}
                </StatusIndicator>
              ) : denied.length ? (
                <StatusIndicator type="success">
                  {t("Open, denied columns: {count}", {
                    count: denied.length,
                  })}
                </StatusIndicator>
              ) : (
                <StatusIndicator type="warning">
                  {t("Open, no column denied")}
                </StatusIndicator>
              )}
              {denied === null && (
                <Button
                  variant="inline-link"
                  ariaLabel={t("Add an entry for {view}", {
                    view: view.entry,
                  })}
                  onClick={() => onAddEntry(view)}
                >
                  {t("Add entry")}
                </Button>
              )}
            </SpaceBetween>
          );
        })}
      </SpaceBetween>
    );
  }

  return (
    <section aria-label={title}>
      <Alert type={isError || views.length ? "warning" : "info"} header={title}>
        {body}
      </Alert>
    </section>
  );
};

interface CreateGrantModalProps {
  namespaceId: string;
  accounts: ConsoleAccounts;
  roles: RoleSummary[];
  rolesError?: Error | null;
  visible: boolean;
  onDismiss: () => void;
}

const CreateGrantModal: React.FC<CreateGrantModalProps> = ({
  namespaceId,
  accounts,
  roles,
  rolesError,
  visible,
  onDismiss,
}) => {
  const { t } = useAppI18n();
  const [principalType, setPrincipalType] = useState<PrincipalType>(
    PrincipalType.USER,
  );
  const [principalId, setPrincipalId] = useState("");
  const [selectedRole, setSelectedRole] = useState<SelectProps.Option | null>(
    null,
  );
  const [tableAllowlist, setTableAllowlist] = useState<string[]>([]);
  const [columnDenylistRows, setColumnDenylistRows] = useState<
    ColumnDenylistRow[]
  >([]);
  const [allowedMetrics, setAllowedMetrics] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const createGrant = useCreateGrant();
  const grantByLogin = useGrantByLogin();

  const roleOptions = useRoleOptions(roles);

  React.useEffect(() => {
    if (visible) {
      setPrincipalType(PrincipalType.USER);
      setPrincipalId("");
      setSelectedRole(null);
      setTableAllowlist([]);
      setColumnDenylistRows([]);
      setAllowedMetrics([]);
      setError(null);
    }
  }, [visible]);

  /** The principal (or the login name) to grant to, or the reason there is none. */
  const resolvePrincipal = (): PersonGrant => {
    if (principalType === PrincipalType.USER)
      return namespacePerson(principalId, accounts, t);
    const group = groupPrincipal(principalId);
    if (!principalId.trim()) return { problem: t("Principal ID is required") };
    return group
      ? { principal: group }
      : {
          problem: t(
            "Group name may only contain letters, numbers, hyphens, underscores, and dots",
          ),
        };
  };

  const handleSubmit = () => {
    if (!principalId || !selectedRole) return;
    const who = resolvePrincipal();
    if ("problem" in who) {
      setError(who.problem);
      return;
    }
    setError(null);
    const denylist = columnDenylistRowsToMap(columnDenylistRows);
    if ("login" in who) {
      grantByLogin.mutate(
        {
          namespaceId,
          body: {
            login: who.login,
            role: selectedRole.value!,
            ...(tableAllowlist.length ? { table_allowlist: tableAllowlist } : {}),
            ...(Object.keys(denylist).length ? { column_denylist: denylist } : {}),
            ...(allowedMetrics.length ? { allowed_metrics: allowedMetrics } : {}),
          },
        },
        {
          onSuccess: () => onDismiss(),
          onError: (e) => setError(loginGrantFailure(e, who.login, t)),
        },
      );
      return;
    }
    createGrant.mutate(
      {
        namespaceId,
        body: {
          principalType,
          principalId: who.principal,
          role: selectedRole.value!,
          ...(tableAllowlist.length ? { tableAllowlist } : {}),
          ...(Object.keys(denylist).length ? { columnDenylist: denylist } : {}),
          ...(allowedMetrics.length ? { allowedMetrics } : {}),
        },
      },
      {
        onSuccess: () => onDismiss(),
        onError: (e) => setError(e.message ?? t("Failed to create grant")),
      },
    );
  };

  return (
    <GrantModalFrame
      visible={visible}
      header={t("Grant access")}
      error={error}
      principalType={principalType}
      onPrincipalTypeChange={setPrincipalType}
      canSubmit={!!principalId && !!selectedRole}
      submitting={createGrant.isPending || grantByLogin.isPending}
      onSubmit={handleSubmit}
      onDismiss={onDismiss}
    >
      <FormField
        {...(principalType === PrincipalType.USER
          ? personField(accounts, t, { byLogin: true })
          : { label: t("Group name") })}
      >
        <Input
          value={principalId}
          onChange={({ detail }) => setPrincipalId(detail.value)}
          placeholder={
            principalType === PrincipalType.USER
              ? "zhang-san"
              : "engineering-team"
          }
        />
      </FormField>
      <FormField
        label={t("Role")}
        errorText={rolesError ? t("Failed to load roles") : undefined}
      >
        <Select
          selectedOption={selectedRole}
          onChange={({ detail }) => setSelectedRole(detail.selectedOption)}
          options={roleOptions}
          placeholder={t("Select a role")}
          empty={t("No roles available")}
        />
      </FormField>
      <FormField
        label={t("Table allowlist")}
        description={t(
          "Optional. Tables the principal may query. Add one per chip; blank means no table restriction.",
        )}
      >
        <TokenInput
          value={tableAllowlist}
          onChange={setTableAllowlist}
          placeholder="orders"
          ariaLabel={t("Table allowlist")}
        />
      </FormField>
      <FormField
        label={t("Column denylist")}
        description={t(
          "Optional. Per table, the columns the principal may not read. Any entry makes the principal a restricted reader: only tables that were scanned and approved, and a view only when it has an entry of its own here. To open a view without denying a column, add it from the list of views below and leave its columns empty.",
        )}
      >
        <SpaceBetween size="s">
          <ColumnDenylistEditor
            value={columnDenylistRows}
            onChange={setColumnDenylistRows}
          />
          {/* Asked for only once a denylist is being written: a principal
                without one reads views like any table. */}
          {columnDenylistRows.length > 0 && (
            <RegisteredViewsNotice
              namespaceId={namespaceId}
              denylist={columnDenylistRowsToMap(columnDenylistRows)}
              onAddEntry={(view) =>
                setColumnDenylistRows((rows) => [
                  ...rows,
                  { table: view.entry, columns: [] },
                ])
              }
            />
          )}
        </SpaceBetween>
      </FormField>
      <FormField
        label={t("Allowed metrics")}
        description={t(
          "Optional. Metrics the principal may read. Add one per chip.",
        )}
      >
        <TokenInput
          value={allowedMetrics}
          onChange={setAllowedMetrics}
          placeholder="revenue"
          ariaLabel={t("Allowed metrics")}
        />
      </FormField>
    </GrantModalFrame>
  );
};

/** What the form says when a grant by login name was not made. */
function loginGrantFailure(
  error: { code?: string; message?: string },
  login: string,
  t: AppTranslate,
): string {
  switch (error.code) {
    case "data_grants.login_unknown":
      return noSuchLogin(login, t);
    case "data_grants.rate_limited":
      return t("Too many grants by login name in a short time. Try again in a few minutes.");
    case "data_grants.unavailable":
      return t("The data service cannot be reached right now. Try again in a moment.");
    case "data_grants.sign_in_again":
      return t("Sign in to the console again, then grant once more.");
    default:
      return error.message || t("Failed to create grant");
  }
}
