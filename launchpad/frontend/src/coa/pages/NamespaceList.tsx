// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useCollection } from "@cloudscape-design/collection-hooks";
import Table from "@cloudscape-design/components/table";
import Header from "@cloudscape-design/components/header";
import Button from "@cloudscape-design/components/button";
import ButtonDropdown from "@cloudscape-design/components/button-dropdown";
import Link from "@cloudscape-design/components/link";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Box from "@cloudscape-design/components/box";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Alert from "@cloudscape-design/components/alert";
import Modal from "@cloudscape-design/components/modal";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import TextFilter from "@cloudscape-design/components/text-filter";
import Pagination from "@cloudscape-design/components/pagination";
import CollectionPreferences from "@cloudscape-design/components/collection-preferences";
import type { TableProps } from "@cloudscape-design/components/table";
import type { SelectProps } from "@cloudscape-design/components/select";
import type { CollectionPreferencesProps } from "@cloudscape-design/components/collection-preferences";
import {
  useListNamespaces,
  useUpdateNamespaceStatus,
  useDeleteNamespace,
  parseBlockers,
  NamespaceSummary,
} from "@api-hooks";
import { NamespaceStatus } from "@coa/control-plane-client";
import { localizeNamespaceLanguage } from "@utils";
import { localizeNamespaceStatus } from "@utils/namespace-status";
import { matchesFilteringText } from "@utils/collection-filter";
import {
  AgentAccessDeletionNote,
  AgentAccessStatus,
} from "@components/AgentAccess";
import { useCloseToAgentsOnDeletion } from "@api-hooks/use-namespace-agent-access";
import { useDataPermission } from "@api-hooks/use-data-permission";
import { useAppI18n } from "../i18n/LocaleProvider";
import { formatInZone, parseTimestamp } from "../../lib/timestamps";
import type { AppMessage } from "../i18n/appMessages";

const PAGE_SIZE_OPTIONS: Array<{ value: number; label: AppMessage }> = [
  { value: 10, label: "10 namespaces" },
  { value: 20, label: "20 namespaces" },
  { value: 50, label: "50 namespaces" },
];

const COLUMNS: Array<{
  id: string;
  label: AppMessage;
  alwaysVisible?: boolean;
}> = [
  { id: "name", label: "Namespace", alwaysVisible: true },
  { id: "language", label: "Language" },
  { id: "sources", label: "Sources" },
  { id: "status", label: "Status" },
  { id: "agentAccess", label: "Agent access" },
  { id: "createdAt", label: "Created" },
  { id: "updatedAt", label: "Updated" },
];

const STATUS_MAP: Record<
  string,
  "success" | "stopped" | "error" | "in-progress"
> = {
  [NamespaceStatus.ACTIVE]: "success",
  [NamespaceStatus.ARCHIVED]: "stopped",
  [NamespaceStatus.DELETING]: "in-progress",
  [NamespaceStatus.DELETED]: "error",
  [NamespaceStatus.DELETE_FAILED]: "error",
};

const STATUS_FILTER_OPTIONS: Array<
  Omit<SelectProps.Option, "label"> & { label: AppMessage }
> = [
  { value: "all", label: "All statuses" },
  { value: NamespaceStatus.ACTIVE, label: "Active" },
  { value: NamespaceStatus.ARCHIVED, label: "Archived" },
  { value: NamespaceStatus.DELETING, label: "Deleting" },
  { value: NamespaceStatus.DELETED, label: "Deleted" },
  { value: NamespaceStatus.DELETE_FAILED, label: "Delete failed" },
];

// All lifecycle actions shown in the "Change status" dropdown. They are always
// rendered; invalid transitions for the selected namespace are disabled rather
// than hidden so the full set of actions is discoverable.
const STATUS_ACTIONS: { id: NamespaceStatus; text: AppMessage }[] = [
  { id: NamespaceStatus.ACTIVE, text: "Activate" },
  { id: NamespaceStatus.ARCHIVED, text: "Archive" },
  { id: NamespaceStatus.DELETED, text: "Delete" },
];

// Allowed target statuses keyed by the namespace's current status. "DELETED"
// is the delete action's sentinel (it starts the async deletion pipeline);
// DELETING is system-managed and never a selectable target.
const VALID_TRANSITIONS: Partial<Record<NamespaceStatus, NamespaceStatus[]>> = {
  [NamespaceStatus.ACTIVE]: [NamespaceStatus.ARCHIVED],
  [NamespaceStatus.ARCHIVED]: [NamespaceStatus.ACTIVE, NamespaceStatus.DELETED],
  [NamespaceStatus.DELETE_FAILED]: [NamespaceStatus.DELETED],
};

/** Builds the "Change status" dropdown items for a namespace's current status. */
export function getStatusActionItems(status: NamespaceStatus | undefined) {
  const allowed = new Set(status ? (VALID_TRANSITIONS[status] ?? []) : []);
  return STATUS_ACTIONS.map((action) => ({
    ...action,
    disabled: !allowed.has(action.id),
  }));
}

/** Header counter text for the namespace table. */
export function getHeaderCounterText(total: number, selected: number): string {
  return selected ? `(${selected}/${total} selected)` : `(${total})`;
}

function buildColumnDefinitions(
  locale: string,
  t: (message: AppMessage) => string,
): Array<
  TableProps.ColumnDefinition<NamespaceSummary> & { header: AppMessage }
> {
  return [
    {
      id: "name",
      header: "Namespace",
      sortingField: "displayName",
      isRowHeader: true,
      cell: (item) => item.displayName ?? item.name ?? "-",
    },
    {
      id: "language",
      header: "Language",
      sortingField: "language",
      cell: (item) => localizeNamespaceLanguage(item.language, t),
    },
    {
      id: "sources",
      header: "Sources",
      sortingField: "sourceCount",
      cell: (item) => item.sourceCount ?? 0,
    },
    {
      id: "status",
      header: "Status",
      sortingField: "status",
      // Sort by the word shown in the cell, not the API value, so the order
      // matches what the reader sees in every language.
      sortingComparator: (a, b) =>
        localizeNamespaceStatus(a.status, t).localeCompare(
          localizeNamespaceStatus(b.status, t),
          locale,
        ),
      cell: (item) => (
        <StatusIndicator type={STATUS_MAP[item.status as string] ?? "info"}>
          {localizeNamespaceStatus(item.status, t)}
        </StatusIndicator>
      ),
    },
    {
      id: "agentAccess",
      header: "Agent access",
      // Read per row from COA; the list answer does not carry it, so the column does not sort.
      cell: (item) =>
        item.namespaceId ? (
          <AgentAccessStatus namespaceId={item.namespaceId} />
        ) : (
          "-"
        ),
    },
    {
      id: "createdAt",
      header: "Created",
      sortingField: "createdAt",
      cell: (item) =>
        zonedDay(item.createdAt, locale) || "-",
    },
    {
      id: "updatedAt",
      header: "Updated",
      sortingField: "updatedAt",
      cell: (item) =>
        zonedDay(item.updatedAt, locale) || "-",
    },
  ];
}

/** The calendar day of an API time in the console's display zone; "" when absent. */
function zonedDay(value: Date | string | undefined, locale: string): string {
  const d = value instanceof Date ? value : parseTimestamp(value);
  return d
    ? formatInZone(d, locale, {
        year: "numeric",
        month: "numeric",
        day: "numeric",
      })
    : "";
}

/**
 * The texts a namespace row shows, for the free-text filter: the user can
 * find a row by the translated status or language they see in the table.
 */
export function namespaceRowTexts(
  item: NamespaceSummary,
  locale: string,
  t: (message: AppMessage) => string,
): string[] {
  const day = (value: Date | string | undefined) => zonedDay(value, locale);
  return [
    item.displayName ?? item.name ?? "",
    localizeNamespaceLanguage(item.language, t),
    localizeNamespaceStatus(item.status, t),
    day(item.createdAt),
    day(item.updatedAt),
  ];
}

export const NamespaceList: React.FC = () => {
  const navigate = useNavigate();
  const { locale, t } = useAppI18n();
  // Creating a namespace is a platform administrator's (utils/data-permissions).
  const create = useDataPermission("createNamespace");
  const baseColumnDefinitions = useMemo(
    () => buildColumnDefinitions(locale, t),
    [locale, t],
  );
  useBreadcrumbTrail([
    { text: t("Administration") },
    { text: t("Namespaces") },
  ]);
  const updateStatus = useUpdateNamespaceStatus();
  const deleteNamespace = useDeleteNamespace();
  const [agentAccessNotClosed, setAgentAccessNotClosed] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteConfirmText, setDeleteConfirmText] = useState("");

  const [selectedStatus, setSelectedStatus] = useState<SelectProps.Option>(
    STATUS_FILTER_OPTIONS[0]!,
  );
  const statusFilterOptions = useMemo(
    () =>
      STATUS_FILTER_OPTIONS.map((option) => ({
        ...option,
        label: t(option.label),
      })),
    [t],
  );

  const [preferences, setPreferences] =
    useState<CollectionPreferencesProps.Preferences>({
      pageSize: 20,
      wrapLines: false,
      stripedRows: true,
      contentDensity: "comfortable",
      contentDisplay: COLUMNS.map((c) => ({ id: c.id, visible: true })),
    });

  const {
    data,
    isLoading,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    refetch,
    isFetching,
  } = useListNamespaces();

  const allItems = useMemo(
    () => data?.pages.flatMap((p) => p.namespaces ?? []) ?? [],
    [data],
  );

  const visibleItems = useMemo(() => {
    const s = selectedStatus.value;
    if (!s || s === "all") return allItems;
    return allItems.filter((n) => n.status === s);
  }, [allItems, selectedStatus]);

  const {
    items,
    collectionProps,
    filterProps,
    paginationProps,
    filteredItemsCount,
  } = useCollection(visibleItems, {
    filtering: {
      filteringFunction: (item, filteringText) =>
        matchesFilteringText(
          item,
          filteringText,
          namespaceRowTexts(item, locale, t),
        ),
      empty: (
        <Box textAlign="center" padding="xxl">
          <SpaceBetween size="m">
            <b>{t("No namespaces")}</b>
            <Box variant="p" color="text-body-secondary">
              {t(
                "Create your first namespace to start building a semantic context.",
              )}
            </Box>
            <Button
              variant="primary"
              onClick={() => navigate("/namespaces/create")}
              disabled={create.withheld}
              disabledReason={create.reason}
              data-testid="namespace-create-empty"
            >
              {t("Create namespace")}
            </Button>
          </SpaceBetween>
        </Box>
      ),
      noMatch: (
        <Box textAlign="center" padding="xxl">
          <SpaceBetween size="m">
            <b>{t("No matches")}</b>
            <Box variant="p" color="text-body-secondary">
              {t("No namespaces matched the filter criteria.")}
            </Box>
          </SpaceBetween>
        </Box>
      ),
    },
    pagination: { pageSize: preferences.pageSize ?? 20 },
    sorting: { defaultState: { sortingColumn: baseColumnDefinitions[0]! } },
    selection: {},
  });

  const pagesCount = paginationProps.pagesCount ?? 1;
  React.useEffect(() => {
    if (
      paginationProps.currentPageIndex >= pagesCount &&
      hasNextPage &&
      !isFetchingNextPage
    ) {
      fetchNextPage();
    }
  }, [
    paginationProps.currentPageIndex,
    pagesCount,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  ]);

  const selected = collectionProps.selectedItems ?? [];
  // Archiving, restoring and deleting are for whoever may change the selected
  // namespace's settings (its owner or maintainer, a platform administrator).
  const changeStatus = useDataPermission(
    "manageNamespace",
    selected[0]?.namespaceId,
  );
  // Asked only while the confirmation of a deletion is open, for the namespace it names.
  const agentAccess = useCloseToAgentsOnDeletion(
    showDeleteConfirm ? (selected[0]?.namespaceId ?? "") : "",
  );

  const columnDefinitions = useMemo<
    TableProps.ColumnDefinition<NamespaceSummary>[]
  >(
    () =>
      baseColumnDefinitions.map((col) =>
        col.id === "name"
          ? {
              ...col,
              header: t(col.header),
              cell: (item: NamespaceSummary) => (
                <Link
                  href={`/namespaces/${item.namespaceId}`}
                  onFollow={(e) => {
                    e.preventDefault();
                    navigate(`/namespaces/${item.namespaceId}`);
                  }}
                >
                  {item.displayName ?? item.name}
                </Link>
              ),
            }
          : {
              ...col,
              header: t(col.header),
            },
      ),
    [baseColumnDefinitions, navigate, t],
  );

  return (
    <SpaceBetween size="m">
      {deleteError && (
        <Alert
          type="error"
          dismissible
          onDismiss={() => setDeleteError(null)}
          header={t("Namespace deletion blocked")}
        >
          {deleteError}
        </Alert>
      )}
      {agentAccessNotClosed && (
        <Alert
          type="warning"
          dismissible
          onDismiss={() => setAgentAccessNotClosed(false)}
        >
          {t(
            "The namespace was not closed to agents before its deletion. Nothing can be read from a deleted namespace, and its entry is cleared the next time a namespace is opened to agents.",
          )}
        </Alert>
      )}
      <Table<NamespaceSummary>
        {...collectionProps}
        items={items}
        trackBy="namespaceId"
        variant="full-page"
        stickyHeader
        resizableColumns
        enableKeyboardNavigation
        loading={isLoading}
        loadingText={t("Loading namespaces")}
        selectionType="multi"
        columnDefinitions={columnDefinitions}
        columnDisplay={preferences.contentDisplay}
        wrapLines={preferences.wrapLines}
        stripedRows={preferences.stripedRows}
        contentDensity={preferences.contentDensity}
        ariaLabels={{
          tableLabel: t("Namespaces"),
          selectionGroupLabel: t("Namespace selection"),
          allItemsSelectionLabel: ({ selectedItems }) =>
            t("{count} namespaces selected", {
              count: selectedItems.length,
            }),
          itemSelectionLabel: (_state, row) =>
            t("Select {name}", {
              name: row.displayName ?? row.name ?? "—",
            }),
        }}
        renderAriaLive={({ firstIndex, lastIndex, totalItemsCount }) =>
          t("Displaying namespaces {first} to {last} of {total}", {
            first: firstIndex,
            last: lastIndex,
            total: totalItemsCount ?? 0,
          })
        }
        header={
          <Header
            variant="h1"
            counter={getHeaderCounterText(visibleItems.length, selected.length)}
            description={t(
              "Namespaces partition the semantic graph into isolated scopes. Each namespace has its own data sources, ontology, and access policies.",
            )}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  iconName="refresh"
                  loading={isFetching}
                  onClick={() => refetch()}
                >
                  {t("Refresh")}
                </Button>
                <ButtonDropdown
                  disabled={selected.length !== 1 || changeStatus.withheld}
                  disabledReason={
                    selected.length === 1 ? changeStatus.reason : undefined
                  }
                  items={getStatusActionItems(
                    selected[0]?.status as NamespaceStatus | undefined,
                  ).map((item) => ({
                    ...item,
                    text: t(item.text),
                    disabledReason: item.disabled
                      ? t("This action is unavailable for the current status.")
                      : undefined,
                  }))}
                  onItemClick={({ detail }) => {
                    const ns = selected[0];
                    if (!ns?.namespaceId) return;
                    setDeleteError(null);

                    if (detail.id === NamespaceStatus.DELETED) {
                      setShowDeleteConfirm(true);
                    } else {
                      updateStatus.mutate(
                        {
                          namespaceId: ns.namespaceId,
                          status: detail.id as NamespaceStatus,
                        },
                        {
                          onError: (e) => {
                            setDeleteError(
                              t("Status update failed: {message}", {
                                message: e.message,
                              }),
                            );
                          },
                        },
                      );
                    }
                  }}
                >
                  {t("Change status")}
                </ButtonDropdown>
                <Button
                  variant="primary"
                  onClick={() => navigate("/namespaces/create")}
                  disabled={create.withheld}
                  disabledReason={create.reason}
                  data-testid="namespace-create"
                >
                  {t("Create namespace")}
                </Button>
              </SpaceBetween>
            }
          >
            {t("Namespaces")}
          </Header>
        }
        filter={
          <SpaceBetween direction="horizontal" size="s">
            <TextFilter
              {...filterProps}
              filteringAriaLabel={t("Filter namespaces")}
              filteringPlaceholder={t("Find namespaces")}
              countText={t("{count} matches", {
                count: filteredItemsCount ?? 0,
              })}
            />
            <Select
              selectedOption={
                statusFilterOptions.find(
                  (option) => option.value === selectedStatus.value,
                ) ?? statusFilterOptions[0]!
              }
              onChange={({ detail }) =>
                setSelectedStatus(detail.selectedOption)
              }
              options={statusFilterOptions}
              ariaLabel={t("Filter by status")}
              expandToViewport
            />
          </SpaceBetween>
        }
        pagination={<Pagination {...paginationProps} openEnd={hasNextPage} />}
        preferences={
          <CollectionPreferences
            title={t("Preferences")}
            confirmLabel={t("Confirm")}
            cancelLabel={t("Cancel")}
            preferences={preferences}
            onConfirm={({ detail }) => setPreferences(detail)}
            pageSizePreference={{
              title: t("Page size"),
              options: PAGE_SIZE_OPTIONS.map((option) => ({
                ...option,
                label: t(option.label),
              })),
            }}
            wrapLinesPreference={{
              label: t("Wrap lines"),
              description: t("Wrap long text to multiple lines."),
            }}
            stripedRowsPreference={{
              label: t("Striped rows"),
              description: t("Alternate row background."),
            }}
            contentDensityPreference={{
              label: t("Density"),
              description: t("Use compact density for scanning."),
            }}
            contentDisplayPreference={{
              title: t("Column preferences"),
              description: t("Customize column visibility and order."),
              options: COLUMNS.map((c) => ({
                id: c.id,
                label: t(c.label),
                alwaysVisible: c.alwaysVisible,
              })),
            }}
          />
        }
      />
      {showDeleteConfirm && selected[0] && (
        <Modal
          visible={showDeleteConfirm}
          onDismiss={() => {
            setShowDeleteConfirm(false);
            setDeleteConfirmText("");
          }}
          header={t("Delete namespace “{name}”?", {
            name: selected[0].name ?? "—",
          })}
          footer={
            <SpaceBetween direction="horizontal" size="xs">
              <Button
                onClick={() => {
                  setShowDeleteConfirm(false);
                  setDeleteConfirmText("");
                }}
              >
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                loading={deleteNamespace.isPending || agentAccess.isPending}
                disabled={
                  deleteNamespace.isPending ||
                  agentAccess.isPending ||
                  deleteConfirmText !== selected[0].name
                }
                onClick={async () => {
                  const ns = selected[0];
                  if (!ns?.namespaceId) return;
                  // Deleting a namespace closes it to agents: first the same request
                  // the "close" button sends. When it does not succeed the deletion
                  // goes on, and once the namespace is being deleted the page says
                  // that the opening was not closed. A deletion that fails says
                  // nothing of a deleted namespace: there is none.
                  const closed = await agentAccess.close();
                  setAgentAccessNotClosed(false);
                  deleteNamespace.mutate(
                    { namespaceId: ns.namespaceId },
                    {
                      onSuccess: () => {
                        setAgentAccessNotClosed(!closed);
                        setShowDeleteConfirm(false);
                        setDeleteConfirmText("");
                      },
                      onError: (e) => {
                        setShowDeleteConfirm(false);
                        setDeleteConfirmText("");
                        const blocked = parseBlockers(e);
                        if (blocked) {
                          setDeleteError(
                            blocked.blockers.length > 0
                              ? `Cannot delete "${ns.name}": ${blocked.blockers.join(", ")}. Wait for these operations to finish and try again.`
                              : blocked.message,
                          );
                        } else {
                          setDeleteError(
                            `Delete failed: ${e instanceof Error ? e.message : String(e)}`,
                          );
                        }
                      },
                    },
                  );
                }}
              >
                {t("Delete")}
              </Button>
            </SpaceBetween>
          }
        >
          <SpaceBetween size="m">
            <Alert type="warning" header={t("This action cannot be undone")}>
              <b>{selected[0].name}</b>:{" "}
              {t(
                "Deleting this namespace permanently removes all of its resources:",
              )}
              <ul>
                <li>{t("All data sources and their discovered metadata")}</li>
                <li>{t("All metric definitions")}</li>
                <li>
                  {t("All ontology data (classes, properties, induced graphs)")}
                </li>
                <li>
                  {t("Role and permission grants scoped to this namespace")}
                </li>
                <li>{t("The Athena workgroup and DataZone project")}</li>
              </ul>
              {t(
                "Deletion runs in the background. The namespace remains in Deleting status until it completes, and deleted data cannot be recovered.",
              )}
            </Alert>
            <AgentAccessDeletionNote
              namespaceId={selected[0].namespaceId ?? ""}
            />
            <FormField
              label={t("Type “{name}” to confirm", {
                name: selected[0].name ?? "—",
              })}
            >
              <Input
                value={deleteConfirmText}
                onChange={({ detail }) => setDeleteConfirmText(detail.value)}
                placeholder={selected[0].name}
              />
            </FormField>
          </SpaceBetween>
        </Modal>
      )}
    </SpaceBetween>
  );
};
