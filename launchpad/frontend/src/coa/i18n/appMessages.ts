// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import type { SupportedLocale } from "./LocaleProvider";
import { MESSAGES_ZH_CN } from "./messages.zh-CN";

/**
 * Application-authored copy. Cloudscape's own strings live in its
 * I18nProvider bundle; this catalogue is only for text owned by COA.
 *
 * English text is the key: `en` renders it verbatim, and every other locale
 * is typed `Record<AppMessage, string>` (see `CATALOGUES`), so TypeScript
 * forces each one to cover every key. The Simplified Chinese catalogue, the
 * product's default language, defines the key set.
 */
export type AppMessage = keyof typeof MESSAGES_ZH_CN;
export type AppMessageValues = Readonly<Record<string, string | number>>;

/**
 * Per-locale translation tables, keyed by every locale except `en` (which
 * renders its key verbatim). Each table must supply every `AppMessage`. To add
 * a language, register a new `messages.<locale>.ts` here.
 */
export const CATALOGUES: Record<
  Exclude<SupportedLocale, "en">,
  Record<AppMessage, string>
> = {
  "zh-CN": MESSAGES_ZH_CN,
};

function interpolate(
  message: string,
  values: AppMessageValues | undefined,
): string {
  if (!values) return message;
  return message.replace(/\{([A-Za-z][A-Za-z0-9_]*)\}/g, (token, name) =>
    Object.prototype.hasOwnProperty.call(values, name)
      ? String(values[name])
      : token,
  );
}

/** One piece of a message: literal text, or the name of a placeholder. */
export type AppMessagePart =
  | { readonly kind: "text"; readonly text: string }
  | { readonly kind: "value"; readonly name: string };

/**
 * A message in `locale`, cut at its placeholders and in the order that locale
 * puts them. For copy whose values are not plain text (inline code, a link, a
 * bold word): the caller renders each part, so the translation decides where
 * the value sits in the sentence. Plain-text values go through
 * `formatAppMessage`.
 */
export function appMessageParts(
  locale: SupportedLocale,
  message: AppMessage,
): AppMessagePart[] {
  const template = locale === "en" ? message : CATALOGUES[locale][message];
  const parts: AppMessagePart[] = [];
  let end = 0;
  for (const match of template.matchAll(/\{([A-Za-z][A-Za-z0-9_]*)\}/g)) {
    if (match.index > end) {
      parts.push({ kind: "text", text: template.slice(end, match.index) });
    }
    parts.push({ kind: "value", name: match[1] });
    end = match.index + match[0].length;
  }
  if (end < template.length) {
    parts.push({ kind: "text", text: template.slice(end) });
  }
  return parts;
}

export function formatAppMessage(
  locale: SupportedLocale,
  message: AppMessage,
  values?: AppMessageValues,
): string {
  const template = locale === "en" ? message : CATALOGUES[locale][message];
  return interpolate(template, values);
}

/**
 * The English formatter, shaped like `AppTranslate`. Pure helpers that build
 * user-facing text take a `t` argument; this is its default, so a caller that
 * passes none (outside React, and in unit tests) gets the English key back.
 */
export function formatEnglishMessage(
  message: AppMessage,
  values?: AppMessageValues,
): string {
  return formatAppMessage("en", message, values);
}
