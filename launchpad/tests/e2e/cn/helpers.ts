import { expect, type APIRequestContext, type Page, type TestInfo } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { LANGUAGE_KEY, type ConsoleLanguage } from "./language";

// Evidence goes to docs/cn/evidence/default; E2E_EVIDENCE_DIR names another directory under docs/cn/evidence.
export const EVIDENCE_SUBDIR = process.env.E2E_EVIDENCE_DIR ?? "default";
export const EVIDENCE_DIR = path.resolve(__dirname, `../../../docs/cn/evidence/${EVIDENCE_SUBDIR}`);
export const LEDGER = path.resolve(
  __dirname,
  process.env.E2E_LEDGER ?? "../.run/progress.md", // tests/e2e/.run/, git-ignored
);

export function ledger(line: string): void {
  fs.mkdirSync(path.dirname(LEDGER), { recursive: true });
  fs.appendFileSync(LEDGER, `${new Date().toISOString()} ${line}\n`);
}

/** Full-page evidence screenshot into EVIDENCE_DIR. Masks password fields. */
export async function evidence(page: Page, name: string): Promise<string> {
  fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
  const file = path.join(EVIDENCE_DIR, `${name}.png`);
  await page.screenshot({
    path: file,
    fullPage: true,
    mask: [page.locator('input[type="password"]')],
  });
  return file;
}

export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export interface JobView {
  job_id: string;
  status: string;
  [k: string]: unknown;
}

/** Poll GET /api/jobs/{id} until it leaves the running states. Returns the final job. */
export async function waitForJob(
  api: APIRequestContext,
  jobId: string,
  opts: { timeoutMs?: number; intervalMs?: number; onTick?: (j: JobView) => void } = {},
): Promise<JobView> {
  const timeoutMs = opts.timeoutMs ?? 25 * 60 * 1000;
  const intervalMs = opts.intervalMs ?? 15_000;
  const started = Date.now();
  let last: JobView | undefined;
  while (Date.now() - started < timeoutMs) {
    const res = await api.get(`/api/jobs/${jobId}`, { timeout: 60_000 }).catch(() => null); // a stalled GET is a missed poll
    if (res?.ok()) {
      last = (await res.json()) as JobView;
      opts.onTick?.(last);
      const st = String(last.status ?? "").toLowerCase();
      if (!["pending", "queued", "running", "in_progress"].includes(st)) return last;
    }
    await sleep(intervalMs);
  }
  throw new Error(`job ${jobId} still ${last?.status ?? "unknown"} after ${Math.round(timeoutMs / 1000)}s`);
}

export async function getAgent(api: APIRequestContext, agentId: string): Promise<Record<string, unknown>> {
  const res = await api.get(`/api/agents/${agentId}`);
  expect(res.ok(), `GET /api/agents/${agentId} → ${res.status()}`).toBeTruthy();
  return (await res.json()) as Record<string, unknown>;
}

export async function listAgents(api: APIRequestContext): Promise<Array<Record<string, unknown>>> {
  const res = await api.get("/api/agents");
  expect(res.ok()).toBeTruthy();
  const body = (await res.json()) as { agents: Array<Record<string, unknown>> };
  return body.agents;
}

export function attach(testInfo: TestInfo, name: string, body: unknown): Promise<void> {
  return testInfo.attach(name, {
    body: typeof body === "string" ? body : JSON.stringify(body, null, 2),
    contentType: typeof body === "string" ? "text/plain" : "application/json",
  });
}

// Everything this campaign creates is named `e2ec-…` (e2e, console); E2E_PREFIX names another prefix.
export const E2E_PREFIX = process.env.E2E_PREFIX ?? "e2ec-";
export const isE2E = (name: unknown) => String(name).startsWith(E2E_PREFIX);
export function e2eName(suffix: string): string {
  // AgentSpec.name: ^[a-z][a-z0-9-]{2,47}$
  const stamp = new Date().toISOString().slice(5, 16).replace(/[-T:]/g, "").toLowerCase();
  return `${E2E_PREFIX}${suffix}-${stamp}`.slice(0, 48).replace(/-+$/, "");
}

// ── shared flows ──────────────────────────────────────────────────────────

export interface HarnessWizardOpts {
  name: string;
  prompt: string;
  gateways?: string[];
  skills?: string[];
  kbs?: string[];
  longTerm?: boolean;
  evidencePrefix: string;
}

/** Drive the V2 wizard for 方式B (self-built Harness) and return the new agent id. */
export async function createHarnessViaWizard(page: Page, o: HarnessWizardOpts): Promise<string> {
  await page.goto("/v2/agents");
  await page.getByTestId("v2-agent-new").click();
  await page.getByTestId("v2-agent-method-harness").click();
  await page.getByTestId("v2-agent-wizard-next").click();
  await page.getByTestId("v2-agent-name").fill(o.name);
  await page.getByTestId("v2-agent-prompt").fill(o.prompt);
  for (const g of o.gateways ?? []) {
    const box = page.getByTestId("v2-agent-gateways").locator("label", { hasText: g }).locator('input[type="checkbox"]');
    await expect(box, `gateway target ${g} should be attachable`).toBeEnabled();
    await box.check();
  }
  for (const s of o.skills ?? []) {
    const box = page.getByTestId("v2-agent-skills").locator("label", { hasText: s }).locator('input[type="checkbox"]');
    await expect(box, `skill ${s} should be listed`).toBeVisible();
    await box.check();
  }
  for (const k of o.kbs ?? []) {
    const box = page.getByTestId("v2-agent-kbs").locator("label", { hasText: k }).locator('input[type="checkbox"]');
    await expect(box, `knowledge base ${k} should be listed`).toBeVisible();
    await box.check();
  }
  if (o.longTerm) await page.getByTestId("v2-agent-long-term").check();
  await evidence(page, `${o.evidencePrefix}-wizard-configure`);
  await page.getByTestId("v2-agent-wizard-next").click();
  await expect(page.getByTestId("v2-agent-review")).toBeVisible();
  await evidence(page, `${o.evidencePrefix}-wizard-review`);
  await page.getByTestId("v2-agent-wizard-submit").click();
  await expect(page).toHaveURL(/view=detail&id=/, { timeout: 60_000 });
  return new URL(page.url()).searchParams.get("id")!;
}

export interface DeployResult {
  job: JobView;
  agent: Record<string, unknown>;
  seconds: number;
}

/** Poll the latest deployment job of `agentId`; screenshot the stage board; return the outcome. */
export async function waitForDeploy(
  page: Page,
  testInfo: TestInfo,
  agentId: string,
  label: string,
  startedAt = Date.now(),
): Promise<DeployResult> {
  let agent = await getAgent(page.request, agentId);
  const deployments = (agent.deployments as Array<{ job_id: string }>) ?? [];
  const jobId = deployments[0]?.job_id;
  expect(jobId, "deployment job id").toBeTruthy();
  let lastKey = "";
  const job = await waitForJob(page.request, jobId, {
    onTick: (j) => {
      const ev = (j.events as Array<{ stage: string; msg: string }>) ?? [];
      const tail = ev[ev.length - 1];
      const key = tail ? `${tail.stage}:${tail.msg}` : "";
      if (key !== lastKey) {
        lastKey = key;
        ledger(`${label} job ${jobId.slice(0, 8)} ${j.status} ${key.slice(0, 140)}`);
      }
    },
  });
  const seconds = Math.round((Date.now() - startedAt) / 1000);
  await attach(testInfo, `${label}-deploy-job.json`, job);
  agent = await getAgent(page.request, agentId);
  ledger(`${label} deploy ${job.status} in ${seconds}s agent.status=${agent.status}`);
  await page.goto(`/v2/agents?view=detail&id=${encodeURIComponent(agentId)}`);
  await expect(page.getByTestId("v2-agent-log")).toBeVisible();
  await evidence(page, `${label}-deploy-detail`);
  return { job, agent, seconds };
}

export interface ChatResult {
  answer: string;
  sessionId: string;
  toolCalls: number;
  toolNames: string[];
  /** error bubbles rendered in the thread after this turn (0 = clean turn) */
  errors: number;
  seconds: number;
}

/** Send one prompt on the V2 Chat page and wait for the streamed answer to settle. */
/**
 * An error row whose text is an UPSTREAM transient 5xx — the runtime relaying Bedrock's
 * `internalServerException` / `ServiceUnavailable` / throttling — is retried ONCE after a short wait, in the same
 * session, with an `observation:` ledger line. Never on 4xx, policy denials (`policy.denied`, PolicyDenyCard) or any
 * other product error text — those stay the turn's answer so the caller's assertions see them.
 */
export const UPSTREAM_TRANSIENT_RE =
  /internalServerException|ServiceUnavailable(Exception)?|Throttling(Exception)?|Try your request again|too many requests|Read ?timeout|ReadTimeoutError|timed out|\b50[234]\b/i;
const NEVER_RETRY_RE = /policy\.denied|PolicyDeny|forbidden|\b40\d\b|denied by policy/i;
const RETRY_WAIT_MS = 10_000;

export function isUpstreamTransient(answer: string): boolean {
  return UPSTREAM_TRANSIENT_RE.test(answer) && !NEVER_RETRY_RE.test(answer);
}

export async function chatOnce(
  page: Page,
  agentId: string,
  prompt: string,
  o: { sessionId?: string; timeoutMs?: number; noRetry?: boolean } = {},
): Promise<ChatResult> {
  const url = `/v2/chat?agent=${encodeURIComponent(agentId)}${o.sessionId ? `&session=${encodeURIComponent(o.sessionId)}` : ""}`;
  if (!page.url().endsWith(url)) await page.goto(url);
  await expect(page.getByTestId("chat-input")).toBeVisible();
  const bubbles = page.locator(".v2-chat-msg.agent .v2-chat-bub");
  const before = await bubbles.count();
  await page.getByTestId("chat-input").fill(prompt);
  const t0 = Date.now();
  await page.getByTestId("chat-send").click();
  const timeout = o.timeoutMs ?? 5 * 60 * 1000;
  // a turn ends either with a new agent bubble or with an error row (e.g. the runtime's MaxTokensReachedException)
  // — wait for whichever comes first instead of spending the whole timeout on a bubble that never comes
  const errorRows = page.locator(".v2-chat-msg.error, .v2-chat-error");
  const errorsBefore = await errorRows.count();
  await expect
    .poll(async () => (await bubbles.count()) > before || (await errorRows.count()) > errorsBefore, { timeout, message: "agent bubble or error row" })
    .toBe(true);
  const errors = await errorRows.count();
  if (errors > errorsBefore && (await bubbles.count()) === before) {
    // surface the product's error text as the answer so the caller's `errors === 0` / looksLikeError assertions fail fast
    const answer = (await errorRows.last().innerText()).trim();
    await expect(page).toHaveURL(/session=/);
    const sessionId = new URL(page.url()).searchParams.get("session")!;
    if (!o.noRetry && isUpstreamTransient(answer)) {
      // one retry of the same prompt in the same session after a short wait; recorded, never graded
      ledger(`observation: chatOnce retrying once after an upstream transient error row (${RETRY_WAIT_MS / 1000}s wait) — ${answer.slice(0, 160).replace(/\n/g, " ")}`);
      await sleep(RETRY_WAIT_MS);
      const again = await chatOnce(page, agentId, prompt, { ...o, sessionId, noRetry: true });
      return { ...again, seconds: Math.round((Date.now() - t0) / 1000) };
    }
    const toolNames = (await page.getByTestId("tool-call").locator(".mono").allInnerTexts()).map((t) => t.trim());
    return { answer, sessionId, toolCalls: toolNames.length, toolNames, errors, seconds: Math.round((Date.now() - t0) / 1000) };
  }
  await expect(page.locator(".v2-chat-msg.agent").last().getByText(/streaming/i)).toHaveCount(0, { timeout });
  // the input is cleared and re-enabled once the stream is done (Send stays disabled on an empty composer)
  await expect(page.getByTestId("chat-input")).toBeEnabled({ timeout });
  const answer = (await bubbles.last().innerText()).trim();
  await expect(page).toHaveURL(/session=/);
  const sessionId = new URL(page.url()).searchParams.get("session")!;
  const toolNames = (await page.getByTestId("tool-call").locator(".mono").allInnerTexts()).map((t) => t.trim());
  return { answer, sessionId, toolCalls: toolNames.length, toolNames, errors, seconds: Math.round((Date.now() - t0) / 1000) };
}

/** A turn that errored on the product side (runtime error bubble / stream error / echo fallback). */
export function looksLikeError(answer: string): boolean {
  // anchored alternation (an unanchored `/^\[echo|error|…/` matches "error" anywhere, e.g. "error_rate" in a model answer)
  return /^\s*(\[echo|error|exception|traceback|stopped generating|maximum token)/i.test(answer);
}

export const REPO_ROOT = path.resolve(__dirname, "../../..");

/**
 * Walk a registry record through the approval lifecycle in the UI
 * (Draft → Submit for approval → Approve) and return its final status.
 */
export async function approveRecordViaUi(page: Page, recordId: string): Promise<string> {
  await page.goto(`/v2/registry?view=detail&id=${encodeURIComponent(recordId)}`);
  const submit = page.getByTestId("v2-registry-submit");
  const approve = page.getByTestId("v2-registry-approve");
  // a record that is already published (an environment's own sample skill, an earlier run) offers neither
  // button — its detail page shows "disable" instead; there is nothing to walk
  const published = page.getByTestId("v2-registry-disable");
  await expect(submit.or(approve).or(published).first()).toBeVisible({ timeout: 30_000 });
  if (!(await submit.isVisible()) && !(await approve.isVisible())) {
    return String((await (await page.request.get(`/api/registry/records/${recordId}`)).json()).status);
  }
  if (await submit.isVisible()) {
    await submit.click();
    const ok = page.getByTestId("v2-confirm-ok");
    if (await ok.isVisible({ timeout: 1500 }).catch(() => false)) await ok.click();
    await expect(approve).toBeVisible({ timeout: 30_000 });
  }
  await approve.click();
  const ok2 = page.getByTestId("v2-confirm-ok");
  if (await ok2.isVisible({ timeout: 1500 }).catch(() => false)) await ok2.click();
  let status = "";
  for (let i = 0; i < 20; i++) {
    const rec = await (await page.request.get(`/api/registry/records/${recordId}`)).json();
    status = String(rec.status);
    if (status === "APPROVED") break;
    await sleep(1500);
  }
  return status;
}

/**
 * Precondition for gateway attachment: bootstrap leaves the shared
 * gateway's targets unregistered in the local registry, so the wizard offers
 * "No approved gateway targets". The product exposes POST /api/registry/sync-defaults
 * (no console button) to import them; the records then need approval in the UI.
 */
export async function ensureGatewayTargetApproved(page: Page, target: string): Promise<string> {
  let records = (await (await page.request.get("/api/registry/records")).json()).records as Array<{ record_id: string; name: string; status: string }>;
  let rec = records.find((r) => r.name === target);
  if (!rec) {
    const res = await page.request.post("/api/registry/sync-defaults");
    ledger(`sync-defaults → ${res.status()} ${(await res.text()).slice(0, 300)}`);
    records = (await (await page.request.get("/api/registry/records")).json()).records;
    rec = records.find((r) => r.name === target);
  }
  if (!rec) throw new Error(`gateway target ${target} has no registry record even after sync-defaults`);
  if (rec.status !== "APPROVED") {
    const st = await approveRecordViaUi(page, rec.record_id);
    ledger(`registry record ${target} (${rec.record_id}) → ${st}`);
    await evidence(page, `case05-registry-${target}-approved`);
  }
  return rec.record_id;
}

/**
 * E2E_REUSE=1: reuse an already-active `<E2E_PREFIX><prefix>-…` agent from an earlier run of the
 * same case instead of deploying a fresh one (the deploy evidence was captured then).
 */
export async function reusableAgent(api: APIRequestContext, prefix: string): Promise<{ id: string; name: string } | null> {
  if (!process.env.E2E_REUSE) return null;
  const rows = (await listAgents(api)).filter((a) => String(a.name).startsWith(`${E2E_PREFIX}${prefix}-`) && a.status === "active");
  rows.sort((a, b) => String(b.name).localeCompare(String(a.name)));
  return rows[0] ? { id: String(rows[0].id), name: String(rows[0].name) } : null;
}

// ── language, navigation, members and the memory rail ─────────────────────

/** Set the console's language preference (the key the top-bar switch writes, `language.ts`)
 *  and reload, so the page comes up in that language from its first render. */
/**
 * Every address the console's navigation offers the signed-in person. The menu is
 * a top bar of centres (frontend/src/v2/nav.ts) and no one place lists them all: this reads the
 * top bar's entries, opens each centre in turn for its sidebar, and reads the Help and the
 * user menu. Leaves the page where it was.
 */
export async function navHrefs(page: Page): Promise<string[]> {
  const start = page.url();
  const hrefsOf = (selector: string) =>
    page.locator(selector).evaluateAll((as) => as.map((a) => (a as HTMLAnchorElement).getAttribute("href") ?? ""));
  const top = await hrefsOf('[data-testid="v2-centers"] a[href]');
  const found = new Set(top);
  for (const href of top) {
    await page.goto(href);
    await expect(page.getByTestId("v2-shell")).toBeVisible();
    for (const entry of await hrefsOf("aside.v2-side a[href]")) found.add(entry);
  }
  for (const menu of ["v2-help", "v2-user-menu"]) {
    const button = page.getByTestId(menu);
    if ((await button.count()) === 0) continue;
    await button.click();
    for (const entry of await hrefsOf(`[data-testid="${menu}-list"] a[href]`)) found.add(entry);
    await page.keyboard.press("Escape");
  }
  await page.goto(start);
  return [...found];
}

export async function setLanguage(page: Page, lang: ConsoleLanguage): Promise<void> {
  // localStorage is unreachable on about:blank — land on the console first
  if (!/^https?:/.test(page.url())) await page.goto("/v2");
  await page.evaluate(([key, l]) => localStorage.setItem(key, l), [LANGUAGE_KEY, lang]);
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("lang", lang, { timeout: 30_000 });
}

/**
 * Case 1: visible text nodes that look like a raw i18n key
 * (`^[a-z0-9_.]+\.[a-z0-9_.]+$`). Excludes code/pre/input values (ARNs, ids, model ids
 * are rendered in <code>/.mono and are legitimately dotted).
 */
export async function rawI18nKeys(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const re = /^[a-z0-9_.]+\.[a-z0-9_.]+$/;
    const out: string[] = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let n: Node | null;
    while ((n = walker.nextNode())) {
      const text = (n.textContent ?? "").trim();
      if (!text || !re.test(text)) continue;
      const el = n.parentElement;
      if (!el) continue;
      // .v2-users-domains: the Users page lists the e-mail domains of the accounts ("example.com · 2")
      if (el.closest("code, pre, script, style, .mono, textarea, kbd, .v2-users-domains")) continue;
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden") continue;
      if (/^v?\d+(\.\d+)+$/.test(text)) continue; // version numbers (the shell shows "v1.0.8") / decimals
      if (/^\d+(\.\d+)?(ms|s|m|h|d)$/.test(text)) continue; // a duration ("6.6s")
      if ((el.textContent ?? "").includes("@")) continue; // the domain of an e-mail address shown in two parts
      out.push(text);
    }
    return Array.from(new Set(out));
  });
}

/**
 * A member's session in a *fresh* context (no storage state): signs in at the identity
 * provider — members have no local password — and returns the page once the console is up.
 * `account` is the provider account of the run (`sso.memberAccount()`, or the one a spec
 * stored after `sso.provisionMember`).
 */
export async function loginFresh(
  browser: import("@playwright/test").Browser,
  account: import("./sso").IdpAccount,
  baseURL: string,
): Promise<{ page: Page; context: import("@playwright/test").BrowserContext }> {
  const { memberSession } = await import("./sso");
  return memberSession(browser, baseURL, account);
}

/**
 * The second identity of a spec, the way an account comes into being: it exists at the
 * identity provider already (opened by the operator before the run — see `sso.ts`), the
 * browser signs in there once and the console answers "waiting for approval"; the
 * administrator (`page`) then approves it in the Users page, granting the default
 * workspace. Returns the console account (its user name is the console's choice) and the
 * provider account to sign in with. An account left by an earlier run is deleted first, so
 * every run sees the first sign-in.
 */
export async function approveNewMemberThroughUsersPage(
  page: Page,
  browser: import("@playwright/test").Browser,
  baseURL: string,
  label: string,
): Promise<{ member: { id: string; username: string; status: string; role: string; permissions?: unknown; workspaces?: unknown }; account: import("./sso").IdpAccount; firstSignIn: string }> {
  const { memberAccount, provisionMember } = await import("./sso");
  const account = memberAccount();
  const { member: pending, firstSignIn } = await provisionMember(page.request, browser, baseURL, account, { fresh: true, approve: false });
  ledger(`${label} first sign-in at the provider → ${firstSignIn.kind}; console account ${pending.username} status=${pending.status}`);
  expect(firstSignIn.kind, "a first sign-in waits for an administrator").toBe("pending");
  expect(pending.status).toBe("pending");
  await page.goto("/v2/users");
  await expect(page.getByTestId("v2-users-table")).toBeVisible();
  await page.getByTestId(`v2-users-approve-${pending.username}`).click();
  await expect(page.getByTestId("v2-users-approve")).toBeVisible();
  const chip = page.getByTestId("v2-users-approve-ws-default");
  if (await chip.isVisible().catch(() => false)) {
    const on = (await chip.getAttribute("aria-pressed")) === "true" || /\bon\b/.test((await chip.getAttribute("class")) ?? "");
    if (!on) await chip.click();
  }
  // nothing is ticked when the dialog opens (a new account is a business user); the suites'
  // member builds things, so the administrator ticks every building permission here
  const permissionChips = page.locator('[data-testid^="v2-users-approve-perm-"]');
  for (let i = 0; i < (await permissionChips.count()); i += 1) {
    const perm = permissionChips.nth(i);
    expect(await perm.getAttribute("aria-pressed"), "permissions start unticked").toBe("false");
    await perm.click();
  }
  const patchRes = page.waitForResponse((r) => r.url().includes("/api/users/") && r.request().method() === "PATCH");
  await page.getByTestId("v2-users-approve-ok").click();
  const pr = await patchRes;
  const member = await pr.json();
  ledger(`${label} approve ${pending.username} → ${pr.status()} status=${member.status} role=${member.role}`);
  expect(pr.status()).toBe(200);
  return { member, account, firstSignIn: firstSignIn.kind };
}

export interface StrandsWizardOpts {
  name: string;
  prompt: string;
  protocol?: "http" | "a2a";
  a2aSkill?: { name: string; description: string; tags: string };
  evidencePrefix: string;
}

/** Drive the V2 wizard for the Strands (zip_runtime) method; `protocol: "a2a"` publishes an A2A server. */
export async function createStrandsViaWizard(page: Page, o: StrandsWizardOpts): Promise<string> {
  await page.goto("/v2/agents");
  await page.getByTestId("v2-agent-new").click();
  await page.getByTestId("v2-agent-method-zip_runtime").click();
  await page.getByTestId("v2-agent-wizard-next").click();
  await page.getByTestId("v2-agent-name").fill(o.name);
  await page.getByTestId("v2-agent-prompt").fill(o.prompt);
  if (o.protocol === "a2a") {
    await page.getByTestId("v2-agent-protocol-a2a").click();
    await expect(page.getByTestId("v2-agent-a2a-skills")).toBeVisible();
    if (o.a2aSkill) {
      const first = page.getByTestId("v2-agent-a2a-name-0");
      await first.fill(o.a2aSkill.name);
      const row = first.locator("xpath=..");
      await row.locator("input").nth(1).fill(o.a2aSkill.description);
      await row.locator("input").nth(2).fill(o.a2aSkill.tags);
    }
  }
  await evidence(page, `${o.evidencePrefix}-wizard-configure`);
  await page.getByTestId("v2-agent-wizard-next").click();
  await expect(page.getByTestId("v2-agent-review")).toBeVisible();
  await evidence(page, `${o.evidencePrefix}-wizard-review`);
  await page.getByTestId("v2-agent-wizard-submit").click();
  await expect(page).toHaveURL(/view=detail&id=/, { timeout: 60_000 });
  return new URL(page.url()).searchParams.get("id")!;
}

/**
 * Case 2: the Chat memory rail must show ≥ 1 short-term event after the turn
 * WITHOUT a reload. Polls the rail DOM only (never navigates).
 */
export async function memoryRailEvents(page: Page, timeoutMs = 90_000): Promise<number> {
  const started = Date.now();
  let last = 0;
  while (Date.now() - started < timeoutMs) {
    const txt = (await page.getByTestId("memory-panel").innerText().catch(() => "")) ?? "";
    const m = /Short-term events\s*(\d+)|短期事件\s*(\d+)/i.exec(txt.replace(/\n/g, " "));
    last = m ? Number(m[1] ?? m[2]) : last;
    if (last > 0) return last;
    await sleep(3000);
  }
  return last;
}

/** Read-only AWS probe through the CN profile (describe/get/list only). Returns stdout or "ERROR …".
 *  The profile is `LAUNCHPAD_E2E_AWS_PROFILE` (default `cn-northwest-1`). */
export function awsRead(args: string): string {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const { execSync } = require("node:child_process") as typeof import("node:child_process");
  const profile = (process.env.LAUNCHPAD_E2E_AWS_PROFILE ?? "").trim() || "cn-northwest-1";
  if (!/^[A-Za-z0-9._-]+$/.test(profile)) return `ERROR LAUNCHPAD_E2E_AWS_PROFILE is not a profile name`;
  try {
    return execSync(`aws ${args} --profile ${profile} --region cn-northwest-1 --output json`, {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 120_000,
    });
  } catch (err) {
    return `ERROR ${(err as { stderr?: string }).stderr ?? String(err)}`.slice(0, 500);
  }
}

export async function registryRecords(api: APIRequestContext): Promise<Array<{ record_id: string; name: string; type: string; status: string }>> {
  return ((await (await api.get("/api/registry/records")).json()).records ?? []) as Array<{ record_id: string; name: string; type: string; status: string }>;
}

/** Active agent of this run by prefix (e.g. "harness"), newest first. */
export async function activeAgent(api: APIRequestContext, prefix: string): Promise<{ id: string; name: string } | null> {
  const rows = (await listAgents(api)).filter((a) => String(a.name).startsWith(`${E2E_PREFIX}${prefix}-`) && a.status === "active");
  rows.sort((a, b) => String(b.name).localeCompare(String(a.name)));
  return rows[0] ? { id: String(rows[0].id), name: String(rows[0].name) } : null;
}

// ── state, wizard and page helpers ────────────────────────────────────────

/** Small JSON state shared between spec files of one run (git-ignored, next to the auth state). */
const STATE_FILE = path.resolve(__dirname, "../.auth/e2e-state.json");
export function stateGet<T = unknown>(key: string): T | undefined {
  try {
    return (JSON.parse(fs.readFileSync(STATE_FILE, "utf8")) as Record<string, T>)[key];
  } catch {
    return undefined;
  }
}
export function stateSet(key: string, value: unknown): void {
  let cur: Record<string, unknown> = {};
  try {
    cur = JSON.parse(fs.readFileSync(STATE_FILE, "utf8")) as Record<string, unknown>;
  } catch {
    /* first write */
  }
  cur[key] = value;
  fs.mkdirSync(path.dirname(STATE_FILE), { recursive: true });
  fs.writeFileSync(STATE_FILE, JSON.stringify(cur, null, 2));
}

export interface ByocWizardOpts {
  name: string;
  zip: string;
  entrypoint?: string;
  evidencePrefix: string;
}

/** Drive the V2 wizard for a BYOC code zip and return the new agent id. */
export async function createByocViaWizard(page: Page, o: ByocWizardOpts): Promise<string> {
  await page.goto("/v2/agents");
  await page.getByTestId("v2-agent-new").click();
  await page.getByTestId("v2-agent-method-byoc").click();
  await page.getByTestId("v2-agent-wizard-next").click();
  await page.getByTestId("v2-agent-name").fill(o.name);
  await page.getByTestId("v2-agent-byoc-kind-code_zip").click();
  await page.getByTestId("v2-agent-byoc-file").setInputFiles(o.zip);
  await expect(page.getByTestId("v2-agent-byoc-uploaded")).toBeVisible({ timeout: 120_000 });
  await expect(page.getByTestId("v2-agent-byoc-uploaded")).toHaveText(new RegExp(path.basename(o.zip).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  const want = o.entrypoint ?? "main.py";
  const entry = page.getByTestId("v2-agent-byoc-entrypoint");
  if ((await entry.evaluate((el) => el.tagName)) === "INPUT") {
    await entry.fill(want);
  } else if (!new RegExp(want.replace(".", "\\.")).test(await entry.innerText())) {
    await entry.click();
    await page.getByRole("option", { name: want }).click();
  }
  await expect(page.getByTestId("v2-agent-byoc-models")).toBeVisible();
  await evidence(page, `${o.evidencePrefix}-byoc-configure`);
  await page.getByTestId("v2-agent-wizard-next").click();
  await expect(page.getByTestId("v2-agent-review")).toBeVisible();
  await evidence(page, `${o.evidencePrefix}-byoc-review`);
  await page.getByTestId("v2-agent-wizard-submit").click();
  await expect(page).toHaveURL(/view=detail&id=/, { timeout: 60_000 });
  return new URL(page.url()).searchParams.get("id")!;
}

export interface ClassicPresetsOpen {
  /** ms until the presets panel (any install-/uninstall- button or the panel root) rendered; -1 = never */
  readyMs: number;
  /** AuthGate spinner seen (`data-testid=v2-auth-loading`) and its `data-reason` samples with timings */
  stall: Array<{ atMs: number; reason: string | null }>;
  reloads: number;
}

/**
 * Open the `/agents/new` System-presets panel (the one page left of the classic console —
 * it has no V2 twin yet) and attribute a stuck full-page
 * spinner (the panel may never mount after a reload in the e2e browser; the page carries
 * `data-testid=v2-auth-loading` + `data-reason=auth|workspace` for that). Samples the
 * spinner every 5 s, reloads once after `reloadAfterMs`, screenshots the stall.
 */
export async function openClassicPresets(page: Page, label: string, o: { timeoutMs?: number; reloadAfterMs?: number } = {}): Promise<ClassicPresetsOpen> {
  const timeoutMs = o.timeoutMs ?? 120_000;
  const reloadAfterMs = o.reloadAfterMs ?? 45_000;
  const t0 = Date.now();
  const out: ClassicPresetsOpen = { readyMs: -1, stall: [], reloads: 0 };
  await page.goto("/agents/new");
  const panel = page.locator('[data-testid^="install-"], [data-testid^="uninstall-"], [data-testid^="repair-"], [data-testid="preset-release"]').first();
  const spinner = page.getByTestId("v2-auth-loading");
  let reloaded = false;
  while (Date.now() - t0 < timeoutMs) {
    if (await panel.isVisible().catch(() => false)) {
      out.readyMs = Date.now() - t0;
      break;
    }
    if (await spinner.isVisible().catch(() => false)) {
      const reason = await spinner.getAttribute("data-reason").catch(() => null);
      out.stall.push({ atMs: Date.now() - t0, reason });
      if (out.stall.length === 1 || out.stall.length % 6 === 0) {
        await evidence(page, `${label}-authgate-stall-${out.stall.length}`);
        ledger(`${label} /agents/new AuthGate spinner visible at +${Math.round((Date.now() - t0) / 1000)}s data-reason=${reason}`);
      }
    }
    if (!reloaded && Date.now() - t0 > reloadAfterMs) {
      reloaded = true;
      out.reloads += 1;
      ledger(`${label} /agents/new still not mounted after ${Math.round(reloadAfterMs / 1000)}s — one reload`);
      await page.reload();
    }
    await sleep(5000);
  }
  ledger(`${label} /agents/new presets panel ready=${out.readyMs >= 0 ? `${out.readyMs}ms` : "NEVER"} spinnerSamples=${out.stall.length} reasons=${JSON.stringify([...new Set(out.stall.map((s) => s.reason))])} reloads=${out.reloads}`);
  return out;
}

/** Open a V2 <Select> by test id and pick the option whose label matches. */
export async function selectV2(page: Page, testId: string, option: RegExp | string): Promise<void> {
  await page.getByTestId(testId).click();
  const popup = page.getByTestId("v2-select-popup");
  await expect(popup).toBeVisible({ timeout: 10_000 });
  await popup.getByRole("option", { name: option }).first().click();
}

/** Labels offered by a V2 <Select> (opens and closes it). */
export async function selectOptions(page: Page, testId: string): Promise<string[]> {
  await page.getByTestId(testId).click();
  const popup = page.getByTestId("v2-select-popup");
  await expect(popup).toBeVisible({ timeout: 10_000 });
  const labels = (await popup.getByRole("option").allInnerTexts()).map((s) => s.trim());
  await page.keyboard.press("Escape");
  return labels;
}
