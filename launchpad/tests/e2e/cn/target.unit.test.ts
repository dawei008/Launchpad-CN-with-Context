// Hermetic unit test of the e2e target guard: `npm run unit` → node:test, no Playwright, no network.
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { test } = require("node:test") as typeof import("node:test");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const assert: typeof import("node:assert/strict") = require("node:assert/strict");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const fs: typeof import("node:fs") = require("node:fs");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const path: typeof import("node:path") = require("node:path");

import type * as Target from "./target";

// explicit extension: Node strips the types in place (same pattern as cn/log-export-core.unit.test.ts)
// eslint-disable-next-line @typescript-eslint/no-require-imports
const target = require("./target.ts") as typeof Target;

test("a named console is accepted and normalised", () => {
  assert.equal(target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://203.0.113.7:8443/" }), "https://203.0.113.7:8443");
  assert.equal(target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: " https://console.example:8443 " }), "https://console.example:8443");
  assert.equal(target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://127.0.0.1:18443" }), "https://127.0.0.1:18443");
});

test("no target means no run: there is no default", () => {
  for (const env of [{}, { LAUNCHPAD_E2E_BASE_URL: "" }, { LAUNCHPAD_E2E_BASE_URL: "   " }]) {
    assert.throws(() => target.requireBaseUrl(env), /LAUNCHPAD_E2E_BASE_URL is not set.*no default target/);
  }
});

test("a placeholder address is refused", () => {
  assert.throws(() => target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://198.51.100.10:8443" }), /placeholder address/);
});

test("a host recorded as frozen is refused, however the list is separated or cased", () => {
  for (const list of ["192.0.2.50", "old.example, 192.0.2.50", "192.0.2.50 old.example", "OLD.example,192.0.2.50"]) {
    assert.throws(
      () => target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://192.0.2.50:8443", LAUNCHPAD_E2E_FROZEN_HOSTS: list }),
      /frozen environment/,
    );
  }
  assert.throws(
    () => target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://Old.Example:8443", LAUNCHPAD_E2E_FROZEN_HOSTS: "old.example" }),
    /frozen environment/,
  );
  // another host passes with the same list
  assert.equal(
    target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "https://192.0.2.51:8443", LAUNCHPAD_E2E_FROZEN_HOSTS: "192.0.2.50" }),
    "https://192.0.2.51:8443",
  );
});

test("something that is not an http(s) origin is refused", () => {
  assert.throws(() => target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "console.example:8443" }), /must be an http\(s\) origin|is not a URL/);
  assert.throws(() => target.requireBaseUrl({ LAUNCHPAD_E2E_BASE_URL: "not a url" }), /is not a URL/);
});

test("every config and entry script takes its target from the guard, none carries a fallback address", () => {
  const root = path.resolve(__dirname, "..");
  for (const file of ["playwright.config.ts", "scenario.config.ts", "targeted.config.ts", "combinations.config.ts", "cn/combinations/lib.ts"]) {
    const text = fs.readFileSync(path.join(root, file), "utf8");
    assert.match(text, /requireBaseUrl\(\)/, `${file} does not call requireBaseUrl()`);
    assert.doesNotMatch(text, /LAUNCHPAD_E2E_BASE_URL\s*(\?\?|\|\|)/, `${file} still has a fallback for the base URL`);
    assert.doesNotMatch(text, /baseURL:\s*process\.env\./, `${file} reads the base URL unchecked`);
  }
  const smoke = fs.readFileSync(path.join(root, "cn/api-smoke.sh"), "utf8");
  assert.doesNotMatch(smoke, /LAUNCHPAD_E2E_BASE_URL:-/, "api-smoke.sh still defaults the base URL");
  const core = fs.readFileSync(path.join(root, "cn/log-export-core.ts"), "utf8");
  assert.doesNotMatch(core, /EVIDENCE_BUCKET_DEFAULT/, "the evidence bucket must be named, not defaulted");
});

test("the combination suites' evidence directory is named by the run: there is no default", () => {
  assert.equal(target.requireOutDir({ E2E_COMBO_OUT: " /srv/evidence " }), "/srv/evidence");
  for (const env of [{}, { E2E_COMBO_OUT: "" }, { E2E_COMBO_OUT: "   " }]) {
    assert.throws(() => target.requireOutDir(env), /E2E_COMBO_OUT is not set.*no default/);
  }
  const lib = fs.readFileSync(path.resolve(__dirname, "combinations/lib.ts"), "utf8");
  assert.match(lib, /export const OUT = requireOutDir\(\);/, "lib.ts does not take its evidence directory from the guard");
  assert.doesNotMatch(lib, /E2E_COMBO_OUT\s*(\?\?|\|\|)/, "lib.ts still has a fallback for the evidence directory");
});

test("credential names carry the environment under test, with the backend's rules", () => {
  const env = { LAUNCHPAD_E2E_ENV_NAME: "v3" };
  assert.equal(target.requireEnvName(env), "v3");
  assert.equal(target.gatewayCredential("v3", { LAUNCHPAD_E2E_MODEL_PROVIDER: "litellm" }), "launchpad-litellm-v3");
  assert.equal(target.modelCredential("litellm", "v3"), "launchpad-litellm-v3");
  assert.equal(target.modelKeyParameter("litellm", "v3"), "launchpad-litellm-v3-api-key");
  assert.equal(target.connectionName("crm-key", "v3"), "lpconn-v3-crm-key");
  assert.equal(target.connectionName("lpconn-v3-crm-key", "v3"), "lpconn-v3-crm-key");
});

test("no environment name means no run, and the frozen environments are refused", () => {
  for (const env of [{}, { LAUNCHPAD_E2E_ENV_NAME: "" }, { LAUNCHPAD_E2E_ENV_NAME: " " },
    { LAUNCHPAD_E2E_ENV_NAME: "default" }]) {
    assert.throws(() => target.requireEnvName(env), /name the environment under test/);
  }
  for (const bad of ["V2", "v-2", "prod", "v2 x"]) {
    assert.throws(() => target.requireEnvName({ LAUNCHPAD_E2E_ENV_NAME: bad }), /1-3 lowercase letters or digits/);
  }
});

test("an exact matcher never matches the frozen environment's unsuffixed name", () => {
  const own = target.exactly(target.gatewayCredential("v3", { LAUNCHPAD_E2E_MODEL_PROVIDER: "litellm" }));
  assert.ok(own.test("launchpad-litellm-v3"));
  for (const other of ["launchpad-litellm", "launchpad-litellm-v3x", "x-launchpad-litellm-v3", "launchpad-litellm-p9"]) {
    assert.ok(!own.test(other), other);
  }
  // a loose pattern matches both
  assert.ok(/launchpad-litellm/.test("launchpad-litellm") && /launchpad-litellm/.test("launchpad-litellm-v3"));
});

test("the gateway target and what to ask it are named by the run: no tool is built in", () => {
  for (const env of [{}, { LAUNCHPAD_E2E_GATEWAY_TARGET: "" }, { LAUNCHPAD_E2E_GATEWAY_TARGET: " " }]) {
    assert.throws(() => target.gatewayTarget(env), /LAUNCHPAD_E2E_GATEWAY_TARGET is not set.*No tool is built in/);
  }
  for (const bad of ["my target", "a__b", "-x", "x--y", "tools___list"]) {
    assert.throws(() => target.gatewayTarget({ LAUNCHPAD_E2E_GATEWAY_TARGET: bad }), /must be a gateway target name/);
  }
  assert.equal(target.gatewayTarget({ LAUNCHPAD_E2E_GATEWAY_TARGET: " coa " }), "coa");
  assert.throws(() => target.toolQuestion({}), /LAUNCHPAD_E2E_TOOL_QUESTION is not set.*no default/);
  assert.throws(() => target.toolExpect({ LAUNCHPAD_E2E_TOOL_QUESTION: "q" }), /LAUNCHPAD_E2E_TOOL_EXPECT is not set.*no default/);
  assert.equal(target.toolQuestion({ LAUNCHPAD_E2E_TOOL_QUESTION: " Which metrics exist? " }), "Which metrics exist?");
  assert.equal(target.toolExpect({ LAUNCHPAD_E2E_TOOL_EXPECT: " Net_Revenue " }), "Net_Revenue");
});

test("the model provider and the models are named by the run: nothing is built in", () => {
  for (const env of [{}, { LAUNCHPAD_E2E_MODEL_PROVIDER: "" }, { LAUNCHPAD_E2E_MODEL_PROVIDER: " " }]) {
    assert.throws(() => target.gatewayProvider(env), /No provider is built in/);
  }
  for (const bad of ["LiteLLM", "lite llm", "-x", "x_y"]) {
    assert.throws(() => target.gatewayProvider({ LAUNCHPAD_E2E_MODEL_PROVIDER: bad }), /must be a provider name/);
  }
  assert.equal(target.gatewayProvider({ LAUNCHPAD_E2E_MODEL_PROVIDER: " litellm " }), "litellm");
  assert.throws(() => target.catalogModel(target.MODEL_VAR, {}), /LAUNCHPAD_E2E_MODEL is not set/);
  assert.throws(() => target.catalogModel(target.MODEL_ALT_VAR, { LAUNCHPAD_E2E_MODEL: "litellm.a" }), /LAUNCHPAD_E2E_MODEL_ALT is not set/);
  assert.equal(target.catalogModel(target.MODEL_VAR, { LAUNCHPAD_E2E_MODEL: " litellm.a " }), "litellm.a");
});

test("no suite names a credential of the frozen environment", () => {
  // every credential name in the suites is derived from the environment under test
  const root = __dirname;
  const offenders: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (entry.name !== "node_modules") walk(full);
        continue;
      }
      if (!/\.(ts|sh)$/.test(entry.name) || /target(\.unit\.test)?\.ts$/.test(entry.name)) continue;
      fs.readFileSync(full, "utf8").split("\n").forEach((line, i) => {
        if (/^\s*(\/\/|\*|\/\*|#)/.test(line)) return; // prose
        if (/["'`/]launchpad-(global-bedrock|siliconflow|litellm|ppio)(-api-key)?["'`/]/.test(line)
          || /launchpad-\$\{name\}(-api-key)?[`"']/.test(line)) {
          offenders.push(`${path.relative(root, full)}:${i + 1}`);
        }
      });
    }
  };
  walk(root);
  assert.deepEqual(offenders, []);
});
