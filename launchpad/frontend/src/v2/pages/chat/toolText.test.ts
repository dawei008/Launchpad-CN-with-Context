import { describe, expect, it } from "vitest";

import { decodeUnicodeEscapes, toolText } from "./toolText";

// what the tool card shows of a recorded call — see toolText.ts
describe("toolText", () => {
  it("lays whole JSON out and shows escaped Chinese as Chinese", () => {
    const raw = '{"rows": [{"note": "\\u5f53\\u524d"}], "n": 2}';
    const shown = toolText(raw);
    expect(shown.cut).toBeNull();
    expect(shown.line).toBe('{"rows": [{"note": "当前"}], "n": 2}');
    expect(shown.full).toBe(JSON.stringify({ rows: [{ note: "当前" }], n: 2 }, null, 2));
  });

  it("opens a JSON answer a tool wrapped in a text field", () => {
    const inner = JSON.stringify({ message: "未找到" });
    const shown = toolText(JSON.stringify({ content: inner }));
    expect(shown.full).toBe(JSON.stringify({ content: { message: "未找到" } }, null, 2));
  });

  it("takes the cut marker off and reports how much was left out", () => {
    const shown = toolText('{"message": "\\u672a\\u627e\\u5230… [+16 chars]');
    expect(shown.cut).toBe(16);
    expect(shown.line).toBe('{"message": "未找到');
    expect(shown.full).toBe(shown.line);
  });

  it("leaves plain text as it is", () => {
    const raw = "title: HR | url: https://hr.example.test/home | text: 20800 chars";
    expect(toolText(raw)).toEqual({ line: raw, full: raw, cut: null });
    expect(toolText("{not json}").line).toBe("{not json}");
  });

  it("keeps every digit of a number, and empty containers on one line", () => {
    const raw = '{"id": 12345678901234567890, "amount": 14746.50, "rows": [], "meta": {}}';
    expect(toolText(raw).full).toBe(
      '{\n  "id": 12345678901234567890,\n  "amount": 14746.50,\n  "rows": [],\n  "meta": {}\n}',
    );
  });

  it("keeps an escaped quote or control character escaped", () => {
    const raw = '{"q": "say \\u0022hi\\u0022\\u000a", "w": "a \\"b\\" {c}"}';
    expect(toolText(raw).full).toBe('{\n  "q": "say \\u0022hi\\u0022\\u000a",\n  "w": "a \\"b\\" {c}"\n}');
  });

  it("does not decode an escaped backslash followed by u", () => {
    expect(decodeUnicodeEscapes("C:\\\\users \\u4e2d")).toBe("C:\\\\users 中");
    // a surrogate pair written as two escapes is one character
    expect(decodeUnicodeEscapes("\\ud83d\\ude00")).toBe("😀");
  });
});
