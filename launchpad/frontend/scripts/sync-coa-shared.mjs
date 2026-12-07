#!/usr/bin/env node
// The data pages import a few constants and types that COA's services share
// (coa/libs/ts-shared — `@coa/shared`). A host checks out launchpad/ only and builds the
// console from that checkout, so the sources are kept in this package, under
// vendor/coa-shared, and this script is how they get there:
//
//   npm run coa:shared
//
// It replaces vendor/coa-shared with the *.ts files of coa/libs/ts-shared/src, unchanged.
// `src/coa-shell/shared-sources.test.ts` fails when the two differ — after a change under
// coa/libs/ts-shared/src, run this and commit the result.
import { cpSync, mkdirSync, readdirSync, rmSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(frontend, "../../coa/libs/ts-shared/src");
const target = join(frontend, "vendor/coa-shared");

rmSync(target, { recursive: true, force: true });
mkdirSync(target, { recursive: true });
const files = readdirSync(source).filter((name) => name.endsWith(".ts")).sort();
for (const name of files) cpSync(join(source, name), join(target, name));
console.log(`vendor/coa-shared is in step with coa/libs/ts-shared/src (${files.length} files)`);
