// @vitest-environment jsdom
import cloudscapeGlyphs from "@cloudscape-glyphs";
import { cleanup, render } from "@testing-library/react";
import { Children, isValidElement, type ReactElement, type ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";

import { Icon } from "./Icon";
import { CLOUDSCAPE_ICONS, GLYPH_CLASS, LUCIDE_ICONS, strokePx, type IconName } from "./icon-registry";

const CLOUDSCAPE = Object.keys(CLOUDSCAPE_ICONS) as IconName[];
const LUCIDE = Object.keys(LUCIDE_ICONS) as IconName[];
const ALL = [...CLOUDSCAPE, ...LUCIDE];
/** every size a page draws an icon at, and Cloudscape's own steps */
const SIZES = [12, 13, 14, 15, 16, 18, 20, 22, 28, 32, 36, 40, 48];

afterEach(cleanup);

function draw(name: IconName, size?: number, label?: string): SVGSVGElement {
  const { container } = render(<Icon name={name} size={size} label={label} />);
  const svg = container.firstElementChild;
  expect(container.childElementCount, name).toBe(1);
  expect(svg?.tagName.toLowerCase(), name).toBe("svg");
  return svg as SVGSVGElement;
}

/** the line's width in CSS pixels as drawn: the attribute is in the units of the view box */
function drawnStroke(svg: SVGSVGElement): number {
  const box = Number(svg.getAttribute("viewBox")!.split(" ")[2]);
  return (Number(svg.getAttribute("stroke-width")) * Number(svg.getAttribute("width"))) / box;
}

describe("Icon", () => {
  it("a meaning has one drawing: no name is in both tables", () => {
    expect(CLOUDSCAPE.filter((name) => LUCIDE.includes(name))).toEqual([]);
  });

  it.each(ALL)("%s is a bare svg of the asked size in the text's colour", (name) => {
    const svg = draw(name, 14);
    expect(svg.getAttribute("width")).toBe("14");
    expect(svg.getAttribute("height")).toBe("14");
    expect(svg.getAttribute("fill")).toBe("none");
    expect(svg.getAttribute("stroke")).toBe("currentColor");
    expect(svg.getAttribute("data-icon")).toBe(name);
    expect(svg.classList.contains("lp-icon")).toBe(true);
    // no colour of its own anywhere in the drawing
    for (const el of [svg, ...svg.querySelectorAll("*")]) {
      for (const attr of ["fill", "stroke", "color"]) {
        expect(["none", "currentColor", null], `${name} ${attr}`).toContain(el.getAttribute(attr));
      }
    }
  });

  it("both sources draw a line of the same width at the same size", () => {
    for (const size of SIZES) {
      const widths = new Set(ALL.map((name) => drawnStroke(draw(name, size)).toFixed(4)));
      expect([...widths], `size ${size}`).toEqual([strokePx(size).toFixed(4)]);
    }
  });

  it("the width of the line is Cloudscape's at Cloudscape's sizes", () => {
    expect([12, 16, 20, 32, 48].map(strokePx)).toEqual([1.5, 2, 2, 3, 4]);
  });

  it("is decoration unless it is given a name", () => {
    for (const name of ["refresh", "chat"] as const) {
      const plain = draw(name);
      expect(plain.getAttribute("aria-hidden")).toBe("true");
      expect(plain.hasAttribute("role")).toBe(false);
      expect(plain.getAttribute("width")).toBe("16");
      const named = draw(name, 16, "Refresh the list");
      expect(named.getAttribute("role")).toBe("img");
      expect(named.getAttribute("aria-label")).toBe("Refresh the list");
      expect(named.hasAttribute("aria-hidden")).toBe(false);
    }
  });

  it("keeps the caller's class next to its own", () => {
    const { container } = render(<Icon name="loading" className="spin" />);
    expect(container.querySelector("svg.lp-icon.spin")).not.toBeNull();
    const cs = render(<Icon name="angle-right" className="sep" />);
    expect(cs.container.querySelector("svg.lp-icon.sep")).not.toBeNull();
  });

  it("a filled glyph is filled with the text's colour", () => {
    expect(draw("star").querySelector("[fill='currentColor']")).toBeNull();
    expect(draw("star-filled").querySelector("path")?.getAttribute("fill")).toBe("currentColor");
  });
});

/** The glyphs come from a module the package does not list in its `exports`
 *  (coa.vite.ts `cloudscapeGlyphsAlias`). An upgrade that moves or reshapes it fails here. */
describe("Cloudscape's glyphs, as the component reads them", () => {
  const used = [...new Set(Object.values(CLOUDSCAPE_ICONS))];

  it.each(used)("%s is a 16 × 16 svg whose shapes carry only classes the component knows", (glyph) => {
    const svg = cloudscapeGlyphs[glyph] as ReactElement<{ viewBox: string; children: ReactNode }>;
    expect(isValidElement(svg)).toBe(true);
    expect(svg.type).toBe("svg");
    expect(svg.props.viewBox).toBe("0 0 16 16");
    const shapes = Children.toArray(svg.props.children) as ReactElement<{ className?: string }>[];
    expect(shapes.length).toBeGreaterThan(0);
    for (const shape of shapes) {
      for (const cls of (shape.props.className ?? "").split(/\s+/).filter(Boolean)) {
        expect(Object.keys(GLYPH_CLASS), `${glyph}: class ${cls}`).toContain(cls);
      }
    }
  });

  it("no class is left on a drawn shape: the platform's pages have no rule for it", () => {
    for (const name of CLOUDSCAPE) {
      expect(draw(name).querySelector("[class]"), name).toBeNull();
    }
  });
});
