// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What the pages know about the person's own grants keeps up with the grants.
 *
 * The case: a member creates a data domain and opens its page. They are its
 * owner, so "Edit" is offered: grants the layout read once, before the domain
 * existed, are not what the page goes by until the browser is reloaded.
 */
import React, { useState } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { GrantSummary } from "@coa/control-plane-client";

import { dataPermission, type DataAction } from "../../utils/data-permissions";
import { useCreateNamespace } from "../../api-hooks/use-create-namespace";
import { useDeleteGrant } from "../../api-hooks/use-delete-grant";
import { OwnGrantsProvider, useOwnGrants } from "./index";

const mockSend = vi.fn();

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: mockSend }),
}));
vi.mock("../ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: mockSend }),
}));

const ME = "member@example.com";
const CREATOR: GrantSummary = {
  grantId: "g-creator",
  namespaceId: "GLOBAL",
  principalType: "User",
  principalId: ME,
  role: "namespace-creator",
} as GrantSummary;
const ownerOf = (namespaceId: string): GrantSummary =>
  ({
    grantId: `g-owner-${namespaceId}`,
    namespaceId,
    principalType: "User",
    principalId: ME,
    role: "namespace-owner",
  }) as GrantSummary;

/** The data service: the person's grants as they are now, and how often they were asked for. */
let grantsNow: GrantSummary[];
let grantReads: number;
let clock: number;

beforeEach(() => {
  grantsNow = [CREATOR];
  grantReads = 0;
  clock = Date.now();
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  mockSend.mockReset();
  mockSend.mockImplementation(
    async (command: { constructor: { name: string } }) => {
      switch (command.constructor.name) {
        case "ListPrincipalGrantsCommand":
          grantReads += 1;
          return { grants: [...grantsNow] };
        case "CreateNamespaceCommand":
          grantsNow = [...grantsNow, ownerOf("ns-new")];
          return { namespace: { namespaceId: "ns-new", owner: ME } };
        case "DeleteGrantCommand":
          grantsNow = grantsNow.filter(
            (grant) => grant.namespaceId !== "ns-new",
          );
          return {};
        default:
          throw new Error(`unexpected command ${command.constructor.name}`);
      }
    },
  );
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** A page: one control, offered or not by what the person's grants say. */
function Page({
  action,
  namespaceId,
}: {
  action: DataAction;
  namespaceId?: string;
}) {
  const verdict = dataPermission(action, useOwnGrants(), namespaceId);
  return <p data-testid="verdict">{verdict}</p>;
}

type Route = { action: DataAction; namespaceId?: string };
let goTo: (route: Route) => void;
let createNamespace: () => Promise<unknown>;
let removeGrant: () => Promise<unknown>;

/** The data pages' layout: the provider stays, the page under it changes with the address. */
function Console({ first }: { first: Route }) {
  const [route, setRoute] = useState(first);
  goTo = setRoute;
  const creating = useCreateNamespace();
  const removing = useDeleteGrant();
  createNamespace = () => creating.mutateAsync({ name: "new", owner: ME });
  removeGrant = () =>
    removing.mutateAsync({ namespaceId: "ns-new", grantId: "g-owner-ns-new" });
  return <Page key={JSON.stringify(route)} {...route} />;
}

function open(first: Route) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <OwnGrantsProvider>
        <Console first={first} />
      </OwnGrantsProvider>
    </QueryClientProvider>,
  );
}

const verdict = () => screen.getByTestId("verdict").textContent;
const later = (seconds: number) => {
  clock += seconds * 1000;
};

describe("the person's own grants on the data pages", () => {
  it("offers Edit on a data domain the person created a moment ago, without a reload", async () => {
    open({ action: "createNamespace" });
    await waitFor(() => expect(verdict()).toBe("allowed"));

    await act(() => createNamespace());
    later(4);
    act(() => goTo({ action: "manageNamespace", namespaceId: "ns-new" }));

    await waitFor(() => expect(verdict()).toBe("allowed"));
  });

  it("reads the grants again when a page is entered, so a role given meanwhile counts", async () => {
    open({ action: "manageNamespace", namespaceId: "ns-new" });
    await waitFor(() => expect(verdict()).toBe("denied"));

    // An administrator makes them the owner; nothing on this page did it.
    grantsNow = [CREATOR, ownerOf("ns-new")];
    later(30);
    act(() => goTo({ action: "grantPermissions", namespaceId: "ns-new" }));

    await waitFor(() => expect(verdict()).toBe("allowed"));
    expect(grantReads).toBe(2);
  });

  it("stops offering a control once the role was taken back and a page is entered", async () => {
    grantsNow = [CREATOR, ownerOf("ns-new")];
    open({ action: "manageNamespace", namespaceId: "ns-new" });
    await waitFor(() => expect(verdict()).toBe("allowed"));

    grantsNow = [CREATOR];
    later(30);
    act(() => goTo({ action: "manageSource", namespaceId: "ns-new" }));

    await waitFor(() => expect(verdict()).toBe("denied"));
  });

  it("reads them again right after the person removed a grant themselves", async () => {
    grantsNow = [CREATOR, ownerOf("ns-new")];
    open({ action: "manageNamespace", namespaceId: "ns-new" });
    await waitFor(() => expect(verdict()).toBe("allowed"));

    await act(() => removeGrant());

    await waitFor(() => expect(verdict()).toBe("denied"));
  });

  it("asks once for pages entered within the same moment", async () => {
    open({ action: "createNamespace" });
    await waitFor(() => expect(verdict()).toBe("allowed"));

    act(() => goTo({ action: "manageNamespace", namespaceId: "ns-1" }));
    act(() => goTo({ action: "manageSource", namespaceId: "ns-1" }));
    later(1);
    act(() => goTo({ action: "manageMetric", namespaceId: "ns-1" }));

    await waitFor(() => expect(verdict()).toBe("denied"));
    expect(grantReads).toBe(1);
  });
});
