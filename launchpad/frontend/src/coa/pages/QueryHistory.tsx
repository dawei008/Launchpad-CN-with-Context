// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Query history (route /query-history): the stored queries of the current
 * namespace, newest first, for platform admins and the namespace's owners and
 * maintainers. A deployment with the feature off answers with an error the page says.
 */
import { useCallback, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import Container from "@cloudscape-design/components/container";
import DateRangePicker, {
  type DateRangePickerProps,
} from "@cloudscape-design/components/date-range-picker";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Link from "@cloudscape-design/components/link";
import Select, { type SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import {
  QUERY_TRACE_ANSWERED_BY,
  QUERY_TRACE_ENTRIES,
  QUERY_TRACE_STATUSES,
  type QueryTraceAnsweredBy,
  type QueryTraceEntry,
  type QueryTraceFilters,
  type QueryTraceStatus,
  type QueryTraceSummary,
} from "@app-types";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import {
  useQueryTraceList,
  useQueryTraceScopeState,
} from "@api-hooks/use-query-traces";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { QueryTraceAsker } from "@components/QueryTraceAsker";
import {
  answeredByColor,
  answeredByLabel,
  describeQueryTraceError,
  entryLabel,
  queryStatusLabel,
  queryStatusType,
} from "@utils/query-trace-labels";
import { DEFAULT_TIME_RANGE, resolveTimeRange } from "@utils/query-trace-range";
import { queryTraceDetailPath } from "@utils/query-trace-paths";
import { formatMs } from "@utils/trace-timeline";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";
import { formatApiTime } from "../../lib/timestamps";
import "./pages.css";
import { isRetryable, QUESTION_CONTAINS_MAX } from "../services/query-traces";

const ALL = "";
// A question can be 4,000 characters; the list shows its start, wrapped, and
// the detail page shows all of it.
const QUESTION_PREVIEW = 200;

interface FilterDraft {
  range: DateRangePickerProps.Value;
  entry: QueryTraceEntry | typeof ALL;
  answeredBy: QueryTraceAnsweredBy | typeof ALL;
  status: QueryTraceStatus | typeof ALL;
  question: string;
  mine: boolean;
}

const INITIAL_DRAFT: FilterDraft = {
  range: DEFAULT_TIME_RANGE,
  entry: ALL,
  answeredBy: ALL,
  status: ALL,
  question: "",
  mine: false,
};

/** The request filters for a draft, with the time range resolved against `now`. */
export function filtersFromDraft(
  draft: FilterDraft,
  now: Date,
): QueryTraceFilters {
  const range = resolveTimeRange(draft.range, now);
  const question = draft.question.trim();
  return {
    ...(range ?? {}),
    ...(draft.entry ? { entry: draft.entry } : {}),
    ...(draft.answeredBy ? { answeredBy: draft.answeredBy } : {}),
    ...(draft.status ? { status: draft.status } : {}),
    ...(question ? { questionContains: question } : {}),
    ...(draft.mine ? { mine: true } : {}),
  };
}

function options<T extends string>(
  values: readonly T[],
  label: (value: T, t: AppTranslate) => string,
  t: AppTranslate,
): SelectProps.Option[] {
  return [
    { value: ALL, label: t("All") },
    ...values.map((value) => ({ value, label: label(value, t) })),
  ];
}

function selected(
  list: SelectProps.Option[],
  value: string,
): SelectProps.Option {
  return list.find((o) => o.value === value) ?? list[0];
}

function preview(question: string): string {
  return question.length > QUESTION_PREVIEW
    ? `${question.slice(0, QUESTION_PREVIEW)}…`
    : question;
}

export function QueryHistory() {
  const { t, locale } = useAppI18n();
  const navigate = useNavigate();
  const {
    namespaceId,
    current,
    isLoading: namespaceLoading,
  } = useCurrentNamespace();
  const namespaceName = current?.displayName ?? current?.name ?? namespaceId;

  useBreadcrumbTrail([{ text: t("Serve") }, { text: t("Query history") }]);

  const [draft, setDraft] = useState<FilterDraft>(INITIAL_DRAFT);
  // The filters of the list on screen. Replaced (never mutated) on every
  // apply, which starts the list over.
  const [applied, setApplied] = useState<FilterDraft>(INITIAL_DRAFT);
  // Called by the list each time it starts over (apply, Refresh, Retry, a
  // namespace switch), so a relative range always ends at the clock of that
  // moment; an absolute range stays as typed. The result is kept for the
  // further pages of that list.
  const makeFilters = useCallback(
    () => filtersFromDraft(applied, new Date()),
    [applied],
  );

  // What the caller may see here, from the answer the navigation already
  // asked for: everybody's queries of the namespace, or their own (scope
  // "own": serve reads that person's records and nothing else). If the
  // question fails, the list is asked anyway and says the scope itself.
  const access = useQueryTraceScopeState(namespaceId, true);

  const list = useQueryTraceList(
    namespaceId,
    makeFilters,
    access.settled,
  );
  const ownOnly = (list.scope ?? access.scope) === "own";

  const questionTooLong = draft.question.trim().length > QUESTION_CONTAINS_MAX;

  const apply = useCallback((next: FilterDraft) => {
    setDraft(next);
    if (next.question.trim().length > QUESTION_CONTAINS_MAX) return;
    setApplied({ ...next });
  }, []);

  // Refresh loads the list on screen again: the applied filters, not text
  // still being typed (which may be too long to send and says so itself).
  const refresh = useCallback(() => setApplied((prev) => ({ ...prev })), []);

  const entryOptions = useMemo(
    () => options(QUERY_TRACE_ENTRIES, entryLabel, t),
    [t],
  );
  const answeredByOptions = useMemo(
    () => options(QUERY_TRACE_ANSWERED_BY, answeredByLabel, t),
    [t],
  );
  const statusOptions = useMemo(
    () => options(QUERY_TRACE_STATUSES, queryStatusLabel, t),
    [t],
  );

  const retentionDays = list.retentionDays;
  const relativeOptions = useMemo<DateRangePickerProps.RelativeOption[]>(
    () => [
      { key: "last-hour", amount: 1, unit: "hour", type: "relative" },
      { ...DEFAULT_TIME_RANGE, key: "last-24-hours" },
      { key: "last-7-days", amount: 7, unit: "day", type: "relative" },
      ...(retentionDays && retentionDays > 7
        ? [
            {
              key: "retention",
              amount: retentionDays,
              unit: "day" as const,
              type: "relative" as const,
            },
          ]
        : []),
    ],
    [retentionDays],
  );

  const showAsker = list.scope === "namespace";

  const columns = useMemo<TableProps.ColumnDefinition<QueryTraceSummary>[]>(
    () => [
      {
        id: "time",
        // Shown in the browser's time zone; records are filed in UTC.
        header: t("Time (local)"),
        cell: (item) => formatApiTime(item.ts, locale) ?? "",
      },
      {
        id: "entry",
        header: t("Entry"),
        cell: (item) => entryLabel(item.entry, t),
      },
      ...(showAsker
        ? [
            {
              id: "asker",
              header: t("Asked by"),
              cell: (item: QueryTraceSummary) => (
                <QueryTraceAsker asker={item} />
              ),
            },
          ]
        : []),
      {
        id: "question",
        header: t("Question"),
        isRowHeader: true,
        // Keeps the question readable on a narrow window, where the table
        // scrolls sideways instead of squeezing this column to a sliver.
        minWidth: 260,
        cell: (item) => (
          <span title={item.question} className="coa-break-anywhere">
            <Link
              href={queryTraceDetailPath(
                item.namespaceId,
                item.requestId,
                item.ts,
              )}
              onFollow={(e) => {
                e.preventDefault();
                navigate(
                  queryTraceDetailPath(
                    item.namespaceId,
                    item.requestId,
                    item.ts,
                  ),
                );
              }}
            >
              {preview(item.question)}
            </Link>
          </span>
        ),
      },
      {
        id: "answeredBy",
        header: t("Answered by"),
        cell: (item) =>
          item.answeredBy === "none" ? (
            "—"
          ) : (
            <Badge color={answeredByColor(item.answeredBy)}>
              {answeredByLabel(item.answeredBy, t)}
            </Badge>
          ),
      },
      {
        id: "status",
        header: t("Status"),
        cell: (item) => (
          <SpaceBetween size="xs" direction="horizontal">
            <StatusIndicator
              type={queryStatusType(item.status)}
              wrapText={false}
            >
              {queryStatusLabel(item.status, t)}
            </StatusIndicator>
            {item.partial && <Badge color="grey">{t("Partial")}</Badge>}
          </SpaceBetween>
        ),
      },
      {
        id: "totalMs",
        header: t("Total time"),
        cell: (item) => (
          <span style={{ whiteSpace: "nowrap" }}>
            {formatMs(item.totalMs, locale)}
          </span>
        ),
      },
    ],
    [t, locale, showAsker, navigate],
  );

  if (!namespaceId) {
    return (
      <Container header={<Header variant="h1">{t("Query history")}</Header>}>
        {namespaceLoading ? (
          <StatusIndicator type="loading">{t("Loading")}</StatusIndicator>
        ) : (
          <Box color="text-body-secondary">
            {t("Please select or create a namespace first.")}
          </Box>
        )}
      </Container>
    );
  }

  if (!access.settled) {
    return (
      <Container header={<Header variant="h1">{t("Query history")}</Header>}>
        <StatusIndicator type="loading">
          {t("Checking your access")}
        </StatusIndicator>
      </Container>
    );
  }

  const searching = list.nextToken !== null;
  // Whether anything but the time range narrows the list on screen.
  const filtered =
    applied.entry !== ALL ||
    applied.answeredBy !== ALL ||
    applied.status !== ALL ||
    applied.question.trim() !== "";
  const empty = list.loaded && !list.error && list.items.length === 0;

  return (
    <SpaceBetween size="l">
      <Header
        variant="h1"
        description={
          ownOnly
            ? t("Your questions in namespace {name}, newest first.", {
                name: namespaceName,
              })
            : t("Queries answered for namespace {name}, newest first.", {
                name: namespaceName,
              })
        }
        actions={
          <Button
            iconName="refresh"
            onClick={refresh}
            disabled={list.loading}
            data-testid="query-history-refresh"
          >
            {t("Refresh")}
          </Button>
        }
      >
        {t("Query history")}
      </Header>

      {ownOnly && (
        <Alert type="info" data-testid="query-history-own-note">
          {t(
            "These are the questions you asked in this namespace. The queries of everyone in it are for platform administrators and its owners and maintainers.",
          )}
        </Alert>
      )}

      <Container>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            apply(draft);
          }}
        >
          <SpaceBetween size="m">
            <SpaceBetween size="m" direction="horizontal">
              <FormField label={t("Time range")}>
                <DateRangePicker
                  value={draft.range}
                  onChange={({ detail }) => {
                    if (detail.value) apply({ ...draft, range: detail.value });
                  }}
                  relativeOptions={relativeOptions}
                  customRelativeRangeUnits={["minute", "hour", "day", "week"]}
                  isValidRange={(range) =>
                    range && resolveTimeRange(range, new Date())
                      ? { valid: true }
                      : {
                          valid: false,
                          errorMessage: t(
                            "Choose a start that is not after the end.",
                          ),
                        }
                  }
                  placeholder={t("Filter by a time range")}
                  showClearButton={false}
                  getTimeOffset={(date) => -date.getTimezoneOffset()}
                />
              </FormField>
              <FormField label={t("Entry")}>
                <Select
                  selectedOption={selected(entryOptions, draft.entry)}
                  options={entryOptions}
                  onChange={({ detail }) =>
                    apply({
                      ...draft,
                      entry: (detail.selectedOption.value ??
                        ALL) as FilterDraft["entry"],
                    })
                  }
                  data-testid="query-history-entry"
                />
              </FormField>
              <FormField label={t("Answered by")}>
                <Select
                  selectedOption={selected(answeredByOptions, draft.answeredBy)}
                  options={answeredByOptions}
                  onChange={({ detail }) =>
                    apply({
                      ...draft,
                      answeredBy: (detail.selectedOption.value ??
                        ALL) as FilterDraft["answeredBy"],
                    })
                  }
                  data-testid="query-history-answered-by"
                />
              </FormField>
              <FormField label={t("Status")}>
                <Select
                  selectedOption={selected(statusOptions, draft.status)}
                  options={statusOptions}
                  onChange={({ detail }) =>
                    apply({
                      ...draft,
                      status: (detail.selectedOption.value ??
                        ALL) as FilterDraft["status"],
                    })
                  }
                  data-testid="query-history-status"
                />
              </FormField>
            </SpaceBetween>
            <SpaceBetween size="m" direction="horizontal" alignItems="end">
              <FormField
                label={t("Question contains")}
                description={t(
                  "Matches part of the question as typed, ignoring case.",
                )}
                errorText={
                  questionTooLong
                    ? t("Enter at most {max} characters.", {
                        max: QUESTION_CONTAINS_MAX,
                      })
                    : undefined
                }
              >
                <Input
                  type="search"
                  value={draft.question}
                  onChange={({ detail }) =>
                    setDraft({ ...draft, question: detail.value })
                  }
                  data-testid="query-history-question"
                />
              </FormField>
              <Button
                formAction="submit"
                disabled={questionTooLong}
                data-testid="query-history-search"
              >
                {t("Search")}
              </Button>
              {!ownOnly && (
                <Box padding={{ bottom: "xs" }}>
                  <Checkbox
                    checked={draft.mine}
                    onChange={({ detail }) =>
                      apply({ ...draft, mine: detail.checked })
                    }
                    data-testid="query-history-mine"
                  >
                    {t("Only my queries")}
                  </Checkbox>
                </Box>
              )}
            </SpaceBetween>
          </SpaceBetween>
        </form>
      </Container>

      {/* Always in the page, so a screen reader announces an error when it
          appears. */}
      <div aria-live="polite">
        {list.error && (
          <Alert
            type="error"
            data-testid="query-history-error"
            action={
              isRetryable(list.error) ? (
                <Button onClick={list.nextToken ? list.loadMore : list.reload}>
                  {t("Retry")}
                </Button>
              ) : undefined
            }
          >
            {describeQueryTraceError(list.error, t)}
          </Alert>
        )}
      </div>

      <Table<QueryTraceSummary>
        variant="container"
        contentDensity="compact"
        items={list.items}
        columnDefinitions={columns}
        trackBy="requestId"
        loading={list.loading}
        loadingText={t("Loading queries")}
        wrapLines
        ariaLabels={{ tableLabel: t("Query history") }}
        header={
          <Header
            variant="h2"
            counter={list.loaded ? `(${list.items.length})` : undefined}
          >
            {t("Queries")}
          </Header>
        }
        empty={
          list.error ? (
            <Box textAlign="center" color="text-body-secondary">
              {t("The list could not be loaded.")}
            </Box>
          ) : searching ? (
            <Box textAlign="center" data-testid="query-history-still-searching">
              {t(
                "No match in the {count} records searched so far. The search is not finished.",
                { count: list.scanned },
              )}
            </Box>
          ) : (
            <Box
              textAlign="center"
              color="text-body-secondary"
              data-testid="query-history-empty"
            >
              {!empty
                ? t("Loading queries")
                : ownOnly && !filtered
                  ? t(
                      "You have asked nothing in this namespace in this time range. Ask a question in the Playground and it will be listed here.",
                    )
                  : t("No queries match in this time range.")}
            </Box>
          )
        }
        footer={
          list.loaded ? (
            <SpaceBetween size="m" direction="horizontal" alignItems="center">
              {searching && (
                <Button
                  onClick={list.loadMore}
                  loading={list.loadingMore}
                  data-testid="query-history-more"
                >
                  {list.items.length === 0
                    ? t("Keep searching")
                    : t("Load more")}
                </Button>
              )}
              <Box
                color="text-body-secondary"
                data-testid="query-history-summary"
              >
                {t("{shown} shown, {scanned} records read.", {
                  shown: list.items.length,
                  scanned: list.scanned,
                })}{" "}
                {searching
                  ? t("More records remain in this time range.")
                  : t("End of this time range.")}{" "}
                {retentionDays
                  ? t("Records are kept for {days} days.", {
                      days: retentionDays,
                    })
                  : ""}
              </Box>
            </SpaceBetween>
          ) : undefined
        }
      />
    </SpaceBetween>
  );
}
