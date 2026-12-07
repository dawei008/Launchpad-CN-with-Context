import type { TFunction } from "i18next";

import type { EvalScope } from "./api";

/**
 * A figure over evaluations says which evaluations it covers. The server computes it over
 * the rows the caller may read and names the scope (`own` — what they started and what is
 * on an agent they created — or `environment`, an administrator's); the console prints
 * that in front of the figure's own text. An absent scope (a server older than the rule)
 * leaves the text as it is.
 */
export function scopedFigure(t: TFunction, scope: EvalScope | null | undefined, text: string): string {
  if (scope !== "own" && scope !== "environment") return text;
  const covers = t(`overview.scope.${scope}`);
  return text ? t("overview.tiles.scoped", { scope: covers, text }) : covers;
}
