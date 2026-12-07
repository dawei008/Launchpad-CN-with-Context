// The data service's "data domain creator" role, granted where accounts are approved.
//
// COA (the data service) has a platform role, `namespace-creator`, that lets a person create
// data domains and own the ones they created — and nothing of anybody else's
// (`coa/libs/common/src/coa_authorization/seed/global_namespace_creator.cedar`). An
// administrator decides it for a person where they decide everything else about the
// account: the approval dialogs and the account's page. Nothing about it is kept in the
// console's ledger. The grant lives in COA, is read from COA and is written to COA, with
// the requests the data pages make: to the console's own address, carrying the session
// cookie, which the console's host turns into the ADMINISTRATOR'S own token
// (`coa/auth/session.ts`). So COA decides whether this administrator may grant it — only a
// platform administrator of the data service may — and the page says so when it refuses.
//
// The grant is made to the account's principal (the address the identity provider gave it,
// `ConsoleUser.email`); nobody types it.
import { sanitizePrincipalKey } from "@coa/shared";
import { useCallback, useEffect, useState } from "react";

import { dataFetch } from "../../../coa/auth/session";
import { apiBase } from "../../../coa-shell/data-entitlement";

export const NAMESPACE_CREATOR_ROLE = "namespace-creator";
/** How many data domains a grant made here allows (COA's default; the number is changed on
 *  the data service's members page). */
export const DEFAULT_MAX_DATA_DOMAINS = 5;

/** The console host's refusals that no role would change (backend `services/data_pages.py`). */
const NOT_SUPPORTED = "data_pages.not_supported";
const NO_IDENTITY = "data_pages.no_identity";

/** Why the role cannot be read or granted here; each has a sentence (`v2.users.dataRole.why.*`). */
export type DataRoleProblem = "refused" | "no_identity" | "failed";

export type DataCreator =
  /** no data pages in this deployment: nothing is shown */
  | { state: "absent" }
  | { state: "problem"; why: DataRoleProblem; message?: string }
  | { state: "off" }
  | { state: "on"; grantId: string; limit?: number };

export class DataRoleError extends Error {
  /** what the data service said, for the one problem that has no sentence of its own */
  readonly detail?: string;

  constructor(
    readonly why: DataRoleProblem,
    detail?: string,
  ) {
    super(detail ?? why);
    this.detail = detail;
  }
}

export async function bodyOf(response: Response): Promise<Record<string, unknown>> {
  try {
    const body: unknown = await response.clone().json();
    return body && typeof body === "object" ? (body as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

/** What a refused or failed answer means; null for an answer that went through. */
export async function problemOf(response: Response): Promise<{ absent: true } | DataRoleError | null> {
  if (response.ok) return null;
  const body = await bodyOf(response);
  if (body.code === NOT_SUPPORTED) return { absent: true };
  if (body.code === NO_IDENTITY) return new DataRoleError("no_identity");
  if (response.status === 403) return new DataRoleError("refused");
  const said = body.message ?? body.Message;
  return new DataRoleError("failed", typeof said === "string" && said ? said : `HTTP ${response.status}`);
}

interface PlatformGrant {
  grantId?: unknown;
  role?: unknown;
  principalType?: unknown;
  maxNamespaces?: unknown;
}

/** The platform grants COA lists for `query`, or why it lists none. */
async function listGrants(query: string): Promise<PlatformGrant[] | Exclude<DataCreator, { state: "off" | "on" }>> {
  let base: string | null;
  try {
    base = await apiBase();
  } catch {
    return { state: "absent" };
  }
  if (base === null) return { state: "absent" };
  try {
    const response = await dataFetch(`${base}/grants?${query}`);
    const problem = await problemOf(response);
    if (problem)
      return "absent" in problem ? { state: "absent" } : { state: "problem", why: problem.why, message: problem.detail };
    const grants = (await bodyOf(response)).grants;
    return Array.isArray(grants) ? (grants as PlatformGrant[]) : [];
  } catch (err) {
    return { state: "problem", why: "failed", message: err instanceof Error ? err.message : undefined };
  }
}

/** Whether the account with the principal `email` holds the role, as COA says it now. */
export async function readDataCreator(email: string): Promise<DataCreator> {
  const principal = `User::${sanitizePrincipalKey(email)}`;
  const grants = await listGrants(`principal=${encodeURIComponent(principal)}&maxResults=100`);
  if (!Array.isArray(grants)) return grants;
  const held = grants.find((grant) => grant?.role === NAMESPACE_CREATOR_ROLE && typeof grant.grantId === "string");
  if (!held) return { state: "off" };
  return {
    state: "on",
    grantId: held.grantId as string,
    limit: typeof held.maxNamespaces === "number" ? held.maxNamespaces : undefined,
  };
}

/** Whether this administrator can read the data service's platform grants at all: asked
 *  once when an approval dialog opens. Granting is still COA's to refuse. */
export async function readDataRoleAvailability(): Promise<DataCreator> {
  const grants = await listGrants("maxResults=1");
  return Array.isArray(grants) ? { state: "off" } : grants;
}

async function baseOrThrow(): Promise<string> {
  const base = await apiBase();
  if (base === null) throw new DataRoleError("failed");
  return base;
}

/** Grant the role to the account with the principal `email`. Holding it already is not an error. */
export async function grantDataCreator(email: string): Promise<void> {
  const response = await dataFetch(`${await baseOrThrow()}/grants`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ principalType: "User", principalId: email, role: NAMESPACE_CREATOR_ROLE }),
  });
  if (response.status === 409) return;
  const problem = await problemOf(response);
  if (problem) throw "absent" in problem ? new DataRoleError("failed") : problem;
}

/** Take the role back. A grant that is gone already is not an error. */
export async function revokeDataCreator(grantId: string): Promise<void> {
  const response = await dataFetch(`${await baseOrThrow()}/grants/${encodeURIComponent(grantId)}`, {
    method: "DELETE",
  });
  if (response.status === 404) return;
  const problem = await problemOf(response);
  if (problem) throw "absent" in problem ? new DataRoleError("failed") : problem;
}

/** The i18n key and values of the sentence for a problem. */
export function problemText(why: DataRoleProblem, message?: string): { key: string; values?: Record<string, string> } {
  if (why === "failed") return { key: "v2.users.dataRole.why.failed", values: { msg: message ?? "—" } };
  return { key: `v2.users.dataRole.why.${why}` };
}

type Translate = (key: string, values?: Record<string, unknown>) => string;

export function failureText(err: unknown, t: Translate): string {
  const { key, values } =
    err instanceof DataRoleError
      ? problemText(err.why, err.detail)
      : problemText("failed", err instanceof Error ? err.message : undefined);
  return t(key, values);
}

/**
 * After an approval went through: grant the role to the account it made, and say what
 * became of it. The approval stands either way — a grant that failed is said as such, with
 * where to tick it again.
 */
export async function grantOnApproval(
  account: { email: string; username: string },
  toast: (kind: "success" | "error", message: string) => void,
  t: Translate,
): Promise<void> {
  try {
    await grantDataCreator(account.email);
    toast("success", t("v2.users.dataRole.approvedAndGranted", { username: account.username }));
  } catch (err) {
    toast("error", t("v2.users.dataRole.approvedNotGranted", { username: account.username, msg: failureText(err, t) }));
  }
}

/**
 * The role of one account (`email`; null asks only whether it can be granted here), read
 * when the component mounts and again on `reload`.
 */
export function useDataCreator(email: string | null, enabled = true): { value: DataCreator | null; reload: () => void } {
  const [value, setValue] = useState<DataCreator | null>(null);
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    if (!enabled) {
      setValue(null);
      return;
    }
    let live = true;
    setValue(null);
    void (email === null ? readDataRoleAvailability() : readDataCreator(email)).then((state) => {
      if (live) setValue(state);
    });
    return () => {
      live = false;
    };
  }, [email, enabled, nonce]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  return { value, reload };
}
