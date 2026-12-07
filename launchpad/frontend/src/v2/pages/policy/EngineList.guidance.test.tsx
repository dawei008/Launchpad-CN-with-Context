// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { EngineList } from "./EngineList";

/**
 * With the permission the empty page is more than 「暂无策略引擎」 and one button: that an
 * engine decides nothing until it is attached, and that attaching is an administrator's,
 * is not left to the create dialog. The empty page says
 * the whole way: create, publish, attach — and whose step the last one is.
 */
let isAdmin = false;
vi.mock("../../../auth/auth-context", () => ({
  useAuth: () => ({ isAdmin, can: () => true }),
}));
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api, listPolicyEngines: vi.fn(async () => ({ engines: [] })) } };
});

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "zh-CN", resources: { "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

const mount = () =>
  render(
    <ToastContext.Provider value={() => undefined}>
      <MemoryRouter initialEntries={["/v2/policy"]}>
        <EngineList />
      </MemoryRouter>
    </ToastContext.Provider>,
  );

describe("工具策略 — the empty page", () => {
  it("a member with the permission reads the three steps and that attaching is an administrator's", async () => {
    isAdmin = false;
    mount();
    const guide = await screen.findByTestId("v2-policy-empty-guide");
    expect(guide.textContent).toContain("新建策略引擎");
    expect(guide.textContent).toContain("发布策略");
    expect(guide.textContent).toContain("附加到网关");
    expect(guide.textContent).toContain("附加之前，引擎不做任何判定");
    expect(guide.textContent).toContain("只有管理员可以");
    expect(guide.textContent).toContain("请联系管理员");
  });

  it("an administrator reads where to attach", async () => {
    isAdmin = true;
    mount();
    const guide = await screen.findByTestId("v2-policy-empty-guide");
    expect(guide.textContent).toContain("附加之前，引擎不做任何判定");
    expect(guide.textContent).toContain(zh.nav.gateway);
    expect(guide.textContent).not.toContain("请联系管理员");
  });
});
