// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useQuery } from "@tanstack/react-query";
import {
  ListSourcesCommand,
  ListSourceTablesCommand,
  ReviewStatus,
  SourceType,
} from "@coa/control-plane-client";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";

/** A view the data domain registered: scanned as a view, and approved. */
export interface RegisteredView {
  sourceId: string;
  sourceName: string;
  database: string;
  name: string;
  /** The entry that names this view and no other: `database.view`. */
  entry: string;
}

export interface RegisteredViews {
  views: RegisteredView[];
  /**
   * False when the service said it could not read some tables: a view may be
   * missing from `views`.
   */
  complete: boolean;
}

/** The table listing's page size (its hard limit). */
const PAGE_SIZE = 50;
/** Sources per page, and how many pages of either listing are followed. */
const SOURCE_PAGE_SIZE = 100;
const MAX_PAGES = 1000;

type Client = ReturnType<typeof useControlPlaneClient>;

async function approvedViewsOf(
  client: Client,
  namespaceId: string,
  sourceId: string,
  sourceName: string,
): Promise<RegisteredViews> {
  const views: RegisteredView[] = [];
  let complete = true;
  let nextToken: string | undefined;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const result = await client.send(
      new ListSourceTablesCommand({
        namespaceId,
        sourceId,
        maxResults: PAGE_SIZE,
        reviewStatus: ReviewStatus.APPROVED,
        ...(nextToken && { nextToken }),
      }),
    );
    if ((result.skippedAssets ?? 0) > 0) complete = false;
    for (const table of result.items ?? []) {
      if (table.isView !== true || !table.name || !table.database) continue;
      views.push({
        sourceId,
        sourceName,
        database: table.database,
        name: table.name,
        entry: `${table.database}.${table.name}`,
      });
    }
    nextToken = result.nextToken ?? undefined;
    if (!nextToken) return { views, complete };
  }
  // The listing did not end: what was read is not the whole of it.
  return { views, complete: false };
}

async function registeredViews(
  client: Client,
  namespaceId: string,
): Promise<RegisteredViews> {
  const sources: { sourceId: string; name: string }[] = [];
  let complete = true;
  let nextToken: string | undefined;
  for (let page = 0; ; page += 1) {
    if (page >= MAX_PAGES) {
      complete = false;
      break;
    }
    const result = await client.send(
      new ListSourcesCommand({
        namespaceId,
        sourceType: SourceType.DATABASE,
        maxResults: SOURCE_PAGE_SIZE,
        ...(nextToken && { nextToken }),
      }),
    );
    for (const source of result.items ?? []) {
      if (source.sourceId)
        sources.push({
          sourceId: source.sourceId,
          name: source.name ?? source.sourceId,
        });
    }
    nextToken = result.nextToken ?? undefined;
    if (!nextToken) break;
  }
  const perSource = await Promise.all(
    sources.map((source) =>
      approvedViewsOf(client, namespaceId, source.sourceId, source.name),
    ),
  );
  const views = perSource
    .flatMap((found) => found.views)
    .sort(
      (a, b) =>
        a.entry.localeCompare(b.entry) ||
        a.sourceName.localeCompare(b.sourceName),
    );
  return {
    views,
    complete: complete && perSource.every((found) => found.complete),
  };
}

/**
 * The views registered in a data domain: every approved relation of its
 * database sources that the scan recorded as a view.
 *
 * For whoever writes a column denylist: a principal with one reads a
 * registered view only when the denylist has an entry for the view. The scan
 * records that a relation is a view and not which tables it reads, so nothing
 * here says which views read a restricted table: all of them are returned.
 *
 * A request that fails is an error of the whole answer, never a shorter list.
 */
export function useRegisteredViews(namespaceId: string, enabled: boolean) {
  const client = useControlPlaneClient();
  return useQuery<RegisteredViews, Error>({
    queryKey: ["registeredViews", namespaceId],
    queryFn: () => registeredViews(client, namespaceId),
    enabled: enabled && !!namespaceId,
  });
}
