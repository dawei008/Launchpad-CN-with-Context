import { describe, expect, it } from "vitest";

import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { AGENT_PERMISSIONS, type AgentPermission } from "../lib/api";
import type { Feature } from "../lib/capabilities";
import {
  activeNavGroup,
  activeNavItem,
  canOpen,
  navAccess,
  navFor,
  RESERVED_ENTRIES,
  V2_NAV,
  visibleNav,
  type V2NavGroup,
} from "./nav";

const group = (key: string) => V2_NAV.find((candidate) => candidate.key === key)!;
const tos = (key: string) => group(key).items.map((item) => item.to);
const label = (catalogue: unknown, key: string) =>
  key.split(".").reduce<unknown>((node, part) => (node as Record<string, unknown>)[part], catalogue) as string;

/**
 * The navigation: the
 * top bar holds the workbench, chat and four centres; a centre's pages are the sidebar; the
 * video library is under Help. Where a page is listed does not change its address.
 */
describe("the centres and what is in them", () => {
  it("top bar: workbench, chat, then the four centres; Help is not a top-bar entry", () => {
    expect(V2_NAV.map((g) => [g.key, g.kind])).toEqual([
      ["home", "page"],
      ["chat", "page"],
      ["agents", "center"],
      ["data", "center"],
      ["eval", "center"],
      ["config", "center"],
      ["help", "help"],
    ]);
    expect(V2_NAV.map((g) => label(zh, g.labelKey))).toEqual([
      "工作台", "对话", "Agent 中心", "数据语义中心", "评估中心", "配置中心", "帮助",
    ]);
    expect(V2_NAV.map((g) => label(en, g.labelKey))).toEqual([
      "Workbench", "Chat", "Agents", "Data semantics", "Evaluation", "Configuration", "Help",
    ]);
  });

  it("a single page is its group: the workbench and chat have no sidebar to list", () => {
    expect(tos("home")).toEqual(["/v2"]);
    expect(tos("chat")).toEqual(["/v2/chat"]);
  });

  it("Agent centre: an agent and what it is built from, guarded by and watched with", () => {
    expect(tos("agents")).toEqual([
      "/v2/agents", "/v2/knowledge-bases", "/v2/memory", "/v2/governance", "/v2/policy", "/v2/connections", "/v2/registry",
      "/v2/observability",
    ]);
    expect(group("agents").items.map((item) => label(zh, item.labelKey))).toEqual([
      "Agent", "知识库", "记忆", "工具与网关", "工具策略", "外部凭证", "资产目录", "运行监控",
    ]);
    // the tool policy sits right after the gateways it guards, in the Agent centre;
    // its address, feature and permission are its own, not the centre's
    const policy = group("agents").items.find((item) => item.to === "/v2/policy")!;
    expect([policy.feature, policy.permissions, policy.admin, policy.personal]).toEqual(["policy", ["policy.manage"], undefined, undefined]);
  });

  it("data semantics centre: the data pages, on their own addresses", () => {
    expect(tos("data")).toEqual(["/namespaces", "/playground", "/query-history", "/mcp"]);
    expect(group("data").items.map((item) => label(zh, item.labelKey))).toEqual([
      "数据域",
      "演练场",
      "查询历史",
      "MCP 接入",
    ]);
  });

  // Users and roles are one place in the console. The data
  // service's "profile" and its members page are not in this centre: a person's own roles are
  // under "My access", an administrator reads and changes them on the Users page.
  it("data semantics centre: no page about people — whoever is looking, whatever the data service says", () => {
    const dataTos = (viewer: Parameters<typeof visibleNav>[0]) =>
      visibleNav(viewer, null).find((g) => g.key === "data")!.items.map((item) => item.to);
    for (const viewer of [{ isAdmin: false, can: () => false }, { isAdmin: true, can: () => true }]) {
      expect(dataTos(viewer)).toEqual(["/namespaces", "/playground", "/query-history", "/mcp"]);
    }
    const everywhere = V2_NAV.flatMap((g) => g.items.map((item) => item.to));
    expect(everywhere).not.toContain("/profile");
    expect(everywhere).not.toContain("/identity");
  });

  it("\"My access\" is every member's, and about their own account: the last entry of the configuration centre", () => {
    const entry = group("config").items.at(-1)!;
    expect([entry.to, label(zh, entry.labelKey), label(en, entry.labelKey)]).toEqual(["/v2/my-access", "我的权限", "My access"]);
    expect([entry.admin, entry.permissions, entry.feature, entry.personal]).toEqual([undefined, undefined, undefined, true]);
    expect(canOpen("/v2/my-access", { isAdmin: false, can: () => false })).toBe(true);
    // its sub-page (the data service's platform roles, for a holder who is not an
    // administrator of the console) is the same entry
    expect(canOpen("/v2/my-access?view=platform-roles", { isAdmin: false, can: () => false })).toBe(true);
    expect(canOpen("/v2/users?view=platform-roles", { isAdmin: false, can: () => true })).toBe(false);
  });

  it("evaluation centre", () => {
    expect(tos("eval")).toEqual([
      "/v2/eval/insights", "/v2/eval/plan", "/v2/eval/data", "/v2/eval/evaluators", "/v2/eval/tasks", "/v2/eval/online",
      "/v2/eval/experiments",
    ]);
    expect(group("eval").items.map((item) => label(zh, item.labelKey))).toEqual([
      "评估总览", "生成评估方案", "评估数据", "评估器", "评估任务", "在线评估", "灰度发布",
    ]);
  });

  it("configuration centre: models, the two administrator pages, then one's own API access and access — no tool policy", () => {
    expect(tos("config")).toEqual(["/v2/settings/model-providers", "/v2/users", "/v2/workspaces", "/v2/api-access", "/v2/my-access"]);
    expect(group("config").items.map((item) => label(zh, item.labelKey))).toEqual(["模型", "用户", "环境", "API 访问", "我的权限"]);
    // every member's, and about their own account: for somebody who may open nothing else
    // in this centre it is reached from the user menu
    const own = group("config").items.find((item) => item.to === "/v2/api-access")!;
    expect([own.personal, own.admin, own.permissions, own.feature]).toEqual([true, undefined, undefined, undefined]);
  });

  it("Help: the one video entry, for everyone", () => {
    expect(group("help").items.map((item) => [item.to, item.feature, item.admin])).toEqual([["/v2/videos", "videos", undefined]]);
  });

  it("no entry carries an icon: the navigation is text", () => {
    for (const item of V2_NAV.flatMap((g) => g.items)) expect(item).not.toHaveProperty("icon");
  });

  it("every address is listed once", () => {
    const all = V2_NAV.flatMap((g) => g.items.map((item) => item.to));
    expect(new Set(all).size).toBe(all.length);
  });
});

describe("the evaluation-plan wizard", () => {
  it("is the second entry of the evaluation centre and no place is reserved for it", () => {
    expect(RESERVED_ENTRIES).toEqual([]);
    expect(tos("eval").slice(0, 2)).toEqual(["/v2/eval/insights", "/v2/eval/plan"]);
    const entry = V2_NAV.find((g) => g.key === "eval")!.items[1];
    expect(label(zh, entry.labelKey)).toBe("生成评估方案");
    // every route of the wizard asks for `eval.run` — so does its entry, and nothing else
    expect(entry.permissions).toEqual(["eval.run"]);
    expect(activeNavItem("/v2/eval/plan", "?source=abc")?.to).toBe("/v2/eval/plan");
  });
});

describe("which entry and which centre an address belongs to", () => {
  it("a page and its sub-pages", () => {
    expect(activeNavItem("/v2/policy", "")?.labelKey).toBe("nav.policy");
    expect(activeNavItem("/v2/policy", "?view=engine&engine=pe_1&tab=gateways")?.labelKey).toBe("nav.policy");
    expect(activeNavItem("/v2/governance", "?view=gateway&gateway=gw_1&section=policy-engine")?.labelKey).toBe("nav.gateway");
    expect(activeNavItem("/agents/new", "")?.to).toBe("/v2/agents"); // the agent flows' routes outside /v2
  });

  it("the centre is the one that holds the entry; old bookmarks land where they always did", () => {
    const centreOf = (pathname: string, search = "") => activeNavGroup(pathname, search)?.key;
    expect(centreOf("/v2")).toBe("home");
    expect(centreOf("/v2/chat", "?agent=a-1")).toBe("chat");
    expect(centreOf("/v2/agents", "?view=detail&id=a-1")).toBe("agents");
    expect(centreOf("/v2/connections")).toBe("agents");
    expect(centreOf("/v2/observability")).toBe("agents");
    expect(centreOf("/v2/eval/tasks", "?view=new")).toBe("eval");
    expect(centreOf("/v2/policy")).toBe("agents");
    expect(centreOf("/v2/policy", "?view=engine&engine=pe_1")).toBe("agents");
    expect(centreOf("/v2/settings/model-providers")).toBe("config");
    expect(centreOf("/namespaces/ns-1/sources")).toBe("data");
    expect(centreOf("/v2/videos")).toBe("help");
    expect(centreOf("/v2/announcements")).toBeUndefined(); // under no entry
  });

  it("a data page under no entry (the service-status page) still belongs to the data centre", () => {
    const isDataPage = (pathname: string) => pathname.startsWith("/system-health");
    expect(activeNavGroup("/system-health", "", isDataPage)?.key).toBe("data");
    expect(activeNavGroup("/system-health", "")).toBeUndefined();
    // the two addresses about people are not data pages (they redirect)
    expect(activeNavGroup("/profile", "")).toBeUndefined();
    expect(activeNavGroup("/identity", "")).toBeUndefined();
  });
});

/**
 * Who sees what. A newly approved member is a business user: every
 * permission is off except `identity.grant`. The navigation lists, and the route gate
 * opens, only what the viewer's permissions reach. The data pages carry no console
 * permission (COA's own grants decide inside those pages); whether their centre is listed
 * follows what COA says about the person (`dataAccess`).
 */
describe("the navigation by permission", () => {
  const viewer = (...granted: AgentPermission[]) => ({ isAdmin: false, can: (p: AgentPermission) => granted.includes(p) });
  const admin = { isAdmin: true, can: () => true };
  const listed = (who: { isAdmin: boolean; can: (p: AgentPermission) => boolean }) =>
    visibleNav(who, null).flatMap((g) => g.items.map((item) => item.to));

  const EVERYONE = ["/v2", "/v2/chat", "/v2/api-access", "/v2/my-access", "/namespaces", "/playground", "/query-history", "/mcp", "/v2/videos"];
  const EVALUATION = ["/v2/eval/insights", "/v2/eval/data", "/v2/eval/evaluators", "/v2/eval/tasks", "/v2/eval/online"];
  const inOrder = (wanted: string[]) => V2_NAV.flatMap((g) => g.items.map((i) => i.to)).filter((to) => wanted.includes(to));

  it("a business user may open the workbench, chat, their own authorizations, the data pages and the videos", () => {
    expect(listed(viewer("identity.grant"))).toEqual(inOrder([...EVERYONE, "/v2/connections"]));
  });

  it("a member with no permission at all loses the authorizations entry too", () => {
    expect(listed(viewer())).toEqual(inOrder(EVERYONE));
  });

  it("a member granted the deploy permission sees the build pages, what a builder reads, and no page of another permission", () => {
    expect(listed(viewer("identity.grant", "agents.deploy"))).toEqual(
      inOrder([
        ...EVERYONE, "/v2/connections",
        "/v2/agents", "/v2/registry", "/v2/knowledge-bases", "/v2/memory", "/v2/governance", "/v2/observability",
        ...EVALUATION, "/v2/eval/experiments",
      ]),
    );
  });

  it("a member granted only the evaluation permission sees evaluation (the plan wizard included) and observability, not the build pages", () => {
    expect(listed(viewer("identity.grant", "eval.run"))).toEqual(
      inOrder([...EVERYONE, "/v2/connections", "/v2/observability", ...EVALUATION, "/v2/eval/plan"]),
    );
  });

  it("the plan wizard is listed for `eval.run` only: a builder who cannot run evaluations does not see it", () => {
    expect(listed(viewer("identity.grant", "agents.deploy"))).not.toContain("/v2/eval/plan");
    expect(listed(viewer("identity.grant"))).not.toContain("/v2/eval/plan");
    expect(listed(viewer("eval.run"))).toContain("/v2/eval/plan");
  });

  it.each([
    ["agents.delete", ["/v2/agents"]],
    ["memory.manage", ["/v2/memory"]],
    ["policy.manage", ["/v2/policy"]],
    ["identity.manage", ["/v2/connections", "/v2/governance", "/v2/settings/model-providers"]],
  ] as Array<[AgentPermission, string[]]>)("%s alone opens %j", (permission, pages) => {
    expect(listed(viewer(permission))).toEqual(inOrder([...EVERYONE, ...pages]));
  });

  it("an administrator sees every entry, the two administrator pages included", () => {
    const all = V2_NAV.flatMap((g) => g.items.map((i) => i.to));
    expect(listed(admin)).toEqual(all);
    expect(all).toEqual(expect.arrayContaining(["/v2/users", "/v2/workspaces"]));
    for (const to of ["/v2/users", "/v2/workspaces"]) {
      // every permission and still not an administrator
      expect(listed({ isAdmin: false, can: () => true })).not.toContain(to);
    }
  });

  it("drops a group that has no entry left, and an entry of a module the deployment does not expose", () => {
    expect(visibleNav(viewer("eval.run"), null).map((g) => g.key)).toEqual(["home", "chat", "agents", "data", "eval", "config", "help"]);
    expect(visibleNav(viewer(), null).map((g) => g.key)).toEqual(["home", "chat", "data", "config", "help"]);
    const withoutChat = new Set<Feature>(["identity", "videos"]);
    const shown = visibleNav(viewer("identity.grant"), withoutChat);
    expect(shown.flatMap((g) => g.items.map((i) => i.to))).not.toContain("/v2/chat");
    expect(shown.map((g) => g.key)).not.toContain("chat");
  });

  it("says why an entry is closed: administrators only, or none of its permissions", () => {
    const entry = (to: string) => V2_NAV.flatMap((g) => g.items).find((i) => i.to === to)!;
    expect(navAccess(entry("/v2/users"), viewer("agents.deploy"))).toBe("admin");
    expect(navAccess(entry("/v2/registry"), viewer("identity.grant"))).toBe("permission");
    expect(navAccess(entry("/v2/registry"), viewer("agents.deploy"))).toBe("ok");
    expect(navAccess(entry("/v2/chat"), viewer())).toBe("ok");
    expect(navAccess(entry("/v2/users"), admin)).toBe("ok");
  });

  it("answers for an address the way it answers for the entry it belongs to", () => {
    const business = viewer("identity.grant");
    expect(canOpen("/v2/chat", business)).toBe(true);
    expect(canOpen("/v2/agents?view=new", business)).toBe(false);
    expect(canOpen("/agents/new", business)).toBe(false); // the agent flows' routes outside /v2
    expect(canOpen("/v2/eval/tasks?view=new", business)).toBe(false);
    expect(canOpen("/v2/eval/tasks?view=new", viewer("eval.run"))).toBe(true);
    expect(canOpen("/v2/announcements", business)).toBe(true); // under no entry: the page decides
    expect(canOpen("/namespaces/ns-1/sources", business)).toBe(true); // a data page
  });

  it("names only real permissions, and never the one no route uses", () => {
    const declared = new Set(V2_NAV.flatMap((g) => g.items.flatMap((i) => i.permissions ?? [])));
    for (const permission of declared) expect(AGENT_PERMISSIONS).toContain(permission);
    expect(declared).not.toContain("agents.convert");
  });
});

describe("the data centre follows what COA says about the person", () => {
  const business = (dataAccess?: boolean) => ({ isAdmin: false, can: (p: AgentPermission) => p === "identity.grant", dataAccess });
  const keys = (who: Parameters<typeof visibleNav>[0]) => visibleNav(who, null).map((g) => g.key);

  it("no grant on any data domain: the centre is not listed, for a member and for an administrator alike", () => {
    expect(keys(business(false))).not.toContain("data");
    expect(keys({ isAdmin: true, can: () => true, dataAccess: false })).not.toContain("data");
  });

  it("a grant, or no answer about it: listed", () => {
    expect(keys(business(true))).toContain("data");
    expect(keys(business())).toContain("data");
  });

  it("a data page still answers a typed address: the route gate does not read the grant", () => {
    expect(canOpen("/namespaces", business(false))).toBe(true);
  });
});

/**
 * What the shell draws (`navFor`): the top bar, the user menu, Help. A centre in which a
 * viewer may open only pages about their own account is not a centre for them.
 */
describe("the shell's navigation for a viewer", () => {
  const viewer = (granted: AgentPermission[], dataAccess = true) => ({
    isAdmin: false,
    can: (p: AgentPermission) => granted.includes(p),
    dataAccess,
  });
  const top = (nav: ReturnType<typeof navFor>) => nav.top.map((g) => g.key);

  it("an administrator: six top-bar entries, nothing in the user menu, the videos under Help", () => {
    const nav = navFor({ isAdmin: true, can: () => true, dataAccess: true }, null);
    expect(top(nav)).toEqual(["home", "chat", "agents", "data", "eval", "config"]);
    expect(nav.account).toEqual([]);
    expect(nav.help.map((item) => item.to)).toEqual(["/v2/videos"]);
  });

  it("a centre that holds nothing but the viewer's own pages goes to the user menu", () => {
    const personalOnly: V2NavGroup[] = [
      { key: "home", kind: "page", labelKey: "v2.nav.home", items: [{ to: "/v2", labelKey: "v2.nav.home", end: true }] },
      {
        key: "agents",
        kind: "center",
        labelKey: "v2.nav.centerAgents",
        items: [
          { to: "/v2/agents", labelKey: "nav.createAgent", permissions: ["agents.deploy"] },
          { to: "/v2/connections", labelKey: "nav.identity", permissions: ["identity.grant"], personal: true },
        ],
      },
    ];
    const business = navFor(viewer(["identity.grant"]), null, personalOnly);
    expect(top(business)).toEqual(["home"]);
    expect(business.account.map((item) => item.to)).toEqual(["/v2/connections"]);
    // a builder has the centre, and the page is in its sidebar, not in the user menu
    const builder = navFor(viewer(["identity.grant", "agents.deploy"]), null, personalOnly);
    expect(top(builder)).toEqual(["home", "agents"]);
    expect(builder.account).toEqual([]);
  });

  it("a business user without a data grant: the workbench and chat in the top bar, their own authorizations and API access under their name", () => {
    const nav = navFor(viewer(["identity.grant"], false), null);
    expect(top(nav)).toEqual(["home", "chat"]);
    expect(nav.account.map((item) => item.to)).toEqual(["/v2/connections", "/v2/api-access", "/v2/my-access"]);
    expect(nav.help.map((item) => item.to)).toEqual(["/v2/videos"]);
  });

  it("the same business user holding a data grant has the data semantics centre as well", () => {
    expect(top(navFor(viewer(["identity.grant"], true), null))).toEqual(["home", "chat", "data"]);
  });

  it("a member with only the tool-policy permission: the Agent centre holds that page; no configuration centre", () => {
    const nav = navFor(viewer(["identity.grant", "policy.manage"]), null);
    expect(top(nav)).toEqual(["home", "chat", "agents", "data"]);
    const centre = nav.top.find((g) => g.key === "agents")!;
    expect(centre.items.map((item) => item.to)).toEqual(["/v2/policy", "/v2/connections"]);
    // what is left of the configuration centre for them is about their own account: the user menu
    expect(nav.account.map((item) => item.to)).toEqual(["/v2/api-access", "/v2/my-access"]);
  });

  it("a member with only the evaluation permission: no configuration centre", () => {
    expect(top(navFor(viewer(["identity.grant", "eval.run"]), null))).toEqual(["home", "chat", "agents", "data", "eval"]);
  });
});
