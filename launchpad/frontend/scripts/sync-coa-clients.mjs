#!/usr/bin/env node
// The data pages call COA's API through the control-plane client that COA generates from its
// Smithy models (`make generate` in coa/, which needs Java). The console is built on hosts that
// have neither, so the generated client is kept in this package, under vendor/coa-clients,
// and this script is how it gets there. COA also generates a data-layer client (its REST query
// interface); no console page calls that interface, so it is not vendored:
//
//   npm run coa:clients [-- <path to a smithy-generated directory>]     (default: ../../coa/smithy-generated)
//
// It refuses a generation that does not match coa/models (the fingerprint COA's own scripts
// stamp), copies the ES modules and the type declarations, and writes the stamp next to
// them. `src/coa-shell/api-clients.test.ts` fails when coa/models moves on without a re-sync.
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const coa = resolve(frontend, "../../coa");
const source = resolve(process.argv[2] ?? join(coa, "smithy-generated"));
const target = join(frontend, "vendor/coa-clients");

const wanted = execFileSync("bash", [join(coa, "scripts/smithy-fingerprint.sh"), "hash", coa], { encoding: "utf8" }).trim();
const stamp = join(source, ".inputs.sha256");
const found = existsSync(stamp) ? readFileSync(stamp, "utf8").trim() : "";
if (found !== wanted) {
  console.error(`${source} was not generated from the current coa/models (wanted ${wanted}, found ${found || "no stamp"}).`);
  console.error("Run `make generate` in coa/ first, or pass a smithy-generated directory that matches.");
  process.exit(1);
}

for (const [name, dir] of [["control-plane", "control-plane-typescript-client"]]) {
  const from = join(source, dir);
  const to = join(target, name);
  rmSync(to, { recursive: true, force: true });
  mkdirSync(to, { recursive: true });
  for (const part of ["dist-es", "dist-types"]) cpSync(join(from, part), join(to, part), { recursive: true });
  const pkg = JSON.parse(readFileSync(join(from, "package.json"), "utf8"));
  // what a bundler and the type checker read; the generator's build scripts and its CommonJS output stay in coa/
  const kept = {
    name: pkg.name,
    version: pkg.version,
    description: `${pkg.description} (generated from coa/models; do not edit, see scripts/sync-coa-clients.mjs)`,
    // generated from this repository's models, so under this repository's license
    license: "Apache-2.0",
    // ES modules only; `main` names them too, for resolvers that do not read `module`
    main: pkg.module,
    module: pkg.module,
    types: pkg.types,
    sideEffects: pkg.sideEffects,
    browser: pkg.browser,
    dependencies: pkg.dependencies,
  };
  writeFileSync(join(to, "package.json"), JSON.stringify(kept, null, 2) + "\n");
}
writeFileSync(join(target, ".inputs.sha256"), wanted + "\n");
console.log(`vendor/coa-clients is in step with coa/models (${wanted.slice(0, 12)})`);
