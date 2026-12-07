// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { LocaleProvider } from "../../i18n/LocaleProvider";
import { ChatBubble } from "./ChatBubble";
import { RationalePanel } from "./RationalePanel";
import type { ChatMessage } from "@app-types";

function renderChinese(ui: React.ReactNode) {
  return render(
    <LocaleProvider>
      <MemoryRouter>{ui}</MemoryRouter>
    </LocaleProvider>,
  );
}

describe("chat application copy in Chinese", () => {
  beforeEach(() => {
    window.localStorage.setItem("console.language", "zh-CN");
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("localizes chat progress and retry controls", async () => {
    const { rerender } = renderChinese(
      <ChatBubble
        role="assistant"
        state="loading"
        content=""
        timestamp={new Date("2026-01-01T00:00:00Z")}
        liveTraceSteps={[
          {
            step: "t1.metric_match",
            status: "success",
            durationMs: 1,
          },
        ]}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByText("正在解析查询 · 正在搜索指标目录"),
      ).toBeInTheDocument();
    });

    rerender(
      <LocaleProvider>
        <MemoryRouter>
          <ChatBubble
            role="assistant"
            state="error"
            content="失败"
            timestamp={new Date("2026-01-01T00:00:00Z")}
            onRetry={() => {}}
          />
        </MemoryRouter>
      </LocaleProvider>,
    );
    expect(screen.getByText("重试")).toBeInTheDocument();
  });

  it("localizes rationale metadata, step names, and fallback details", async () => {
    const message: ChatMessage = {
      id: "msg-zh",
      role: "assistant",
      content: "回答",
      timestamp: new Date("2026-01-01T00:00:00Z"),
      response: {
        requestId: "req-zh",
        result: {
          tier: 1,
          confidence: { score: 0.9, rationale: "置信度高" },
          trace: [
            {
              step: "t1.metric_match",
              status: "success",
              durationMs: 10,
            },
          ],
          partial: false,
        },
      },
    };

    renderChinese(<RationalePanel message={message} />);

    await waitFor(() => {
      expect(screen.getByText("解析")).toBeInTheDocument();
      expect(screen.getAllByText("第 1 层（指标匹配）").length).toBe(2);
      expect(screen.getByText("匹配指标")).toBeInTheDocument();
      expect(screen.getByText(/已检查指标目录。/)).toBeInTheDocument();
    });
  });
});
