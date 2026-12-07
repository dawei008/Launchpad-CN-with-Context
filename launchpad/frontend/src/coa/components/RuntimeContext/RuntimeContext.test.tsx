// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { vi, describe, it, expect, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import React, { useContext } from "react";
import { RuntimeContextProvider, RuntimeConfigContext } from "./index";

const validConfig = {
  region: "us-east-1",
  authority: "https://mock-authority",
  clientId: "mock-client-id",
};

const Consumer = () => {
  const ctx = useContext(RuntimeConfigContext);
  if (!ctx) return <span>no context</span>;
  return <span data-testid="region">{ctx.region}</span>;
};

describe("RuntimeContextProvider", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("loads config and provides context", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      json: () => Promise.resolve(validConfig),
    } as Response);

    render(
      <RuntimeContextProvider>
        <Consumer />
      </RuntimeContextProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("region")).toHaveTextContent("us-east-1");
    });
  });

  it("shows error when required fields are missing", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ region: "us-east-1" }),
    } as Response);

    render(
      <RuntimeContextProvider>
        <Consumer />
      </RuntimeContextProvider>,
    );

    await waitFor(() => {
      expect(
        screen.getByText(/must have region, authority, and clientId/i),
      ).toBeInTheDocument();
    });
  });

  it("shows error on HTTP failure", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: false,
      status: 404,
    } as Response);

    render(
      <RuntimeContextProvider>
        <Consumer />
      </RuntimeContextProvider>,
    );

    await waitFor(() => {
      expect(
        screen.getByText(/No runtime-config.json detected/i),
      ).toBeInTheDocument();
    });
  });

  it("shows error on network failure", async () => {
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new Error("network"));

    render(
      <RuntimeContextProvider>
        <Consumer />
      </RuntimeContextProvider>,
    );

    await waitFor(() => {
      expect(
        screen.getByText(/No runtime-config.json detected/i),
      ).toBeInTheDocument();
    });
  });

  it("resolves the endpoints of the file the console's host generates", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          ...validConfig,
          apiEndpoint: "/api/coa/data",
          agentCoreEndpoint: "/api/coa/agentcore/serve/",
          mcpEndpoint: "https://203.0.113.20:8443/agentcore/mcp/",
          entryCaCertificateUrl: "/downloads/coa-entry-ca.pem",
        }),
    } as Response);
    const Endpoints = () => {
      const ctx = useContext(RuntimeConfigContext);
      return (
        <span data-testid="endpoints">
          {[
            ctx?.apiEndpoint,
            ctx?.agentCoreEndpoint,
            ctx?.mcpEndpoint,
            ctx?.entryCaCertificateUrl,
          ].join(" ")}
        </span>
      );
    };

    render(
      <RuntimeContextProvider>
        <Endpoints />
      </RuntimeContextProvider>,
    );

    const origin = window.location.origin;
    await waitFor(() => {
      expect(screen.getByTestId("endpoints")).toHaveTextContent(
        `${origin}/api/coa/data ${origin}/api/coa/agentcore/serve/ https://203.0.113.20:8443/agentcore/mcp/ ${origin}/downloads/coa-entry-ca.pem`,
      );
    });
  });

  it("gives the pages no endpoint on another host, no runtime ARN to post to and no sign-in settings object", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          ...validConfig,
          apiEndpoint:
            "https://abc123.execute-api.cn-northwest-1.amazonaws.com.cn/prod/",
          agentCoreEndpoint: "https://evil.example/serve",
          serveRuntimeArn:
            "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/s",
        }),
    } as Response);
    const Dump = () => {
      const ctx = useContext(RuntimeConfigContext);
      return <span data-testid="dump">{JSON.stringify(ctx)}</span>;
    };

    render(
      <RuntimeContextProvider>
        <Dump />
      </RuntimeContextProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("dump")).toHaveTextContent(
        JSON.stringify(validConfig),
      );
    });
  });
});
