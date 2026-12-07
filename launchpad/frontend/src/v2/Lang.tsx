import { useTranslation } from "react-i18next";

import { LANGUAGES, setLanguage, type Language } from "../lib/language";

/** Each language under its own name, so the switch reads the same whichever one is active. */
const NAMES: Record<Language, string> = { "zh-CN": "中文", en: "EN" };

/**
 * The console's only language switch (top bar of the console and of the sign-in pages). It
 * sets the one preference in `lib/language.ts`; Launchpad's pages and the data pages
 * (COA's) both follow it.
 */
export function V2Lang() {
  const { t, i18n } = useTranslation();
  const current = i18n.resolvedLanguage;
  return (
    <div className="v2-lang" role="group" aria-label={t("topbar.language")}>
      {LANGUAGES.map((language) => (
        <button
          key={language}
          type="button"
          lang={language}
          className={language === current ? "on" : ""}
          aria-pressed={language === current}
          onClick={() => setLanguage(language)}
        >
          {NAMES[language]}
        </button>
      ))}
    </div>
  );
}
