// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The first data page of a session is drawn before the person's own grants
 * have answered. Nothing that writes is offered in that moment: somebody whose
 * roles only read would otherwise see the buttons, and by a typed address the whole
 * form, for as long as the request takes, and then see them go. Once the grants answered
 * the page offers what they include; when the request failed, or a role is
 * not one the console knows, it offers everything and the service decides.
 */
import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { GrantSummary } from "@coa/control-plane-client";

import { OwnGrantsFixture, OwnGrantsProvider } from "@components/OwnGrants";
import { useDataPermission } from "./use-data-permission";

const mockSend = vi.fn();

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: mockSend }),
}));
vi.mock("../components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: mockSend }),
}));

/** The grants request, held until the test lets it answer or fail. */
let answer: (grants: GrantSummary[]) => void;
let fail: () => void;

beforeEach(() => {
  mockSend.mockReset();
  mockSend.mockImplementation(
    () =>
      new Promise((resolve, reject) => {
        answer = (grants) => resolve({ grants });
        fail = () => reject(new Error("the data service did not answer"));
      }),
  );
});

function Page() {
  const may = useDataPermission("manageMetric", "ns");
  return (
    <p data-testid="state">
      {[
        may.permission,
        may.pending ? "pending" : "settled",
        may.withheld ? "withheld" : "offered",
      ].join(" ")}
    </p>
  );
}

function open() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <OwnGrantsProvider>
        <Page />
      </OwnGrantsProvider>
    </QueryClientProvider>,
  );
}

const state = () => screen.getByTestId("state").textContent;
const holding = (role: string) =>
  [{ grantId: "own", role, namespaceId: "ns" }] as GrantSummary[];

describe("what a page offers while the person's own grants are on their way", () => {
  it("withholds a writing control from the first drawing until the grants answer", async () => {
    open();
    expect(state()).toBe("unknown pending withheld");
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    expect(state()).toBe("unknown pending withheld");
  });

  it("offers it once they answer with a role that includes the action", async () => {
    open();
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    await act(async () => answer(holding("data-steward")));
    await waitFor(() => expect(state()).toBe("allowed settled offered"));
  });

  it("keeps it withheld once they answer with a role that only reads", async () => {
    open();
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    await act(async () => answer(holding("data-analyst")));
    await waitFor(() => expect(state()).toBe("denied settled withheld"));
  });

  it("offers it when the grants could not be read: the service decides", async () => {
    open();
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    await act(async () => fail());
    await waitFor(() => expect(state()).toBe("unknown settled offered"));
  });

  it("offers it under a role the console does not know", async () => {
    open();
    await waitFor(() => expect(mockSend).toHaveBeenCalledTimes(1));
    await act(async () => answer(holding("regional-curator")));
    await waitFor(() => expect(state()).toBe("unknown settled offered"));
  });

  it("is settled where nobody provides grants, and under a fixture unless it says pending", () => {
    render(<Page />);
    expect(state()).toBe("unknown settled offered");
    render(
      <OwnGrantsFixture grants={undefined} pending>
        <p data-testid="inner">
          <Page />
        </p>
      </OwnGrantsFixture>,
    );
    expect(screen.getAllByTestId("state").at(-1)?.textContent).toBe(
      "unknown pending withheld",
    );
  });
});
