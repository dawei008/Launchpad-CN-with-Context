// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * "My access" for an account without an e-mail address: the page says that none is
 * set, names the account by the login name somebody else grants it by, and never shows
 * the address the identity provider made up.
 */
import React from "react";
import { render, screen, within } from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { setLanguage } from "../../lib/language";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { ProfilePage } from "./ProfilePage";

const account = vi.hoisted(() => ({ name: "zhang-san", email: "zhang-san@platform.invalid" }));

vi.mock("../api-hooks/index", () => ({
  useListPrincipalGrants: () => ({
    data: {
      grants: [
        {
          grantId: "g1",
          namespaceId: "ns-1",
          principalType: "User",
          principalId: account.email,
          role: "data-analyst",
          grantedBy: "admin@platform.invalid",
          grantedAt: "2026-01-01T00:00:00Z",
        },
      ],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    isFetching: false,
  }),
  useListPlatformRoles: () => ({ data: { roles: [] } }),
}));
vi.mock("../auth", () => ({
  useUser: () => ({ user: { userid: "u1", ...account, groups: [] } }),
}));
vi.mock("../components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ namespaces: [] }),
}));
vi.mock("../components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: vi.fn() }),
}));

const show = () =>
  render(
    <MemoryRouter>
      <LocaleProvider>
        <ProfilePage />
      </LocaleProvider>
    </MemoryRouter>,
  );

/** The value shown against `label` under "Your account". */
const field = (label: string) =>
  createWrapper(document.body)
    .findKeyValuePairs()!
    .findItems()
    .find((item) => item.findLabel()!.getElement().textContent === label)!
    .findValue()!
    .getElement();

beforeEach(() => {
  setLanguage("en");
  account.name = "zhang-san";
  account.email = "zhang-san@platform.invalid";
});

describe("My access, for an account without an e-mail address", () => {
  it("says that no e-mail is set and shows no made-up address", () => {
    show();
    expect(within(field("Email")).getByText("No e-mail set")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("platform.invalid");
  });

  it("says so in Chinese", () => {
    setLanguage("zh-CN");
    show();
    expect(screen.getByText("未设置邮箱")).toBeInTheDocument();
  });

  it("names the account by the login name a grant is made to", () => {
    // the console's own user name can differ from the login name (numbered when taken)
    account.name = "zhang-san-2";
    show();
    expect(within(field("Name")).getByText("zhang-san")).toBeInTheDocument();
  });

  it("names who granted a role by login name", () => {
    show();
    expect(screen.getByText("admin")).toBeInTheDocument();
  });

  it("keeps the address of an account that has one", () => {
    account.name = "lisi";
    account.email = "li.si@corp.example";
    show();
    expect(within(field("Email")).getByText("li.si@corp.example")).toBeInTheDocument();
    expect(within(field("Name")).getByText("lisi")).toBeInTheDocument();
  });
});
