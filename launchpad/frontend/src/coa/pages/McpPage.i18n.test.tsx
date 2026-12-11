// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The MCP Server page in the Chinese console (the default): its headings,
// sentences and button labels are Chinese, while commands, file names and
// configuration stay exactly as they are typed.

import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { McpPage } from "./McpPage";

const POPULATED_NS = {
  current: { namespaceId: "ns-123", name: "Sales" },
  namespaceId: "ns-123",
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
};
const EMPTY_NS = { ...POPULATED_NS, current: undefined, namespaceId: "" };
let mockNamespace: typeof POPULATED_NS | typeof EMPTY_NS = POPULATED_NS;
vi.mock("@components", async (orig) => {
  const actual = await orig<typeof import("@components")>();
  return { ...actual, useCurrentNamespace: () => mockNamespace };
});

const SHA_FIXTURE =
  "ef7e2654d33c6c7475dccdcad20b4f1dc87157af555a80291da047a28ccc8b6e";

const origin = "https://entry.example.com:8443";
const entryCtx: RuntimeContext = {
  region: "cn-northwest-1",
  authority: `${origin}/idp/realms/coa`,
  clientId: "coa-web",
  mcpEndpoint: `${origin}/agentcore/mcp/`,
  entryCaCertificateUrl: `${origin}/downloads/coa-entry-ca.pem`,
  oidcConfig: { authority: `${origin}/idp/realms/coa`, clientId: "coa-web" },
};

function renderPage(ctx: RuntimeContext | undefined) {
  return render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={ctx}>
        <McpPage />
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
}

/** Sentences of the English page; none may be left when the console is Chinese. */
const ENGLISH_COPY = [
  "Before you start",
  "Add the MCP server to your client",
  "Verify it works",
  "Troubleshooting",
  "Connection details",
  "Available tools",
  "Download proxy source",
  "The proxy",
  "the proxy",
  "Then ask your agent",
  "Active namespace",
  "List governed metric definitions",
  "Add to",
  "Endpoint",
];

describe("McpPage in the Chinese console", () => {
  beforeEach(() => {
    // No stored preference: the default language.
    window.localStorage.clear();
    mockNamespace = POPULATED_NS;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true,
        text: async () => `${SHA_FIXTURE}  coa-mcp-proxy-src.zip\n`,
      })),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    document.documentElement.lang = "";
  });

  it("shows the page title, the step headings and the section headings in Chinese", () => {
    renderPage(entryCtx);
    expect(
      screen.getByRole("heading", { level: 1, name: "MCP 服务器" }),
    ).toBeInTheDocument();
    for (const heading of [
      "1. 开始之前",
      "2. 将 MCP 服务器添加到你的客户端",
      "3. 验证是否可用",
      "故障排查",
      "连接详情",
      "可用工具（6）",
    ]) {
      expect(screen.getByText(heading)).toBeInTheDocument();
    }
  });

  it("leaves none of the page's English sentences on screen", async () => {
    renderPage(entryCtx);
    await screen.findByText(SHA_FIXTURE);
    const text = document.body.textContent ?? "";
    for (const english of ENGLISH_COPY) {
      expect(text, english).not.toContain(english);
    }
  });

  it("keeps commands, file names and the proxy configuration as typed", () => {
    renderPage(entryCtx);
    const text = document.body.textContent ?? "";
    expect(text).toContain("cd coa-mcp-proxy && npm install && npm run build");
    expect(text).toContain("sha256sum -c coa-mcp-proxy-src.zip.sha256");
    expect(text).toContain(
      "openssl x509 -in coa-entry-ca.pem -noout -fingerprint -sha256",
    );
    expect(text).toContain('"SCL_CLIENT_ID": "coa-web"');
    expect(text).toContain(`"SCL_RUNTIME_URL": "${origin}/agentcore/mcp/"`);
    for (const tool of [
      "list_metrics",
      "describe_schema",
      "query",
      "translate_sparql",
      "rag_retrieval",
      "graph_traversal",
    ]) {
      expect(screen.getAllByText(tool).length).toBeGreaterThanOrEqual(1);
    }
  });

  it("places inline code where the Chinese sentence needs it", () => {
    renderPage(entryCtx);
    fireEvent.click(screen.getByRole("tab", { name: "Kiro" }));
    const file = screen.getByText(".kiro/settings/mcp.json");
    expect(file.parentElement?.textContent).toBe(
      "添加到 .kiro/settings/mcp.json。",
    );
    const variable = screen.getAllByText("SCL_CA_FILE")[0];
    expect(variable.parentElement?.textContent).toBe(
      "本站点使用自有证书颁发机构签发的证书。请保存 CA 证书，并在下方配置中让 SCL_CA_FILE 指向它：",
    );
  });

  it("describes the tools and labels the download buttons in Chinese", () => {
    renderPage(entryCtx);
    expect(
      screen.getByText("列出数据域中受治理的指标定义。"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("下载代理程序源码（.zip）").closest("a"),
    ).toHaveAttribute("href", "/downloads/coa-mcp-proxy-src.zip");
    expect(
      screen.getByText("下载 CA 证书（.pem）").closest("a"),
    ).toHaveAttribute("href", `${origin}/downloads/coa-entry-ca.pem`);
    fireEvent.click(screen.getByRole("tab", { name: "Kiro" }));
    expect(
      screen.getByRole("button", { name: "复制 Kiro MCP 配置" }),
    ).toBeInTheDocument();
  });

  it("writes the Amazon Quick steps in Chinese and keeps Quick's own field names", () => {
    renderPage(entryCtx);
    expect(
      screen.getByText(
        /在桌面版里打开 Customize → Connectors → Create → Local connector/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Timeout (seconds)").parentElement?.textContent,
    ).toBe(
      "两种填法都把 Timeout (seconds) 设成 300。第一次启动要等你在浏览器里登录，默认的 30 秒不够。",
    );
    expect(
      screen.getByText(
        "请用 coa 连接器回答数据问题。数据域 ID 是 ns-123。调用工具时传这个 ID，不要传名字。先列出你能看到的指标。",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "复制给 Amazon Quick 的配置文件" }),
    ).toBeInTheDocument();
  });

  it("writes the verification prompt in Chinese with the data domain id", () => {
    renderPage(entryCtx);
    expect(
      screen.getByText("使用数据域 ns-123，列出你能看到的指标。"),
    ).toBeInTheDocument();
    expect(screen.getByText("Sales (ns-123)")).toBeInTheDocument();
  });

  it("says so in Chinese when there is no data domain yet", () => {
    mockNamespace = EMPTY_NS;
    renderPage(entryCtx);
    expect(screen.getByText(/还没有数据域/)).toBeInTheDocument();
    expect(screen.getByText(/请先打开一个数据域/)).toBeInTheDocument();
  });

  it("shows the checksum label and the not-configured guidance in Chinese", async () => {
    const { unmount } = renderPage(entryCtx);
    expect(await screen.findByText(SHA_FIXTURE)).toBeInTheDocument();
    expect(screen.getByText("SHA-256（用于验证下载内容）")).toBeInTheDocument();
    expect(screen.getByText(/不能证明发布者是谁/)).toBeInTheDocument();
    unmount();

    renderPage({ ...entryCtx, mcpEndpoint: undefined });
    expect(screen.getByText(/未配置 MCP 端点/)).toBeInTheDocument();
  });
});
