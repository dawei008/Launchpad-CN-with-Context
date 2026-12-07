// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, expect, it } from "vitest";
import {
  CATALOGUES,
  formatAppMessage,
  formatEnglishMessage,
} from "./appMessages";

function placeholders(message: string): string[] {
  return [
    ...new Set(
      [...message.matchAll(/\{([A-Za-z][A-Za-z0-9_]*)\}/g)].map(
        (match) => match[1],
      ),
    ),
  ].sort();
}

describe("formatAppMessage", () => {
  it("returns the English key unchanged for English", () => {
    expect(formatAppMessage("en", "Sources")).toBe("Sources");
  });

  it("returns the Simplified Chinese catalogue entry", () => {
    expect(formatAppMessage("zh-CN", "Sources")).toBe("数据源");
  });

  it("interpolates named values after selecting the locale", () => {
    expect(
      formatAppMessage("zh-CN", "Namespace: {name}", { name: "设备管理" }),
    ).toBe("数据域：设备管理");
    expect(
      formatAppMessage("en", "Namespace: {name}", { name: "设备管理" }),
    ).toBe("Namespace: 设备管理");
  });

  it("leaves an unresolved placeholder visible", () => {
    expect(formatAppMessage("zh-CN", "Welcome, {name}.")).toBe(
      "欢迎，{name}。",
    );
  });

  it("formats English with the default-argument formatter", () => {
    expect(formatEnglishMessage("Tier {tier}", { tier: 2 })).toBe("Tier 2");
  });
});

describe("catalogues", () => {
  it("registers Simplified Chinese and nothing else beside the English keys", () => {
    expect(Object.keys(CATALOGUES)).toEqual(["zh-CN"]);
  });

  it("keeps every English placeholder in each catalogue translation", () => {
    for (const [locale, catalogue] of Object.entries(CATALOGUES)) {
      for (const [english, translated] of Object.entries(catalogue)) {
        expect(placeholders(translated), `${locale}: ${english}`).toEqual(
          placeholders(english),
        );
      }
    }
  });

  it("leaves no translation blank", () => {
    // Chinese word order lets every fragment carry text, including the ones
    // that precede a name ("Removing ", "Deleting ").
    const blank = Object.entries(CATALOGUES["zh-CN"])
      .filter(([, chinese]) => chinese.trim() === "")
      .map(([english]) => english);
    expect(blank).toEqual([]);
    expect(formatAppMessage("zh-CN", "Removing ")).toBe("移除 ");
    expect(formatAppMessage("zh-CN", "Deleting ")).toBe("删除 ");
  });

  it("contains no Japanese", () => {
    // Kana never occurs in Chinese, so one hit means a leftover translation.
    const withKana = Object.entries(CATALOGUES["zh-CN"])
      .filter(([, chinese]) => /[\u3041-\u3096\u30a1-\u30fa]/.test(chinese))
      .map(([english]) => english);
    expect(withKana).toEqual([]);
  });

  it("translates every message that has words to translate", () => {
    // A translation identical to its key is right only for product names,
    // code and example values that must stay as they are typed.
    const KEPT_VERBATIM: ReadonlySet<string> = new Set([
      "Context Ontology Accelerator",
      "Glue",
      "JDBC",
      "S3",
      "MCP",
      "REST API",
      "NL→SQL",
      "R2RML Turtle",
      "My Glue Database",
      "My JDBC Database",
      "monthly_revenue",
      "xsd:decimal",
      "SUM(orders.total_amount)",
      "{duration}ms",
    ]);
    const untranslated = Object.entries(CATALOGUES["zh-CN"])
      .filter(([english, chinese]) => english === chinese)
      .map(([english]) => english)
      .filter((english) => !KEPT_VERBATIM.has(english));
    expect(untranslated).toEqual([]);
  });
});
