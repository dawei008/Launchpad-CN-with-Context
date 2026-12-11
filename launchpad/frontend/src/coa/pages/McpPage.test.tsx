// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { McpPage } from "./McpPage";

// McpPage reads the active namespace via useCurrentNamespace (router + data
// hooks under the hood). Mock it so the page can render without a full
// NamespaceProvider/router tree.
const POPULATED_NS = {
  current: { namespaceId: "ns-123", name: "Sales" },
  namespaceId: "ns-123",
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
};
const EMPTY_NS = {
  current: undefined,
  namespaceId: "",
  namespaces: [],
  setNamespace: vi.fn(),
  isLoading: false,
};
let mockNamespace: typeof POPULATED_NS | typeof EMPTY_NS = POPULATED_NS;
vi.mock("@components", async (orig) => {
  const actual = await orig<typeof import("@components")>();
  return { ...actual, useCurrentNamespace: () => mockNamespace };
});

const arn =
  "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/coa-mcp-abc123";

// BundleChecksum fetches the .sha256 sidecar on mount. Stub fetch so it
// resolves a known digest (and restore it after) — happy-dom has no network.
const SHA_FIXTURE =
  "ef7e2654d33c6c7475dccdcad20b4f1dc87157af555a80291da047a28ccc8b6e";
beforeEach(() => {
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
});

const baseCtx: RuntimeContext = {
  region: "us-east-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

const origin = "https://203.0.113.10:8443";
const entryCtx: RuntimeContext = {
  region: "cn-northwest-1",
  authority: `${origin}/idp/realms/coa`,
  clientId: "coa-web",
  mcpRuntimeArn: arn,
  mcpEndpoint: `${origin}/agentcore/mcp/`,
  entryCaCertificateUrl: `${origin}/downloads/coa-entry-ca.pem`,
  oidcConfig: {
    authority: `${origin}/idp/realms/coa`,
    clientId: "coa-web",
  },
};

function renderPage(ctx: RuntimeContext | undefined) {
  return render(
    <RuntimeConfigContext.Provider value={ctx}>
      <McpPage />
    </RuntimeConfigContext.Provider>,
  );
}

describe("McpPage", () => {
  describe("when the entry names its MCP address", () => {
    const ctx = entryCtx;

    it("renders the entry's MCP address as the endpoint", () => {
      renderPage(ctx);
      expect(screen.getByText(`${origin}/agentcore/mcp/`)).toBeInTheDocument();
    });

    it("lists every MCP tool the server exposes", () => {
      renderPage(ctx);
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

    it("renders the three setup step headings", () => {
      renderPage(ctx);
      expect(
        screen.getByText("2. Add the MCP server to your client"),
      ).toBeInTheDocument();
      expect(screen.getByText("1. Before you start")).toBeInTheDocument();
      expect(screen.getByText("3. Verify it works")).toBeInTheDocument();
    });

    it("renders a per-client tab set with Amazon Quick first and open", () => {
      renderPage(ctx);
      const tabs = screen.getAllByRole("tab");
      expect(tabs.map((tab) => tab.textContent)).toEqual([
        "Amazon Quick",
        "Kiro",
        "Claude Code",
        "Claude Desktop",
        "Cursor",
      ]);
      expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    });

    it("surfaces the active namespace id in the verify step", () => {
      renderPage(ctx);
      // The switcher is hidden on narrow screens, so the id must appear here
      // (it shows in the namespace label and the copy-paste verify prompt).
      expect(screen.getAllByText(/ns-123/).length).toBeGreaterThanOrEqual(1);
    });

    it("shows a no-namespace placeholder when none exists yet", () => {
      mockNamespace = EMPTY_NS;
      try {
        renderPage(ctx);
        // No blank copy box — a helpful empty state instead.
        expect(screen.getByText(/No namespace yet/)).toBeInTheDocument();
        // The verify prompt degrades to the open-a-namespace-first guidance.
        expect(screen.getByText(/Open a namespace first/)).toBeInTheDocument();
      } finally {
        mockNamespace = POPULATED_NS;
      }
    });

    it("describes the PKCE browser-login auth (not a shared account)", () => {
      renderPage(ctx);
      // The identity source of this product is not Cognito: the page names none.
      expect(
        screen.getByText(/browser login at the identity source/),
      ).toBeInTheDocument();
      expect(document.body.textContent).not.toMatch(/Cognito/);
      expect(
        screen.getAllByText(/not a shared account/).length,
      ).toBeGreaterThanOrEqual(1);
    });

    it("asks for no AWS credentials, profile or parameter-store prefix", () => {
      renderPage(ctx);
      const text = document.body.textContent ?? "";
      for (const word of [
        "AWS_PROFILE",
        "AWS_REGION",
        "RESOURCE_PREFIX",
        "SSM",
        "sts get-caller-identity",
      ]) {
        expect(text).not.toContain(word);
      }
    });

    it("renders the troubleshooting section", () => {
      renderPage(ctx);
      expect(screen.getByText("Troubleshooting")).toBeInTheDocument();
    });

    it("offers a raw-source download bundle (no repo access needed)", () => {
      renderPage(ctx);
      const link = screen
        .getByText("Download proxy source (.zip)")
        .closest("a");
      expect(link).not.toBeNull();
      expect(link).toHaveAttribute("href", "/downloads/coa-mcp-proxy-src.zip");
      // Raw source, not a prebuilt binary — the auditability point.
      expect(screen.getByText(/TypeScript/).textContent).toMatch(/source/i);
    });

    it("tells users to build the bundle with its build script, not npx tsc", () => {
      renderPage(ctx);
      // `npx tsc` after a failed install downloads an unrelated npm package
      // named `tsc`; `npm run build` uses the bundled TypeScript or fails.
      expect(
        screen.getByText("cd coa-mcp-proxy && npm install && npm run build"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/npx tsc/)).toBeNull();
    });

    it("says what the checksum covers and how to build from a repo checkout", () => {
      renderPage(ctx);
      // The zip pins only the direct dependencies; npm install resolves the
      // rest, and the .sha256 comes from the same site as the zip.
      expect(
        screen.getByText(/not the packages those dependencies pull in/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/does not prove who published it/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "pnpm install && pnpm --dir packages/mcp-proxy run build",
        ),
      ).toBeInTheDocument();
    });

    // The verify command reads the .sha256 file, which does not download with
    // the zip: the page offers it by a link of its own.
    it("offers the checksum file the verify command reads", () => {
      renderPage(ctx);
      const link = screen.getByRole("link", {
        name: "Download checksum (.sha256)",
      });
      expect(link).toHaveAttribute(
        "href",
        "/downloads/coa-mcp-proxy-src.zip.sha256",
      );
      expect(link).toHaveAttribute("download", "coa-mcp-proxy-src.zip.sha256");
      expect(document.body.textContent).not.toContain(
        "downloads alongside the zip",
      );
      expect(
        screen.getByText(/save it into the same folder as the zip/),
      ).toBeInTheDocument();
    });

    it("names uv among the prerequisites, and what happens without it", () => {
      renderPage(ctx);
      expect(
        screen.getByText(/the proxy starts its bridge with/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/stops before the sign-in, opens no browser/),
      ).toBeInTheDocument();
    });

    it("surfaces the bundle SHA-256 so the download can be verified", async () => {
      renderPage(ctx);
      // Fetched from the .sha256 sidecar (stubbed), shown for sha256sum -c.
      expect(await screen.findByText(SHA_FIXTURE)).toBeInTheDocument();
      expect(
        screen.getByText(/SHA-256 \(verify your download\)/),
      ).toBeInTheDocument();
    });

    it("hides the checksum when the sidecar falls back to the SPA index.html", async () => {
      // A missing static file is served as index.html with HTTP 200 (not 404),
      // so ok=true must not be trusted: a non-hex body degrades to hidden
      // rather than rendering "<!DOCTYPE" as the checksum.
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => ({
          ok: true,
          text: async () =>
            '<!DOCTYPE html>\n<html lang="en"><head></head></html>',
        })),
      );
      renderPage(ctx);
      await Promise.resolve();
      expect(
        screen.queryByText(/SHA-256 \(verify your download\)/),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(/DOCTYPE/)).not.toBeInTheDocument();
    });
  });

  describe("the Amazon Quick tab", () => {
    const ctx = entryCtx;
    /** The text of the copy box whose button has this label. */
    const copied = (label: string) =>
      screen
        .getByRole("button", { name: label })
        .closest("div")
        ?.parentElement?.querySelector("pre")?.textContent ?? "";

    it("names the desktop app's local connector and where to create it", () => {
      renderPage(ctx);
      expect(
        screen.getByText(/Customize → Connectors → Create → Local connector/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/may differ in your version of Quick/),
      ).toBeInTheDocument();
    });

    it("gives the Kiro-format file with node's real path and a PATH for uvx", () => {
      renderPage(ctx);
      const file = JSON.parse(
        copied("Copy the configuration file for Amazon Quick"),
      );
      const server = file.mcpServers.coa;
      expect(server.command).toBe("/absolute/path/to/node");
      expect(server.args).toEqual([
        "/absolute/path/to/mcp-proxy/dist/index.js",
      ]);
      expect(server.env).toEqual({
        SCL_CLIENT_ID: "coa-web",
        SCL_ISSUER: `${origin}/idp/realms/coa`,
        SCL_RUNTIME_URL: `${origin}/agentcore/mcp/`,
        SCL_CA_FILE: "/absolute/path/to/coa-entry-ca.pem",
        PATH: "/opt/homebrew/bin:/usr/bin:/bin",
      });
    });

    it("gives the five environment variables for the form filled in by hand", () => {
      renderPage(ctx);
      expect(
        copied("Copy the environment variables for Amazon Quick").split("\n"),
      ).toEqual([
        "SCL_CLIENT_ID=coa-web",
        `SCL_ISSUER=${origin}/idp/realms/coa`,
        `SCL_RUNTIME_URL=${origin}/agentcore/mcp/`,
        "SCL_CA_FILE=/absolute/path/to/coa-entry-ca.pem",
        "PATH=/opt/homebrew/bin:/usr/bin:/bin",
      ]);
    });

    it("says how to find node's real path and to wait 300 seconds for the start", () => {
      renderPage(ctx);
      expect(
        screen.getByText('node -e "console.log(process.execPath)"'),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/only valid in that terminal/),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Timeout (seconds)").parentElement?.textContent,
      ).toContain("set Timeout (seconds) to 300");
    });

    it("says to run the proxy once in a terminal first, with a PyPI mirror in mainland China", () => {
      renderPage(ctx);
      const step =
        screen.getByText("UV_INDEX_URL").parentElement?.textContent ?? "";
      expect(step).toContain(
        "run the proxy once in a terminal before you open Quick",
      );
      expect(step).toContain("Authenticated.");
      expect(step).toContain("200 OK");
      expect(step).toContain("the address of the PyPI mirror you use");
      expect(
        screen.getByText(/the client session is not running/).textContent,
      ).toContain("Close the connector and open it again.");
    });

    it("gives an opening message that carries the namespace id", () => {
      renderPage(ctx);
      expect(copied("Copy the opening message for Amazon Quick")).toBe(
        "Use the coa connector to answer data questions. The namespace id is ns-123. Pass this id to its tools, not the name. Start by listing the metrics you can see.",
      );
    });

    it("leaves a place for the id when no namespace is open", () => {
      mockNamespace = EMPTY_NS;
      try {
        renderPage(ctx);
        expect(copied("Copy the opening message for Amazon Quick")).toContain(
          "The namespace id is <namespace id>.",
        );
      } finally {
        mockNamespace = POPULATED_NS;
      }
    });

    it("says cloud connectors cannot connect, not that Quick cannot", () => {
      renderPage(ctx);
      const note = screen.getByText(/cannot connect to this environment/);
      expect(note.textContent).toContain(
        "Amazon Quick connects through a local connector of its desktop app.",
      );
      expect(note.textContent).toContain("such as Quick's cloud connectors");
    });

    it("leaves PATH out of the other clients' configuration", () => {
      renderPage(ctx);
      fireEvent.click(screen.getByRole("tab", { name: "Kiro" }));
      const kiro = JSON.parse(copied("Copy Kiro MCP configuration"));
      expect(kiro.mcpServers.coa.command).toBe("node");
      expect(kiro.mcpServers.coa.env).not.toHaveProperty("PATH");
    });
  });

  describe("when runtime-config.json names no MCP address of the entry", () => {
    it("shows the not-configured guidance instead of a broken endpoint", () => {
      renderPage(baseCtx);
      expect(
        screen.getByText(/MCP endpoint not configured/i),
      ).toBeInTheDocument();
    });

    it("does not build an AgentCore address from the runtime ARN", () => {
      // The MCP runtime takes only calls the entry signs, so an address built from the ARN is refused.
      renderPage({ ...baseCtx, mcpRuntimeArn: arn });
      expect(
        screen.getByText(/MCP endpoint not configured/i),
      ).toBeInTheDocument();
      expect(document.body.textContent).not.toContain("bedrock-agentcore.");
    });
  });

  describe("the proxy's configuration", () => {
    const ctx = entryCtx;

    it("shows the entry's MCP URL, not an AgentCore host", () => {
      renderPage(ctx);
      expect(
        screen.getAllByText(`${origin}/agentcore/mcp/`, { exact: false })
          .length,
      ).toBeGreaterThanOrEqual(1);
      expect(document.body.textContent).not.toContain("bedrock-agentcore.");
    });

    it("configures the proxy with addresses and a CA file instead of AWS settings", () => {
      renderPage(ctx);
      const text = document.body.textContent ?? "";
      expect(text).toContain('"SCL_CLIENT_ID": "coa-web"');
      expect(text).toContain(`"SCL_ISSUER": "${origin}/idp/realms/coa"`);
      expect(text).toContain(`"SCL_RUNTIME_URL": "${origin}/agentcore/mcp/"`);
      expect(text).toContain(
        '"SCL_CA_FILE": "/absolute/path/to/coa-entry-ca.pem"',
      );
      expect(text).not.toContain("AWS_REGION");
      expect(text).not.toContain("RESOURCE_PREFIX");
    });

    it("offers the CA certificate for download and asks the user to check its fingerprint", () => {
      renderPage(ctx);
      const link = screen
        .getByText("Download CA certificate (.pem)")
        .closest("a");
      expect(link).toHaveAttribute(
        "href",
        `${origin}/downloads/coa-entry-ca.pem`,
      );
      expect(document.body.textContent).toContain("-fingerprint");
      expect(document.body.textContent).toContain(
        "never disables certificate verification",
      );
      expect(document.body.textContent).not.toContain(
        "AWS credentials for this account",
      );
    });

    it("omits the CA file where the entry has a publicly trusted certificate", () => {
      renderPage({ ...ctx, entryCaCertificateUrl: undefined });
      expect(document.body.textContent).not.toContain("SCL_CA_FILE");
      expect(
        screen.queryByText("Download CA certificate (.pem)"),
      ).not.toBeInTheDocument();
    });
  });
});
