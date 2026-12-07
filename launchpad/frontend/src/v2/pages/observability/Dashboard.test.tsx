// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { ObsDashboard } from "../../../lib/api";
import zh from "../../../locales/zh-CN/common.json";
import { Dashboard } from "./Dashboard";

/**
 * The dashboard does not count the whole account while the lists hold the member's own
 * sessions, 「错误率 0.0%」 does not stand unexplained beside a tool with a 69.4% success
 * rate, and a new time range does not leave the old figures on screen while it loads.
 * The server computes the dashboard from the rows
 * of the caller's lists and says whose they are (`scope`); the page prints that, what each
 * figure counts, and shows that it is loading.
 */
const board = (over: Partial<ObsDashboard> = {}): ObsDashboard => ({
  range: "24h",
  tiles: {
    traces: { total: 3, ok: 2, error: 1 },
    sessions: { total: 1, agents: 1 },
    error_rate: 0.3333,
    latency: { p50_ms: 4000, p95_ms: 6000 },
    tokens: { input: 300, output: 30, cache_read: 0, cache_write: 0, total: 330 },
  },
  series: [{ bucket: "2026-12-03T23:00:00+08:00", traces: 3, errors: 1, p50_ms: 4000, p95_ms: 6000 }],
  tokens_by_model: [{ model: "gw.model-a", input: 300, output: 30, cache_read: 0, cache_write: 0, total: 330 }],
  top_tools: [{ tool: "kb_search", calls: 4, errors: 1, success_rate: 75 }],
  scope: { viewer: "member", trace_limit: 500, session_limit: 500, truncated: false, system_traces: 2 },
  cache: { hit: false, age_seconds: 0 },
  ...over,
});

let answer: (range: string) => Promise<ObsDashboard>;
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api, obsDashboard: (range: string) => answer(range) } };
});

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "zh-CN", resources: { "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

const noop = () => undefined;

describe("运行监控 仪表盘", () => {
  it("a member reads that the figures are their own telemetry, the same rows as the lists", async () => {
    answer = async () => board();
    render(<Dashboard range="24h" force={0} onCacheHint={noop} />);
    const scope = await screen.findByTestId("v2-obs-scope");
    expect(scope.getAttribute("data-viewer")).toBe("member");
    expect(scope.textContent).toContain("当前范围");
    expect(scope.textContent).toContain("你有权查看");
    expect(scope.textContent).toContain("你创建的、还没有删除的 Agent 上没有登记到任何人名下的调用");
    expect(scope.textContent).toContain("其他成员的对话、别人创建的 Agent 上的这类调用、已删除的 Agent 上的这类调用不计入");
    expect(scope.textContent).toContain("同一批数据");
    expect(scope.textContent).toContain("2 条"); // the health checks left out
    // the windows' sizes are stated, always: a member is not told when OTHER people's
    // calls fill them
    expect(scope.textContent).toContain("两个列表各取这个时间范围内最近的 500 条链路、500 个会话");
  });

  it("an administrator reads that it is this environment's telemetry, not the account's", async () => {
    answer = async () => board({ scope: { viewer: "admin", trace_limit: 500, session_limit: 500, truncated: false, system_traces: 0 } });
    render(<Dashboard range="24h" force={0} onCacheHint={noop} />);
    const scope = await screen.findByTestId("v2-obs-scope");
    expect(scope.getAttribute("data-viewer")).toBe("admin");
    expect(scope.textContent).toContain("管理员");
    expect(scope.textContent).toContain("这套环境的 Agent 上的全部调用，已删除的 Agent 也在内");
    expect(scope.textContent).toContain("别的环境的运行时不计入");
    expect(scope.textContent).not.toContain("本账户");
    expect(scope.textContent).not.toContain("两个列表各取");
    expect(scope.textContent).not.toContain("其他成员的对话");
  });

  it("says when the lists' window cut the range short", async () => {
    answer = async () => board({ scope: { viewer: "member", trace_limit: 500, session_limit: 500, truncated: true, system_traces: 0 } });
    render(<Dashboard range="7d" force={0} onCacheHint={noop} />);
    const note = await screen.findByTestId("v2-obs-truncated");
    expect(note.textContent).toContain("500");
    expect(note.textContent).toContain("最近");
  });

  it("prints what each figure counts: a failed step makes a trace an error; tool success is by call", async () => {
    answer = async () => board();
    render(<Dashboard range="24h" force={0} onCacheHint={noop} />);
    const defs = await screen.findByTestId("v2-obs-definitions");
    expect(defs.textContent).toContain("错误率");
    expect(defs.textContent).toContain("任一步骤报错");
    expect(defs.textContent).toContain("工具成功率");
    expect(defs.textContent).toContain("按调用次数");
    expect(defs.textContent).toContain("延迟");
    expect(defs.textContent).toContain("Token");
    // the tile says the same thing in its own line
    expect(screen.getByTestId("v2-obs-kpi-error-rate").textContent).toContain("3 条链路中 1 条含报错步骤");
  });

  it("a new time range shows that it is loading, and marks the old figures as not this range's", async () => {
    let release: (value: ObsDashboard) => void = noop;
    answer = async () => board();
    const view = render(<Dashboard range="24h" force={0} onCacheHint={noop} />);
    await screen.findByTestId("v2-obs-scope");
    expect(screen.queryByTestId("v2-obs-loading")).toBeNull();
    answer = () => new Promise<ObsDashboard>((resolve) => { release = resolve; });
    view.rerender(<Dashboard range="1h" force={0} onCacheHint={noop} />);
    const loading = await screen.findByTestId("v2-obs-loading");
    expect(loading.getAttribute("role")).toBe("status");
    expect(loading.textContent).toContain("正在加载");
    expect(loading.textContent).toContain("近 1 小时");
    expect(screen.getByTestId("v2-obs-body").getAttribute("aria-busy")).toBe("true");
    await act(async () => release(board({ range: "1h" })));
    await waitFor(() => expect(screen.queryByTestId("v2-obs-loading")).toBeNull());
    expect(screen.getByTestId("v2-obs-body").getAttribute("aria-busy")).toBe("false");
  });
});
