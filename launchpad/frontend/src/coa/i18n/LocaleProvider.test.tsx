// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";
import React from "react";
import Pagination from "@cloudscape-design/components/pagination";
import { LANGUAGE_KEY, setLanguage } from "../../lib/language";
import { LocaleProvider, useAppI18n } from "./LocaleProvider";

function Probe() {
  const { locale, t } = useAppI18n();
  return (
    <div>
      <span data-testid="locale">{locale}</span>
      <span data-testid="app-copy">{t("Sources")}</span>
      {/* A Cloudscape component whose aria strings come from the provider. */}
      <Pagination currentPageIndex={1} pagesCount={3} />
    </div>
  );
}

function renderProbe() {
  return render(
    <LocaleProvider>
      <Probe />
    </LocaleProvider>,
  );
}

// The preference itself (default, storage key, browser language, unsupported
// values) is tested where it lives: src/lib/language.test.ts. Here: the data
// pages show that preference and nothing else.
describe("LocaleProvider", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("is Simplified Chinese when the reader never chose a language", () => {
    // No waitFor: both Cloudscape bundles are statically imported, so there is
    // no frame in which the strings are empty while a chunk loads.
    renderProbe();
    expect(screen.getByTestId("locale")).toHaveTextContent("zh-CN");
    expect(screen.getByTestId("app-copy")).toHaveTextContent("数据源");
    expect(screen.getByLabelText("下一页")).toBeInTheDocument();
  });

  it("is Chinese whatever the browser's language", () => {
    const language = vi.spyOn(navigator, "language", "get");
    for (const browser of ["en-US", "ja-JP", "fr-FR", "zh-TW"]) {
      language.mockReturnValue(browser);
      const { unmount } = renderProbe();
      expect(screen.getByTestId("locale"), browser).toHaveTextContent("zh-CN");
      unmount();
    }
    language.mockRestore();
  });

  it("shows the console's stored choice on the first render, with no Chinese frame", () => {
    window.localStorage.setItem(LANGUAGE_KEY, "en");
    renderProbe();
    expect(screen.getByTestId("locale")).toHaveTextContent("en");
    expect(screen.getByTestId("app-copy")).toHaveTextContent("Sources");
    expect(screen.getByLabelText("Next page")).toBeInTheDocument();
    expect(screen.queryByLabelText("下一页")).toBeNull();
  });

  it("is Chinese when the stored value is not a language of the console, such as a leftover Japanese preference", () => {
    for (const stored of ["ja", "klingon", "zh", ""]) {
      window.localStorage.setItem(LANGUAGE_KEY, stored);
      const { unmount } = renderProbe();
      expect(screen.getByTestId("locale"), stored).toHaveTextContent("zh-CN");
      unmount();
    }
  });

  it("does not read upstream's own locale key", () => {
    window.localStorage.setItem("scl.locale", "en");
    renderProbe();
    expect(screen.getByTestId("locale")).toHaveTextContent("zh-CN");
  });

  it("follows the console's switch: app copy and Cloudscape strings change in the same update", () => {
    renderProbe();

    act(() => setLanguage("en"));
    // No waitFor: nothing is loaded on demand.
    expect(screen.getByTestId("locale")).toHaveTextContent("en");
    expect(screen.getByTestId("app-copy")).toHaveTextContent("Sources");
    expect(screen.getByLabelText("Next page")).toBeInTheDocument();

    act(() => setLanguage("zh-CN"));
    expect(screen.getByTestId("locale")).toHaveTextContent("zh-CN");
    expect(screen.getByTestId("app-copy")).toHaveTextContent("数据源");
    expect(screen.getByLabelText("下一页")).toBeInTheDocument();
  });

  it("keeps following the switch when the choice cannot be stored", () => {
    const setItem = vi
      .spyOn(window.localStorage, "setItem")
      .mockImplementation(() => {
        throw new Error("storage disabled");
      });
    renderProbe();

    act(() => setLanguage("en"));
    expect(screen.getByTestId("locale")).toHaveTextContent("en");
    expect(screen.getByLabelText("Next page")).toBeInTheDocument();

    // vitest 4's bulk restore does not undo a spy on happy-dom's localStorage
    // Proxy, so restore this one directly; then leave no unsaved choice behind.
    setItem.mockRestore();
    act(() => setLanguage("zh-CN"));
  });

  it("offers the pages no way to set a language", () => {
    function Keys() {
      return <span data-testid="keys">{Object.keys(useAppI18n()).sort().join(",")}</span>;
    }
    render(
      <LocaleProvider>
        <Keys />
      </LocaleProvider>,
    );
    expect(screen.getByTestId("keys")).toHaveTextContent("locale,rich,t");
  });

  it("does not remount the subtree when the language changes", () => {
    // A child with local state: if the provider changed the element type at
    // the subtree root on a language change, this state would reset to 0.
    function Counter() {
      const [n, setN] = React.useState(0);
      return (
        <button data-testid="counter" onClick={() => setN((v) => v + 1)}>
          {n}
        </button>
      );
    }
    render(
      <LocaleProvider>
        <Counter />
        <Probe />
      </LocaleProvider>,
    );
    act(() => {
      screen.getByTestId("counter").click();
    });
    expect(screen.getByTestId("counter")).toHaveTextContent("1");

    act(() => setLanguage("en"));
    expect(screen.getByLabelText("Next page")).toBeInTheDocument();
    expect(screen.getByTestId("counter")).toHaveTextContent("1");
  });
});
