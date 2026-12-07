// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The "open to agents" box of the create form, over the real hooks and the real generated
// commands; only COA's answers are stood in for. The box is ticked unless the creator
// clears it; opening is a second request, for the namespace COA just created; and a
// namespace that could not be opened is reported as not open.
import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ControlPlaneServiceServiceException,
  CreateNamespaceCommand,
  OpenNamespaceToAgentsCommand,
} from "@coa/control-plane-client";
import { CreateNamespace } from "./CreateNamespace";

const { coa } = vi.hoisted(() => ({
  coa: {
    send: (() => Promise.resolve()) as (command: unknown) => Promise<unknown>,
  },
}));

vi.mock("../components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => coa,
}));

vi.mock("../auth", () => ({
  useUser: () => ({ user: { userid: "user-123", email: "admin@example.com" } }),
}));

let sent: Array<CreateNamespaceCommand | OpenNamespaceToAgentsCommand>;
let refuseOpening: number | undefined;

beforeEach(() => {
  sent = [];
  refuseOpening = undefined;
  coa.send = async (command) => {
    sent.push(command as CreateNamespaceCommand);
    if (command instanceof CreateNamespaceCommand) {
      return { namespace: { namespaceId: "ns-new", name: "sales" } };
    }
    if (refuseOpening) {
      throw new ControlPlaneServiceServiceException({
        name: "Refused",
        $fault: "client",
        $metadata: { httpStatusCode: refuseOpening },
        message: "refused",
      });
    }
    return {
      agentAccess: {
        namespaceId: "ns-new",
        open: true,
        openCount: 1,
        limit: 10,
        canChange: true,
      },
    };
  };
});

function show() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/namespaces/create"]}>
        <Routes>
          <Route path="/namespaces/create" element={<CreateNamespace />} />
          <Route path="/namespaces" element={<div>the list</div>} />
          <Route path="/namespaces/:id" element={<div>the namespace page</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function create(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByPlaceholderText("e.g., Insurance Prod"), "Sales");
  await user.click(screen.getByRole("button", { name: "Create namespace" }));
  await user.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: "Confirm and create",
    }),
  );
}

const box = () =>
  screen.getByRole("checkbox", { name: /Open to agents on creation/ });

describe("the open-to-agents box of the create form", () => {
  it("is ticked when the form opens", () => {
    show();
    expect(box()).toBeChecked();
  });

  it("ticked: the namespace is created, then that namespace is opened", async () => {
    const user = userEvent.setup();
    show();
    await create(user);
    expect(await screen.findByText("the list")).toBeInTheDocument();
    expect(sent).toHaveLength(2);
    expect(sent[0]).toBeInstanceOf(CreateNamespaceCommand);
    // The create request says nothing about agents: opening is a request of its own.
    expect(Object.keys(sent[0].input).sort()).toEqual(
      ["description", "displayName", "language", "name", "owner"].sort(),
    );
    expect(sent[1]).toBeInstanceOf(OpenNamespaceToAgentsCommand);
    expect(sent[1].input).toEqual({ namespaceId: "ns-new" });
  });

  it("the confirmation restates the choice", async () => {
    const user = userEvent.setup();
    show();
    await user.type(screen.getByPlaceholderText("e.g., Insurance Prod"), "Sales");
    await user.click(screen.getByRole("button", { name: "Create namespace" }));
    expect(
      within(screen.getByRole("dialog")).getByText("Opened once created"),
    ).toBeInTheDocument();
  });

  it("cleared: the namespace is created and nothing is opened", async () => {
    const user = userEvent.setup();
    show();
    await user.click(box());
    expect(box()).not.toBeChecked();
    await user.type(screen.getByPlaceholderText("e.g., Insurance Prod"), "Sales");
    await user.click(screen.getByRole("button", { name: "Create namespace" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Not open to agents")).toBeInTheDocument();
    await user.click(
      within(dialog).getByRole("button", { name: "Confirm and create" }),
    );
    expect(await screen.findByText("the list")).toBeInTheDocument();
    expect(sent).toHaveLength(1);
    expect(sent[0]).toBeInstanceOf(CreateNamespaceCommand);
  });

  it.each([403, 409, 503])(
    "opening refused (%i): the page says the namespace is not open and leads to its page",
    async (status) => {
      const user = userEvent.setup();
      refuseOpening = status;
      show();
      await create(user);
      expect(
        await screen.findByText(
          "The namespace was created, but it is not open to agents",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText("the list")).toBeNull();
      // The form is gone: the namespace exists, creating again would make a second one.
      expect(screen.queryByRole("button", { name: "Create namespace" })).toBeNull();
      await user.click(
        screen.getByRole("button", { name: "Go to the namespace" }),
      );
      expect(screen.getByText("the namespace page")).toBeInTheDocument();
      expect(
        sent.filter((command) => command instanceof CreateNamespaceCommand),
      ).toHaveLength(1);
    },
  );

  it("an environment without an agent channel has nothing to open and nothing to report", async () => {
    const user = userEvent.setup();
    refuseOpening = 501;
    show();
    await create(user);
    expect(await screen.findByText("the list")).toBeInTheDocument();
  });
});
