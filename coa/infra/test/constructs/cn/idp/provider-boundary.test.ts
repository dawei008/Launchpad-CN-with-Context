// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * One place of the infrastructure code knows that the identity provider
 * deployed with the product is Keycloak: `lib/constructs/cn/idp`, and the stack
 * that deploys it. Everything else takes an issuer, addresses and names as
 * values, so that an OpenID Connect provider somebody else runs needs
 * configuration and no code (docs/cn/interfaces/external-idp.md).
 */

import * as fs from "fs";
import * as path from "path";

const INFRA = path.resolve(__dirname, "..", "..", "..", "..");

/** What only the bundled provider has: its realm, and the paths Keycloak serves its endpoints at. */
const KEYCLOAK_SHAPE = /realm|openid-connect/i;

/** The files that may speak of them, and why. */
const BUNDLED_PROVIDER = [
  // The bundled provider's own constructs and the values derived from its shape.
  /^lib\/constructs\/cn\/idp\//,
  // The stack that deploys it (and deploys nothing of it with an external provider).
  /^lib\/stacks\/foundation\/identity-stack\.ts$/,
];

function sources(directory: string): string[] {
  const found: string[] = [];
  for (const entry of fs.readdirSync(path.join(INFRA, directory), {
    withFileTypes: true,
  })) {
    const relative = `${directory}/${entry.name}`;
    if (entry.isDirectory()) found.push(...sources(relative));
    else if (/\.(ts|js|json)$/.test(entry.name)) found.push(relative);
  }
  return found;
}

describe("what the infrastructure code knows of the bundled identity provider", () => {
  const files = [...sources("lib"), ...sources("bin")];
  const naming = files.filter((file) =>
    KEYCLOAK_SHAPE.test(fs.readFileSync(path.join(INFRA, file), "utf8")),
  );

  it("looks at the code it is about", () => {
    expect(files.length).toBeGreaterThan(60);
    expect(files).toContain("bin/app.ts");
    expect(files).toContain("lib/stacks/services/mcp-stack.ts");
    expect(files).toContain("lib/constructs/cn/entry/public-entry.ts");
  });

  it("names a realm or a Keycloak path only in the bundled provider's own module and stack", () => {
    const outside = naming.filter(
      (file) => !BUNDLED_PROVIDER.some((allowed) => allowed.test(file)),
    );
    expect(outside).toEqual([]);
  });

  it("the list of exceptions is not wider than the code", () => {
    for (const allowed of BUNDLED_PROVIDER) {
      expect(naming.some((file) => allowed.test(file))).toBe(true);
    }
  });
});
