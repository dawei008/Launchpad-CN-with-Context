// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useGetNamespace, useListNamespaces } from "@api-hooks";
import type { NamespaceDetail, NamespaceSummary } from "@api-hooks";
import { namespaceLookupFailure } from "@utils/namespace-status";
import type { NamespaceUnavailable } from "@utils/namespace-status";
import {
  isQueryHistoryPath,
  QUERY_HISTORY_PATH,
} from "@utils/query-trace-paths";

interface NamespaceContextValue {
  current: NamespaceSummary | undefined;
  namespaceId: string;
  namespaces: NamespaceSummary[];
  setNamespace: (namespaceId: string) => void;
  isLoading: boolean;
  /** Set when there is no current namespace because its lookup failed. */
  unavailable: NamespaceUnavailable | undefined;
}

const NamespaceContext = createContext<NamespaceContextValue | undefined>(
  undefined,
);

/** Literal `/namespaces/<segment>` routes that are not a namespace id. */
const NON_ID_SEGMENTS = new Set(["create"]);

/** A path segment as the id it encodes; a segment that does not decode names nothing. */
function decodeSegment(segment: string): string | undefined {
  try {
    return decodeURIComponent(segment);
  } catch {
    return undefined;
  }
}

/**
 * The namespace a path names: /namespaces/:id/..., or one stored query,
 * /query-history/:id/:requestId — a record belongs to the namespace it was
 * asked in, whichever namespace was current when its address was opened.
 */
export function namespaceIdFromPath(pathname: string): string | undefined {
  const id = pathname.match(/^\/namespaces\/([^/]+)/)?.[1];
  if (id) return NON_ID_SEGMENTS.has(id) ? undefined : id;
  const recordOf = pathname.match(/^\/query-history\/([^/]+)\/[^/]+/)?.[1];
  return recordOf ? decodeSegment(recordOf) : undefined;
}

/** The summary fields of a GetNamespace detail, for an id not yet in the list. */
function toSummary(detail: NamespaceDetail): NamespaceSummary {
  const {
    namespaceId,
    name,
    displayName,
    status,
    language,
    sourceCount,
    createdAt,
    updatedAt,
  } = detail;
  return {
    namespaceId,
    name,
    displayName,
    status,
    language,
    sourceCount,
    createdAt,
    updatedAt,
  };
}

export const NamespaceProvider: React.FC<React.PropsWithChildren> = ({
  children,
}) => {
  const navigate = useNavigate();
  const location = useLocation();
  const {
    data,
    isLoading: isListLoading,
    hasNextPage,
    isFetching,
    isFetchNextPageError,
    fetchNextPage,
  } = useListNamespaces();
  const [selectedId, setSelectedId] = useState<string | undefined>();

  // The list API pages its results (25 per page). The switcher has to reach
  // every namespace the user can see, so load the remaining pages here; the
  // namespace list page shares this query and its cache. Wait while any fetch
  // is in flight (including a refetch after create/delete) so a next-page call
  // never cancels it, and stop on a next-page error instead of retrying it in
  // a loop.
  useEffect(() => {
    if (hasNextPage && !isFetching && !isFetchNextPageError) {
      void fetchNextPage({ cancelRefetch: false });
    }
  }, [hasNextPage, isFetching, isFetchNextPageError, fetchNextPage]);

  const namespaces = useMemo(() => {
    return data?.pages.flatMap((p) => p.namespaces ?? []) ?? [];
  }, [data]);

  // A namespace named in the URL is the current one, whether or not it is in
  // the loaded part of the list. Remember it so pages outside /namespaces/:id
  // (Playground, MCP, the query history list) keep acting on the namespace the
  // user last opened — the list reached from a record is that record's.
  const urlId = namespaceIdFromPath(location.pathname);
  useEffect(() => {
    if (urlId) setSelectedId(urlId);
  }, [urlId]);
  const activeId = urlId ?? selectedId;

  const listed = activeId
    ? namespaces.find((n) => n.namespaceId === activeId)
    : undefined;
  // Not in the list (yet): ask for that one namespace. This shares the
  // ["namespace", id] cache entry with the namespace detail page.
  const lookup = useGetNamespace(activeId && !listed ? activeId : "");
  const lookedUp =
    lookup.isSuccess && lookup.data.namespace
      ? lookup.data.namespace
      : undefined;
  const lookupFailed = !listed && lookup.isError;

  const current = useMemo(() => {
    if (!activeId) return namespaces[0];
    if (listed) return listed;
    if (lookedUp) return toSummary(lookedUp);
    // A remembered choice the server no longer returns (deleted, or access
    // removed) falls back to the first namespace. A namespace that
    // is still being resolved, or the one named in the URL, never falls back:
    // a Playground question must not go to a different namespace.
    if (lookupFailed && activeId !== urlId) return namespaces[0];
    return undefined;
  }, [activeId, listed, lookedUp, lookupFailed, urlId, namespaces]);

  const namespaceId = current?.namespaceId ?? "";
  const isLoading =
    isListLoading || (!!activeId && !current && lookup.isLoading);
  // Tell the switcher why nothing is current, so it does not look the same as
  // having no namespace at all.
  const unavailable =
    !current && lookupFailed ? namespaceLookupFailure(lookup.error) : undefined;

  const setNamespace = useCallback(
    (id: string) => {
      setSelectedId(id);
      // Don't navigate away from the Playground page
      if (location.pathname.includes("/playground")) return;
      // Query history is about the current namespace: switching shows the
      // other namespace's list (also from a record, which belongs to the
      // namespace being left).
      if (isQueryHistoryPath(location.pathname)) {
        if (location.pathname !== QUERY_HISTORY_PATH) {
          navigate(QUERY_HISTORY_PATH);
        }
        return;
      }
      navigate(`/namespaces/${id}/sources`);
    },
    [navigate, location.pathname],
  );

  const value = useMemo<NamespaceContextValue>(
    () => ({
      current,
      namespaceId,
      namespaces,
      setNamespace,
      isLoading,
      unavailable,
    }),
    [current, namespaceId, namespaces, setNamespace, isLoading, unavailable],
  );

  return (
    <NamespaceContext.Provider value={value}>
      {children}
    </NamespaceContext.Provider>
  );
};

export function useCurrentNamespace(): NamespaceContextValue {
  const ctx = useContext(NamespaceContext);
  if (!ctx)
    throw new Error(
      "useCurrentNamespace must be used inside NamespaceProvider",
    );
  return ctx;
}
