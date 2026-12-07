import type { TFunction } from "i18next";

import { shortDate } from "../../scorecard";

/** The backend's task-name limit (`RunCreate.name`, `RunRerun.name`). */
export const RUN_NAME_MAX = 64;

/**
 * The name of a run nobody named: "<what it ran on> · #<the Agent's version> · <MM-DD>",
 * without the version where the Agent has none. A run without a name is a row the lists
 * can only show by its id.
 */
export function defaultRunName(t: TFunction, bench: string, seq?: number | null): string {
  const vars = { bench, seq, date: shortDate(new Date().toISOString()) };
  const key = seq != null ? "v2.scorecard.rerun.defaultName" : "v2.scorecard.rerun.defaultNameNoVersion";
  return t(key, vars).slice(0, RUN_NAME_MAX);
}
