import { defineConfig, devices } from "@playwright/test";
import { requireBaseUrl } from "./cn/target";

/**
 * UI combination suites (tests/e2e/cn/combinations/): wizard pairwise, page
 * pairwise and the seeded UI random walk against a live console. NOT part of `make verify`
 * (the generators / spec tables ARE — `node --test cn/combinations/*.unit.test.ts`).
 *
 *   LAUNCHPAD_E2E_BASE_URL          https://<host>:8443 (REQUIRED — no default host)
 *   LAUNCHPAD_E2E_PASSWORD          admin password, fetched in-process from SSM — never on disk
 *   LAUNCHPAD_E2E_MEMBER_EMAIL / LAUNCHPAD_E2E_MEMBER_PASSWORD
 *                                        the member fixture: an account opened at the identity provider before the run
 *   E2E_COMBO_OUT                        evidence dir (REQUIRED — no default; cn/target.ts refuses an unset value)
 *   E2E_COMBO_SEED                       pairwise / random-walk seed (default 16)
 *   E2E_COMBO_LIVE_CAP                   live wizard submissions per wizard (default 6)
 *
 *   npx playwright test -c combinations.config.ts cn/combinations/w1-agent-pairwise.spec.ts
 *
 * Each spec signs in through the API on its own browser context (no storageState file).
 */
export default defineConfig({
  testDir: "./cn/combinations",
  testMatch: /.*\.spec\.ts/,
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 120 * 60 * 1000,
  expect: { timeout: 15_000 },
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report-combinations" }]],
  outputDir: "test-results-combinations",
  use: {
    ...devices["Desktop Chrome"],
    baseURL: requireBaseUrl(),
    ignoreHTTPSErrors: true,
    locale: "en-US",
    viewport: { width: 1600, height: 1000 },
    screenshot: "off",
    trace: "off",
    actionTimeout: 20_000,
    navigationTimeout: 60_000,
  },
});
