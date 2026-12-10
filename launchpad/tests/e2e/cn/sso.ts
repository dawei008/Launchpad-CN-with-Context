/**
 * Signing in to the console the way its users do — at the identity provider.
 *
 * There is no self-registration and no local password (only the built-in
 * administrator has one). A second identity for a test therefore comes into being in three
 * steps, and this module is the one place that knows them:
 *
 *   1. an operator opens the account AT THE PROVIDER, before the run — the identity stack's
 *      `add-user` action, which sets a temporary password:
 *        aws lambda invoke --function-name <prefix>-<env>-idp-init \
 *          --payload '{"action":"add-user","email":"<address>"}' ...
 *      and hands address + password to the run through the environment
 *      (`LAUNCHPAD_E2E_MEMBER_EMAIL`, `LAUNCHPAD_E2E_MEMBER_PASSWORD`);
 *   2. the browser signs in at the provider (`ssoSignIn`): the first time the provider makes
 *      the user replace the temporary password, and the console answers "waiting for
 *      approval" — it has created a `pending` account, nothing more;
 *   3. the built-in administrator approves it and grants the workspace (`provisionMember`).
 *
 * Runtime dependencies: none. Playwright's types only, so the specs (`@playwright/test`), the
 * combination suites and the plain-node crawler (`controls/crawl.mjs`, which loads
 * `playwright` from a path) can all import it. Passwords are never logged.
 */
import type { APIRequestContext, Browser, BrowserContext, Page } from "@playwright/test";
import { randomBytes } from "node:crypto";
import { englishChosen } from "./language";

/** An account at the identity provider. `password` is replaced in place when the provider
 *  forces a change, so the same object signs in again later in the run. */
export interface IdpAccount {
  email: string;
  password: string;
}

/** The console account behind an `IdpAccount`, as the Users API lists it. */
export interface ConsoleMember {
  id: string;
  /** derived by the console from the provider's user name / e-mail — never chosen here */
  username: string;
  email: string;
  status: string;
  role: string;
}

export type SsoOutcome =
  | { kind: "console" }
  | { kind: "pending" }
  | { kind: "refused"; code: string };

const SHELL = '[data-testid="v2-shell"]';

/** The member identity of a run: opened at the provider beforehand, named in the environment. */
export function memberAccount(prefix = "LAUNCHPAD_E2E_MEMBER"): IdpAccount {
  const email = process.env[`${prefix}_EMAIL`];
  const password = process.env[`${prefix}_PASSWORD`];
  if (!email || !password) {
    throw new Error(
      `${prefix}_EMAIL / ${prefix}_PASSWORD are not set: open an account at the identity provider ` +
        "(the identity stack's add-user action) and pass its address and password in the environment",
    );
  }
  return { email: email.trim().toLowerCase(), password };
}

/** A password the realm's policy accepts (length, upper, lower, digit, symbol). Memory only. */
export function newPassword(): string {
  return `Aa1!${randomBytes(15).toString("base64url")}`;
}

/** The address of the built-in administrator's local form (`LOCAL_SIGN_IN_URL` in the
 *  console's `auth/AuthGate.tsx`). Where an identity provider is configured the console links
 *  to it only after a sign-in that found the provider unusable; without one the form is the
 *  page at this address too. */
export const LOCAL_SIGN_IN_URL = "/?auth=local";

/** Opens the built-in administrator's form by its address and leaves it showing. */
export async function openLocalForm(page: Page, base = ""): Promise<void> {
  await page.goto(`${base}${LOCAL_SIGN_IN_URL}`);
  await page.getByTestId("auth-local-form").waitFor({ timeout: 60_000 });
}

/** The built-in administrator signs in with the local form — the one password the console checks. */
export async function signInAsBuiltinAdmin(page: Page, username: string, password: string, base = ""): Promise<void> {
  await openLocalForm(page, base);
  await page.locator("#auth-username").fill(username);
  await page.locator("#auth-password").fill(password);
  await page.locator("#auth-password").press("Enter");
  await page.locator(SHELL).waitFor({ timeout: 60_000 });
}

function onConsole(page: Page, origin: string): boolean {
  return page.url().startsWith(`${origin}/`) || page.url() === origin;
}

/**
 * One sign-in at the provider. The console opened without a session goes straight on to the
 * provider's sign-in, unless it has something to say first (then its own page, whose button
 * leads there). Fills the provider's form when it asks (it does not while its own session is
 * alive and recent enough), and replaces a temporary password when it insists. Returns where
 * the user ended up.
 */
export async function ssoSignIn(page: Page, account: IdpAccount, base = ""): Promise<SsoOutcome> {
  // a refused sign-in comes back as `302 /?auth_error=<code>`; the page removes the code
  // from the address bar at once, so it is read off the callback's own answer
  let refusal = "";
  let answered = false;
  const onResponse = (response: { url(): string; headers(): Record<string, string> }) => {
    if (!response.url().includes("/api/auth/oidc/callback")) return;
    answered = true;
    const location = response.headers()["location"] ?? "";
    refusal = new URL(location, response.url()).searchParams.get("auth_error") ?? "";
  };
  page.on("response", onResponse);
  const opened = await page.goto(`${base}/`);
  // the console's own address: by the time `goto` returns the page may be at the provider
  const origin = new URL(opened?.url() ?? page.url()).origin;
  const password = page.locator("#password");
  const back = page.locator(`${SHELL}, [data-testid="auth-sso"]`);
  await password.or(back).first().waitFor({ timeout: 60_000 });
  if (onConsole(page, origin) && !answered && (await page.getByTestId("auth-sso-button").isVisible())) {
    // the console's own page (it had something to say): its button leads to the provider
    await page.getByTestId("auth-sso-button").click();
    // either the provider's form, or — its session being alive — straight back on the console
    await password.or(back).first().waitFor({ timeout: 60_000 });
  }
  if (!onConsole(page, origin)) {
    const name = page.locator("#username");
    if ((await name.count()) && (await name.isEditable())) await name.fill(account.email);
    await password.fill(account.password);
    await page.locator("#kc-login").click();
    const change = page.locator("#password-new");
    await change.or(back).first().waitFor({ timeout: 60_000 });
    if (!onConsole(page, origin)) {
      // a temporary password: the provider will not go on until it is replaced
      const replacement = newPassword();
      await change.fill(replacement);
      await page.locator("#password-confirm").fill(replacement);
      await page.locator('input[type="submit"], button[type="submit"]').first().click();
      await back.first().waitFor({ timeout: 60_000 });
      account.password = replacement;
    }
  }
  page.off("response", onResponse);
  if (await page.locator(SHELL).isVisible().catch(() => false)) return { kind: "console" };
  if (refusal === "auth.account_pending" || (await page.getByTestId("auth-sso-pending").isVisible().catch(() => false))) {
    return { kind: "pending" };
  }
  return { kind: "refused", code: refusal || "unknown" };
}

/** A fresh browser context without the project's stored (administrator) session; the console
 *  in English, as in every other context of the suites. */
export async function freshContext(browser: Browser, baseURL: string): Promise<BrowserContext> {
  return browser.newContext({
    storageState: englishChosen(baseURL),
    ignoreHTTPSErrors: true,
    baseURL,
    locale: "en-US",
    viewport: { width: 1440, height: 900 },
  });
}

/** The console account of an e-mail address, through an administrator's session. */
export async function findMember(admin: APIRequestContext, email: string, base = ""): Promise<ConsoleMember | null> {
  const res = await admin.get(`${base}/api/users?q=${encodeURIComponent(email)}&limit=50`);
  if (!res.ok()) throw new Error(`GET /api/users?q= → ${res.status()}`);
  const items = ((await res.json()) as { items?: ConsoleMember[] }).items ?? [];
  return items.find((u) => u.email === email) ?? null;
}

export interface ProvisionOptions {
  /** delete an account left by an earlier run first, so this run sees the first sign-in
   *  (pending → approval) again. Default: reuse it. */
  fresh?: boolean;
  /** workspaces to grant with the approval. Default: the default workspace. */
  workspaces?: string[];
  /** leave the account `pending` for the caller to approve (through the Users page, say). */
  approve?: boolean;
  /** what the approval grants: every building permission unless given; `null` grants
   *  nothing (the product's default — a business user). */
  permissions?: Record<string, boolean> | null;
  /** origin to prefix the administrator's requests with, when its request context has no
   *  baseURL of its own. */
  adminBase?: string;
}

/** What an administrator grants someone who builds: every member permission, explicitly.
 *  Nothing is granted by default — a newly approved account is a business user. */
export const BUILDER_PERMISSIONS: Record<string, boolean> = {
  "agents.deploy": true, "agents.delete": true, "eval.run": true,
  "identity.manage": true, "identity.grant": true, "memory.manage": true, "policy.manage": true,
};

/**
 * The member identity, ready to use: signed in once at the provider (so the console has an
 * account for it), approved and granted a workspace by the administrator. Idempotent — an
 * account from an earlier run is brought back to `active` — unless `fresh` asks for the
 * first sign-in to happen again. Returns the console account and the outcome of the
 * sign-in that this call made (`pending` on a first sign-in).
 */
export async function provisionMember(
  admin: APIRequestContext,
  browser: Browser,
  baseURL: string,
  account: IdpAccount,
  options: ProvisionOptions = {},
): Promise<{ member: ConsoleMember; firstSignIn: SsoOutcome }> {
  const workspaces = options.workspaces ?? ["default"];
  const base = options.adminBase ?? "";
  const stale = await findMember(admin, account.email, base);
  if (stale && options.fresh) {
    const gone = await admin.delete(`${base}/api/users/${encodeURIComponent(stale.id)}`);
    if (!gone.ok()) throw new Error(`DELETE stale member → ${gone.status()}`);
  } else if (stale && stale.status === "disabled") {
    // a disabled account is refused at sign-in; an administrator brings it back first
    const back = await admin.patch(`${base}/api/users/${encodeURIComponent(stale.id)}`, { data: { status: "active", workspace_ids: workspaces } });
    if (!back.ok()) throw new Error(`re-enable member → ${back.status()}`);
  }
  const context = await freshContext(browser, baseURL);
  let firstSignIn: SsoOutcome;
  try {
    firstSignIn = await ssoSignIn(await context.newPage(), account);
  } finally {
    await context.close();
  }
  if (firstSignIn.kind === "refused" && firstSignIn.code !== "auth.account_expired") {
    throw new Error(`the member could not sign in at the identity provider: ${firstSignIn.code}`);
  }
  let member = await findMember(admin, account.email, base);
  if (!member) throw new Error("the member signed in at the provider but the console lists no account for the address");
  if (options.approve === false) return { member, firstSignIn };
  if (member.status !== "active" || firstSignIn.kind !== "console") {
    // an account whose validity ran out between runs gets a new window with the approval
    const expired = firstSignIn.kind === "refused";
    const data = {
      status: "active", workspace_ids: workspaces, ...(expired ? { extend_days: 7 } : {}),
      // the suites' member builds things: a new account is a business user until an
      // administrator grants the building permissions, so the approval names them
      ...(options.permissions === null ? {} : { permissions: options.permissions ?? BUILDER_PERMISSIONS }),
    };
    const res = await admin.patch(`${base}/api/users/${encodeURIComponent(member.id)}`, { data });
    if (!res.ok()) throw new Error(`approve member → ${res.status()} ${(await res.text()).slice(0, 200)}`);
    member = (await res.json()) as ConsoleMember;
  }
  return { member, firstSignIn };
}

/** A member session in a fresh context: signs in at the provider and expects the console. */
export async function memberSession(browser: Browser, baseURL: string, account: IdpAccount): Promise<{ page: Page; context: BrowserContext }> {
  const context = await freshContext(browser, baseURL);
  const page = await context.newPage();
  const outcome = await ssoSignIn(page, account);
  if (outcome.kind !== "console") {
    await context.close();
    throw new Error(`member sign-in ended at ${outcome.kind}${outcome.kind === "refused" ? ` (${outcome.code})` : ""}, not in the console`);
  }
  return { page, context };
}

/** A member's `/v1` access credential and where it came from. The token is a secret: mask it
 *  in screenshots, never log it. */
export interface PairedCredential {
  token: string;
  id: string;
  /** the member's console page the pairing was confirmed on (the caller closes `context`) */
  page: Page;
  context: BrowserContext;
}

/**
 * A `/v1` access credential for the member, the way a program gets one (there are no API
 * keys, and the built-in administrator — who has no identity at the provider —
 * cannot have a credential): the program opens a pairing, the member confirms it in the
 * console and types the password again at the identity provider (asked whatever session the
 * browser has), the program collects the credential once.
 *
 * `api` is any request context that reaches the console (the pairing's two calls carry no
 * session); `account` must be an approved member (`provisionMember`).
 */
export async function pairApiCredential(
  api: APIRequestContext,
  browser: Browser,
  baseURL: string,
  account: IdpAccount,
  name: string,
): Promise<PairedCredential> {
  const opened = await api.post(`${baseURL}/v1/auth/pairings`, { data: { client_name: name } });
  if (!opened.ok()) throw new Error(`POST /v1/auth/pairings → ${opened.status()}`);
  const pairing = (await opened.json()) as { device_code: string; user_code: string };
  const { page, context } = await memberSession(browser, baseURL, account);
  try {
    await page.goto(`/v2/api-access?view=pair&code=${encodeURIComponent(pairing.user_code)}`);
    await page.getByTestId("v2-api-pair-details").waitFor({ timeout: 60_000 });
    await page.getByTestId("v2-api-pair-tick").check();
    await page.getByTestId("v2-api-pair-confirm").click();
    // the provider asks for the password again although the browser is signed in
    const password = page.locator("#password");
    await password.waitFor({ timeout: 60_000 });
    const user = page.locator("#username");
    if ((await user.count()) && (await user.isEditable())) await user.fill(account.email);
    await password.fill(account.password);
    await page.locator("#kc-login").click();
    await page.getByTestId("v2-api-pair-confirmed").waitFor({ timeout: 60_000 });
    const collected = await api.post(`${baseURL}/v1/auth/pairings/token`, { data: { device_code: pairing.device_code } });
    if (collected.status() !== 200) throw new Error(`POST /v1/auth/pairings/token → ${collected.status()}`);
    const body = (await collected.json()) as { access_token: string; credential_id: string };
    return { token: body.access_token, id: body.credential_id, page, context };
  } catch (err) {
    await context.close();
    throw err;
  }
}

/** The header a program sends its access credential in. */
export function bearer(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}
