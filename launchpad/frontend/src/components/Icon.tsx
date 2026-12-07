import cloudscapeGlyphs from "@cloudscape-glyphs";
import { Children, cloneElement, isValidElement, type ReactElement, type ReactNode, type SVGAttributes } from "react";

import {
  CLOUDSCAPE_ICONS,
  GLYPH_CLASS,
  LUCIDE_ICONS,
  strokePx,
  type CloudscapeGlyphName,
  type IconName,
} from "./icon-registry";

export type { IconName };

/** Cloudscape's glyphs are 16 × 16, lucide's 24 × 24. */
const CLOUDSCAPE_BOX = 16;
const LUCIDE_BOX = 24;

const shapes = new Map<CloudscapeGlyphName, ReactNode>();

/** The shapes inside one Cloudscape glyph, their classes turned into attributes. */
function cloudscapeShapes(glyph: CloudscapeGlyphName): ReactNode {
  const known = shapes.get(glyph);
  if (known !== undefined) return known;
  const svg = cloudscapeGlyphs[glyph] as ReactElement<{ children?: ReactNode }>;
  const made = Children.map(svg.props.children, (child) => {
    if (!isValidElement<{ className?: string }>(child)) return child;
    const attrs: SVGAttributes<SVGElement> = {};
    for (const cls of (child.props.className ?? "").split(/\s+/)) Object.assign(attrs, GLYPH_CLASS[cls]);
    return cloneElement(child, { ...attrs, className: undefined });
  });
  shapes.set(glyph, made);
  return made;
}

export type IconProps = {
  /** the meaning; `icon-registry.ts` decides the drawing */
  name: IconName;
  /** drawn size in CSS pixels, width and height */
  size?: number;
  className?: string;
  /** An accessible name, for an icon that stands alone as the only content saying
   *  something. Without it the icon is decoration and hidden from assistive technology:
   *  the button or the text next to it carries the name. */
  label?: string;
};

/**
 * The console's one icon. Whichever source a meaning is drawn from, it comes out as a bare
 * `<svg>` of `size` × `size`, a line of the same width at the same size, no fill, in the
 * colour of the text around it (`currentColor`: the design variables reach it through the
 * surrounding rule's `color`).
 */
export function Icon({ name, size = 16, className, label }: IconProps) {
  const common = {
    width: size,
    height: size,
    focusable: false,
    "data-icon": name,
    ...(label ? { role: "img", "aria-label": label } : { "aria-hidden": true }),
  } as const;
  if (name in LUCIDE_ICONS) {
    const Drawing = LUCIDE_ICONS[name as keyof typeof LUCIDE_ICONS];
    return (
      <Drawing
        {...common}
        className={className ? `lp-icon ${className}` : "lp-icon"}
        strokeWidth={(strokePx(size) * LUCIDE_BOX) / size}
      />
    );
  }
  return (
    <svg
      {...common}
      xmlns="http://www.w3.org/2000/svg"
      viewBox={`0 0 ${CLOUDSCAPE_BOX} ${CLOUDSCAPE_BOX}`}
      className={className ? `lp-icon ${className}` : "lp-icon"}
      fill="none"
      stroke="currentColor"
      strokeWidth={(strokePx(size) * CLOUDSCAPE_BOX) / size}
    >
      {cloudscapeShapes(CLOUDSCAPE_ICONS[name as keyof typeof CLOUDSCAPE_ICONS])}
    </svg>
  );
}
