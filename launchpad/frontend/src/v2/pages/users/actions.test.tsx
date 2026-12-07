// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { type ConsoleUser, type UserPatchBody } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import { ToastContext } from "../../hooks";
import { useUserActions } from "./actions";
import { UserDetail } from "./UserDetail";
import { approvalPermissionChips, permissionChips } from "./common";
import { printedCodes } from "./printedCodes.testing";

/**
 * The approval dialog decides what a new account may do. A new account is a business
 * user: the dialog opens with no permission ticked, an approval that ticks nothing sends
 * no `permissions` at all (the server's defaults apply — everything that builds is off),
 * and only what the administrator ticked is sent, as an explicit grant.
 */

const sent: Array<{ id: string; body: UserPatchBody }> = [];
let listed: ConsoleUser[] = [];
// what `/api/users/stats` answers: the server's default validity window
let validDays = 90;

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      updateUser: (id: string, body: UserPatchBody) => {
        sent.push({ id, body });
        return Promise.resolve({});
      },
      listUsers: () => Promise.resolve({ items: listed, total: listed.length }),
      userStats: () => Promise.resolve({ valid_days: validDays }),
    },
  };
});

// the `policy` feature is on, so its chip is offered like the others
vi.mock("../../../lib/capabilities", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/capabilities")>();
  return { ...actual, useFeatures: () => ({ features: new Set(["policy"]), loading: false }) };
});

const pending = {
  id: "u-1", username: "newcomer", email: "newcomer@example.org", role: "member",
  status: "pending", state: "pending", workspaces: [], permissions: {},
} as unknown as ConsoleUser;

function Harness() {
  const actions = useUserActions(() => undefined);
  return (
    <>
      <button type="button" data-testid="open" onClick={() => actions.openApprove(pending)} />
      {actions.renderDialogs()}
    </>
  );
}

function open() {
  render(
    <ToastContext.Provider value={() => undefined}>
      <Harness />
    </ToastContext.Provider>,
  );
  fireEvent.click(screen.getByTestId("open"));
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  sent.length = 0;
  validDays = 90;
});
afterEach(cleanup);

describe("the approval dialog's permissions", () => {
  it("offers every building permission, none ticked", () => {
    open();
    const chips = approvalPermissionChips(true);
    expect(chips).toEqual([
      "agents.deploy", "agents.delete", "eval.run", "identity.manage",
      "memory.manage", "policy.manage",
    ]);
    for (const key of chips) {
      expect(screen.getByTestId(`v2-users-approve-perm-${key}`).getAttribute("aria-pressed")).toBe("false");
    }
    // a chip says what it grants; the permission's key is its tooltip, never its text
    for (const key of chips) {
      const chip = screen.getByTestId(`v2-users-approve-perm-${key}`);
      expect(chip.textContent).toBe(en.v2.users.perm[key.replace(".", "_") as keyof typeof en.v2.users.perm]);
      expect(chip.getAttribute("title")).toBe(key);
    }
    expect(printedCodes(screen.getByTestId("v2-users-approve-permissions").textContent)).toEqual([]);
    // consenting to a tool acting as oneself is a new account's default: not a decision here
    expect(screen.queryByTestId("v2-users-approve-perm-identity.grant")).toBeNull();
    expect(screen.queryByTestId("v2-users-approve-perm-agents.convert")).toBeNull();
  });

  it("an approval that ticks nothing sends no permissions: the account is a business user", async () => {
    open();
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ id: "u-1", body: { status: "active", workspace_ids: ["default"], extend_days: 90 } });
    expect("permissions" in sent[0].body).toBe(false);
  });

  it("sends exactly what was ticked, as explicit grants", async () => {
    open();
    fireEvent.click(screen.getByTestId("v2-users-approve-perm-agents.deploy"));
    fireEvent.click(screen.getByTestId("v2-users-approve-perm-eval.run"));
    fireEvent.click(screen.getByTestId("v2-users-approve-perm-identity.manage"));
    fireEvent.click(screen.getByTestId("v2-users-approve-perm-eval.run")); // changed their mind
    expect(screen.getByTestId("v2-users-approve-perm-agents.deploy").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({
      status: "active", workspace_ids: ["default"], extend_days: 90,
      permissions: { "agents.deploy": true, "identity.manage": true },
    });
  });

  it("starts unticked again for the next account", async () => {
    open();
    fireEvent.click(screen.getByTestId("v2-users-approve-perm-agents.deploy"));
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    fireEvent.click(screen.getByTestId("open"));
    expect(screen.getByTestId("v2-users-approve-perm-agents.deploy").getAttribute("aria-pressed")).toBe("false");
  });

  it("hides the policy chip while the policy feature is off, on both surfaces", () => {
    expect(approvalPermissionChips(false)).not.toContain("policy.manage");
    expect(permissionChips(false)).not.toContain("policy.manage");
    expect(permissionChips(true)).toContain("identity.grant");
  });
});

describe("the approval dialog's validity", () => {
  const days = () => (screen.getByTestId("v2-users-approve-days") as HTMLInputElement).value;

  it("shows 90 days and sends it", async () => {
    open();
    expect(days()).toBe("90");
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body.extend_days).toBe(90);
  });

  it("shows the server's own default when the deployment set another", async () => {
    validDays = 30;
    open();
    await waitFor(() => expect(days()).toBe("30"));
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body.extend_days).toBe(30);
  });

  it("sends what the administrator typed, and a late answer does not overwrite it", async () => {
    validDays = 30;
    open();
    fireEvent.change(screen.getByTestId("v2-users-approve-days"), { target: { value: "14" } });
    await Promise.resolve();
    await Promise.resolve();
    expect(days()).toBe("14");
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body.extend_days).toBe(14);
  });

  it("keeps what is sent inside what the server accepts, and starts at the default again", async () => {
    open();
    fireEvent.change(screen.getByTestId("v2-users-approve-days"), { target: { value: "99999" } });
    fireEvent.click(screen.getByTestId("v2-users-approve-ok"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body.extend_days).toBe(3650);
    fireEvent.click(screen.getByTestId("open"));
    expect(days()).toBe("90");
  });
});

describe("the account page's permission chips", () => {
  // what the server sends for a member approved without a word about permissions
  const businessUser = {
    ...pending, status: "active", state: "active", workspaces: ["default"],
    permissions: {
      "agents.deploy": false, "agents.delete": false, "agents.convert": false,
      "eval.run": false, "identity.manage": false, "identity.grant": true, "memory.manage": false,
      "policy.manage": false,
    },
  } as unknown as ConsoleUser;

  function openDetail(user: ConsoleUser) {
    listed = [user];
    render(
      <ToastContext.Provider value={() => undefined}>
        <MemoryRouter initialEntries={["/v2/users?view=detail&user=newcomer"]}>
          <UserDetail username="newcomer" />
        </MemoryRouter>
      </ToastContext.Provider>,
    );
  }

  it("shows a business user as holding only the consent permission", async () => {
    openDetail(businessUser);
    await waitFor(() => expect(screen.getByTestId("v2-users-perms")).toBeTruthy());
    const pressed = (key: string) => screen.getByTestId(`v2-users-perm-${key}`).getAttribute("aria-pressed");
    expect(pressed("identity.grant")).toBe("true");
    for (const key of approvalPermissionChips(true)) expect(pressed(key)).toBe("false");
  });

  it("prints no permission key and no role id anywhere on the page", async () => {
    openDetail(businessUser);
    await waitFor(() => expect(screen.getByTestId("v2-users-perms")).toBeTruthy());
    expect(printedCodes(document.body.textContent)).toEqual([]);
    // the key is still there for whoever needs it: on hover
    expect(screen.getByTestId("v2-users-perm-agents.deploy").getAttribute("title")).toBe("agents.deploy");
  });

  it("a key the row does not mention is shown as not granted", async () => {
    openDetail({ ...businessUser, permissions: {} } as unknown as ConsoleUser);
    await waitFor(() => expect(screen.getByTestId("v2-users-perms")).toBeTruthy());
    for (const key of permissionChips(true)) {
      expect(screen.getByTestId(`v2-users-perm-${key}`).getAttribute("aria-pressed")).toBe("false");
    }
  });

  it("a click grants exactly that key", async () => {
    openDetail(businessUser);
    await waitFor(() => expect(screen.getByTestId("v2-users-perm-agents.deploy")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-users-perm-agents.deploy"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({ permissions: { "agents.deploy": true } });
  });

  it("a click on a granted key takes exactly that key away", async () => {
    openDetail(businessUser);
    await waitFor(() => expect(screen.getByTestId("v2-users-perm-identity.grant")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-users-perm-identity.grant"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({ permissions: { "identity.grant": false } });
  });
});

describe("an administrator by the identity provider's group", () => {
  const byGroup = {
    id: "u-9", username: "boss", email: "boss@example.org", role: "admin", role_source: "idp_group",
    status: "active", state: "active", workspaces: [], permissions: {}, expires_at: null,
    days_remaining: null, created_at: "2026-12-01T08:00:00Z", last_login_at: null, login_count: 1,
  } as unknown as ConsoleUser;

  const detail = async (user: ConsoleUser) => {
    listed = [user];
    render(
      <MemoryRouter initialEntries={[`/v2/users?view=detail&user=${user.username}`]}>
        <ToastContext.Provider value={() => undefined}>
          <UserDetail username={user.username} />
        </ToastContext.Provider>
      </MemoryRouter>,
    );
    await screen.findByTestId("v2-users-role");
  };

  it("says where the role comes from, and offers no way to change the role or the validity", async () => {
    await detail(byGroup);
    expect(screen.getAllByTestId("v2-users-role-source")[0].textContent).toBe(en.v2.users.roleFromProvider);
    for (const id of ["v2-users-role-toggle", "v2-users-extend7", "v2-users-extend30", "v2-users-extend-custom"]) {
      expect(screen.getByTestId(id).hasAttribute("disabled")).toBe(true);
    }
    expect(screen.getByTestId("v2-users-validity").textContent).toContain(en.v2.users.roleFromProviderHint);
    // disabling and deleting the account stay the console's
    expect(screen.getByTestId("v2-users-detail-toggle").hasAttribute("disabled")).toBe(false);
    expect(screen.getByTestId("v2-users-detail-delete").hasAttribute("disabled")).toBe(false);
  });

  it("an administrator somebody promoted in the console keeps the controls", async () => {
    await detail({ ...byGroup, role_source: null } as ConsoleUser);
    expect(screen.queryByTestId("v2-users-role-source")).toBeNull();
    expect(screen.getByTestId("v2-users-role-toggle").hasAttribute("disabled")).toBe(false);
    expect(screen.getByTestId("v2-users-extend7").hasAttribute("disabled")).toBe(false);
  });
});
