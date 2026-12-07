// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  generatedIdentifier,
  identifierFromName,
  NAMESPACE_IDENTIFIER_RE,
} from "./namespace-identifier";

describe("identifierFromName", () => {
  it.each([
    ["Sales Data", "sales-data"],
    ["  Test   Name ", "test-name"],
    ["Hello! World@2024", "hello-world2024"],
    ["2024 Sales", "2024-sales"],
    ["客服工单 cs-tickets", "cs-tickets"],
    ["客服工单 CS Tickets", "cs-tickets"],
    ["Insurance — Prod", "insurance-prod"],
  ])("%s gives %s", (name, identifier) => {
    expect(identifierFromName(name)).toBe(identifier);
  });

  it.each([
    ["only Chinese", "客服工单"],
    ["Chinese and one letter", "客服工单 A"],
    ["two letters", "ab"],
    ["punctuation", "—— ！"],
    ["nothing", ""],
  ])("gives none for a name with %s", (_case, name) => {
    expect(identifierFromName(name)).toBe("");
  });

  it("cuts a long name to an identifier the service takes", () => {
    const identifier = identifierFromName(
      `${"a".repeat(63)} ${"b".repeat(40)}`,
    );
    expect(identifier).toBe("a".repeat(63));
    expect(identifier).toMatch(NAMESPACE_IDENTIFIER_RE);
    expect(identifierFromName("x".repeat(200))).toHaveLength(64);
  });
});

describe("generatedIdentifier", () => {
  it("is always one the service takes, and not the same one twice", () => {
    const made = Array.from({ length: 200 }, generatedIdentifier);
    for (const identifier of made) {
      expect(identifier).toMatch(/^domain-[a-z0-9]{6}$/);
      expect(identifier).toMatch(NAMESPACE_IDENTIFIER_RE);
    }
    expect(new Set(made).size).toBeGreaterThan(190);
  });
});

// The rule is the control plane's, written down a second time. If the two
// differ, the form refuses an identifier the service takes or sends one it
// refuses.
describe("the rule is the control plane's", () => {
  it("is the pattern and the length of NamespaceName in the model", () => {
    const model = readFileSync(
      resolve(
        __dirname,
        "../../../../../coa/models/src/main/smithy/namespace.smithy",
      ),
      "utf8",
    );
    const declared = model.match(
      /@pattern\("([^"]+)"\)\s*\n@length\(min: (\d+), max: (\d+)\)\s*\nstring NamespaceName\b/,
    );
    expect(declared).not.toBeNull();
    const [, pattern, min, max] = declared!;
    expect(NAMESPACE_IDENTIFIER_RE.source).toBe(pattern);
    // The pattern's own bounds are the declared length.
    expect(NAMESPACE_IDENTIFIER_RE.test("a".repeat(Number(min)))).toBe(true);
    expect(NAMESPACE_IDENTIFIER_RE.test("a".repeat(Number(min) - 1))).toBe(
      false,
    );
    expect(NAMESPACE_IDENTIFIER_RE.test("a".repeat(Number(max)))).toBe(true);
    expect(NAMESPACE_IDENTIFIER_RE.test("a".repeat(Number(max) + 1))).toBe(
      false,
    );
  });
});
