// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// Closing a namespace to agents as part of deleting it: the real hooks and the real
// generated commands; only COA's answers are stood in for.
import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  CloseNamespaceToAgentsCommand,
  ControlPlaneServiceServiceException,
  GetNamespaceAgentAccessCommand,
} from "@coa/control-plane-client";
import { useCloseToAgentsOnDeletion } from "./use-namespace-agent-access";

const { coa } = vi.hoisted(() => ({
  coa: {
    send: (() => Promise.resolve()) as (command: unknown) => Promise<unknown>,
  },
}));

vi.mock("../components/ControlPlaneClientProvider", () => ({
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

let open: boolean;
let refuseRead: number | undefined;
let refuseClosing: number | undefined;
let sent: unknown[];

beforeEach(() => {
  open = true;
  refuseRead = undefined;
  refuseClosing = undefined;
  sent = [];
  coa.send = async (command) => {
    sent.push(command);
    if (command instanceof GetNamespaceAgentAccessCommand) {
      if (refuseRead) throw refusal(refuseRead);
      return { agentAccess: { namespaceId: "ns-1", open, openCount: 1, limit: 10, canChange: true } };
    }
    if (refuseClosing) throw refusal(refuseClosing);
    return { agentAccess: { namespaceId: "ns-1", open: false, openCount: 0, limit: 10, canChange: true } };
  };
});

const closings = () =>
  sent.filter((command) => command instanceof CloseNamespaceToAgentsCommand);
const reads = () =>
  sent.filter((command) => command instanceof GetNamespaceAgentAccessCommand);

function mount(namespaceId = "ns-1") {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useCloseToAgentsOnDeletion(namespaceId), { wrapper });
}

describe("closing a namespace to agents when it is deleted", () => {
  it("an open one: sends the closing of that namespace, and nothing else", async () => {
    const { result } = mount();
    await waitFor(() => expect(result.current.isOpen).toBe(true));
    await expect(result.current.close()).resolves.toBe(true);
    expect(closings()).toHaveLength(1);
    expect((closings()[0] as CloseNamespaceToAgentsCommand).input).toEqual({
      namespaceId: "ns-1",
    });
  });

  it("one that is known not to be open: sends nothing", async () => {
    open = false;
    const { result } = mount();
    await waitFor(() => expect(reads().length).toBeGreaterThan(0));
    await waitFor(() => expect(result.current.isOpen).toBe(false));
    await expect(result.current.close()).resolves.toBe(true);
    expect(closings()).toHaveLength(0);
  });

  it("an environment without an agent channel: sends nothing", async () => {
    refuseRead = 501;
    const { result } = mount();
    await waitFor(() => expect(reads().length).toBeGreaterThan(0));
    await new Promise((done) => setTimeout(done, 20));
    await expect(result.current.close()).resolves.toBe(true);
    expect(closings()).toHaveLength(0);
  });

  it("a state that is not known: sends the closing rather than assume it is closed", async () => {
    refuseRead = 503;
    const { result } = mount();
    await waitFor(() => expect(reads().length).toBeGreaterThan(0));
    await expect(result.current.close()).resolves.toBe(true);
    expect(closings()).toHaveLength(1);
  });

  it.each([403, 409, 503])(
    "a closing that is refused (%i) is reported as not done, not thrown",
    async (status) => {
      refuseClosing = status;
      const { result } = mount();
      await waitFor(() => expect(result.current.isOpen).toBe(true));
      await expect(result.current.close()).resolves.toBe(false);
      expect(closings()).toHaveLength(1);
    },
  );

  it("no namespace: asks nothing and sends nothing", async () => {
    const { result } = mount("");
    await expect(result.current.close()).resolves.toBe(true);
    expect(sent).toHaveLength(0);
  });
});
