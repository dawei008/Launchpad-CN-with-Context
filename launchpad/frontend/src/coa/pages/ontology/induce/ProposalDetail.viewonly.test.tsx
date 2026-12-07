// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A proposal read by somebody whose role views the ontology and does not
 * manage it (an ontology analyst, a platform viewer). Everything the review
 * writes is asked under `manageOntology`, which the service refuses them: the
 * page is the proposal as it stands, with nothing to edit, infer, validate,
 * repair, save or accept. A role that manages the ontology has all of it.
 */
import { render, screen, waitFor } from "@testing-library/react";
import type { GrantSummary } from "@coa/control-plane-client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OwnGrantsFixture } from "@components/OwnGrants";
import { SplitPanelProvider } from "@components/SplitPanelProvider";
import type { Proposal } from "../../../services/ontology-engine";
import { ProposalDetailPage } from "./ProposalDetail";

const serviceMocks = vi.hoisted(() => ({
  getProposal: vi.fn(),
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() },
}));

vi.mock("../../../services/ontology-engine", () => ({
  acceptProposal: vi.fn(),
  cancelProposal: vi.fn(),
  compileConstraints: vi.fn(),
  fetchJsonFromUrl: vi.fn(),
  fetchTurtleFromUrl: vi.fn(),
  getInferConstraintsJob: vi.fn(),
  getProposal: serviceMocks.getProposal,
  getProposalUploadUrls: vi.fn(),
  getProposalValidationJob: vi.fn(),
  inferConstraints: vi.fn(),
  putToPresignedUrl: vi.fn(),
  repairProposalDatatypes: vi.fn(),
  updateProposal: vi.fn(),
  validateProposal: vi.fn(),
}));

vi.mock("@components/ApiClientProvider", () => ({
  ApiError: class ApiError extends Error {},
  useApiClient: () => serviceMocks.apiClient,
}));

vi.mock("@components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({ current: undefined }),
}));

vi.mock("@components/graph/OntologyGraphFlow", () => ({
  OntologyGraphFlow: () => null,
}));

vi.mock("@components/graph/turtleToGraph", () => ({
  turtleToGraph: () => ({ nodes: [], edges: [] }),
}));

const IND = "https://example.org/ind#";

const PROPOSAL: Proposal = {
  proposal_id: "p-1",
  job_id: "j-1",
  namespace: "ns",
  ontology_id: IND,
  proposal_type: "induction",
  status: "pending",
  created_at: "2026-11-05T00:00:00Z",
  updated_at: "2026-11-05T00:00:00Z",
  metadata: {
    matches: [],
    constraint_config: {
      classes: [
        {
          class_name: "Order",
          class_uri: "https://example.org/ind#Order",
          constraints: [
            {
              property_name: "amount",
              property_uri: "https://example.org/ind#amount",
              constraint_type: "min_value",
              value: 0,
              enabled: true,
              source: "db_constraint",
            },
          ],
          custom_rules: [],
        },
      ],
    },
  },
  ontology_turtle: `@prefix ind: <${IND}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

ind:Order a owl:Class ;
    rdfs:label "Order"@en .
`,
};

const holding = (role: string): GrantSummary[] =>
  [{ grantId: "own", role, namespaceId: "ns" }] as GrantSummary[];

async function open(grants: readonly GrantSummary[] | undefined) {
  render(
    <OwnGrantsFixture grants={grants}>
      <SplitPanelProvider>
        <MemoryRouter initialEntries={["/namespaces/ns/proposals/p-1"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/proposals/:proposalId"
              element={<ProposalDetailPage />}
            />
          </Routes>
        </MemoryRouter>
      </SplitPanelProvider>
    </OwnGrantsFixture>,
  );
  await screen.findByRole("button", { name: "Refresh" });
  await waitFor(() =>
    expect(screen.getAllByText(/Order/).length).toBeGreaterThan(0),
  );
  // What the page lets the person press or type into, by name.
  const names = (elements: Element[]) =>
    elements
      .filter((el) => !el.closest('[role="dialog"]'))
      .map((el) =>
        (el.getAttribute("aria-label") || el.textContent || "").trim(),
      )
      .filter(Boolean);
  return {
    buttons: names(screen.queryAllByRole("button")),
    fields: names([
      ...screen.queryAllByRole("textbox"),
      ...screen.queryAllByRole("checkbox"),
    ]),
  };
}

describe("a proposal read by a role that does not manage the ontology", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    serviceMocks.getProposal.mockResolvedValue(PROPOSAL);
  });

  const WRITES = [
    "Save changes",
    "Cancel",
    "Validate",
    "Accept proposal",
    "Edit selected",
    "Edit",
    "Infer constraints",
    "Export SHACL",
    "Add custom rule",
    "Add",
    "Custom SHACL (advanced)",
  ];
  const TYPED = [
    "Natural-language constraint rule",
    "Custom SHACL shapes (Turtle)",
  ];

  it("shows an ontology analyst the proposal with nothing that writes", async () => {
    const shown = await open(holding("ontology-analyst"));
    expect(shown.buttons).toEqual(expect.arrayContaining(["Back", "Refresh"]));
    expect(WRITES.filter((name) => shown.buttons.includes(name))).toEqual([]);
    expect(TYPED.filter((name) => shown.fields.includes(name))).toEqual([]);
    // which constraints are on is still said, and cannot be changed
    expect(
      screen.getByRole("checkbox", { name: "Enable constraint amount" }),
    ).toBeDisabled();
  });

  it("shows a platform viewer the same", async () => {
    const shown = await open([
      { grantId: "own", role: "platform-viewer" },
    ] as GrantSummary[]);
    expect(WRITES.filter((name) => shown.buttons.includes(name))).toEqual([]);
    expect(TYPED.filter((name) => shown.fields.includes(name))).toEqual([]);
  });

  it("offers every one of them to a data steward", async () => {
    const shown = await open(holding("data-steward"));
    expect(WRITES.filter((name) => !shown.buttons.includes(name))).toEqual([]);
    expect(TYPED.filter((name) => !shown.fields.includes(name))).toEqual([]);
    expect(
      screen.getByRole("checkbox", { name: "Enable constraint amount" }),
    ).toBeEnabled();
  });

  it("offers them while the roles are not known: the service decides", async () => {
    const shown = await open(undefined);
    expect(WRITES.filter((name) => !shown.buttons.includes(name))).toEqual([]);
  });
});
