// What the console's build needs for the data pages (COA's pages, `src/coa`). Shared by
// vite.config.ts and vitest.coa.config.ts.
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import type { Plugin } from "vite";

const here = fileURLToPath(new URL(".", import.meta.url));
const coa = (p: string) => resolve(here, "src/coa", p);

/** The import aliases the data pages' sources use (COA's vite.config.ts / tsconfig.json),
 *  re-pointed at src/coa; tsconfig.json `paths` mirrors this. */
export const coaAlias: Record<string, string> = {
  // COA's shared TypeScript library stays in coa/ (its CDK app uses it too).
  // vendored (scripts/sync-coa-shared.mjs): a host checks out launchpad/ only
  "@coa/shared": resolve(here, "vendor/coa-shared/index.ts"),
  "@auth": coa("auth"),
  "@app-types": coa("app-types"),
  "@api-hooks": coa("api-hooks"),
  "@components": coa("components"),
  "@pages": coa("pages"),
  "@utils": coa("utils"),
};

/** Cloudscape's glyphs (the drawings behind `iconName=`), for the console's own icon
 *  component (`src/components/Icon.tsx`): the platform's pages draw a meaning Cloudscape
 *  has with Cloudscape's glyph, without loading its components. The package does not list
 *  this module in its `exports`; tsconfig.json `paths` mirrors this, and
 *  `src/components/Icon.test.tsx` fails if an upgrade moves or reshapes it. */
export const cloudscapeGlyphsAlias: Record<string, string> = {
  "@cloudscape-glyphs": resolve(here, "node_modules/@cloudscape-design/components/icon/generated/icons.js"),
};

/** Where Cloudscape's page-wide reset may apply: the data pages, and the overlays
 *  Cloudscape renders under <body> while one of them is open. Zero specificity. */
const COA_SCOPE = ":where(.coa-root, .coa-body > :not(#root))";

/**
 * `@cloudscape-design/global-styles/index.css` is normalize.css (33 rules on bare elements:
 * `html`, `body`, `button`, `input`, `h1`, …), the Open Sans faces and one dark-mode rule.
 * Loaded as shipped it restyles every Launchpad page from the moment a COA page was opened.
 * This rewrites it at build time: the
 * reset only reaches elements under {@link COA_SCOPE}, the rules on `html` / `body` are
 * dropped, and so is the dark-mode block (the console is light only: nothing ever sets the
 * class it is keyed on); everything else is kept byte for byte.
 */
export function scopeCloudscapeGlobalStyles(): Plugin {
  return {
    name: "coa-scope-cloudscape-global-styles",
    enforce: "pre",
    transform(code, id) {
      if (!/@cloudscape-design\/global-styles\/index\.css(\?|$)/.test(id)) return null;
      return { code: scopeGlobalStyles(code), map: null };
    },
  };
}

/** The class Cloudscape keys its dark palette on. Nothing in the console sets it. */
const DARK_MODE_CLASS = ".awsui-dark-mode";

export function scopeGlobalStyles(css: string): string {
  let out = "";
  let depth = 0;
  let start = 0; // start of the current top-level rule's prelude
  let open = -1; // index of its opening brace
  for (let i = 0; i < css.length; i++) {
    if (css.startsWith("/*", i)) {
      i = css.indexOf("*/", i + 2) + 1;
      continue;
    }
    const ch = css[i];
    if (ch === "{") {
      if (depth === 0) open = i;
      depth++;
    } else if (ch === "}") {
      depth--;
      if (depth === 0) {
        const prelude = css.slice(start, open);
        const rest = css.slice(open, i + 1);
        const selector = prelude.replace(/\/\*[\s\S]*?\*\//g, "").trim();
        if (selector.startsWith("@")) {
          // @font-face is kept; the one @media block is the dark-mode rule
          if (!rest.includes(DARK_MODE_CLASS)) out += prelude + rest;
        } else {
          const scoped = selector
            .split(",")
            .map((s) => s.trim())
            .filter((s) => s !== "html" && s !== "body")
            .map((s) => `${COA_SCOPE} ${s}`);
          if (scoped.length > 0) out += `\n${scoped.join(",\n")} ${rest}`;
        }
        start = i + 1;
      }
    }
  }
  return out + css.slice(start);
}
