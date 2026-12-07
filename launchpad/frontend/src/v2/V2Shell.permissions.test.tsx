// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import i18next from "i18next";
import { useContext } from "react";
import { initReactI18next } from "react-i18next";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "../auth/auth-context";
import type { AgentPermission } from "../lib/api";
import en from "../locales/en/common.json";
import zhCN from "../locales/zh-CN/common.json";
import { DataEntitlementContext } from "./shell-slots";
import { V2Shell } from "./V2Shell";

/**
 * The top
 * bar and the sidebar list what the signed-in person's permissions reach, and an address
 * typed by hand answers by the same rule with a page that says so. Three people: a business
 * user (the default of a newly approved member: `identity.grant` only), a member an
 * administrator granted part of the permissions, and an administrator.
 */

// every module is on; nothing is loading
vi.mock("../lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/capabilities")>()),
  useFeatures: () => ({ features: null, loading: false }),
}));

const PAGES = [
  "/v2", "/v2/agents", "/v2/registry", "/v2/knowledge-bases", "/v2/chat", "/v2/memory",
  "/v2/connections", "/v2/governance", "/v2/policy", "/v2/observability", "/v2/eval/insights", "/v2/eval/data",
  "/v2/eval/evaluators", "/v2/eval/tasks", "/v2/eval/online", "/v2/eval/experiments", "/v2/workspaces", "/v2/users",
  "/v2/settings/model-providers", "/v2/videos", "/agents/new", "/v2/announcements", "/namespaces",
];

/** A page as the shell mounts it; it shows what the shell hands every page about the
 *  person's standing with COA (`shell-slots.ts`: the workbench reads it). */
function Page({ path }: { path: string }) {
  const entitlement = useContext(DataEntitlementContext);
  return <div data-testid="page" data-entitlement={entitlement}>{`the page at ${path}`}</div>;
}

type Person = { role: "admin" | "member"; granted: AgentPermission[]; builtIn?: boolean };
const BUSINESS: Person = { role: "member", granted: ["identity.grant"] };
const BUILDER: Person = { role: "member", granted: ["identity.grant", "agents.deploy"] };
const ADMIN: Person = { role: "admin", granted: [] };

function open(person: Person, at = "/v2") {
  const isAdmin = person.role === "admin";
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true,
        username: "someone",
        userId: person.builtIn ? null : "u-1", // the built-in administrator has no account row
        role: person.role,
        email: null,
        accountExpiresAt: null,
        isAdmin,
        can: (permission) => isAdmin || person.granted.includes(permission),
        logout: async () => undefined,
      }}
    >
      <MemoryRouter initialEntries={[at]}>
        <Routes>
          <Route element={<V2Shell />}>
            {PAGES.map((path) => (
              <Route key={path} path={path} element={<Page path={path} />} />
            ))}
          </Route>
        </Routes>
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

const LOADED = { timeout: 5_000 };
const sidebar = () => document.querySelector("aside.v2-side") as HTMLElement | null;
const entries = () => [...(sidebar()?.querySelectorAll("a.v2-side-item") ?? [])].map((a) => a.textContent);
/** the top bar's entries: single pages and centres */
const topBar = () => [...screen.getByTestId("v2-centers").querySelectorAll("a")].map((a) => a.textContent);
const openEntry = () => screen.getByTestId("v2-centers").querySelector("a.on")?.textContent;
const crumbs = () => [...screen.getByTestId("v2-crumbs").querySelectorAll("li")].map((li) => li.textContent);
const userMenu = () => {
  fireEvent.click(screen.getByTestId("v2-user-menu"));
  return [...screen.getByTestId("v2-user-menu-list").querySelectorAll('[role="menuitem"]')].map((item) => item.textContent);
};

/** What the shell is told about the person's grants on the data pages. The default stub
 *  below answers every request alike, which reads as "no refusal": the centre is listed. */
function withoutDataGrant() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost").pathname;
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (url === "/runtime-config.json") return json({ apiEndpoint: "/api/coa/data" });
      if (url === "/api/coa/data/namespaces") return json({ message: "no role" }, 403);
      if (url === "/api/coa/data/principals/me/grants") return json({ grants: [] });
      return json({ status: "ok", schemaVersion: 1, categories: [], sections: [], videos: [], collections: [] });
    }),
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN",
    resources: { en: { common: en }, "zh-CN": { common: zhCN } },
    defaultNS: "common",
    interpolation: { escapeValue: false },
  });
  window.matchMedia = ((query: string) => ({
    matches: false, media: query, onchange: null,
    addEventListener: () => undefined, removeEventListener: () => undefined,
    addListener: () => undefined, removeListener: () => undefined, dispatchEvent: () => false,
  }) as MediaQueryList) as typeof window.matchMedia;
});
beforeEach(async () => {
  await i18next.changeLanguage("zh-CN");
  // the shell's own reads (health, the demo-video catalogue): an empty, well-formed answer
  const body = JSON.stringify({ status: "ok", schemaVersion: 1, categories: [], sections: [], videos: [], collections: [] });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status: 200, headers: { "Content-Type": "application/json" } })));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("what each person finds in the top bar and the sidebar", () => {
  it("a business user without a grant on the data pages: the workbench and chat, no sidebar, their own pages under their name", async () => {
    withoutDataGrant();
    open(BUSINESS);
    await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话"]));
    expect(openEntry()).toBe("工作台");
    expect(sidebar()).toBeNull(); // the workbench has no sidebar
    expect(screen.queryByTestId("v2-side-toggle")).toBeNull();
    expect(crumbs()).toEqual(["工作台"]);
    // the Agent centre would hold nothing but their own authorizations: they are here instead
    // and so is what they may do here at all ("My access"), which every member has
    expect(userMenu()).toEqual(["外部凭证", "API 访问", "我的权限", "退出登录"]);
    expect(screen.getByTestId("v2-account-/v2/my-access").getAttribute("href")).toBe("/v2/my-access");
    expect(screen.getByTestId("v2-account-/v2/connections").getAttribute("href")).toBe("/v2/connections");
  });

  it("a business user's own page opens without a sidebar and is marked in the user menu", async () => {
    withoutDataGrant();
    open(BUSINESS, "/v2/connections");
    await screen.findByTestId("page", undefined, LOADED);
    expect(sidebar()).toBeNull();
    expect(openEntry()).toBeUndefined();
    expect(crumbs()).toEqual(["外部凭证"]); // not a centre for this person: the page alone
    fireEvent.click(screen.getByTestId("v2-user-menu"));
    expect(screen.getByTestId("v2-account-/v2/connections").getAttribute("aria-current")).toBe("page");
  });

  it("the same business user holding a grant there also has the data semantics centre", async () => {
    open(BUSINESS);
    await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话", "数据语义中心"]));
  });

  it("a member granted the deploy permission: the Agent and the evaluation centre, nothing of another permission", async () => {
    open(BUILDER, "/v2/agents");
    await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话", "Agent 中心", "数据语义中心", "评估中心"]));
    expect(openEntry()).toBe("Agent 中心");
    expect(screen.getByTestId("v2-side-title").textContent).toBe("Agent 中心");
    expect(entries()).toEqual(["Agent", "知识库", "记忆", "工具与网关", "外部凭证", "资产目录", "运行监控"]);
    expect(crumbs()).toEqual(["Agent 中心", "Agent"]);
  });

  it("the sidebar is the open centre's pages, and changes with the centre", async () => {
    const first = open(BUILDER, "/v2/eval/tasks");
    await screen.findByTestId("page", undefined, LOADED);
    expect(openEntry()).toBe("评估中心");
    expect(entries()).toEqual(["评估总览", "评估数据", "评估器", "评估任务", "在线评估", "灰度发布"]);
    expect(sidebar()!.querySelector("a.active")?.textContent).toBe("评估任务");
    // the place kept for the evaluation-plan wizard is not a link anywhere
    expect(document.body.textContent).not.toContain("生成评估方案");
    // a centre's top-bar entry leads to its first page
    expect(screen.getByTestId("v2-center-eval").getAttribute("href")).toBe("/v2/eval/insights");
    expect(screen.getByTestId("v2-center-agents").getAttribute("href")).toBe("/v2/agents");
    first.unmount();
    open(BUILDER, "/v2/chat");
    await screen.findByTestId("page", undefined, LOADED);
    expect(openEntry()).toBe("对话");
    expect(sidebar()).toBeNull(); // chat has no sidebar
  });

  it("an administrator: all four centres; the configuration centre holds the administrator pages", async () => {
    open(ADMIN, "/v2/users");
    await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话", "Agent 中心", "数据语义中心", "评估中心", "配置中心"]));
    // the tool policy is not here: it is a page of the Agent centre
    expect(entries()).toEqual(["模型", "用户", "环境", "API 访问", "我的权限"]);
    expect(crumbs()).toEqual(["配置中心", "用户"]);
    // nothing of their own to list: the user menu is the sign-out
    expect(userMenu()).toEqual(["退出登录"]);
  });

  it("a page is told what the shell heard from COA about the person — the workbench shows its data part by it", async () => {
    const granted = open(ADMIN);
    const page = await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(page.getAttribute("data-entitlement")).toBe("open"));
    expect(topBar()).toContain("数据语义中心");
    granted.unmount();

    withoutDataGrant();
    const refused = open(ADMIN);
    const second = await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话", "Agent 中心", "评估中心", "配置中心"]));
    expect(second.getAttribute("data-entitlement")).toBe("none");
    refused.unmount();

    // the built-in administrator: COA is not even asked, and the page is told `none` at once
    const asked: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      asked.push(String(input));
      return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.stubGlobal("fetch", fetchMock);
    open({ ...ADMIN, builtIn: true });
    const third = await screen.findByTestId("page", undefined, LOADED);
    expect(third.getAttribute("data-entitlement")).toBe("none");
    expect(topBar()).not.toContain("数据语义中心");
    expect(asked.filter((url) => url.includes("/coa/") || url.includes("runtime-config"))).toEqual([]);
  });

  it("the tool policy is a page of the Agent centre, right after the gateways", async () => {
    const first = open(ADMIN, "/v2/policy");
    await screen.findByTestId("page", undefined, LOADED);
    expect(openEntry()).toBe("Agent 中心");
    expect(entries()).toEqual(["Agent", "知识库", "记忆", "工具与网关", "工具策略", "外部凭证", "资产目录", "运行监控"]);
    expect(sidebar()!.querySelector("a.active")?.textContent).toBe("工具策略");
    first.unmount();
    // a member whose one management permission is the tool policy: the Agent centre is that
    // page (and their own authorizations); there is no configuration centre for them
    open({ role: "member", granted: ["identity.grant", "policy.manage"] }, "/v2/policy");
    await screen.findByTestId("page", undefined, LOADED);
    await waitFor(() => expect(topBar()).toEqual(["工作台", "对话", "Agent 中心", "数据语义中心"]));
    expect(entries()).toEqual(["工具策略", "外部凭证"]);
    expect(crumbs()).toEqual(["Agent 中心", "工具策略"]);
  });

  it("a builder without the tool-policy permission is told so at its address, under the Agent centre", async () => {
    open(BUILDER, "/v2/policy");
    await screen.findByTestId("v2-no-permission", undefined, LOADED);
    expect(openEntry()).toBe("Agent 中心");
    expect(entries()).not.toContain("工具策略");
    expect(crumbs()).toEqual(["Agent 中心", "工具策略"]);
  });

  it("the videos are under Help, for everyone", async () => {
    open(BUSINESS);
    await screen.findByTestId("page", undefined, LOADED);
    fireEvent.click(screen.getByTestId("v2-help"));
    const video = within(screen.getByTestId("v2-help-list")).getByRole("menuitem");
    expect(video.textContent).toBe("视频介绍");
    expect(video.getAttribute("href")).toBe("/v2/videos");
  });

  it("the sidebar can be folded away and brought back", async () => {
    open(ADMIN, "/v2/agents");
    await screen.findByTestId("page", undefined, LOADED);
    const toggle = screen.getByTestId("v2-side-toggle");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(toggle);
    expect(sidebar()).toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle);
    expect(sidebar()).not.toBeNull();
    window.localStorage.removeItem("launchpad_v2_side_hidden");
  });
});

describe("where the page is: the bar under the top bar", () => {
  it("a page of a centre: the centre as text, the page as the one that is open", async () => {
    open(ADMIN, "/v2/policy");
    await screen.findByTestId("page", undefined, LOADED);
    expect(crumbs()).toEqual(["Agent 中心", "工具策略"]);
    expect(screen.getByTestId("v2-crumb-text").textContent).toBe("Agent 中心"); // a centre has no page: not a link
    expect(screen.getByTestId("v2-crumb-current").getAttribute("aria-current")).toBe("page");
    expect(screen.queryByTestId("v2-crumb-link")).toBeNull();
  });

  it("a sub-page: the page becomes the way back to it", async () => {
    open(ADMIN, "/v2/agents?view=detail&id=a-1");
    await screen.findByTestId("page", undefined, LOADED);
    expect(crumbs()).toEqual(["Agent 中心", "Agent"]);
    expect(screen.getByTestId("v2-crumb-link").getAttribute("href")).toBe("/v2/agents");
  });

  it("a page under no entry: the way back to the workbench", async () => {
    open(BUSINESS, "/v2/announcements");
    await screen.findByTestId("page", undefined, LOADED);
    expect(crumbs()).toEqual(["工作台"]);
    expect(screen.getByTestId("v2-crumb-link").getAttribute("href")).toBe("/v2");
    expect(openEntry()).toBeUndefined();
  });

  it("a data page: the bar is left to the data pages' own trail, and their centre is open even without a grant", async () => {
    withoutDataGrant();
    open(BUSINESS, "/namespaces");
    await screen.findByTestId("page", undefined, LOADED);
    expect(screen.queryByTestId("v2-crumbs")).toBeNull();
    expect(openEntry()).toBe("数据语义中心");
    // no page about people here: a person's roles are under "My access" and in Users
    expect(entries()).toEqual(["数据域", "演练场", "查询历史", "MCP 接入"]);
  });
});

describe("an address typed by hand", () => {
  it("tells a business user they lack the permission, which permissions open the page, and whom to ask", async () => {
    open(BUSINESS, "/v2/agents");
    const notice = await screen.findByTestId("v2-no-permission", undefined, LOADED);
    expect(screen.queryByTestId("page")).toBeNull(); // the page is not mounted: none of its requests go out
    expect(notice.getAttribute("data-access")).toBe("permission");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toContain("Agent");
    expect(notice.textContent).toContain("你没有这个功能的权限");
    expect(notice.textContent).toContain("打开“Agent”需要“Agent 权限”中的任一项：部署、删除。这几项你的账户都没有。");
    expect(notice.textContent).toContain("请联系管理员在“用户”页为你开通");
    expect(within(notice).getByRole("link", { name: "去对话" }).getAttribute("href")).toBe("/v2/chat");
  });

  it("a member who holds other permissions is told which one is missing — not that they hold none", async () => {
    // an account with three permissions must not read 「你的账户一项也没有」
    open({ role: "member", granted: ["agents.deploy", "identity.manage", "memory.manage"] }, "/v2/policy");
    const notice = await screen.findByTestId("v2-no-permission", undefined, LOADED);
    expect(notice.textContent).toContain("打开“工具策略”需要“Agent 权限”中的这一项：策略。你的账户没有这一项。");
    expect(notice.textContent).not.toContain("一项也没有");
    expect(notice.textContent).toContain("请联系管理员在“用户”页为你开通");
  });

  it("answers the same on the agent flows that live outside /v2", async () => {
    open(BUSINESS, "/agents/new");
    expect((await screen.findByTestId("v2-no-permission", undefined, LOADED)).textContent).toContain("打开“Agent”需要");
    expect(screen.queryByTestId("page")).toBeNull();
  });

  it("tells a member an administrator page is for administrators, whatever permissions they hold", async () => {
    open({ role: "member", granted: ["agents.deploy", "identity.manage", "eval.run", "policy.manage", "memory.manage"] }, "/v2/users");
    const notice = await screen.findByTestId("v2-no-permission", undefined, LOADED);
    expect(notice.getAttribute("data-access")).toBe("admin");
    expect(notice.textContent).toContain("“用户”只有管理员可以使用。需要这项工作时，请联系管理员。");
    // a role, not a permission: nothing to be granted in User Management
    expect(notice.textContent).not.toContain("开通");
    expect(screen.queryByTestId("page")).toBeNull();
  });

  it("opens the page for the member who holds one of its permissions, and for an administrator", async () => {
    const first = open(BUILDER, "/v2/agents");
    expect((await screen.findByTestId("page", undefined, LOADED)).textContent).toContain("the page at /v2/agents");
    expect(screen.queryByTestId("v2-no-permission")).toBeNull();
    first.unmount();
    open(ADMIN, "/v2/users");
    expect((await screen.findByTestId("page", undefined, LOADED)).textContent).toContain("the page at /v2/users");
  });

  it("opens what every member may use", async () => {
    for (const path of ["/v2", "/v2/chat", "/v2/connections", "/v2/videos"]) {
      const view = open(BUSINESS, path);
      expect((await screen.findByTestId("page", undefined, LOADED)).textContent, path).toBe(`the page at ${path}`);
      view.unmount();
    }
  });

  it("says it in English too", async () => {
    await i18next.changeLanguage("en");
    open(BUSINESS, "/v2/registry");
    const notice = await screen.findByTestId("v2-no-permission", undefined, LOADED);
    expect(notice.textContent).toContain("You do not have permission for this feature");
    expect(notice.textContent).toContain("Opening “Registry” takes this agent permission: Deploy. Your account does not hold it.");
    expect(notice.textContent).toContain("ask an administrator to grant it to you in User Management");
  });
});
