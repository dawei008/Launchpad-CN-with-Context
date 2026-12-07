// The two products share one language: the switch in the console's top bar changes
// Launchpad's own pages (i18next) and the data pages, which are COA's (their own
// catalogue, Cloudscape's strings) in the same update, and one key remembers the choice.
import "@testing-library/jest-dom/vitest";
import Pagination from "@cloudscape-design/components/pagination";
import { act, cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { useTranslation } from "react-i18next";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** The console as a page load finds it: every module evaluated afresh against what is stored. */
async function openConsole() {
  vi.resetModules();
  await import("../i18n");
  const { V2Lang } = await import("../v2/Lang");
  const { LocaleProvider, useAppI18n } = await import("../coa/i18n/LocaleProvider");

  function LaunchpadPage() {
    const { t } = useTranslation();
    return <h1 data-testid="launchpad-page">{t("nav.memory")}</h1>;
  }
  function DataPage() {
    const { t } = useAppI18n();
    return (
      <div>
        <h1 data-testid="data-page">{t("Sources")}</h1>
        <Pagination currentPageIndex={1} pagesCount={3} />
      </div>
    );
  }
  return render(
    <>
      <V2Lang />
      <LaunchpadPage />
      <LocaleProvider>
        <DataPage />
      </LocaleProvider>
    </>,
  );
}

const shown = () => ({
  launchpad: screen.getByTestId("launchpad-page").textContent,
  data: screen.getByTestId("data-page").textContent,
  cloudscape: screen.queryByLabelText("下一页") ? "下一页" : screen.queryByLabelText("Next page") ? "Next page" : null,
  document: document.documentElement.lang,
  pressed: screen.getAllByRole("button", { pressed: true }).map((b) => b.textContent),
});
const CHINESE = { launchpad: "记忆", data: "数据源", cloudscape: "下一页", document: "zh-CN", pressed: ["中文"] };
const ENGLISH = { launchpad: "Memory", data: "Sources", cloudscape: "Next page", document: "en", pressed: ["EN"] };
const stored = () => Object.fromEntries(Object.keys(window.localStorage).map((k) => [k, window.localStorage.getItem(k)]));

describe("one language for the console and the data pages", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => {
    cleanup();
    // i18next stays one instance across module resets: drop the handler this load attached
    i18next.off("languageChanged");
    vi.restoreAllMocks();
  });

  it("is Simplified Chinese on both sides when nothing was chosen, whatever the browser says", async () => {
    vi.spyOn(navigator, "language", "get").mockReturnValue("en-US");
    vi.spyOn(navigator, "languages", "get").mockReturnValue(["en-US", "en"]);
    await openConsole();
    expect(shown()).toEqual(CHINESE);
    expect(stored()).toEqual({}); // showing the default writes nothing
  });

  it("has one switch, and it changes both sides at once, there and back", async () => {
    await openConsole();
    expect(screen.getAllByRole("group", { name: "界面语言" })).toHaveLength(1);

    act(() => screen.getByRole("button", { name: "EN" }).click());
    expect(shown()).toEqual(ENGLISH);
    expect(screen.getByRole("group", { name: "Interface language" })).toBeInTheDocument();

    act(() => screen.getByRole("button", { name: "中文" }).click());
    expect(shown()).toEqual(CHINESE);
  });

  it("remembers the choice under one key, and the next page load shows it on both sides from the first render", async () => {
    const first = await openConsole();
    act(() => screen.getByRole("button", { name: "EN" }).click());
    expect(stored()).toEqual({ "console.language": "en" });
    first.unmount();
    i18next.off("languageChanged");

    await openConsole();
    expect(shown()).toEqual(ENGLISH);
  });

  it("reads neither i18next's default key nor upstream's key for the data pages", async () => {
    window.localStorage.setItem("i18nextLng", "en"); // i18next's default key
    window.localStorage.setItem("scl.locale", "en"); // upstream's key for the data pages
    await openConsole();
    expect(shown()).toEqual(CHINESE);
  });

  it("changes the data pages when a Launchpad page sets the language on i18next directly", async () => {
    await openConsole();
    await act(async () => {
      await i18next.changeLanguage("en");
    });
    expect(shown()).toEqual(ENGLISH);
    expect(stored()).toEqual({ "console.language": "en" });
  });
});
