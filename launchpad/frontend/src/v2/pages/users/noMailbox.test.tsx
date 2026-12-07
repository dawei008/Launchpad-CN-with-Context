// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { ConsoleUser, WorkspaceGrantUser } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { GrantsCard } from "../workspaces/GrantsCard";
import { UserDetail } from "./UserDetail";
import { UserList } from "./UserList";

/**
 * An account opened without an e-mail address carries one the identity provider made up
 * (`<login name>@platform.invalid`). Nobody reads it in the console: where an account's
 * address is shown, such an account says that it has none.
 */

const MADE_UP = "platform.invalid";

const account = (username: string, email: string): ConsoleUser =>
  ({
    id: `u-${username}`, username, email, role: "member", role_source: null, status: "active",
    state: "active", expires_at: null, days_remaining: null, created_at: "2026-12-01T09:00:00+08:00",
    last_login_at: null, login_count: 0, permissions: {}, workspaces: [],
  }) as unknown as ConsoleUser;

const admin = account("admin", "admin@platform.invalid");
const zhang = account("zhangsan", "zhang.san@corp.example");

const granted = (user: ConsoleUser): WorkspaceGrantUser => ({
  id: user.id, username: user.username, email: user.email, role: "member", status: "active", granted: true,
});

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listUsers: () => Promise.resolve({ items: [admin, zhang], total: 2, limit: 20, offset: 0 }),
      userStats: () => Promise.resolve({
        valid_days: 90, pending: 0, total: 2, active: 2, expired: 0, disabled: 0, expiring_soon: 0,
        registered_last_7d: 0, active_last_7d: 0, registrations: [], top_domains: [],
      }),
      listAccountApplications: () =>
        Promise.resolve({ items: [], total: 0, groups: [], registration: { open: true, reason: null, limit: 100 } }),
      listWorkspaceGrants: () =>
        Promise.resolve({
          workspace_id: "default", users: [granted(admin), granted(zhang)], total: 2, granted_total: 2,
          limit: 10, offset: 0,
        }),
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
// what the account reaches in the data service is asked of another service
vi.mock("./DataAccess", () => ({ DataAccessCard: () => null }));
vi.mock("./DataRole", () => ({ DataRoleCard: () => null, DataCreatorApprovalField: () => null }));

function mount(page: React.ReactNode) {
  render(
    <MemoryRouter initialEntries={["/v2/users"]}>
      <ToastContext.Provider value={() => undefined}>{page}</ToastContext.Provider>
    </MemoryRouter>,
  );
}

const row = (username: string) => screen.getByTestId(`v2-users-open-${username}`).closest("tr")!;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => i18next.changeLanguage("zh-CN"));
afterEach(cleanup);

describe("an account without an e-mail address", () => {
  it("is listed under its name, and says that no e-mail is set", async () => {
    mount(<UserList />);
    await screen.findByTestId("v2-users-open-admin");
    expect(row("admin").textContent).toContain("admin");
    expect(row("admin").textContent).toContain("未设置邮箱");
    expect(row("zhangsan").textContent).toContain("zhang.san@corp.example");
    expect(document.body.textContent).not.toContain(MADE_UP);
  });

  it("reads the same in English", async () => {
    await i18next.changeLanguage("en");
    mount(<UserList />);
    await screen.findByTestId("v2-users-open-admin");
    expect(row("admin").textContent).toContain("No e-mail set");
  });

  it("has no address on its own page", async () => {
    mount(<UserDetail username="admin" />);
    const overview = await screen.findByTestId("v2-users-overview");
    expect(overview.textContent).toContain("未设置邮箱");
    expect(document.body.textContent).not.toContain(MADE_UP);
  });

  it("keeps a real address on its own page", async () => {
    mount(<UserDetail username="zhangsan" />);
    const overview = await screen.findByTestId("v2-users-overview");
    expect(overview.textContent).toContain("zhang.san@corp.example");
    expect(overview.textContent).not.toContain("未设置邮箱");
  });

  it("has none in an environment's member list either", async () => {
    mount(<GrantsCard workspaceId="default" onTotal={() => undefined} />);
    await waitFor(() => expect(screen.getByTestId("v2-ws-grant-select-admin")).toBeTruthy());
    const line = screen.getByTestId("v2-ws-grant-select-admin").closest("tr")!;
    expect(line.textContent).toContain("未设置邮箱");
    expect(screen.getByTestId("v2-ws-grant-select-zhangsan").closest("tr")!.textContent).toContain(
      "zhang.san@corp.example",
    );
    expect(document.body.textContent).not.toContain(MADE_UP);
  });
});
