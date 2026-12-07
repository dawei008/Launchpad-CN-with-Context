// @vitest-environment node
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

import { describe, expect, it } from "vitest";

import { scopeGlobalStyles } from "../../coa.vite";

const SCOPE = ":where(.coa-root, .coa-body > :not(#root))";

/** Selectors of the top-level rules of a stylesheet (at-rules by their prelude). */
function topLevelSelectors(css: string): string[] {
  const out: string[] = [];
  let depth = 0;
  let start = 0;
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, "");
  for (let i = 0; i < plain.length; i++) {
    if (plain[i] === "{") {
      if (depth === 0) out.push(plain.slice(start, i).trim());
      depth++;
    } else if (plain[i] === "}") {
      depth--;
      if (depth === 0) start = i + 1;
    }
  }
  return out;
}

describe("scopeGlobalStyles", () => {
  it("keeps a reset rule's declarations and puts its selectors under the COA scope", () => {
    const out = scopeGlobalStyles("button, input { font-size: 100%; }\n");
    expect(topLevelSelectors(out)).toEqual([`${SCOPE} button,\n${SCOPE} input`]);
    expect(out).toContain("{ font-size: 100%; }");
  });

  it("drops the rules on html and body, which cannot be scoped to a part of the page", () => {
    expect(scopeGlobalStyles("html { line-height: 1.15; }\nbody { margin: 0; }\n").trim()).toBe("");
    expect(topLevelSelectors(scopeGlobalStyles("body, main { display: block; }"))).toEqual([`${SCOPE} main`]);
  });

  it("leaves at-rules untouched, braces inside them included", () => {
    const css = "@font-face { font-family: 'Open Sans'; }\n@media print { .awsui-hide { display: none; } }\n";
    expect(scopeGlobalStyles(css)).toBe(css);
  });

  it("drops the dark-mode block: the console is light only", () => {
    const fonts = "@font-face { font-family: 'Open Sans'; }\n";
    const dark = "@media not print { .awsui-dark-mode { color-scheme: dark; } html:has(body.awsui-dark-mode) { color-scheme: dark; } }\n";
    expect(scopeGlobalStyles(fonts + dark).trim()).toBe(fonts.trim());
  });

  it("on the installed Cloudscape stylesheet: no bare-element rule is left, the fonts are all kept", () => {
    const require = createRequire(import.meta.url);
    const source = readFileSync(require.resolve("@cloudscape-design/global-styles/index.css"), "utf8");
    const before = topLevelSelectors(source);
    const after = topLevelSelectors(scopeGlobalStyles(source));
    // what makes the unmodified file unsafe to load next to Launchpad's pages
    expect(before).toContain("html");
    expect(before.some((s) => s.startsWith("button"))).toBe(true);
    const rules = after.filter((s) => !s.startsWith("@"));
    expect(rules.length).toBeGreaterThan(20);
    for (const selector of rules) {
      for (const part of selector.split(",\n")) expect(part.startsWith(`${SCOPE} `), part).toBe(true);
    }
    const fonts = (list: string[]) => list.filter((s) => s.startsWith("@font-face")).length;
    expect(fonts(after)).toBe(fonts(before));
    expect(fonts(after)).toBeGreaterThan(0);
    // what the unmodified file says about a dark mode is gone
    expect(source).toContain("awsui-dark-mode");
    expect(scopeGlobalStyles(source)).not.toContain("awsui-dark-mode");
  });
});
