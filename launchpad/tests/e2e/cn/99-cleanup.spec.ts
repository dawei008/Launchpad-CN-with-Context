import { expect, test } from "@playwright/test";
import { awsRead, E2E_PREFIX, evidence, getAgent, isE2E, ledger, listAgents, sleep } from "./helpers";

/**
 * Tear down the e2e test data through the console, exactly as a user would:
 * every `e2ec-…` agent except the kept one (E2E_KEEP, default `harness` — the
 * case-2/6 agent whose sessions back the observability evidence), every
 * `e2ec-…` knowledge base, the imported sample skill record and the case-12 member
 * account.
 */
test("cleanup: delete e2e agents (except the kept one), KBs and the skill record via the UI", async ({ page }) => {
  // E2E_KEEP: a prefix ("harness" → keep every e2ec-harness-*) or an exact agent name. By default the run keeps
  // nothing of its own.
  const keep = process.env.E2E_KEEP ?? "none";
  const isKept = (name: unknown) => String(name) === keep || String(name).startsWith(`${E2E_PREFIX}${keep}-`);
  ledger(`cleanup start keep=${E2E_PREFIX}${keep}-*`);

  // agents — never a system preset row (`eval-worker` / `launchpad-eval-worker*`)
  const isSystem = (a: Record<string, unknown>) => !!a.system_key || /^launchpad-eval-worker|^eval-worker/.test(String(a.name));
  const agents = (await listAgents(page.request)).filter((a) => isE2E(a.name) && !isKept(a.name) && !isSystem(a));
  await page.goto("/v2/agents");
  await expect(page.getByTestId("v2-agents-table")).toBeVisible();
  // the delete removes the log groups LAST (after the runtime is gone) and no
  // empty log group is re-created by the runtime's trailing OTel flush
  const logGroups: Array<{ name: string; group: string; removed: string[] }> = [];
  for (const a of agents) {
    const name = String(a.name);
    const runtimeId = String(((await getAgent(page.request, String(a.id)).catch(() => ({}))) as { arn?: string }).arn ?? "").split("/").pop() ?? "";
    const btn = page.getByTestId(`v2-agent-delete-${name}`);
    if (!(await btn.isVisible().catch(() => false))) {
      ledger(`cleanup agent ${name}: no delete button (status=${a.status})`);
      continue;
    }
    const delRes = page.waitForResponse((r) => r.url().includes(`/api/agents/${a.id}`) && r.request().method() === "DELETE", { timeout: 120_000 }).catch(() => null);
    await btn.click();
    await page.getByTestId("v2-confirm-ok").click();
    const dr = await delRes;
    const body = dr ? ((await dr.json().catch(() => ({}))) as { removed?: string[]; failed?: string[] }) : {};
    const removed = body.removed ?? [];
    ledger(`cleanup agent ${name} delete → ${dr?.status() ?? "-"} removed=${JSON.stringify(removed)} failed=${JSON.stringify(body.failed ?? [])}`);
    if (runtimeId) logGroups.push({ name, group: `/aws/bedrock-agentcore/runtimes/${runtimeId}-DEFAULT`, removed });
    await page.waitForTimeout(1500);
  }
  for (let i = 0; i < 40; i++) {
    const left = (await listAgents(page.request)).filter((a) => agents.some((x) => x.id === a.id));
    if (left.length === 0) break;
    await sleep(10_000);
  }
  await page.reload();
  await evidence(page, "cleanup-agents-after");
  if (logGroups.length) {
    await sleep(12_000);
    for (const lg of logGroups) {
      const out = awsRead(`logs describe-log-groups --log-group-name-prefix ${lg.group} --query "logGroups[].{n:logGroupName,b:storedBytes,c:creationTime}"`);
      const recreated = out.includes(lg.group);
      const lastStep = lg.removed[lg.removed.length - 1];
      ledger(`cleanup log group ${lg.name}: removed order ends with=${lastStep} log group re-created=${recreated} ${recreated ? out.replace(/\s/g, "").slice(0, 200) : ""}`);
      if (lg.removed.includes("log_groups")) expect(lastStep, `${lg.name}: log_groups is the LAST teardown step`).toBe("log_groups");
      expect(recreated, `${lg.name}: no empty log group re-created after the delete`).toBe(false);
    }
  }

  // knowledge bases
  const kbs = ((await (await page.request.get("/api/knowledge-bases")).json()).items as Array<{ kb_id: string; name: string }>).filter((k) => isE2E(k.name));
  if (kbs.length) {
    await page.goto("/v2/knowledge-bases");
    for (const kb of kbs) {
      const btn = page.getByTestId(`v2-kb-delete-${kb.name}`);
      if (await btn.isVisible().catch(() => false)) {
        await btn.click();
        await page.getByTestId("v2-confirm-ok").click();
        ledger(`cleanup kb ${kb.name} (${kb.kb_id}) delete requested`);
        await page.waitForTimeout(2000);
      } else {
        ledger(`cleanup kb ${kb.name}: no delete button`);
      }
    }
    await page.reload();
    await evidence(page, "cleanup-kbs-after");
  }

  // registry: the imported sample skill and any A2A records left by deleted agents
  const records = (await (await page.request.get("/api/registry/records")).json()).records as Array<{ record_id: string; name: string }>;
  // `expense-report-writer` is platform-seeded — kept (there must be exactly one APPROVED sample record)
  const victims = records.filter((r) => isE2E(r.name) || agents.some((a) => a.name === r.name));
  for (const r of victims) {
    await page.goto(`/v2/registry?view=detail&id=${encodeURIComponent(r.record_id)}`);
    const del = page.getByTestId("v2-registry-delete");
    if (await del.isVisible({ timeout: 10_000 }).catch(() => false)) {
      await del.click();
      await page.getByTestId("v2-confirm-ok").click();
      ledger(`cleanup registry record ${r.name} (${r.record_id}) delete requested`);
      await page.waitForTimeout(1500);
    }
  }

  // the member account of case 12 / spec 31 — the console account of the identity-provider address of this run
  // (LAUNCHPAD_E2E_MEMBER_EMAIL; the account at the provider stays, it is the operator's) and any account an
  // older run registered (admin UI → delete; the product API when the row has no delete action)
  const memberEmail = (process.env.LAUNCHPAD_E2E_MEMBER_EMAIL ?? "").trim().toLowerCase();
  const users = ((await (await page.request.get("/api/users")).json()).items as Array<{ id: string; username: string; email?: string }>).filter((u) => u.username.startsWith(`${E2E_PREFIX}member-`) || (memberEmail !== "" && u.email === memberEmail));
  if (users.length) {
    await page.goto("/v2/users");
    for (const u of users) {
      const btn = page.getByTestId(`v2-users-delete-${u.username}`);
      if (await btn.isVisible({ timeout: 5000 }).catch(() => false)) {
        await btn.click();
        const ok = page.getByTestId("v2-confirm-ok");
        if (await ok.isVisible({ timeout: 2000 }).catch(() => false)) await ok.click();
        ledger(`cleanup user ${u.username} delete requested`);
        await page.waitForTimeout(1000);
      } else {
        const r = await page.request.delete(`/api/users/${u.id}`);
        ledger(`cleanup user ${u.username} (no delete action in the Users page) → DELETE /api/users → ${r.status()}`);
      }
    }
  }
  const remainingAgents = (await listAgents(page.request)).map((a) => `${a.name}:${a.status}`);
  const remainingKbs = ((await (await page.request.get("/api/knowledge-bases")).json()).items as Array<{ name: string }>).map((k) => k.name);
  const remainingRecords = ((await (await page.request.get("/api/registry/records")).json()).records as Array<{ name: string; status: string }>).map((r) => `${r.name}:${r.status}`);
  ledger(`cleanup end agents=${JSON.stringify(remainingAgents)} kbs=${JSON.stringify(remainingKbs)} records=${JSON.stringify(remainingRecords)}`);
});
