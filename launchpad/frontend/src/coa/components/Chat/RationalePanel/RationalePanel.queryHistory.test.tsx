// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The link from the Playground's Rationale panel to the stored record of the
 * question just asked. It needs the namespace id and the request id the
 * response carries, and nothing of the runtime configuration: the console's
 * runtime-config.json has no key for query history, which is always there.
 */
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { describe, expect, it } from "vitest";
import type { ChatMessage } from "@app-types";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { RationalePanel } from "./RationalePanel";

const NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c";

/** What the console's host writes (infra/ec2/data-pages.sh), and no more. */
const CONSOLE = {
  region: "cn-northwest-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
} as RuntimeContext;

function message(requestId: string): ChatMessage {
  return {
    id: "msg-1",
    role: "assistant",
    content: "The loss ratio is 71.3%",
    timestamp: new Date("2026-01-01T12:00:00Z"),
    response: {
      requestId,
      result: {
        tier: 1,
        confidence: { score: 0.9, rationale: "match" },
        trace: [{ step: "t1.metric_match", status: "success", durationMs: 15 }],
        partial: false,
      },
    },
  };
}

function Detail() {
  const { namespaceId, requestId } = useParams();
  return (
    <div>
      DETAIL {namespaceId} {requestId}
    </div>
  );
}

function renderPanel(
  ctx: RuntimeContext | undefined,
  props: Partial<React.ComponentProps<typeof RationalePanel>>,
) {
  return render(
    <RuntimeConfigContext.Provider value={ctx}>
      <MemoryRouter initialEntries={["/playground"]}>
        <Routes>
          <Route
            path="/playground"
            element={
              <RationalePanel
                message={message("req-abc-123")}
                sessionId="session-1"
                userQuery="What is the loss ratio?"
                {...props}
              />
            }
          />
          <Route
            path="/query-history/:namespaceId/:requestId"
            element={<Detail />}
          />
        </Routes>
      </MemoryRouter>
    </RuntimeConfigContext.Provider>,
  );
}

const LINK = "rationale-query-history-link";

describe("RationalePanel — link to the stored record", () => {
  it("opens the record of this request in this namespace", () => {
    renderPanel(CONSOLE, { namespaceId: NS });
    const link = screen.getByTestId(LINK);
    expect(link).toHaveTextContent("Open in query history");
    expect(link).toHaveAttribute("href", `/query-history/${NS}/req-abc-123`);
    // The link to the full trace stays.
    expect(screen.getByText("Open full trace")).toBeInTheDocument();
    fireEvent.click(link);
    expect(screen.getByText(`DETAIL ${NS} req-abc-123`)).toBeInTheDocument();
  });

  it.each([
    ["the console's configuration", CONSOLE],
    ["no runtime configuration at all", undefined],
    [
      "a configuration that says the feature is off",
      { ...CONSOLE, queryTraceHistoryEnabled: false } as RuntimeContext,
    ],
  ])("does not depend on the runtime configuration (%s)", (_name, ctx) => {
    renderPanel(ctx, { namespaceId: NS });
    expect(screen.getByTestId(LINK)).toHaveAttribute(
      "href",
      `/query-history/${NS}/req-abc-123`,
    );
  });

  it("is absent when the panel was given no namespace id", () => {
    renderPanel(CONSOLE, {});
    expect(screen.queryByTestId(LINK)).toBeNull();
  });

  it("is absent when the response carries no request id", () => {
    renderPanel(CONSOLE, { namespaceId: NS, message: message("") });
    expect(screen.queryByTestId(LINK)).toBeNull();
  });
});
