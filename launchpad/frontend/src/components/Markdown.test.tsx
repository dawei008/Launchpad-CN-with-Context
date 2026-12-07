// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { Markdown } from "./Markdown";

afterEach(cleanup);

/** What an answer shows: its text as the reader sees it, and the phrases drawn in bold. */
function shown(text: string) {
  const { container } = render(<Markdown text={text} />);
  const outermost = [...container.querySelectorAll("strong")].filter((el) => !el.parentElement?.closest("strong"));
  return { text: container.textContent ?? "", bold: outermost.map((el) => el.textContent) };
}

describe("bold in an answer written in Chinese", () => {
  it.each([
    ["a label that ends with a full-width colon and runs straight on", "**下一步：**接着做", ["下一步："]],
    ["a label, then a bold phrase later in the same sentence", "**结论：**本月销售额**上升 12%**。", ["结论：", "上升 12%"]],
    ["two labels in one paragraph", "**问题：**库存不足。**建议：**补货。", ["问题：", "建议："]],
    ["labels and bold phrases taking turns", "**甲：**乙**丙：**丁**戊**。", ["甲：", "丙：", "戊"]],
    ["two labels with nothing but words between them", "**甲：**乙**丙：**丁", ["甲：", "丙："]],
    ["three in a row, the last at the end", "说明**（约 30%）**左右**“引用”**之后**重点**", ["（约 30%）", "“引用”", "重点"]],
    ["a label, a bold phrase set off by spaces", "**下一步：**核对 **销售订单** 的数量", ["下一步：", "销售订单"]],
    ["a quotation in bold between two words", "文字**“引号”**文字", ["“引号”"]],
    ["a bracketed figure in bold", "超过 **1 天（24 小时）**未完成", ["1 天（24 小时）"]],
    ["an exclamation", "**注意！**不要删除", ["注意！"]],
    ["a half-width colon before a Chinese word", "**下一步:**接着做", ["下一步:"]],
    ["a label at the end of a line", "**下一步：**\n接着做", ["下一步："]],
  ])("draws %s", (_name, text, bold) => {
    const answer = shown(text);
    expect(answer.bold).toEqual(bold);
    expect(answer.text).not.toContain("*");
  });

  it("draws the same in a list item and a table cell", () => {
    expect(shown("- **负责人：**小林\n- **期限：**周五").bold).toEqual(["负责人：", "期限："]);
    expect(shown("| 项 | 说明 |\n| --- | --- |\n| 一 | **注意：**先备份 |").bold).toEqual(["注意："]);
  });

  it("leaves what was bold before as it was", () => {
    expect(shown("这是**重点**内容，另见 **附录** 。").bold).toEqual(["重点", "附录"]);
    // bold inside bold that the writer did mean: brackets and all
    expect(shown("**(**b**)**").bold).toEqual(["(b)"]);
    expect(shown("**a, **b** c**").bold).toEqual(["a, b c"]);
  });

  it("keeps asterisks the writer asked for", () => {
    expect(shown("用 `**标签：**正文` 这样写").bold).toEqual([]);
    expect(shown("用 `**标签：**正文` 这样写").text).toContain("**标签：**正文");
    expect(shown("\\*\\*不加粗：\\*\\*正文").bold).toEqual([]);
    expect(shown("```\n**标签：**正文\n```").bold).toEqual([]);
    expect(shown("2 ** 3 等于 8，3 ** 2 等于 9").bold).toEqual([]);
  });
});
