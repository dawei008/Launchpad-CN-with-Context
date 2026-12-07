// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AuthContext } from "../../auth/auth-context";
import type { AgentPermission } from "../../lib/api";
import en from "../../locales/en/common.json";
import { V2Connections } from "./Connections";

/**
 * The outbound-credentials entry is listed for `identity.manage` and for `identity.grant`,
 * the one permission a business user holds. For the latter the page is "my authorizations"
 * and nothing else, whatever the address asks for.
 */
vi.mock("./connections/ConnectionList", () => ({ ConnectionList: () => <div data-testid="credentials" /> }));
vi.mock("./connections/GatewayTargets", () => ({ GatewayTargets: () => <div data-testid="targets" /> }));
vi.mock("./connections/MyGrants", () => ({ MyGrants: () => <div data-testid="mine" /> }));
vi.mock("./videos/ModuleDemo", () => ({ ModuleDemoButton: () => null }));

function open(granted: AgentPermission[], at: string) {
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "someone", userId: "u-1", role: "member", email: null, accountExpiresAt: null,
        isAdmin: false, can: (permission) => granted.includes(permission), logout: async () => undefined,
      }}
    >
      <MemoryRouter initialEntries={[at]}>
        <V2Connections />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}
const shown = () => ["credentials", "targets", "mine"].filter((id) => screen.queryByTestId(id));

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
afterEach(cleanup);

describe("the outbound-credentials page by permission", () => {
  it.each(["/v2/connections", "/v2/connections?view=targets", "/v2/connections?view=mine"])(
    "a business user at %s gets their own authorizations, no tabs",
    (at) => {
      open(["identity.grant"], at);
      expect(shown()).toEqual(["mine"]);
      expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("My authorizations");
      expect(screen.queryByText("Gateway targets")).toBeNull();
      expect(screen.queryByText("Credentials")).toBeNull();
    },
  );

  it.each([
    ["/v2/connections", "credentials"],
    ["/v2/connections?view=targets", "targets"],
    ["/v2/connections?view=mine", "mine"],
  ])("a member who manages credentials at %s gets the %s tab of three", (at, tab) => {
    open(["identity.grant", "identity.manage"], at);
    expect(shown()).toEqual([tab]);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Outbound credentials");
    for (const label of ["Credentials", "Gateway targets", "My authorizations"]) expect(screen.getByText(label)).toBeTruthy();
  });
});
