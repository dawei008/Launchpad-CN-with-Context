import { expect, test } from "@playwright/test";
import { attach, chatOnce, createHarnessViaWizard, e2eName, evidence, ledger, waitForDeploy } from "./helpers";

/**
 * Case 8 (part 2) — one new Harness agent mounts the approved expense-report-writer skill
 * and drafts an expense report with it.
 */
test("case 8b: agent with the skill mounted drafts the expense report with it", async ({ page }, testInfo) => {
  const records = (await (await page.request.get("/api/registry/records")).json()).records as Array<{ name: string; status: string }>;
  const skill = records.find((r) => r.name === "expense-report-writer" && r.status === "APPROVED");
  expect(skill, "case 8a must have approved the skill").toBeTruthy();

  const name = e2eName("skill");
  ledger(`case8b start name=${name}`);
  const t0 = Date.now();
  const agentId = await createHarnessViaWizard(page, {
    name,
    prompt: "You are the Aurora Deck finance assistant. For expense reports, follow the expense-report-writer skill.",
    skills: ["expense-report-writer"],
    evidencePrefix: "case78",
  });
  ledger(`case8b agent created id=${agentId}`);
  const dep = await waitForDeploy(page, testInfo, agentId, "case78", t0);
  expect(dep.job.status, `deploy job failed: ${dep.job.error ?? ""}`).toBe("succeeded");
  expect(dep.agent.status).toBe("active");

  const rep = await chatOnce(page, agentId, "Draft my expense report: employee EMP-1024, 2026-10-01 to 2026-10-03, travel $420 (receipt yes), meals $38 (receipt yes), lodging $610 (receipt yes).");
  await attach(testInfo, "skill-answer.txt", rep.answer);
  ledger(`case8b skill chat ${rep.seconds}s: ${rep.answer.slice(0, 240).replace(/\n/g, " ")}`);
  await evidence(page, "case08-agent-skill-report");
  // case 8: the skill task completes in one turn with no MaxTokensReached error turn
  expect(rep.errors, "skill turn has no error bubble").toBe(0);
  expect(rep.answer).not.toMatch(/maximum token|MaxTokensReached|stopped generating/i);
  expect(rep.answer).toMatch(/EMP-1024/);
  expect(rep.answer).toMatch(/travel|lodging|meals/i);
  expect(rep.answer).toMatch(/1[,.]?068|1068/); // 420 + 38 + 610
  ledger(`case8b end PASS agent=${agentId} session=${rep.sessionId} deploy=${dep.seconds}s`);
});
