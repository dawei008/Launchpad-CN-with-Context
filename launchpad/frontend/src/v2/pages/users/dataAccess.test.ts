// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  grantDomainRole,
  grantPlatformRole,
  type PersonAccessState,
  readDomainRoleChoices,
  readPersonAccess,
  readViewerStanding,
  revokeDomainGrant,
  revokePlatformGrant,
} from "./dataAccess";
import { DataRoleError } from "./dataCreator";
import { createDataService } from "./dataService.fake";

/**
 * What one account reaches in the data service, as the Users page reads it: with the
 * ADMINISTRATOR'S own session, from the listings COA has. The data service here answers a
 * caller the way COA does, so what these tests pin is what a given administrator is shown
 * of a given account — and that nobody else's grant is ever taken for the account's.
 */
const LI = "li-wei@example.com";
let service: ReturnType<typeof createDataService>;

type Ok = Extract<PersonAccessState, { state: "ok" }>;
function ok(state: PersonAccessState): Ok {
  expect(state.state).toBe("ok");
  return state as Ok;
}

beforeEach(() => {
  service = createDataService();
  service.caller = { email: "root@example.com", groups: [] };
  service.domains = [
    { namespaceId: "ns-sales", name: "sales", displayName: "Sales" },
    { namespaceId: "ns-supply", name: "supply" },
    { namespaceId: "ns-finance", name: "finance", displayName: "Finance" },
  ];
  service.grants = [
    { grantId: "pg-root", namespaceId: "GLOBAL", principalType: "User", principalId: "root@example.com", role: "platform-admin" },
    { grantId: "pg-ops", namespaceId: "GLOBAL", principalType: "Group", principalId: "Admin", role: "platform-admin" },
    { grantId: "pg-li", namespaceId: "GLOBAL", principalType: "User", principalId: LI, role: "namespace-creator", maxNamespaces: 7 },
    { grantId: "g-1", namespaceId: "ns-sales", principalType: "User", principalId: "Li-Wei@Example.com", role: "data-steward" },
    { grantId: "g-2", namespaceId: "ns-sales", principalType: "Group", principalId: "launchpad-users", role: "data-analyst" },
    { grantId: "g-3", namespaceId: "ns-sales", principalType: "User", principalId: "wang@example.com", role: "namespace-owner" },
    { grantId: "g-4", namespaceId: "ns-supply", principalType: "User", principalId: LI, role: "ontology-analyst", tableAllowlist: [] },
    { grantId: "g-5", namespaceId: "ns-finance", principalType: "Group", principalId: "finance-team", role: "data-analyst" },
  ];
  vi.stubGlobal("fetch", vi.fn(service.fetch));
});
afterEach(() => vi.unstubAllGlobals());

describe("readPersonAccess", () => {
  it("lists the account's own grants and its groups', each with where it comes from", async () => {
    const access = ok(await readPersonAccess(LI, ["launchpad-users"]));
    expect(access.platform).toEqual([{ grantId: "pg-li", role: "namespace-creator", via: { kind: "direct" }, limit: 7 }]);
    expect(access.domains.map((domain) => [domain.id, domain.name])).toEqual([
      ["ns-sales", "Sales"],
      ["ns-supply", "supply"],
      ["ns-finance", "Finance"],
    ]);
    expect(access.domainRoles.map((row) => [row.namespaceId, row.role, row.via, row.narrowed])).toEqual([
      // granted under another spelling of the address: the same principal
      ["ns-sales", "data-steward", { kind: "direct" }, false],
      ["ns-sales", "data-analyst", { kind: "group", group: "launchpad-users" }, false],
      // an empty allowlist is a restriction too
      ["ns-supply", "ontology-analyst", { kind: "direct" }, true],
    ]);
    expect([access.domainsRefused, access.more, access.unread]).toEqual([false, false, []]);
  });

  it("takes nobody else's grant, and no group's the account is not in, for the account's", async () => {
    const access = ok(await readPersonAccess(LI, []));
    expect(access.domainRoles.map((row) => row.grantId)).toEqual(["g-1", "g-4"]);
    // the owner of the sales domain, the finance team, the administrators' group: none is li-wei
    const all = JSON.stringify(access);
    for (const foreign of ["g-3", "g-5", "pg-ops", "pg-root", "namespace-owner", "platform-admin"]) expect(all).not.toContain(foreign);
  });

  it("a group is compared the way the data service keys it: a name with an @ in any case", async () => {
    service.grants.push({ grantId: "g-6", namespaceId: "ns-finance", principalType: "Group", principalId: "ops@corp", role: "data-steward" });
    const access = ok(await readPersonAccess(LI, ["Ops@Corp"]));
    expect(access.domainRoles.filter((row) => row.namespaceId === "ns-finance")).toEqual([
      { grantId: "g-6", role: "data-steward", via: { kind: "group", group: "Ops@Corp" }, limit: undefined, namespaceId: "ns-finance", narrowed: false },
    ]);
    // and a group that only looks alike is another group
    const other = ok(await readPersonAccess(LI, ["Finance-Team"]));
    expect(other.domainRoles.some((row) => row.namespaceId === "ns-finance")).toBe(false);
  });

  it("a platform role a group gives is the account's, and says which group", async () => {
    const access = ok(await readPersonAccess(LI, ["Admin"]));
    expect(access.platform).toEqual([
      { grantId: "pg-li", role: "namespace-creator", via: { kind: "direct" }, limit: 7 },
      { grantId: "pg-ops", role: "platform-admin", via: { kind: "group", group: "Admin" }, limit: undefined },
    ]);
  });

  it("an administrator who owns one data domain reads that one, and is not shown platform roles", async () => {
    service.caller = { email: "wang@example.com", groups: [] };
    const access = ok(await readPersonAccess(LI, ["launchpad-users"]));
    expect(access.platform).toEqual({ why: "refused", message: undefined });
    expect(access.domains.map((domain) => domain.id)).toEqual(["ns-sales"]);
    expect(access.domainRoles.map((row) => row.grantId)).toEqual(["g-1", "g-2"]);
  });

  it("an administrator without a role in the data service is told so, not shown an empty account", async () => {
    service.caller = { email: "nobody@example.com", groups: [] };
    const access = ok(await readPersonAccess(LI, []));
    expect(access.platform).toEqual({ why: "refused", message: undefined });
    expect([access.domainsRefused, access.domains, access.domainRoles]).toEqual([true, [], []]);
  });

  it("names a data domain whose grants were not shown instead of reading it as empty", async () => {
    service.sealed.add("ns-supply");
    const access = ok(await readPersonAccess(LI, []));
    expect(access.unread).toEqual([{ id: "ns-supply", name: "supply" }]);
    expect(access.domainRoles.map((row) => row.grantId)).toEqual(["g-1"]);
  });

  it("the built-in administrator has nobody the data service could answer for", async () => {
    service.caller = { email: null, groups: [] };
    expect(await readPersonAccess(LI, [])).toEqual({ state: "problem", why: "no_identity" });
  });

  it("a deployment without data pages shows nothing; an outage says so", async () => {
    service.present = false;
    expect(await readPersonAccess(LI, [])).toEqual({ state: "absent" });
    service.present = true;
    service.down = true;
    expect(await readPersonAccess(LI, [])).toEqual({ state: "problem", why: "failed", message: "Service Unavailable" });
  });

  it("reads and never writes", async () => {
    await readPersonAccess(LI, ["launchpad-users", "Admin"]);
    expect(service.writes()).toEqual([]);
    // the person's platform grants and each group's by principal; the domains; one listing per domain
    expect(service.requests.map((request) => request.path)).toEqual([
      "/grants?principal=User%3A%3Ali-wei%40example.com&maxResults=100",
      "/grants?principal=Group%3A%3Alaunchpad-users&maxResults=100",
      "/grants?principal=Group%3A%3AAdmin&maxResults=100",
      "/namespaces?maxResults=100",
      "/namespaces/ns-sales/grants?maxResults=100",
      "/namespaces/ns-supply/grants?maxResults=100",
      "/namespaces/ns-finance/grants?maxResults=100",
    ]);
  });
});

describe("granting and taking back: the data service decides", () => {
  it("a platform administrator grants a platform role to the account's principal and takes it back", async () => {
    await grantPlatformRole(LI, "platform-viewer");
    expect(service.writes()).toEqual([
      { method: "POST", path: "/grants", body: { principalType: "User", principalId: LI, role: "platform-viewer" } },
    ]);
    const held = service.grants.find((grant) => grant.role === "platform-viewer")!;
    // holding it already is not an error
    await grantPlatformRole(LI, "platform-viewer");
    await revokePlatformGrant(held.grantId);
    expect(service.grants.some((grant) => grant.role === "platform-viewer")).toBe(false);
    // gone already is not an error either
    await revokePlatformGrant(held.grantId);
  });

  it("a role on a data domain is granted as the role alone: no table, column or metric restriction is sent", async () => {
    await grantDomainRole("ns-finance", LI, "data-analyst");
    expect(service.writes()).toEqual([
      { method: "POST", path: "/namespaces/ns-finance/grants", body: { principalType: "User", principalId: LI, role: "data-analyst" } },
    ]);
    await revokeDomainGrant("ns-supply", "g-4");
    expect(service.grants.some((grant) => grant.grantId === "g-4")).toBe(false);
  });

  it.each([
    ["a platform viewer", { email: "viewer@example.com", groups: [] }],
    ["the owner of another data domain", { email: "wang@example.com", groups: [] }],
    ["somebody without a role", { email: "nobody@example.com", groups: [] }],
  ])("%s is refused every write, and nothing changes", async (_who, caller) => {
    service.grants.push({ grantId: "pg-v", namespaceId: "GLOBAL", principalType: "User", principalId: "viewer@example.com", role: "platform-viewer" });
    service.caller = caller;
    const before = JSON.stringify(service.grants);
    for (const write of [
      () => grantPlatformRole(LI, "platform-admin"),
      () => revokePlatformGrant("pg-li"),
      () => grantDomainRole("ns-finance", LI, "namespace-owner"),
      () => revokeDomainGrant("ns-supply", "g-4"),
    ]) {
      const refusal = await write().then(() => null, (err: unknown) => err);
      expect(refusal).toBeInstanceOf(DataRoleError);
      expect((refusal as DataRoleError).why).toBe("refused");
    }
    expect(JSON.stringify(service.grants)).toBe(before);
  });

  it("the owner of a data domain grants and revokes there", async () => {
    service.caller = { email: "wang@example.com", groups: [] };
    await grantDomainRole("ns-sales", "new@example.com", "data-analyst");
    await revokeDomainGrant("ns-sales", "g-1");
    expect(service.grants.filter((grant) => grant.namespaceId === "ns-sales").map((grant) => grant.principalId)).toEqual([
      "launchpad-users", "wang@example.com", "new@example.com",
    ]);
  });
});

describe("what the data service offers and says about the administrator", () => {
  it("offers the roles of the data domain, except the service identity's", async () => {
    expect(await readDomainRoleChoices("ns-sales")).toEqual([
      { id: "namespace-owner", name: "Namespace Owner" },
      { id: "data-steward", name: "Data Steward" },
      { id: "data-analyst", name: "Data Analyst" },
      { id: "regional-auditor", name: "Regional Auditor" },
    ]);
  });

  it.each([
    ["a platform administrator", { email: "root@example.com", groups: [] }, [true, true, []]],
    ["one through the administrators' group", { email: "ops@example.com", groups: ["Admin"] }, [true, true, []]],
    ["the owner of one data domain", { email: "wang@example.com", groups: [] }, [false, false, ["ns-sales"]]],
    ["an analyst through a group", { email: "x@example.com", groups: ["launchpad-users"] }, [false, false, []]],
    ["the built-in administrator", { email: null, groups: [] }, [false, false, []]],
  ])("%s: what they may change", async (_who, caller, [platformAdmin, readsAll, grantsIn]) => {
    service.caller = caller;
    const standing = await readViewerStanding();
    expect([standing.platformAdmin, standing.readsAll, [...standing.grantsIn]]).toEqual([platformAdmin, readsAll, grantsIn]);
  });
});
