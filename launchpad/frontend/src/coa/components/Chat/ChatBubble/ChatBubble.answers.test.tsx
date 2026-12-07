// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ChatBubble, type ChatBubbleProps } from "./ChatBubble";

// What a person reads as the answer: a table answer says what it found, in the
// reader's language; after a reload it is not an empty bubble; a refused
// request to change data is not answered with somebody else's rows; a bold
// phrase does not show its asterisks.

function renderBubble(
  locale: "en" | "zh-CN",
  props: Partial<ChatBubbleProps>,
) {
  window.localStorage.setItem("console.language", locale);
  return render(
    <LocaleProvider>
      <ChatBubble
        role="assistant"
        state="success"
        content=""
        timestamp={new Date("2026-01-01T12:00:00Z")}
        {...props}
      />
    </LocaleProvider>,
  );
}

const answer = (extra: Partial<NonNullable<ChatBubbleProps["response"]>>) => ({
  tier: 2,
  confidence: 0.9,
  ...extra,
});

afterEach(() => {
  window.localStorage.clear();
  document.documentElement.lang = "";
});

describe("a table answer says what it found", () => {
  it("one value: the conclusion in a sentence, in Chinese", async () => {
    renderBubble("zh-CN", {
      response: answer({ resultRows: [{ sum_amount: "14746.50" }] }),
    });
    expect(
      await screen.findByText("结果：Sum Amount 为 14746.50。"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/row\(s\) returned/)).toBeNull();
  });

  it("several rows: how many, and where they are", async () => {
    renderBubble("zh-CN", {
      response: answer({
        resultRows: [
          { region: "east", total: 9 },
          { region: "west", total: 4 },
        ],
      }),
    });
    expect(
      await screen.findByText("查到 2 行结果，见下表。"),
    ).toBeInTheDocument();
  });

  it("one row of several values is a row, not a conclusion", async () => {
    renderBubble("zh-CN", {
      response: answer({ resultRows: [{ region: "east", total: 9 }] }),
    });
    expect(
      await screen.findByText("查到 1 行结果，见下表。"),
    ).toBeInTheDocument();
  });

  it("no row at all is said, not left blank", async () => {
    renderBubble("zh-CN", { response: answer({ resultRows: [] }) });
    expect(
      await screen.findByText("查询没有返回任何行。"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Response received")).toBeNull();
  });

  it("reads the same in English", async () => {
    renderBubble("en", {
      response: answer({ resultRows: [{ sum_amount: "14746.50" }] }),
    });
    expect(
      await screen.findByText("Result: Sum Amount is 14746.50."),
    ).toBeInTheDocument();
  });

  it("an answer in words is shown as it is", async () => {
    renderBubble("zh-CN", {
      content: "东区退货率 4.2%。",
      response: answer({
        synthesizedAnswer: "东区退货率 4.2%。",
        resultRows: [{ region: "east" }],
      }),
    });
    expect(await screen.findByText("东区退货率 4.2%。")).toBeInTheDocument();
    expect(screen.queryByText(/查到 1 行结果/)).toBeNull();
  });
});

describe("a restored table answer", () => {
  it("says how many rows it was and that the rows are not kept", async () => {
    renderBubble("zh-CN", { response: answer({ restoredRowCount: 3 }) });
    expect(
      await screen.findByText(
        "这条回答是 3 行查询结果。对话记录里不保存结果数据，重新提问可以再查一次。",
      ),
    ).toBeInTheDocument();
  });

  it("says so too when the record is older than the row count", async () => {
    renderBubble("zh-CN", { response: answer({ restored: true }) });
    expect(
      await screen.findByText(
        "这条回答是一张查询结果表。对话记录里不保存结果数据，重新提问可以再查一次。",
      ),
    ).toBeInTheDocument();
  });

  it("offers the stored record where the live trace is gone", async () => {
    const onOpenRecord = vi.fn();
    renderBubble("zh-CN", {
      response: answer({ restoredRowCount: 3 }),
      onOpenRecord,
    });
    await userEvent.click(
      await screen.findByRole("button", { name: "查看这次查询的记录" }),
    );
    expect(onOpenRecord).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "显示查询轨迹" })).toBeNull();
  });

  it("keeps the live trace button while there is a trace", async () => {
    renderBubble("zh-CN", {
      response: answer({ resultRows: [{ a: 1 }] }),
      onRationaleClick: vi.fn(),
      onOpenRecord: vi.fn(),
    });
    expect(
      await screen.findByRole("button", { name: "显示查询轨迹" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "查看这次查询的记录" })).toBeNull();
  });
});

describe("a request to change data", () => {
  const SERVER =
    "This request would change data. The data service only reads data, so nothing was run and no data was changed.";

  it("is refused in so many words, in Chinese, without a retry", async () => {
    renderBubble("zh-CN", {
      state: "error",
      content: SERVER,
      errorMessage: SERVER,
      errorDetails: { error: "ReadOnlyError", statusCode: 403 },
      onRetry: vi.fn(),
    });
    expect(
      await screen.findByText(
        "这个请求做不了：它要修改数据，而数据语义中心只读取数据。没有执行任何语句，数据没有变化。",
      ),
    ).toBeInTheDocument();
    // The server's English sentence says the same and is not repeated under it.
    expect(screen.queryByText(SERVER)).toBeNull();
    expect(screen.queryByRole("button", { name: "重试" })).toBeNull();
  });

  it("keeps the server's sentence in English", async () => {
    renderBubble("en", {
      state: "error",
      content: SERVER,
      errorMessage: SERVER,
      errorDetails: { error: "ReadOnlyError", statusCode: 403 },
    });
    expect(await screen.findByText(SERVER)).toBeInTheDocument();
  });

  it("says what an access denial means and what to do next", async () => {
    renderBubble("zh-CN", {
      state: "error",
      content: "Access denied",
      errorMessage: "Access denied",
      errorDetails: { error: "AccessDenied", statusCode: 403 },
    });
    expect(await screen.findByText("访问被拒绝")).toBeInTheDocument();
    expect(
      screen.getByText(
        "这个请求被访问规则拦下了：它要读的表、列或指标不在你的授权范围内，或者你没有查询这个数据域的权限。需要的话，请联系数据域的所有者。",
      ),
    ).toBeInTheDocument();
  });
});

describe("bold next to Chinese punctuation", () => {
  it("is drawn bold, without its asterisks", async () => {
    const { container } = renderBubble("zh-CN", {
      content: "超过 **1 天（24 小时）**未完成收货核对的，由仓库主管处理。",
      response: answer({
        synthesizedAnswer:
          "超过 **1 天（24 小时）**未完成收货核对的，由仓库主管处理。",
      }),
    });
    await screen.findByText(/未完成收货核对的/);
    const strong = container.querySelector("strong");
    expect(strong?.textContent).toBe("1 天（24 小时）");
    expect(container.textContent).not.toContain("**");
  });

  it("leaves escaped asterisks and code alone", async () => {
    const { container } = renderBubble("zh-CN", {
      response: answer({
        synthesizedAnswer:
          "写成 \\*\\*原样\\*\\* 的不加粗，`**代码**` 也不加粗。",
      }),
    });
    await screen.findByText(/的不加粗/);
    expect(container.querySelector("strong")).toBeNull();
    expect(container.textContent).toContain("**原样**");
    expect(container.querySelector("code")?.textContent).toBe("**代码**");
  });
});
