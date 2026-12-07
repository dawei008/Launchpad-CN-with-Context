// Whether the signed-in person holds any grant on the data pages, asked by the SHELL: the
// data centre is not listed for somebody who holds none.
//
// This file is in the entry chunk, so it imports nothing of the data pages' own code but
// their one request function. It asks what `data-access.ts` reads once a data page is open,
// by the same rule, with two plain requests to COA's API through the console's own host
// (the session cookie is the only credential; the host adds the person's token):
//   1. the data-domain list, which COA refuses (403) to a caller without a grant;
//   2. only after such a refusal, the caller's own grants, which COA answers for everyone.
// "Refused, and my own grants are an empty list" is `none`. So is a host that says the data
// pages cannot be served for this account at all. Every other outcome — an error, a
// timeout, no data pages deployed — is `open`: the centre stays listed and the page says
// what is wrong.
import { useEffect, useRef, useState } from "react";

import { dataFetch } from "../coa/auth/session";

export type DataEntitlement = "checking" | "open" | "none";

/** The console host's own refusals that no grant would change (backend `services/data_pages.py`). */
const NEVER_SERVED = new Set(["data_pages.not_supported", "data_pages.no_identity"]);

async function codeOf(response: Response): Promise<string | undefined> {
  try {
    const body: unknown = await response.clone().json();
    const code = (body as { code?: unknown } | null)?.code;
    return typeof code === "string" ? code : undefined;
  } catch {
    return undefined;
  }
}

/** COA's API as the console's host serves it: a path on this origin, from the deployment's
 *  `/runtime-config.json` (a public file; an absolute address there is never requested). */
export async function apiBase(): Promise<string | null> {
  const response = await fetch("/runtime-config.json");
  if (!response.ok) return null;
  const config: unknown = await response.json();
  const endpoint = (config as { apiEndpoint?: unknown } | null)?.apiEndpoint;
  if (typeof endpoint !== "string" || !endpoint.startsWith("/") || endpoint.startsWith("//")) return null;
  return endpoint.replace(/\/+$/, "");
}

export async function readDataEntitlement(): Promise<Exclude<DataEntitlement, "checking">> {
  try {
    const base = await apiBase();
    if (base === null) return "open";
    const list = await dataFetch(`${base}/namespaces`);
    if (list.ok) return "open";
    const refusal = await codeOf(list);
    if (refusal !== undefined && NEVER_SERVED.has(refusal)) return "none";
    if (list.status !== 403) return "open";
    const own = await dataFetch(`${base}/principals/me/grants`);
    if (!own.ok) return "open";
    const grants = ((await own.json()) as { grants?: unknown[] } | null)?.grants;
    return Array.isArray(grants) && grants.length === 0 ? "none" : "open";
  } catch {
    return "open";
  }
}

/**
 * The entitlement of the console account `userId`. An account without an identity at the
 * provider (`null`: the built-in administrator) has nobody COA could answer for: `none`,
 * without a request. Asked once per account and again when the window regains focus after
 * a `none` (a grant made meanwhile shows up without a reload).
 */
export function useDataEntitlement(userId: string | null): DataEntitlement {
  const [state, setState] = useState<{ user: string | null; value: DataEntitlement }>({
    user: userId,
    value: userId ? "checking" : "none",
  });
  // what the last answer was, for the focus handler (which must not ask from inside a state update)
  const refused = useRef(false);
  useEffect(() => {
    refused.current = false;
    if (!userId) {
      setState({ user: null, value: "none" });
      return;
    }
    let live = true;
    const ask = () =>
      void readDataEntitlement().then((value) => {
        if (!live) return;
        refused.current = value === "none";
        setState({ user: userId, value });
      });
    setState((previous) => (previous.user === userId ? previous : { user: userId, value: "checking" }));
    ask();
    // only somebody who was refused is asked again
    const onFocus = () => {
      if (refused.current) ask();
    };
    window.addEventListener("focus", onFocus);
    return () => {
      live = false;
      window.removeEventListener("focus", onFocus);
    };
  }, [userId]);
  return state.user === userId ? state.value : userId ? "checking" : "none";
}

/** The platform roles of the data service that read its members (COA's seed roles). The
 *  third platform role, `namespace-creator`, is not one: it permits creating a data domain
 *  and nothing of the platform's, so its holder is not offered the list of platform roles. */
const PLATFORM_ROLES = new Set(["platform-admin", "platform-viewer"]);

/**
 * Whether COA says the signed-in person holds a platform role of the data service, from
 * their own grants (the request COA answers for everyone). `false` for every other
 * outcome: "My access" then does not offer the list of platform roles, and that page still
 * answers a typed address.
 */
export async function readDataPlatformRole(): Promise<boolean> {
  try {
    const base = await apiBase();
    if (base === null) return false;
    const own = await dataFetch(`${base}/principals/me/grants`);
    if (!own.ok) {
      void own.body?.cancel().catch(() => undefined);
      return false;
    }
    const grants = ((await own.json()) as { grants?: unknown } | null)?.grants;
    return (
      Array.isArray(grants) &&
      grants.some((grant) => PLATFORM_ROLES.has(String((grant as { role?: unknown } | null)?.role ?? "")))
    );
  } catch {
    return false;
  }
}

/**
 * The same for the console account `userId`; `null` (nobody to ask for) is `false` without
 * a request. Asked once per account while it is wanted.
 */
export function useDataPlatformRole(userId: string | null): boolean {
  const [state, setState] = useState<{ user: string | null; value: boolean }>({ user: null, value: false });
  useEffect(() => {
    if (!userId || state.user === userId) return;
    let live = true;
    void readDataPlatformRole().then((value) => {
      if (live) setState({ user: userId, value });
    });
    return () => {
      live = false;
    };
  }, [userId, state.user]);
  return userId !== null && state.user === userId && state.value;
}
