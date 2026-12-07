// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DEFAULT_LANGUAGE, isLanguage, LANGUAGE_KEY, LANGUAGES, readLanguage, setLanguage, subscribeLanguage } from "./language";

describe("the console's language preference", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it("offers Simplified Chinese first, then English, and nothing else", () => {
    expect(LANGUAGES).toEqual(["zh-CN", "en"]);
    expect(DEFAULT_LANGUAGE).toBe("zh-CN");
    expect(isLanguage("zh-CN")).toBe(true);
    expect(isLanguage("en")).toBe(true);
    for (const other of ["ja", "zh", "zh-TW", "en-US", "", null, undefined]) expect(isLanguage(other), String(other)).toBe(false);
  });

  it("is Chinese when nothing was chosen, whatever the browser's language", () => {
    const language = vi.spyOn(navigator, "language", "get");
    const languages = vi.spyOn(navigator, "languages", "get");
    for (const browser of ["en-US", "ja-JP", "fr-FR", "zh-TW"]) {
      language.mockReturnValue(browser);
      languages.mockReturnValue([browser]);
      expect(readLanguage(), browser).toBe("zh-CN");
    }
  });

  it("is the stored choice", () => {
    localStorage.setItem(LANGUAGE_KEY, "en");
    expect(readLanguage()).toBe("en");
  });

  it("is Chinese when the stored value is not one of the two languages", () => {
    for (const stored of ["ja", "klingon", "zh", "EN", ""]) {
      localStorage.setItem(LANGUAGE_KEY, stored);
      expect(readLanguage(), stored).toBe("zh-CN");
    }
  });

  it("keeps the choice under one key and reads neither i18next's default key nor upstream's key for the data pages", () => {
    localStorage.setItem("i18nextLng", "en"); // i18next's default key
    localStorage.setItem("scl.locale", "en"); // upstream's key for the data pages
    expect(readLanguage()).toBe("zh-CN");

    setLanguage("en");
    expect(localStorage.getItem(LANGUAGE_KEY)).toBe("en");
    expect(LANGUAGE_KEY).toBe("console.language");
    expect(readLanguage()).toBe("en");
  });

  it("tells every subscriber about a choice, until it unsubscribes", () => {
    const first = vi.fn();
    const second = vi.fn();
    const stopFirst = subscribeLanguage(first);
    subscribeLanguage(second);

    setLanguage("en");
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    stopFirst();
    setLanguage("zh-CN");
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(2);
  });

  it("holds a choice for the page when storage refuses it, and is Chinese when storage cannot be read", () => {
    const getItem = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage disabled");
    });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("storage disabled");
    });
    expect(readLanguage()).toBe("zh-CN");

    const listener = vi.fn();
    const stop = subscribeLanguage(listener);
    setLanguage("en");
    expect(listener).toHaveBeenCalledTimes(1);
    expect(readLanguage()).toBe("en");

    stop();
    getItem.mockRestore();
    setItem.mockRestore();
    setLanguage("zh-CN"); // a stored choice replaces the unsaved one
    expect(readLanguage()).toBe("zh-CN");
  });
});
