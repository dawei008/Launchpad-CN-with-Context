// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, it, expect } from "vitest";
import { formatAppMessage } from "../i18n/appMessages";
import type { AppMessage } from "../i18n/appMessages";
import {
  NAMESPACE_LANGUAGE_OPTIONS,
  formatNamespaceLanguage,
  isNamespaceLanguage,
  localizeNamespaceLanguage,
} from "./namespace-language";

describe("namespace language display", () => {
  it("offers exactly en, ja and zh, in that order", () => {
    expect(NAMESPACE_LANGUAGE_OPTIONS.map((o) => o.value)).toEqual([
      "en",
      "ja",
      "zh",
    ]);
    expect(NAMESPACE_LANGUAGE_OPTIONS.map((o) => o.label)).toEqual([
      "English (en)",
      "Japanese (ja)",
      "Chinese (zh)",
    ]);
  });

  it("labels offered languages and passes other tags through", () => {
    expect(formatNamespaceLanguage("en")).toBe("English (en)");
    expect(formatNamespaceLanguage("ja")).toBe("Japanese (ja)");
    expect(formatNamespaceLanguage("pt-BR")).toBe("pt-BR");
    expect(formatNamespaceLanguage(undefined)).toBe("—");
  });

  it("narrows only offered languages", () => {
    expect(isNamespaceLanguage("ja")).toBe(true);
    expect(isNamespaceLanguage("fr")).toBe(false);
  });

  it("labels a zh namespace", () => {
    expect(formatNamespaceLanguage("zh")).toBe("Chinese (zh)");
  });

  it("narrows zh, and only the exact tag", () => {
    expect(isNamespaceLanguage("zh")).toBe(true);
    // Only "zh" itself gets RDF language tags on generated literals.
    for (const tag of ["zh-Hans", "zh-CN", "zh-TW", "ZH", "zh ", ""]) {
      expect(isNamespaceLanguage(tag)).toBe(false);
      if (tag) expect(formatNamespaceLanguage(tag)).toBe(tag);
    }
  });

  it("localizes every offered label in both console locales", () => {
    const en = (message: AppMessage) => formatAppMessage("en", message);
    const zh = (message: AppMessage) => formatAppMessage("zh-CN", message);
    expect(
      ["en", "ja", "zh"].map((tag) => localizeNamespaceLanguage(tag, en)),
    ).toEqual(["English (en)", "Japanese (ja)", "Chinese (zh)"]);
    expect(
      ["en", "ja", "zh"].map((tag) => localizeNamespaceLanguage(tag, zh)),
    ).toEqual(["英文（en）", "日文（ja）", "中文（zh）"]);
    // A tag the console does not offer stays raw in either locale.
    expect(localizeNamespaceLanguage("zh-Hans", zh)).toBe("zh-Hans");
    expect(localizeNamespaceLanguage(undefined, zh)).toBe("—");
  });
});
