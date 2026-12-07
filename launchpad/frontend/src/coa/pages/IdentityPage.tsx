// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Identity page — platform-level access administration.
 *
 * Shown inside the console's Users page and "My access" (coa-shell/embeds.tsx);
 * COA's address for it, /identity, leads there.
 *
 * - Members tab: principals granted a PLATFORM-scoped role, with the ability
 *   to grant a new platform role (platform-admin / platform-viewer /
 *   namespace-creator) or revoke an existing grant.
 * - Roles tab: the catalogue of PLATFORM-scoped roles.
 *
 * A person is named by their login name where the console's account list can
 * be read (api-hooks/use-console-accounts); the principal the data service
 * stores is sent in its place. The address made up for an account without a
 * mailbox is never shown (utils/person). A grant of namespace-creator carries how many
 * namespaces its holder may create.
 */
import React, { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useCollection } from "@cloudscape-design/collection-hooks";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Modal from "@cloudscape-design/components/modal";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import TextFilter from "@cloudscape-design/components/text-filter";
import type { TableProps } from "@cloudscape-design/components/table";
import type { SelectProps } from "@cloudscape-design/components/select";

import { useListPlatformRoles } from "@api-hooks/use-list-platform-roles";
import { useListPlatformGrants } from "@api-hooks/use-list-platform-grants";
import { useCreatePlatformGrant } from "@api-hooks/use-create-platform-grant";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useDeletePlatformGrant } from "@api-hooks/use-delete-platform-grant";
import {
  useConsoleAccounts,
  type ConsoleAccounts,
} from "@api-hooks/use-console-accounts";
import type { PlatformGrantSummary } from "@api-hooks/use-list-platform-grants";
import type { ListPlatformRolesOutput } from "@coa/control-plane-client";
import { PrincipalType, RoleScope } from "@coa/control-plane-client";
import { useAppI18n } from "../i18n/LocaleProvider";
import { formatApiTime } from "../../lib/timestamps";
import { MY_ACCESS_PATH } from "../../v2/accessPaths";
import { isForbiddenError } from "@utils/errors";
import {
  granteeLabel,
  mailboxOf,
  personLabel,
  principalOfInput,
} from "@utils/person";
import {
  grantRoleName,
  localizeRoleDescription,
  localizeRoleName,
} from "@utils/role-text";

type RoleSummary = NonNullable<ListPlatformRolesOutput["roles"]>[number];

/** The platform role that lets its holder create namespaces, up to a number the grant states. */
const NAMESPACE_CREATOR = "namespace-creator";
/** What the data service allows when a grant states no number, and the range it accepts. */
const DEFAULT_MAX_NAMESPACES = 5;
const MAX_NAMESPACES_BOUND = 100;

/** Formats an ISO timestamp into a localized short date+time string, or "—". */
function formatDate(iso: string | undefined, locale: string): string {
  if (!iso) return "—";
  try {
    // in the console's display zone, like every other time it shows
    return (
      formatApiTime(iso, locale, {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }) ?? "—"
    );
  } catch {
    return iso;
  }
}

/**
 * `embedded`: shown inside a page of the console (the Users page, "My access"),
 * which has the title and the breadcrumbs; everything else is the same page.
 */
export function IdentityPage({ embedded = false }: { embedded?: boolean }) {
  const { t } = useAppI18n();
  useBreadcrumbTrail([{ text: t("Administration") }, { text: t("Identity") }]);
  const navigate = useNavigate();
  const { data: rolesData, isLoading: rolesLoading } = useListPlatformRoles();
  // The same read the Members tab makes (one request): whether the data service
  // lets this person see the platform's members at all.
  const members = useListPlatformGrants();

  const platformRoles = useMemo<RoleSummary[]>(
    () =>
      (rolesData?.roles ?? []).filter((r) => r.scope === RoleScope.PLATFORM),
    [rolesData],
  );

  if (members.error && isForbiddenError(members.error)) {
    // Refused by the service: this page is for holders of a platform role. Say
    // so, and where a person's own roles are, instead of a table that failed.
    return (
      <SpaceBetween size="m">
        {!embedded && <Header variant="h1">{t("Identity")}</Header>}
        <Alert
          type="info"
          header={t("This page is for platform administrators")}
          data-testid="identity-not-for-you"
          action={
            <Button onClick={() => navigate(MY_ACCESS_PATH)}>
              {t("Open My access")}
            </Button>
          }
        >
          {t(
            "It lists the members and platform roles of the whole data service, which only holders of a platform role can see. Your own roles in each namespace are under My access. To create a namespace or to manage platform roles, ask a platform administrator.",
          )}
        </Alert>
      </SpaceBetween>
    );
  }

  return (
    <SpaceBetween size="m">
      {!embedded && <Header variant="h1">{t("Identity")}</Header>}
      <Tabs
        tabs={[
          {
            id: "members",
            label: t("Members"),
            content: <MembersTab roles={platformRoles} />,
          },
          {
            id: "roles",
            label: t("Roles"),
            content: (
              <RolesTab roles={platformRoles} isLoading={rolesLoading} />
            ),
          },
        ]}
      />
    </SpaceBetween>
  );
}

function MembersTab({ roles }: { roles: RoleSummary[] }) {
  const { locale, t } = useAppI18n();
  const {
    data: grantsData,
    isLoading,
    error,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    refetch,
    isFetching,
  } = useListPlatformGrants();
  const deleteGrant = useDeletePlatformGrant();
  const accounts = useConsoleAccounts();

  const [grantModalVisible, setGrantModalVisible] = useState(false);
  const [confirmRevokeVisible, setConfirmRevokeVisible] = useState(false);
  const [revokeError, setRevokeError] = useState<string | null>(null);
  const [selected, setSelected] = useState<PlatformGrantSummary[]>([]);

  const grants: PlatformGrantSummary[] = useMemo(
    () => grantsData?.pages.flatMap((p) => p.grants ?? []) ?? [],
    [grantsData],
  );

  const roleNameMap = useMemo(
    () =>
      new Map(
        roles
          .filter((r) => r.roleId && r.name)
          .map((r) => [r.roleId!, localizeRoleName(r.roleId, r.name, t)]),
      ),
    [roles, t],
  );

  const {
    items,
    collectionProps,
    filterProps,
    filteredItemsCount,
    paginationProps,
  } = useCollection(grants, {
    filtering: {
      empty: error ? (
        <StatusIndicator type="error">
          {t("Failed to load members: {error}", { error: error.message })}
        </StatusIndicator>
      ) : (
        <Box textAlign="center" color="text-body-secondary">
          {t("No platform-level grants yet.")}
        </Box>
      ),
      noMatch: (
        <Box textAlign="center" color="text-body-secondary">
          {t("No members match the filter.")}
        </Box>
      ),
    },
    pagination: { pageSize: 10 },
  });

  // Fetch the next page from the API as the user approaches the end of the
  // locally loaded set, mirroring the namespace list table.
  const pagesCount = paginationProps.pagesCount ?? 1;
  useEffect(() => {
    if (
      paginationProps.currentPageIndex >= pagesCount &&
      hasNextPage &&
      !isFetchingNextPage
    ) {
      // Errors are surfaced via the query's `error` state (shown in the table
      // empty/error slot); swallow the rejection to avoid an unhandled promise.
      fetchNextPage().catch(() => undefined);
    }
  }, [
    paginationProps.currentPageIndex,
    pagesCount,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  ]);

  const columns: TableProps.ColumnDefinition<PlatformGrantSummary>[] = [
    {
      id: "principalId",
      header: t("Principal"),
      isRowHeader: true,
      cell: (g) => {
        // A person is shown by the name they sign in with, where it is known,
        // with the address of somebody who has one underneath.
        const login =
          g.principalType === PrincipalType.USER
            ? accounts.loginOf(g.principalId)
            : undefined;
        if (!login) return granteeLabel(g);
        const address = mailboxOf(g.principalId);
        return (
          <>
            <Box data-testid="member-login">{login}</Box>
            {address && (
              <Box variant="small" color="text-body-secondary">
                {address}
              </Box>
            )}
          </>
        );
      },
    },
    {
      id: "principalType",
      header: t("Type"),
      cell: (g) => (
        <StatusIndicator
          type={g.principalType === PrincipalType.GROUP ? "info" : "success"}
        >
          {g.principalType === PrincipalType.GROUP
            ? t("Group")
            : g.principalType === PrincipalType.USER
              ? t("User")
              : g.principalType}
        </StatusIndicator>
      ),
    },
    {
      id: "role",
      header: t("Role"),
      cell: (g) => grantRoleName(g.role, roleNameMap, t),
    },
    {
      id: "maxNamespaces",
      header: t("Namespaces they may create"),
      cell: (g) =>
        g.role === NAMESPACE_CREATOR && g.maxNamespaces !== undefined
          ? g.maxNamespaces
          : "—",
    },
    {
      id: "grantedBy",
      header: t("Granted by"),
      cell: (g) => personLabel(g.grantedBy),
    },
    {
      id: "grantedAt",
      header: t("Granted at"),
      cell: (g) => formatDate(g.grantedAt, locale),
    },
  ];

  const handleRevoke = () => {
    // mutateAsync per call: a single mutation observer only keeps the last
    // mutate call's callbacks, so concurrent mutate() calls would leave
    // earlier promises unresolved and the confirm modal would never close.
    Promise.allSettled(
      selected.map((g) => deleteGrant.mutateAsync({ grantId: g.grantId! })),
    ).then((results) => {
      const failed = results
        .map((r, i) => (r.status === "rejected" ? selected[i]! : null))
        .filter((g): g is PlatformGrantSummary => g !== null);
      if (failed.length > 0) {
        setRevokeError(
          t("Failed to revoke {failed} of {total}: {principals}", {
            failed: failed.length,
            total: results.length,
            principals: failed.map(granteeLabel).join(", "),
          }),
        );
      } else {
        setRevokeError(null);
        setSelected([]);
        setConfirmRevokeVisible(false);
      }
    });
  };

  return (
    <>
      <Table<PlatformGrantSummary>
        {...collectionProps}
        items={items}
        trackBy="grantId"
        variant="container"
        loading={isLoading}
        loadingText={t("Loading members…")}
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) =>
          setSelected(detail.selectedItems as PlatformGrantSummary[])
        }
        columnDefinitions={columns}
        ariaLabels={{
          tableLabel: t("Platform members"),
          selectionGroupLabel: t("Member selection"),
          allItemsSelectionLabel: ({ selectedItems }) =>
            t("{count} members selected", {
              count: selectedItems.length,
            }),
          itemSelectionLabel: (_s, g) =>
            t("Select grant for {principal}", {
              principal: granteeLabel(g),
            }),
        }}
        header={
          <Header
            variant="h2"
            counter={`(${grants.length})`}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  iconName="refresh"
                  loading={isFetching}
                  onClick={() => refetch()}
                >
                  {t("Refresh")}
                </Button>
                <Button
                  disabled={selected.length === 0}
                  loading={deleteGrant.isPending}
                  onClick={() => setConfirmRevokeVisible(true)}
                >
                  {t("Revoke")}
                </Button>
                <Button
                  variant="primary"
                  onClick={() => setGrantModalVisible(true)}
                >
                  {t("Grant access")}
                </Button>
              </SpaceBetween>
            }
          >
            {t("Members")}
          </Header>
        }
        filter={
          <TextFilter
            {...filterProps}
            filteringAriaLabel={t("Filter members")}
            filteringPlaceholder={t("Find members")}
            countText={t(
              (filteredItemsCount ?? 0) === 1
                ? "{count} match"
                : "{count} matches",
              { count: filteredItemsCount ?? 0 },
            )}
          />
        }
        pagination={<Pagination {...paginationProps} openEnd={hasNextPage} />}
      />

      <GrantPlatformRoleModal
        roles={roles}
        accounts={accounts}
        visible={grantModalVisible}
        onDismiss={() => setGrantModalVisible(false)}
      />

      <Modal
        visible={confirmRevokeVisible}
        onDismiss={() => setConfirmRevokeVisible(false)}
        header={t("Confirm revoke")}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                variant="link"
                onClick={() => setConfirmRevokeVisible(false)}
              >
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                loading={deleteGrant.isPending}
                onClick={handleRevoke}
              >
                {t("Revoke")}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="s">
          {revokeError && (
            <StatusIndicator type="error">{revokeError}</StatusIndicator>
          )}
          <Box>
            {t(
              selected.length === 1
                ? "Are you sure you want to revoke platform access for {count} principal?"
                : "Are you sure you want to revoke platform access for {count} principals?",
              { count: selected.length },
            )}
          </Box>
          {selected.map((g) => (
            <Box key={g.grantId} variant="code">
              {granteeLabel(g)} (
              {grantRoleName(g.role, roleNameMap, t)})
            </Box>
          ))}
        </SpaceBetween>
      </Modal>
    </>
  );
}

function RolesTab({
  roles,
  isLoading,
}: {
  roles: RoleSummary[];
  isLoading: boolean;
}) {
  const { t } = useAppI18n();
  const [filterText, setFilterText] = useState("");

  const filtered = useMemo(() => {
    if (!filterText) return roles;
    const lower = filterText.toLowerCase();
    return roles.filter(
      (r) =>
        (r.name ?? "").toLowerCase().includes(lower) ||
        (r.description ?? "").toLowerCase().includes(lower),
    );
  }, [roles, filterText]);

  const columns: TableProps.ColumnDefinition<RoleSummary>[] = [
    {
      id: "name",
      header: t("Role"),
      isRowHeader: true,
      cell: (r) => localizeRoleName(r.roleId, r.name, t),
    },
    { id: "scope", header: t("Scope"), cell: (r) => r.scope },
    {
      id: "builtIn",
      header: t("Built-in"),
      cell: (r) => (r.isBuiltIn ? t("Yes") : t("No")),
    },
    {
      id: "description",
      header: t("Description"),
      cell: (r) => localizeRoleDescription(r.roleId, r.description, t) ?? "—",
    },
  ];

  return (
    <Table<RoleSummary>
      variant="container"
      items={filtered}
      trackBy="roleId"
      columnDefinitions={columns}
      loading={isLoading}
      loadingText={t("Loading roles…")}
      header={
        <Header variant="h2" counter={`(${filtered.length})`}>
          {t("Platform roles")}
        </Header>
      }
      filter={
        <TextFilter
          filteringText={filterText}
          onChange={({ detail }) => setFilterText(detail.filteringText)}
          filteringAriaLabel={t("Filter roles")}
          filteringPlaceholder={t("Find roles")}
        />
      }
      empty={
        <Box textAlign="center" color="text-body-secondary">
          {t("No platform roles defined.")}
        </Box>
      }
    />
  );
}

function GrantPlatformRoleModal({
  roles,
  accounts,
  visible,
  onDismiss,
}: {
  roles: RoleSummary[];
  accounts: ConsoleAccounts;
  visible: boolean;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  const createGrant = useCreatePlatformGrant();
  const principalTypeOptions: SelectProps.Option[] = [
    { value: PrincipalType.USER, label: t("User") },
    { value: PrincipalType.GROUP, label: t("Group") },
  ];
  const [principalType, setPrincipalType] = useState<PrincipalType>(
    PrincipalType.USER,
  );
  const [principalId, setPrincipalId] = useState("");
  const [selectedRole, setSelectedRole] = useState<SelectProps.Option | null>(
    null,
  );
  const [maxNamespaces, setMaxNamespaces] = useState(
    String(DEFAULT_MAX_NAMESPACES),
  );
  const [error, setError] = useState<string | null>(null);
  // A person is asked for by login name where the console's accounts can be read.
  const byLogin = principalType === PrincipalType.USER && accounts.known;
  const isCreator = selectedRole?.value === NAMESPACE_CREATOR;

  const roleOptions = useMemo<SelectProps.Option[]>(
    () =>
      roles
        .filter((r) => r.roleId && r.name)
        .map((r) => ({
          value: r.roleId!,
          label: localizeRoleName(r.roleId, r.name, t),
          description: localizeRoleDescription(r.roleId, r.description, t),
        })),
    [roles, t],
  );

  React.useEffect(() => {
    if (visible) {
      setPrincipalType(PrincipalType.USER);
      setPrincipalId("");
      setSelectedRole(null);
      setMaxNamespaces(String(DEFAULT_MAX_NAMESPACES));
      setError(null);
    }
  }, [visible]);

  /** The principal to grant to, or the reason there is none. */
  const resolvePrincipal = (): { principal: string } | { problem: string } => {
    const typed = principalId.trim();
    if (!typed) return { problem: t("Principal ID is required") };
    if (principalType !== PrincipalType.USER) {
      return /^[\w.-]+$/.test(typed)
        ? { principal: typed }
        : {
            problem: t(
              "Name may only contain letters, numbers, hyphens, underscores, and dots",
            ),
          };
    }
    // An address is taken as the principal itself: an account that never
    // signed in to the console has no login name here.
    if (typed.includes("@")) {
      return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(typed)
        ? { principal: typed }
        : { problem: t("Please enter a valid email address") };
    }
    // Where the accounts cannot be read, a login name is the account without a
    // mailbox that has it: what such a person reads as their account.
    if (!byLogin) {
      const made = principalOfInput(typed);
      return made
        ? { principal: made }
        : {
            problem: t(
              "Enter an e-mail address, or the login name of an account without one.",
            ),
          };
    }
    const principal = accounts.principalOf(typed);
    return principal
      ? { principal }
      : {
          problem: t(
            "No active console account has the login name {name}. Check the spelling. An account that is waiting for approval, expired or disabled is not granted to by name, and somebody who has never signed in to the console is not listed: either can be granted by their account address instead.",
            { name: typed },
          ),
        };
  };

  /** The number a creator grant states, or the reason it is not one. */
  const resolveLimit = (): { limit: number } | { problem: string } => {
    const limit = Number(maxNamespaces.trim());
    return Number.isInteger(limit) && limit >= 1 && limit <= MAX_NAMESPACES_BOUND
      ? { limit }
      : {
          problem: t("Enter a whole number from 1 to {max}.", {
            max: MAX_NAMESPACES_BOUND,
          }),
        };
  };

  const handleSubmit = () => {
    if (!principalId || !selectedRole) return;
    const who = resolvePrincipal();
    if ("problem" in who) {
      setError(who.problem);
      return;
    }
    const limit = isCreator ? resolveLimit() : undefined;
    if (limit && "problem" in limit) {
      setError(limit.problem);
      return;
    }
    setError(null);
    createGrant.mutate(
      {
        body: {
          principalType,
          principalId: who.principal,
          role: selectedRole.value!,
          ...(limit ? { maxNamespaces: limit.limit } : {}),
        },
      },
      {
        onSuccess: () => onDismiss(),
        onError: (e) => setError(e.message ?? t("Failed to create grant")),
      },
    );
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={t("Grant platform access")}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              onClick={handleSubmit}
              loading={createGrant.isPending}
              disabled={!principalId || !selectedRole}
            >
              {t("Grant")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="l">
        {error && <StatusIndicator type="error">{error}</StatusIndicator>}
        <FormField label={t("Type")}>
          <Select
            selectedOption={
              principalTypeOptions.find((o) => o.value === principalType) ??
              principalTypeOptions[0]!
            }
            onChange={({ detail }) =>
              setPrincipalType(detail.selectedOption.value as PrincipalType)
            }
            options={principalTypeOptions}
          />
        </FormField>
        <FormField
          label={
            principalType !== PrincipalType.USER
              ? t("Name")
              : byLogin
                ? t("Login name")
                : t("E-mail or login name")
          }
          description={
            principalType !== PrincipalType.USER
              ? undefined
              : byLogin
                ? t(
                    "The name this person signs in to the console with.",
                  )
                : t(
                    "The person's e-mail address. For an account without an e-mail address, its login name. Both are on the person's My access page.",
                  )
          }
        >
          <Input
            value={principalId}
            onChange={({ detail }) => setPrincipalId(detail.value)}
            data-testid="grant-principal"
            placeholder={
              principalType !== PrincipalType.USER
                ? "platform-operators"
                : "zhang-san"
            }
          />
        </FormField>
        <FormField label={t("Platform role")}>
          <Select
            selectedOption={selectedRole}
            onChange={({ detail }) => setSelectedRole(detail.selectedOption)}
            options={roleOptions}
            placeholder={t("Select a platform role")}
            empty={t("No platform roles available")}
          />
        </FormField>
        {isCreator && (
          <FormField
            label={
              principalType === PrincipalType.GROUP
                ? t("Namespaces each member may create")
                : t("Namespaces this person may create")
            }
            description={t(
              "How many namespaces they may have at one time, counting the ones they created and have not deleted. To change the number later, grant the role to the same person again with the new number.",
            )}
          >
            <Input
              type="number"
              inputMode="numeric"
              value={maxNamespaces}
              onChange={({ detail }) => setMaxNamespaces(detail.value)}
              data-testid="grant-max-namespaces"
            />
          </FormField>
        )}
      </SpaceBetween>
    </Modal>
  );
}
