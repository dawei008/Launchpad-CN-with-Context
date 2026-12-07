import { defineConfig, devices } from "@playwright/test";
import { requireBaseUrl } from "./cn/target";

/**
 * END-TO-END SCENARIO suite — one business storyline (the "Octank HR assistant") that chains
 * every Launchpad-CN module: knowledge → tools → skills → build → use → observe → evaluate →
 * improve → go live → lifecycle.
 *
 * A separate config (not `playwright.config.ts`) so the storyline gets its own naming
 * prefix, evidence folder, ledger and report directory without touching the
 * campaign runs. Like the campaign suite it drives a real, deployed console and creates
 * real AgentCore resources — never part of `make verify`.
 *
 *   cd tests/e2e
 *   export LAUNCHPAD_E2E_BASE_URL=https://<host>:8443
 *   export LAUNCHPAD_E2E_PASSWORD="$(aws ssm get-parameter … --with-decryption …)"   # in-process only
 *   npx playwright test -c scenario.config.ts --list                       # enumerate the steps
 *   npx playwright test -c scenario.config.ts                              # the whole storyline
 *   SCENARIO_RESUME_FROM=s07 npx playwright test -c scenario.config.ts     # resume at a step
 *   npx playwright test -c scenario.config.ts cn/scenario/scenario-cleanup.spec.ts
 */
process.env.E2E_PREFIX ??= "e2es-";
process.env.E2E_EVIDENCE_DIR ??= "scenario/all"; // bulk; curated key shots land in docs/cn/evidence/scenario/ (both git-ignored)
process.env.E2E_LEDGER ??= "../.run/scenario/progress.md"; // tests/e2e/.run/, git-ignored

const baseURL = requireBaseUrl();   // REQUIRED — no default target (cn/target.ts)

export default defineConfig({
  testDir: ".",
  testMatch: /cn\/(auth\.setup|scenario\/.*\.spec)\.ts/,
  fullyParallel: false,
  workers: 1,
  retries: 0,
  // steps chain deploys (≈5 min each), worker jobs (evaluation, 5–20 min) and
  // a canary (≈20 min); each step sets its own ceiling with test.setTimeout
  timeout: 60 * 60 * 1000,
  expect: { timeout: 20_000 },
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report-scenario" }]],
  outputDir: "test-results-scenario",
  use: {
    baseURL,
    ignoreHTTPSErrors: true,
    locale: "en-US",
    viewport: { width: 1440, height: 900 },
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
    actionTimeout: 30_000,
    navigationTimeout: 60_000,
  },
  projects: [
    { name: "setup", testMatch: /cn\/auth\.setup\.ts/ },
    // Two projects in config order give the chain s00 … s09 → s10 → cleanup. Neither depends on
    // the other (both only on `setup`), so a failed
    // step never skips the lifecycle / cleanup half the way a `dependencies` edge would.
    // `scn.STEPS` carries the same order.
    {
      name: "scenario",
      testMatch: /cn\/scenario\/s0\d-.*\.spec\.ts/,
      dependencies: ["setup"],
      use: { ...devices["Desktop Chrome"], storageState: ".auth/state.json" },
    },
    {
      name: "lifecycle",
      testMatch: /cn\/scenario\/(s10-.*|scenario-cleanup)\.spec\.ts/,
      dependencies: ["setup"],
      use: { ...devices["Desktop Chrome"], storageState: ".auth/state.json" },
    },
  ],
});
