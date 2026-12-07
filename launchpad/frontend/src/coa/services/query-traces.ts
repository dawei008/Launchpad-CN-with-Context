// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Calls to serve's query trace history actions (`listQueryTraces`,
 * `getQueryTrace`), made the way `getSessionHistory` is: one POST through
 * `invokeAgentCore`, answered by one JSON object.
 *
 * Contract: docs/cn/interfaces/query-trace-history.md.
 */
import type {
  GetQueryTraceResponse,
  ListQueryTracesResponse,
  QueryTraceFilters,
  QueryTraceRecord,
  QueryTraceScope,
  QueryTraceStep,
  QueryTraceSummary,
} from "@app-types";
import { AuthExpiredError, invokeAgentCore } from "@utils/invoke-agentcore";

const TIMEOUT_MS = 30000;

/** Default page size of the list page (§4.1 allows 1–100). */
export const QUERY_TRACE_PAGE_SIZE = 50;

/** Longest `questionContains` the server accepts, after trimming (§4.1). */
export const QUESTION_CONTAINS_MAX = 200;

/**
 * Why a call did not return data. One kind per contract error (§7), plus the
 * failures that never reach serve.
 */
export type QueryTraceErrorKind =
  /** `ValidationError`, 400. */
  | "validation"
  /** `Unauthorized`, 401, or an expired token. */
  | "unauthorized"
  /** `AccessDeniedError`, 403. */
  | "forbidden"
  /** `NamespaceNotFoundError`, 404. */
  | "namespace-not-found"
  /** `QueryTraceNotFound`, 404. */
  | "not-found"
  /** `QueryTraceHistoryDisabled`, 404. */
  | "disabled"
  /** `DataSourceUnavailableError`, 502. Retryable. */
  | "unavailable"
  /** No response (network, timeout, non-2xx). Retryable. */
  | "transport"
  /** An `error` this build does not know, or a body that is not the contract's shape. */
  | "unexpected"
  /** The deployment has no query endpoint in runtime-config.json. */
  | "not-configured";

export interface QueryTraceError {
  kind: QueryTraceErrorKind;
  /** The server's `error` name, when there was one. */
  error?: string;
  statusCode?: number;
  /** `details[0].field` of a `ValidationError`. */
  field?: string;
}

export type QueryTraceResult<T> =
  | { ok: true; data: T }
  | { ok: false; error: QueryTraceError };

export interface QueryTraceCallContext {
  queryEndpoint: string | undefined;
  signal?: AbortSignal;
}

const ERROR_KINDS: Readonly<Record<string, QueryTraceErrorKind>> = {
  ValidationError: "validation",
  Unauthorized: "unauthorized",
  AccessDeniedError: "forbidden",
  NamespaceNotFoundError: "namespace-not-found",
  QueryTraceNotFound: "not-found",
  QueryTraceHistoryDisabled: "disabled",
  DataSourceUnavailableError: "unavailable",
};

/**
 * Failures worth offering "Retry" for: the store or the network, and an error
 * the contract does not name that the server reports as its own fault (serve
 * answers `InternalError` 500 / 503 while it is still starting).
 */
export function isRetryable(error: QueryTraceError): boolean {
  if (error.kind === "unavailable" || error.kind === "transport") return true;
  return (
    error.kind === "unexpected" &&
    typeof error.statusCode === "number" &&
    error.statusCode >= 500
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function toError(body: Record<string, unknown>): QueryTraceError {
  const name = body.error as string;
  const kind = Object.prototype.hasOwnProperty.call(ERROR_KINDS, name)
    ? ERROR_KINDS[name]
    : "unexpected";
  const details = Array.isArray(body.details) ? body.details : [];
  const first: unknown = details[0];
  const field =
    isRecord(first) && typeof first.field === "string"
      ? first.field
      : undefined;
  return {
    kind,
    error: name,
    statusCode:
      typeof body.statusCode === "number" ? body.statusCode : undefined,
    field,
  };
}

function isSummary(value: unknown): value is QueryTraceSummary {
  return (
    isRecord(value) &&
    typeof value.requestId === "string" &&
    // The row's link is built from it.
    typeof value.namespaceId === "string" &&
    typeof value.ts === "string" &&
    typeof value.question === "string" &&
    typeof value.status === "string" &&
    typeof value.entry === "string" &&
    typeof value.answeredBy === "string" &&
    typeof value.totalMs === "number"
  );
}

function isStep(value: unknown): value is QueryTraceStep {
  return (
    isRecord(value) &&
    typeof value.step === "string" &&
    typeof value.status === "string" &&
    typeof value.durationMs === "number"
  );
}

function isTraceRecord(value: unknown): value is QueryTraceRecord {
  if (!isSummary(value)) return false;
  const steps: unknown = (value as unknown as Record<string, unknown>).steps;
  return Array.isArray(steps) && steps.every(isStep);
}

async function call(
  ctx: QueryTraceCallContext,
  payload: Record<string, unknown>,
): Promise<QueryTraceResult<Record<string, unknown>>> {
  if (!ctx.queryEndpoint) {
    return { ok: false, error: { kind: "not-configured" } };
  }
  let body: unknown;
  try {
    body = await invokeAgentCore({
      queryEndpoint: ctx.queryEndpoint,
      payload,
      signal: ctx.signal,
      timeoutMs: TIMEOUT_MS,
    });
  } catch (err) {
    return {
      ok: false,
      error: {
        kind: err instanceof AuthExpiredError ? "unauthorized" : "transport",
      },
    };
  }
  if (body === null || body === undefined) {
    return { ok: false, error: { kind: "transport" } };
  }
  if (!isRecord(body)) return { ok: false, error: { kind: "unexpected" } };
  if (typeof body.error === "string") {
    return { ok: false, error: toError(body) };
  }
  return { ok: true, data: body };
}

export interface ListQueryTracesParams extends QueryTraceFilters {
  namespace: string;
  limit?: number;
  nextToken?: string | null;
}

/**
 * The request body of `listQueryTraces` (§4.1). A filter that is not set is
 * left out; `questionContains` is trimmed and left out when empty.
 */
export function buildListPayload(
  params: ListQueryTracesParams,
): Record<string, unknown> {
  const question = params.questionContains?.trim();
  return {
    action: "listQueryTraces",
    namespace: params.namespace,
    ...(params.from ? { from: params.from } : {}),
    ...(params.to ? { to: params.to } : {}),
    ...(params.entry ? { entry: params.entry } : {}),
    ...(params.answeredBy ? { answeredBy: params.answeredBy } : {}),
    ...(params.status ? { status: params.status } : {}),
    ...(question ? { questionContains: question } : {}),
    ...(params.mine ? { mine: true } : {}),
    limit: params.limit ?? QUERY_TRACE_PAGE_SIZE,
    nextToken: params.nextToken ?? null,
    profile: {},
  };
}

export async function listQueryTraces(
  ctx: QueryTraceCallContext,
  params: ListQueryTracesParams,
): Promise<QueryTraceResult<ListQueryTracesResponse>> {
  const result = await call(ctx, buildListPayload(params));
  if (!result.ok) return result;
  const body = result.data;
  if (
    !Array.isArray(body.items) ||
    !body.items.every(isSummary) ||
    !(body.nextToken === null || typeof body.nextToken === "string") ||
    !(body.scope === "namespace" || body.scope === "own")
  ) {
    return { ok: false, error: { kind: "unexpected" } };
  }
  return {
    ok: true,
    data: {
      items: body.items,
      nextToken: body.nextToken,
      scope: body.scope,
      scanned: typeof body.scanned === "number" ? body.scanned : 0,
      retentionDays:
        typeof body.retentionDays === "number" ? body.retentionDays : 0,
    },
  };
}

/**
 * What the caller may see in a namespace, and the retention period, without
 * reading any record: `listQueryTraces` with `scopeOnly: true` answers
 * `{ scope, retentionDays }` and does not touch the store. A caller who is not
 * admitted, a service identity, and a deployment with the feature off get the
 * errors of the list call.
 */
export async function getQueryTraceScope(
  ctx: QueryTraceCallContext,
  namespace: string,
): Promise<
  QueryTraceResult<{ scope: QueryTraceScope; retentionDays: number }>
> {
  const result = await call(ctx, {
    action: "listQueryTraces",
    namespace,
    scopeOnly: true,
    profile: {},
  });
  if (!result.ok) return result;
  const { scope, retentionDays } = result.data;
  if (scope !== "namespace" && scope !== "own") {
    return { ok: false, error: { kind: "unexpected" } };
  }
  return {
    ok: true,
    data: {
      scope,
      retentionDays: typeof retentionDays === "number" ? retentionDays : 0,
    },
  };
}

/**
 * One record. Request ids are chosen by the caller of a query, so two records
 * can share one: `ts` (the `ts` of a list row, sent back unchanged) opens
 * exactly that row. Without it serve answers with the caller's own record of
 * that id, or the newest for a viewer who may see the namespace.
 */
export async function getQueryTrace(
  ctx: QueryTraceCallContext,
  namespace: string,
  requestId: string,
  ts?: string,
): Promise<QueryTraceResult<GetQueryTraceResponse>> {
  const result = await call(ctx, {
    action: "getQueryTrace",
    namespace,
    // Not `requestId`: serve reads a top-level `requestId` of any payload as
    // the id of the call itself (contract §5.1).
    traceRequestId: requestId,
    ...(ts ? { ts } : {}),
    profile: {},
  });
  if (!result.ok) return result;
  const body = result.data;
  if (!isTraceRecord(body.trace)) {
    return { ok: false, error: { kind: "unexpected" } };
  }
  return {
    ok: true,
    data: {
      trace: body.trace,
      withheld: Array.isArray(body.withheld)
        ? body.withheld.filter((w): w is string => typeof w === "string")
        : [],
      ...(typeof body.sameRequestIdCount === "number"
        ? { sameRequestIdCount: body.sameRequestIdCount }
        : {}),
    },
  };
}
