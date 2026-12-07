// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AuthContext } from "../../../auth/auth-context";
import en from "../../../locales/en/common.json";
import { GatewayList } from "./GatewayList";

/**
 * The gateway list is the environment's. The cloud account's other gateways are sent to an
 * administrator only, and shown in a section of their own that says they are not part of
 * the workspace — never among the workspace's gateways, and never to a member.
 */
const OWN = {
  id: "gw-own", arn: "arn:own", name: "launchpad-gw-t1", description: "", status: "READY", status_reasons: [],
  protocol_type: "MCP", authorizer_type: "AWS_IAM", url: null, role_arn: null, managed: true, origin: "environment",
  target_count: 1, targets: [], attachability: { attachable: true, reason: null, auth_type: "aws_iam" },
  policy_test_available: true, updated_at: null,
};
const OTHER = {
  id: "gw-other", name: "another-environment-gw", description: "", status: "READY", updated_at: null,
  protocol_type: "MCP", authorizer_type: null, managed: false,
};
const list = vi.fn();
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api, listGovernanceGateways: (...args: unknown[]) => list(...args) } };
});

function open(isAdmin: boolean) {
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "someone", userId: "u-1", role: isAdmin ? "admin" : "member", email: null,
        accountExpiresAt: null, isAdmin, can: () => true, logout: async () => undefined,
      }}
    >
      <MemoryRouter>
        <GatewayList />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
afterEach(() => {
  cleanup();
  list.mockReset();
});

describe("the gateway list", () => {
  it("shows an administrator the account's other gateways apart, with what they are", async () => {
    list.mockResolvedValue({ gateways: [OWN], unmanaged_gateways: [OTHER] });
    open(true);
    expect(await screen.findByTestId("v2-governance-gw-gw-own")).toBeTruthy();
    const others = screen.getByTestId("v2-governance-other-gateways");
    expect(others.textContent).toContain("another-environment-gw");
    expect(screen.getByTestId("v2-governance-gateways").textContent).not.toContain("another-environment-gw");
    expect(screen.getByText(en.v2.governance.othersTitle)).toBeTruthy();
    expect(screen.getByText(en.v2.governance.othersNote)).toBeTruthy();
  });

  it("shows a member the workspace's gateways and nothing of the account", async () => {
    // the server sends a member an empty list; the page would not draw it either
    list.mockResolvedValue({ gateways: [OWN], unmanaged_gateways: [OTHER] });
    open(false);
    expect(await screen.findByTestId("v2-governance-gw-gw-own")).toBeTruthy();
    expect(screen.queryByTestId("v2-governance-other-gateways")).toBeNull();
    expect(document.body.textContent).not.toContain("another-environment-gw");
    expect(screen.queryByText(en.v2.governance.othersTitle)).toBeNull();
  });
});
