import "@testing-library/jest-dom/vitest";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import { AUTH_UNAUTHORIZED_EVENT } from "../lib/api";
import { SESSION_LOST_EVENT, useUser } from "../coa/auth";
import { CoaSession } from "./CoaSession";

vi.mock("react-i18next", async (original) => ({
  ...(await original<typeof import("react-i18next")>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "zh-CN" } }),
}));

const logout = vi.fn(async () => undefined);
const SESSION: AuthContextValue = {
  authRequired: true,
  username: "ada",
  userId: "usr_0001",
  role: "member",
  email: "ada@example.com",
  accountExpiresAt: null,
  isAdmin: false,
  can: () => false,
  logout,
};

function Page() {
  const { user, logout: out } = useUser();
  return (
    <button type="button" data-testid="page" onClick={() => void out()}>
      {JSON.stringify(user)}
    </button>
  );
}

function renderAs(session: Partial<AuthContextValue>) {
  return render(
    <AuthContext.Provider value={{ ...SESSION, ...session }}>
      <CoaSession>
        <Page />
      </CoaSession>
    </AuthContext.Provider>,
  );
}

describe("CoaSession: the data pages belong to the console's session", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    window.sessionStorage.clear();
    window.localStorage.clear();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows the pages to the person the console is signed in as, with no round trip anywhere", () => {
    renderAs({});
    expect(screen.getByTestId("page")).toHaveTextContent(
      JSON.stringify({ userid: "usr_0001", name: "ada", email: "ada@example.com", groups: [] }),
    );
    expect(fetchMock).not.toHaveBeenCalled();
    expect(window.sessionStorage.length).toBe(0);
    expect(window.localStorage.length).toBe(0);
  });

  it("gives the pages the console's own sign-out", () => {
    renderAs({});
    screen.getByTestId("page").click();
    expect(logout).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the built-in administrator", { userId: null, username: "admin", role: "admin" as const, isAdmin: true }],
    ["a console without sign-in", { userId: null, username: null, authRequired: false }],
  ])("says that %s cannot use the data pages, and loads nothing", (_who, session) => {
    renderAs(session);
    expect(screen.getByTestId("coa-no-identity")).toHaveTextContent("v2.coa.noIdentity");
    expect(screen.queryByTestId("page")).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a session the data requests found ended is told the way the console's own client tells it", () => {
    expect(SESSION_LOST_EVENT).toBe(AUTH_UNAUTHORIZED_EVENT);
  });
});
