// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The real components over the real hooks and the real generated commands; only COA's
// answers are stood in for. What is pinned: the page shows what COA answered, sends a
// change only after the confirmation, sends the namespace id and nothing else, and
// offers no change COA said the person may not make.
import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  CloseNamespaceToAgentsCommand,
  ControlPlaneServiceServiceException,
  GetNamespaceAgentAccessCommand,
  OpenNamespaceToAgentsCommand,
} from "@coa/control-plane-client";
import type { NamespaceAgentAccess } from "@coa/control-plane-client";
import {
  AgentAccessAction,
  AgentAccessDeletionNote,
  AgentAccessStatus,
} from "./index";

type Command =
  | GetNamespaceAgentAccessCommand
  | OpenNamespaceToAgentsCommand
  | CloseNamespaceToAgentsCommand;

const { coa } = vi.hoisted(() => ({
  coa: {
    send: (() => Promise.resolve()) as (command: unknown) => Promise<unknown>,
  },
}));

vi.mock("../ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => coa,
}));

function refusal(status: number): ControlPlaneServiceServiceException {
  return new ControlPlaneServiceServiceException({
    name: "Refused",
    $fault: status >= 500 ? "server" : "client",
    $metadata: { httpStatusCode: status },
    message: "refused",
  });
}

const CLOSED: NamespaceAgentAccess = {
  namespaceId: "ns-1",
  open: false,
  openCount: 0,
  limit: 10,
  canChange: true,
};
const OPEN: NamespaceAgentAccess = {
  namespaceId: "ns-1",
  open: true,
  openedBy: "owner@example.com",
  openedAt: "2026-12-02T06:05:00Z",
  openedVia: "CONSOLE",
  openCount: 1,
  limit: 10,
  canChange: true,
};

/** COA's side: one namespace's state, every command it was sent, and what to refuse. */
let state: NamespaceAgentAccess;
let sent: Command[];
let refuseRead: number | undefined;
let refuseChange: number | undefined;

beforeEach(() => {
  state = { ...CLOSED };
  sent = [];
  refuseRead = undefined;
  refuseChange = undefined;
  coa.send = async (command) => {
    sent.push(command as Command);
    if (command instanceof GetNamespaceAgentAccessCommand) {
      if (refuseRead) throw refusal(refuseRead);
      return { agentAccess: state };
    }
    if (refuseChange) throw refusal(refuseChange);
    if (command instanceof OpenNamespaceToAgentsCommand) {
      state = { ...OPEN, openCount: (state.openCount ?? 0) + 1 };
    } else {
      state = { ...CLOSED, openCount: (state.openCount ?? 1) - 1 };
    }
    return { agentAccess: state };
  };
});

const changes = () =>
  sent.filter((command) => !(command instanceof GetNamespaceAgentAccessCommand));
const reads = () =>
  sent.filter((command) => command instanceof GetNamespaceAgentAccessCommand);

function show(namespaceStatus = "ACTIVE") {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AgentAccessStatus namespaceId="ns-1" detailed />
      <AgentAccessAction namespaceId="ns-1" namespaceStatus={namespaceStatus} />
    </QueryClientProvider>,
  );
}

describe("what the page shows is what COA answered", () => {
  it("a namespace that is not open", async () => {
    show();
    expect(await screen.findByText("Not open to agents")).toBeInTheDocument();
    expect(
      screen.getByText("0 of 10 namespaces are open to agents."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open it to agents" }),
    ).toBeEnabled();
  });

  it("an open one: who opened it and when", async () => {
    state = { ...OPEN, openCount: 3 };
    show();
    expect(await screen.findByText("Open to agents")).toBeInTheDocument();
    expect(
      screen.getByText(
        /^Opened by owner@example\.com on .*2026.*\. In effect from the next query\.$/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("3 of 10 namespaces are open to agents."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close to agents" })).toBeEnabled();
  });

  it("names an opener without an e-mail address by login name", async () => {
    state = { ...OPEN, openedBy: "zhang-san@platform.invalid" };
    show();
    expect(await screen.findByText(/^Opened by zhang-san on /)).toBeInTheDocument();
  });

  it("one an operator opened is not attributed to a person", async () => {
    state = { ...OPEN, openedVia: "OPERATOR", openedBy: "ops" };
    show();
    expect(
      await screen.findByText(/^Set by an operator on .*2026.*\.$/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Opened by/)).toBeNull();
  });

  it("an environment without an agent channel: said so, no button, asked once", async () => {
    refuseRead = 501;
    show();
    expect(
      await screen.findByText("This environment has no agent channel"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(reads()).toHaveLength(1);
  });

  it("a state that cannot be read is not shown as closed, and there is no button", async () => {
    refuseRead = 503;
    show();
    expect(
      await screen.findByText("The agent access state could not be read"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Not open to agents")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("opening", () => {
  it("asks first, then sends the namespace id and nothing else", async () => {
    const user = userEvent.setup();
    show();
    await user.click(
      await screen.findByRole("button", { name: "Open it to agents" }),
    );
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText(/Nobody gains access they do not have\./),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "What they query enters the agent's conversation.",
      ),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/Already open to agents/)).toBeNull();
    expect(changes()).toHaveLength(0);

    await user.click(
      within(dialog).getByRole("button", { name: "Open it to agents" }),
    );
    expect(await screen.findByText("Open to agents")).toBeInTheDocument();
    expect(changes()).toHaveLength(1);
    expect(changes()[0]).toBeInstanceOf(OpenNamespaceToAgentsCommand);
    expect(changes()[0].input).toEqual({ namespaceId: "ns-1" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("cancelling sends nothing", async () => {
    const user = userEvent.setup();
    show();
    await user.click(
      await screen.findByRole("button", { name: "Open it to agents" }),
    );
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(changes()).toHaveLength(0);
    expect(screen.getByText("Not open to agents")).toBeInTheDocument();
  });

  it("says what a second open namespace means for agents", async () => {
    const user = userEvent.setup();
    state = { ...CLOSED, openCount: 1 };
    show();
    await user.click(
      await screen.findByRole("button", { name: "Open it to agents" }),
    );
    expect(
      within(screen.getByRole("dialog")).getByText(
        /^Already open to agents: 1\. .* a query that does not say is refused\./,
      ),
    ).toBeInTheDocument();
  });

  it("is shown disabled, with the reason, for a namespace that is archived", async () => {
    const user = userEvent.setup();
    state = { ...CLOSED };
    show("ARCHIVED");
    const button = await screen.findByRole("button", {
      name: "Open it to agents",
    });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await user.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(changes()).toHaveLength(0);
  });

  it("is not on the page when COA said the person may not change it: the state is, the button is not", async () => {
    state = { ...CLOSED, canChange: false };
    show();
    expect(await screen.findByText("Not open to agents")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(changes()).toHaveLength(0);
  });

  it("ten open is not the page's to refuse: COA clears deleted namespaces first, and says when the limit holds", async () => {
    const user = userEvent.setup();
    state = { ...CLOSED, openCount: 10 };
    show();
    const button = await screen.findByRole("button", {
      name: "Open it to agents",
    });
    expect(button).not.toHaveAttribute("aria-disabled", "true");
    await user.click(button);
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Open it to agents",
      }),
    );
    expect(changes()).toHaveLength(1);
    expect(await screen.findByText("Open to agents")).toBeInTheDocument();
  });

  it("a refusal is shown, the state is read again and stays what COA says", async () => {
    const user = userEvent.setup();
    refuseChange = 409;
    show();
    await user.click(
      await screen.findByRole("button", { name: "Open it to agents" }),
    );
    const before = reads().length;
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Open it to agents",
      }),
    );
    expect(
      await within(screen.getByRole("dialog")).findByText(/^Nothing was changed\./),
    ).toBeInTheDocument();
    await waitFor(() => expect(reads().length).toBeGreaterThan(before));
    expect(screen.getByText("Not open to agents")).toBeInTheDocument();
    expect(screen.queryByText("Open to agents")).toBeNull();
  });

  it("a refusal for lack of permission says so", async () => {
    const user = userEvent.setup();
    refuseChange = 403;
    show();
    await user.click(
      await screen.findByRole("button", { name: "Open it to agents" }),
    );
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Open it to agents",
      }),
    );
    expect(
      await screen.findByText(
        "You are not allowed to open or close this namespace to agents.",
      ),
    ).toBeInTheDocument();
  });
});

describe("closing", () => {
  it("asks first, says what follows, then sends the namespace id and nothing else", async () => {
    const user = userEvent.setup();
    state = { ...OPEN };
    show();
    await user.click(
      await screen.findByRole("button", { name: "Close to agents" }),
    );
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText(
        /^From the next query on, agents cannot query this namespace\./,
      ),
    ).toBeInTheDocument();
    expect(within(dialog).queryByText(/One namespace stays open/)).toBeNull();
    expect(changes()).toHaveLength(0);

    await user.click(
      within(dialog).getByRole("button", { name: "Close to agents" }),
    );
    expect(await screen.findByText("Not open to agents")).toBeInTheDocument();
    expect(changes()).toHaveLength(1);
    expect(changes()[0]).toBeInstanceOf(CloseNamespaceToAgentsCommand);
    expect(changes()[0].input).toEqual({ namespaceId: "ns-1" });
  });

  it("says where unnamed queries go when one namespace stays open", async () => {
    const user = userEvent.setup();
    state = { ...OPEN, openCount: 2 };
    show();
    await user.click(
      await screen.findByRole("button", { name: "Close to agents" }),
    );
    expect(
      within(screen.getByRole("dialog")).getByText(/^One namespace stays open/),
    ).toBeInTheDocument();
  });

  it("an archived namespace that is open can still be closed", async () => {
    state = { ...OPEN };
    show("ARCHIVED");
    expect(
      await screen.findByRole("button", { name: "Close to agents" }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("is not on the page for an open namespace either, when COA said the person may not change it", async () => {
    state = { ...OPEN, canChange: false };
    show();
    expect(await screen.findByText("Open to agents")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(changes()).toHaveLength(0);
  });
});

describe("in the confirmation of a deletion", () => {
  const NOTE =
    "This namespace is open to agents. Deleting it also closes it to agents.";

  function showNote() {
    const client = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
    return render(
      <QueryClientProvider client={client}>
        <AgentAccessDeletionNote namespaceId="ns-1" />
        <span>the confirmation</span>
      </QueryClientProvider>,
    );
  }

  it("a namespace that is open to agents: says that deleting it closes it", async () => {
    state = { ...OPEN };
    showNote();
    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    expect(changes()).toHaveLength(0);
  });

  it.each<[string, () => void]>([
    ["is not open", () => (state = { ...CLOSED })],
    ["has a state that cannot be read", () => (refuseRead = 503)],
    ["is in an environment without an agent channel", () => (refuseRead = 501)],
  ])("a namespace that %s: says nothing", async (_what, arrange) => {
    arrange();
    showNote();
    await waitFor(() => expect(reads().length).toBeGreaterThan(0));
    await screen.findByText("the confirmation");
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});
