// @vitest-environment jsdom
import i18next from "i18next";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LANGUAGE_KEY } from "./lib/language";

describe("the console's i18next instance", () => {
  // test-setup.ts chooses English for the suite; these tests start from no choice
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    // Every test loads ./i18n afresh, but i18next itself stays one instance across module
    // resets: drop the handler the load before attached, or it would answer for this one.
    i18next.off("languageChanged");
    localStorage.clear();
    vi.restoreAllMocks();
    vi.resetModules();
  });

  it("starts in Simplified Chinese when no language was chosen, and says so on the document", async () => {
    document.documentElement.lang = "en";
    const { default: i18n } = await import("./i18n");
    expect(i18n.resolvedLanguage).toBe("zh-CN");
    expect(i18n.t("nav.memory")).toBe("记忆");
    expect(document.documentElement.lang).toBe("zh-CN");
  });

  it("does not follow the browser's language", async () => {
    vi.spyOn(navigator, "language", "get").mockReturnValue("en-US");
    vi.spyOn(navigator, "languages", "get").mockReturnValue(["en-US", "en"]);
    document.documentElement.lang = "en"; // nor what the page happens to declare
    const { default: i18n } = await import("./i18n");
    expect(i18n.resolvedLanguage).toBe("zh-CN");
  });

  it("starts in English when English was chosen", async () => {
    localStorage.setItem(LANGUAGE_KEY, "en");
    const { default: i18n } = await import("./i18n");
    expect(i18n.resolvedLanguage).toBe("en");
    expect(i18n.t("nav.memory")).toBe("Memory");
    expect(document.documentElement.lang).toBe("en");
  });

  it("ignores i18next's language-detector key", async () => {
    localStorage.setItem("i18nextLng", "en");
    const { default: i18n } = await import("./i18n");
    expect(i18n.resolvedLanguage).toBe("zh-CN");
  });

  it("follows the preference when it changes", async () => {
    const { default: i18n } = await import("./i18n");
    const { setLanguage } = await import("./lib/language");
    setLanguage("en");
    expect(i18n.resolvedLanguage).toBe("en");
    expect(document.documentElement.lang).toBe("en");
    setLanguage("zh-CN");
    expect(i18n.resolvedLanguage).toBe("zh-CN");
    expect(document.documentElement.lang).toBe("zh-CN");
  });

  it("writes a language set on i18next directly back to the preference", async () => {
    const { default: i18n } = await import("./i18n");
    const { readLanguage, subscribeLanguage } = await import("./lib/language");
    const heard = vi.fn();
    subscribeLanguage(heard);

    await i18n.changeLanguage("en");
    expect(readLanguage()).toBe("en");
    expect(localStorage.getItem(LANGUAGE_KEY)).toBe("en");
    expect(heard).toHaveBeenCalledTimes(1); // the data pages hear of it

    await i18n.changeLanguage("en"); // no change, no second round
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it("treats a language it does not have as Chinese", async () => {
    localStorage.setItem(LANGUAGE_KEY, "en");
    const { default: i18n } = await import("./i18n");
    await i18n.changeLanguage("ja");
    expect(i18n.resolvedLanguage).toBe("zh-CN");
    expect(i18n.t("nav.memory")).toBe("记忆");
    expect(document.documentElement.lang).toBe("zh-CN");
    expect(localStorage.getItem(LANGUAGE_KEY)).toBe("zh-CN");
  });
});
