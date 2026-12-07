import "@testing-library/jest-dom/vitest";
import { useQueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useEffect, type ReactNode } from "react";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { LANGUAGE_KEY, setLanguage } from "../lib/language";
import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import { useBreadcrumbs, type BreadcrumbItem } from "../coa/components/BreadcrumbProvider";
import { CoaLayout } from "./CoaLayout";

// The namespace list comes from COA's control plane; everything else in the adapter is real.
// One data domain unless a test names more (the first is what a page gets when its address
// names none).
const SALES = { namespaceId: "ns-sales", name: "sales", displayName: "销售数据域" };
const SUPPLY = { namespaceId: "ns-supply", name: "supply", displayName: "供应链数据域" };
const domains = vi.hoisted(() => ({ list: [] as { namespaceId: string; name: string; displayName: string }[] }));

vi.mock("@api-hooks", async (original) => ({
  ...(await original<typeof import("@api-hooks")>()),
  useListNamespaces: () => ({
    data: { pages: [{ namespaces: domains.list }] },
    isLoading: false,
    hasNextPage: false,
    isFetching: false,
    isFetchNextPageError: false,
    fetchNextPage: vi.fn(),
  }),
  useGetNamespace: () => ({ isSuccess: false, isError: false, isLoading: false }),
}));

// The console is signed in as a person with an account (CoaSession's own behaviour:
// CoaSession.test.tsx).
const SESSION: AuthContextValue = {
  authRequired: true,
  username: "builder",
  userId: "usr_0001",
  role: "member",
  email: "builder@example.com",
  accountExpiresAt: null,
  isAdmin: false,
  can: () => false,
  logout: async () => undefined,
};

function Console({ children, session = SESSION }: { children: ReactNode; session?: AuthContextValue }) {
  return <AuthContext.Provider value={session}>{children}</AuthContext.Provider>;
}

function renderAt(path: string, session: AuthContextValue = SESSION) {
  return render(
    <Console session={session}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<CoaLayout />}>
            <Route path="namespaces" element={<p>the domain list page</p>} />
            <Route path="namespaces/:namespaceId/sources" element={<p>the sources page</p>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </Console>,
  );
}

describe("CoaLayout, the adapter between the Launchpad shell and COA's pages", () => {
  let requested: string[];
  beforeEach(async () => {
    // the suite's setup chooses English; the console with nothing chosen is Chinese. The
    // layout's own labels come from the console's catalogue (i18next), which follows.
    window.localStorage.removeItem(LANGUAGE_KEY);
    await i18n.changeLanguage("zh-CN");
    domains.list = [SALES];
    requested = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requested.push(url);
        if (url.endsWith("/runtime-config.json"))
          return new Response(JSON.stringify({ region: "cn-northwest-1", authority: "https://idp.invalid/realms/coa", clientId: "coa-web", apiEndpoint: "/api/coa/data" }));
        return new Response("{}", { status: 404 });
      }),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders the routed page inside Cloudscape's AppLayout, with the contexts it needs", async () => {
    const { container } = renderAt("/namespaces/ns-sales/sources");
    expect(await screen.findByText("the sources page")).toBeInTheDocument();
    // inside the COA root, under an AppLayout
    const root = container.querySelector(".coa-root");
    expect(root?.querySelector('[class*="awsui_"]')).not.toBeNull();
    expect(root).toContainElement(screen.getByText("the sources page"));
    // the runtime configuration was read from this origin
    expect(requested.some((u) => u.endsWith("/runtime-config.json"))).toBe(true);
  });

  it("puts the domain bar above a data domain's pages, outside the COA root, in the console's language", async () => {
    const { container } = renderAt("/namespaces/ns-sales/sources");
    await screen.findByText("the sources page");
    const bar = screen.getByTestId("coa-domain-bar");
    expect(bar.closest(".coa-root")).toBeNull();
    expect(bar).toHaveTextContent("销售数据域");
    await waitFor(() => expect(screen.getByRole("tab", { name: "数据源" })).toHaveAttribute("aria-selected", "true"));
    // AppLayout is told the header above it is the top bar plus this bar
    expect(container.querySelector(".coa-header-measure.with-bar")).not.toBeNull();
  });

  it("marks the tab a sub-page belongs to: a proposal is Induction, the graph is Explorer", async () => {
    const pages = (
      <>
        <Route path="namespaces/:namespaceId/ontology/proposals/:proposalId" element={<p>a proposal</p>} />
        <Route path="namespaces/:namespaceId/ontology/graph" element={<p>the graph</p>} />
      </>
    );
    const at = (path: string) =>
      render(
        <Console>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route element={<CoaLayout />}>{pages}</Route>
            </Routes>
          </MemoryRouter>
        </Console>,
      );
    const first = at("/namespaces/ns-sales/ontology/proposals/p-1");
    await screen.findByText("a proposal");
    await waitFor(() => expect(screen.getByRole("tab", { name: "归纳" })).toHaveAttribute("aria-selected", "true"));
    first.unmount();
    at("/namespaces/ns-sales/ontology/graph");
    await screen.findByText("the graph");
    await waitFor(() => expect(screen.getByRole("tab", { name: "本体浏览" })).toHaveAttribute("aria-selected", "true"));
    expect(screen.getByRole("tab", { name: "归纳" })).toHaveAttribute("aria-selected", "false");
  });

  it("is English when English is the console's language, and changes with the console's switch", async () => {
    setLanguage("en");
    renderAt("/namespaces/ns-sales/sources");
    await screen.findByText("the sources page");
    await waitFor(() => expect(screen.getByRole("tab", { name: "Sources" })).toBeInTheDocument());
    expect(screen.queryByRole("tab", { name: "数据源" })).toBeNull();

    act(() => setLanguage("zh-CN"));
    await waitFor(() => expect(screen.getByRole("tab", { name: "数据源" })).toBeInTheDocument());
    expect(screen.queryByRole("tab", { name: "Sources" })).toBeNull();
  });

  describe("on the query history pages", () => {
    function Where() {
      return <p data-testid="address">{useLocation().pathname}</p>;
    }
    const historyAt = (path: string) =>
      render(
        <Console>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route element={<CoaLayout />}>
                <Route
                  path="query-history"
                  element={
                    <>
                      <p>the history list</p>
                      <Where />
                    </>
                  }
                />
                <Route
                  path="query-history/:namespaceId/:requestId"
                  element={
                    <>
                      <p>one record</p>
                      <Where />
                      <Link to="/query-history">back to the list</Link>
                    </>
                  }
                />
                <Route path="namespaces/:namespaceId/sources" element={<p>the sources page</p>} />
              </Route>
            </Routes>
          </MemoryRouter>
        </Console>,
      );
    const domainShown = () => screen.getByTestId("coa-domain-select").querySelector("b")?.textContent;
    const choose = async (name: string) => {
      fireEvent.click(screen.getByTestId("coa-domain-select"));
      fireEvent.click(await screen.findByRole("option", { name }));
    };

    beforeEach(() => {
      domains.list = [SALES, SUPPLY];
    });

    // The console's runtime-config.json (stubbed above as the host writes it) has no key
    // for query history: none of this may wait for one.
    it("the bar has a tab for them, marked on the list and on a record", async () => {
      const list = historyAt("/query-history");
      await screen.findByText("the history list");
      await waitFor(() => expect(screen.getByRole("tab", { name: "查询历史" })).toHaveAttribute("aria-selected", "true"));
      list.unmount();
      historyAt("/query-history/ns-supply/req-1");
      await screen.findByText("one record");
      await waitFor(() => expect(screen.getByRole("tab", { name: "查询历史" })).toHaveAttribute("aria-selected", "true"));
    });

    it("the tab opens the list from another page of the domain", async () => {
      historyAt("/namespaces/ns-supply/sources");
      await screen.findByText("the sources page");
      fireEvent.click(screen.getByRole("tab", { name: "查询历史" }));
      await screen.findByText("the history list");
      // of the domain the reader was in, not of the first one
      expect(domainShown()).toBe("供应链数据域");
    });

    it("choosing another data domain on the list stays on the list", async () => {
      historyAt("/query-history");
      await screen.findByText("the history list");
      expect(domainShown()).toBe("销售数据域");
      await choose("供应链数据域");
      await waitFor(() => expect(domainShown()).toBe("供应链数据域"));
      expect(screen.getByTestId("address")).toHaveTextContent("/query-history");
      expect(screen.getByText("the history list")).toBeInTheDocument();
      expect(screen.queryByText("the sources page")).toBeNull();
    });

    it("a record's page shows the data domain of the record, not the default one", async () => {
      historyAt("/query-history/ns-supply/req-1");
      await screen.findByText("one record");
      expect(domainShown()).toBe("供应链数据域");
      // and the other pages of the bar are that domain's
      fireEvent.click(screen.getByRole("tab", { name: "数据源" }));
      await screen.findByText("the sources page");
      expect(domainShown()).toBe("供应链数据域");
    });

    it("the list reached from a record is that record's domain's", async () => {
      historyAt("/query-history/ns-supply/req-1");
      await screen.findByText("one record");
      fireEvent.click(screen.getByText("back to the list"));
      await screen.findByText("the history list");
      expect(domainShown()).toBe("供应链数据域");
    });

    it("choosing another data domain on a record goes to that domain's list", async () => {
      historyAt("/query-history/ns-supply/req-1");
      await screen.findByText("one record");
      await choose("销售数据域");
      await screen.findByText("the history list");
      expect(screen.getByTestId("address")).toHaveTextContent("/query-history");
      expect(domainShown()).toBe("销售数据域");
      expect(within(screen.getByTestId("coa-domain-bar")).getByRole("tab", { name: "查询历史" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
    });
  });

  describe("the breadcrumb trail", () => {
    /** A page that says where it is, as the real pages do (coa/api-hooks/use-breadcrumb-trail). */
    function Page({ name, trail }: { name: string; trail?: BreadcrumbItem[] }) {
      const { setBreadcrumbs, clearBreadcrumbs } = useBreadcrumbs();
      useEffect(() => {
        if (!trail) return;
        setBreadcrumbs(trail);
        return () => clearBreadcrumbs();
      }, [trail, setBreadcrumbs, clearBreadcrumbs]);
      return (
        <>
          <p>{name}</p>
          <p data-testid="address">{useLocation().pathname + useLocation().hash}</p>
        </>
      );
    }
    const SOURCES: BreadcrumbItem[] = [
      { text: "数据语义中心" },
      { text: "销售数据域", href: "/namespaces/ns-sales" },
      { text: "数据源", href: "/namespaces/ns-sales/sources" },
      { text: "订单库" },
    ];
    const LIST: BreadcrumbItem[] = [{ text: "数据语义中心" }, { text: "管理" }, { text: "数据域" }];
    const pagesAt = (path: string) =>
      render(
        <Console>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route element={<CoaLayout />}>
                <Route path="namespaces" element={<Page name="the domain list" trail={LIST} />} />
                <Route path="namespaces/:namespaceId" element={<Page name="one domain" />} />
                <Route path="namespaces/:namespaceId/sources" element={<Page name="the sources" />} />
                <Route path="namespaces/:namespaceId/sources/:sourceId" element={<Page name="one source" trail={SOURCES} />} />
                <Route path="mcp" element={<Page name="the mcp page" />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </Console>,
      );
    const trail = () => within(screen.getByRole("navigation", { name: "面包屑导航" }));
    const crumbs = () => trail().getAllByRole("listitem").map((item) => item.textContent);

    it("is inside the pages' own area, with the console's name for it", async () => {
      const { container } = pagesAt("/namespaces/ns-sales/sources/src-orders");
      await screen.findByText("one source");
      expect(container.querySelector(".coa-root")).toContainElement(screen.getByTestId("coa-breadcrumbs"));
      await waitFor(() => expect(crumbs()).toEqual(["数据语义中心", "销售数据域", "数据源", "订单库"]));
    });

    it("on the data-domain list nothing is a link: the group, the menu section and the page itself", async () => {
      pagesAt("/namespaces");
      await screen.findByText("the domain list");
      await waitFor(() => expect(crumbs()).toEqual(["数据语义中心", "管理", "数据域"]));
      expect(trail().queryAllByRole("link")).toEqual([]);
      fireEvent.click(trail().getByText("数据语义中心"));
      fireEvent.click(trail().getByText("管理"));
      // a click on either adds no fragment (/namespaces#0, /namespaces#1) to the address
      expect(screen.getByTestId("address")).toHaveTextContent(/^\/namespaces$/);
      expect(screen.getByText("the domain list")).toBeInTheDocument();
    });

    it("every link of a trail carries the page's address and a click opens that page", async () => {
      pagesAt("/namespaces/ns-sales/sources/src-orders");
      await screen.findByText("one source");
      await waitFor(() => expect(trail().getAllByRole("link")).toHaveLength(2));
      expect(trail().getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
        "/namespaces/ns-sales",
        "/namespaces/ns-sales/sources",
      ]);
      fireEvent.click(trail().getByRole("link", { name: "数据源" }));
      await screen.findByText("the sources");
      expect(screen.getByTestId("address")).toHaveTextContent(/^\/namespaces\/ns-sales\/sources$/);
    });

    it("and the data domain's own link opens the data domain", async () => {
      pagesAt("/namespaces/ns-sales/sources/src-orders");
      await screen.findByText("one source");
      fireEvent.click(await screen.findByRole("link", { name: "销售数据域" }));
      await screen.findByText("one domain");
      expect(screen.getByTestId("address")).toHaveTextContent(/^\/namespaces\/ns-sales$/);
    });

    it("a page that publishes none gets the sidebar's words for it, as text", async () => {
      pagesAt("/mcp");
      await screen.findByText("the mcp page");
      expect(crumbs()).toEqual(["数据语义中心", "MCP 接入"]);
      expect(trail().queryAllByRole("link")).toEqual([]);
      expect(trail().getByText("MCP 接入").closest("[aria-current]")).toHaveAttribute("aria-current", "page");
    });

    it("follows the console's language", async () => {
      setLanguage("en");
      pagesAt("/mcp");
      await screen.findByText("the mcp page");
      const english = within(await screen.findByRole("navigation", { name: "Breadcrumbs" }));
      expect(english.getAllByRole("listitem").map((item) => item.textContent)).toEqual(["Data semantics", "External access (MCP)"]);
    });
  });

  it("shows no domain bar on the domain list", async () => {
    const { container } = renderAt("/namespaces");
    await screen.findByText("the domain list page");
    expect(screen.queryByTestId("coa-domain-bar")).toBeNull();
    expect(container.querySelector(".coa-header-measure")).not.toBeNull();
    expect(container.querySelector(".coa-header-measure.with-bar")).toBeNull();
  });

  it("for the built-in administrator: a notice, and not one request — not even the runtime configuration", async () => {
    renderAt("/namespaces/ns-sales/sources", { ...SESSION, userId: null, username: "admin", role: "admin", isAdmin: true });
    expect(await screen.findByTestId("coa-no-identity")).toBeInTheDocument();
    expect(screen.queryByText("the sources page")).toBeNull();
    expect(screen.queryByTestId("coa-domain-bar")).toBeNull();
    expect(requested).toEqual([]);
  });

  it("keeps what one person loaded out of the next person's pages: one query cache each", async () => {
    const caches: unknown[] = [];
    function Probe() {
      caches.push(useQueryClient());
      return <p>the sources page</p>;
    }
    const tree = (session: AuthContextValue) => (
      <Console session={session}>
        <MemoryRouter initialEntries={["/namespaces/ns-sales/sources"]}>
          <Routes>
            <Route element={<CoaLayout />}>
              <Route path="namespaces/:namespaceId/sources" element={<Probe />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </Console>
    );
    const { rerender } = render(tree(SESSION));
    await screen.findByText("the sources page");
    const first = caches[caches.length - 1];
    rerender(tree({ ...SESSION }));
    await screen.findByText("the sources page");
    expect(caches[caches.length - 1]).toBe(first); // the same person: the same cache
    rerender(tree({ ...SESSION, userId: "usr_0002", username: "other" }));
    await screen.findByText("the sources page");
    await waitFor(() => expect(caches[caches.length - 1]).not.toBe(first));
  });

  it("marks <body> while a COA page is mounted, and only then", async () => {
    const { unmount } = renderAt("/namespaces/ns-sales/sources");
    await screen.findByText("the sources page");
    expect(document.body.classList.contains("coa-body")).toBe(true);
    unmount();
    expect(document.body.classList.contains("coa-body")).toBe(false);
  });
});
