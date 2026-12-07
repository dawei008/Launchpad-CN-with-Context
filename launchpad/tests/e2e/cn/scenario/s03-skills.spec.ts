import { expect, test } from "@playwright/test";
import { approveRecordViaUi, ledger, registryRecords } from "../helpers";
import { gotoRendered, HR_SKILL, record, snap, stateSet, stepGate } from "./scn";

/**
 * s03 — prepare skills (step 3 of the storyline; case 8).
 *
 * The platform seeds the HR skill `expense-report-writer` in the Registry (s00 checks it is
 * there). A seeded record arrives DRAFT / PENDING_APPROVAL and the agent wizard only offers
 * APPROVED skills, so the operator approves it through the Registry page. The APPROVED record
 * is what the HR assistant mounts in s04.
 */
test("s03 — the seeded HR skill is APPROVED in the Registry and ready for the agent wizard", async ({ page }, testInfo) => {
  stepGate("s03");
  test.setTimeout(10 * 60 * 1000);
  const seeded = (await registryRecords(page.request)).find((r) => r.name === HR_SKILL);
  expect(seeded, `${HR_SKILL} seeded in the Registry`).toBeTruthy();
  if (seeded!.status !== "APPROVED") {
    const st = await approveRecordViaUi(page, seeded!.record_id);
    ledger(`s03 ${HR_SKILL} ${seeded!.record_id} ${seeded!.status} → ${st}`);
  }
  const rec = (await (await page.request.get(`/api/registry/records/${seeded!.record_id}`, { timeout: 60_000 })).json()) as Record<string, unknown>;
  const version = String(rec.version ?? rec.recordVersion ?? "");
  await record(testInfo, "skill-record.json", rec, `${HR_SKILL} version=${version} status=${rec.status}`);
  await gotoRendered(page, `/v2/registry?view=detail&id=${encodeURIComponent(seeded!.record_id)}`, String(rec.name ?? HR_SKILL));
  await snap(page, "s03-registry-skill-approved", `${version} ${rec.status}`, { key: true });
  expect(rec.status, "skill record APPROVED for the agent wizard").toBe("APPROVED");
  stateSet("skill", { name: HR_SKILL, record_id: seeded!.record_id, version });
  ledger(`s03 PASS skill=${HR_SKILL} record=${seeded!.record_id} version=${version}`);
});
