import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import { useUser } from "../coa/auth";
import { useCurrentNamespace } from "../coa/components/NamespaceProvider";
import i18n from "../i18n";
import { LANGUAGE_KEY } from "../lib/language";
import { CoaEmbed } from "./CoaEmbed";

// One of COA's pages, shown inside a page of the console (the Users page, "My
// access"): it gets the contexts the adapter layout gives a data page and none of the
// layout. COA's API is one answer per operation, as in DataAccess.test.tsx; everything
// else — the providers, the hooks, the query cache — is real.
type Answer = () => Promise<unknown>;
const { api, calls, caches } = vi.hoisted(() => ({
  api: { list: (async () => ({})) as Answer, ownGrants: (async () => ({})) as Answer },
  calls: [] as string[],
  caches: [] as QueryClient[],
}));

vi.mock("@tanstack/react-query", async (original) => {
  const real = await original<typeof import("@tanstack/react-query")>();
  class TrackedQueryClient extends real.QueryClient {
    constructor(...args: ConstructorParameters<typeof real.QueryClient>) {
      super(...args);
      caches.push(this);
    }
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

const PERSON: AuthContextValue = {
  authRequired: true, username: "li-wei", userId: "usr_0002", role: "member", email: "li-wei@example.com",
  accountExpiresAt: null, isAdmin: false, can: () => false, logout: async () => undefined,
};

function refusal(status: number, code?: string) {
  return Object.assign(new Error("refused"), { $metadata: { httpStatusCode: status }, code });
}

/** What a data page reads from the contexts around it. */
function Inside() {
  const { user } = useUser();
  const { namespaces } = useCurrentNamespace();
  return <p data-testid="inside">{`${user?.email} reaches ${namespaces.length} data domain(s)`}</p>;
}

function show(who: AuthContextValue = PERSON) {
  return render(
    <AuthContext.Provider value={who}>
      <MemoryRouter initialEntries={["/v2/my-access"]}>
        <CoaEmbed testId="embed">
          <Inside />
        </CoaEmbed>
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

beforeEach(async () => {
  window.localStorage.removeItem(LANGUAGE_KEY);
  await i18n.changeLanguage("zh-CN");
  calls.length = 0;
  api.list = async () => ({ namespaces: [{ namespaceId: "ns-sales", name: "sales" }] });
  api.ownGrants = async () => ({ grants: [{ grantId: "g-1", namespaceId: "ns-sales", role: "data-analyst" }] });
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
  for (const cache of caches.splice(0)) cache.clear();
  vi.unstubAllGlobals();
});

describe("a data page shown inside a console page", () => {
  it("gets the signed-in person and their data domains, under the data pages' style scope", async () => {
    show();
    const inside = await screen.findByTestId("inside");
    expect(inside).toHaveTextContent("li-wei@example.com reaches 1 data domain(s)");
    const root = screen.getByTestId("embed");
    expect(root).toHaveClass("coa-root");
    expect(root).toContainElement(inside);
    // dialogs are rendered under <body>: the scope finds them while the part is shown
    expect(document.body).toHaveClass("coa-body");
    cleanup();
    expect(document.body).not.toHaveClass("coa-body");
  });

  it("brings none of the data pages' layout: no domain bar, no toolbar, no notice in its place", async () => {
    show();
    await screen.findByTestId("inside");
    for (const part of ["coa-domain-bar", "coa-root-toolbar", "coa-no-grant", "coa-not-supported"]) {
      expect(screen.queryByTestId(part)).toBeNull();
    }
    expect(document.querySelector(".coa-header-measure")).toBeNull();
  });

  it("for somebody without any grant the page is still shown: what it says is its own to say", async () => {
    api.list = () => Promise.reject(refusal(403));
    api.ownGrants = async () => ({ grants: [] });
    show();
    expect(await screen.findByTestId("inside")).toHaveTextContent("reaches 0 data domain(s)");
    expect(screen.queryByTestId("coa-no-grant")).toBeNull();
  });

  it("says in one sentence that this identity provider cannot serve the data pages", async () => {
    api.list = () => Promise.reject(refusal(503, "data_pages.not_supported"));
    show();
    expect(await screen.findByTestId("embed-unsupported")).toHaveTextContent("这个身份提供方不支持数据页面。");
    expect(screen.queryByTestId("inside")).toBeNull();
  });

  it("the built-in administrator has no identity there: nothing is mounted and nothing is asked", async () => {
    show({ ...PERSON, username: "local-admin", userId: null, role: "admin", isAdmin: true });
    expect(await screen.findByTestId("coa-no-identity")).toBeInTheDocument();
    expect(screen.queryByTestId("inside")).toBeNull();
    await waitFor(() => expect(calls).toEqual([]));
  });
});
