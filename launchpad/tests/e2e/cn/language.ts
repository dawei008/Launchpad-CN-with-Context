/**
 * The console's language in these suites.
 *
 * The console has one language preference (`launchpad/frontend/src/lib/language.ts`): one
 * `localStorage` key, Simplified Chinese when nothing is stored. It does NOT follow the
 * browser, so the `locale: "en-US"` the Playwright configs pass does not make the console
 * English (it decides the identity provider's page and the browser's own formats).
 * The suites assert English copy; every browser context therefore starts with English
 * chosen, and a case that wants the Chinese console says so with `setLanguage` (helpers.ts).
 */

/** The key the console stores its language under. */
export const LANGUAGE_KEY = "console.language";

export type ConsoleLanguage = "en" | "zh-CN";

/** A storage state with no session in which the console at `baseURL` is in English. */
export function englishChosen(baseURL: string): { cookies: []; origins: { origin: string; localStorage: { name: string; value: string }[] }[] } {
  return { cookies: [], origins: [{ origin: new URL(baseURL).origin, localStorage: [{ name: LANGUAGE_KEY, value: "en" }] }] };
}
