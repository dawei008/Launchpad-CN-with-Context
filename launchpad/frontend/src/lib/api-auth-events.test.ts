// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  api,
  apiAccessApi,
  AUTH_ACCESS_REFUSED_EVENT,
  AUTH_UNAUTHORIZED_EVENT,
} from "./api";

/**
 * What the typed client tells the rest of the console about a refused request. A session
 * that is over brings the sign-in page from ANY guarded route — the credential routes live
 * under `/api/auth/` and are not skipped with the sign-in routes: a page there would keep
 * its old content and show the bare code. A refusal for
 * a role or a permission asks the console to read the account again.
 */

const refused = (status: number, code: string, detail: unknown = null) =>
  new Response(JSON.stringify({ code, message: "refused", detail }), {
    status, headers: { "Content-Type": "application/json" },
  });

let unauthorized: number;
let accessRefused: number;
const onUnauthorized = () => { unauthorized += 1; };
const onAccessRefused = () => { accessRefused += 1; };

beforeEach(() => {
  unauthorized = 0;
  accessRefused = 0;
  window.addEventListener(AUTH_UNAUTHORIZED_EVENT, onUnauthorized);
  window.addEventListener(AUTH_ACCESS_REFUSED_EVENT, onAccessRefused);
});

afterEach(() => {
  window.removeEventListener(AUTH_UNAUTHORIZED_EVENT, onUnauthorized);
  window.removeEventListener(AUTH_ACCESS_REFUSED_EVENT, onAccessRefused);
  vi.unstubAllGlobals();
});

describe("a session that is over", () => {
  it.each([
    ["asking for a credential", () => apiAccessApi.request("laptop", "default")],
    ["listing credentials", () => apiAccessApi.list()],
    ["confirming a pairing", () => apiAccessApi.approve("ABCD-EFGH", "default")],
    ["any other page's request", () => api.listUsers({})],
  ])("is announced when %s is refused", async (_what, call) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(refused(401, "auth.required")));
    await expect(call()).rejects.toMatchObject({ code: "auth.required" });
    expect(unauthorized).toBe(1);
  });

  it.each([
    ["the status read", () => api.authStatus()],
    ["a wrong password", () => api.login("local-admin", "nope")],
    ["signing out twice", () => api.logout()],
  ])("is not announced by %s — the sign-in page asked that itself", async (_what, call) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(refused(401, "auth.invalid_credentials")));
    await expect(call()).rejects.toBeTruthy();
    expect(unauthorized).toBe(0);
  });
});

describe("a refusal for a role or a permission", () => {
  it.each([["auth.forbidden"], ["auth.permission_required"]])("%s asks for the account to be read again", async (code) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(refused(403, code)));
    await expect(api.listUsers({})).rejects.toMatchObject({ code });
    expect(accessRefused).toBe(1);
    expect(unauthorized).toBe(0);
  });

  it("another 403 is the page's own business", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(refused(403, "agent.forbidden")));
    await expect(api.listUsers({})).rejects.toMatchObject({ code: "agent.forbidden" });
    expect(accessRefused).toBe(0);
  });
});
