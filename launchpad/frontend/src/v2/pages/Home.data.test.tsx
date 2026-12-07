// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "../../auth/auth-context";
import { DataOverviewError, type DataOverview, readDataOverview } from "../../coa-shell/data-overview";
import type { DataEntitlement } from "../../coa-shell/data-entitlement";
import { api, type AgentPermission } from "../../lib/api";
import zhCN from "../../locales/zh-CN/common.json";
import { DataEntitlementContext } from "../shell-slots";
import { V2Home } from "./Home";

/**
 * The data semantics centre on the workbench. It is there exactly for whoever has the
 * centre in the top bar — the shell's own
 * answer about the person, handed down — and asks COA nothing for anybody else: somebody
 * without a grant and the built-in administrator see the workbench without it, with no
 * request that COA would refuse. When COA does not answer, the card says so and offers to
 * ask again; the rest of the workbench is not touched.
 */
vi.mock("./home/AnnouncementBoard", () => ({ AnnouncementBoard: () => <div data-testid="board" /> }));
vi.mock("./home/RecentAgents", () => ({ RecentAgents: () => <div data-testid="recent-agents" /> }));
vi.mock("./videos/ModuleDemo", () => ({ ModuleDemoButton: () => null }));
vi.mock("../../lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/capabilities")>()),
  useFeatures: () => ({ features: null, loading: false }),
}));
vi.mock("../../coa-shell/data-overview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../coa-shell/data-overview")>()),
  readDataOverview: vi.fn(),
}));
const read = vi.mocked(readDataOverview);

const DOMAINS: DataOverview = {
  more: false,
  domains: [
    { id: "ns-sales", name: "retail-sales", displayName: "零售销售分析", status: "ACTIVE", sourceCount: 3, updatedAt: "2026-12-01T02:00:00Z" },
    { id: "ns-supply", name: "supply-chain", displayName: null, status: "ACTIVE", sourceCount: 2, updatedAt: "2026-11-30T02:00:00Z" },
    { id: "ns-old", name: "finance-2025", displayName: "财务（2025 归档）", status: "ARCHIVED", sourceCount: 1, updatedAt: "2026-11-01T02:00:00Z" },
  ],
};

function open(entitlement: DataEntitlement | undefined, granted: AgentPermission[] = ["identity.grant"], isAdmin = false) {
  const page = (
    <MemoryRouter initialEntries={["/v2"]}>
      <V2Home />
    </MemoryRouter>
  );
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "someone", userId: "u-1", role: isAdmin ? "admin" : "member", email: null,
        accountExpiresAt: null, isAdmin, can: (permission) => isAdmin || granted.includes(permission), logout: async () => undefined,
      }}
    >
      {entitlement === undefined ? page : <DataEntitlementContext.Provider value={entitlement}>{page}</DataEntitlementContext.Provider>}
    </AuthContext.Provider>,
  );
}

const tiles = () => [...document.querySelectorAll('[data-testid^="v2-kpi-"]')].map((tile) => tile.getAttribute("data-testid")!.replace("v2-kpi-", ""));
const entries = () =>
  [...document.querySelectorAll('[data-testid^="v2-home-data-entry-"]')].map((a) => [a.querySelector(".t")!.textContent, a.getAttribute("href")]);
const rows = () => [...screen.getByTestId("v2-home-data").querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "zh-CN", resources: { "zh-CN": { common: zhCN } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
beforeEach(() => {
  vi.spyOn(api, "listAgents").mockResolvedValue({ agents: [] } as never);
  vi.spyOn(api, "getOverview").mockResolvedValue({
    active_sessions: 4, eval_runs: 0, eval_pass_rate: null, registry_assets: null,
    services: { gateway: true, memory: true, registry: true, evaluation: false, observability: true },
    service_detail: {},
  } as never);
  vi.spyOn(api, "overviewOnlineQuality").mockResolvedValue({ mean: null, configs: 0, scores: 0, sessions: 0, agents: 0 } as never);
  vi.spyOn(api, "listEvaluationRuns").mockResolvedValue({ runs: [] } as never);
  vi.spyOn(api, "v2OnlineConfigs").mockResolvedValue({ configs: [] } as never);
  read.mockReset();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("the data semantics centre on the workbench", () => {
  it.each([
    ["no grant on any data domain, or the built-in administrator (COA does not know them)", "none"],
    ["the shell has not heard from COA yet", "checking"],
    ["a page outside the shell", undefined],
  ] as Array<[string, DataEntitlement | undefined]>)("%s: no tile, no card, no row — and COA is asked nothing", async (_who, entitlement) => {
    open(entitlement, [], true);
    await screen.findByTestId("v2-health-gateway");
    expect(tiles()).toEqual(["agents", "sessions", "assets", "pass", "quality"]);
    // no scope in the answer (an administrator's, or an older server): the plain window
    expect(screen.getByTestId("v2-kpi-sessions").textContent).not.toContain("你自己的对话");
    expect(screen.queryByTestId("v2-home-data")).toBeNull();
    expect(screen.queryByTestId("v2-health-data")).toBeNull();
    expect(screen.getByTestId("v2-home-health").textContent).toContain("AgentCore 控制平面");
    expect(screen.getByTestId("v2-home-health").textContent).not.toContain("数据语义");
    expect(read).not.toHaveBeenCalled();
  });

  it("an administrator with the centre: the tile among the figures, the card under the lifecycle, the row in the service status", async () => {
    read.mockResolvedValue(DOMAINS);
    open("open", [], true);
    await waitFor(() => expect(rows()).toHaveLength(3));
    // one of the figures, not an appendix: after what exists, before how well it does
    expect(tiles()).toEqual(["agents", "sessions", "assets", "domains", "pass", "quality"]);
    const tile = screen.getByTestId("v2-kpi-domains");
    expect(tile.querySelector(".v")!.textContent).toBe("3");
    expect(tile.querySelector(".s")!.textContent).toBe("2 个已启用 · 6 个数据源");
    // the centre's four pages, in the navigation's order and words
    expect(entries()).toEqual([["数据域", "/namespaces"], ["演练场", "/playground"], ["查询历史", "/query-history"], ["MCP 接入", "/mcp"]]);
    expect(rows().map((cells) => cells.slice(0, 3))).toEqual([
      ["零售销售分析retail-sales", "已启用", "3"],
      ["supply-chain", "已启用", "2"],
      ["财务（2025 归档）finance-2025", "已归档", "1"],
    ]);
    expect([...document.querySelectorAll('[data-testid="v2-home-data-domain"]')].map((a) => a.getAttribute("href"))).toEqual([
      "/namespaces/ns-sales", "/namespaces/ns-supply", "/namespaces/ns-old",
    ]);
    // between the lifecycle and the recent deployments
    const main = [...document.querySelector(".v2-home-main")!.children].map((card) => card.getAttribute("data-testid") ?? card.querySelector("h2")?.firstChild?.textContent);
    expect(main.slice(0, 3)).toEqual(["Agent 生命周期", "v2-home-data", "recent-agents"]);
    const row = screen.getByTestId("v2-health-data");
    expect(row.textContent).toContain("数据语义服务");
    expect(row.textContent).toContain("就绪");
    expect(row.querySelector(".dot")!.className).toContain("ok");
    expect(row.querySelector("a")!.getAttribute("href")).toBe("/namespaces");
    expect(screen.getByTestId("v2-home-health").textContent).toContain("AgentCore 控制平面与数据语义服务");
    // read once: the workbench's polls do not ask COA again
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("a business user who holds a data grant: the same card next to their one step", async () => {
    read.mockResolvedValue(DOMAINS);
    open("open", ["identity.grant"]);
    await waitFor(() => expect(rows()).toHaveLength(3));
    expect([...document.querySelectorAll('[data-testid^="v2-home-step-"]')]).toHaveLength(1);
    expect(screen.queryByTestId("recent-agents")).toBeNull();
    expect(entries()).toHaveLength(4);
    expect(tiles()).toContain("domains");
  });

  it("more domains than the card lists: the newest five, and a line that says so", async () => {
    const many = Array.from({ length: 7 }, (_, i) => ({
      id: `ns-${i}`, name: `domain-${i}`, displayName: null, status: "ACTIVE", sourceCount: 1, updatedAt: `2026-11-${20 - i}T00:00:00Z`,
    }));
    read.mockResolvedValue({ domains: many, more: true });
    open("open", [], true);
    await waitFor(() => expect(rows()).toHaveLength(5));
    expect(rows().map((cells) => cells[0])).toEqual(["domain-0", "domain-1", "domain-2", "domain-3", "domain-4"]);
    expect(screen.getByTestId("v2-home-data-more").textContent).toContain("共 7 个数据域，这里是最近更新的 5 个。");
    // a further page at COA: the figure is a lower bound and says so
    expect(screen.getByTestId("v2-kpi-domains").querySelector(".v")!.textContent).toBe("7+");
  });

  it("the centre, but no data domain yet: an empty state, not an error", async () => {
    read.mockResolvedValue({ domains: [], more: false });
    open("open", [], true);
    await waitFor(() => expect(screen.getByTestId("v2-home-data").textContent).toContain("还没有可用的数据域。"));
    expect(screen.getByTestId("v2-kpi-domains").querySelector(".v")!.textContent).toBe("0");
    expect(screen.queryByTestId("v2-home-data-unavailable")).toBeNull();
    expect(screen.getByTestId("v2-health-data").textContent).toContain("就绪");
  });

  it.each([
    ["timeout", undefined, "请求超时"],
    ["status", 503, "HTTP 503"],
    ["network", undefined, "连接失败"],
  ] as const)("COA does not answer (%s): the card says so and asks again on request; everything else is as it was", async (kind, status, words) => {
    read.mockRejectedValueOnce(new DataOverviewError(kind, status));
    open("open", ["identity.grant", "agents.deploy"]);
    const notice = await screen.findByTestId("v2-home-data-unavailable");
    expect(notice.textContent).toContain(`数据语义服务暂时没有应答（${words}），工作台的其他内容不受影响。`);
    expect(notice.getAttribute("role")).toBe("status"); // a notice in its card, not a page error
    // the centre's pages stay one click away, and the rest of the workbench is whole
    expect(entries()).toHaveLength(4);
    expect(screen.getByTestId("v2-kpi-agents").querySelector(".v")!.textContent).toBe("0");
    expect(screen.getByTestId("v2-kpi-sessions").querySelector(".v")!.textContent).toBe("4");
    expect(screen.getByTestId("v2-kpi-domains").querySelector(".v")!.textContent).toBe("—");
    expect(screen.getByTestId("v2-kpi-domains").querySelector(".s")!.textContent).toBe("暂时读不到");
    expect(screen.getByTestId("board")).toBeTruthy();
    expect(screen.getByTestId("recent-agents")).toBeTruthy();
    expect(document.querySelectorAll('[data-testid^="v2-home-step-"]')).toHaveLength(6);
    const row = screen.getByTestId("v2-health-data");
    expect(row.textContent).toContain("没有应答");
    expect(row.querySelector(".dot")!.className).toContain("warn");
    expect(screen.getByTestId("v2-health-gateway").textContent).toContain("就绪");
    // not asked again by itself
    expect(read).toHaveBeenCalledTimes(1);
    read.mockResolvedValue(DOMAINS);
    fireEvent.click(screen.getByTestId("v2-home-data-retry"));
    await waitFor(() => expect(rows()).toHaveLength(3));
    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId("v2-home-data-unavailable")).toBeNull();
    expect(screen.getByTestId("v2-health-data").textContent).toContain("就绪");
  });

  it("COA does not accept this sign-in: the card says to sign out and in again, not that the service did not answer", async () => {
    read.mockRejectedValueOnce(new DataOverviewError("sign_in"));
    open("open", ["identity.grant", "agents.deploy"]);
    const notice = await screen.findByTestId("v2-home-data-unavailable");
    expect(notice.textContent).toContain("数据语义服务没有接受这次登录，请退出登录后重新登录；工作台的其他内容不受影响。");
    expect(notice.textContent).not.toContain("没有应答");
    expect(notice.textContent).not.toContain("HTTP");
    const row = screen.getByTestId("v2-health-data");
    expect(row.textContent).toContain("请重新登录");
    expect(row.textContent).not.toContain("没有应答");
    expect(row.querySelector(".dot")!.className).toContain("warn");
    // the rest of the workbench is whole, and the person may still ask again
    expect(entries()).toHaveLength(4);
    expect(screen.getByTestId("v2-kpi-domains").querySelector(".s")!.textContent).toBe("暂时读不到");
    expect(screen.getByTestId("v2-home-data-retry")).toBeTruthy();
  });

  it("a grant made meanwhile (the shell hears `open` later): the part appears without a reload", async () => {
    read.mockResolvedValue(DOMAINS);
    const view = open("none", [], true);
    await screen.findByTestId("v2-health-gateway");
    expect(read).not.toHaveBeenCalled();
    view.rerender(
      <AuthContext.Provider
        value={{
          authRequired: true, username: "someone", userId: "u-1", role: "admin", email: null,
          accountExpiresAt: null, isAdmin: true, can: () => true, logout: async () => undefined,
        }}
      >
        <DataEntitlementContext.Provider value="open">
          <MemoryRouter initialEntries={["/v2"]}>
            <V2Home />
          </MemoryRouter>
        </DataEntitlementContext.Provider>
      </AuthContext.Provider>,
    );
    await waitFor(() => expect(screen.getByTestId("v2-home-data")).toBeTruthy());
  });
});

describe("the conversations tile", () => {
  it("says a member's figure counts their own conversations", async () => {
    vi.spyOn(api, "getOverview").mockResolvedValue({
      active_sessions: 2, sessions_scope: "own", eval_runs: 0, eval_pass_rate: null, registry_assets: null,
      services: { gateway: true, memory: true, registry: true, evaluation: false, observability: true },
      service_detail: {},
    } as never);
    open(undefined);
    await waitFor(() => expect(screen.getByTestId("v2-kpi-sessions").textContent).toContain("2"));
    expect(screen.getByTestId("v2-kpi-sessions").textContent).toContain("你自己的对话 · 近 24 小时");
  });
});
