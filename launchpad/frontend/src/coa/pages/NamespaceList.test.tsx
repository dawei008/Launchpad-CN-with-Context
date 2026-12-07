// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import {
  NamespaceList,
  getStatusActionItems,
  getHeaderCounterText,
} from "./NamespaceList";
import { NamespaceStatus, type GrantSummary } from "@coa/control-plane-client";
import { OwnGrantsFixture } from "../components/OwnGrants";

const mockDeleteMutate = vi.fn();
let mockNamespaces: Array<{
  namespaceId: string;
  name: string;
  status: string;
  sourceCount?: number;
  language?: string;
  createdAt?: string;
  updatedAt?: string;
}> = [];

// The agent-access parts read their own state from COA; AgentAccess.test.tsx covers them.
vi.mock("../components/AgentAccess", () => ({
  AgentAccessStatus: (props: { namespaceId: string; detailed?: boolean }) => (
    <span data-testid="agent-access-status">
      {props.namespaceId}:{props.detailed ? "detailed" : "brief"}
    </span>
  ),
  AgentAccessAction: (props: {
    namespaceId: string;
    namespaceStatus?: string;
  }) => (
    <span data-testid="agent-access-action">
      {props.namespaceId}:{props.namespaceStatus}
    </span>
  ),
  AgentAccessDeletionNote: (props: { namespaceId: string }) => (
    <span data-testid="agent-access-deletion-note">{props.namespaceId}</span>
  ),
}));

// Closing to agents on deletion: the hook's own rules are in use-namespace-agent-access.test.tsx.
// Here: which namespace the page asks for, and that the closing comes before the deletion.
const { closing } = vi.hoisted(() => ({
  closing: {
    askedFor: [] as string[],
    order: [] as string[],
    succeeds: true,
  },
}));

vi.mock("../api-hooks/use-namespace-agent-access", () => ({
  useCloseToAgentsOnDeletion: (namespaceId: string) => {
    closing.askedFor.push(namespaceId);
    return {
      isOpen: true,
      isPending: false,
      close: async () => {
        // COA's answer takes a moment: the deletion must wait for it, not just start it.
        await new Promise((answered) => setTimeout(answered, 10));
        closing.order.push(`close ${namespaceId}`);
        return closing.succeeds;
      },
    };
  },
}));

vi.mock("../api-hooks", () => ({
  useListNamespaces: () => ({
    data: { pages: [{ namespaces: mockNamespaces, nextToken: undefined }] },
    isLoading: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
    isFetchingNextPage: false,
  }),
  useUpdateNamespaceStatus: () => ({
    mutate: vi.fn(),
  }),
  useDeleteNamespace: () => ({
    mutate: mockDeleteMutate,
    isPending: false,
  }),
  parseBlockers: () => null,
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

const localizedWrapper = ({ children }: { children: React.ReactNode }) => (
  <LocaleProvider>
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>{children}</MemoryRouter>
    </QueryClientProvider>
  </LocaleProvider>
);

describe("NamespaceList", () => {
  beforeEach(() => {
    mockNamespaces = [];
    mockDeleteMutate.mockReset();
  });

  it("renders the header", () => {
    render(<NamespaceList />, { wrapper });
    expect(screen.getByText("Namespaces")).toBeInTheDocument();
  });

  it("shows empty state when no namespaces exist", () => {
    render(<NamespaceList />, { wrapper });
    expect(screen.getByText("No namespaces")).toBeInTheDocument();
  });

  it("renders create namespace button", () => {
    render(<NamespaceList />, { wrapper });
    expect(
      screen.getAllByRole("button", { name: /create namespace/i }).length,
    ).toBeGreaterThan(0);
  });

  it("formats namespace dates with the selected application locale, in the console's display zone", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    mockNamespaces = [
      {
        namespaceId: "ns-1",
        name: "sales-data",
        status: NamespaceStatus.ACTIVE,
        // late evening UTC: already the next day in the display zone (Asia/Shanghai)
        createdAt: "2026-01-01T20:00:00Z",
        updatedAt: "2026-05-01T00:00:00Z",
      },
    ];

    try {
      render(<NamespaceList />, { wrapper: localizedWrapper });

      // zh-CN writes year/month/day; the day is the display zone's, not UTC's or the browser's
      expect(await screen.findByText("2026/1/2")).toBeInTheDocument();
      expect(screen.getByText("2026/5/1")).toBeInTheDocument();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});

describe("NamespaceList language column", () => {
  beforeEach(() => {
    mockNamespaces = [
      { namespaceId: "ns-en", name: "en-ns", status: "ACTIVE", language: "en" },
      { namespaceId: "ns-ja", name: "ja-ns", status: "ACTIVE", language: "ja" },
      {
        namespaceId: "ns-pt",
        name: "pt-ns",
        status: "ACTIVE",
        language: "pt-BR",
      },
    ];
  });

  it("shows each namespace language read-only with a human label", () => {
    render(<NamespaceList />, { wrapper });
    expect(
      screen.getByRole("columnheader", { name: /language/i }),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("row", { name: /en-ns/i })).getByText(
        "English (en)",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("row", { name: /ja-ns/i })).getByText(
        "Japanese (ja)",
      ),
    ).toBeInTheDocument();
  });

  it("shows a zh namespace as Chinese (zh), and a zh-Hans one as its raw tag", () => {
    mockNamespaces = [
      { namespaceId: "ns-zh", name: "zh-ns", status: "ACTIVE", language: "zh" },
      {
        namespaceId: "ns-hans",
        name: "hans-ns",
        status: "ACTIVE",
        language: "zh-Hans",
      },
    ];
    render(<NamespaceList />, { wrapper });
    expect(
      within(screen.getByRole("row", { name: /zh-ns/i })).getByText(
        "Chinese (zh)",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("row", { name: /hans-ns/i })).getByText(
        "zh-Hans",
      ),
    ).toBeInTheDocument();
  });

  it("shows an unknown language tag as the raw tag", () => {
    render(<NamespaceList />, { wrapper });
    expect(
      within(screen.getByRole("row", { name: /pt-ns/i })).getByText("pt-BR"),
    ).toBeInTheDocument();
  });

  it("labels the offered languages in the application locale", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(<NamespaceList />, { wrapper: localizedWrapper });
      expect(
        await screen.findByRole("columnheader", { name: /语言/ }),
      ).toBeInTheDocument();
      expect(
        within(screen.getByRole("row", { name: /ja-ns/i })).getByText(
          "日文（ja）",
        ),
      ).toBeInTheDocument();
      expect(
        within(screen.getByRole("row", { name: /en-ns/i })).getByText(
          "英文（en）",
        ),
      ).toBeInTheDocument();
      // A tag the console did not author is shown as-is in every locale.
      expect(
        within(screen.getByRole("row", { name: /pt-ns/i })).getByText("pt-BR"),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});

describe("NamespaceList status column", () => {
  beforeEach(() => {
    mockNamespaces = [
      { namespaceId: "ns-a", name: "active-ns", status: "ACTIVE" },
      { namespaceId: "ns-b", name: "archived-ns", status: "ARCHIVED" },
    ];
  });

  it("has an agent access column that asks for each row's own namespace", () => {
    render(<NamespaceList />, { wrapper });
    expect(
      screen.getByRole("columnheader", { name: /Agent access/ }),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("row", { name: /active-ns/i })).getByTestId(
        "agent-access-status",
      ),
    ).toHaveTextContent("ns-a:brief");
    expect(
      within(screen.getByRole("row", { name: /archived-ns/i })).getByTestId(
        "agent-access-status",
      ),
    ).toHaveTextContent("ns-b:brief");
  });

  it("shows the status as a word in English", () => {
    render(<NamespaceList />, { wrapper });
    expect(
      within(screen.getByRole("row", { name: /active-ns/i })).getByText(
        "Active",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("ACTIVE")).not.toBeInTheDocument();
  });

  it("shows the status in Chinese, matching the status filter", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(<NamespaceList />, { wrapper: localizedWrapper });
      await screen.findByRole("columnheader", { name: /状态/ });
      expect(
        within(screen.getByRole("row", { name: /active-ns/i })).getByText(
          "已启用",
        ),
      ).toBeInTheDocument();
      expect(
        within(screen.getByRole("row", { name: /archived-ns/i })).getByText(
          "已归档",
        ),
      ).toBeInTheDocument();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});

describe("NamespaceList filter and sort follow the shown status", () => {
  beforeEach(() => {
    mockNamespaces = [
      { namespaceId: "ns-a", name: "alpha-ns", status: "ACTIVE" },
      { namespaceId: "ns-b", name: "bravo-ns", status: "ARCHIVED" },
      { namespaceId: "ns-c", name: "charlie-ns", status: "DELETED" },
      { namespaceId: "ns-d", name: "delta-ns", status: "DELETE_FAILED" },
    ];
  });

  const shownNames = () =>
    screen
      .getAllByRole("row")
      .map((row) => row.textContent ?? "")
      .map((text) => /(alpha|bravo|charlie|delta)-ns/.exec(text)?.[0])
      .filter((name): name is string => Boolean(name));

  const inChinese = async (body: () => Promise<void>) => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(<NamespaceList />, { wrapper: localizedWrapper });
      await screen.findByRole("columnheader", { name: /状态/ });
      await body();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  };

  it("finds a row by the Chinese status word shown in the cell", async () => {
    await inChinese(async () => {
      const user = userEvent.setup();
      await user.type(screen.getByPlaceholderText("查找数据域"), "已启用");
      await waitFor(() => expect(shownNames()).toEqual(["alpha-ns"]));
    });
  });

  it("still finds a row by the API value and by name", async () => {
    const user = userEvent.setup();
    render(<NamespaceList />, { wrapper });
    const filter = screen.getByPlaceholderText("Find namespaces");
    await user.type(filter, "ARCHIVED");
    await waitFor(() => expect(shownNames()).toEqual(["bravo-ns"]));
    await user.clear(filter);
    await user.type(filter, "Delete failed");
    await waitFor(() => expect(shownNames()).toEqual(["delta-ns"]));
    await user.clear(filter);
    await user.type(filter, "charlie");
    await waitFor(() => expect(shownNames()).toEqual(["charlie-ns"]));
  });

  it("sorts the status column by the Chinese label", async () => {
    await inChinese(async () => {
      const user = userEvent.setup();
      await user.click(
        within(screen.getByRole("columnheader", { name: /状态/ })).getByText(
          "状态",
        ),
      );
      // 删除失败 < 已归档 < 已启用 < 已删除 in Chinese (pinyin) collation;
      // the API values would sort ACTIVE first.
      await waitFor(() =>
        expect(shownNames()).toEqual([
          "delta-ns",
          "bravo-ns",
          "alpha-ns",
          "charlie-ns",
        ]),
      );
    });
  });
});

describe("NamespaceList delete confirmation modal", () => {
  beforeEach(() => {
    mockNamespaces = [
      {
        namespaceId: "ns-1",
        name: "sales-data",
        status: NamespaceStatus.ARCHIVED,
        sourceCount: 3,
      },
    ];
    mockDeleteMutate.mockReset();
  });

  async function openDeleteModal() {
    const user = userEvent.setup();
    render(<NamespaceList />, { wrapper });

    const row = screen.getByRole("row", { name: /sales-data/i });
    const checkbox = within(row).getByRole("checkbox");
    await user.click(checkbox);

    const dropdownTrigger = screen.getByRole("button", {
      name: /change status/i,
    });
    await user.click(dropdownTrigger);
    const deleteItem = await screen.findByRole("menuitem", {
      name: /delete/i,
    });
    await user.click(deleteItem);

    return user;
  }

  it("shows a warning that deletion is permanent and cascades to all resources", async () => {
    await openDeleteModal();

    expect(
      screen.getByText(/this action cannot be undone/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/all data sources/i)).toBeInTheDocument();
    expect(screen.getByText(/all metric definitions/i)).toBeInTheDocument();
    expect(screen.getByText(/all ontology data/i)).toBeInTheDocument();
    expect(screen.getByText(/role and permission grants/i)).toBeInTheDocument();
    expect(
      screen.getByText(/athena workgroup and datazone project/i),
    ).toBeInTheDocument();
  });

  it("Delete button is disabled until the namespace name is typed exactly", async () => {
    const user = await openDeleteModal();

    const dialog = screen.getByRole("dialog");
    const deleteButton = within(dialog).getByRole("button", {
      name: /^delete$/i,
    });
    expect(deleteButton).toBeDisabled();

    const confirmInput = screen.getByPlaceholderText("sales-data");
    await user.type(confirmInput, "sales-dat");
    expect(deleteButton).toBeDisabled();

    await user.type(confirmInput, "a");
    expect(deleteButton).toBeEnabled();
  });

  it("calls deleteNamespace.mutate only after exact confirmation and click", async () => {
    const user = await openDeleteModal();

    const confirmInput = screen.getByPlaceholderText("sales-data");
    await user.type(confirmInput, "sales-data");

    const dialog = screen.getByRole("dialog");
    const deleteButton = within(dialog).getByRole("button", {
      name: /^delete$/i,
    });
    await user.click(deleteButton);

    // after the closing to agents has been answered
    await waitFor(() => expect(mockDeleteMutate).toHaveBeenCalledTimes(1));
    expect(mockDeleteMutate).toHaveBeenCalledWith(
      { namespaceId: "ns-1" },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });

  async function confirmDeletion(user: ReturnType<typeof userEvent.setup>) {
    await user.type(screen.getByPlaceholderText("sales-data"), "sales-data");
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: /^delete$/i,
      }),
    );
  }

  it("asks about agent access only while a deletion is being confirmed, and for that namespace", async () => {
    closing.askedFor.length = 0;
    render(<NamespaceList />, { wrapper });
    expect(new Set(closing.askedFor)).toEqual(new Set([""]));
    cleanup();
    await openDeleteModal();
    expect(closing.askedFor).toContain("ns-1");
    expect(screen.getByTestId("agent-access-deletion-note")).toHaveTextContent(
      "ns-1",
    );
  });

  it("closes the namespace to agents first, then deletes it", async () => {
    closing.order.length = 0;
    closing.succeeds = true;
    mockDeleteMutate.mockImplementation(() => {
      closing.order.push("delete ns-1");
    });
    const user = await openDeleteModal();
    await confirmDeletion(user);
    await waitFor(() => expect(mockDeleteMutate).toHaveBeenCalledTimes(1));
    expect(closing.order).toEqual(["close ns-1", "delete ns-1"]);
    expect(screen.queryByText(/was not closed to agents/)).toBeNull();
  });

  it("a closing that does not succeed does not stop the deletion, and the page says so", async () => {
    closing.order.length = 0;
    closing.succeeds = false;
    mockDeleteMutate.mockImplementation(
      (_variables: unknown, options?: { onSuccess?: () => void }) => {
        closing.order.push("delete ns-1");
        options?.onSuccess?.(); // COA accepted the deletion
      },
    );
    try {
      const user = await openDeleteModal();
      await confirmDeletion(user);
      await waitFor(() => expect(mockDeleteMutate).toHaveBeenCalledTimes(1));
      expect(closing.order).toEqual(["close ns-1", "delete ns-1"]);
      expect(
        await screen.findByText(/was not closed to agents before its deletion/),
      ).toBeInTheDocument();
    } finally {
      closing.succeeds = true;
    }
  });

  // When the closing fails AND the deletion fails, the namespace is still
  // there, still open to agents and still queryable: the page does not warn
  // about a deleted namespace that was not closed first.
  it("does not speak of a deleted namespace when the deletion itself failed", async () => {
    closing.order.length = 0;
    closing.succeeds = false;
    mockDeleteMutate.mockImplementation(
      (_variables: unknown, options?: { onError?: (error: Error) => void }) => {
        closing.order.push("delete ns-1");
        options?.onError?.(new Error("blocked by a running operation"));
      },
    );
    try {
      const user = await openDeleteModal();
      await confirmDeletion(user);
      await waitFor(() => expect(mockDeleteMutate).toHaveBeenCalledTimes(1));
      expect(await screen.findByText(/Delete failed/)).toBeInTheDocument();
      expect(
        screen.queryByText(/was not closed to agents before its deletion/),
      ).toBeNull();
    } finally {
      closing.succeeds = true;
    }
  });

  it("Cancel closes the modal without deleting", async () => {
    const user = await openDeleteModal();

    const cancelButton = screen.getByRole("button", { name: /^cancel$/i });
    await user.click(cancelButton);

    expect(mockDeleteMutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

// The service decides who may create a namespace; the page knows the person's
// own grants and says before the form what their roles do not include, so
// nobody fills it in, confirms, and only then reads a refusal.
describe("NamespaceList — creating a namespace is offered to those whose roles include it", () => {
  const grant = (role: string, namespaceId?: string) =>
    ({
      grantId: `${role}-${namespaceId ?? "platform"}`,
      namespaceId,
      principalType: "GROUP",
      principalId: "launchpad-users",
      role,
    }) as GrantSummary;

  function renderAs(grants: GrantSummary[] | undefined) {
    window.localStorage.setItem("console.language", "zh-CN");
    mockNamespaces = [
      { namespaceId: "ns-1", name: "sales-data", status: NamespaceStatus.ACTIVE },
    ];
    return render(
      <OwnGrantsFixture grants={grants}>
        <NamespaceList />
      </OwnGrantsFixture>,
      { wrapper: localizedWrapper },
    );
  }

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("a business user sees it disabled, and why, with whom to ask", async () => {
    renderAs([grant("ontology-analyst", "ns-1")]);
    const button = await screen.findByTestId("namespace-create");
    expect(button).toHaveAttribute("aria-disabled", "true");
    await userEvent.hover(button);
    // In the tooltip, and as the button's description for a screen reader.
    expect(
      (
        await screen.findAllByText(
          "创建数据域需要“数据域创建者”角色，由平台管理员授予。需要的话，请联系平台管理员。",
        )
      ).length,
    ).toBeGreaterThan(0);
  });

  it("an owner of a namespace is not a creator of namespaces", async () => {
    renderAs([grant("namespace-owner", "ns-1")]);
    expect(await screen.findByTestId("namespace-create")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("a holder of the creator role is offered it, with nothing of anybody else's in the list", async () => {
    renderAs([grant("namespace-creator")]);
    const button = await screen.findByTestId("namespace-create");
    expect(button).not.toHaveAttribute("aria-disabled", "true");
    expect(button).toBeEnabled();
  });

  it("a platform viewer is not: reading everything is not creating", async () => {
    renderAs([grant("platform-viewer")]);
    expect(await screen.findByTestId("namespace-create")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("a platform administrator is offered it", async () => {
    renderAs([grant("platform-admin")]);
    const button = await screen.findByTestId("namespace-create");
    expect(button).not.toHaveAttribute("aria-disabled", "true");
    expect(button).toBeEnabled();
  });

  it("while the grants are not known nothing is taken away: the service decides", async () => {
    renderAs(undefined);
    expect(await screen.findByTestId("namespace-create")).toBeEnabled();
  });
});

describe("getStatusActionItems", () => {
  const byId = (items: ReturnType<typeof getStatusActionItems>, id: string) =>
    items.find((i) => i.id === id)!;

  it("always returns Activate, Archive, and Delete", () => {
    const items = getStatusActionItems(NamespaceStatus.ACTIVE);
    expect(items.map((i) => i.text)).toEqual(["Activate", "Archive", "Delete"]);
  });

  it("ACTIVE: only Archive is enabled", () => {
    const items = getStatusActionItems(NamespaceStatus.ACTIVE);
    expect(byId(items, NamespaceStatus.ARCHIVED).disabled).toBe(false);
    expect(byId(items, NamespaceStatus.ACTIVE).disabled).toBe(true);
    expect(byId(items, NamespaceStatus.DELETED).disabled).toBe(true);
  });

  it("ARCHIVED: Activate and Delete are enabled, Archive disabled", () => {
    const items = getStatusActionItems(NamespaceStatus.ARCHIVED);
    expect(byId(items, NamespaceStatus.ACTIVE).disabled).toBe(false);
    expect(byId(items, NamespaceStatus.DELETED).disabled).toBe(false);
    expect(byId(items, NamespaceStatus.ARCHIVED).disabled).toBe(true);
  });

  it("DELETE_FAILED: only Delete is enabled", () => {
    const items = getStatusActionItems(NamespaceStatus.DELETE_FAILED);
    expect(byId(items, NamespaceStatus.DELETED).disabled).toBe(false);
    expect(byId(items, NamespaceStatus.ACTIVE).disabled).toBe(true);
    expect(byId(items, NamespaceStatus.ARCHIVED).disabled).toBe(true);
  });

  it("DELETED: every action is disabled", () => {
    const items = getStatusActionItems(NamespaceStatus.DELETED);
    expect(items.every((i) => i.disabled)).toBe(true);
  });

  it("DELETING: every action is disabled (system-managed, no user-initiated transitions)", () => {
    const items = getStatusActionItems(NamespaceStatus.DELETING);
    expect(items.every((i) => i.disabled)).toBe(true);
  });

  it("undefined status: every action is disabled", () => {
    const items = getStatusActionItems(undefined);
    expect(items.every((i) => i.disabled)).toBe(true);
  });
});

describe("getHeaderCounterText", () => {
  it("shows just the total when nothing is selected", () => {
    expect(getHeaderCounterText(2, 0)).toBe("(2)");
  });

  it("shows selected/total when rows are selected (selected first)", () => {
    expect(getHeaderCounterText(2, 1)).toBe("(1/2 selected)");
  });

  it("handles all rows selected", () => {
    expect(getHeaderCounterText(2, 2)).toBe("(2/2 selected)");
  });
});
