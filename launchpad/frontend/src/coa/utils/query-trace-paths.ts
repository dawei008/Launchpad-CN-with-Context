// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/** Routes of the query history pages. */

/** Route of the list page. */
export const QUERY_HISTORY_PATH = "/query-history";

/** Query parameter of the detail route that names one row of the list. */
export const QUERY_TRACE_TS_PARAM = "ts";

/**
 * Route of one record. Both ids are path segments, so both are encoded.
 *
 * `ts` is the `ts` of a list row. Two records can carry the same request id,
 * so a link from the list names the row it was on; a link that only knows
 * the request id (the Playground's, or a hand-typed one) leaves it out and
 * still works.
 */
export function queryTraceDetailPath(
  namespaceId: string,
  requestId: string,
  ts?: string,
): string {
  const path = `${QUERY_HISTORY_PATH}/${encodeURIComponent(namespaceId)}/${encodeURIComponent(requestId)}`;
  return ts
    ? `${path}?${QUERY_TRACE_TS_PARAM}=${encodeURIComponent(ts)}`
    : path;
}

/** The list page or a record under it; not a path that merely starts alike. */
export function isQueryHistoryPath(pathname: string): boolean {
  return (
    pathname === QUERY_HISTORY_PATH ||
    pathname.startsWith(`${QUERY_HISTORY_PATH}/`)
  );
}
