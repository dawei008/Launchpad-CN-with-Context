// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { interpretedQueryOf } from "./interpreted-query";

/**
 * The line next to a playground answer that says what a follow-up was read
 * as. Serve sends the value only when it restated the question and the caller
 * may read it; the page shows it only when it says something the person did
 * not type themselves.
 */
describe("interpretedQueryOf", () => {
  const asked = "那华东区呢？";
  const read = "2026 年 11 月华东区的销售额是多少？";

  it("is the restated question when serve sent one that differs from what was asked", () => {
    expect(interpretedQueryOf({ interpretedQuery: read }, asked)).toBe(read);
    expect(interpretedQueryOf({ interpretedQuery: `  ${read}\n` }, asked)).toBe(read);
  });

  it("is nothing when the answer carries no such value (the usual case, and a caller who may not read it)", () => {
    expect(interpretedQueryOf(undefined, asked)).toBeUndefined();
    expect(interpretedQueryOf({}, asked)).toBeUndefined();
    expect(interpretedQueryOf({ interpretedQuery: "" }, asked)).toBeUndefined();
    expect(interpretedQueryOf({ interpretedQuery: "   " }, asked)).toBeUndefined();
  });

  it("is nothing for a value that is not text", () => {
    for (const value of [null, 3, true, ["a"], { text: read }]) {
      expect(interpretedQueryOf({ interpretedQuery: value }, asked)).toBeUndefined();
    }
  });

  it("is nothing when it only repeats what was asked, whatever the white space", () => {
    expect(interpretedQueryOf({ interpretedQuery: asked }, asked)).toBeUndefined();
    expect(
      interpretedQueryOf({ interpretedQuery: "sales  by region\n last month" }, " sales by region last month "),
    ).toBeUndefined();
    // a different question is not "the same" because it starts alike
    expect(interpretedQueryOf({ interpretedQuery: `${asked} 按月` }, asked)).toBe(`${asked} 按月`);
  });

  it("is shown when the question it answers is not known (a restored message without its question)", () => {
    expect(interpretedQueryOf({ interpretedQuery: read }, undefined)).toBe(read);
  });
});
