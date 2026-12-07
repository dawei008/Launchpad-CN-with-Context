// The data service behind the console's host, for the tests of the Users page's data card
// and of its reader: grants on the platform and on data domains, held by people and by
// groups, and a caller it answers the way COA does — everything for a platform
// administrator, reads only for a platform viewer, their own data domains for an owner, a
// refusal for somebody without a role, "no identity" for the built-in administrator.
import { sanitizePrincipalKey } from "@coa/shared";

export const BASE = "/api/coa/data";

export interface FakeGrant {
  grantId: string;
  /** "GLOBAL" for a platform grant */
  namespaceId: string;
  principalType: "User" | "Group";
  principalId: string;
  role: string;
  maxNamespaces?: number;
  tableAllowlist?: string[];
}

export interface Caller {
  /** the caller's principal; null = the built-in administrator (no identity) */
  email: string | null;
  groups: string[];
}

export function createDataService() {
  const service = {
    present: true,
    down: false,
    caller: { email: "root@example.com", groups: [] } as Caller,
    domains: [] as { namespaceId: string; name: string; displayName?: string }[],
    grants: [] as FakeGrant[],
    /** data domains whose grants this caller is not shown, whatever their role */
    sealed: new Set<string>(),
    requests: [] as { method: string; path: string; body?: unknown }[],
    serial: 0,
    fetch,
    writes: () => service.requests.filter((request) => request.method !== "GET"),
  };

  const answer = (status: number, body: unknown) =>
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  const refused = () => answer(403, { Message: "User is not authorized to access this resource with an explicit deny" });
  const key = (grant: { principalType: string; principalId: string }) =>
    `${grant.principalType}::${sanitizePrincipalKey(grant.principalId)}`;

  function own(): FakeGrant[] {
    const { email, groups } = service.caller;
    if (!email) return [];
    const mine = new Set([`User::${sanitizePrincipalKey(email)}`, ...groups.map((group) => `Group::${group}`)]);
    return service.grants.filter((grant) => mine.has(key(grant)));
  }
  const holds = (role: string, namespaceId = "GLOBAL") =>
    own().some((grant) => grant.role === role && grant.namespaceId === namespaceId);
  const platformAdmin = () => holds("platform-admin");
  const readsAll = () => platformAdmin() || holds("platform-viewer");
  const reads = (namespaceId: string) => readsAll() || own().some((grant) => grant.namespaceId === namespaceId);
  const grantsIn = (namespaceId: string) =>
    platformAdmin() || holds("namespace-owner", namespaceId) || holds("namespace-maintainer", namespaceId);

  async function fetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname === "/runtime-config.json") return service.present ? answer(200, { apiEndpoint: BASE }) : answer(404, {});
    const method = (init.method ?? "GET").toUpperCase();
    const body = typeof init.body === "string" ? JSON.parse(init.body) : undefined;
    const path = url.pathname.slice(BASE.length);
    service.requests.push({ method, path: path + url.search, body });
    if (service.down) return answer(503, { message: "Service Unavailable" });
    if (service.caller.email === null)
      return answer(403, { code: "data_pages.no_identity", message: "The built-in administrator has no identity" });

    if (path === "/principals/me/grants") return answer(200, { grants: own() });
    // COA refuses its platform-scope listings to a caller without any role
    if (own().length === 0) return refused();

    if (path === "/namespaces" && method === "GET")
      return answer(200, { namespaces: service.domains.filter((domain) => reads(domain.namespaceId)) });

    if (path === "/grants") {
      if (method === "GET") {
        if (!readsAll()) return refused();
        const principal = url.searchParams.get("principal");
        return answer(200, {
          grants: service.grants.filter((grant) => grant.namespaceId === "GLOBAL" && (principal === null || key(grant) === principal)),
        });
      }
      if (!platformAdmin()) return refused();
      const grant = { ...body, namespaceId: "GLOBAL" } as FakeGrant;
      if (service.grants.some((held) => held.namespaceId === "GLOBAL" && key(held) === key(grant) && held.role === grant.role))
        return answer(409, { message: "already exists" });
      service.grants.push({ ...grant, grantId: `pg-new-${(service.serial += 1)}` });
      return answer(201, {});
    }
    let m = path.match(/^\/grants\/([^/]+)$/);
    if (m && method === "DELETE") {
      if (!platformAdmin()) return refused();
      const at = service.grants.findIndex((grant) => grant.namespaceId === "GLOBAL" && grant.grantId === m![1]);
      if (at < 0) return answer(404, { message: "Platform grant not found" });
      service.grants.splice(at, 1);
      return answer(200, {});
    }

    m = path.match(/^\/namespaces\/([^/]+)\/grants$/);
    if (m) {
      const namespaceId = m[1];
      if (method === "GET") {
        // whoever holds a role in the data domain reads its grants (`viewNamespace`)
        if (!reads(namespaceId) || service.sealed.has(namespaceId)) return refused();
        return answer(200, { grants: service.grants.filter((grant) => grant.namespaceId === namespaceId) });
      }
      if (!grantsIn(namespaceId)) return refused();
      const grant = { ...body, namespaceId } as FakeGrant;
      if (service.grants.some((held) => held.namespaceId === namespaceId && key(held) === key(grant) && held.role === grant.role))
        return answer(409, { message: "Grant already exists for this principal and role in namespace" });
      service.grants.push({ ...grant, grantId: `g-new-${(service.serial += 1)}` });
      return answer(201, {});
    }
    m = path.match(/^\/namespaces\/([^/]+)\/grants\/([^/]+)$/);
    if (m && method === "DELETE") {
      if (!grantsIn(m[1])) return refused();
      const at = service.grants.findIndex((grant) => grant.namespaceId === m![1] && grant.grantId === m![2]);
      if (at < 0) return answer(404, { message: "Grant not found" });
      service.grants.splice(at, 1);
      return answer(200, {});
    }
    m = path.match(/^\/namespaces\/([^/]+)\/roles$/);
    if (m && method === "GET") {
      if (!reads(m[1])) return refused();
      return answer(200, {
        roles: [
          { roleId: "namespace-owner", name: "Namespace Owner" },
          { roleId: "data-steward", name: "Data Steward" },
          { roleId: "data-analyst", name: "Data Analyst" },
          { roleId: "mcp-service-reader", name: "MCP Service Reader" },
          { roleId: "regional-auditor", name: "Regional Auditor" },
        ],
      });
    }
    return answer(404, {});
  }

  return service;
}
