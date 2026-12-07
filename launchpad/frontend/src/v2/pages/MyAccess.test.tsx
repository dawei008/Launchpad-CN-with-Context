// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../auth/auth-context";
import type { DataEntitlement } from "../../coa-shell/data-entitlement";
import type { AgentPermission } from "../../lib/api";
import en from "../../locales/en/common.json";
import zh from "../../locales/zh-CN/common.json";
import { DataEntitlementContext } from "../shell-slots";
import { V2MyAccess } from "./MyAccess";
import { printedCodes } from "./users/printedCodes.testing";

/**
 * "My access": one page for what the signed-in person may do — the console's part from the
 * account the console already knows, the data service's part from the data service's own
 * page about the caller (stood in for here; `coa-shell/CoaEmbed.test.tsx` mounts the real
 * one). The page asks the data service nothing for somebody it lists no data for.
 */
const data = { platformRole: false, asked: [] as (string | null)[] };

vi.mock("../../coa-shell/embeds", () => ({
  OwnDataRoles: () => <div data-testid="own-data-roles">the data service's page about me</div>,
  DataPlatformRoles: () => <div data-testid="data-platform-roles">every holder of a platform role</div>,
}));
vi.mock("../../coa-shell/data-entitlement", () => ({
  useDataPlatformRole: (userId: string | null) => {
    data.asked.push(userId);
    return userId !== null && data.platformRole;
  },
}));

const member = (...granted: AgentPermission[]): AuthContextValue => ({
  authRequired: true, username: "li-wei", userId: "u-2", role: "member", email: "li-wei@example.com",
  accountExpiresAt: "2027-02-13T09:00:00+08:00", isAdmin: false, can: (key) => granted.includes(key), logout: async () => undefined,
});
const ADMIN: AuthContextValue = { ...member(), username: "zhao-min", userId: "u-1", role: "admin", isAdmin: true, can: () => true, accountExpiresAt: null };
const BUILT_IN: AuthContextValue = { ...ADMIN, username: "local-admin", userId: null };

function show(who: AuthContextValue, entitlement: DataEntitlement, at = "/v2/my-access") {
  return render(
    <MemoryRouter initialEntries={[at]}>
      <AuthContext.Provider value={who}>
        <DataEntitlementContext.Provider value={entitlement}>
          <V2MyAccess />
        </DataEntitlementContext.Provider>
      </AuthContext.Provider>
    </MemoryRouter>,
  );
}

const state = (key: string) => screen.getByTestId(`v2-my-access-perm-${key}`).textContent;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(async () => {
  await i18next.changeLanguage("en");
  data.platformRole = false;
  data.asked.length = 0;
});
afterEach(cleanup);

describe("a member", () => {
  it("reads which permissions are on, what each lets them do and which pages it lists", () => {
    show(member("identity.grant", "agents.deploy"), "open");
    expect(screen.getByTestId("v2-access-explain").textContent).toContain("Three things decide what you may do here");
    expect([state("agents.deploy"), state("identity.grant"), state("agents.delete"), state("eval.run")]).toEqual(["On", "On", "Off", "Off"]);
    const deploy = screen.getByTestId("v2-access-perm-agents.deploy").textContent ?? "";
    expect(deploy).toContain("Create Agents and publish them again.");
    // the pages are the navigation's own: every entry the permission opens
    expect(screen.getByTestId("v2-access-perm-pages-agents.deploy").textContent).toContain("Knowledge");
    expect(screen.getByTestId("v2-my-access-account").textContent).toContain("li-wei");
    // no control on the page changes anything
    expect(screen.queryAllByRole("button")).toEqual([]);
    // … and it speaks of permissions by what they allow, never by their keys
    expect(printedCodes(document.body.textContent)).toEqual([]);
  });

  it("with roles in the data service: the data service's own page about them, inside this one", () => {
    show(member("identity.grant"), "open");
    expect(screen.getByTestId("own-data-roles")).toBeTruthy();
    expect(screen.queryByTestId("v2-my-access-platform")).toBeNull();
  });

  it("without any: a sentence, and nothing of the data service is mounted or asked", () => {
    show(member("identity.grant"), "none");
    expect(screen.getByTestId("v2-my-access-data-none").textContent).toContain("You hold no role in the data service yet");
    expect(screen.queryByTestId("own-data-roles")).toBeNull();
    expect(data.asked.every((userId) => userId === null)).toBe(true);
  });

  it("holding a platform role there: the way to its platform roles, as a sub-page of this page", () => {
    data.platformRole = true;
    show(member("identity.grant"), "open");
    expect(screen.getByTestId("v2-my-access-platform-open").getAttribute("href")).toBe("/v2/my-access?view=platform-roles");
    cleanup();
    show(member("identity.grant"), "open", "/v2/my-access?view=platform-roles");
    expect(screen.getByTestId("data-platform-roles")).toBeTruthy();
    expect(screen.queryByTestId("v2-my-access-console")).toBeNull();
  });
});

describe("an administrator", () => {
  it("is told the role gives everything: no list of switches that do not apply", () => {
    data.platformRole = true;
    show(ADMIN, "open");
    expect(screen.getByTestId("v2-my-access-admin").textContent).toContain("You are an administrator");
    expect(screen.queryByTestId("v2-my-access-perms")).toBeNull();
    // their way to the platform roles is the Users page
    expect(screen.getByTestId("v2-my-access-platform-open").getAttribute("href")).toBe("/v2/users?view=platform-roles");
  });

  it("the built-in one has no identity at the data service, and the page says so", () => {
    show(BUILT_IN, "none");
    expect(screen.getByTestId("v2-my-access-data-none").textContent).toContain("has no identity at the data service");
  });
});

it("reads in Chinese with the product's words", async () => {
  await i18next.changeLanguage("zh-CN");
  show(member("identity.grant"), "none");
  const page = document.body.textContent ?? "";
  for (const text of ["我的权限", "谁能进来", "进来能对 Agent 做什么", "能查哪些数据", "已开通", "未开通", "账户"]) expect(page).toContain(text);
  expect(page).not.toContain("账号");
  expect(printedCodes(page)).toEqual([]);
});
