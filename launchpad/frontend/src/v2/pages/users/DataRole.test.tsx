// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { AccountApplication, AccountApplicationList, ConsoleUser } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { AccountApplications } from "./Applications";
import { DataRoleCard } from "./DataRole";
import { grantDataCreator, readDataCreator, readDataRoleAvailability, revokeDataCreator } from "./dataCreator";
import { printedCodes } from "./printedCodes.testing";

/**
 * "Create data domains" on the Users page: the data service's `namespace-creator` role,
 * ticked where an account is approved and on the account's page. The grant is the data
 * service's — read from it and written to it with the administrator's own session, by the
 * account's principal — so every test here plays the data service behind the console's host:
 * a platform administrator's requests are answered, anybody else's are refused, the built-in
 * administrator is told it has no identity there.
 */

type Caller = "platform-admin" | "not-an-admin" | "builtin-admin" | "no-data-pages" | "down";

/** The data service, as the console's host forwards to it. */
const service = {
  caller: "platform-admin" as Caller,
  /** principal → the creator grant's limit */
  creators: new Map<string, number>(),
  requests: [] as Array<{ method: string; path: string; body?: unknown; header: string | null }>,
  failGrant: false,
};

const BASE = "/api/coa/data";
const grantId = (principal: string) => `grant-${principal.replace(/[^a-z0-9]/g, "-")}`;

function answer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

async function fakeFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const url = new URL(String(input), window.location.origin);
  if (url.pathname === "/runtime-config.json")
    return service.caller === "no-data-pages" ? answer(404, {}) : answer(200, { apiEndpoint: BASE });
  const method = (init.method ?? "GET").toUpperCase();
  const body = typeof init.body === "string" ? JSON.parse(init.body) : undefined;
  service.requests.push({
    method,
    path: url.pathname + url.search,
    body,
    header: new Headers(init.headers).get("X-Launchpad-Data"),
  });
  if (service.caller === "down") return answer(503, { message: "Service Unavailable" });
  if (service.caller === "builtin-admin")
    return answer(403, { code: "data_pages.no_identity", message: "The built-in administrator has no identity" });
  if (service.caller === "not-an-admin")
    return answer(403, { Message: "User is not authorized to access this resource with an explicit deny" });
  if (url.pathname === `${BASE}/grants` && method === "GET") {
    const principal = url.searchParams.get("principal");
    const grants = [...service.creators]
      .filter(([who]) => principal === null || principal === `User::${who}`)
      .map(([who, limit]) => ({
        grantId: grantId(who),
        principalType: "User",
        principalId: who,
        role: "namespace-creator",
        maxNamespaces: limit,
      }));
    return answer(200, { grants });
  }
  if (url.pathname === `${BASE}/grants` && method === "POST") {
    if (service.failGrant) return answer(500, { message: "Internal server error" });
    if (service.creators.has(body.principalId)) return answer(409, { message: "already exists" });
    service.creators.set(body.principalId, body.maxNamespaces ?? 5);
    return answer(201, { grant: {} });
  }
  if (url.pathname.startsWith(`${BASE}/grants/`) && method === "DELETE") {
    const held = [...service.creators.keys()].find((who) => url.pathname.endsWith(`/${grantId(who)}`));
    if (!held) return answer(404, { message: "Platform grant not found" });
    service.creators.delete(held);
    return answer(200, {});
  }
  return answer(404, {});
}

const LI = "li-si@platform.invalid";
const li = { id: "u-1", username: "li-si", email: LI, role: "member", state: "active", status: "active" } as unknown as ConsoleUser;

const zhang: AccountApplication = {
  id: "5f0c0f6e-0001", username: "zhangsan", contact_email: "zhang.san@corp.example",
  applied_at: "2026-12-01T16:00:00+08:00", source: null, approvable: true, problem: null,
};
const applications: AccountApplicationList = {
  items: [zhang], total: 1, offset: 0, limit: 50, groups: ["launchpad-users"], registration: { open: true, reason: null },
};
const approved: string[] = [];

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listAccountApplications: () => Promise.resolve(applications),
      approveAccountApplication: (id: string) => {
        approved.push(id);
        // the account the approval made: its e-mail is the principal the provider gave it
        return Promise.resolve({ id: "u-9", username: "zhangsan", email: "zhangsan@platform.invalid" });
      },
      userStats: () => Promise.resolve({ valid_days: 90 }),
    },
  };
});
vi.mock("../../../lib/capabilities", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/capabilities")>();
  return { ...actual, useFeatures: () => ({ features: new Set<string>(), loading: false }) };
});
vi.mock("../../../workspace/workspace-context", () => ({
  useWorkspace: () => ({ workspaces: [{ id: "default", name: "Default" }] }),
}));

const toasts: Array<[string, string]> = [];
const withToasts = (node: React.ReactNode) => (
  <ToastContext.Provider value={(kind, text) => void toasts.push([kind, String(text)])}>{node}</ToastContext.Provider>
);

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  service.caller = "platform-admin";
  service.creators.clear();
  service.requests.length = 0;
  service.failGrant = false;
  approved.length = 0;
  toasts.length = 0;
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
});
afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  await i18next.changeLanguage("en");
});

describe("the role as the data service holds it", () => {
  it("is read by the account's principal, and granted and taken back by it", async () => {
    expect(await readDataCreator(LI)).toEqual({ state: "off" });
    await grantDataCreator(LI);
    expect(await readDataCreator("Li-Si@Platform.invalid")).toEqual({ state: "on", grantId: grantId(LI), limit: 5 });
    await revokeDataCreator(grantId(LI));
    expect(await readDataCreator(LI)).toEqual({ state: "off" });

    const grant = service.requests.find((request) => request.method === "POST")!;
    expect(grant.path).toBe(`${BASE}/grants`);
    expect(grant.body).toEqual({ principalType: "User", principalId: LI, role: "namespace-creator" });
    // every request is the console's own page's: the marker a cross-site request cannot add
    expect(service.requests.every((request) => request.header === "1")).toBe(true);
    expect(service.requests[0]!.path).toBe(`${BASE}/grants?principal=${encodeURIComponent(`User::${LI}`)}&maxResults=100`);
  });

  it("granting what is held and taking back what is gone are not errors", async () => {
    service.creators.set(LI, 2);
    await expect(grantDataCreator(LI)).resolves.toBeUndefined();
    expect(service.creators.get(LI)).toBe(2); // the number an administrator set is left alone
    await expect(revokeDataCreator("grant-of-nobody")).resolves.toBeUndefined();
  });

  it.each([
    ["not-an-admin", { state: "problem", why: "refused", message: undefined }],
    ["builtin-admin", { state: "problem", why: "no_identity", message: undefined }],
    ["down", { state: "problem", why: "failed", message: "Service Unavailable" }],
    ["no-data-pages", { state: "absent" }],
  ] as const)("says why it cannot be read here: %s", async (caller, expected) => {
    service.caller = caller;
    expect(await readDataCreator(LI)).toEqual(expected);
    expect(await readDataRoleAvailability()).toEqual(expected);
  });

  it("a refused grant is an error with its reason, never a silent success", async () => {
    service.caller = "not-an-admin";
    await expect(grantDataCreator(LI)).rejects.toMatchObject({ why: "refused" });
    await expect(revokeDataCreator(grantId(LI))).rejects.toMatchObject({ why: "refused" });
  });
});

describe("on an account's page", () => {
  it("shows the role off, grants it on a click, and takes it back on the next", async () => {
    render(withToasts(<DataRoleCard user={li} />));
    const chip = await screen.findByTestId("v2-users-data-role-creator");
    expect(chip.getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByTestId("v2-users-data-role-hint").textContent).toContain("5 at most");

    fireEvent.click(chip);
    await waitFor(() => expect(screen.getByTestId("v2-users-data-role-creator").getAttribute("aria-pressed")).toBe("true"));
    expect(service.creators.has(LI)).toBe(true);
    expect(toasts.at(-1)).toEqual(["success", "li-si may now create data domains"]);

    fireEvent.click(screen.getByTestId("v2-users-data-role-creator"));
    await waitFor(() => expect(screen.getByTestId("v2-users-data-role-creator").getAttribute("aria-pressed")).toBe("false"));
    expect(service.creators.has(LI)).toBe(false);
    expect(toasts.at(-1)![1]).toContain("the ones already created stay theirs");
  });

  it("shows the number the data service holds for this person", async () => {
    service.creators.set(LI, 12);
    render(withToasts(<DataRoleCard user={li} />));
    expect((await screen.findByTestId("v2-users-data-role-hint")).textContent).toContain("12 at most");
  });

  it("an administrator of the console who is not one of the data service cannot tick it, and reads why (zh-CN)", async () => {
    service.caller = "not-an-admin";
    await i18next.changeLanguage("zh-CN");
    render(withToasts(<DataRoleCard user={li} />));
    expect((await screen.findByTestId("v2-users-data-role-why")).textContent).toContain("你不是数据服务的平台管理员，不能授这一项。");
    expect((screen.getByTestId("v2-users-data-role-creator") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("自建数据域")).toBeTruthy();
  });

  it("the built-in administrator reads that it has no identity there", async () => {
    service.caller = "builtin-admin";
    render(withToasts(<DataRoleCard user={li} />));
    expect((await screen.findByTestId("v2-users-data-role-why")).textContent).toContain("has no identity at the data service");
  });

  it("is not on the page where there are no data pages", async () => {
    service.caller = "no-data-pages";
    const { container } = render(withToasts(<DataRoleCard user={li} />));
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(container.innerHTML).toBe("");
  });

  it("a grant that fails says so and leaves the chip off", async () => {
    service.failGrant = true;
    render(withToasts(<DataRoleCard user={li} />));
    fireEvent.click(await screen.findByTestId("v2-users-data-role-creator"));
    await waitFor(() => expect(toasts.at(-1)?.[0]).toBe("error"));
    expect(toasts.at(-1)![1]).toContain("Internal server error");
    expect(screen.getByTestId("v2-users-data-role-creator").getAttribute("aria-pressed")).toBe("false");
  });
});

describe("in the approval of an application", () => {
  async function openApproval() {
    render(withToasts(<AccountApplications onDecided={() => undefined} />));
    fireEvent.click(await screen.findByTestId(`v2-applications-approve-${zhang.id}`));
    await screen.findByTestId("v2-applications-approve");
  }

  it("is offered unticked; an approval that leaves it so grants nothing", async () => {
    await openApproval();
    const chip = await screen.findByTestId("v2-applications-approve-data-role-creator");
    expect(chip.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(approved).toEqual([zhang.id]));
    await waitFor(() => expect(toasts.length).toBeGreaterThan(0));
    expect(service.requests.some((request) => request.method === "POST")).toBe(false);
  });

  it("ticked, the account the approval made is granted the role by its own principal", async () => {
    await openApproval();
    fireEvent.click(await screen.findByTestId("v2-applications-approve-data-role-creator"));
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(service.creators.has("zhangsan@platform.invalid")).toBe(true));
    // not the contact address the applicant typed
    expect(service.creators.has(zhang.contact_email)).toBe(false);
    await waitFor(() => expect(toasts.at(-1)).toEqual(["success", "zhangsan may create data domains"]));
  });

  it("an approval stands when the grant fails, and the administrator is told where to tick it again", async () => {
    await openApproval();
    fireEvent.click(await screen.findByTestId("v2-applications-approve-data-role-creator"));
    service.failGrant = true;
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(toasts.at(-1)?.[0]).toBe("error"));
    expect(approved).toEqual([zhang.id]);
    expect(toasts.at(-1)![1]).toContain("zhangsan was approved, but “Create data domains” was not granted");
    expect(toasts.at(-1)![1]).toContain("You can tick it on the account's page.");
  });

  it("cannot be ticked by somebody who may not grant it, who reads why", async () => {
    service.caller = "not-an-admin";
    await openApproval();
    const chip = await screen.findByTestId("v2-applications-approve-data-role-creator");
    expect((chip as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId("v2-applications-approve-data-role-why").textContent).toContain("You are not a platform administrator of the data service");
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(approved).toEqual([zhang.id]));
    expect(service.requests.some((request) => request.method === "POST")).toBe(false);
  });

  it("is not in the dialog where there are no data pages", async () => {
    service.caller = "no-data-pages";
    await openApproval();
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(screen.queryByTestId("v2-applications-approve-data-role")).toBeNull();
  });
});

/**
 * "namespace-creator" is not printed beside the chip, on the account's page or in the
 * approval dialog. It is the data service's name for the role,
 * not a word of the console: the chip says what it grants, the id is its tooltip.
 */
describe("the role's id is not printed", () => {
  it("on an account's page, in either language", async () => {
    for (const lang of ["en", "zh-CN"]) {
      await i18next.changeLanguage(lang);
      const view = render(withToasts(<DataRoleCard user={li} />));
      const chip = await screen.findByTestId("v2-users-data-role-creator");
      expect(chip.textContent).toBe((lang === "en" ? en : zh).v2.users.dataRole.creator);
      expect(chip.getAttribute("title")).toBe("namespace-creator");
      expect(printedCodes(screen.getByTestId("v2-users-data-role").textContent)).toEqual([]);
      view.unmount();
    }
  });

  it("in the approval of an application", async () => {
    render(withToasts(<AccountApplications onDecided={() => undefined} />));
    fireEvent.click(await screen.findByTestId(`v2-applications-approve-${zhang.id}`));
    const dialog = await screen.findByTestId("v2-applications-approve");
    const chip = await screen.findByTestId("v2-applications-approve-data-role-creator");
    expect(chip.textContent).toBe(en.v2.users.dataRole.creator);
    expect(chip.getAttribute("title")).toBe("namespace-creator");
    expect(printedCodes(dialog.textContent)).toEqual([]);
  });
});
