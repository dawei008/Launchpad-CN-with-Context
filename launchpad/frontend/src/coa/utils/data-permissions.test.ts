// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import type { GrantSummary } from "@coa/control-plane-client";
import {
  BUILT_IN_ROLE_ACTIONS,
  dataPermission,
  type DataAction,
} from "./data-permissions";

const NS = "11111111-1111-4111-8111-111111111111";
const OTHER = "22222222-2222-4222-8222-222222222222";

function grant(role: string, namespaceId?: string): GrantSummary {
  return {
    grantId: `${role}-${namespaceId ?? "platform"}`,
    namespaceId,
    principalType: "USER",
    principalId: "someone",
    role,
    grantedBy: "admin",
    grantedAt: "2026-12-01T00:00:00Z",
  } as GrantSummary;
}

const NAMESPACE_ACTIONS: DataAction[] = [
  "manageNamespace",
  "grantPermissions",
  "manageSource",
  "manageMetric",
  "manageOntology",
];

describe("what a person's own grants include", () => {
  it("is not known before the grants are", () => {
    expect(dataPermission("createNamespace", undefined)).toBe("unknown");
    expect(dataPermission("manageMetric", undefined, NS)).toBe("unknown");
  });

  it("someone without a grant may do none of it", () => {
    expect(dataPermission("createNamespace", [])).toBe("denied");
    for (const action of NAMESPACE_ACTIONS)
      expect(dataPermission(action, [], NS)).toBe("denied");
  });

  it("creating a namespace is a platform administrator's, and the creator role's", () => {
    expect(dataPermission("createNamespace", [grant("platform-admin")])).toBe(
      "allowed",
    );
    expect(
      dataPermission("createNamespace", [grant("namespace-creator")]),
    ).toBe("allowed");
    expect(dataPermission("createNamespace", [grant("platform-viewer")])).toBe(
      "denied",
    );
    // An owner's policy is about their own namespace, not about making one.
    expect(
      dataPermission("createNamespace", [grant("namespace-owner", NS)]),
    ).toBe("denied");
    expect(
      dataPermission("createNamespace", [grant("ontology-analyst", NS)]),
    ).toBe("denied");
  });

  it("the creator role is about creating: it includes nothing in any namespace", () => {
    const grants = [grant("namespace-creator")];
    for (const action of NAMESPACE_ACTIONS) {
      expect(dataPermission(action, grants, NS)).toBe("denied");
      expect(dataPermission(action, grants, OTHER)).toBe("denied");
    }
    // What a creator may do in the namespace they created is the owner's role there.
    const withOwn = [...grants, grant("namespace-owner", NS)];
    for (const action of NAMESPACE_ACTIONS) {
      expect(dataPermission(action, withOwn, NS)).toBe("allowed");
      expect(dataPermission(action, withOwn, OTHER)).toBe("denied");
    }
  });

  it("a platform administrator may do everything in every namespace", () => {
    for (const action of NAMESPACE_ACTIONS)
      expect(dataPermission(action, [grant("platform-admin")], NS)).toBe(
        "allowed",
      );
  });

  it.each(["namespace-owner", "namespace-maintainer"])(
    "%s may do everything in their namespace and nothing in another",
    (role) => {
      for (const action of NAMESPACE_ACTIONS) {
        expect(dataPermission(action, [grant(role, NS)], NS)).toBe("allowed");
        expect(dataPermission(action, [grant(role, NS)], OTHER)).toBe("denied");
      }
    },
  );

  it("a data steward manages sources, metrics and the ontology, not the namespace or its grants", () => {
    const grants = [grant("data-steward", NS)];
    expect(dataPermission("manageSource", grants, NS)).toBe("allowed");
    expect(dataPermission("manageMetric", grants, NS)).toBe("allowed");
    expect(dataPermission("manageOntology", grants, NS)).toBe("allowed");
    expect(dataPermission("manageNamespace", grants, NS)).toBe("denied");
    expect(dataPermission("grantPermissions", grants, NS)).toBe("denied");
  });

  it.each(["data-analyst", "ontology-analyst", "platform-viewer"])(
    "%s only reads",
    (role) => {
      const grants = [
        grant(role, role === "platform-viewer" ? undefined : NS),
      ];
      for (const action of NAMESPACE_ACTIONS)
        expect(dataPermission(action, grants, NS)).toBe("denied");
    },
  );

  it("the roles of a person and of their groups add up", () => {
    const grants = [grant("data-analyst", NS), grant("data-steward", NS)];
    expect(dataPermission("manageMetric", grants, NS)).toBe("allowed");
  });

  it("a role this console does not know is not guessed at", () => {
    expect(dataPermission("manageMetric", [grant("reviewer", NS)], NS)).toBe(
      "unknown",
    );
    expect(dataPermission("createNamespace", [grant("ops-lead")])).toBe(
      "unknown",
    );
    // Unless a known role already answers yes.
    expect(
      dataPermission(
        "manageMetric",
        [grant("reviewer", NS), grant("data-steward", NS)],
        NS,
      ),
    ).toBe("allowed");
    // A custom role in another namespace says nothing about this one.
    expect(dataPermission("manageMetric", [grant("reviewer", OTHER)], NS)).toBe(
      "denied",
    );
  });
});

// The table is the service's seed policies, written down a second time. The
// service decides; if the two differ, a button is disabled for somebody who may
// use it, or enabled for somebody who will be refused.
describe("the table is what the service's seed policies permit", () => {
  const SEED = resolve(
    __dirname,
    "../../../../../coa/libs/common/src/coa_authorization/seed",
  );

  function seedRoles(): Record<string, string[] | "*"> {
    const roles: Record<string, string[] | "*"> = {};
    for (const file of readdirSync(SEED).filter((f) => f.endsWith(".cedar"))) {
      if (file === "default.cedar") continue; // rules for everyone, no role's
      const text = readFileSync(resolve(SEED, file), "utf8").replace(
        /\/\/.*$/gm,
        "",
      );
      const role =
        text.match(/"role":\s*"([a-z-]+)"/)?.[1] ??
        text.match(/globalRoles\.contains\("([a-z-]+)"\)/)?.[1];
      if (!role) throw new Error(`${file}: no role named`);
      const anyAction = /permit\s*\(\s*principal,\s*action,\s*resource\s*\)/.test(
        text,
      );
      roles[role] = anyAction
        ? "*"
        : [
            ...new Set(
              [...text.matchAll(/SCL::Action::"([A-Za-z]+)"/g)].map((m) => m[1]),
            ),
          ].sort();
    }
    return roles;
  }

  it("names the same roles with the same actions", () => {
    const table = Object.fromEntries(
      Object.entries(BUILT_IN_ROLE_ACTIONS).map(([role, actions]) => [
        role,
        actions === "*" ? "*" : [...actions].sort(),
      ]),
    );
    expect(table).toEqual(seedRoles());
  });

  it("no seed policy forbids: a listed action is a permitted one", () => {
    for (const file of readdirSync(SEED).filter(
      (f) => f.endsWith(".cedar") && f !== "default.cedar",
    )) {
      expect(readFileSync(resolve(SEED, file), "utf8")).not.toMatch(
        /^\s*forbid\b/m,
      );
    }
  });
});
