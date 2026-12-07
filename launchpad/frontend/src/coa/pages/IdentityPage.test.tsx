// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { IdentityPage } from "./IdentityPage";
import { LocaleProvider } from "../i18n/LocaleProvider";

vi.mock("../api-hooks/use-list-platform-roles", () => ({
  useListPlatformRoles: () => ({
    data: {
      roles: [
        {
          roleId: "platform-admin",
          name: "Platform Admin",
          description: "Full platform access",
          scope: "PLATFORM",
          isBuiltIn: true,
        },
        {
          roleId: "platform-viewer",
          name: "Platform Viewer",
          description: "Read-only platform access",
          scope: "PLATFORM",
          isBuiltIn: true,
        },
        {
          roleId: "namespace-creator",
          name: "Namespace Creator",
          description: "Creates namespaces",
          scope: "PLATFORM",
          isBuiltIn: true,
        },
        {
          roleId: "namespace-owner",
          name: "Namespace Owner",
          description: "Owns a namespace",
          scope: "NAMESPACE",
          isBuiltIn: true,
        },
      ],
    },
    isLoading: false,
  }),
}));

// What the members read answers: the grants below, or a refusal.
const members = vi.hoisted(() => ({ refused: false }));

vi.mock("../api-hooks/use-list-platform-grants", () => ({
  useListPlatformGrants: () =>
    members.refused
      ? {
          data: undefined,
          isLoading: false,
          error: Object.assign(new Error("refused"), {
            $metadata: { httpStatusCode: 403 },
          }),
          fetchNextPage: vi.fn(),
          hasNextPage: false,
          isFetchingNextPage: false,
        }
      : MEMBERS,
}));

const MEMBERS = vi.hoisted(() => ({
    data: {
      pages: [
        {
          grants: [
            {
              grantId: "g1",
              principalType: "User",
              principalId: "admin@example.com",
              role: "platform-admin",
              grantedBy: "system",
              grantedAt: "2026-01-01T00:00:00Z",
            },
            {
              grantId: "g2",
              principalType: "Group",
              principalId: "platform-ops",
              role: "platform-viewer",
              grantedBy: "system",
              grantedAt: "2026-01-01T00:00:00Z",
            },
          ],
        },
      ],
    },
    isLoading: false,
    error: null,
    fetchNextPage: () => undefined,
    hasNextPage: false,
    isFetchingNextPage: false,
}));

const grantSpy = vi.hoisted(() => vi.fn());

vi.mock("../api-hooks/use-create-platform-grant", () => ({
  useCreatePlatformGrant: () => ({ mutate: grantSpy, isPending: false }),
}));

// The console's account list: readable by a console administrator, or not at all.
const directory = vi.hoisted(() => ({
  known: false,
  accounts: {
    "zhang-san": "zhang-san@platform.invalid",
    admin: "admin@example.com",
  } as Record<string, string>,
}));

vi.mock("../api-hooks/use-console-accounts", () => ({
  useConsoleAccounts: () => ({
    known: directory.known,
    isLoading: false,
    principalOf: (login: string) =>
      directory.known ? directory.accounts[login.trim().toLowerCase()] : undefined,
    loginOf: (principal: string | undefined) =>
      directory.known
        ? Object.keys(directory.accounts).find(
            (login) => directory.accounts[login] === principal,
          )
        : undefined,
  }),
}));

vi.mock("../api-hooks/use-delete-platform-grant", () => ({
  useDeletePlatformGrant: () => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn().mockResolvedValue({}),
    isPending: false,
  }),
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

describe("IdentityPage", () => {
  it("renders the Identity header", () => {
    render(<IdentityPage />, { wrapper });
    expect(
      screen.getByRole("heading", { name: "Identity" }),
    ).toBeInTheDocument();
  });

  it("shows Members and Roles tabs", () => {
    render(<IdentityPage />, { wrapper });
    expect(screen.getByRole("tab", { name: /Members/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Roles/i })).toBeInTheDocument();
  });

  it("shows platform grants on the Members tab with a Grant access button", () => {
    render(<IdentityPage />, { wrapper });
    expect(screen.getByText("admin@example.com")).toBeInTheDocument();
    expect(screen.getByText("platform-ops")).toBeInTheDocument();
    // roleId is rendered via its display name
    expect(screen.getByText("Platform Admin")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /grant access/i }),
    ).toBeInTheDocument();
  });

  it("shows only PLATFORM-scoped roles on the Roles tab", async () => {
    render(<IdentityPage />, { wrapper });
    const rolesTab = screen.getByRole("tab", { name: /Roles/i });
    await act(async () => {
      rolesTab.click();
    });
    expect(screen.getByText("Full platform access")).toBeInTheDocument();
    expect(screen.getByText("Read-only platform access")).toBeInTheDocument();
    // NAMESPACE-scoped role is filtered out
    expect(screen.queryByText("Owns a namespace")).not.toBeInTheDocument();
  });

  // Somebody without the role who types the address reads what the page is,
  // not "Failed to load members: User is not authorized to access this
  // resource with an explicit deny" after a wait.
  it("tells somebody the service refuses what the page is and where their own roles are", () => {
    members.refused = true;
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(
        <LocaleProvider>
          <IdentityPage />
        </LocaleProvider>,
        { wrapper },
      );
      const notice = screen.getByTestId("identity-not-for-you");
      expect(notice).toHaveTextContent("这一页是给平台管理员用的");
      expect(notice).toHaveTextContent(
        "你在各个数据域里的角色见“我的权限”。要创建数据域或管理平台角色，请联系平台管理员。",
      );
      expect(
        screen.getByRole("button", { name: "打开“我的权限”" }),
      ).toBeInTheDocument();
      // No table that failed, no control that would be refused.
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.queryByRole("button", { name: "授予访问权限" })).toBeNull();
      expect(screen.queryByText(/explicit deny/)).toBeNull();
    } finally {
      members.refused = false;
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});

// A person is asked for, and shown, by login name: an administrator who grants
// a platform role does not type the address the identity provider made up for
// the account. The creator role is granted with the number of namespaces it
// allows.
describe("IdentityPage inside a console page (Users, My access)", () => {
  it("brings no page title of its own, and is otherwise the same page", () => {
    render(<IdentityPage embedded />, { wrapper });
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(screen.getByRole("tab", { name: "Members" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Grant access" })).toBeInTheDocument();
  });

  it("refused by the service, it still says whom it is for and leads to My access", async () => {
    members.refused = true;
    try {
      const Where = () => <span data-testid="where">{useLocation().pathname}</span>;
      render(
        <>
          <IdentityPage embedded />
          <Where />
        </>,
        { wrapper },
      );
      expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
      expect(screen.getByTestId("identity-not-for-you")).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Open My access" }));
      expect(screen.getByTestId("where")).toHaveTextContent("/v2/my-access");
    } finally {
      members.refused = false;
    }
  });
});

describe("IdentityPage — granting by login name, and the creator role's number", () => {
  beforeEach(() => {
    grantSpy.mockClear();
    directory.known = true;
  });

  async function openGrant() {
    const user = userEvent.setup();
    render(<IdentityPage />, { wrapper });
    await user.click(screen.getByRole("button", { name: /grant access/i }));
    return user;
  }

  function chooseRole(roleId: string) {
    const select = createWrapper(document.body)
      .findModal()!
      .findContent()
      .findAllSelects()[1]!;
    act(() => select.openDropdown());
    act(() => select.selectOptionByValue(roleId));
  }

  it("shows a member by the name they sign in with, the principal underneath", () => {
    render(<IdentityPage />, { wrapper });
    expect(screen.getByTestId("member-login")).toHaveTextContent("admin");
    expect(screen.getByText("admin@example.com")).toBeInTheDocument();
    // A group is a group's name.
    expect(screen.getByText("platform-ops")).toBeInTheDocument();
  });

  it("grants the creator role to a login name, with the number, by the account's principal", async () => {
    const user = await openGrant();
    expect(screen.getByText("Login name")).toBeInTheDocument();
    await user.type(screen.getByTestId("grant-principal").querySelector("input")!, "Zhang-San");
    expect(screen.queryByTestId("grant-max-namespaces")).toBeNull();
    chooseRole("namespace-creator");
    const limit = screen.getByTestId("grant-max-namespaces").querySelector("input")!;
    expect(limit).toHaveValue(5);
    await user.clear(limit);
    await user.type(limit, "3");
    await user.click(screen.getByRole("button", { name: "Grant" }));

    expect(grantSpy).toHaveBeenCalledTimes(1);
    expect(grantSpy.mock.calls[0]![0]).toEqual({
      body: {
        principalType: "User",
        principalId: "zhang-san@platform.invalid",
        role: "namespace-creator",
        maxNamespaces: 3,
      },
    });
  });

  it("sends no number with another role", async () => {
    const user = await openGrant();
    await user.type(screen.getByTestId("grant-principal").querySelector("input")!, "zhang-san");
    chooseRole("platform-viewer");
    expect(screen.queryByTestId("grant-max-namespaces")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(grantSpy.mock.calls[0]![0]).toEqual({
      body: {
        principalType: "User",
        principalId: "zhang-san@platform.invalid",
        role: "platform-viewer",
      },
    });
  });

  it("does not grant to a login name no account has, and says so", async () => {
    const user = await openGrant();
    await user.type(screen.getByTestId("grant-principal").querySelector("input")!, "nobody");
    chooseRole("namespace-creator");
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(grantSpy).not.toHaveBeenCalled();
    expect(
      screen.getByText(/No active console account has the login name nobody\./),
    ).toBeInTheDocument();
  });

  it.each(["0", "101", "2.5", ""])("does not grant with the number %j", async (typed) => {
    const user = await openGrant();
    await user.type(screen.getByTestId("grant-principal").querySelector("input")!, "zhang-san");
    chooseRole("namespace-creator");
    const limit = screen.getByTestId("grant-max-namespaces").querySelector("input")!;
    await user.clear(limit);
    if (typed) await user.type(limit, typed);
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(grantSpy).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a whole number from 1 to 100.")).toBeInTheDocument();
  });

  it("still takes an account's address, for somebody who never signed in to the console", async () => {
    const user = await openGrant();
    await user.type(
      screen.getByTestId("grant-principal").querySelector("input")!,
      "new-hire@platform.invalid",
    );
    chooseRole("platform-viewer");
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(grantSpy.mock.calls[0]![0].body.principalId).toBe("new-hire@platform.invalid");
  });

  it("asks for the address or the login name, and says where they are, where the account list cannot be read", async () => {
    directory.known = false;
    const user = await openGrant();
    expect(screen.queryByText("Login name")).toBeNull();
    expect(screen.getByText("E-mail or login name")).toBeInTheDocument();
    expect(screen.getByText(/Both are on the person's My access page/)).toBeInTheDocument();
    // the example in the empty box is a login name: most accounts have no address
    expect(screen.getByTestId("grant-principal").querySelector("input")!.placeholder).toBe("zhang-san");
    await user.type(screen.getByTestId("grant-principal").querySelector("input")!, "zhang san");
    chooseRole("platform-viewer");
    await user.click(screen.getByRole("button", { name: "Grant" }));
    expect(grantSpy).not.toHaveBeenCalled();
    expect(
      screen.getByText("Enter an e-mail address, or the login name of an account without one."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("member-login")).toBeNull();
  });
});
