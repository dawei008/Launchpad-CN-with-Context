// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useLayoutEffect, useRef, useState } from "react";

/**
 * A block that ends where the browser window ends: its height is what is left of the window
 * under the block's own top edge, less what its ancestors keep below it.
 *
 * A fixed number for "everything around it" does not hold: 120 px fits a bare page, and
 * inside the console's shell that everything is 234 px (top bar, breadcrumb bar, the
 * data-domain bar, the toolbar, the page margin) — the question box would lie below the
 * window's bottom edge and typing in it would scroll the whole page, the title and the line
 * under it half under the top bars. The space around the block is measured, not
 * assumed: whoever changes the shell next does not have to remember a number here.
 */

/** What the ancestors of `element` keep under it: their bottom padding and border, and the
 *  bottom margin of every block on the way up. */
export function spaceBelow(element: HTMLElement): number {
  const px = (value: string) => Number.parseFloat(value) || 0;
  let total = px(getComputedStyle(element).marginBottom);
  for (let node = element.parentElement; node && node !== document.documentElement; node = node.parentElement) {
    const style = getComputedStyle(node);
    total += px(style.paddingBottom) + px(style.borderBottomWidth) + px(style.marginBottom);
  }
  return total;
}

/** The height that makes `element` end at the window's bottom edge, never under `minimum`
 *  (a window too low for it scrolls). The top edge is taken in the page's
 *  coordinates, so the answer is the same wherever the page is scrolled to. */
export function fillHeight(element: HTMLElement, minimum: number): number {
  const top = element.getBoundingClientRect().top + window.scrollY;
  return Math.max(minimum, Math.floor(window.innerHeight - top - spaceBelow(element)));
}

/**
 * `ref` goes on the block, `height` into its style (`undefined` until it is measured — give
 * the style a fallback). Measured before the first paint, when the window is resized and
 * when anything around the block changes size (a notice above it, a bar that wraps).
 */
export function useViewportFill<T extends HTMLElement>(minimum = 360): { ref: React.RefObject<T>; height: number | undefined } {
  const ref = useRef<T>(null);
  const [height, setHeight] = useState<number>();

  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return undefined;
    const measure = () => setHeight(fillHeight(element, minimum));
    measure();
    window.addEventListener("resize", measure);
    // the block's own height is the only thing `measure` changes, and it does not read it:
    // an ancestor that resizes because of it measures once more and gets the same answer
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    for (let node = element.parentElement; observer && node; node = node.parentElement) observer.observe(node);
    return () => {
      window.removeEventListener("resize", measure);
      observer?.disconnect();
    };
  }, [minimum]);

  return { ref, height };
}
