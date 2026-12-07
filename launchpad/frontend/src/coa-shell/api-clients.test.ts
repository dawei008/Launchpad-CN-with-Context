// @vitest-environment node
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

const frontend = resolve(__dirname, "../..");
const coa = resolve(frontend, "../../coa");

describe("the vendored COA API clients", () => {
  it("were generated from the Smithy models as they are now", () => {
    // COA's own fingerprint of everything the generation reads (coa/scripts/smithy-fingerprint.sh)
    const models = execFileSync("bash", [resolve(coa, "scripts/smithy-fingerprint.sh"), "hash", coa], { encoding: "utf8" }).trim();
    const vendored = readFileSync(resolve(frontend, "vendor/coa-clients/.inputs.sha256"), "utf8").trim();
    // On a mismatch: `make generate` in coa/, then `npm run coa:clients` here, and commit the result.
    expect(vendored).toBe(models);
  });

  it("carry what the bundler and the type checker read", () => {
    for (const name of ["control-plane"]) {
      const dir = resolve(frontend, "vendor/coa-clients", name);
      const pkg = JSON.parse(readFileSync(resolve(dir, "package.json"), "utf8"));
      expect(existsSync(resolve(dir, pkg.module)), `${name}: ${pkg.module}`).toBe(true);
      expect(existsSync(resolve(dir, pkg.types)), `${name}: ${pkg.types}`).toBe(true);
    }
  });
});
