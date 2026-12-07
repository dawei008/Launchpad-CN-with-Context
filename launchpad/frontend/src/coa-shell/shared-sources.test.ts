// @vitest-environment node
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import { coaAlias } from "../../coa.vite";

const frontend = resolve(__dirname, "../..");
const source = resolve(frontend, "../../coa/libs/ts-shared/src");
const vendored = resolve(frontend, "vendor/coa-shared");
const sources = (dir: string) => readdirSync(dir).filter((name) => name.endsWith(".ts")).sort();

describe("the vendored COA shared sources (@coa/shared)", () => {
  it("are coa/libs/ts-shared/src as it is now, file for file", () => {
    // On a mismatch: `npm run coa:shared` here, and commit the result.
    expect(sources(vendored)).toEqual(sources(source));
    for (const name of sources(source)) {
      expect(readFileSync(resolve(vendored, name), "utf8"), name).toBe(readFileSync(resolve(source, name), "utf8"));
    }
  });

  it("are what the build and the type checker resolve the alias to", () => {
    expect(coaAlias["@coa/shared"]).toBe(resolve(vendored, "index.ts"));
    const tsconfig = readFileSync(resolve(frontend, "tsconfig.json"), "utf8");
    expect(tsconfig).toContain('"./vendor/coa-shared/index.ts"');
  });

  it("nothing the console is built from lies outside launchpad/", () => {
    // A host checks out launchpad/ only (infra/ec2/launchpad-cn-ec2.yaml, the sparse rules)
    // and runs `npm run build` there: an alias that climbs out of this package breaks every
    // host. (vitest.coa.config.ts may reach COA's test fixtures — tests never run on a host.)
    for (const [alias, target] of Object.entries(coaAlias)) {
      expect(target.startsWith(frontend + "/"), `${alias} → ${target}`).toBe(true);
      expect(existsSync(target), `${alias} → ${target}`).toBe(true);
    }
    for (const file of ["coa.vite.ts", "vite.config.ts", "tsconfig.json"]) {
      expect(readFileSync(resolve(frontend, file), "utf8"), file).not.toMatch(/\.\.\/\.\.\//);
    }
  });
});
