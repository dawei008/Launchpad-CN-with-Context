// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The two pages that list and make grants, for an account without an e-mail address.
 * The data service knows such an account by the address the identity provider made up
 * (`<login name>@platform.invalid`). The pages send and match that address and never
 * show it: a reader sees the login name, and a login name can be typed where an
 * address is asked for.
 */
import React from "react";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { IdentityPage } from "./IdentityPage";
import { NamespacePermissions } from "./NamespacePermissions";

const MADE_UP = "platform.invalid";

const grants = vi.hoisted(() => [
  {
    grantId: "g1",
    namespaceId: "ns-1",
    principalType: "User",
    principalId: "zhang-san@platform.invalid",
    role: "namespace-owner",
    grantedBy: "admin@platform.invalid",
    grantedAt: "2026-01-01T00:00:00Z",
  },
  {
    grantId: "g2",
    namespaceId: "ns-1",
    principalType: "User",
    principalId: "li.si@corp.example",
    role: "namespace-owner",
    grantedBy: "ops@corp.example",
    grantedAt: "2026-01-01T00:00:00Z",
  },
  {
    grantId: "g3",
    namespaceId: "ns-1",
    principalType: "Group",
    principalId: "data-team",
    role: "namespace-owner",
    grantedBy: "admin@platform.invalid",
    grantedAt: "2026-01-01T00:00:00Z",
  },
]);
const listed = vi.hoisted(() => ({
  isLoading: false,
  error: null,
  fetchNextPage: () => Promise.resolve(),
  hasNextPage: false,
  isFetchingNextPage: false,
  isFetching: false,
  refetch: () => undefined,
}));
const roles = vi.hoisted(() => [
  { roleId: "namespace-owner", name: "Namespace Owner", description: "", scope: "NAMESPACE", isBuiltIn: true },
  { roleId: "platform-viewer", name: "Platform Viewer", description: "", scope: "PLATFORM", isBuiltIn: true },
]);
const created = vi.hoisted(() => ({ namespace: vi.fn(), platform: vi.fn(), byLogin: vi.fn() }));
const directory = vi.hoisted(() => ({ known: false, loading: false }));
// grants a test adds to the list (both pages list the same ones)
const extra = vi.hoisted(() => ({ grants: [] as Array<Record<string, string>> }));

vi.mock("../api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: { namespace: { namespaceId: "ns-1", name: "sales", displayName: "Sales" } },
    isLoading: false,
    error: null,
  }),
}));
vi.mock("../api-hooks/use-list-namespace-roles", () => ({
  useListNamespaceRoles: () => ({ data: { roles }, isLoading: false, error: null }),
}));
vi.mock("../api-hooks/use-list-namespace-grants", () => ({
  useListNamespaceGrants: () => ({ ...listed, data: { pages: [{ grants: [...grants, ...extra.grants] }] } }),
}));
vi.mock("../api-hooks/use-create-grant", () => ({
  useCreateGrant: () => ({ mutate: created.namespace, isPending: false }),
}));
// the console's back end: a login name, looked up there and granted as the caller
vi.mock("../api-hooks/use-grant-by-login", () => ({
  useGrantByLogin: () => ({ mutate: created.byLogin, isPending: false }),
}));
vi.mock("../api-hooks/use-delete-grant", () => ({
  useDeleteGrant: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn().mockRejectedValue(new Error("no")),
    isPending: false,
  }),
}));
vi.mock("../api-hooks/use-list-platform-roles", () => ({
  useListPlatformRoles: () => ({ data: { roles }, isLoading: false }),
}));
vi.mock("../api-hooks/use-list-platform-grants", () => ({
  useListPlatformGrants: () => ({ ...listed, data: { pages: [{ grants: [...grants, ...extra.grants] }] } }),
}));
vi.mock("../api-hooks/use-create-platform-grant", () => ({
  useCreatePlatformGrant: () => ({ mutate: created.platform, isPending: false }),
}));
vi.mock("../api-hooks/use-delete-platform-grant", () => ({
  useDeletePlatformGrant: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn().mockRejectedValue(new Error("no")),
    isPending: false,
  }),
}));
// The console's account list: a console administrator reads it, nobody else.
vi.mock("../api-hooks/use-console-accounts", () => ({
  useConsoleAccounts: () => ({
    known: directory.known,
    isLoading: directory.loading,
    // the ACTIVE accounts by login name: "lisi" has a mailbox, "zhang-san" has none
    principalOf: (login: string) =>
      directory.known
        ? { lisi: "li.si@corp.example", "zhang-san": "zhang-san@platform.invalid" }[login.trim().toLowerCase()]
        : undefined,
    loginOf: (principal: string | undefined) =>
      directory.known
        ? { "zhang-san@platform.invalid": "zhang-san", "li.si@corp.example": "lisi" }[principal ?? ""]
        : undefined,
  }),
}));

const pages = {
  "a data domain's permissions": () =>
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/namespaces/ns-1/permissions"]}>
          <Routes>
            <Route path="/namespaces/:namespaceId/permissions" element={<NamespacePermissions />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  "the platform roles": () =>
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <IdentityPage />
        </MemoryRouter>
      </QueryClientProvider>,
    ),
} as const;
const each = Object.entries(pages) as Array<[keyof typeof pages, () => unknown]>;

const row = (text: string) => screen.getByText(text).closest("tr")!;
const dialog = () => createWrapper(document.body).findModal()!;

async function grantTo(typed: string, role: string) {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /grant access/i }));
  const content = dialog().findContent();
  await user.type(content.findAllInputs()[0]!.findNativeInput().getElement(), typed);
  const select = content.findAllSelects()[1]!;
  act(() => select.openDropdown());
  act(() => select.selectOptionByValue(role));
  await user.click(screen.getByRole("button", { name: "Grant" }));
}

beforeEach(() => {
  created.namespace.mockClear();
  created.platform.mockClear();
  created.byLogin.mockReset();
  directory.known = false;
  directory.loading = false;
  extra.grants = [];
});

/** Each page's grant request and a role it offers. */
const granting = {
  "a data domain's permissions": { sent: () => created.namespace, role: "namespace-owner" },
  "the platform roles": { sent: () => created.platform, role: "platform-viewer" },
} as const;

describe.each(each)("%s, for an account without an e-mail address", (_name, open) => {
  it("lists the person by login name and never shows the made-up address", () => {
    open();
    expect(within(row("zhang-san")).getByText("admin")).toBeInTheDocument();
    // somebody with a mailbox is listed by it, and a group by its name
    expect(row("li.si@corp.example")).toBeInTheDocument();
    expect(screen.getByText("data-team")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(MADE_UP);
  });

  it("names the person the same way before revoking and when a revoke fails", async () => {
    open();
    const user = userEvent.setup();
    expect(screen.getByRole("checkbox", { name: "Select grant for zhang-san" })).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Select grant for zhang-san" }));
    const revoke = (inDialog: boolean) =>
      screen
        .getAllByRole("button", { name: "Revoke" })
        .find((button) => Boolean(button.closest('[role="dialog"]')) === inDialog)!;
    await user.click(revoke(false));
    expect(revoke(true).closest('[role="dialog"]')!.textContent).toContain("zhang-san (");
    await user.click(revoke(true));
    expect(await screen.findByText(/Failed to revoke 1 of 1: zhang-san$/)).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(MADE_UP);
  });
});

describe("granting on a data domain where the console's accounts cannot be read", () => {
  it("takes any account's login name, and says so", async () => {
    pages["a data domain's permissions"]();
    await userEvent.setup().click(screen.getByRole("button", { name: /grant access/i }));
    expect(screen.getByText("E-mail or login name")).toBeInTheDocument();
    expect(
      screen.getByText("The person's e-mail address, or the name they sign in to the console with."),
    ).toBeInTheDocument();
  });

  it("sends a login name to the console, which finds the account's principal", async () => {
    pages["a data domain's permissions"]();
    await grantTo(" Wang-Wu ", "namespace-owner");
    expect(created.namespace).not.toHaveBeenCalled();
    expect(created.byLogin.mock.calls[0]![0]).toEqual({
      namespaceId: "ns-1",
      body: { login: "Wang-Wu", role: "namespace-owner" },
    });
  });

  it("sends the restrictions with the login name", async () => {
    pages["a data domain's permissions"]();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /grant access/i }));
    await user.type(screen.getByRole("textbox", { name: "Table allowlist" }), "orders{Enter}");
    const content = dialog().findContent();
    await user.type(content.findAllInputs()[0]!.findNativeInput().getElement(), "lisi");
    const select = content.findAllSelects()[1]!;
    act(() => select.openDropdown());
    act(() => select.selectOptionByValue("namespace-owner"));
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(created.byLogin.mock.calls[0]![0].body).toEqual({
      login: "lisi",
      role: "namespace-owner",
      table_allowlist: ["orders"],
    });
  });

  it.each([
    ["data_grants.login_unknown", /^No active console account has the login name wang-wu\./],
    ["data_grants.rate_limited", /^Too many grants by login name in a short time\./],
    ["data_grants.sign_in_again", /^Sign in to the console again, then grant once more\.$/],
    ["data_grants.refused", /^Access denied$/],
  ])("says why when the console answers %s", async (code, said) => {
    created.byLogin.mockImplementation((_input, { onError }) =>
      onError({ code, message: "Access denied" }),
    );
    pages["a data domain's permissions"]();
    await grantTo("wang-wu", "namespace-owner");
    expect(await screen.findByText(said)).toBeInTheDocument();
  });

  it.each(["wang.wu@corp.example", "wang-wu@platform.invalid"])("sends the address %s as typed", async (address) => {
    pages["a data domain's permissions"]();
    await grantTo(address, "namespace-owner");
    expect(created.namespace.mock.calls[0]![0].body.principalId).toBe(address);
  });

  it("grants nothing for what is neither", async () => {
    pages["a data domain's permissions"]();
    await grantTo("wang wu", "namespace-owner");
    expect(created.namespace).not.toHaveBeenCalled();
    expect(created.byLogin).not.toHaveBeenCalled();
    expect(screen.getByText("Enter an e-mail address or a login name.")).toBeInTheDocument();
  });
});

describe("the platform roles", () => {
  it("a console administrator reads the login name alone for an account without a mailbox", () => {
    directory.known = true;
    pages["the platform roles"]();
    const logins = screen.getAllByTestId("member-login").map((cell) => cell.textContent);
    expect(logins).toEqual(["zhang-san", "lisi"]);
    // the address of somebody who has one stays under the login name
    expect(within(row("lisi")).getByText("li.si@corp.example")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(MADE_UP);
  });

  it("where the account list cannot be read, a login name stands for an account without a mailbox", async () => {
    pages["the platform roles"]();
    await grantTo("wang-wu", "platform-viewer");
    expect(created.platform.mock.calls[0]![0].body).toMatchObject({
      principalType: "User",
      principalId: "wang-wu@platform.invalid",
    });
  });
});

describe.each(each)("%s, granting by login name where the console's accounts can be read", (name, open) => {
  const { sent, role } = granting[name];

  it("asks for the login name", async () => {
    directory.known = true;
    open();
    await userEvent.setup().click(screen.getByRole("button", { name: /grant access/i }));
    expect(screen.getByText("Login name")).toBeInTheDocument();
    expect(screen.getByText("The name this person signs in to the console with.")).toBeInTheDocument();
  });

  it("sends the principal of the account with that login name, its e-mail address", async () => {
    directory.known = true;
    open();
    await grantTo("LiSi", role);
    expect(created.byLogin).not.toHaveBeenCalled();
    expect(sent().mock.calls[0]![0].body).toMatchObject({
      principalType: "User",
      principalId: "li.si@corp.example",
    });
  });

  it("sends the made-up address of an account without one", async () => {
    directory.known = true;
    open();
    await grantTo("zhang-san", role);
    expect(sent().mock.calls[0]![0].body.principalId).toBe("zhang-san@platform.invalid");
  });

  it("grants nothing for a login name no active account has", async () => {
    directory.known = true;
    open();
    await grantTo("wang-wu", role);
    expect(sent()).not.toHaveBeenCalled();
    expect(screen.getByText(/^No active console account has the login name wang-wu\./)).toBeInTheDocument();
  });
});

describe.each(each)("%s, while the console's accounts are being read", (name, open) => {
  const { sent, role } = granting[name];

  it("grants nothing for a login name, which the list may give another principal", async () => {
    directory.loading = true;
    open();
    await grantTo("lisi", role);
    expect(sent()).not.toHaveBeenCalled();
    expect(screen.getByText("Reading the console's accounts. Try again in a moment.")).toBeInTheDocument();
  });

  it("still takes an address", async () => {
    directory.loading = true;
    open();
    await grantTo("li.si@corp.example", role);
    expect(sent().mock.calls[0]![0].body.principalId).toBe("li.si@corp.example");
  });
});

describe.each(each)("%s, the same as the other page", (name, open) => {
  const { sent, role } = granting[name];

  it("takes a group name with spaces around it, without them", async () => {
    open();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /grant access/i }));
    const content = dialog().findContent();
    const kind = content.findAllSelects()[0]!;
    act(() => kind.openDropdown());
    act(() => kind.selectOptionByValue("Group"));
    await user.type(content.findAllInputs()[0]!.findNativeInput().getElement(), "  lead ");
    const roles = content.findAllSelects()[1]!;
    act(() => roles.openDropdown());
    act(() => roles.selectOptionByValue(role));
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(sent().mock.calls[0]![0].body).toMatchObject({ principalType: "Group", principalId: "lead" });
  });

  it("counts one match in the singular", async () => {
    open();
    await userEvent.setup().type(screen.getByRole("searchbox", { name: "Filter members" }), "data-team");
    expect(screen.getAllByText("1 match").length).toBeGreaterThan(0);
    expect(screen.queryByText("1 matches")).toBeNull();
  });

  it("asks about one principal in the singular", async () => {
    open();
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select grant for zhang-san" }));
    const outside = screen
      .getAllByRole("button", { name: "Revoke" })
      .find((button) => !button.closest('[role="dialog"]'))!;
    await user.click(outside);
    expect(screen.getByText(/^Are you sure you want to revoke (platform )?access for 1 principal\?$/)).toBeInTheDocument();
  });

  it("names a grant listed without a principal by what the row shows", () => {
    extra.grants = [
      {
        grantId: "g4",
        namespaceId: "ns-1",
        principalType: "User",
        principalId: "",
        role: "namespace-owner",
        grantedBy: "ops@corp.example",
        grantedAt: "2026-01-01T00:00:00Z",
      },
    ];
    open();
    const boxes = screen.getAllByRole("checkbox").map((box) => box.getAttribute("aria-label") ?? "");
    expect(boxes).toContain("Select grant for an unnamed principal");
    expect(boxes.some((label) => label.includes("—"))).toBe(false);
  });
});
