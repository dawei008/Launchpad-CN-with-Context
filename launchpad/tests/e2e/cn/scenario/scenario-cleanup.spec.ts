import { expect, test, type APIRequestContext } from "@playwright/test";
import { awsRead, ledger, listAgents, registryRecords, sleep } from "../helpers";
import { exportRuntimeLogs } from "../log-export";
import { isScn, isScnEvaluator, record, runtimeIdOf, SCN_PREFIX, stateAll, stateGet } from "./scn";

/**
 * Tear down everything the storyline created — through the product only, `e2es-` / `e2es_`
 * rows only — in reverse dependency order:
 *   canaries (rollback if running, cleanup) → runs (stop, delete the
 *   deletable) → online configs → datasets (cloud snapshots, then local) → evaluators →
 *   agents (HR assistant → runtime twin → payroll specialist; a consumer before its A2A
 *   provider) → knowledge bases → orphan registry records → the member account.
 * Never: system presets (`eval-worker`), the platform-seeded skill
 * records (`expense-report-writer` stays APPROVED after s03 — product-intended), the
 * bootstrap gateway records. Ends with read-only AWS checks: no `e2es` runtime, role or log group.
 */
interface Done { kind: string; id: string; name?: string; status: number | string }

async function del(api: APIRequestContext, kind: string, url: string, id: string, name: string | undefined, out: Done[]): Promise<void> {
  const res = await api.delete(url);
  out.push({ kind, id, name, status: res.status() });
  ledger(`cleanup ${kind} ${name ?? ""} ${id} DELETE ${url} → ${res.status()} ${(await res.text()).slice(0, 120)}`);
}

/** `e2es-<thing>-<MMDDHHmm>` → ISO start of that minute (this year, or last year if the stamp lies in the future); undefined when no stamp is found. */
function stampStart(names: string[]): string | undefined {
  const stamps = names.map((n) => /-(\d{8})$/.exec(n)?.[1]).filter((s): s is string => !!s).sort();
  if (!stamps.length) return undefined;
  const s = stamps[0];
  const now = new Date();
  let d = new Date(Date.UTC(now.getUTCFullYear(), Number(s.slice(0, 2)) - 1, Number(s.slice(2, 4)), Number(s.slice(4, 6)), Number(s.slice(6, 8))));
  if (d.getTime() > now.getTime()) d = new Date(Date.UTC(now.getUTCFullYear() - 1, Number(s.slice(0, 2)) - 1, Number(s.slice(2, 4)), Number(s.slice(4, 6)), Number(s.slice(6, 8))));
  return d.toISOString();
}

async function settleOwner(api: APIRequestContext, url: string): Promise<void> {
  for (let i = 0; i < 40; i++) {
    const res = await api.get(url, { timeout: 60_000 }).catch(() => null);
    const row = res ? ((await res.json().catch(() => ({}))) as { running_action?: unknown }) : { running_action: "unknown" };
    if (!row.running_action) return;
    await sleep(10_000);
  }
}

test("scenario cleanup — every e2es- / e2es_ object removed in reverse order; read-only AWS shows no e2es runtime / role / log group", async ({ page }, testInfo) => {
  test.setTimeout(60 * 60 * 1000);
  const api = page.request;
  const done: Done[] = [];
  const state = stateAll();
  const agents = (await listAgents(api)).filter((a) => isScn(a.name));
  const agentIds = new Set(agents.map((a) => String(a.id)));
  ledger(`cleanup start agents=${agents.map((a) => a.name).join(",")} state keys=${Object.keys(state).join(",")}`);

  // 1 canaries
  for (const c of (((await (await api.get("/api/runtime-canaries", { timeout: 60_000 })).json()) as { canaries: Array<Record<string, unknown>> }).canaries)) {
    if (!agentIds.has(String(c.champion_agent_id))) continue;
    if ((c.artifacts as Record<string, unknown>)?.cleanup) continue;
    await settleOwner(api, `/api/runtime-canaries/${c.id}`);
    if (c.status === "running") {
      const rb = await api.post(`/api/runtime-canaries/${c.id}/action`, { data: { action: "rollback" } });
      done.push({ kind: "canary-rollback", id: String(c.id), status: rb.status() });
      await settleOwner(api, `/api/runtime-canaries/${c.id}`);
    }
    const res = await api.post(`/api/runtime-canaries/${c.id}/action`, { data: { action: "cleanup" } });
    done.push({ kind: "canary-cleanup", id: String(c.id), status: res.status() });
    await settleOwner(api, `/api/runtime-canaries/${c.id}`);
  }
  // 2 (there are no configuration experiments: no kind to clean up)
  // 3 runs — stop live ones; delete the deletable rows (completed rows have no delete route — 409 is expected)
  for (const r of (((await (await api.get("/api/eval/runs?limit=200", { timeout: 60_000 })).json()) as { runs: Array<Record<string, unknown>> }).runs)) {
    if (!agentIds.has(String(r.agent_id)) && !isScn(r.name)) continue;
    if (["queued", "running", "invoking", "waiting", "evaluating"].includes(String(r.status))) {
      ledger(`cleanup run ${r.id} stop → ${(await api.post(`/api/eval/runs/${r.id}/stop`)).status()}`);
      await sleep(5000);
    }
    await del(api, "run", `/api/eval/runs/${r.id}`, String(r.id), String(r.name ?? ""), done);
  }
  // 4 online configs
  for (const c of (((await (await api.get("/api/eval/online", { timeout: 60_000 })).json()) as { configs: Array<Record<string, unknown>> }).configs)) {
    if (agentIds.has(String(c.agent_id)) || isScn(c.description)) await del(api, "online", `/api/eval/online/${c.config_id}`, String(c.config_id), String(c.description ?? ""), done);
  }
  // 5 datasets — cloud snapshots, then local rows
  for (const d of (((await (await api.get("/api/eval/datasets/cloud", { timeout: 60_000 })).json()) as { datasets: Array<Record<string, unknown>> }).datasets)) {
    const name = String(d.name ?? "");
    if (isScn(name) || name.startsWith(SCN_PREFIX.replace(/-$/, "_"))) await del(api, "cloud-dataset", `/api/eval/datasets/cloud/${d.datasetId ?? d.id}`, String(d.datasetId ?? d.id), name, done);
  }
  for (const d of (((await (await api.get("/api/eval/datasets", { timeout: 60_000 })).json()) as { datasets: Array<Record<string, unknown>> }).datasets)) {
    if (isScn(d.name)) await del(api, "dataset", `/api/eval/datasets/${d.id}`, String(d.id), String(d.name), done);
  }
  // 6 evaluators
  for (const e of (((await (await api.get("/api/eval/evaluators", { timeout: 60_000 })).json()) as { evaluators: Array<Record<string, unknown>> }).evaluators)) {
    if (isScnEvaluator(e.name)) await del(api, "evaluator", `/api/eval/evaluators/${e.id}`, String(e.id), String(e.name), done);
  }
  // 7 agents — consumer first (HR assistant mounts the payroll peer), provider last; log groups must go LAST
  const order = (a: Record<string, unknown>) => (/-hr-runtime-/.test(String(a.name)) ? 1 : /-payroll-/.test(String(a.name)) ? 2 : 0);
  const logGroups: Array<{ name: string; group: string; removed: string[] }> = [];
  // export every runtime log group (DEFAULT + canary stable/treat arms) to the evidence bucket BEFORE the
  // product's teardown deletes them (SCENARIO_LOG_EXPORT=0 skips); the exported list goes to the ledger + attachment
  const runtimeIdsForExport: string[] = [];
  for (const a of agents) {
    const full = (await (await api.get(`/api/agents/${a.id}`, { timeout: 60_000 })).json().catch(() => ({}))) as Record<string, unknown>;
    const rid = runtimeIdOf(full);
    if (rid) runtimeIdsForExport.push(rid);
  }
  const exported = exportRuntimeLogs(runtimeIdsForExport, String(stateGet("stamp") ?? new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "")), "cleanup");
  await record(testInfo, "runtime-logs-export.json", exported, `${exported.filter((g) => g.status === "uploaded").length} groups exported of ${exported.length}`);
  for (const a of [...agents].sort((x, y) => order(x) - order(y))) {
    expect(a.system_key ?? null, "never a system preset").toBeNull();
    const full = (await (await api.get(`/api/agents/${a.id}`, { timeout: 60_000 })).json().catch(() => ({}))) as { arn?: string; resource_id?: string };
    const runtimeId = String(full.resource_id ?? String(full.arn ?? "").split("/").pop() ?? "");
    const res = await api.delete(`/api/agents/${a.id}`, { timeout: 180_000 });
    const body = (await res.json().catch(() => ({}))) as { removed?: string[]; failed?: string[] };
    done.push({ kind: "agent", id: String(a.id), name: String(a.name), status: res.status() });
    ledger(`cleanup agent ${a.name} DELETE → ${res.status()} removed=${JSON.stringify(body.removed)} failed=${JSON.stringify(body.failed)}`);
    if (runtimeId) logGroups.push({ name: String(a.name), group: `/aws/bedrock-agentcore/runtimes/${runtimeId}-DEFAULT`, removed: body.removed ?? [] });
    for (let i = 0; i < 30 && (await listAgents(api)).some((x) => x.id === a.id); i++) await sleep(10_000);
  }
  // 8 knowledge bases
  for (const kb of (((await (await api.get("/api/knowledge-bases", { timeout: 60_000 })).json()) as { items: Array<{ kb_id: string; name: string }> }).items)) {
    if (isScn(kb.name)) await del(api, "kb", `/api/knowledge-bases/${kb.kb_id}`, kb.kb_id, kb.name, done);
  }
  // 9 orphan registry records (A2A rows the teardown may have left) — never the seeded skills / gateway records
  for (const r of (await registryRecords(api)).filter((r) => isScn(r.name))) await del(api, "registry-record", `/api/registry/records/${r.record_id}`, r.record_id, r.name, done);
  // No state file (an interrupted run cleaned from a fresh checkout): bound the time-scoped deletion (API keys)
  // by SCENARIO_CLEANUP_SINCE or by the `-<MMDDHHmm>` stamp of the discovered e2es agents — never by epoch 0,
  // which would delete every key in the workspace.
  const runStart = state.run_start ?? process.env.SCENARIO_CLEANUP_SINCE ?? stampStart(agents.map((a) => String(a.name)));
  ledger(`cleanup time-scoped deletions since ${runStart ?? "(unknown — skipped)"}`);
  // 10 the /v1 access credentials paired by this run are the member's: s05c / s09 revoke theirs, and deleting the
  //    member account below ends whatever is left (a credential never outlives its account)
  // 11 the member account
  // (the console account of this run's identity-provider address — the account at the provider is the operator's and stays)
  const memberEmail = (process.env.LAUNCHPAD_E2E_MEMBER_EMAIL ?? "").trim().toLowerCase();
  for (const u of (((await (await api.get("/api/users", { timeout: 60_000 })).json()) as { items: Array<{ id: string; username: string; email?: string }> }).items).filter((u) => u.username.startsWith(`${SCN_PREFIX}member-`) || (memberEmail !== "" && u.email === memberEmail))) {
    await del(api, "user", `/api/users/${u.id}`, u.id, u.username, done);
  }

  // ── verification (product + read-only AWS) ──
  await sleep(15_000);
  const left = {
    agents: (await listAgents(api)).filter((a) => isScn(a.name)).map((a) => `${a.name}:${a.status}`),
    kbs: (((await (await api.get("/api/knowledge-bases", { timeout: 60_000 })).json()) as { items: Array<{ name: string }> }).items).filter((k) => isScn(k.name)).map((k) => k.name),
    datasets: (((await (await api.get("/api/eval/datasets", { timeout: 60_000 })).json()) as { datasets: Array<{ name: string }> }).datasets).filter((d) => isScn(d.name)).map((d) => d.name),
    evaluators: (((await (await api.get("/api/eval/evaluators", { timeout: 60_000 })).json()) as { evaluators: Array<{ name?: string }> }).evaluators).filter((e) => isScnEvaluator(e.name)).map((e) => e.name),
    online: (((await (await api.get("/api/eval/online", { timeout: 60_000 })).json()) as { configs: Array<{ description?: string; agent_id?: string }> }).configs).filter((c) => isScn(c.description) || agentIds.has(String(c.agent_id))).map((c) => c.description),
    records: (await registryRecords(api)).filter((r) => isScn(r.name)).map((r) => r.name),
  };
  const runtimes = awsRead("bedrock-agentcore-control list-agent-runtimes");
  const scnRuntimes = (runtimes.match(/"agentRuntimeName":\s*"e2es[^"]*"/g) ?? []).map((s) => s.split('"')[3]);
  const roles = awsRead(`iam list-roles --query "Roles[?starts_with(RoleName, 'launchpad-agent-${SCN_PREFIX}')].RoleName"`);
  // the teardown settles a re-created runtime log group with a background re-check (≤ 75 s after the delete),
  // and describe-log-groups is eventually consistent — poll up to 2 min before calling a group residue
  const listLeft = () => logGroups.filter((lg) => awsRead(`logs describe-log-groups --log-group-name-prefix ${lg.group} --query "logGroups[].logGroupName"`).includes(lg.group)).map((lg) => lg.group);
  let logLeft = listLeft();
  for (let i = 0; i < 8 && logLeft.length; i++) {
    ledger(`cleanup log groups still listed (+${15 * (i + 1)}s): ${logLeft.join(",")}`);
    await sleep(15_000);
    logLeft = listLeft();
  }
  for (const lg of logGroups) if (lg.removed.includes("log_groups")) expect(lg.removed[lg.removed.length - 1], `${lg.name}: log_groups is the LAST teardown step`).toBe("log_groups");
  // a 2xx (or 404 — already gone) is a deletion; anything else (409 `run.not_deletable` on the
  // completed runs) is a refused attempt and is reported separately instead of being counted as deleted.
  const isDeleted = (d: Done): boolean => { const st = Number(d.status); return (st >= 200 && st < 300) || st === 404; };
  const deleted = done.filter(isDeleted);
  const refused = done.filter((d) => !isDeleted(d));
  await record(testInfo, "cleanup-summary.json", { deleted, refused, left, runtimes_left: scnRuntimes, roles_left: roles.slice(0, 300), log_groups_left: logLeft }, `deleted ${deleted.length}; refused ${refused.length}${refused.length ? ` (${refused.map((d) => `${d.kind} ${d.id} ${d.status}`).join(", ")})` : ""}; left ${JSON.stringify(left)}; runtimes=${scnRuntimes.length} logGroups=${logLeft.length}`);
  expect(left.agents, "no e2es agents left").toEqual([]);
  expect(left.kbs, "no e2es knowledge bases left").toEqual([]);
  expect(left.datasets, "no e2es datasets left").toEqual([]);
  expect(left.evaluators, "no e2es evaluators left").toEqual([]);
  expect(left.online, "no e2es online configs left").toEqual([]);
  expect(left.records, "no e2es registry records left").toEqual([]);
  expect(scnRuntimes, "no e2es runtime on AWS (read-only list-agent-runtimes)").toEqual([]);
  expect(/launchpad-agent-e2es/.test(roles), "no e2es execution role on AWS").toBe(false);
  expect(logLeft, "no e2es log group re-created after the deletes").toEqual([]);
  ledger(`cleanup done: ${deleted.length} deletions, ${refused.length} refused`);
});
