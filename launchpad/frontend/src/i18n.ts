import i18n from "i18next";
import { initReactI18next } from "react-i18next";

import { DEFAULT_LANGUAGE, isLanguage, LANGUAGES, readLanguage, setLanguage, subscribeLanguage } from "./lib/language";
import en from "./locales/en/common.json";
import zhCN from "./locales/zh-CN/common.json";

i18n.use(initReactI18next).init({
  resources: {
    en: { common: en },
    "zh-CN": { common: zhCN },
  },
  // The console's one language preference (lib/language.ts): Simplified Chinese unless the
  // reader chose English. Nothing is detected from the browser.
  lng: readLanguage(),
  supportedLngs: [...LANGUAGES],
  // A language code that is not one of the two is Chinese; a key the Chinese catalogue
  // lacks reads in English rather than as its key (the catalogue test keeps the two aligned).
  fallbackLng: [DEFAULT_LANGUAGE, "en"],
  defaultNS: "common",
  interpolation: { escapeValue: false },
});

// The preference leads and i18next follows...
subscribeLanguage(() => {
  const wanted = readLanguage();
  if (i18n.language !== wanted) void i18n.changeLanguage(wanted);
});

// ...and a language set on i18next directly is written back, so the two cannot drift apart
// and the data pages (which read the preference, not i18next) change with it. index.html
// cannot know the language; the document says it from the first render on (it decides,
// among other things, which font a Chinese character falls back to) and after every switch.
if (typeof document !== "undefined") {
  document.documentElement.lang = i18n.resolvedLanguage ?? i18n.language;
}
i18n.on("languageChanged", (lng) => {
  const language = isLanguage(lng) ? lng : DEFAULT_LANGUAGE;
  if (typeof document !== "undefined") document.documentElement.lang = language;
  if (readLanguage() !== language) setLanguage(language);
});

export default i18n;
