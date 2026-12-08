// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { type AccountApplicationList, ApiError, type ConsoleUser, type UserStats } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { UserList } from "./UserList";

/**
 * The account list as an administrator reads it. Its first figure is "who is waiting for
 * me": where people apply for an account the ones who wait are applications, not pending
 * rows, and a figure that counted only the rows would read 0 while somebody waits.
 */

let applications: AccountApplicationList | ApiError;
let stats: Partial<UserStats>;
let listed: ConsoleUser[] = [];
const asked: Array<Record<string, unknown>> = [];

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listUsers: (params: Record<string, unknown>) => {
        asked.push(params);
        return Promise.resolve({ items: listed, total: listed.length, limit: 20, offset: 0 });
      },
      userStats: () => Promise.resolve({
        valid_days: 90, pending: 0, total: 3, active: 3, expired: 0, disabled: 0,
        expiring_soon: 0, registered_last_7d: 0, active_last_7d: 0, registrations: [],
        top_domains: [], ...stats,
      }),
      listAccountApplications: () =>
        applications instanceof Error ? Promise.reject(applications) : Promise.resolve(applications),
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

const waiting = (n: number): AccountApplicationList => ({
  items: Array.from({ length: n }, (_, i) => ({
    id: `app-${i}`, username: `applicant${i}`, contact_email: "", applied_at: null,
    source: null, approvable: true, problem: null,
  })),
  total: n, offset: 0, limit: 50, groups: [], registration: { open: true, reason: null },
});

function mount(url = "/v2/users") {
  render(
    <MemoryRouter initialEntries={[url]}>
      <ToastContext.Provider value={() => undefined}>
        <UserList />
      </ToastContext.Provider>
    </MemoryRouter>,
  );
}

const firstFigure = () => screen.getByTestId("v2-users-kpi-waiting");

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  applications = waiting(0);
  stats = {};
  listed = [];
  asked.length = 0;
});
afterEach(async () => {
  cleanup();
  await i18next.changeLanguage("en");
});

describe("the first figure: who waits for an administrator", () => {
  it("counts the applications where people apply for an account", async () => {
    applications = waiting(1);
    mount();
    await waitFor(() => expect(firstFigure().querySelector(".v")?.textContent).toBe("1"));
    expect(firstFigure().textContent).toContain("applications: 1");
  });

  it("adds the accounts that wait after a first sign-in, and says which is which", async () => {
    await i18next.changeLanguage("zh-CN");
    applications = waiting(2);
    stats = { pending: 1 };
    mount();
    await waitFor(() => expect(firstFigure().querySelector(".v")?.textContent).toBe("3"));
    expect(firstFigure().textContent).toContain("账户申请 2");
    expect(firstFigure().textContent).toContain("首次登录 1");
  });

  it("is the pending accounts alone where nobody applies through the console", async () => {
    applications = new ApiError("applications.not_supported", "no applications here", null);
    stats = { pending: 2 };
    mount();
    await waitFor(() => expect(firstFigure().querySelector(".v")?.textContent).toBe("2"));
    expect(firstFigure().textContent).toContain(en.v2.users.stat.pendingSub);
  });

  it("does not read 0 while the applications could not be asked for", async () => {
    applications = new ApiError("applications.unavailable", "try again", null);
    mount();
    await screen.findByTestId("v2-applications-failed");
    expect(firstFigure().querySelector(".v")?.textContent).toBe("—");
  });
});
