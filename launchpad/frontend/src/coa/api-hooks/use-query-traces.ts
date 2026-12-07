// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Hooks over serve's query trace history actions.
 *
 * - {@link useQueryTraceList}: the list page's pages, appended as the user
 *   asks for more.
 * - {@link useQueryTrace}: one record.
 * - {@link useQueryTraceScope}: what the caller may see in a namespace, for
 *   the navigation entry.
 */
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useQuery } from "@tanstack/react-query";
import type {
  GetQueryTraceResponse,
  QueryTraceFilters,
  QueryTraceScope,
  QueryTraceSummary,
} from "@app-types";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { buildQueryEndpoint } from "@utils/build-query-endpoint";
import {
  getQueryTrace,
  getQueryTraceScope,
  listQueryTraces,
  type QueryTraceCallContext,
  type QueryTraceError,
} from "../services/query-traces";

function useCallContext(): QueryTraceCallContext {
  const runtimeContext = useContext(RuntimeConfigContext);
  const queryEndpoint = buildQueryEndpoint(runtimeContext);
  return useMemo(() => ({ queryEndpoint }), [queryEndpoint]);
}

export interface QueryTraceListState {
  items: QueryTraceSummary[];
  /** `null` is the only sign that the range is exhausted. */
  nextToken: string | null;
  scope: QueryTraceScope | undefined;
  /** Records the server read for the pages loaded so far. */
  scanned: number;
  retentionDays: number | undefined;
  /** The first page of the current filters is loading. */
  loading: boolean;
  /** A further page is loading. */
  loadingMore: boolean;
  /** The first page of the current filters has been answered. */
  loaded: boolean;
  error: QueryTraceError | null;
  loadMore: () => void;
  /** Ask for the first page again with the same filters. */
  reload: () => void;
}

const EMPTY: Pick<
  QueryTraceListState,
  "items" | "nextToken" | "scope" | "scanned" | "retentionDays"
> = {
  items: [],
  nextToken: null,
  scope: undefined,
  scanned: 0,
  retentionDays: undefined,
};

/**
 * Pages of one namespace's records for one set of filters.
 *
 * `makeFilters` is called every time the list starts over: when it changes
 * identity (the user applied other filters), when the namespace changes, and
 * on `reload`. A relative time range is therefore resolved against the clock
 * at each of those moments, never reused from an earlier load. The filters it
 * returned are kept for the further pages of that list: a page token is only
 * ever sent with the filters (and the resolved `from` / `to`) that produced
 * it, as the contract requires.
 *
 * A request whose answer is no longer wanted (other filters, another
 * namespace, the page left) is aborted, so serve does not go on reading
 * records for nobody.
 *
 * With `enabled` false nothing is requested.
 */
export function useQueryTraceList(
  namespaceId: string,
  makeFilters: () => QueryTraceFilters,
  enabled = true,
): QueryTraceListState {
  const ctx = useCallContext();
  const [data, setData] = useState(EMPTY);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<QueryTraceError | null>(null);
  // Bumped whenever the list starts over, so a response that belongs to
  // earlier filters or another namespace is dropped.
  const generation = useRef(0);
  // The filters of the list on screen, as resolved when it started.
  const current = useRef<QueryTraceFilters>({});
  // The request for a further page, if one is in flight.
  const morePage = useRef<AbortController | null>(null);
  const [reloadCount, setReloadCount] = useState(0);

  useEffect(() => {
    const mine = ++generation.current;
    morePage.current?.abort();
    morePage.current = null;
    setData(EMPTY);
    setError(null);
    setLoaded(false);
    setLoadingMore(false);
    if (!namespaceId || !enabled) {
      setLoading(false);
      return;
    }
    const filters = makeFilters();
    current.current = filters;
    const controller = new AbortController();
    setLoading(true);
    void listQueryTraces(
      { ...ctx, signal: controller.signal },
      { namespace: namespaceId, ...filters },
    ).then((result) => {
      if (mine !== generation.current) return;
      setLoading(false);
      setLoaded(true);
      if (result.ok) setData(result.data);
      else setError(result.error);
    });
    return () => {
      controller.abort();
      morePage.current?.abort();
    };
  }, [ctx, namespaceId, makeFilters, enabled, reloadCount]);

  const loadMore = useCallback(() => {
    const token = data.nextToken;
    if (!token || !namespaceId || loading || loadingMore) return;
    const mine = generation.current;
    const controller = new AbortController();
    morePage.current = controller;
    setLoadingMore(true);
    setError(null);
    void listQueryTraces(
      { ...ctx, signal: controller.signal },
      { namespace: namespaceId, ...current.current, nextToken: token },
    ).then((result) => {
      if (mine !== generation.current) return;
      setLoadingMore(false);
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setData((prev) => ({
        items: [...prev.items, ...result.data.items],
        nextToken: result.data.nextToken,
        scope: result.data.scope,
        scanned: prev.scanned + result.data.scanned,
        retentionDays: result.data.retentionDays,
      }));
    });
  }, [ctx, namespaceId, data.nextToken, loading, loadingMore]);

  const reload = useCallback(() => setReloadCount((n) => n + 1), []);

  return { ...data, loading, loadingMore, loaded, error, loadMore, reload };
}

export interface QueryTraceDetailState {
  data: GetQueryTraceResponse | null;
  loading: boolean;
  error: QueryTraceError | null;
  retry: () => void;
}

export function useQueryTrace(
  namespaceId: string | undefined,
  requestId: string | undefined,
  /** The `ts` of the list row that was clicked, when there was one. */
  ts?: string,
): QueryTraceDetailState {
  const ctx = useCallContext();
  const [data, setData] = useState<GetQueryTraceResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<QueryTraceError | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setData(null);
    setError(null);
    if (!namespaceId || !requestId) {
      setLoading(false);
      setError({ kind: "not-found" });
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    void getQueryTrace(
      { ...ctx, signal: controller.signal },
      namespaceId,
      requestId,
      ts,
    ).then((result) => {
      if (cancelled) return;
      setLoading(false);
      if (result.ok) setData(result.data);
      else setError(result.error);
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [ctx, namespaceId, requestId, ts, attempt]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  return { data, loading, error, retry };
}

/**
 * What the caller may see in a namespace: `"namespace"` (every record),
 * `"own"` (only their own), or `undefined` while unknown or when the call
 * fails. The web app has no other way to know: roles are evaluated by serve
 * against the caller's current grants, so it asks serve, with the `scopeOnly`
 * form of the list call, which reads no record.
 */
export interface QueryTraceScopeState {
  scope: QueryTraceScope | undefined;
  /** The question has been answered, or has failed; false while in flight. */
  settled: boolean;
}

export function useQueryTraceScopeState(
  namespaceId: string,
  enabled: boolean,
): QueryTraceScopeState {
  const ctx = useCallContext();
  const active = enabled && Boolean(namespaceId);
  const { data, isPending } = useQuery<QueryTraceScope | null>({
    queryKey: ["query-trace-scope", namespaceId, ctx.queryEndpoint ?? ""],
    enabled: active,
    // Keep an answer for five minutes. A failed call (null) is stale at once,
    // so it is asked again when something next mounts with this key, when the
    // window regains focus, or when the namespace changes.
    staleTime: (query) => (query.state.data ? 5 * 60 * 1000 : 0),
    gcTime: 5 * 60 * 1000,
    retry: false,
    queryFn: async () => {
      const result = await getQueryTraceScope(ctx, namespaceId);
      return result.ok ? result.data.scope : null;
    },
  });
  return { scope: data ?? undefined, settled: !active || !isPending };
}

export function useQueryTraceScope(
  namespaceId: string,
  enabled: boolean,
): QueryTraceScope | undefined {
  return useQueryTraceScopeState(namespaceId, enabled).scope;
}
