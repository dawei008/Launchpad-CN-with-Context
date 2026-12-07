// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import table from "../unverified-options.json";
import type { AppTranslate } from "../i18n/LocaleProvider";

/**
 * Which options of the "add data source" form were never verified against a
 * real instance. The list is `unverified-options.json` and nothing else: an
 * option is marked because it is listed there, and loses the mark when its
 * entry is deleted. An unverified option stays selectable.
 */
const UNVERIFIED: ReadonlySet<string> = new Set(
  table.options.map((option) => option.id),
);

export function isUnverified(optionId: string): boolean {
  return UNVERIFIED.has(optionId);
}

/** The option's name as the form shows it: followed by the mark when listed. */
export function unverifiedLabel(
  label: string,
  optionId: string,
  t: AppTranslate,
): string {
  return isUnverified(optionId)
    ? t("{label} (not verified)", { label })
    : label;
}

/** The sentence under a listed engine; nothing for a verified one. */
export function unverifiedEngineNote(
  optionId: string,
  t: AppTranslate,
): string | undefined {
  return isUnverified(optionId)
    ? t("This engine has not been verified against a real instance.")
    : undefined;
}

/** The sentence under a listed field; nothing for a verified one. */
export function unverifiedFieldNote(
  optionId: string,
  t: AppTranslate,
): string | undefined {
  return isUnverified(optionId)
    ? t("This setting has not been verified in a real environment.")
    : undefined;
}
