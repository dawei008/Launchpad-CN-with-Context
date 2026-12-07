// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * One stored query (route /query-history/:namespaceId/:requestId): summary,
 * step timeline, generated statements and the step list.
 *
 * Fields the viewer's role may not see are absent from the response and named
 * in `withheld`; the page says so instead of showing an empty value.
 */
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { GetQueryTraceResponse } from "@app-types";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useQueryTrace } from "@api-hooks/use-query-traces";
import { QueryTraceAsker } from "@components/QueryTraceAsker";
import { TraceTimeline } from "@components/TraceTimeline";
import {
  answeredByColor,
  callerRefItems,
  answeredByLabel,
  describeQueryTraceError,
  entryLabel,
  modeLabel,
  queryStatusLabel,
  queryStatusType,
  withheldLabel,
} from "@utils/query-trace-labels";
import {
  QUERY_HISTORY_PATH,
  QUERY_TRACE_TS_PARAM,
} from "@utils/query-trace-paths";
import { formatMs } from "@utils/trace-timeline";
import { useAppI18n } from "../i18n/LocaleProvider";
import { formatApiTime } from "../../lib/timestamps";
import { isRetryable } from "../services/query-traces";
import "@components/Chat/chat.css";
import "./pages.css";
import { TraceTable } from "./TraceDetail";

function HiddenForRole() {
  const { t } = useAppI18n();
  return (
    <StatusIndicator type="info">{t("Hidden for your role")}</StatusIndicator>
  );
}

export function QueryTraceDetail() {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const { namespaceId, requestId } = useParams<{
    namespaceId: string;
    requestId: string;
  }>();
  // Present when the page was opened from a list row: it names that row
  // among records that share the request id.
  const ts = useSearchParams()[0].get(QUERY_TRACE_TS_PARAM) ?? undefined;
  const { data, loading, error, retry } = useQueryTrace(
    namespaceId,
    requestId,
    ts,
  );

  useBreadcrumbTrail([
    { text: t("Serve") },
    { text: t("Query history"), href: QUERY_HISTORY_PATH },
    {
      text: requestId
        ? t("Query {requestId}", { requestId })
        : t("Query detail"),
    },
  ]);

  const back = (
    <Button
      iconName="arrow-left"
      onClick={() => navigate(QUERY_HISTORY_PATH)}
      data-testid="query-trace-back"
    >
      {t("Back to query history")}
    </Button>
  );

  if (!data) {
    return (
      <SpaceBetween size="l">
        <Header variant="h1" actions={back}>
          {t("Query detail")}
        </Header>
        <Container>
          {/* Always in the page, so an error is announced when it appears. */}
          <div aria-live="polite">
            {loading || !error ? (
              <StatusIndicator type="loading">
                {t("Loading query {id}...", { id: requestId ?? t("unknown") })}
              </StatusIndicator>
            ) : (
              <SpaceBetween size="s">
                <StatusIndicator type="error" data-testid="query-trace-error">
                  {describeQueryTraceError(error, t)}
                </StatusIndicator>
                {isRetryable(error) && (
                  <Button onClick={retry} iconName="refresh">
                    {t("Retry")}
                  </Button>
                )}
              </SpaceBetween>
            )}
          </div>
        </Container>
      </SpaceBetween>
    );
  }

  return (
    <SpaceBetween size="l">
      <Header variant="h1" actions={back}>
        {t("Query detail")}
      </Header>
      <QueryTraceView response={data} />
    </SpaceBetween>
  );
}

/** The record itself; split from the page so it renders without a fetch. */
export function QueryTraceView({
  response,
}: {
  response: GetQueryTraceResponse;
}) {
  const { t, locale } = useAppI18n();
  const { trace, withheld, sameRequestIdCount } = response;
  const hidden = new Set(withheld);
  const answered = trace.answeredBy !== "none";
  // A denied query's steps are stored with name, status and timing only
  // (contract §6), and `withheld` does not mention them.
  const detailNotStored = trace.status === "denied";
  const restated =
    typeof trace.interpretedQuestion === "string"
      ? trace.interpretedQuestion.trim()
      : "";

  return (
    <SpaceBetween size="l">
      {/* Serve sends the count only when the record was opened by request id
          alone (no `ts`), and then the record is the newest of them. */}
      {typeof sameRequestIdCount === "number" && sameRequestIdCount > 1 && (
        <Alert type="info" data-testid="query-trace-same-id">
          {t(
            "{count} records share this request ID. This is the newest; open another from the query list.",
            { count: sameRequestIdCount },
          )}
        </Alert>
      )}
      {withheld.length > 0 && (
        <Alert type="info" data-testid="query-trace-withheld">
          {t("Hidden for your role: {parts}.", {
            parts: withheld.map((w) => withheldLabel(w, t)).join(", "),
          })}{" "}
          {t(
            "These parts exist in the stored record; your current role in this namespace does not include them.",
          )}
        </Alert>
      )}
      {trace.truncated && (
        <Alert type="warning" data-testid="query-trace-truncated">
          {typeof trace.originalStepCount === "number"
            ? t(
                "This record was cut to fit the storage limit: {kept} of {recorded} steps are kept, and details or long texts may be shortened or missing.",
                {
                  kept: trace.steps.length,
                  recorded: trace.originalStepCount,
                },
              )
            : t(
                "This record was cut to fit the storage limit: details or long texts may be shortened or missing.",
              )}
        </Alert>
      )}
      {detailNotStored && (
        <Alert type="info" data-testid="query-trace-denied-note">
          {t(
            "Step details are not stored for a query that was denied, for any viewer.",
          )}
        </Alert>
      )}
      {trace.partial && (
        <Alert type="info" data-testid="query-trace-partial">
          {t(
            "Deep Reasoning ran out of time and answered from what it had gathered.",
          )}
        </Alert>
      )}

      <Container header={<Header variant="h2">{t("Summary")}</Header>}>
        <SpaceBetween size="m">
          <KeyValuePairs
            items={[
              {
                label: t("Question"),
                value: (
                  <span className="coa-preserve-newlines">
                    {trace.question}
                  </span>
                ),
              },
              // A follow-up: what it was restated as before it was answered.
              // Only on a record that has it; hidden for a role that may not
              // read what the earlier turns said.
              ...(hidden.has("interpretedQuestion") || restated
                ? [
                    {
                      label: t("Restated question"),
                      value: hidden.has("interpretedQuestion") ? (
                        <HiddenForRole />
                      ) : (
                        <span
                          className="coa-preserve-newlines"
                          data-testid="query-trace-restated"
                        >
                          {restated}
                        </span>
                      ),
                    },
                  ]
                : []),
              {
                label: t("Answer preview"),
                value:
                  hidden.has("answerPreview") || hidden.has("rowCount") ? (
                    <HiddenForRole />
                  ) : trace.answerPreview ? (
                    <span
                      className="coa-preserve-newlines"
                      data-testid="query-trace-answer"
                    >
                      {trace.answerPreview}
                    </span>
                  ) : answered ? (
                    // An answer of rows has no words to keep the start of. The
                    // record keeps how many rows it was, never the rows.
                    <span data-testid="query-trace-answer">
                      {trace.rowCount !== undefined
                        ? t(
                            "{count} row(s) of results. The record does not keep result data.",
                            { count: trace.rowCount },
                          )
                        : t(
                            "The answer was rows of results, which the record does not keep.",
                          )}
                    </span>
                  ) : (
                    t("No answer")
                  ),
              },
            ]}
          />
          <ColumnLayout columns={3} variant="text-grid">
            <KeyValuePairs
              items={[
                {
                  label: t("Status"),
                  value: (
                    <StatusIndicator type={queryStatusType(trace.status)}>
                      {queryStatusLabel(trace.status, t)}
                    </StatusIndicator>
                  ),
                },
                ...(trace.errorType
                  ? [{ label: t("Error type"), value: trace.errorType }]
                  : []),
                {
                  label: t("Answered by"),
                  value: answered ? (
                    <Badge color={answeredByColor(trace.answeredBy)}>
                      {answeredByLabel(trace.answeredBy, t)}
                    </Badge>
                  ) : (
                    t("No answer")
                  ),
                },
                { label: t("Mode"), value: modeLabel(trace.mode, t) },
              ]}
            />
            <KeyValuePairs
              items={[
                {
                  label: t("Total time"),
                  value: formatMs(trace.totalMs, locale),
                },
                {
                  label: t("Started"),
                  value: formatApiTime(trace.ts, locale) ?? "",
                },
                { label: t("Steps"), value: String(trace.steps.length) },
                ...(trace.expiresAt
                  ? [
                      {
                        label: t("Kept until"),
                        value: formatApiTime(trace.expiresAt, locale) ?? "",
                      },
                    ]
                  : []),
              ]}
            />
            <KeyValuePairs
              items={[
                { label: t("Entry"), value: entryLabel(trace.entry, t) },
                {
                  label: t("Asked by"),
                  value: <QueryTraceAsker asker={trace} />,
                },
                { label: t("Request ID"), value: trace.requestId },
                ...(trace.sessionId
                  ? [{ label: t("Session ID"), value: trace.sessionId }]
                  : []),
                ...callerRefItems(trace.callerRef, t),
              ]}
            />
          </ColumnLayout>
        </SpaceBetween>
      </Container>

      <Container
        header={
          <Header
            variant="h2"
            description={t(
              "When each step ran, on one time axis from the start of the query to its end.",
            )}
          >
            {t("Timeline")}
          </Header>
        }
      >
        <TraceTimeline
          steps={trace.steps}
          totalMs={trace.totalMs}
          mode={trace.mode}
          answeredBy={trace.answeredBy}
        />
      </Container>

      {(trace.sql ||
        trace.sparql ||
        hidden.has("sql") ||
        hidden.has("sparql")) && (
        <Container
          header={<Header variant="h2">{t("Generated statements")}</Header>}
        >
          <SpaceBetween size="s">
            {(trace.sparql || hidden.has("sparql")) && (
              <Statement
                name="SPARQL"
                text={trace.sparql}
                testId="query-trace-sparql"
              />
            )}
            {(trace.sql || hidden.has("sql")) && (
              <Statement name="SQL" text={trace.sql} testId="query-trace-sql" />
            )}
          </SpaceBetween>
        </Container>
      )}

      <TraceTable
        trace={trace.steps}
        wrapDetail
        hideDetail={hidden.has("steps.detail") || detailNotStored}
      />
    </SpaceBetween>
  );
}

function Statement({
  name,
  text,
  testId,
}: {
  name: string;
  text: string | undefined;
  testId: string;
}) {
  return (
    <Box data-testid={testId}>
      <Box variant="small" fontWeight="bold" padding={{ bottom: "xxs" }}>
        {name}
      </Box>
      {text ? (
        <Box variant="code">
          <pre className="coa-code-block">{text}</pre>
        </Box>
      ) : (
        <div>
          <HiddenForRole />
        </div>
      )}
    </Box>
  );
}
