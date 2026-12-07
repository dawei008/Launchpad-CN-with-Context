// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The signed-in person's own grants (theirs and their groups'), for a page
 * that wants to tell before a request whether an action is one their roles
 * include (`utils/data-permissions`).
 *
 * Asked only once a page asks: the layout itself reads the grants only after
 * the data-domain list was refused (`coa-shell/data-access.ts`), and a page
 * that offers no action needs none. Both read the same cached request.
 *
 * And asked again whenever a page that asks is entered, unless they were read
 * a moment ago (`REREAD_AFTER_MS`): the grants change while the console is
 * open (the person creates a data domain and owns it; an administrator gives
 * or takes back a role), and a control disabled with "ask the owner" on the
 * owner's own page is worse than one request per page. The mutations that
 * change the person's own grants mark the cached answer out of date
 * (`OWN_GRANTS_QUERY_KEY`), so it is read again at once.
 *
 * Until the first read has answered the grants are `pending`: a page offers
 * nothing that writes in that moment (`api-hooks/use-data-permission`), so
 * somebody whose roles only read does not see a button and then see it go.
 * A read that failed is not pending: the grants are then not known.
 *
 * Without the provider (a page rendered on its own) the grants are not known
 * and nothing is pending: every question about them answers `unknown` and
 * nothing is withheld.
 */
import React, {
  createContext,
  PropsWithChildren,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { GrantSummary } from "@coa/control-plane-client";
import { useListPrincipalGrants } from "../../api-hooks/use-list-principal-grants";

/** Pages entered within this time of the last read share it. */
const REREAD_AFTER_MS = 2000;

interface OwnGrants {
  grants: readonly GrantSummary[] | undefined;
  /** The first read has neither answered nor failed yet. */
  pending: boolean;
  /** Says that somebody on the page needs the grants. */
  want: () => void;
}

const NOBODY: OwnGrants = {
  grants: undefined,
  pending: false,
  want: () => undefined,
};

export const OwnGrantsContext = createContext<OwnGrants>(NOBODY);

/** The person's own grants, or `undefined` while they are not known. */
export function useOwnGrants(): readonly GrantSummary[] | undefined {
  return useOwnGrantsState().grants;
}

/** The grants, and whether their first read is still on its way. */
export function useOwnGrantsState(): Pick<OwnGrants, "grants" | "pending"> {
  const { grants, pending, want } = useContext(OwnGrantsContext);
  useEffect(() => want(), [want]);
  return { grants, pending };
}

export const OwnGrantsProvider: React.FC<PropsWithChildren> = ({
  children,
}) => {
  const [wanted, setWanted] = useState(false);
  const own = useListPrincipalGrants({ enabled: wanted });
  // What `want` reads, kept in a ref so that `want` itself never changes: a
  // page's effect names it, and must run when the page is entered, not when
  // the grants arrive.
  const read = useRef({ wanted, at: own.dataUpdatedAt, again: own.refetch });
  read.current = { wanted, at: own.dataUpdatedAt, again: own.refetch };
  const want = useCallback(() => {
    setWanted(true);
    const { wanted: asked, at, again } = read.current;
    // The first page to ask starts the read by enabling it; a read that has
    // not answered yet is not asked twice.
    if (!asked || at === 0) return;
    if (Date.now() - at < REREAD_AFTER_MS) return;
    void again({ cancelRefetch: false });
  }, []);
  const grants = own.isSuccess
    ? ((own.data.grants ?? []) as GrantSummary[])
    : undefined;
  // Before anybody asked, and while the first read is in flight. A later read
  // keeps the earlier answer on the page, so only the first one is waited for.
  const pending = !own.isSuccess && !own.isError;
  const value = useMemo(
    () => ({ grants, pending, want }),
    [grants, pending, want],
  );
  return (
    <OwnGrantsContext.Provider value={value}>
      {children}
    </OwnGrantsContext.Provider>
  );
};

/**
 * For a test or a page shown on its own: these grants, and no request.
 * `pending` stands for the moment before the first read has answered.
 */
export const OwnGrantsFixture: React.FC<
  PropsWithChildren<{
    grants: readonly GrantSummary[] | undefined;
    pending?: boolean;
  }>
> = ({ grants, pending = false, children }) => {
  const value = useMemo(
    () => ({ grants, pending, want: () => undefined }),
    [grants, pending],
  );
  return (
    <OwnGrantsContext.Provider value={value}>
      {children}
    </OwnGrantsContext.Provider>
  );
};
