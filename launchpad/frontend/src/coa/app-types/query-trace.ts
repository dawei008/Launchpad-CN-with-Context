// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Shapes of the query trace history actions of serve (`listQueryTraces`,
 * `getQueryTrace`). The contract is docs/cn/interfaces/query-trace-history.md;
 * section numbers below refer to it.
 */

/** §8.1 */
export const QUERY_TRACE_ENTRIES = [
  "playground",
  "mcp",
  "mcp-service",
  "api",
] as const;
export type QueryTraceEntry = (typeof QUERY_TRACE_ENTRIES)[number];

/** §8.2 */
export const QUERY_TRACE_ANSWERED_BY = [
  "tier1",
  "tier2-sql",
  "tier2-vkg",
  "tier2-sparql",
  "tier3",
  "deep-reasoning",
  "none",
] as const;
export type QueryTraceAnsweredBy = (typeof QUERY_TRACE_ANSWERED_BY)[number];

/** §8.3 */
export const QUERY_TRACE_STATUSES = [
  "ok",
  "no_result",
  "denied",
  "timeout",
  "error",
  "cancelled",
] as const;
export type QueryTraceStatus = (typeof QUERY_TRACE_STATUSES)[number];

/**
 * §6: what the caller may see in the namespace. `"own"` callers have no list
 * in v1: serve answers them with an empty page whatever the filters, and they
 * open their own record from the Playground.
 */
export type QueryTraceScope = "namespace" | "own";

/** §8.6: the closing marker of a query that ended without an answer. */
export const QUERY_ABORTED_STEP = "query.aborted";

/**
 * §5.4: what the calling system said about its own side of the query (for
 * Launchpad: the agent, its conversation and the turn). Self-reported by the
 * caller and for display only: a label, never proof of who asked.
 */
export interface QueryTraceCallerRef {
  agentId?: string;
  sessionId?: string;
  /** The turn's number, or the caller's opaque id of the turn when it numbers
   *  nothing (the Launchpad console sends an id). */
  turn?: number | string;
}

/**
 * A summary row (§4.2). The enum fields are typed as strings: a value this
 * build does not know (a later server) is shown raw instead of being dropped.
 */
export interface QueryTraceSummary {
  requestId: string;
  namespaceId: string;
  ts: string;
  entry: string;
  mode: string;
  answeredBy: string;
  status: string;
  totalMs: number;
  stepCount: number;
  truncated: boolean;
  question: string;
  errorType?: string;
  partial?: boolean;
  sessionId?: string;
  principal?: string;
  principalLabel?: string;
  /** Present only when the query carried one. */
  callerRef?: QueryTraceCallerRef;
}

/** A stored step (§5.3): the live trace step plus `atMs`. */
export interface QueryTraceStep {
  step: string;
  status: string;
  durationMs: number;
  /** Milliseconds from the start of the query to the end of the step.
   *  Optional here because a step may be stored without it. */
  atMs?: number;
  detail?: string | Record<string, unknown>;
  toolUsed?: string;
  parallelGroup?: string;
  wallMs?: number;
  graphSeedMode?: string;
}

/** The record returned by `getQueryTrace` (§5.3). */
export interface QueryTraceRecord extends QueryTraceSummary {
  originalStepCount?: number;
  /** What a follow-up was restated as before it was answered. Present only
   *  when serve restated the question and the viewer may read it; otherwise
   *  absent, and named in `withheld` when it exists but is not the viewer's. */
  interpretedQuestion?: string;
  answerPreview?: string;
  /** How many rows the asker received, when the answer was rows. The record
   *  keeps the count, never the rows. */
  rowCount?: number;
  sql?: string;
  sparql?: string;
  steps: QueryTraceStep[];
  expiresAt?: string;
  schemaVersion?: number;
}

export interface ListQueryTracesResponse {
  items: QueryTraceSummary[];
  nextToken: string | null;
  scope: QueryTraceScope;
  scanned: number;
  retentionDays: number;
}

export interface GetQueryTraceResponse {
  trace: QueryTraceRecord;
  withheld: string[];
  /** How many records carry this request id (2 or more). Present only for a
   *  viewer who may see the namespace, only when the request had no `ts`, and
   *  only when there is more than one; the record returned is the newest. */
  sameRequestIdCount?: number;
}

/** Filters of `listQueryTraces` (§4.1). Absent means "all". */
export interface QueryTraceFilters {
  /** ISO 8601 with a zone. */
  from?: string;
  /** ISO 8601 with a zone. */
  to?: string;
  entry?: QueryTraceEntry;
  answeredBy?: QueryTraceAnsweredBy;
  status?: QueryTraceStatus;
  questionContains?: string;
  mine?: boolean;
}
