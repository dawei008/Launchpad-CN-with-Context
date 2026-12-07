import { useCallback, useContext, useEffect, useState } from "react";

import { DataOverviewError, type DataOverview, type DataOverviewFailure, readDataOverview } from "../../../coa-shell/data-overview";
import { V2_NAV } from "../../nav";
import { DataEntitlementContext } from "../../shell-slots";

/**
 * The data semantics part of the workbench.
 * - `off`: nothing of it is shown and COA is asked nothing — the person holds no grant on
 *   any data domain, COA does not know them (the built-in administrator), or the shell has
 *   not heard yet. It is the navigation's own rule (`NavViewer.dataAccess`): the part is
 *   on the workbench exactly while the data semantics centre is in the top bar.
 * - `loading` / `ready` / `failed`: the one list request is under way, answered, or was
 *   not answered (`failure` says how); `reload` asks again.
 */
export type DataPanel =
  | { state: "off" }
  | { state: "loading" }
  | { state: "ready"; overview: DataOverview }
  | { state: "failed"; failure: DataOverviewFailure; status?: number; reload: () => void };

type Answer = { overview: DataOverview } | { failure: DataOverviewFailure; status?: number } | null;

/** Read once when the workbench opens; not polled (data domains change rarely, and the
 *  agents' and the overview's polls must not multiply requests to COA). */
export function useDataPanel(): DataPanel {
  const entitled = useContext(DataEntitlementContext) === "open";
  const [answer, setAnswer] = useState<Answer>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!entitled) return;
    const ctl = new AbortController();
    let live = true;
    setAnswer(null);
    readDataOverview(ctl.signal).then(
      (overview) => {
        if (live) setAnswer({ overview });
      },
      (error: unknown) => {
        if (!live) return;
        const known = error instanceof DataOverviewError ? error : new DataOverviewError("network");
        setAnswer({ failure: known.kind, status: known.status });
      },
    );
    return () => {
      live = false;
      ctl.abort();
    };
  }, [entitled, attempt]);
  const reload = useCallback(() => setAttempt((n) => n + 1), []);
  if (!entitled) return { state: "off" };
  if (answer === null) return { state: "loading" };
  if ("overview" in answer) return { state: "ready", overview: answer.overview };
  return { state: "failed", failure: answer.failure, status: answer.status, reload };
}

/** The pages of the data semantics centre, as the navigation lists them, each with the
 *  key of its one-line description on the workbench (`v2.home.data.entry.<key>`). */
const ENTRY_KEYS: Record<string, string> = {
  "/namespaces": "domains",
  "/playground": "ask",
  "/query-history": "history",
  "/mcp": "mcp",
};

export function dataEntries(): { to: string; labelKey: string; key: string }[] {
  const centre = V2_NAV.find((group) => group.key === "data");
  return (centre?.items ?? [])
    .filter((item) => item.to in ENTRY_KEYS)
    .map((item) => ({ to: item.to, labelKey: item.labelKey, key: ENTRY_KEYS[item.to] }));
}

/** The figures of the tile: the domains on the first page, how many of them answer
 *  questions (ACTIVE) and the data sources registered in them. */
export function dataFigures(overview: DataOverview): { domains: number; active: number; sources: number; more: boolean } {
  return {
    domains: overview.domains.length,
    active: overview.domains.filter((domain) => domain.status === "ACTIVE").length,
    sources: overview.domains.reduce((sum, domain) => sum + (domain.sourceCount ?? 0), 0),
    more: overview.more,
  };
}
