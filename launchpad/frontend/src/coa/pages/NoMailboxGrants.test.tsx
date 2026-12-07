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
const created = vi.hoisted(() => ({ namespace: vi.fn(), platform: vi.fn() }));
const directory = vi.hoisted(() => ({ known: false }));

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
  useListNamespaceGrants: () => ({ ...listed, data: { pages: [{ grants }] } }),
}));
vi.mock("../api-hooks/use-create-grant", () => ({
  useCreateGrant: () => ({ mutate: created.namespace, isPending: false }),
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
  useListPlatformGrants: () => ({ ...listed, data: { pages: [{ grants }] } }),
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
    isLoading: false,
    principalOf: () => undefined,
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
  directory.known = false;
});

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

describe("granting on a data domain", () => {
  it("takes a login name for an account without an e-mail address, and says so", async () => {
    pages["a data domain's permissions"]();
    await userEvent.setup().click(screen.getByRole("button", { name: /grant access/i }));
    expect(screen.getByText("E-mail or login name")).toBeInTheDocument();
    expect(
      screen.getByText(/For an account without an e-mail address, its login name\./),
    ).toBeInTheDocument();
  });

  it("sends the account's principal for a login name", async () => {
    pages["a data domain's permissions"]();
    await grantTo("Wang-Wu", "namespace-owner");
    expect(created.namespace.mock.calls[0]![0].body).toMatchObject({
      principalType: "User",
      principalId: "wang-wu@platform.invalid",
    });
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
    expect(
      screen.getByText("Enter an e-mail address, or the login name of an account without one."),
    ).toBeInTheDocument();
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
