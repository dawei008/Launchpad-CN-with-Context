// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// @vitest-environment node

// The type system makes every `t("...")` call have a Chinese translation, but
// it cannot see copy that never goes through `t`. This test reads the JSX of
// every component and fails on English text written straight into it: words
// between tags, and string literals given to the props that show text.

import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..");

/** Props whose string value is shown or read out to the user. */
const TEXT_PROPS: ReadonlySet<string> = new Set([
  "alt",
  "aria-label",
  "ariaLabel",
  "buttonText",
  "closeAriaLabel",
  "constraintText",
  "content",
  "description",
  "dismissAriaLabel",
  "empty",
  "errorText",
  "filteringAriaLabel",
  "filteringPlaceholder",
  "header",
  "headerDescription",
  "headerText",
  "heading",
  "info",
  "label",
  "loadingText",
  "placeholder",
  "secondaryText",
  "statusIconAriaLabel",
  "text",
  "title",
]);

/**
 * Literal text that is right in every language: product and service names, and
 * example values that must be typed as shown.
 */
const NOT_COPY: ReadonlySet<string> = new Set([
  "Cedar",
  "Context Ontology Accelerator",
  "Neptune KG",
  "OpenSearch Serverless",
  "rate(1 day)",
  "@prefix sh: <http://www.w3.org/ns/shacl#> .",
]);

function componentFiles(dir: string, found: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) componentFiles(path, found);
    else if (name.endsWith(".tsx") && !name.includes(".test."))
      found.push(path);
  }
  return found;
}

/** English prose: a word of three letters or more that is not all capitals. */
const reads = (text: string) => /[A-Za-z]{3,}/.test(text) && /[a-z]/.test(text);

function literalCopy(file: string): string[] {
  const source = ts.createSourceFile(
    file,
    readFileSync(file, "utf8"),
    ts.ScriptTarget.ES2022,
    true,
    ts.ScriptKind.TSX,
  );
  const found: string[] = [];
  const report = (node: ts.Node, text: string) => {
    if (NOT_COPY.has(text)) return;
    const { line } = source.getLineAndCharacterOfPosition(
      node.getStart(source),
    );
    found.push(`${relative(SRC, file)}:${line + 1} ${text}`);
  };
  const visit = (node: ts.Node): void => {
    if (ts.isJsxText(node)) {
      const text = node.text.replace(/\s+/g, " ").trim();
      if (reads(text)) report(node, text);
    } else if (ts.isJsxAttribute(node) && node.initializer) {
      let value: ts.Node = node.initializer;
      if (ts.isJsxExpression(value) && value.expression)
        value = value.expression;
      if (
        TEXT_PROPS.has(node.name.getText(source)) &&
        (ts.isStringLiteral(value) ||
          ts.isNoSubstitutionTemplateLiteral(value)) &&
        reads(value.text) &&
        // A sentence, or one capitalised word; identifiers and code stay.
        /\s|^[A-Z][a-z]+$/.test(value.text)
      ) {
        report(node, value.text);
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(source);
  return found;
}

describe("copy written into JSX without going through the catalogue", () => {
  const files = componentFiles(SRC);

  it("finds the components to read", () => {
    expect(files.length).toBeGreaterThan(50);
    expect(files.map((f) => relative(SRC, f))).toContain("pages/McpPage.tsx");
  });

  it("has none: every sentence a reader sees is a catalogue message", () => {
    expect(files.flatMap(literalCopy)).toEqual([]);
  });

  it("recognises literal copy when it sees it", () => {
    // Guards the guard: the patterns above must keep matching real cases.
    expect(reads("Then ask your agent:")).toBe(true);
    expect(reads("MCP")).toBe(false);
    expect(reads("→")).toBe(false);
  });
});
