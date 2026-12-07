// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { vi, describe, it, expect, afterEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import type { ChatMessage } from "../../../app-types/playground";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import React from "react";
import { Playground } from "../../../pages/Playground";

vi.mock("../../../components/RuntimeContext", () => ({
  RuntimeConfigContext: React.createContext({
    region: "us-east-1",
    serveRuntimeArn:
      "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
    oidcConfig: { authority: "https://mock", clientId: "c" },
  }),
}));

vi.mock("../../../components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({
    namespaceId: "ns-1",
    current: { namespaceId: "ns-1", name: "test", displayName: "Test" },
    namespaces: [],
    setNamespace: vi.fn(),
    isLoading: false,
  }),
}));

// what the conversation holds; a test sets it before rendering
let messages: ChatMessage[] = [];
afterEach(() => {
  messages = [];
});

vi.mock("../../../api-hooks/use-playground-chat-sse", () => ({
  usePlaygroundChatSSE: () => ({
    state: { messages },
    sessionId: null,
    isRestoring: false,
    isStreaming: false,
    sendQuery: vi.fn(),
    newChat: vi.fn(),
    retryQuery: vi.fn(),
    hasMoreHistory: false,
    isLoadingOlderHistory: false,
    requestOlderHistory: vi.fn(),
  }),
}));

// The page asks for its starter questions (the published file, else the
// namespace's metrics): none here, and no request.
vi.mock("../../../api-hooks/use-playground-starters", () => ({
  usePlaygroundStarters: () => [],
}));

vi.mock("../../../components/SplitPanelProvider", () => ({
  useSplitPanel: () => ({
    state: { content: null, isOpen: false, header: "" },
    openPanel: vi.fn(),
    closePanel: vi.fn(),
  }),
}));

vi.mock("../../../components/ToolsPanelProvider", () => ({
  useToolsPanel: () => ({
    state: { drawers: [], activeDrawerId: null },
    registerDrawer: vi.fn(),
    unregisterDrawer: vi.fn(),
    openDrawer: vi.fn(),
    closeDrawer: vi.fn(),
  }),
}));

function renderPlayground() {
  return render(
    <MemoryRouter initialEntries={["/playground"]}>
      <Routes>
        <Route path="/playground" element={<Playground />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Playground", () => {
  it("renders the playground header", () => {
    renderPlayground();
    expect(screen.getByText("Playground")).toBeInTheDocument();
  });

  it("renders the chat container with empty state", () => {
    renderPlayground();
    expect(
      screen.getByText("Ask a question against the governed surface..."),
    ).toBeInTheDocument();
  });
});

/**
 * A follow-up is answered as a question restated to stand on its own. The
 * answer says so in one quiet line — only when serve sent what it read the
 * question as (`result.metadata.interpretedQuery`) and that differs from what
 * the person typed.
 */
describe("Playground — what a follow-up was read as", () => {
  const at = new Date("2026-12-02T09:00:00+08:00");
  const turn = (asked: string, metadata?: Record<string, unknown>): ChatMessage[] => [
    { id: "q-1", role: "user", content: asked, timestamp: at },
    {
      id: "a-1",
      role: "assistant",
      content: "East region: 1,284.6",
      timestamp: at,
      replyToId: "q-1",
      response: {
        requestId: "r-1",
        result: {
          tier: 1,
          confidence: { score: 0.9, rationale: "" },
          synthesizedAnswer: "East region: 1,284.6",
          trace: [],
          partial: false,
          ...(metadata ? { metadata } : {}),
        },
      },
    },
  ];
  const READ = "What were the sales of the East region in November 2026?";

  it("shows the line when the follow-up was restated", () => {
    messages = turn("and the East region?", { interpretedQuery: READ });
    renderPlayground();
    expect(screen.getByTestId("chat-interpreted-query")).toHaveTextContent(`Read as: ${READ}`);
  });

  it.each([
    ["the answer carries no such value", undefined],
    ["the value is empty", { interpretedQuery: "" }],
    ["the value is not text", { interpretedQuery: { text: READ } }],
    ["it only repeats what was asked", { interpretedQuery: " and the  East region? " }],
  ])("shows nothing when %s", (_why, metadata) => {
    messages = turn("and the East region?", metadata);
    renderPlayground();
    expect(screen.getByText("East region: 1,284.6")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-interpreted-query")).toBeNull();
  });
});

/**
 * A fixed 120 px reserved for everything around the page is wrong inside the console's
 * shell, where that is 234 px: the question box would lie below the window, and asking
 * would scroll the title and the line under it half under the top bars. The page
 * ends where the window ends, whatever stands around it (`utils/viewport-fill`). The numbers
 * are the ones measured in a real browser on the built console: the block starts 194 px
 * down the page and the layout keeps 40 px under it.
 */
describe("Playground — the page ends where the window ends", () => {
  const original = Element.prototype.getBoundingClientRect;
  const innerHeight = window.innerHeight;

  function shell(windowHeight: number, scrolled = 0) {
    Object.defineProperty(window, "innerHeight", { value: windowHeight, configurable: true });
    Object.defineProperty(window, "scrollY", { value: scrolled, configurable: true });
    Element.prototype.getBoundingClientRect = function () {
      const top = (this as HTMLElement).dataset?.testid === "playground-page" ? 194 - scrolled : 0;
      return { top, bottom: top, left: 0, right: 0, width: 0, height: 0, x: 0, y: top, toJSON: () => ({}) } as DOMRect;
    };
    return render(
      <div style={{ paddingBottom: "0px" }}>
        <div style={{ marginBottom: "40px" }}>
          <MemoryRouter initialEntries={["/playground"]}>
            <Routes>
              <Route path="/playground" element={<Playground />} />
            </Routes>
          </MemoryRouter>
        </div>
      </div>,
    );
  }

  afterEach(() => {
    Element.prototype.getBoundingClientRect = original;
    Object.defineProperty(window, "innerHeight", { value: innerHeight, configurable: true });
    Object.defineProperty(window, "scrollY", { value: 0, configurable: true });
  });

  it("is as high as what is left of the window under it, not the window less a fixed 120 px", () => {
    shell(900);
    const page = screen.getByTestId("playground-page");
    expect(page.style.height).toBe("666px"); // 900 − 194 − 40; a fixed 120 px would give 780
    expect(page.style.overflow).toBe("hidden");
    // title, the line under it and the question box are all inside that block
    expect(page.contains(screen.getByText("Playground"))).toBe(true);
    expect(page.contains(screen.getByText("For testing and trying out questions on your data only. For real use, go through an Agent."))).toBe(true);
    expect(page.contains(screen.getByPlaceholderText("Ask a question against the governed surface..."))).toBe(true);
  });

  it("follows the window when it is resized", () => {
    shell(900);
    Object.defineProperty(window, "innerHeight", { value: 700, configurable: true });
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByTestId("playground-page").style.height).toBe("466px");
  });

  it("measures the same wherever the page is scrolled to", () => {
    shell(900, 54);
    expect(screen.getByTestId("playground-page").style.height).toBe("666px");
  });

  it("keeps a least height in a window too low for it", () => {
    shell(480);
    expect(screen.getByTestId("playground-page").style.height).toBe("360px");
  });
});
