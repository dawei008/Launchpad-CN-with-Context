// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import "../i18n";
import {
  AccessWatchContext,
  type AccessWatchValue,
  AuthContext,
  type AuthContextValue,
} from "../auth/auth-context";
import en from "../locales/en/common.json";
import { AccessChangedNotice } from "./AccessChangedNotice";

/**
 * The line in the shell that says why the navigation and the page just changed: an
 * administrator changed what the account may do. It also asks the gate to read the account
 * again when the person moves to another page, so a grant needs no reload.
 */

const signedIn: AuthContextValue = {
  authRequired: true, username: "ada", userId: "u-1", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => false, logout: async () => undefined,
};

function tree(watch: Partial<AccessWatchValue>, auth: AuthContextValue = signedIn) {
  return (
    <MemoryRouter initialEntries={["/v2"]}>
      <AuthContext.Provider value={auth}>
        <AccessWatchContext.Provider value={{ accessChanged: 0, refreshAccess: () => undefined, ...watch }}>
          <AccessChangedNotice />
          <Go />
        </AccessWatchContext.Provider>
      </AuthContext.Provider>
    </MemoryRouter>
  );
}

function Go() {
  const navigate = useNavigate();
  return <button type="button" data-testid="go" onClick={() => navigate("/v2/chat")} />;
}

afterEach(cleanup);

describe("the access-changed notice", () => {
  it("is absent until the account's access changed, then stays until closed", () => {
    const view = render(tree({}));
    expect(screen.queryByTestId("v2-access-changed")).toBeNull();
    view.rerender(tree({ accessChanged: 1 }));
    expect(screen.getByTestId("v2-access-changed").textContent).toContain(en.auth.accessChanged);
    fireEvent.click(screen.getByTestId("v2-access-changed-ok"));
    expect(screen.queryByTestId("v2-access-changed")).toBeNull();
  });

  it("asks for the account to be read again on every move to another page", () => {
    const refreshAccess = vi.fn();
    render(tree({ refreshAccess }));
    expect(refreshAccess).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("go"));
    expect(refreshAccess).toHaveBeenCalledTimes(2);
    window.dispatchEvent(new Event("focus"));
    expect(refreshAccess).toHaveBeenCalledTimes(3);
  });

  it("asks nothing on a console without sign-in", () => {
    const refreshAccess = vi.fn();
    render(tree({ refreshAccess }, { ...signedIn, authRequired: false }));
    window.dispatchEvent(new Event("focus"));
    expect(refreshAccess).not.toHaveBeenCalled();
  });
});
