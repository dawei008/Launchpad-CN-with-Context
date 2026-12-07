// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Badge from "@cloudscape-design/components/badge";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import type { TableProps } from "@cloudscape-design/components/table";
import {
  GetNamespaceRoleCommand,
  type GrantSummary,
  type RoleDetail,
  type NamespaceSummary,
} from "@coa/control-plane-client";
import { useUser } from "@auth/index";
import { useListPrincipalGrants, useListPlatformRoles } from "@api-hooks/index";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";
import { formatTimestamp } from "@utils/helpers";
import {
  loginOfMadeUpAddress,
  mailboxOf,
  personLabel,
} from "@utils/person";
import { localizePrincipalType } from "@utils/principal-type";
import {
  localizeRoleAllows,
  localizeRoleDescription,
  localizeRoleName,
} from "@utils/role-text";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";

function namespaceColumns(
  t: AppTranslate,
): TableProps.ColumnDefinition<NamespaceSummary>[] {
  return [
    {
      id: "name",
      header: t("Namespace"),
      cell: (n) => n.displayName ?? n.name ?? "",
      isRowHeader: true,
    },
    { id: "status", header: t("Status"), cell: (n) => n.status ?? "—" },
    {
      id: "sources",
      header: t("Sources"),
      cell: (n) => n.sourceCount ?? 0,
    },
  ];
}

/** A grant of a platform role: not on one namespace. */
function isPlatformGrant(grant: GrantSummary): boolean {
  return !grant.namespaceId || grant.namespaceId === "GLOBAL";
}

/**
 * The platform role that reaches no namespace: it permits creating one, and
 * what its holder sees is the namespaces they own. Not "all namespaces".
 */
const NAMESPACE_CREATOR = "namespace-creator";

/**
 * `embedded`: shown inside the console's "My access" page (coa-shell/embeds.tsx),
 * which has the title and the breadcrumbs; everything else is the same page. COA's
 * address for it, /profile, leads there.
 */
export const ProfilePage: React.FC<{ embedded?: boolean }> = ({
  embedded = false,
}) => {
  const { t } = useAppI18n();
  const { user } = useUser();
  useBreadcrumbTrail([{ text: t("Profile") }]);
  const client = useControlPlaneClient();
  const { namespaces } = useCurrentNamespace();
  const {
    data: grantsData,
    isLoading: grantsLoading,
    error: grantsError,
    refetch: refetchGrants,
    isFetching: isFetchingGrants,
  } = useListPrincipalGrants();
  const [roleDetail, setRoleDetail] = useState<RoleDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const grants: GrantSummary[] = (grantsData?.grants as GrantSummary[]) ?? [];
  // The platform role catalogue describes platform grants only (see
  // handleRoleClick), and the API refuses it to a caller without any grant:
  // ask for it only when the caller holds a platform grant.
  const { data: platformRolesData } = useListPlatformRoles({
    enabled: grants.some(isPlatformGrant),
  });

  if (!user) return null;

  // The console's session does not carry the identity source's groups. The
  // groups a person's access came through are named by their grants.
  const groups = [
    ...new Set([
      ...user.groups,
      ...grants
        .filter((g) => g.principalType === "Group" && g.principalId)
        .map((g) => g.principalId as string),
    ]),
  ];

  async function handleRoleClick(grant: GrantSummary) {
    setDetailLoading(true);
    setRoleDetail({ roleId: grant.role, name: grant.role } as RoleDetail);
    try {
      if (!isPlatformGrant(grant)) {
        const res = await client.send(
          new GetNamespaceRoleCommand({
            namespaceId: grant.namespaceId,
            roleId: grant.role,
          }),
        );
        setRoleDetail(res.role ?? null);
      } else {
        const match = platformRolesData?.roles?.find(
          (r) => r.roleId === grant.role || r.name === grant.role,
        );
        setRoleDetail(
          match
            ? ({ ...match, cedarPolicy: undefined } as unknown as RoleDetail)
            : ({
                name: grant.role,
                scope: "PLATFORM",
              } as unknown as RoleDetail),
        );
      }
    } catch (err) {
      console.error("Failed to load role details", { grant, error: err });
      setRoleDetail({
        name: grant.role,
        description: t("Failed to load role details."),
      } as unknown as RoleDetail);
    } finally {
      setDetailLoading(false);
    }
  }

  // A namespace by the name a person knows it by. One the list does not hold
  // (archived out of view, or just deleted) is shown by its id.
  const namespaceNames = new Map(
    namespaces.map((n) => [n.namespaceId, n.displayName ?? n.name]),
  );

  const grantColumns: TableProps.ColumnDefinition<GrantSummary>[] = [
    {
      id: "role",
      header: t("Role"),
      isRowHeader: true,
      cell: (g) => (
        <Link onFollow={() => handleRoleClick(g)}>
          {localizeRoleName(g.role, undefined, t)}
        </Link>
      ),
    },
    {
      id: "principalType",
      header: t("Granted to"),
      // A grant made to a group says which: that is how the person holds it.
      cell: (g) =>
        g.principalType === "Group" && g.principalId
          ? `${localizePrincipalType(g.principalType, t)} ${g.principalId}`
          : localizePrincipalType(g.principalType, t),
    },
    {
      id: "namespace",
      header: t("Namespace"),
      cell: (g) =>
        isPlatformGrant(g)
          ? g.role === NAMESPACE_CREATOR
            ? t("The namespaces you create (platform role)")
            : t("All namespaces (platform role)")
          : (namespaceNames.get(g.namespaceId) ?? g.namespaceId ?? "—"),
    },
    {
      id: "allows",
      header: t("What it allows"),
      // one sentence per built-in role; a role the console has no sentence for
      // is shown by its name alone (its details open from the name)
      cell: (g) => localizeRoleAllows(g.role, t) ?? "—",
    },
    {
      id: "grantedAt",
      header: t("Granted at"),
      cell: (g) => formatTimestamp(g.grantedAt),
    },
    {
      id: "grantedBy",
      header: t("Granted by"),
      cell: (g) => personLabel(g.grantedBy) || "—",
    },
  ];

  return (
    <SpaceBetween size="l">
      {!embedded && <Header variant="h1">{t("Profile")}</Header>}

      {/* Not "Identity": that is the members page's name in the catalogue. */}
      <Container header={<Header variant="h2">{t("Your account")}</Header>}>
        <KeyValuePairs
          columns={3}
          items={[
            // The login name a grant is made to, for an account without a
            // mailbox: the console's own user name can differ from it.
            {
              label: t("Name"),
              value: loginOfMadeUpAddress(user.email) ?? (user.name || "—"),
            },
            {
              label: t("Email"),
              value: mailboxOf(user.email) ?? t("No e-mail set"),
            },
            {
              label: t("Group / Team"),
              value:
                groups.length > 0 ? (
                  <div data-testid="profile-groups">
                    <SpaceBetween direction="horizontal" size="xs">
                      {groups.map((g) => (
                        <Badge key={g}>{g}</Badge>
                      ))}
                    </SpaceBetween>
                  </div>
                ) : grantsLoading ? (
                  <Spinner />
                ) : (
                  "—"
                ),
            },
          ]}
        />
      </Container>

      <Tabs
        tabs={[
          {
            id: "roles",
            label: t("Roles ({count})", { count: grants.length }),
            content: (
              <SpaceBetween size="s">
                {/* A failed grants query must not read as "you have no roles":
                    an empty table looks like an unprivileged account. */}
                {grantsError && (
                  <Alert type="error" header={t("Failed to load your roles")}>
                    {grantsError.message}
                  </Alert>
                )}
                <Table<GrantSummary>
                  variant="container"
                  // the sentence that says what a role allows is read whole
                  wrapLines
                  items={grants}
                  columnDefinitions={grantColumns}
                  trackBy="grantId"
                  loading={grantsLoading}
                  loadingText={t("Loading roles...")}
                  header={
                    <Header
                      variant="h2"
                      counter={`(${grants.length})`}
                      actions={
                        <Button
                          iconName="refresh"
                          loading={isFetchingGrants}
                          onClick={() => refetchGrants()}
                        >
                          {t("Refresh")}
                        </Button>
                      }
                    >
                      {t("Your roles")}
                    </Header>
                  }
                  empty={
                    <Box textAlign="center" color="text-body-secondary">
                      {grantsError
                        ? t("Roles could not be loaded.")
                        : t("No roles assigned.")}
                    </Box>
                  }
                />
              </SpaceBetween>
            ),
          },
          {
            id: "namespaces",
            label: t("Namespaces ({count})", { count: namespaces.length }),
            content: (
              <Table<NamespaceSummary>
                variant="container"
                items={namespaces}
                columnDefinitions={namespaceColumns(t)}
                trackBy="namespaceId"
                header={
                  <Header variant="h2" counter={`(${namespaces.length})`}>
                    {t("Namespace memberships")}
                  </Header>
                }
                empty={
                  <Box textAlign="center" color="text-body-secondary">
                    {t("No namespace memberships.")}
                  </Box>
                }
              />
            ),
          },
        ]}
      />

      <Modal
        visible={roleDetail !== null}
        onDismiss={() => setRoleDetail(null)}
        header={
          roleDetail
            ? localizeRoleName(roleDetail.roleId, roleDetail.name, t)
            : t("Role details")
        }
        size="large"
      >
        {detailLoading ? (
          <Spinner />
        ) : roleDetail ? (
          <SpaceBetween size="m">
            <KeyValuePairs
              columns={2}
              items={[
                {
                  label: t("Role"),
                  value: localizeRoleName(
                    roleDetail.roleId,
                    roleDetail.name,
                    t,
                  ),
                },
                {
                  label: t("Scope"),
                  value:
                    roleDetail.scope === "PLATFORM"
                      ? roleDetail.roleId === NAMESPACE_CREATOR
                        ? t("The namespaces you create (platform role)")
                        : t("All namespaces (platform role)")
                      : roleDetail.scope === "NAMESPACE"
                        ? t("One namespace")
                        : (roleDetail.scope ?? "—"),
                },
                {
                  label: t("Description"),
                  value:
                    localizeRoleDescription(
                      roleDetail.roleId,
                      roleDetail.description,
                      t,
                    ) ?? "—",
                },
                {
                  label: t("Built-in"),
                  value: roleDetail.isBuiltIn ? t("Yes") : t("No"),
                },
              ]}
            />
            {roleDetail.cedarPolicy && (
              <Container
                header={<Header variant="h3">{t("Cedar policy")}</Header>}
              >
                <Box variant="code">
                  <pre style={{ whiteSpace: "pre-wrap", margin: 0 }}>
                    {roleDetail.cedarPolicy}
                  </pre>
                </Box>
              </Container>
            )}
          </SpaceBetween>
        ) : null}
      </Modal>
    </SpaceBetween>
  );
};
