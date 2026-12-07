// What one account may reach in the data service, read where the account is decided.
//
// COA (the data service) keeps its own roles: platform roles (the whole service) and roles
// on one data domain, each granted to a person or to a group of the identity provider. An
// administrator who opens an account's page reads them here, next to the account's validity
// and its console permissions, and grants or takes back a role — the role only: which
// tables and columns a grant is narrowed to stays on the data domain's own Permissions page.
//
// Nothing is kept by the console and nothing here decides. Every read and write is a
// request the data pages make too — to the console's own address, carrying the session
// cookie, which the console's host turns into the ADMINISTRATOR'S own token
// (`coa/auth/session.ts`, as `dataCreator.ts` does for one role). So COA answers with what
// that administrator may read (every data domain for a platform role of the data service,
// their own otherwise) and refuses what they may not grant; the page says which it was.
//
// COA has no "grants of this other person" listing (`/principals/me/grants` is the
// caller's own), so the person's roles are found where they are kept: the platform grants
// by principal, and the grants of each data domain the administrator can list. A grant made
// to the account's id at the identity provider instead of its address (COA honours one;
// no page of either product makes one) is not found: the console does not hand that id to
// the browser.
import { sanitizePrincipalKey } from "@coa/shared";
import { useCallback, useEffect, useState } from "react";

import { dataFetch } from "../../../coa/auth/session";
import { apiBase } from "../../../coa-shell/data-entitlement";
import { bodyOf, DataRoleError, type DataRoleProblem, problemOf } from "./dataCreator";

/** COA's platform roles, in the order the page lists them. */
export const PLATFORM_ROLE_IDS = ["platform-admin", "platform-viewer", "namespace-creator"] as const;
export type PlatformRoleId = (typeof PLATFORM_ROLE_IDS)[number];

/** The role of a service identity (an Agent's service): never offered for a person. */
const SERVICE_ROLE = "mcp-service-reader";

/** How many data domains are read for one account, and how many grants of each: COA pages
 *  at 100, and a page that waits on thousands of requests tells nobody anything. */
const MOST_DOMAINS = 200;
const MOST_GRANT_PAGES = 5;
const AT_ONCE = 6;

/** How the account holds a role: granted to the account itself, or to a group it is in. */
export type Via = { kind: "direct" } | { kind: "group"; group: string };

export interface HeldRole {
  grantId: string;
  role: string;
  via: Via;
  /** `namespace-creator` only: how many data domains the grant allows */
  limit?: number;
}

export interface DomainRole extends HeldRole {
  namespaceId: string;
  /** the grant is narrowed to tables, columns or metrics (set on the domain's own page) */
  narrowed: boolean;
}

export interface Domain {
  id: string;
  name: string;
}

export interface PersonAccess {
  /** the platform roles the account holds, or why COA did not list them */
  platform: HeldRole[] | { why: DataRoleProblem; message?: string };
  /** the data domains the administrator who is looking can list */
  domains: Domain[];
  /** why there are none: COA refused the list (the administrator holds no role there) */
  domainsRefused: boolean;
  /** more data domains exist than were read */
  more: boolean;
  /** the account's roles in those domains */
  domainRoles: DomainRole[];
  /** domains whose grants COA did not show this administrator */
  unread: Domain[];
}

export type PersonAccessState =
  /** no data pages in this deployment: nothing is shown */
  | { state: "absent" }
  /** the administrator has no identity the data service knows (the built-in one) */
  | { state: "problem"; why: DataRoleProblem; message?: string }
  | ({ state: "ok" } & PersonAccess);

interface RawGrant {
  grantId?: unknown;
  role?: unknown;
  principalType?: unknown;
  principalId?: unknown;
  maxNamespaces?: unknown;
  tableAllowlist?: unknown;
  columnDenylist?: unknown;
  allowedMetrics?: unknown;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** How the account holds `grant`, or null when the grant is somebody else's. A principal
 *  is compared the way COA keys it (`sanitizePrincipalKey`: an address, and a group name
 *  that holds an `@`, in lower case); `groups` maps a group's key to its name. */
function viaOf(grant: RawGrant, person: string, groups: ReadonlyMap<string, string>): Via | null {
  const id = text(grant.principalId);
  if (!id) return null;
  if (grant.principalType === "User") return sanitizePrincipalKey(id) === person ? { kind: "direct" } : null;
  if (grant.principalType === "Group") {
    const group = groups.get(sanitizePrincipalKey(id));
    return group === undefined ? null : { kind: "group", group };
  }
  return null;
}

async function page(base: string, path: string): Promise<{ body: Record<string, unknown> } | { error: DataRoleError | "absent" }> {
  const response = await dataFetch(`${base}${path}`);
  const problem = await problemOf(response);
  if (problem) return { error: "absent" in problem ? "absent" : problem };
  return { body: await bodyOf(response) };
}

/** Every item of a paged listing, up to `pages` pages; `more` when it did not end there. */
async function listed(
  base: string,
  path: string,
  key: string,
  pages: number,
): Promise<{ items: unknown[]; more: boolean } | { error: DataRoleError | "absent" }> {
  const items: unknown[] = [];
  let token: string | undefined;
  for (let n = 0; n < pages; n += 1) {
    const join = path.includes("?") ? "&" : "?";
    const answer = await page(base, `${path}${join}maxResults=100${token ? `&nextToken=${encodeURIComponent(token)}` : ""}`);
    if ("error" in answer) return answer;
    const got = answer.body[key];
    if (Array.isArray(got)) items.push(...got);
    token = text(answer.body.nextToken) || undefined;
    if (!token) return { items, more: false };
  }
  return { items, more: true };
}

function held(grant: RawGrant, via: Via): HeldRole | null {
  const grantId = text(grant.grantId);
  const role = text(grant.role);
  if (!grantId || !role) return null;
  return { grantId, role, via, limit: typeof grant.maxNamespaces === "number" ? grant.maxNamespaces : undefined };
}

async function inBatches<T, R>(items: T[], run: (item: T) => Promise<R>): Promise<R[]> {
  const out: R[] = [];
  for (let start = 0; start < items.length; start += AT_ONCE) {
    out.push(...(await Promise.all(items.slice(start, start + AT_ONCE).map(run))));
  }
  return out;
}

/**
 * The roles of the account with the principal `email`, in `groups` (the bare names of its
 * groups at the identity provider; empty when they are not known), as COA shows them to the
 * administrator who asks.
 */
export async function readPersonAccess(email: string, groups: readonly string[]): Promise<PersonAccessState> {
  let base: string | null;
  try {
    base = await apiBase();
  } catch {
    return { state: "absent" };
  }
  if (base === null) return { state: "absent" };
  const person = sanitizePrincipalKey(email);
  const inGroups = new Map(groups.map((group) => [sanitizePrincipalKey(group), group]));
  try {
    // 1. platform roles: the grants of the person, and of each group they are in
    const principals: { key: string; via: Via }[] = [
      { key: `User::${person}`, via: { kind: "direct" } },
      ...groups.map((group) => ({ key: `Group::${sanitizePrincipalKey(group)}`, via: { kind: "group", group } as Via })),
    ];
    let platform: PersonAccess["platform"] = [];
    for (const principal of principals) {
      const answer = await listed(base, `/grants?principal=${encodeURIComponent(principal.key)}`, "grants", 1);
      if ("error" in answer) {
        if (answer.error === "absent") return { state: "absent" };
        // nobody the data service knows is asking: nothing below would be answered either
        if (answer.error.why === "no_identity") return { state: "problem", why: "no_identity" };
        platform = { why: answer.error.why, message: answer.error.detail };
        break;
      }
      for (const grant of answer.items as RawGrant[]) {
        const row = held(grant, principal.via);
        if (row && Array.isArray(platform)) platform.push(row);
      }
    }

    // 2. the data domains this administrator can list
    const list = await listed(base, "/namespaces", "namespaces", MOST_DOMAINS / 100);
    if ("error" in list) {
      if (list.error === "absent") return { state: "absent" };
      if (list.error.why !== "refused") return { state: "problem", why: list.error.why, message: list.error.detail };
      return { state: "ok", platform, domains: [], domainsRefused: true, more: false, domainRoles: [], unread: [] };
    }
    const domains: Domain[] = (list.items as { namespaceId?: unknown; displayName?: unknown; name?: unknown }[])
      .map((item) => ({ id: text(item.namespaceId), name: text(item.displayName) || text(item.name) || text(item.namespaceId) }))
      .filter((domain) => domain.id);

    // 3. the grants of each: the person's own, and their groups'
    const unread: Domain[] = [];
    const perDomain = await inBatches(domains, async (domain) => {
      const grants = await listed(base as string, `/namespaces/${encodeURIComponent(domain.id)}/grants`, "grants", MOST_GRANT_PAGES);
      if ("error" in grants) {
        unread.push(domain);
        return [];
      }
      const rows: DomainRole[] = [];
      for (const grant of grants.items as RawGrant[]) {
        const via = viaOf(grant, person, inGroups);
        const row = via ? held(grant, via) : null;
        if (!row) continue;
        rows.push({
          ...row,
          namespaceId: domain.id,
          // a declared-empty list is a restriction too (it allows nothing)
          narrowed: grant.tableAllowlist != null || grant.columnDenylist != null || grant.allowedMetrics != null,
        });
      }
      return rows;
    });
    return { state: "ok", platform, domains, domainsRefused: false, more: list.more, domainRoles: perDomain.flat(), unread };
  } catch (err) {
    return { state: "problem", why: "failed", message: err instanceof Error ? err.message : undefined };
  }
}

async function baseOrThrow(): Promise<string> {
  const base = await apiBase();
  if (base === null) throw new DataRoleError("failed");
  return base;
}

async function write(path: string, init: RequestInit, alreadyDone: number): Promise<void> {
  const response = await dataFetch(`${await baseOrThrow()}${path}`, init);
  if (response.status === alreadyDone) return;
  const problem = await problemOf(response);
  if (problem) throw "absent" in problem ? new DataRoleError("failed") : problem;
}

const JSON_POST = { method: "POST", headers: { "Content-Type": "application/json" } } as const;

/** Grant a platform role to the account with the principal `email`. Holding it already is not an error. */
export function grantPlatformRole(email: string, role: PlatformRoleId): Promise<void> {
  return write("/grants", { ...JSON_POST, body: JSON.stringify({ principalType: "User", principalId: email, role }) }, 409);
}

/** Take a platform grant back. A grant that is gone already is not an error. */
export function revokePlatformGrant(grantId: string): Promise<void> {
  return write(`/grants/${encodeURIComponent(grantId)}`, { method: "DELETE" }, 404);
}

/** Grant a role on one data domain to the account, without narrowing it to tables or columns. */
export function grantDomainRole(namespaceId: string, email: string, role: string): Promise<void> {
  return write(
    `/namespaces/${encodeURIComponent(namespaceId)}/grants`,
    { ...JSON_POST, body: JSON.stringify({ principalType: "User", principalId: email, role }) },
    409,
  );
}

/** Take a grant on one data domain back. A grant that is gone already is not an error. */
export function revokeDomainGrant(namespaceId: string, grantId: string): Promise<void> {
  return write(`/namespaces/${encodeURIComponent(namespaceId)}/grants/${encodeURIComponent(grantId)}`, { method: "DELETE" }, 404);
}

export interface DomainRoleChoice {
  id: string;
  /** the name COA stores with the role (English), for a role the console has no wording for */
  name: string;
}

/** The roles of one data domain a person can be granted, as COA lists them. */
export async function readDomainRoleChoices(namespaceId: string): Promise<DomainRoleChoice[]> {
  const answer = await page(await baseOrThrow(), `/namespaces/${encodeURIComponent(namespaceId)}/roles`);
  if ("error" in answer) throw answer.error === "absent" ? new DataRoleError("failed") : answer.error;
  const roles = Array.isArray(answer.body.roles) ? (answer.body.roles as { roleId?: unknown; name?: unknown }[]) : [];
  return roles
    .map((role) => ({ id: text(role.roleId), name: text(role.name) }))
    .filter((role) => role.id && role.id !== SERVICE_ROLE);
}

/** The roles of one account, read when the component mounts and again on `reload`. */
export function usePersonAccess(
  email: string,
  groups: readonly string[] | null,
): { value: PersonAccessState | null; reload: () => void } {
  const [value, setValue] = useState<PersonAccessState | null>(null);
  const [nonce, setNonce] = useState(0);
  // the list as one value: a new array of the same names is not a reason to ask again
  const names = groups === null ? null : groups.join("\n");
  useEffect(() => {
    if (names === null) return;
    let live = true;
    void readPersonAccess(email, names ? names.split("\n") : []).then((state) => {
      if (live) setValue(state);
    });
    return () => {
      live = false;
    };
  }, [email, names, nonce]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  return { value, reload };
}

/** What the administrator who is looking may change in the data service, read off their
 *  own grants (the listing COA answers for everyone; theirs and their groups'). It decides
 *  nothing: a control for something they may not do is shown off with the reason, and COA
 *  refuses the request anyway. */
export interface ViewerStanding {
  /** holds `platform-admin`: may grant and revoke every role */
  platformAdmin: boolean;
  /** holds a platform role that reads every data domain (`platform-admin`, `platform-viewer`) */
  readsAll: boolean;
  /** the data domains in which they hold a role that grants roles (owner, maintainer) */
  grantsIn: ReadonlySet<string>;
}

const GRANTING_ROLES = new Set(["namespace-owner", "namespace-maintainer"]);
const NOBODY: ViewerStanding = { platformAdmin: false, readsAll: false, grantsIn: new Set() };

export async function readViewerStanding(): Promise<ViewerStanding> {
  try {
    const base = await apiBase();
    if (base === null) return NOBODY;
    const own = await listed(base, "/principals/me/grants", "grants", MOST_GRANT_PAGES);
    if ("error" in own) return NOBODY;
    const grants = own.items as { role?: unknown; namespaceId?: unknown }[];
    const roles = new Set(grants.map((grant) => text(grant.role)));
    return {
      platformAdmin: roles.has("platform-admin"),
      readsAll: roles.has("platform-admin") || roles.has("platform-viewer"),
      grantsIn: new Set(grants.filter((grant) => GRANTING_ROLES.has(text(grant.role))).map((grant) => text(grant.namespaceId))),
    };
  } catch {
    return NOBODY;
  }
}

/** The same, read once when the component mounts; null until it has answered. */
export function useViewerStanding(): ViewerStanding | null {
  const [value, setValue] = useState<ViewerStanding | null>(null);
  useEffect(() => {
    let live = true;
    void readViewerStanding().then((standing) => {
      if (live) setValue(standing);
    });
    return () => {
      live = false;
    };
  }, []);
  return value;
}
