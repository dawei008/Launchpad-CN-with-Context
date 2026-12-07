import { test as setup, expect } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { LANGUAGE_KEY } from "./language";
import { signInAsBuiltinAdmin } from "./sso";
import { builtinAdminUsername } from "./target";

const STATE = path.resolve(__dirname, "../.auth/state.json");

/**
 * Signs the built-in administrator in once through the real local form (behind the
 * "administrator signs in with a local password" toggle when an identity provider is
 * configured) and stores the session cookie, with English chosen as the console's language,
 * as Playwright storageState. The password
 * comes from LAUNCHPAD_E2E_PASSWORD only — it is typed into the masked field and never
 * logged or screenshotted. Every other identity signs in at the provider: `sso.ts`.
 */
setup("login as admin and persist storage state", async ({ page }) => {
  const username = builtinAdminUsername();
  const password = process.env.LAUNCHPAD_E2E_PASSWORD;
  if (!password) throw new Error("LAUNCHPAD_E2E_PASSWORD is not set (fetch it in-process from SSM)");

  await signInAsBuiltinAdmin(page, username, password);

  // The shell is up once the sidebar nav renders (either console flavour).
  // the V2 shell renders its sidebar as <aside aria-label="Console navigation">; the classic console keeps <nav>
  await expect(page.locator("nav, aside[aria-label]").first()).toBeVisible({ timeout: 60_000 });
  const status = await page.request.get("/api/auth/status");
  expect(status.ok()).toBeTruthy();
  const body = await status.json();
  expect(body.authenticated).toBe(true);
  expect(body.username).toBe(username);

  // The console is Chinese unless English was chosen; the suites assert English copy. The
  // choice is stored with the session, so every spec starts in English (language.ts).
  await page.evaluate((key) => localStorage.setItem(key, "en"), LANGUAGE_KEY);

  fs.mkdirSync(path.dirname(STATE), { recursive: true });
  await page.context().storageState({ path: STATE });
});
