// Signing in to the console is not a grant on the data pages. COA's API refuses its
// platform-scope listings (403) to a caller who holds no role there, on any data domain or
// platform-wide; this is where the console says so in words instead of letting each page
// show its own error panel.
//
// Only COA's API can say what a person may do there. The shell asks it once, when it
// mounts, whether to list the data semantics centre at all (`data-entitlement.ts`, the same
// two calls); this is the answer given once a data page is open — reached by a typed address,
// a bookmark or a link, whatever the menu shows.
import { useCallback, useEffect } from "react";

import { useListNamespaces, useListPrincipalGrants } from "../coa/api-hooks";
import { OWN_GRANTS_QUERY_KEY } from "../coa/api-hooks/use-list-principal-grants";
import { isForbiddenError } from "../coa/utils/errors";
import { MY_ACCESS_PATH } from "../v2/accessPaths";

/** `none`: the signed-in user holds no grant at all. `unsupported`: the console's host says
 *  the data pages cannot be served with this identity provider. `open`: anything else, the
 *  pages decide. */
export type DataAccess = "checking" | "none" | "unsupported" | "open";

/** The console's host refuses every data request this way when the identity provider the
 *  console signs in at cannot issue the console a token for the data service (backend
 *  `data_pages.CODE_NOT_SUPPORTED`).
 *  Nothing a retry, a new sign-in or a grant would change. */
export const NOT_SUPPORTED_CODE = "data_pages.not_supported";

export function isNotSupported(error: unknown): boolean {
  return Boolean(error) && (error as { code?: unknown }).code === NOT_SUPPORTED_CODE;
}

/** Where a user without a grant reads their own account and (empty) grants: the console's
 *  "My access" page, which is not a data page and so is not replaced by the notice. */
export const OWN_ACCOUNT_PATH = MY_ACCESS_PATH;

/** The cache keys of the two calls read below (coa/api-hooks: the list, the caller's own grants). */
export const NAMESPACES_KEY = ["namespaces"] as const;
export const OWN_GRANTS_KEY = OWN_GRANTS_QUERY_KEY;

/**
 * Whether the user holds any grant on the data pages.
 *
 * Read off two calls the layout makes anyway or only when needed: the data-domain list
 * (refused with 403 to a caller without a grant) and, only after such a refusal, the
 * caller's own grants, which the API answers for everyone. A 403 alone is not proof: an
 * failing authorizer is refused the same way. Only "refused, and my own
 * grants are an empty list" is `none`; every other outcome leaves the page to report its
 * own errors.
 */
export function useDataAccess(): { access: DataAccess; recheck: () => void } {
  const list = useListNamespaces();
  const refused = list.isError && isForbiddenError(list.error);
  const own = useListPrincipalGrants({ enabled: refused });
  const refetchList = list.refetch;
  const refetchOwn = own.refetch;
  const recheck = useCallback(() => {
    void refetchList();
    void refetchOwn();
  }, [refetchList, refetchOwn]);

  // Refused, yet the user does hold grants: the refusal was about something else (a token
  // that had just expired is refused the same way, and the next call carries a fresh one).
  // The pages need the list, and a refused list is not retried by itself: ask once more.
  // Once per refusal: the effect runs when this turns true, not on every refused answer.
  const notAboutGrants = refused && own.isSuccess && (own.data.grants ?? []).length > 0;
  useEffect(() => {
    if (notAboutGrants) void refetchList();
  }, [notAboutGrants, refetchList]);

  let access: DataAccess = "open";
  if (list.isError && isNotSupported(list.error)) return { access: "unsupported", recheck };
  // Until the list has answered once, hold the page back: a page mounted now would fire its
  // own requests and show their refusals before this notice could replace it. A list that
  // failed some other way and is being retried does not hold the page.
  if (list.isPending && list.failureCount === 0) access = "checking";
  else if (refused && own.isPending) access = "checking";
  else if (refused && own.isSuccess && (own.data.grants ?? []).length === 0) access = "none";
  return { access, recheck };
}
