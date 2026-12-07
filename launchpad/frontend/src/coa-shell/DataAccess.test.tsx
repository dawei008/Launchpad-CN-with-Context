import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { LANGUAGE_KEY, setLanguage } from "../lib/language";
import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import { CoaLayout } from "./CoaLayout";

// COA's API, as the control-plane client sees it: one answer per operation, set by each
// test. Everything else in the layout is real (the hooks, the query cache, the providers).
type Answer = () => Promise<unknown>;
const { api, calls, caches, forced } = vi.hoisted(() => ({
  api: { list: (async () => ({})) as Answer, ownGrants: (async () => ({})) as Answer },
  calls: [] as string[],
  caches: [] as QueryClient[],
  // query defaults a test lays over the layout's own (the cache is made when the layout mounts)
  forced: { current: undefined as { retry: false } | undefined },
}));

// The layout keeps one query cache per signed-in person. A test is a new tab: empty them
// between tests.
vi.mock("@tanstack/react-query", async (original) => {
  const real = await original<typeof import("@tanstack/react-query")>();
  class TrackedQueryClient extends real.QueryClient {
    constructor(...args: ConstructorParameters<typeof real.QueryClient>) {
      super(...args);
      caches.push(this);
    }
    setQueryDefaults: InstanceType<typeof real.QueryClient>["setQueryDefaults"] = (key, options) =>
      super.setQueryDefaults(key, forced.current ? { ...options, ...forced.current } : options);
  }
  return { ...real, QueryClient: TrackedQueryClient };
});

vi.mock("../coa/components/ControlPlaneClientProvider", () => ({
  ControlPlaneClientProvider: ({ children }: { children: React.ReactNode }) => children,
  useControlPlaneClient: () => ({
    send: (command: object) => {
      const name = command.constructor.name;
      calls.push(name);
      if (name === "ListNamespacesCommand") return api.list();
      if (name === "ListPrincipalGrantsCommand") return api.ownGrants();
      return Promise.reject(refusal(403));
    },
  }),
}));

// The console is signed in as a person with an account (CoaSession's own behaviour:
// CoaSession.test.tsx).
const SESSION: AuthContextValue = {
  authRequired: true,
  username: "newcomer",
  userId: "usr_0001",
  role: "member",
  email: "newcomer@example.com",
  accountExpiresAt: null,
  isAdmin: false,
  can: () => false,
  logout: async () => undefined,
};

/** What the generated client throws for an HTTP status. */
function refusal(status: number) {
  return Object.assign(new Error(status === 403 ? "Forbidden" : "Internal server error"), {
    $metadata: { httpStatusCode: status },
  });
}

const refused: Answer = () => Promise.reject(refusal(403));
const noGrants: Answer = async () => ({ grants: [] });
const oneGrant: Answer = async () => ({ grants: [{ grantId: "g-1", namespaceId: "ns-sales", role: "data-analyst" }] });
const oneDomain: Answer = async () => ({ namespaces: [{ namespaceId: "ns-sales", name: "sales", displayName: "销售数据域" }] });

const PAGES: [path: string, text: string][] = [
  ["/namespaces", "the domain list page"],
  ["/namespaces/ns-sales/sources", "the sources page"],
  ["/playground", "the playground page"],
  ["/mcp", "the mcp page"],
  ["/system-health", "the system health page"],
  ["/query-history", "the query history page"],
];

function renderAt(path: string, session: AuthContextValue = SESSION) {
  return render(
    <AuthContext.Provider value={session}>
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={<CoaLayout />}>
          <Route path="namespaces" element={<p>the domain list page</p>} />
          <Route path="namespaces/:namespaceId/sources" element={<p>the sources page</p>} />
          <Route path="playground" element={<p>the playground page</p>} />
          <Route path="mcp" element={<p>the mcp page</p>} />
          <Route path="system-health" element={<p>the system health page</p>} />
          <Route path="query-history" element={<p>the query history page</p>} />
        </Route>
        {/* a page of the console, outside the data pages' layout ("My access") */}
        <Route path="v2/my-access" element={<p>the page about my own account</p>} />
      </Routes>
    </MemoryRouter>
    </AuthContext.Provider>,
  );
}

const count = (name: string) => calls.filter((c) => c === name).length;

describe("the data pages for a console user who holds no grant on them", () => {
  beforeEach(async () => {
    // the console with nothing chosen is Chinese; the suite's setup chooses English
    window.localStorage.removeItem(LANGUAGE_KEY);
    await i18n.changeLanguage("zh-CN");
    calls.length = 0;
    api.list = refused;
    api.ownGrants = noGrants;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).endsWith("/runtime-config.json")
          ? new Response(JSON.stringify({ region: "cn-northwest-1", authority: "https://idp.invalid/realms/coa", clientId: "coa-web", apiEndpoint: "/api/coa/data" }))
          : new Response("{}", { status: 404 }),
      ),
    );
  });
  afterEach(() => {
    cleanup();
    caches.forEach((cache) => cache.clear());
    vi.unstubAllGlobals();
  });

  it.each(PAGES)("says so in words instead of mounting %s", async (path, text) => {
    const { container } = renderAt(path);
    const notice = await screen.findByTestId("coa-no-grant");
    expect(notice).toHaveTextContent("你还没有任何数据域的权限，请联系管理员。");
    // a notice, not an error
    expect(screen.getByRole("status")).toHaveTextContent("你还没有任何数据域的权限，请联系管理员。");
    expect(screen.queryByRole("alert")).toBeNull();
    // the page was never mounted, so it made no request of its own and shows no error panel
    expect(screen.queryByText(text)).toBeNull();
    expect(container.querySelector(".coa-root")).toBeNull();
    expect(screen.queryByTestId("coa-domain-bar")).toBeNull();
  });

  it("names the account to be granted and what happens next", async () => {
    renderAt("/namespaces");
    const notice = await screen.findByTestId("coa-no-grant");
    await waitFor(() => expect(notice).toHaveTextContent("当前登录账户：newcomer@example.com"));
    expect(notice).toHaveTextContent("平台管理员或某个数据域的所有者给你授权之后");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("数据语义中心");
  });

  it("names an account without an e-mail address by its login name", async () => {
    renderAt("/namespaces", { ...SESSION, email: "newcomer@platform.invalid" });
    const notice = await screen.findByTestId("coa-no-grant");
    await waitFor(() => expect(notice).toHaveTextContent("当前登录账户：newcomer"));
    expect(notice).not.toHaveTextContent("platform.invalid");
  });

  it("is in English when English is the console's language", async () => {
    setLanguage("en");
    renderAt("/system-health");
    const notice = await screen.findByTestId("coa-no-grant");
    expect(notice).toHaveTextContent("You don't have permission on any data domain yet. Ask an administrator for access.");
    expect(notice).not.toHaveTextContent("数据域");
  });

  it("does not repeat a refused list: the answer is the answer", async () => {
    renderAt("/namespaces");
    await screen.findByTestId("coa-no-grant");
    expect(count("ListNamespacesCommand")).toBe(1);
    expect(count("ListPrincipalGrantsCommand")).toBe(1);
  });

  // The page about the user's own account is a page of the console ("My access"), not
  // a data page: the notice leads there, and nothing of this layout stands in front of it.
  it("links to the page about the user's own account from the notice", async () => {
    renderAt("/system-health");
    await screen.findByTestId("coa-no-grant");
    fireEvent.click(screen.getByRole("link", { name: "查看我的账户和权限" }));
    expect(await screen.findByText("the page about my own account")).toBeInTheDocument();
  });

  it("opens the page after a grant, on 'check again'", async () => {
    renderAt("/namespaces/ns-sales/sources");
    await screen.findByTestId("coa-no-grant");
    api.list = oneDomain;
    api.ownGrants = oneGrant;
    fireEvent.click(screen.getByTestId("coa-no-grant-recheck"));
    expect(await screen.findByText("the sources page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
  });

  it("stays on the notice when 'check again' finds nothing new", async () => {
    renderAt("/namespaces");
    await screen.findByTestId("coa-no-grant");
    fireEvent.click(screen.getByTestId("coa-no-grant-recheck"));
    await waitFor(() => expect(count("ListNamespacesCommand")).toBe(2));
    expect(screen.getByTestId("coa-no-grant")).toBeInTheDocument();
    expect(screen.queryByText("the domain list page")).toBeNull();
  });

  it("holds the page back until the list has answered", async () => {
    let answer: (value: unknown) => void = () => {};
    api.list = () => new Promise((resolve) => (answer = resolve));
    renderAt("/system-health");
    expect(await screen.findByTestId("coa-access-pending")).toBeInTheDocument();
    expect(screen.queryByText("the system health page")).toBeNull();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
    answer({ namespaces: [] });
    expect(await screen.findByText("the system health page")).toBeInTheDocument();
  });
});

describe("the data pages for everyone else", () => {
  beforeEach(async () => {
    window.localStorage.removeItem(LANGUAGE_KEY);
    await i18n.changeLanguage("zh-CN");
    calls.length = 0;
    api.list = oneDomain;
    api.ownGrants = oneGrant;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).endsWith("/runtime-config.json")
          ? new Response(JSON.stringify({ region: "cn-northwest-1", authority: "https://idp.invalid/realms/coa", clientId: "coa-web", apiEndpoint: "/api/coa/data" }))
          : new Response("{}", { status: 404 }),
      ),
    );
  });
  afterEach(() => {
    cleanup();
    caches.forEach((cache) => cache.clear());
    vi.unstubAllGlobals();
  });

  it("mounts the page for a user the list answers, and never asks for their grants", async () => {
    renderAt("/system-health");
    expect(await screen.findByText("the system health page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
    expect(count("ListPrincipalGrantsCommand")).toBe(0);
  });

  it("mounts the page for a user with a grant whose list was refused: a 403 alone is not 'no grant'", async () => {
    // an authorizer that failed closed, or a token that was just rejected, answers 403 too
    api.list = refused;
    renderAt("/namespaces");
    expect(await screen.findByText("the domain list page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
  });

  it("asks for the list once more when the refusal was not about grants, and only once", async () => {
    let first = true;
    api.list = () => (first ? ((first = false), refused()) : oneDomain());
    renderAt("/namespaces/ns-sales/sources");
    expect(await screen.findByText("the sources page")).toBeInTheDocument();
    // the second answer filled the list the pages work from
    expect(await screen.findByTestId("coa-domain-bar")).toHaveTextContent("销售数据域");
    expect(count("ListNamespacesCommand")).toBe(2);
  });

  it("does not keep asking a list that stays refused to a user with grants", async () => {
    api.list = refused;
    renderAt("/namespaces");
    await screen.findByText("the domain list page");
    await waitFor(() => expect(count("ListNamespacesCommand")).toBe(2));
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(count("ListNamespacesCommand")).toBe(2);
  });

  it("mounts the page when the user's own grants cannot be read either", async () => {
    api.list = refused;
    api.ownGrants = refused;
    renderAt("/namespaces");
    expect(await screen.findByText("the domain list page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
  });

  it("mounts the page when the list fails some other way, without waiting for its retries", async () => {
    api.list = () => Promise.reject(refusal(500));
    renderAt("/namespaces");
    expect(await screen.findByText("the domain list page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
    expect(count("ListPrincipalGrantsCommand")).toBe(0);
  });

  it.each(PAGES)("says that this identity provider cannot serve the data pages instead of mounting %s", async (path, text) => {
    // what the console's host answers every data request with (backend data_pages.py, nginx)
    api.list = () =>
      Promise.reject(Object.assign(new Error("这个身份提供方不支持数据页面，数据页面不可用。"), {
        $metadata: { httpStatusCode: 503 },
        code: "data_pages.not_supported",
      }));
    renderAt(path);
    const notice = await screen.findByTestId("coa-not-supported");
    expect(notice).toHaveTextContent("这个身份提供方不支持数据页面。");
    expect(notice).toHaveTextContent("控制台的其他功能不受影响");
    expect(screen.getByRole("status")).toHaveTextContent("这个身份提供方不支持数据页面。");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(text)).toBeNull();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
    // asked once: not retried, and nobody's grants are looked up
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(count("ListNamespacesCommand")).toBe(1);
    expect(count("ListPrincipalGrantsCommand")).toBe(0);
  });

  it("says so in English when that is the console's language", async () => {
    setLanguage("en");
    api.list = () => Promise.reject(Object.assign(new Error("x"), { $metadata: { httpStatusCode: 503 }, code: "data_pages.not_supported" }));
    renderAt("/query-history");
    expect(await screen.findByTestId("coa-not-supported")).toHaveTextContent(
      "The data pages are not available with this identity provider.",
    );
    expect(screen.queryByText("the query history page")).toBeNull();
  });

  it("does not take another 503 for it", async () => {
    forced.current = { retry: false };
    try {
      api.list = () => Promise.reject(Object.assign(new Error("x"), { $metadata: { httpStatusCode: 503 }, code: "data_pages.unavailable" }));
      renderAt("/namespaces");
      expect(await screen.findByText("the domain list page")).toBeInTheDocument();
      expect(screen.queryByTestId("coa-not-supported")).toBeNull();
    } finally {
      forced.current = undefined;
    }
  });

  it("does not take a list that failed for good, some other way, for a refusal", async () => {
    // make the failure final at once instead of after the retries (about seven seconds)
    forced.current = { retry: false };
    try {
      api.list = () => Promise.reject(refusal(500));
      api.ownGrants = noGrants;
      renderAt("/namespaces");
      expect(await screen.findByText("the domain list page")).toBeInTheDocument();
      await new Promise((resolve) => setTimeout(resolve, 100));
      expect(screen.queryByTestId("coa-no-grant")).toBeNull();
      expect(count("ListPrincipalGrantsCommand")).toBe(0);
    } finally {
      forced.current = undefined;
    }
  });

  it("mounts the page for a user who holds a grant on a data domain that lists nothing yet", async () => {
    api.list = async () => ({ namespaces: [] });
    renderAt("/namespaces");
    expect(await screen.findByText("the domain list page")).toBeInTheDocument();
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
  });
});
