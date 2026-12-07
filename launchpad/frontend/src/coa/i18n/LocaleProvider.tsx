// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useSyncExternalStore,
} from "react";
import {
  I18nProvider,
  type I18nProviderProps,
} from "@cloudscape-design/components/i18n";
import enMessages from "@cloudscape-design/components/i18n/messages/all.en";
import zhCnMessages from "@cloudscape-design/components/i18n/messages/all.zh-CN";
import {
  readLanguage,
  subscribeLanguage,
  type Language,
} from "../../lib/language";
import {
  appMessageParts,
  formatAppMessage,
  type AppMessage,
  type AppMessageValues,
} from "./appMessages";

/**
 * The data pages do not have a language of their own. They show the console's
 * one preference (`lib/language.ts`: Simplified Chinese unless the reader chose
 * English with the switch in the console's top bar) and change with it.
 */
export type SupportedLocale = Language;

// Cloudscape's own strings for both locales, imported statically (~45 KB each
// uncompressed, a few KB gzipped against a ~2 MB app). With both in the main
// bundle a locale is active from the first render and a switch is immediate:
// no frame in which pagination, filter and upload strings render empty or in
// the other language while a chunk loads, and no load that can fail.
const CLOUDSCAPE_MESSAGES: ReadonlyArray<I18nProviderProps.Messages> = [
  zhCnMessages,
  enMessages,
];

interface LocaleContextValue {
  locale: SupportedLocale;
}

export type AppTranslate = (
  message: AppMessage,
  values?: AppMessageValues,
) => string;

/**
 * Like `AppTranslate`, for a message whose placeholders stand for elements
 * (inline code, a button name in bold, a link). Each placeholder is replaced by
 * the node of that name, wherever the translation puts it.
 */
export type AppTranslateRich = (
  message: AppMessage,
  values: Readonly<Record<string, React.ReactNode>>,
) => React.ReactNode;

// The value seen outside a LocaleProvider. The console always mounts the provider
// (coa-shell/CoaLayout.tsx), so this only applies to a component rendered on its own, which is
// how unit tests render pages: there, app copy is its own key (the English
// text) and tests assert on it without loading a catalogue.
const LocaleContext = createContext<LocaleContextValue>({ locale: "en" });

export function useAppI18n(): {
  locale: SupportedLocale;
  t: AppTranslate;
  rich: AppTranslateRich;
} {
  const { locale } = useContext(LocaleContext);
  const t = useCallback(
    (message: AppMessage, values?: AppMessageValues) =>
      formatAppMessage(locale, message, values),
    [locale],
  );
  const rich = useCallback<AppTranslateRich>(
    (message, values) =>
      appMessageParts(locale, message).map((part, index) =>
        part.kind === "text" ? (
          part.text
        ) : (
          <React.Fragment key={index}>
            {Object.prototype.hasOwnProperty.call(values, part.name)
              ? values[part.name]
              : `{${part.name}}`}
          </React.Fragment>
        ),
      ),
    [locale],
  );
  return { locale, t, rich };
}

/**
 * Gives the data pages the console's language and provides Cloudscape's
 * built-in component strings (pagination, property filter, file upload, wizard,
 * split panel, …) in it via Cloudscape's I18nProvider. The provider holds no
 * state of its own: a switch in the console's top bar is applied here in the
 * same update, and nothing below it can set a language.
 */
export function LocaleProvider({ children }: { children: React.ReactNode }) {
  const locale = useSyncExternalStore(subscribeLanguage, readLanguage);
  const value = useMemo(() => ({ locale }), [locale]);

  return (
    <LocaleContext.Provider value={value}>
      <I18nProvider locale={locale} messages={CLOUDSCAPE_MESSAGES}>
        {children}
      </I18nProvider>
    </LocaleContext.Provider>
  );
}
