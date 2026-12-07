// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { SystemPresets } from "./SystemPresets";

/**
 * `/agents/new` is the system presets and nothing else: a breadcrumb, a heading and the
 * cards. No creation wizard shares the page (no method cards, form or launch view, and none
 * of the requests those make when a page opens) — an agent is
 * created in the V2 wizard. The cards themselves are covered by `create/SystemPresetsPanel*.test.tsx`.
 */

const panel = vi.hoisted(() => ({ props: [] as Record<string, unknown>[] }));

vi.mock("./create/SystemPresetsPanel", () => ({
  SystemPresetsPanel: (props: { onDetails?: (id: string) => void }) => {
    panel.props.push(props);
    return (
      <button type="button" data-testid="panel-stub" onClick={() => props.onDetails?.("a-eval")}>
        cards
      </button>
    );
  },
}));

function Where() {
  const { pathname } = useLocation();
  return <div data-testid="where">{pathname}</div>;
}

const renderPage = () =>
  render(
    <MemoryRouter initialEntries={["/agents/new"]}>
      <Routes>
        <Route path="/agents/new" element={<SystemPresets />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  );

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});

beforeEach(() => {
  panel.props.length = 0;
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the system-presets page", () => {
  it("is a breadcrumb, a heading and the cards", () => {
    const { container } = renderPage();
    const crumb = screen.getByRole("navigation", { name: "Agent management breadcrumb" });
    expect(crumb.textContent).toBe("Agent Management / New");
    expect(crumb.querySelector("a")?.getAttribute("href")).toBe("/agents");
    expect(screen.getByRole("heading", { name: "SYSTEM PRESETS" })).toBeTruthy();
    expect(screen.getByTestId("panel-stub")).toBeTruthy();
    // nothing of the wizard: no step bar, no method cards, no form
    for (const selector of [".steps", ".methods", ".method", ".cfg-grid", "form", "input", "textarea", "select"]) {
      expect(container.querySelector(selector), selector).toBeNull();
    }
    // the only control on the page besides the cards is the breadcrumb's link
    expect(container.querySelectorAll("a, button")).toHaveLength(2);
  });

  it("asks the server for nothing itself", () => {
    const fetched = vi.fn();
    vi.stubGlobal("fetch", fetched);
    renderPage();
    expect(fetched).not.toHaveBeenCalled();
  });

  it("opens an installed preset's agent from its card", () => {
    renderPage();
    expect(Object.keys(panel.props[0])).toEqual(["onDetails"]);
    fireEvent.click(screen.getByTestId("panel-stub"));
    expect(screen.getByTestId("where").textContent).toBe("/agents/a-eval");
  });
});
