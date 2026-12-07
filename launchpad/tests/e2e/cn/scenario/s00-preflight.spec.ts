import { expect, test } from "@playwright/test";
import { approveNewMemberThroughUsersPage, ledger, registryRecords } from "../helpers";
import { gatewayCredential } from "../target";
import { EVAL_WORKER_PRESET, GATEWAY_TARGET, HR_SKILL, preset, record, runStamp, SCN_PREFIX, snap, stateSet, stepGate } from "./scn";

/**
 * s00 — preconditions of the storyline on a fresh environment.
 *
 * Nothing is created except the second test identity (a member account used by s05 for the
 * ownership boundary). Every other check is read-only: health, ≥ 12 capabilities with `policy`, the default
 * workspace `ready`, the model-gateway API-key provider `ready`, the gateway target the run
 * names (`LAUNCHPAD_E2E_GATEWAY_TARGET`) registered + APPROVED, the evaluation-worker preset
 * `active`, and the HR skill
 * `expense-report-writer` seeded in the Registry.
 */
test.describe.configure({ mode: "serial" });

test("s00a — environment: health, capabilities, workspace, identity provider, gateway target, worker preset", async ({ page, request }, testInfo) => {
  stepGate("s00");
  const stamp = runStamp();
  ledger(`s00 start stamp=${stamp} base=${testInfo.project.use.baseURL}`);

  const health = await request.get("/api/health", { timeout: 60_000 });
  const hb = await health.json();
  expect(health.status(), "GET /api/health").toBe(200);
  expect(hb.status).toBe("ok");
  expect(hb.region).toBe("cn-northwest-1");

  const caps = (await (await page.request.get("/api/capabilities", { timeout: 60_000 })).json()) as { features: string[] };
  await record(testInfo, "capabilities.json", caps, `${caps.features.length} features`);
  expect(caps.features.length, "≥ 12 features on the default environment (the ten kept modules + evaluation + optimization; + policy where the engine is registered)").toBeGreaterThanOrEqual(12);
  expect(caps.features, "capability policy (the engine is registered)").toContain("policy");
  for (const f of ["evaluation", "optimization"]) expect(caps.features, `capability ${f}`).toContain(f);

  const ws = (await (await page.request.get("/api/workspaces", { timeout: 60_000 })).json()) as { workspaces: Array<Record<string, unknown>> };
  const def = ws.workspaces.find((w) => w.is_default)!;
  expect(def.bootstrap_status, "default workspace bootstrapped").toBe("ready");
  expect(def.region).toBe("cn-northwest-1");

  const conns = (await (await page.request.get("/api/identity/connections", { timeout: 60_000 })).json()) as { connections: Array<{ name: string; kind: string; status: string }> };
  const provider = conns.connections.find((c) => c.name === gatewayCredential());
  expect(provider, "model-gateway API-key provider").toBeTruthy();
  expect(provider!.kind).toBe("api_key");
  expect(provider!.status).toBe("ready");

  // gateway target: registered + APPROVED (case 5); the bootstrap creates none itself
  const records = await registryRecords(page.request);
  const hr = records.find((r) => r.name === GATEWAY_TARGET);
  await record(testInfo, "registry-records.json", records, `${records.length} records`);
  expect(hr, `${GATEWAY_TARGET} record exists in the Registry`).toBeTruthy();
  expect(hr!.status, `${GATEWAY_TARGET} APPROVED`).toBe("APPROVED");
  const skill = records.find((r) => r.name === HR_SKILL);
  expect(skill, `${HR_SKILL} seeded in the Registry`).toBeTruthy();

  // preset: evaluation worker active
  const worker = await preset(page.request, EVAL_WORKER_PRESET);
  await record(testInfo, "eval-worker-preset.json", worker, `status=${worker?.status} release=${worker?.installed_release}`);
  expect(String(worker?.status), "eval-worker preset installed").toBe("active");

  // no leftovers from an earlier storyline run (the cleanup spec must have run)
  const leftovers = records.filter((r) => r.name.startsWith(SCN_PREFIX)).map((r) => r.name);
  ledger(`s00 leftover ${SCN_PREFIX} registry records=${JSON.stringify(leftovers)}`);
  expect(leftovers, "a fresh environment carries no e2es- registry record").toEqual([]);

  await page.goto("/v2");
  await expect(page.getByTestId("v2-kpi-agents")).toBeVisible();
  await snap(page, "s00-overview", `${caps.features.length} features`, { key: true });
  ledger("s00a PASS");
});

test("s00b — second identity: the member signs in at the identity provider for the first time, admin approves it (used by s05 for the ownership boundary)", async ({ page, browser }, testInfo) => {
  stepGate("s00");
  const baseURL = testInfo.project.use.baseURL as string;
  // the account exists at the identity provider (opened before the run — sso.ts); its
  // password lives only in the git-ignored state file and the cleanup deletes the console account
  const { member, account } = await approveNewMemberThroughUsersPage(page, browser, baseURL, "s00");
  const username = member.username;
  await snap(page, "s00-member-approved", username);
  expect(member.status).toBe("active");
  expect(member.role).toBe("member");
  stateSet("member", { username, email: account.email, password: account.password, id: member.id });
  ledger(`s00b PASS member=${username}`);
});
