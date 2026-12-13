// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, type ConsoleUser } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { useUserActions } from "./actions";

/**
 * Deleting an account: what the administrator reads before confirming is what then
 * happens. Where the console can delete the account at the identity provider too, the
 * dialog says both go; where it cannot, it says only the console account goes and that
 * the person can come back. A refusal says that nothing was changed and what to do instead.
 *
 * The person's roles and grants in the data service go with the account, first: the dialog
 * says so, the answer says how many went, and the only owner of a data domain is not deleted —
 * the refusal names the data domains.
 *
 * What agents remember about the person goes with the account as well: the dialog says so
 * before, the answer says that it went — or, the account being deleted all the same, what
 * could not be removed, as an error.
 */

let deletesIdentity: boolean | Error = true;
type Memory = { actors: number; objects: number; records: number; failed: string[] };
let outcome: { ok: boolean; identity: string; data_grants_revoked?: number; memory?: Memory } | Error = {
  ok: true,
  identity: "deleted",
};
const deleted: string[] = [];

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      userStats: () =>
        deletesIdentity instanceof Error
          ? Promise.reject(deletesIdentity)
          : Promise.resolve({ valid_days: 90, deletes_identity: deletesIdentity }),
      deleteUser: (id: string) => {
        deleted.push(id);
        return outcome instanceof Error ? Promise.reject(outcome) : Promise.resolve(outcome);
      },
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

const zhang = {
  id: "u-1", username: "zhangsan", email: "zhangsan@platform.invalid", role: "member",
  status: "active", state: "active", workspaces: [], permissions: {},
} as unknown as ConsoleUser;

const toasts: Array<[string, string]> = [];

function Harness() {
  const actions = useUserActions(() => undefined);
  return (
    <>
      <button type="button" data-testid="ask" onClick={() => actions.ask("delete", zhang)} />
      {actions.renderDialogs()}
    </>
  );
}

function open() {
  render(
    <ToastContext.Provider value={(kind, text) => void toasts.push([kind, String(text)])}>
      <Harness />
    </ToastContext.Provider>,
  );
  fireEvent.click(screen.getByTestId("ask"));
}

const body = () => screen.getByTestId("v2-confirm-body").textContent ?? "";
const confirm = () => screen.getByTestId("v2-confirm-ok") as HTMLButtonElement;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  deletesIdentity = true;
  outcome = { ok: true, identity: "deleted" };
  deleted.length = 0;
  toasts.length = 0;
});
afterEach(cleanup);

describe("before confirming", () => {
  it("says that the account goes on both sides where the console can delete it there", async () => {
    open();
    await waitFor(() => expect(body()).toContain("统一登录"));
    expect(body()).toContain("zhangsan");
    expect(body()).toContain("各 Agent 记下的此人的记忆（对话事件和长期记录）也一并删除");
    expect(body()).toContain("一起删除");
    expect(body()).toContain("不能再登录");
    expect(confirm().disabled).toBe(false);
  });

  it("says that the person's roles and grants in the data service go too, and that the next holder of the login name gets none", async () => {
    open();
    await waitFor(() => expect(body()).toContain("数据服务里的角色和授权先全部收回"));
    expect(body()).toContain("重新申请到这个登录名的人不会带着这些角色和授权");
    // and what keeps an account from being deleted
    expect(body()).toContain("唯一的所有者时不会删除");
  });

  it("says that they stay where only the console account goes", async () => {
    deletesIdentity = false;
    open();
    await waitFor(() => expect(body()).toContain("只删除控制台账户"));
    expect(body()).toContain("数据服务里的角色和授权也保留");
    expect(body()).not.toContain("收回");
  });

  it("says that only the console account goes where it cannot, and what to do instead", async () => {
    deletesIdentity = false;
    open();
    await waitFor(() => expect(body()).toContain("只删除控制台账户"));
    expect(body()).toContain("待审批");
    expect(body()).toContain("停用");
    expect(body()).not.toContain("一起删除");
  });

  it("cannot be confirmed before it is known which of the two it will be", async () => {
    let answer: (value: unknown) => void = () => undefined;
    const pending = new Promise((resolve) => { answer = resolve; });
    const spy = vi.spyOn((await import("../../../lib/api")).api, "userStats")
      .mockReturnValue(pending as ReturnType<typeof import("../../../lib/api").api.userStats>);
    open();
    expect(confirm().disabled).toBe(true);
    answer({ valid_days: 90, deletes_identity: true });
    await waitFor(() => expect(confirm().disabled).toBe(false));
    spy.mockRestore();
  });

  it("promises nothing about the provider when that could not be read", async () => {
    deletesIdentity = new Error("network");
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    expect(body()).not.toContain("一起删除");
    expect(body()).toContain("只删除控制台账户");
  });
});

describe("after confirming", () => {
  it.each([
    ["deleted", "控制台账户和统一登录的账户都已删除"],
    ["absent", "统一登录里已经没有这个账户"],
    ["unmanaged", "身份源的账户还在"],
  ])("says what became of the account at the provider (%s)", async (identity, copy) => {
    outcome = { ok: true, identity };
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(deleted).toEqual(["u-1"]);
    expect(toasts[0][0]).toBe("success");
    expect(toasts[0][1]).toContain("zhangsan");
    expect(toasts[0][1]).toContain(copy);
  });

  it("says how many grants in the data service went with the account", async () => {
    outcome = { ok: true, identity: "deleted", data_grants_revoked: 3 };
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][1]).toContain("控制台账户和统一登录的账户都已删除");
    expect(toasts[0][1]).toContain("此人在数据服务里的 3 条授权已收回");
  });

  it.each([[0], [undefined]])("says nothing about grants when there were none (%s)", async (count) => {
    outcome = { ok: true, identity: "deleted", data_grants_revoked: count };
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][1]).not.toContain("授权");
  });

  it("says that what agents remembered about the person went with the account", async () => {
    outcome = { ok: true, identity: "deleted", memory: { actors: 2, objects: 4, records: 6, failed: [] } };
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][0]).toBe("success");
    expect(toasts[0][1]).toContain("各 Agent 记下的此人的记忆已删除（2 段）");
  });

  it.each([[{ actors: 0, objects: 0, records: 0, failed: [] }], [undefined]])(
    "says nothing about memory when there was none (%s)",
    async (memory) => {
      outcome = { ok: true, identity: "deleted", memory };
      open();
      await waitFor(() => expect(confirm().disabled).toBe(false));
      fireEvent.click(confirm());
      await waitFor(() => expect(toasts).toHaveLength(1));
      expect(toasts[0][0]).toBe("success");
      expect(toasts[0][1]).not.toContain("记忆");
    },
  );

  it("memory that could not be removed is said as an error, with the account deleted", async () => {
    outcome = {
      ok: true,
      identity: "deleted",
      memory: { actors: 1, objects: 0, records: 0, failed: ["records not deleted (HTTP 503)"] },
    };
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(deleted).toEqual(["u-1"]);
    expect(toasts[0][0]).toBe("error");
    expect(toasts[0][1]).toContain("控制台账户和统一登录的账户都已删除");
    expect(toasts[0][1]).toContain("此人的记忆有一部分没有删掉（records not deleted (HTTP 503)）");
    expect(toasts[0][1]).toContain("agent-memory.sh unowned");
    expect(toasts[0][1]).not.toContain("记忆已删除");
  });

  it("the only owner of a data domain is not deleted: the refusal names the data domains and what to do", async () => {
    const { localizedMessage } = await import("../../../lib/api");
    outcome = new ApiError("users.sole_data_owner", localizedMessage("users.sole_data_owner", "kept"), {
      user_id: "u-1", namespaces: ["7f1c2b5e-finance", "9a0d-sales"], total: 2,
    });
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][0]).toBe("error");
    for (const text of [toasts[0][1], screen.getByRole("dialog").textContent ?? ""]) {
      expect(text).toContain("唯一的所有者");
      expect(text).toContain("什么都没有改动");
      expect(text).toContain("加一位所有者");
      expect(text).toContain("数据域编号：7f1c2b5e-finance, 9a0d-sales");
    }
  });

  it("says how many there are when the refusal lists only some", async () => {
    const { localizedMessage } = await import("../../../lib/api");
    outcome = new ApiError("users.sole_data_owner", localizedMessage("users.sole_data_owner", "kept"), {
      namespaces: ["a", "b"], total: 61,
    });
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][1]).toContain("数据域编号：a, b，共 61 个");
  });

  it.each([
    ["users.identity_kept", "什么都没有改动", "停用"],
    ["users.identity_function_outdated", "什么都没有删除", "升级"],
    ["applications.unavailable", "什么都没有删除", "稍后"],
    // the function takes the grants back before it deletes: one that did not finish may have
    // taken some back, and the page does not say "nothing was changed"
    ["users.delete_unfinished", "此人在数据服务里的授权可能已经收回了一部分或全部", "再删除一次"],
  ])("a refusal (%s) says what was or was not changed and what to do", async (code, unchanged, next) => {
    const { localizedMessage } = await import("../../../lib/api");
    outcome = new ApiError(code, localizedMessage(code, "provider refused"), { reason: "x" });
    open();
    await waitFor(() => expect(confirm().disabled).toBe(false));
    fireEvent.click(confirm());
    await waitFor(() => expect(toasts).toHaveLength(1));
    expect(toasts[0][0]).toBe("error");
    expect(toasts[0][1]).toContain(unchanged);
    expect(toasts[0][1]).toContain(next);
    // the dialog stays, so the administrator can read it and choose
    expect(screen.getByTestId("v2-confirm-body")).toBeTruthy();
  });
});
