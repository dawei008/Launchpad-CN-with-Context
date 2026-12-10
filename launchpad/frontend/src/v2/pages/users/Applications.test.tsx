// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  type AccountApplication,
  type AccountApplicationList,
  type AccountApprovalBody,
  ApiError,
  type ApplicationRejections,
  type NamedApplication,
} from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { AccountApplications } from "./Applications";
import { printedCodes } from "./printedCodes.testing";

/**
 * The applications block of Users: people who applied on the identity provider's page and
 * wait. They are not console accounts, so the block has its own list; approving asks for
 * the choices of an approval (environments, validity, permissions — a business user unless
 * something is ticked) and the provider's groups to join, and rejecting asks first.
 */

type ListParams = { offset?: number; limit?: number; q?: string };
let answer: AccountApplicationList | ApiError | ((params: ListParams) => AccountApplicationList);
const asked: ListParams[] = [];
const approved: Array<{ id: string; body: AccountApprovalBody }> = [];
const rejected: string[] = [];
const rejectedTogether: NamedApplication[][] = [];
let rejections: ApplicationRejections | null = null;
// what an approval answers: the console account, and how many grants an earlier
// account of the login name had left in the data service (taken back first)
let approval: { id?: string; data_grants_revoked?: number } | ApiError = {};
let lists = 0;

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listAccountApplications: (params: ListParams = {}) => {
        lists += 1;
        asked.push(params);
        if (answer instanceof Error) return Promise.reject(answer);
        return Promise.resolve(typeof answer === "function" ? answer(params) : answer);
      },
      rejectAccountApplications: (named: NamedApplication[]) => {
        rejectedTogether.push(named);
        return Promise.resolve(rejections ?? { rejected: named, not_found: [], refused: [] });
      },
      approveAccountApplication: (id: string, body: AccountApprovalBody) => {
        approved.push({ id, body });
        return approval instanceof Error ? Promise.reject(approval) : Promise.resolve(approval);
      },
      rejectAccountApplication: (id: string) => {
        rejected.push(id);
        return Promise.resolve({ ok: true, rejected: true });
      },
      userStats: () => Promise.resolve({ valid_days: 90 }),
    },
  };
});
vi.mock("../../../lib/capabilities", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/capabilities")>();
  return { ...actual, useFeatures: () => ({ features: new Set(["policy"]), loading: false }) };
});
vi.mock("../../../workspace/workspace-context", () => ({
  useWorkspace: () => ({ workspaces: [{ id: "default", name: "Default" }, { id: "lab", name: "Lab" }] }),
}));

const zhang: AccountApplication = {
  id: "5f0c0f6e-0001",
  username: "zhangsan",
  contact_email: "zhang.san@corp.example",
  applied_at: "2026-12-01T16:00:00+08:00",
  source: "203.0.113.9",
  approvable: true,
  problem: null,
};
const reserved: AccountApplication = {
  ...zhang, id: "5f0c0f6e-0002", username: "local-admin", source: null,
  approvable: false, problem: "this login name is reserved",
};
const listOf = (...items: AccountApplication[]): AccountApplicationList => ({
  items, total: items.length, offset: 0, limit: 50, groups: ["launchpad-users"], registration: { open: true, reason: null },
});
/** `count` applications in all, answered a page at a time as the provider pages them */
const waiting = (count: number) => {
  const all = Array.from({ length: count }, (_, i) => ({
    ...zhang, id: `id-${i}`, username: `applicant${String(i).padStart(4, "0")}`,
  }));
  return ({ offset = 0, limit = 50, q }: ListParams): AccountApplicationList => {
    const kept = all.filter((a) => !q || a.username.includes(q));
    return { ...listOf(...kept.slice(offset, offset + limit)), total: kept.length, offset, limit };
  };
};

const toasts: Array<[string, string]> = [];
const decided = vi.fn();

function mount() {
  render(
    <ToastContext.Provider value={(kind, text) => void toasts.push([kind, String(text)])}>
      <AccountApplications onDecided={decided} />
    </ToastContext.Provider>,
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  answer = listOf(zhang);
  approval = {};
  approved.length = 0;
  rejected.length = 0;
  rejectedTogether.length = 0;
  rejections = null;
  asked.length = 0;
  toasts.length = 0;
  lists = 0;
  decided.mockClear();
});
afterEach(async () => {
  cleanup();
  await i18next.changeLanguage("en");
});

describe("the list", () => {
  it("shows who applied, what they typed (as unverified), when and from where", async () => {
    mount();
    const table = await screen.findByTestId("v2-applications-table");
    expect(screen.getByTestId(`v2-applications-name-${zhang.id}`).textContent).toBe("zhangsan");
    expect(table.textContent).toContain("zhang.san@corp.example");
    expect(table.textContent).toContain(en.usersPage.applications.unverified);
    expect(table.textContent).toContain("203.0.113.9");
    expect(table.textContent).toContain("2026-12-01");
    expect(screen.getByTestId("v2-applications").textContent).toContain("Account applications (1)");
  });

  it("renders what a stranger typed as text, never as markup", async () => {
    answer = listOf({ ...zhang, username: "<img src=x onerror=alert(1)>", contact_email: "<b>bold</b>@x" });
    mount();
    const table = await screen.findByTestId("v2-applications-table");
    expect(table.querySelector("img")).toBeNull();
    expect(table.querySelector("td b:not([data-testid])")).toBeNull();
    expect(table.textContent).toContain("<img src=x onerror=alert(1)>");
  });

  it("is not on the page where accounts are not applied for through the console", async () => {
    answer = new ApiError("applications.not_supported", "no applications here", null);
    mount();
    await waitFor(() => expect(lists).toBe(1));
    expect(screen.queryByTestId("v2-applications")).toBeNull();
  });

  it("says so when the applications cannot be read, and leaves the rest of the page alone", async () => {
    answer = new ApiError("applications.unavailable", "could not be reached", null);
    mount();
    expect((await screen.findByTestId("v2-applications-failed")).textContent).toContain("could not be reached");
    expect(screen.queryByTestId("v2-applications-table")).toBeNull();
    answer = listOf(zhang);
    fireEvent.click(screen.getByTestId("v2-applications-refresh"));
    expect(await screen.findByTestId("v2-applications-table")).toBeTruthy();
  });

  it("an empty list says that nobody waits", async () => {
    answer = listOf();
    mount();
    expect((await screen.findByTestId("v2-applications-table")).textContent).toContain(
      en.usersPage.applications.empty,
    );
  });

  it("names the accounts the provider reports apart, which nothing here can decide", async () => {
    answer = { ...listOf(zhang), unclassified: ["lisi", "wangwu"], unclassified_total: 2 };
    mount();
    const notice = await screen.findByTestId("v2-applications-unclassified");
    expect(notice.textContent).toContain("lisi");
    expect(notice.textContent).toContain("wangwu");
    expect(notice.textContent).toContain("2");
    // They are not rows: there is nothing to approve or reject about them.
    expect(screen.getByTestId("v2-applications-table").textContent).not.toContain("lisi");
  });

  it("says nothing about them when there are none, or when an older server does not say", async () => {
    answer = listOf(zhang);
    mount();
    await screen.findByTestId("v2-applications-table");
    expect(screen.queryByTestId("v2-applications-unclassified")).toBeNull();
  });

  // "limit reached" is what an identity function older than the console still answers
  it.each(["closed by an operator", "limit reached"])(
    "says that the provider's page is closed (%s), and names no number of applications",
    async (reason) => {
      answer = { ...listOf(zhang), registration: { open: false, reason } };
      mount();
      const notice = (await screen.findByTestId("v2-applications-closed")).textContent ?? "";
      expect(notice).toBe(en.usersPage.applications.closed);
      expect(notice).not.toMatch(/\d/);
    },
  );

  it("many applications are one page at a time with how many wait in all, not a closed page", async () => {
    answer = waiting(120);
    mount();
    const table = await screen.findByTestId("v2-applications-table");
    expect(table.querySelectorAll("tbody tr")).toHaveLength(50);
    expect(screen.getByTestId("v2-applications").textContent).toContain("Account applications (120)");
    expect(screen.queryByTestId("v2-applications-closed")).toBeNull();
    expect(asked).toEqual([{ offset: 0, limit: 50, q: undefined }]);

    fireEvent.click(screen.getByTestId("v2-applications-pager-next"));
    await waitFor(() => expect(screen.getByTestId("v2-applications-table").textContent).toContain("applicant0050"));
    expect(asked.at(-1)).toEqual({ offset: 50, limit: 50, q: undefined });
    expect(screen.getByTestId("v2-applications-pager").textContent).toContain("2 / 3");
  });

  it("a search asks the provider for the login names with that part, from the first page", async () => {
    answer = waiting(120);
    mount();
    await screen.findByTestId("v2-applications-table");
    fireEvent.click(screen.getByTestId("v2-applications-pager-next"));
    await waitFor(() => expect(asked.at(-1)?.offset).toBe(50));

    fireEvent.change(screen.getByTestId("v2-applications-search"), { target: { value: " Applicant011" } });

    await waitFor(() => expect(asked.at(-1)).toEqual({ offset: 0, limit: 50, q: "applicant011" }));
    await waitFor(() => expect(screen.getByTestId("v2-applications-table").querySelectorAll("tbody tr")).toHaveLength(10));
    // the count in the title stays how many wait in all; how many the search found is said beside it
    expect(screen.getByTestId("v2-applications").textContent).toContain("Account applications (120)");
    expect(screen.getByTestId("v2-applications-matched").textContent).toBe("10 of them have a login name with this in it.");
    expect(screen.queryByTestId("v2-applications-pager")).toBeNull();

    fireEvent.change(screen.getByTestId("v2-applications-search"), { target: { value: "" } });
    await waitFor(() => expect(asked.at(-1)).toEqual({ offset: 0, limit: 50, q: undefined }));
    await waitFor(() => expect(screen.queryByTestId("v2-applications-matched")).toBeNull());
  });

  it("a search that finds more than a page says how many, and pages through them", async () => {
    answer = waiting(120);
    mount();
    await screen.findByTestId("v2-applications-table");

    fireEvent.change(screen.getByTestId("v2-applications-search"), { target: { value: "applicant00" } });

    await waitFor(() => expect(screen.getByTestId("v2-applications-matched").textContent).toContain("100 of them"));
    expect(screen.getByTestId("v2-applications").textContent).toContain("Account applications (120)");
    expect(screen.getByTestId("v2-applications-pager").textContent).toContain("1 / 2");
  });

  it("a login name that can only be rejected has no usable approve", async () => {
    answer = listOf(reserved);
    mount();
    const approve = await screen.findByTestId(`v2-applications-approve-${reserved.id}`);
    expect(approve.hasAttribute("disabled")).toBe(true);
    expect(screen.getByTestId("v2-applications-table").textContent).toContain(en.usersPage.applications.notApprovable);
    expect(screen.getByTestId("v2-applications-table").textContent).toContain(en.usersPage.applications.sourceUnknown);
    expect(screen.getByTestId(`v2-applications-reject-${reserved.id}`).hasAttribute("disabled")).toBe(false);
  });
});

describe("approving", () => {
  const openDialog = async () => {
    mount();
    fireEvent.click(await screen.findByTestId(`v2-applications-approve-${zhang.id}`));
    return screen.getByTestId("v2-applications-approve");
  };

  it("reminds the administrator that the e-mail in the application is not verified", async () => {
    const dialog = await openDialog();
    expect(dialog.textContent).toContain("zhang.san@corp.example");
    expect(dialog.textContent).toMatch(/not verified/);
  });

  it("an approval that changes nothing is a business user in the default environment, in the offered group", async () => {
    await openDialog();
    await waitFor(() =>
      expect((screen.getByTestId("v2-applications-approve-days") as HTMLInputElement).value).toBe("90"),
    );
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(approved).toHaveLength(1));
    expect(approved[0]).toEqual({
      id: zhang.id,
      body: { groups: ["launchpad-users"], workspace_ids: ["default"], extend_days: 90 },
    });
    expect("permissions" in approved[0].body).toBe(false);
    await waitFor(() => expect(decided).toHaveBeenCalledTimes(1));
    expect(toasts.at(-1)?.[0]).toBe("success");
    // the list is read again: the application is gone from it
    await waitFor(() => expect(lists).toBe(2));
  });

  it("says before approving that what is already granted to the login name in the data service is taken back", async () => {
    await i18next.changeLanguage("zh-CN");
    const dialog = await openDialog();
    expect(dialog.textContent).toContain("此前记在这个登录名名下的数据授权会先收回");
    expect(dialog.textContent).toContain("新账户只有这次批准给的东西");
  });

  it("says after approving how many such grants were taken back", async () => {
    await i18next.changeLanguage("zh-CN");
    approval = { id: "u-9", data_grants_revoked: 2 };
    await openDialog();
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0]).toEqual(["success", "已通过 zhangsan 的申请。 这个登录名名下有 2 条以前留下的数据授权，已收回。"]);
  });

  it.each([[{}], [{ data_grants_revoked: 0 }]])("says nothing about them when there were none (%j)", async (said) => {
    approval = said;
    await openDialog();
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][1]).toBe("zhangsan was approved.");
  });

  it.each([
    [
      "applications.data_grants_unavailable",
      "操作失败：暂时问不到数据服务里的授权（数据服务正在更新或暂时不可用），什么都没有改动。请稍后再试。",
      "Action failed: The data service's grants cannot be asked about right now (the data service is being updated or is temporarily unavailable): nothing was changed. Try again later.",
    ],
    [
      "applications.unavailable",
      "操作失败：暂时连不上统一登录的管理功能，什么都没有删除或改动。请稍后再试。",
      "Action failed: The unified sign-in's administration function cannot be reached right now: nothing was deleted or changed. Try again later.",
    ],
  ])("an approval that was refused says which service could not be asked (%s)", async (code, zhText, enText) => {
    // when the data service cannot be asked about the grants, the page must not say
    // that the unified sign-in could not be reached
    const { localizedMessage } = await import("../../../lib/api");
    for (const [language, text] of [["zh-CN", zhText], ["en", enText]] as const) {
      cleanup();
      toasts.length = 0;
      await i18next.changeLanguage(language);
      approval = new ApiError(code, localizedMessage(code, "the function did not finish"), null);
      await openDialog();
      fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
      await waitFor(() => expect(toasts).toHaveLength(1));
      expect(toasts[0]).toEqual(["error", text]);
    }
  });

  it("sends what the administrator chose: no group, another environment, a permission, another validity", async () => {
    const dialog = await openDialog();
    fireEvent.click(within(dialog).getByTestId("v2-applications-approve-group-launchpad-users"));
    fireEvent.click(within(dialog).getByTestId("v2-applications-approve-ws-lab"));
    // the chip says what it grants; the key is its tooltip only
    expect(printedCodes(within(dialog).getByTestId("v2-applications-approve-permissions").textContent)).toEqual([]);
    expect(within(dialog).getByTestId("v2-applications-approve-perm-agents.deploy").getAttribute("title")).toBe("agents.deploy");
    fireEvent.click(within(dialog).getByTestId("v2-applications-approve-perm-agents.deploy"));
    fireEvent.change(within(dialog).getByTestId("v2-applications-approve-days"), { target: { value: "30" } });
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(approved).toHaveLength(1));
    expect(approved[0].body).toEqual({
      groups: [],
      workspace_ids: ["default", "lab"],
      extend_days: 30,
      permissions: { "agents.deploy": true },
    });
  });

  it("offers no group where the provider offers none", async () => {
    answer = { ...listOf(zhang), groups: [] };
    await openDialog();
    expect(screen.queryByTestId("v2-applications-approve-groups")).toBeNull();
    fireEvent.click(screen.getByTestId("v2-applications-approve-ok"));
    await waitFor(() => expect(approved).toHaveLength(1));
    expect(approved[0].body.groups).toEqual([]);
  });

  it("cancelling approves nobody", async () => {
    const dialog = await openDialog();
    fireEvent.click(within(dialog).getByTestId("v2-applications-approve-cancel"));
    expect(approved).toEqual([]);
    expect(decided).not.toHaveBeenCalled();
  });
});

describe("rejecting several", () => {
  const confirmReject = () => {
    const buttons = [...document.querySelectorAll("button")].filter((b) => b.textContent === en.v2.users.action.reject);
    fireEvent.click(buttons.at(-1) as HTMLButtonElement);
  };

  it("selecting the page and confirming rejects every application on it in one call", async () => {
    answer = waiting(120);
    mount();
    await screen.findByTestId("v2-applications-table");
    expect(screen.queryByTestId("v2-applications-reject-selected")).toBeNull();

    fireEvent.click(screen.getByTestId("v2-applications-select-page"));
    fireEvent.click(screen.getByTestId("v2-applications-reject-selected"));
    expect(rejectedTogether).toEqual([]);
    expect(document.body.textContent).toContain("Reject the 50 selected applications?");
    confirmReject();

    await waitFor(() => expect(rejectedTogether).toHaveLength(1));
    expect(rejectedTogether[0]).toHaveLength(50);
    expect(rejectedTogether[0][0]).toEqual({ id: "id-0", username: "applicant0000" });
    await waitFor(() => expect(decided).toHaveBeenCalledTimes(1));
    expect(toasts).toContainEqual(["success", "50 application(s) rejected."]);
    // the list is read again, and nothing stays selected
    await waitFor(() => expect(lists).toBe(2));
    expect(screen.queryByTestId("v2-applications-reject-selected")).toBeNull();
  });

  it("rejects only the ones ticked, and says which the provider kept and why", async () => {
    const li = { ...zhang, id: "5f0c0f6e-0003", username: "lisi" };
    answer = listOf(zhang, li, reserved);
    rejections = {
      rejected: [{ id: zhang.id, username: "zhangsan" }],
      not_found: [],
      refused: [{ id: li.id, username: "lisi", why: "it has signed in before" }],
    };
    mount();
    fireEvent.click(await screen.findByTestId(`v2-applications-select-${zhang.id}`));
    fireEvent.click(screen.getByTestId(`v2-applications-select-${li.id}`));
    fireEvent.click(screen.getByTestId("v2-applications-reject-selected"));
    confirmReject();

    await waitFor(() => expect(rejectedTogether).toEqual([[
      { id: zhang.id, username: "zhangsan" }, { id: li.id, username: "lisi" },
    ]]));
    await waitFor(() => expect(toasts).toContainEqual(["error", "1 application(s) not rejected (lisi): it has signed in before"]));
    expect(toasts).toContainEqual(["success", "1 application(s) rejected."]);
  });
});

describe("rejecting", () => {
  it("asks first, and says that the login name can be applied for again (zh-CN)", async () => {
    await i18next.changeLanguage("zh-CN");
    mount();
    fireEvent.click(await screen.findByTestId(`v2-applications-reject-${zhang.id}`));
    expect(rejected).toEqual([]);
    expect(document.body.textContent).toContain("确认拒绝 zhangsan 的申请？这条申请会被删除，这个登录名可以重新申请。");
  });

  it("deletes the application once confirmed", async () => {
    mount();
    fireEvent.click(await screen.findByTestId(`v2-applications-reject-${zhang.id}`));
    const confirm = [...document.querySelectorAll("button")].filter((b) => b.textContent === en.v2.users.action.reject);
    fireEvent.click(confirm.at(-1) as HTMLButtonElement);
    await waitFor(() => expect(rejected).toEqual([zhang.id]));
    await waitFor(() => expect(decided).toHaveBeenCalledTimes(1));
  });
});
