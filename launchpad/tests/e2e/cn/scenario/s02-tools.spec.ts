import { expect, test } from "@playwright/test";
import { ledger, registryRecords } from "../helpers";
import { GATEWAY_TARGET, GATEWAY_TOOL_PREFIX, record, snap, stateSet, stepGate } from "./scn";

/**
 * s02 — prepare tools (step 2 of the storyline; cases 5 + 19, read-only half).
 * The shared AWS_IAM gateway `launchpad-gw` carries the target the run names
 * (`LAUNCHPAD_E2E_GATEWAY_TARGET`, e.g. the COA target — the platform ships no tool of its
 * own). The operator confirms it is attachable before the agents of s04 mount it: Registry
 * record APPROVED, `GET /api/tools` lists its `<target>___*` tools, the attachables catalog
 * marks the gateway attachable, and the
 * Gateway governance page renders the tool list. Target add/delete (case 19) is a module test,
 * not part of the storyline.
 */
test("s02 — the gateway target is APPROVED, listed in /api/tools and attachable; governance page renders", async ({ page }, testInfo) => {
  stepGate("s02");
  const records = await registryRecords(page.request);
  const hr = records.find((r) => r.name === GATEWAY_TARGET);
  expect(hr, `${GATEWAY_TARGET} registry record`).toBeTruthy();
  expect(hr!.status).toBe("APPROVED");

  const toolsRes = await page.request.get("/api/tools", { timeout: 60_000 });
  expect(toolsRes.ok(), `GET /api/tools → ${toolsRes.status()}`).toBeTruthy();
  const toolsBody = (await toolsRes.json()) as Record<string, unknown>;
  const names = JSON.stringify(toolsBody).match(new RegExp(`${GATEWAY_TOOL_PREFIX}[A-Za-z0-9_-]+`, "g")) ?? [];
  const tools = Array.from(new Set(names));
  await record(testInfo, "tools.json", toolsBody, `${tools.length} ${GATEWAY_TARGET} tools: ${tools.join(",")}`);
  expect(tools.length, `the gateway offers tools of ${GATEWAY_TARGET}`).toBeGreaterThan(0);

  const attachables = (await (await page.request.get("/api/registry/attachables?refresh=true", { timeout: 60_000 })).json()) as Record<string, unknown>;
  await record(testInfo, "attachables.json", attachables, `keys=${Object.keys(attachables).join(",")}`);
  const gwEntries = JSON.stringify(attachables).match(new RegExp(`"name":\\s*"${GATEWAY_TARGET}"[^}]*"attachable":\\s*(true|false)`));
  ledger(`s02 attachables ${GATEWAY_TARGET} → ${gwEntries?.[1] ?? "not found"}`);
  expect(gwEntries?.[1], `${GATEWAY_TARGET} listed attachable`).toBe("true");

  // the Gateway hub selects its tab with `?tab=tools` (Governance.tsx); the tools list renders one LinkButton per tool
  await page.goto("/v2/governance?tab=tools");
  await expect(page.getByTestId("v2-governance-tools")).toBeVisible({ timeout: 60_000 });
  await expect(page.getByTestId(`v2-governance-tool-${tools[0]}`), `${tools[0]} rendered in the Tools tab`).toBeVisible({ timeout: 60_000 });
  await snap(page, "s02-gateway-tools", tools.join(","));
  await page.goto(`/v2/registry?view=detail&id=${encodeURIComponent(hr!.record_id)}`);
  await snap(page, "s02-registry-gateway-target");

  stateSet("gateway", { record_id: hr!.record_id, tools });
  ledger(`s02 PASS record=${hr!.record_id} tools=${tools.length}`);
});
