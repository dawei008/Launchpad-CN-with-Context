import { describe, expect, it } from "vitest";

import { BUILT_IN_ROLE_ACTIONS } from "../../../coa/utils/data-permissions";
import { CATALOGUES } from "../../../coa/i18n/appMessages";
import { BUILT_IN_ROLE_IDS, localizeRoleAllows, localizeRoleName } from "../../../coa/utils/role-text";
import { AGENT_PERMISSIONS } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { MY_ACCESS_PATH, platformRolesPath } from "../../accessPaths";
import { V2_NAV } from "../../nav";
import { permissionChips } from "../users/common";
import { pagesOpenedBy, permissionDoesKey } from "./permissions";

const at = (catalogue: object, key: string) =>
  key.split(".").reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], catalogue);

describe("what a console permission opens", () => {
  it("every permission an administrator can switch has a sentence, in both languages", () => {
    for (const key of permissionChips(true)) {
      for (const catalogue of [en, zh]) {
        const text = at(catalogue, permissionDoesKey(key));
        expect(typeof text === "string" && text.length > 10, `${key}: ${String(text)}`).toBe(true);
      }
    }
    // and none for the key no route uses
    expect(permissionChips(true)).not.toContain("agents.convert");
    expect(AGENT_PERMISSIONS).toContain("agents.convert");
  });

  it("the pages are the navigation's: the entries that list the permission, in its order", () => {
    expect(pagesOpenedBy("policy.manage", null)).toEqual(["nav.policy"]);
    expect(pagesOpenedBy("memory.manage", null)).toEqual(["nav.memory"]);
    expect(pagesOpenedBy("identity.manage", null)).toEqual(["nav.gateway", "nav.identity", "nav.modelProviders"]);
    for (const key of permissionChips(true)) {
      const fromNav = V2_NAV.flatMap((group) => group.items).filter((item) => item.permissions?.includes(key)).map((item) => item.labelKey);
      expect(pagesOpenedBy(key, null)).toEqual(fromNav);
      expect(fromNav.length, key).toBeGreaterThan(0);
    }
  });

  it("leaves out a page of a module this deployment does not expose", () => {
    expect(pagesOpenedBy("policy.manage", new Set(["agents", "chat"]))).toEqual([]);
    expect(pagesOpenedBy("agents.delete", new Set(["agents", "chat"]))).toEqual(["nav.createAgent"]);
  });
});

describe("what a role of the data service allows", () => {
  const zhT = (message: string) => (CATALOGUES["zh-CN"] as Record<string, string>)[message] ?? message;
  const enT = (message: string) => message;

  it("every built-in role — the ones the seed policies define — has a name and a sentence in both languages", () => {
    expect([...BUILT_IN_ROLE_IDS].sort()).toEqual(Object.keys(BUILT_IN_ROLE_ACTIONS).sort());
    for (const role of BUILT_IN_ROLE_IDS) {
      const english = localizeRoleAllows(role, enT as never)!;
      const chinese = localizeRoleAllows(role, zhT as never)!;
      expect(english.length, role).toBeGreaterThan(30);
      expect(chinese, role).not.toBe(english);
      expect(/[一-鿿]/.test(chinese), role).toBe(true);
      // "data domain" in Chinese, never the storage word
      expect(chinese, role).not.toContain("命名空间");
      expect(localizeRoleName(role, undefined, zhT as never)).not.toBe(role);
    }
  });

  it("says nothing about a role the console does not know", () => {
    expect(localizeRoleAllows("regional-auditor", enT as never)).toBeUndefined();
    expect(localizeRoleAllows(undefined, enT as never)).toBeUndefined();
  });

  it("the sentences follow the seed policies: who grants, who only reads", () => {
    const says = (role: string) => localizeRoleAllows(role, enT as never)!;
    // any-action roles decide who holds a role; nobody else is said to
    for (const [role, actions] of Object.entries(BUILT_IN_ROLE_ACTIONS)) {
      if (role === "namespace-creator" || role === "mcp-service-reader") continue;
      const grants = actions === "*";
      expect(/grants or revokes every role|who holds a role here/.test(says(role)), role).toBe(grants);
      if (!grants) expect(/[Gg]rants no role|withheld/.test(says(role)), role).toBe(true);
    }
    // the two analysts differ by the ontology, and neither sees source tables
    expect(BUILT_IN_ROLE_ACTIONS["data-analyst"]).not.toContain("viewOntology");
    expect(says("data-analyst")).toContain("the ontology and the generated SQL are withheld");
    expect(BUILT_IN_ROLE_ACTIONS["ontology-analyst"]).toContain("viewOntology");
    expect(BUILT_IN_ROLE_ACTIONS["ontology-analyst"]).not.toContain("viewSource");
    expect(says("ontology-analyst")).toContain("Source tables and the generated SQL are withheld");
  });
});

describe("where the pages about people are", () => {
  it("the platform roles are a sub-page of Users for an administrator, of My access for anybody else", () => {
    expect(platformRolesPath(true)).toBe("/v2/users?view=platform-roles");
    expect(platformRolesPath(false)).toBe("/v2/my-access?view=platform-roles");
    expect(MY_ACCESS_PATH).toBe("/v2/my-access");
  });
});
