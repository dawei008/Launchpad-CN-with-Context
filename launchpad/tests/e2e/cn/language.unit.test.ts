// Hermetic unit test of the suites' language setup: `npm run unit` → node:test, no Playwright, no network.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { test } = require("node:test") as typeof import("node:test");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const assert: typeof import("node:assert/strict") = require("node:assert/strict");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const fs: typeof import("node:fs") = require("node:fs");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const path: typeof import("node:path") = require("node:path");

import type * as Language from "./language";

// explicit extension: Node strips the types in place (same pattern as cn/target.unit.test.ts)
// eslint-disable-next-line @typescript-eslint/no-require-imports
const language = require("./language.ts") as typeof Language;

const E2E = path.resolve(__dirname, "..");
const FRONTEND = path.resolve(E2E, "../../frontend/src/lib/language.ts");

function sources(dir: string, found: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules" || entry.name.startsWith(".")) continue;
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) sources(file, found);
    else if (/\.(ts|mjs|py|sh)$/.test(entry.name) && !entry.name.includes(".unit.test.")) found.push(file);
  }
  return found;
}

test("the suites write the key the console reads", () => {
  const consoleKey = /export const LANGUAGE_KEY = "([^"]+)"/.exec(fs.readFileSync(FRONTEND, "utf8"))?.[1];
  assert.equal(language.LANGUAGE_KEY, consoleKey);
});

test("a context that starts in English stores the choice for the console's origin, and no session", () => {
  assert.deepEqual(language.englishChosen("https://console.example:8443/v2/agents?x=1"), {
    cookies: [],
    origins: [{ origin: "https://console.example:8443", localStorage: [{ name: language.LANGUAGE_KEY, value: "en" }] }],
  });
});

test("every browser context the suites open themselves starts in English", () => {
  // The console does not follow the browser's language: a context opened without the
  // stored choice comes up in Chinese and the English assertions fail one by one.
  const without = sources(E2E)
    .filter((file) => !file.includes(`${path.sep}oidc-local${path.sep}`)) // its own driver, asserts the Chinese console
    .flatMap((file) =>
      fs.readFileSync(file, "utf8").split("\n").flatMap((line, i, all) =>
        /\.newContext\(/.test(line) && !/englishChosen\(/.test(`${line}${all[i + 1] ?? ""}`) ? [`${path.relative(E2E, file)}:${i + 1}`] : []));
  assert.deepEqual(without, []);
});

test("the stored administrator session carries the choice", () => {
  const setup = fs.readFileSync(path.join(__dirname, "auth.setup.ts"), "utf8");
  assert.match(setup, /localStorage\.setItem\(key, "en"\), LANGUAGE_KEY\)/);
  assert.ok(setup.indexOf("LANGUAGE_KEY)") < setup.indexOf("storageState({ path: STATE })"), "chosen before the state is saved");
});

test("nothing writes a key the console does not read", () => {
  const stale = sources(E2E).filter((file) => /i18nextLng|scl\.locale/.test(fs.readFileSync(file, "utf8")));
  assert.deepEqual(stale.map((file) => path.relative(E2E, file)), []);
});
