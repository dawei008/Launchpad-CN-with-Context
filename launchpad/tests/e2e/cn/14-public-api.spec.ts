import { expect, test } from "@playwright/test";
import { activeAgent, attach, chatOnce, evidence, ledger, looksLikeError } from "./helpers";
import { bearer, memberAccount, pairApiCredential, provisionMember } from "./sso";

/**
 * Case 14 — public /v1: a program pairs for the member's access credential (confirmed in the
 * console with the password entered again at the identity provider) → `Authorization: Bearer`
 * invoke 200 (same invoke chain as Chat) → the member revokes it on the API access page → 401.
 *
 * There are no API keys. The credential is a person's, so the case needs the member
 * fixture (`LAUNCHPAD_E2E_MEMBER_EMAIL` / `LAUNCHPAD_E2E_MEMBER_PASSWORD`, see `sso.ts`); the
 * built-in administrator the other cases run as cannot have one.
 */
test("case 14: paired credential → /v1 invoke 200 with model text → revoked credential → 401", async ({ page, request, browser, baseURL }, testInfo) => {
  const a = await activeAgent(page.request, "harness");
  expect(a, "case 2 agent required").toBeTruthy();
  ledger(`case14 start agent=${a!.name}`);
  // the inspector's API tab says how to call and where the credential comes from
  await page.goto(`/v2/chat?agent=${encodeURIComponent(a!.id)}`);
  await page.getByRole("tab", { name: /API/i }).click();
  await expect(page.getByTestId("api-panel")).toBeVisible();
  await expect(page.getByTestId("api-access-link")).toBeVisible();
  await expect(page.getByTestId("api-snippet")).toContainText("Authorization: Bearer");

  const account = memberAccount();
  await provisionMember(page.request, browser, baseURL!, account);
  const credential = await pairApiCredential(request, browser, baseURL!, account, "case14 probe");
  try {
    expect(credential.token).toMatch(/^lpat_/);
    const member = credential.page;
    await member.goto("/v2/api-access");
    await expect(member.getByTestId(`v2-api-access-revoke-${credential.id}`)).toBeVisible({ timeout: 30_000 });
    await evidence(member, "case14-api-credential-listed");

    const prompt = "Public API probe: what is the secret phrase? Reply with it and nothing else.";
    const v1 = await request.post(`/v1/agents/${a!.id}/invoke`, { headers: bearer(credential.token), data: { prompt } });
    const v1Body = await v1.json().catch(async () => ({ raw: await v1.text() }));
    ledger(`case14 /v1 invoke → ${v1.status()} ${JSON.stringify(v1Body).slice(0, 240)}`);
    await attach(testInfo, "v1-invoke.json", v1Body);
    expect(v1.status()).toBe(200);
    expect(looksLikeError(String(v1Body.text))).toBe(false);
    expect(String(v1Body.text)).toMatch(/LAUNCHPAD-CN-OK/i);
    expect(v1Body.session_id).toBeTruthy();
    // same path as Chat: the console answers the identical prompt with the same phrase
    const chat = await chatOnce(page, a!.id, prompt);
    expect(chat.answer).toMatch(/LAUNCHPAD-CN-OK/i);
    const me = await request.get("/v1/me", { headers: bearer(credential.token) });
    expect(me.status()).toBe(200);
    ledger(`case14 /v1/me kind=${String((await me.json()).kind)}`);
    const list = await request.get("/v1/agents", { headers: bearer(credential.token) });
    expect(list.status()).toBe(200);
    expect(((await list.json()).agents as Array<{ id: string }>).some((x) => x.id === a!.id)).toBe(true);

    // no credential / a wrong one / an `X-Api-Key` header, which `/v1` does not read
    expect((await request.post(`/v1/agents/${a!.id}/invoke`, { data: { prompt } })).status()).toBe(401);
    expect((await request.post(`/v1/agents/${a!.id}/invoke`, { headers: bearer("lpat_deadbeef"), data: { prompt } })).status()).toBe(401);
    expect((await request.post(`/v1/agents/${a!.id}/invoke`, { headers: { "X-Api-Key": credential.token }, data: { prompt } })).status()).toBe(401);

    // ── revoke on the API access page → 401 ──────────────────────────────────
    await member.getByTestId(`v2-api-access-revoke-${credential.id}`).click();
    await member.getByTestId("v2-confirm-ok").click();
    await expect(member.getByTestId(`v2-api-access-revoke-${credential.id}`)).toHaveCount(0, { timeout: 30_000 });
    await evidence(member, "case14-api-credential-revoked");
    const after = await request.post(`/v1/agents/${a!.id}/invoke`, { headers: bearer(credential.token), data: { prompt } });
    ledger(`case14 /v1 after revoke → ${after.status()} ${(await after.text()).slice(0, 160)}`);
    expect(after.status()).toBe(401);
  } finally {
    await credential.context.close();
  }
  ledger(`case14 end PASS agent=${a!.id}`);
});
