// @vitest-environment node
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { TOKENS } from "./tokens";

const css = readFileSync(fileURLToPath(new URL("./tokens.css", import.meta.url)), "utf8");

/** `--lp-<name>: <value>;` declarations of the stylesheet. */
function declared(): Map<string, string> {
  const out = new Map<string, string>();
  for (const match of css.matchAll(/--lp-([a-z0-9-]+):\s*([^;]+);/g)) out.set(match[1], match[2].trim());
  return out;
}

describe("design variables", () => {
  it("every value handed to the data pages' theme is the stylesheet's variable of that name", () => {
    const variables = declared();
    for (const [name, value] of Object.entries(TOKENS)) {
      expect(variables.get(name), `--lp-${name}`).toBe(value);
    }
  });

  it("declares one palette: nothing is keyed on a colour scheme or a dark-mode class", () => {
    expect(css).not.toMatch(/prefers-color-scheme/);
    expect(css).not.toMatch(/awsui-dark-mode|data-theme|color-scheme/);
    // one `:root` block: a second one would be a second set of values
    expect(css.match(/:root\s*\{/g)).toHaveLength(1);
  });

  it("takes the data visualization colours from Cloudscape's categorical palette, light mode", () => {
    // which colour of `color-charts-palette-categorical-<n>` each variable is; the order is
    // the console's own (tokens.css says why)
    const source = { "viz-1": 1, "viz-2": 25, "viz-3": 26, "viz-4": 38, "viz-5": 7, "viz-6": 4 };
    const tokens = createRequire(import.meta.url).resolve("@cloudscape-design/design-tokens/index-visual-refresh.json");
    const palette: Record<string, { $value: { light: string } }> = JSON.parse(readFileSync(tokens, "utf8")).tokens;
    const variables = declared();
    for (const [name, n] of Object.entries(source)) {
      expect(variables.get(name), `--lp-${name}`).toBe(palette[`color-charts-palette-categorical-${n}`].$value.light);
    }
    expect([...variables.keys()].filter((name) => name.startsWith("viz-"))).toEqual(Object.keys(source));
  });

  it("keeps the legacy names of the token-styled pages as aliases, not as a second palette", () => {
    const legacy = css.slice(css.indexOf("legacy names"));
    for (const name of ["bg", "panel", "line", "ink", "ink-2", "ink-3", "amber", "on-amber", "s1", "s2", "s3", "s5", "good", "warn", "serious", "crit", "field", "mono", "sans"]) {
      expect(legacy, `--${name}`).toMatch(new RegExp(`--${name}: var\\(--lp-[a-z0-9-]+\\);`));
    }
  });
});
