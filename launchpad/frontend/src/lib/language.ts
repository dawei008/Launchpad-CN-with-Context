// The interface language of the whole console: the shell, Launchpad's own pages and the data
// pages (COA's). One preference, one storage key, one way to change it (the switch
// in the top bar, `v2/Lang.tsx`). `i18n.ts` keeps i18next on it and
// `coa/i18n/LocaleProvider.tsx` gives it to the data pages, so neither holds a copy that could
// disagree with the other.

/** Simplified Chinese is the product's language; English can be switched to. */
export type Language = "zh-CN" | "en";

/** In the order the switch lists them. */
export const LANGUAGES: readonly Language[] = ["zh-CN", "en"];
export const DEFAULT_LANGUAGE: Language = "zh-CN";
export const LANGUAGE_KEY = "console.language";

export function isLanguage(value: unknown): value is Language {
  return typeof value === "string" && (LANGUAGES as readonly string[]).includes(value);
}

// A choice that could not be written (storage disabled): it still holds for this page.
let unsaved: Language | null = null;
const listeners = new Set<() => void>();

/**
 * The language to show: the stored choice, otherwise Simplified Chinese. The browser's
 * language is deliberately not consulted, and a stored value that is not one of the two
 * languages counts as no choice.
 */
export function readLanguage(): Language {
  try {
    const stored = globalThis.localStorage?.getItem(LANGUAGE_KEY);
    if (isLanguage(stored)) return stored;
  } catch {
    // storage unavailable: fall through
  }
  return unsaved ?? DEFAULT_LANGUAGE;
}

/** Choose a language: remembered across visits and applied to every subscriber at once. */
export function setLanguage(next: Language): void {
  try {
    globalThis.localStorage.setItem(LANGUAGE_KEY, next);
    unsaved = null;
  } catch {
    unsaved = next;
  }
  for (const listener of [...listeners]) listener();
}

/** Called after every `setLanguage`; returns the unsubscribe function. */
export function subscribeLanguage(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
