// @vitest-environment node
//
// A button or link whose whole content is an icon says nothing to a screen reader unless it
// is named. This reads the platform pages' TSX and fails on one that is not: the element
// carries `aria-label` / `aria-labelledby`, or its icon carries `label`. A `title` alone
// does not count (a tooltip, read unreliably as a name). The data pages are Cloudscape's
// components, which ask for their own `ariaLabel`.
import fs from "node:fs";
import path from "node:path";

import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = path.resolve(__dirname, "..");
const INTERACTIVE = /^(button|a|summary|Button|LinkButton|Btn|Link|NavLink)$/;

function pageFiles(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (dir === SRC && entry.name === "coa") continue;
      pageFiles(full, out);
    } else if (entry.name.endsWith(".tsx") && !entry.name.endsWith(".test.tsx")) {
      out.push(full);
    }
  }
  return out;
}

type Content = { icons: ts.JsxSelfClosingElement[]; other: boolean };

/** What an element renders: the icons in it, and whether anything else (text, another
 *  element, an expression that may be text) is. */
function contentOf(element: ts.JsxElement, sf: ts.SourceFile): Content {
  const content: Content = { icons: [], other: false };
  const expr = (e: ts.Expression): void => {
    if (ts.isParenthesizedExpression(e)) expr(e.expression);
    else if (ts.isConditionalExpression(e)) {
      expr(e.whenTrue);
      expr(e.whenFalse);
    } else if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken) expr(e.right);
    else if (ts.isJsxSelfClosingElement(e)) child(e);
    else if (e.kind !== ts.SyntaxKind.NullKeyword && e.kind !== ts.SyntaxKind.FalseKeyword) content.other = true;
  };
  const child = (n: ts.Node): void => {
    if (ts.isJsxText(n)) content.other ||= n.getText(sf).trim() !== "";
    else if (ts.isJsxSelfClosingElement(n) && n.tagName.getText(sf) === "Icon") content.icons.push(n);
    else if (ts.isJsxExpression(n)) {
      if (n.expression) expr(n.expression);
    } else content.other = true;
  };
  element.children.forEach(child);
  return content;
}

function attributeNames(attributes: ts.JsxAttributes, sf: ts.SourceFile): string[] {
  return attributes.properties.filter(ts.isJsxAttribute).map((p) => p.name.getText(sf));
}

/** `file:line <tag>` of every icon-only control without a name. */
function unnamedIconOnlyControls(file: string, text: string): string[] {
  const sf = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const found: string[] = [];
  const visit = (n: ts.Node): void => {
    if (ts.isJsxElement(n)) {
      const tag = n.openingElement.tagName.getText(sf);
      const attrs = attributeNames(n.openingElement.attributes, sf);
      if (INTERACTIVE.test(tag) || attrs.includes("onClick")) {
        const { icons, other } = contentOf(n, sf);
        const named =
          attrs.includes("aria-label") ||
          attrs.includes("aria-labelledby") ||
          (icons.length > 0 && icons.every((icon) => attributeNames(icon.attributes, sf).includes("label")));
        if (icons.length > 0 && !other && !named) {
          const { line } = sf.getLineAndCharacterOfPosition(n.getStart(sf));
          found.push(`${path.relative(SRC, file)}:${line + 1} <${tag}>`);
        }
      }
    }
    ts.forEachChild(n, visit);
  };
  visit(sf);
  return found;
}

describe("icon-only controls", () => {
  it("every button or link that shows only an icon has a name", () => {
    const files = pageFiles(SRC);
    expect(files.length).toBeGreaterThan(100);
    const unnamed = files.flatMap((file) => unnamedIconOnlyControls(file, fs.readFileSync(file, "utf8")));
    expect(unnamed).toEqual([]);
  });

  it("the scan sees an unnamed one, and accepts each way of naming it", () => {
    const scan = (jsx: string) => unnamedIconOnlyControls(path.join(SRC, "x.tsx"), `export const x = ${jsx};\n`);
    expect(scan('<button onClick={go}><Icon name="delete" /></button>')).toEqual(["x.tsx:1 <button>"]);
    expect(scan('<Button title="Delete"><Icon name="delete" /></Button>')).toEqual(["x.tsx:1 <Button>"]);
    expect(scan('<span onClick={go}>{open ? <Icon name="close" /> : <Icon name="menu" />}</span>')).toHaveLength(1);
    expect(scan('<button aria-label="Delete"><Icon name="delete" /></button>')).toEqual([]);
    expect(scan('<Button title="Delete"><Icon name="delete" label="Delete" /></Button>')).toEqual([]);
    expect(scan('<Button><Icon name="add" /> New</Button>')).toEqual([]);
    expect(scan('<Button><Icon name="add" />{t("new")}</Button>')).toEqual([]);
  });
});
