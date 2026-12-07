// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { ProfilePage } from "./ProfilePage";

type GrantsQuery = {
  data?: { grants: unknown[] };
  isLoading: boolean;
  error: Error | null;
};

let grantsQuery: GrantsQuery;
/** Whether each render asked for the platform role catalogue. */
const platformRolesAsked: boolean[] = [];

vi.mock("../api-hooks/index", () => ({
  useListPrincipalGrants: () => ({
    ...grantsQuery,
    refetch: vi.fn(),
    isFetching: false,
  }),
  useListPlatformRoles: (options?: { enabled?: boolean }) => {
    platformRolesAsked.push(options?.enabled ?? true);
    return { data: { roles: [] } };
  },
}));

vi.mock("../auth", () => ({
  useUser: () => ({
    user: {
      userid: "u1",
      name: "Ada Lovelace",
      email: "ada@example.com",
      groups: [],
    },
  }),
}));

let namespaces: unknown[] = [];
vi.mock("../components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ namespaces }),
}));

vi.mock("../components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: vi.fn() }),
}));

const renderProfile = () =>
  render(
    <MemoryRouter>
      <ProfilePage />
    </MemoryRouter>,
  );

describe("ProfilePage roles tab", () => {
  beforeEach(() => {
    grantsQuery = { data: { grants: [] }, isLoading: false, error: null };
    platformRolesAsked.length = 0;
  });

  it.each([
    ["no grant at all", [], false],
    ["only a grant on a namespace", [{ namespaceId: "ns-1", role: "data-analyst" }], false],
    ["a platform grant", [{ namespaceId: "GLOBAL", role: "platform-viewer" }], true],
  ])(
    "asks for the platform role catalogue only where it is used: %s",
    (_label, grants, asked) => {
      grantsQuery = { data: { grants }, isLoading: false, error: null };
      renderProfile();
      expect(platformRolesAsked.length).toBeGreaterThan(0);
      expect(new Set(platformRolesAsked)).toEqual(new Set([asked]));
    },
  );

  it("shows the no-roles empty state when the grants query succeeds with none", () => {
    renderProfile();
    expect(screen.getByText("No roles assigned.")).toBeInTheDocument();
    expect(
      screen.queryByText("Failed to load your roles"),
    ).not.toBeInTheDocument();
  });

  it("surfaces a failed grants query instead of claiming no roles", () => {
    grantsQuery = {
      data: undefined,
      isLoading: false,
      error: new Error("Internal server error"),
    };
    renderProfile();
    expect(screen.getByText("Failed to load your roles")).toBeInTheDocument();
    expect(screen.getByText("Internal server error")).toBeInTheDocument();
    expect(screen.getByText("Roles could not be loaded.")).toBeInTheDocument();
    expect(screen.queryByText("No roles assigned.")).not.toBeInTheDocument();
  });
});

// A built-in role is named in the reader's language and a namespace by its
// name, not as `ontology-analyst` against a namespace id; and "Group / Team"
// names the group for somebody whose only access comes through one.
describe("ProfilePage — what a person reads about their own access", () => {
  const GRANTS = [
    {
      grantId: "g-1",
      namespaceId: "ns-1",
      principalType: "Group",
      principalId: "launchpad-users",
      role: "ontology-analyst",
      grantedBy: "admin@example.com",
      grantedAt: "2026-12-01T00:00:00Z",
    },
    {
      grantId: "g-2",
      namespaceId: "GLOBAL",
      principalType: "User",
      principalId: "ada@example.com",
      role: "platform-viewer",
      grantedBy: "admin@example.com",
      grantedAt: "2026-12-01T00:00:00Z",
    },
    {
      grantId: "g-3",
      namespaceId: "ns-gone",
      principalType: "Group",
      principalId: "launchpad-users",
      role: "reviewer",
      grantedBy: "admin@example.com",
      grantedAt: "2026-12-01T00:00:00Z",
    },
  ];

  beforeEach(() => {
    window.localStorage.setItem("console.language", "zh-CN");
    grantsQuery = { data: { grants: GRANTS }, isLoading: false, error: null };
    namespaces = [
      { namespaceId: "ns-1", name: "sales", displayName: "销售数据域" },
    ];
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
    namespaces = [];
  });

  const renderLocalized = () =>
    render(
      <LocaleProvider>
        <MemoryRouter>
          <ProfilePage />
        </MemoryRouter>
      </LocaleProvider>,
    );

  it("heads the block about the person with words about the person", async () => {
    renderLocalized();
    expect(
      await screen.findByRole("heading", { name: "你的账户" }),
    ).toBeInTheDocument();
    // "Identity" is the members page's name: on this page it would read as that page's title.
    expect(screen.queryByRole("heading", { name: "成员与授权" })).toBeNull();
  });

  it("names the groups the grants came through", async () => {
    renderLocalized();
    expect(await screen.findByTestId("profile-groups")).toHaveTextContent(
      "launchpad-users",
    );
  });

  it("names a built-in role in the reader's language and a namespace by its name", async () => {
    renderLocalized();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("本体分析师")).toBeInTheDocument();
    expect(within(table).queryByText("ontology-analyst")).toBeNull();
    expect(within(table).getByText("销售数据域")).toBeInTheDocument();
    expect(within(table).queryByText("ns-1")).toBeNull();
  });

  it("says a platform role covers every namespace, not `GLOBAL`", async () => {
    renderLocalized();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("平台只读成员")).toBeInTheDocument();
    expect(within(table).getByText("所有数据域（平台角色）")).toBeInTheDocument();
    expect(within(table).queryByText("GLOBAL")).toBeNull();
  });

  it("shows a role or a namespace it has no name for as the service gave it", async () => {
    renderLocalized();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("reviewer")).toBeInTheDocument();
    expect(within(table).getByText("ns-gone")).toBeInTheDocument();
  });

  it("says through which group a grant was made", async () => {
    renderLocalized();
    const table = await screen.findByRole("table");
    expect(
      within(table).getAllByText("用户组 launchpad-users").length,
    ).toBe(2);
    expect(within(table).getByText("用户")).toBeInTheDocument();
  });

  it("says in one sentence what each built-in role allows, and nothing for a role it has no sentence for", async () => {
    renderLocalized();
    const table = await screen.findByRole("table");
    expect(within(table).getByText("能做什么")).toBeInTheDocument();
    expect(
      within(table).getByText(/看得到数据是怎么建模的.*看不到源表和生成的 SQL。/),
    ).toBeInTheDocument();
    expect(
      within(table).getByText(/能看每一个数据域.*不能改任何东西，不能授权。/),
    ).toBeInTheDocument();
    const custom = within(table).getByText("reviewer").closest("tr")!;
    expect(within(custom).getByText("—")).toBeInTheDocument();
  });

  // Shown inside the console's "My access" page (coa-shell/embeds.tsx), which
  // has the page title: the same page without its own.
  it("embedded in a console page it brings no page title of its own", async () => {
    render(
      <LocaleProvider>
        <MemoryRouter>
          <ProfilePage embedded />
        </MemoryRouter>
      </LocaleProvider>,
    );
    expect(
      await screen.findByRole("heading", { name: "你的账户" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(await screen.findByRole("table")).toBeInTheDocument();
  });

  it("on its own it has one", async () => {
    renderLocalized();
    expect(
      await screen.findByRole("heading", { level: 1, name: "个人资料" }),
    ).toBeInTheDocument();
  });
});

