// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Opening a registered view to a principal with a column denylist, on the
 * data domain's permissions page.
 *
 * Such a principal reads a registered view only when the denylist has an entry
 * for the view. The page has to let an administrator write that entry (with or
 * without denied columns), show it afterwards, and say which registered views
 * there are while the denylist is being written: the scan does not record what
 * a view reads, so each of them may return a denied column under another name.
 */
import React from "react";
import {
  act,
  render,
  screen,
  fireEvent,
  within,
  waitFor,
} from "@testing-library/react";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { NamespacePermissions } from "./NamespacePermissions";
import { LocaleProvider } from "../i18n/LocaleProvider";

const createGrant = vi.hoisted(() => ({ mutate: vi.fn(), isPending: false }));
const registeredViews = vi.hoisted(() => ({
  answer: {} as Record<string, unknown>,
  calls: [] as Array<[string, boolean]>,
}));

vi.mock("../api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: { namespace: { namespaceId: "ns-1", displayName: "Sales" } },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("../api-hooks/use-list-namespace-roles", () => ({
  useListNamespaceRoles: () => ({
    data: {
      roles: [{ roleId: "data-analyst", name: "Data Analyst", scope: "NS" }],
    },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("../api-hooks/use-list-namespace-grants", () => ({
  useListNamespaceGrants: () => ({
    data: {
      pages: [
        {
          grants: [
            {
              grantId: "g1",
              namespaceId: "ns-1",
              principalType: "User",
              principalId: "alice@example.com",
              role: "data-analyst",
              grantedBy: "admin@example.com",
              grantedAt: "2026-01-01T00:00:00Z",
              columnDenylist: {
                customers: ["ssn"],
                "sales.customers_v": [],
              },
            },
          ],
        },
      ],
    },
    isLoading: false,
    error: null,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
  }),
}));

vi.mock("../api-hooks/use-create-grant", () => ({
  useCreateGrant: () => createGrant,
}));

vi.mock("../api-hooks/use-delete-grant", () => ({
  useDeleteGrant: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../api-hooks/use-registered-views", () => ({
  useRegisteredViews: (namespaceId: string, enabled: boolean) => {
    registeredViews.calls.push([namespaceId, enabled]);
    return enabled
      ? registeredViews.answer
      : { data: undefined, isLoading: false, isError: false };
  },
}));

vi.mock("@coa/control-plane-client", () => ({
  PrincipalType: { USER: "User", GROUP: "Group", AGENT: "Agent" },
}));

const view = (database: string, name: string) => ({
  sourceId: "ds-1",
  sourceName: "Warehouse",
  database,
  name,
  entry: `${database}.${name}`,
});

const TWO_VIEWS = {
  data: {
    views: [view("sales", "customers_v"), view("sales", "orders_v")],
    complete: true,
  },
  isLoading: false,
  isError: false,
};

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/namespaces/ns-1/permissions"]}>
      <Routes>
        <Route path="/namespaces/:namespaceId/permissions" element={children} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

/** The grant dialog: the page also holds the dialog that confirms a revoke. */
function grantDialog(fieldLabel = "Column denylist"): HTMLElement {
  const dialog = screen
    .getAllByRole("dialog")
    .find((candidate) => within(candidate).queryByText(fieldLabel));
  expect(dialog).toBeDefined();
  return dialog as HTMLElement;
}

function openGrantDialog(): HTMLElement {
  render(<NamespacePermissions />, { wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Grant access" }));
  return grantDialog();
}

function addDenylistRow(dialog: HTMLElement, row: number, table: string) {
  fireEvent.click(within(dialog).getByRole("button", { name: "Add table" }));
  fireEvent.change(within(dialog).getByLabelText(`Table name for row ${row}`), {
    target: { value: table },
  });
}

const viewsRegion = (dialog: HTMLElement) =>
  within(dialog).getByRole("region", {
    name: "Views registered in this data domain",
  });

describe("the permissions page and registered views", () => {
  beforeEach(() => {
    createGrant.mutate.mockReset();
    registeredViews.answer = TWO_VIEWS;
    registeredViews.calls = [];
    window.localStorage.removeItem("console.language");
  });

  it("shows an entry that denies no column in a member's denied columns", () => {
    render(<NamespacePermissions />, { wrapper });

    const row = within(
      screen.getByText("alice@example.com").closest("tr") as HTMLElement,
    );
    expect(row.getByText("customers")).toBeInTheDocument();
    expect(row.getByText("ssn")).toBeInTheDocument();
    expect(row.getByText("sales.customers_v")).toBeInTheDocument();
    expect(row.getByText("no column denied")).toBeInTheDocument();
  });

  it("does not ask for the views before a column denylist is being written", () => {
    const dialog = openGrantDialog();

    expect(registeredViews.calls.every(([, enabled]) => !enabled)).toBe(true);
    expect(
      within(dialog).queryByRole("region", {
        name: "Views registered in this data domain",
      }),
    ).toBeNull();
  });

  it("lists the registered views once the denylist has a row, each closed until it has an entry", () => {
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    const region = viewsRegion(dialog);
    expect(registeredViews.calls.at(-1)).toEqual(["ns-1", true]);
    expect(within(region).getByText("sales.customers_v")).toBeInTheDocument();
    expect(within(region).getByText("sales.orders_v")).toBeInTheDocument();
    expect(
      within(region).getAllByText("Closed to this principal"),
    ).toHaveLength(2);
    // Says that what a view reads is not known, and what to do about it.
    expect(
      within(region).getByText(
        /The scan does not record which tables a view reads, so treat every view as one that may return the columns you deny under other names\./,
      ),
    ).toBeInTheDocument();
  });

  it("adds an entry for a view from the list, and the entry opens it without denying a column", () => {
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    fireEvent.click(
      within(viewsRegion(dialog)).getByRole("button", {
        name: "Add an entry for sales.customers_v",
      }),
    );

    expect(within(dialog).getByLabelText("Table name for row 2")).toHaveValue(
      "sales.customers_v",
    );
    const region = viewsRegion(dialog);
    expect(
      within(region).getByText("Open, no column denied"),
    ).toBeInTheDocument();
    expect(
      within(region).getAllByText("Closed to this principal"),
    ).toHaveLength(1);
    // The view that has an entry is not offered a second one.
    expect(
      within(region).queryByRole("button", {
        name: "Add an entry for sales.customers_v",
      }),
    ).toBeNull();
  });

  it("counts the columns an entry denies on a view", () => {
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "sales.orders_v");
    fireEvent.change(
      within(dialog).getByLabelText("Denied columns for row 1"),
      { target: { value: "total, margin" } },
    );
    fireEvent.keyDown(
      within(dialog).getByLabelText("Denied columns for row 1"),
      { key: "Enter" },
    );

    const region = viewsRegion(dialog);
    expect(
      within(region).getByText("Open, denied columns: 2"),
    ).toBeInTheDocument();
  });

  it.each([
    "orders_v",
    "SALES.ORDERS_V",
    "Sales.orders_v",
    '"sales"."orders_v"',
    "sales . orders_v",
    "[orders_v]",
    ".orders_v",
    "hr.orders_v",
    "sales__eu.orders_v",
  ])(
    "shows a view as closed when the row is %s: only the view's registered name opens it",
    (written) => {
      // As the data service reads an entry: a bare name, another case, quotes
      // or another schema name another relation, and open nothing.
      const dialog = openGrantDialog();
      addDenylistRow(dialog, 1, written);

      const region = viewsRegion(dialog);
      expect(
        within(region).getAllByText("Closed to this principal"),
      ).toHaveLength(2);
      expect(
        within(region).getByRole("button", {
          name: "Add an entry for sales.orders_v",
        }),
      ).toBeInTheDocument();
    },
  );

  it("shows a view as open for an entry that names it with a catalog in front", () => {
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "awsdatacatalog.sales.orders_v");

    expect(
      within(viewsRegion(dialog)).getByText("Open, no column denied"),
    ).toBeInTheDocument();
  });

  it("writes the entry with an empty list of columns", () => {
    const dialog = openGrantDialog();
    fireEvent.change(within(dialog).getByPlaceholderText("zhang-san"), {
      target: { value: "bob@example.com" },
    });
    // The second select of the dialog is the role (the first is the principal type).
    const roleSelect = createWrapper(dialog).findAllSelects()[1]!;
    act(() => roleSelect.openDropdown());
    act(() => roleSelect.selectOptionByValue("data-analyst"));
    addDenylistRow(dialog, 1, "customers");
    fireEvent.change(
      within(dialog).getByLabelText("Denied columns for row 1"),
      {
        target: { value: "ssn" },
      },
    );
    fireEvent.keyDown(
      within(dialog).getByLabelText("Denied columns for row 1"),
      {
        key: "Enter",
      },
    );
    fireEvent.click(
      within(viewsRegion(dialog)).getByRole("button", {
        name: "Add an entry for sales.customers_v",
      }),
    );

    fireEvent.click(within(dialog).getByRole("button", { name: "Grant" }));

    expect(createGrant.mutate).toHaveBeenCalledTimes(1);
    expect(createGrant.mutate.mock.calls[0]![0]).toEqual({
      namespaceId: "ns-1",
      body: {
        principalType: "User",
        principalId: "bob@example.com",
        role: "data-analyst",
        columnDenylist: { customers: ["ssn"], "sales.customers_v": [] },
      },
    });
  });

  it("lists a view that two sources hold under one name once, with both sources: one entry names both", () => {
    registeredViews.answer = {
      ...TWO_VIEWS,
      data: {
        complete: true,
        views: [
          view("sales", "customers_v"),
          {
            ...view("sales", "customers_v"),
            sourceId: "ds-2",
            sourceName: "CRM",
          },
        ],
      },
    };
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    const region = viewsRegion(dialog);
    expect(within(region).getAllByText("sales.customers_v")).toHaveLength(1);
    expect(within(region).getByText("Warehouse · CRM")).toBeInTheDocument();
    expect(
      within(region).getAllByRole("button", {
        name: "Add an entry for sales.customers_v",
      }),
    ).toHaveLength(1);
  });

  it("says so when the views cannot be listed, and that they stay closed", () => {
    registeredViews.answer = {
      data: undefined,
      isLoading: false,
      isError: true,
    };
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    expect(
      within(viewsRegion(dialog)).getByText(
        "The registered views could not be listed. Every registered view stays closed to this principal unless you add an entry for it by name.",
      ),
    ).toBeInTheDocument();
  });

  it("says so when the list may miss views", () => {
    registeredViews.answer = {
      ...TWO_VIEWS,
      data: { ...TWO_VIEWS.data, complete: false },
    };
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    expect(
      within(viewsRegion(dialog)).getByText(
        "Some tables could not be read, so views may be missing from this list. A view that is not listed stays closed all the same.",
      ),
    ).toBeInTheDocument();
  });

  it("says so when the data domain has no registered view", () => {
    registeredViews.answer = {
      data: { views: [], complete: true },
      isLoading: false,
      isError: false,
    };
    const dialog = openGrantDialog();
    addDenylistRow(dialog, 1, "customers");

    expect(
      within(viewsRegion(dialog)).getByText(
        "No view is registered in this data domain.",
      ),
    ).toBeInTheDocument();
  });

  it("says all of it in Chinese", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(
        <LocaleProvider>
          <NamespacePermissions />
        </LocaleProvider>,
        { wrapper },
      );
      await waitFor(() =>
        expect(screen.getByText("不拒绝任何列")).toBeInTheDocument(),
      );
      fireEvent.click(screen.getByRole("button", { name: "授予访问权限" }));
      const dialog = grantDialog("列拒绝名单");
      fireEvent.click(within(dialog).getByRole("button", { name: "添加表" }));
      fireEvent.change(within(dialog).getByLabelText("第 1 行的表名"), {
        target: { value: "customers" },
      });

      const region = within(dialog).getByRole("region", {
        name: "这个数据域里登记的视图",
      });
      expect(within(region).getAllByText("对这个主体关闭")).toHaveLength(2);
      expect(
        within(region).getByRole("button", {
          name: "给 sales.customers_v 添加一项",
        }),
      ).toBeInTheDocument();
      expect(
        within(region).getByText(/扫描不记录视图读了哪些表/),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});
