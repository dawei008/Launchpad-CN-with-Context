// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { listOntologies } from "../services/ontology-engine";
import { GetNamespace } from "./GetNamespace";
import { OwnGrantsFixture } from "@components/OwnGrants";
import type { GrantSummary } from "@coa/control-plane-client";

const baseNamespace = {
  namespaceId: "ns-1",
  name: "test-ns",
  displayName: "Test Namespace",
  status: "ACTIVE",
  owner: "admin@example.com",
  sourceCount: 4,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-05-01T00:00:00Z",
  description: "A test namespace",
};

// Mutable so individual tests can set vkgHealth; reset in beforeEach.
let mockNamespace: Record<string, unknown> = { ...baseNamespace };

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
}));

vi.mock("../api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: {
      namespace: mockNamespace,
    },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("../api-hooks/use-update-namespace", () => ({
  useUpdateNamespace: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        {
          items: [
            {
              sourceId: "src-1",
              name: "My Database",
              status: "APPROVED",
              tablesDiscovered: 5,
            },
          ],
        },
      ],
    },
    isLoading: false,
    error: null,
  }),
}));

let mockMetrics: Array<Record<string, unknown>> = [];

vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: { pages: [{ metrics: mockMetrics }] },
    isLoading: false,
    error: null,
  }),
}));

const { apiClient } = vi.hoisted(() => ({
  apiClient: { get: vi.fn().mockResolvedValue([]) },
}));

vi.mock("../components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

vi.mock("../services/ontology-engine", () => ({
  listOntologies: vi.fn().mockResolvedValue([]),
}));

vi.mock("@coa/control-plane-client", () => ({
  NamespaceStatus: {
    ACTIVE: "ACTIVE",
    ARCHIVED: "ARCHIVED",
    DELETING: "DELETING",
    DELETED: "DELETED",
    DELETE_FAILED: "DELETE_FAILED",
  },
  SourceStatus: { APPROVED: "APPROVED" },
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  VkgHealthStatus: {
    HEALTHY: "HEALTHY",
    DEGRADED: "DEGRADED",
    UNAVAILABLE: "UNAVAILABLE",
    PROVISIONING: "PROVISIONING",
    UNKNOWN: "UNKNOWN",
  },
}));

// The signed-in person's own grants: not known unless a test says what they hold.
let ownGrants: GrantSummary[] | undefined;
const holding = (role: string, namespaceId?: string) =>
  [{ grantId: "own", role, namespaceId }] as GrantSummary[];
// A closed dialog keeps its buttons in the document: the page's own only.
const offered = (name: string | RegExp) =>
  screen
    .queryAllByRole("button", { name })
    .some((button) => !button.closest('[role="dialog"]'));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <OwnGrantsFixture grants={ownGrants}>
      <MemoryRouter initialEntries={["/namespaces/ns-1"]}>
        <Routes>
          <Route path="/namespaces/:namespaceId" element={children} />
        </Routes>
      </MemoryRouter>
    </OwnGrantsFixture>
  </QueryClientProvider>
);

describe("GetNamespace", () => {
  beforeEach(() => {
    mockNamespace = { ...baseNamespace };
    mockMetrics = [];
    vi.mocked(listOntologies).mockClear();
  });

  it("renders the namespace display name as header", () => {
    render(<GetNamespace />, { wrapper });
    expect(
      screen.getByRole("heading", { name: "Test Namespace" }),
    ).toBeInTheDocument();
  });

  it("renders the summary section", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Summary")).toBeInTheDocument();
    expect(screen.getByText("ns-1")).toBeInTheDocument();
    expect(screen.getByText("admin@example.com")).toBeInTheDocument();
  });

  it("names an owner without an e-mail address by login name", () => {
    mockNamespace = { ...baseNamespace, owner: "zhang-san@platform.invalid" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("zhang-san")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("platform.invalid");
  });

  it("renders VKG health, defaulting to UNKNOWN with an explanatory tooltip trigger", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("VKG health")).toBeInTheDocument();
    // Namespace mock has no vkgHealth -> defaults to UNKNOWN, shown as a word.
    const status = screen.getByText("Unknown");
    expect(status).toBeInTheDocument();
    // Popover wraps the indicator as a text trigger (button role).
    expect(
      screen.getByRole("button", { name: /UNKNOWN/i }),
    ).toBeInTheDocument();
  });

  it("renders DEGRADED VKG health as an error indicator (running but cannot translate)", () => {
    mockNamespace = { ...baseNamespace, vkgHealth: "DEGRADED" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("VKG health")).toBeInTheDocument();
    const status = screen.getByText("Degraded");
    expect(status).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /DEGRADED/i }),
    ).toBeInTheDocument();
  });

  it("surfaces the server-provided vkgHealthReason in the health popover", async () => {
    mockNamespace = {
      ...baseNamespace,
      vkgHealth: "DEGRADED",
      vkgHealthReason: "container health check failing — cannot answer queries",
    };
    render(<GetNamespace />, { wrapper });
    await userEvent.click(screen.getByRole("button", { name: /DEGRADED/i }));
    expect(
      screen.getByText(/container health check failing/i),
    ).toBeInTheDocument();
  });

  it("renders the namespace language read-only with a human label", () => {
    mockNamespace = { ...baseNamespace, language: "ja" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Language")).toBeInTheDocument();
    expect(screen.getByText("Japanese (ja)")).toBeInTheDocument();
  });

  it("renders Chinese for a zh namespace", () => {
    mockNamespace = { ...baseNamespace, language: "zh" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Chinese (zh)")).toBeInTheDocument();
  });

  it("renders English for an en namespace", () => {
    mockNamespace = { ...baseNamespace, language: "en" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("English (en)")).toBeInTheDocument();
  });

  it("renders an unknown language tag as the raw tag", () => {
    mockNamespace = { ...baseNamespace, language: "pt-BR" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("pt-BR")).toBeInTheDocument();
  });

  it("shows the agent access of this namespace in the summary and its button in the header", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Agent access")).toBeInTheDocument();
    expect(screen.getByTestId("agent-access-status")).toHaveTextContent(
      "ns-1:detailed",
    );
    expect(screen.getByTestId("agent-access-action")).toHaveTextContent(
      "ns-1:ACTIVE",
    );
  });

  it("renders Edit and Permissions action buttons", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByRole("button", { name: /edit/i })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /permissions/i }),
    ).toBeInTheDocument();
  });

  it("renders Sources, Ontologies, and Metrics tabs but not Members", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByRole("tab", { name: /sources/i })).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: /ontologies/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /metrics/i })).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: /members/i }),
    ).not.toBeInTheDocument();
  });

  it("loads the ontology list once when the Ontologies tab opens", async () => {
    render(<GetNamespace />, { wrapper });
    await userEvent.click(screen.getByRole("tab", { name: /ontologies/i }));
    expect(
      await screen.findByText("No ontologies in this namespace yet."),
    ).toBeInTheDocument();
    expect(listOntologies).toHaveBeenCalledTimes(1);
  });

  it("links each data source name to its detail page", () => {
    render(<GetNamespace />, { wrapper });
    const link = screen.getByRole("link", { name: "My Database" });
    expect(link).toHaveAttribute("href", "/namespaces/ns-1/sources/src-1");
  });

  it("names each metric by its display label, with the name beneath, as the Metrics page does", async () => {
    mockMetrics = [
      {
        name: "gas_cost",
        label: "ガス代",
        description: "",
        dataSourceId: "ds-1",
        sourceTable: "t",
      },
      {
        name: "water_cost",
        description: "",
        dataSourceId: "ds-1",
        sourceTable: "t",
      },
    ];
    const user = userEvent.setup();
    render(<GetNamespace />, { wrapper });
    await user.click(screen.getByRole("tab", { name: /metrics/i }));

    const labelled = screen.getByRole("link", { name: "ガス代" });
    // The page is addressed by the name, not the label.
    expect(labelled).toHaveAttribute(
      "href",
      "/namespaces/ns-1/metrics/gas_cost",
    );
    expect(screen.getByText("gas_cost")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "water_cost" })).toHaveAttribute(
      "href",
      "/namespaces/ns-1/metrics/water_cost",
    );
  });
});

describe("GetNamespace for somebody who only reads the namespace", () => {
  beforeEach(() => {
    mockNamespace = { ...baseNamespace };
    mockMetrics = [];
    ownGrants = undefined;
  });

  it("does not offer a data analyst to edit it, and still leads to its permissions", () => {
    ownGrants = holding("data-analyst", "ns-1");
    render(<GetNamespace />, { wrapper });
    expect(offered("Edit")).toBe(false);
    expect(offered("Permissions")).toBe(true);
  });

  it("offers it to the namespace's owner, and while the roles are not known", () => {
    ownGrants = holding("namespace-owner", "ns-1");
    const { unmount } = render(<GetNamespace />, { wrapper });
    expect(offered("Edit")).toBe(true);
    unmount();
    ownGrants = undefined;
    render(<GetNamespace />, { wrapper });
    expect(offered("Edit")).toBe(true);
  });
});
