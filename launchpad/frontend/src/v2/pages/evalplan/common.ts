import { createContext, useContext } from "react";

import type { TagTone } from "../../ui";

/** True on a mount that only shows a plan's outcome and offers no write (the default is a
 *  working mount: a source is its creator's and administrators', both of whom may write). */
export const ReadOnlyContext = createContext(false);
export const useReadOnly = () => useContext(ReadOnlyContext);

/** Classic chip tones (lib helpers return them) → V2 tag tones. */
export const CHIP_TAG: Record<string, TagTone> = {
  good: "green",
  warn: "orange",
  amber: "orange",
  crit: "red",
  muted: "gray",
};

export const shortId = (id: string | null | undefined, n = 8) => (id ?? "").slice(0, n);

/** The anchor of the evaluation section. */
export const SECTION_IDS = {
  evaluation: "v2-evalplanuation",
} as const;
