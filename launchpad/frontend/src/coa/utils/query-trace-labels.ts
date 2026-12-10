// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Human labels for the enumerations of the query trace history contract (§8),
 * and the text shown for each of its errors (§7). A value this build does not
 * know is shown raw.
 */
import type { StatusIndicatorProps } from "@cloudscape-design/components/status-indicator";
import type { QueryTraceCallerRef } from "@app-types";
import type { AppMessage } from "../i18n/appMessages";
import type { AppTranslate } from "../i18n/LocaleProvider";
import type { QueryTraceError } from "../services/query-traces";

const ENTRY_LABELS: Readonly<Record<string, AppMessage>> = {
  playground: "Playground",
  mcp: "MCP",
  // through a service runtime of the MCP endpoint: an Agent asking for the signed-in person named as the
  // asker (a call without the person's token is refused there), not a service identity's own query
  "mcp-service": "MCP (an Agent, as the asker)",
  api: "REST API",
};

const ANSWERED_BY_LABELS: Readonly<Record<string, AppMessage>> = {
  tier1: "Tier 1 — Metric Match",
  "tier2-sql": "Tier 2 — NL→SQL",
  "tier2-vkg": "Tier 2 — VKG (Ontop)",
  "tier2-sparql": "Tier 2 — NL→SPARQL (graph)",
  tier3: "Tier 3 — Knowledge Retrieval",
  "deep-reasoning": "Deep Reasoning",
  none: "No answer",
};

const STATUS_LABELS: Readonly<Record<string, AppMessage>> = {
  ok: "Answered",
  no_result: "No result",
  denied: "Denied",
  timeout: "Timed out",
  error: "Error",
  cancelled: "Cancelled",
};

const MODE_LABELS: Readonly<Record<string, AppMessage>> = {
  standard: "Standard",
  "deep-reasoning": "Deep Reasoning",
};

const WITHHELD_LABELS: Readonly<Record<string, AppMessage>> = {
  "steps.detail": "step details",
  // of a failed execute step; not given to a viewer whose grant restricts tables or columns
  "steps.engineText": "the database's message about a failed statement, and the statement",
  sql: "generated SQL",
  sparql: "generated SPARQL",
  answerPreview: "answer preview",
  rowCount: "row count",
  // what a follow-up was restated as; quotes the earlier turns of the session
  interpretedQuestion: "restated question",
};

function lookup(
  table: Readonly<Record<string, AppMessage>>,
  value: string,
  t: AppTranslate,
): string {
  return Object.prototype.hasOwnProperty.call(table, value)
    ? t(table[value])
    : value;
}

export function entryLabel(entry: string, t: AppTranslate): string {
  return lookup(ENTRY_LABELS, entry, t);
}

export function answeredByLabel(answeredBy: string, t: AppTranslate): string {
  return lookup(ANSWERED_BY_LABELS, answeredBy, t);
}

export function queryStatusLabel(status: string, t: AppTranslate): string {
  return lookup(STATUS_LABELS, status, t);
}

export function modeLabel(mode: string, t: AppTranslate): string {
  return lookup(MODE_LABELS, mode, t);
}

export function withheldLabel(part: string, t: AppTranslate): string {
  return lookup(WITHHELD_LABELS, part, t);
}

/**
 * The caller's own reference as rows for the detail page: the calling agent,
 * its conversation and the turn, each only when the record has it. The labels
 * say the values are the caller's word: nothing verified them.
 */
export function callerRefItems(
  callerRef: QueryTraceCallerRef | undefined,
  t: AppTranslate,
): { label: string; value: string }[] {
  if (!callerRef) return [];
  const { agentId, sessionId, turn } = callerRef;
  return [
    ...(agentId
      ? [{ label: t("Calling agent (self-reported)"), value: agentId }]
      : []),
    ...(sessionId
      ? [{ label: t("Caller's conversation"), value: sessionId }]
      : []),
    // A number or the caller's opaque id of the turn; 0 is a turn too.
    ...(turn !== undefined && turn !== ""
      ? [{ label: t("Caller's turn"), value: String(turn) }]
      : []),
  ];
}

/** Indicator for a query's status; the label carries the meaning, not the colour. */
export function queryStatusType(status: string): StatusIndicatorProps.Type {
  switch (status) {
    case "ok":
      return "success";
    case "timeout":
      return "warning";
    case "denied":
    case "error":
      return "error";
    case "no_result":
    case "cancelled":
      return "stopped";
    default:
      return "info";
  }
}

/** Badge colour of the answering tier, as on the Trace detail page. */
export function answeredByColor(
  answeredBy: string,
): "green" | "blue" | "grey" | "severity-low" {
  if (answeredBy === "deep-reasoning") return "severity-low";
  if (answeredBy === "tier1") return "green";
  if (answeredBy.startsWith("tier2")) return "blue";
  return "grey";
}

/** The text shown for a failed call. The server's message is never shown. */
export function describeQueryTraceError(
  error: QueryTraceError,
  t: AppTranslate,
): string {
  switch (error.kind) {
    case "validation":
      if (error.field === "nextToken") {
        return t(
          "This position in the list is no longer valid. Refresh the list.",
        );
      }
      return error.field
        ? t("The request was not accepted: {field} is not valid.", {
            field: error.field,
          })
        : t("The request was not accepted.");
    case "unauthorized":
      return t("Your session has expired. Sign in again.");
    case "forbidden":
      return t(
        "You do not have access to the query history of this namespace.",
      );
    case "namespace-not-found":
      return t("This namespace does not exist.");
    case "not-found":
      return t(
        "This query record does not exist, has expired, or is not visible to you.",
      );
    case "disabled":
      return t("Query history is turned off in this deployment.");
    case "unavailable":
      return t("Query history could not be read. Try again.");
    case "transport":
      return t("The server could not be reached. Try again.");
    case "not-configured":
      return t("Query endpoint not configured.");
    default:
      return t("The server returned an unexpected response.");
  }
}
