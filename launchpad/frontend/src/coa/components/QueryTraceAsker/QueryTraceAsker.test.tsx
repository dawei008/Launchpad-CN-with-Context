// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { askerDisplay, QueryTraceAsker } from "./index";

const SERVICE_ID = "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20";
const PERSON_ID = "3a2b1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d";

describe("askerDisplay", () => {
  it("names a service identity and keeps its id as secondary text", () => {
    expect(
      askerDisplay(
        {
          entry: "mcp-service",
          principal: SERVICE_ID,
          principalLabel: SERVICE_ID,
        },
        "Service identity",
      ),
    ).toEqual({ name: "Service identity", id: SERVICE_ID, service: true });
  });

  it("shows a service identity by the name the deployment gave it", () => {
    expect(
      askerDisplay(
        {
          entry: "mcp-service",
          principal: SERVICE_ID,
          principalLabel: "launchpad",
        },
        "Service identity",
      ),
    ).toEqual({ name: "launchpad", id: SERVICE_ID, service: true });
  });

  it("falls back to Service identity for an older record without a label", () => {
    expect(
      askerDisplay(
        { entry: "mcp-service", principal: SERVICE_ID },
        "Service identity",
      ),
    ).toEqual({ name: "Service identity", id: SERVICE_ID, service: true });
  });

  it("shows a person by their label and keeps the id aside", () => {
    expect(
      askerDisplay(
        {
          entry: "playground",
          principal: PERSON_ID,
          principalLabel: "analyst@example.com",
        },
        "Service identity",
      ),
    ).toEqual({ name: "analyst@example.com", id: PERSON_ID, service: false });
  });

  it.each(["playground", "mcp-service"])(
    "shows a person without an e-mail address by login name (%s)",
    (entry) => {
      expect(
        askerDisplay(
          {
            entry,
            principal: PERSON_ID,
            principalLabel: "zhang-san@platform.invalid",
          },
          "Service identity",
        ),
      ).toEqual({ name: "zhang-san", id: PERSON_ID, service: false });
    },
  );

  it("shows a person whose query came through a service identity's runtime as that person", () => {
    // Launchpad with a signed-in user: the entry says how the query came in,
    // the record is the user's (serve stores their e-mail as the label).
    expect(
      askerDisplay(
        {
          entry: "mcp-service",
          principal: PERSON_ID,
          principalLabel: "analyst@example.com",
        },
        "Service identity",
      ),
    ).toEqual({ name: "analyst@example.com", id: PERSON_ID, service: false });
  });

  it("does not take a service identity's name or id for a person", () => {
    for (const principalLabel of ["launchpad", "lp2", SERVICE_ID, undefined]) {
      expect(
        askerDisplay(
          { entry: "mcp-service", principal: SERVICE_ID, principalLabel },
          "Service identity",
        ).service,
      ).toBe(true);
    }
  });

  it("does not repeat an id that is already the label", () => {
    expect(
      askerDisplay(
        { entry: "mcp", principal: PERSON_ID, principalLabel: PERSON_ID },
        "Service identity",
      ),
    ).toEqual({ name: PERSON_ID, id: undefined, service: false });
  });

  it("shows a dash when the record names no asker", () => {
    expect(askerDisplay({ entry: "api" }, "Service identity").name).toBe("—");
  });
});

describe("QueryTraceAsker", () => {
  it("renders Service identity in front of the id for entry mcp-service", () => {
    render(
      <QueryTraceAsker
        asker={{
          entry: "mcp-service",
          principal: SERVICE_ID,
          principalLabel: SERVICE_ID,
        }}
      />,
    );
    const asker = screen.getByTestId("query-trace-service-asker");
    expect(asker).toHaveTextContent(`Service identity ${SERVICE_ID}`);
    expect(asker).toHaveAttribute("title", SERVICE_ID);
    expect(
      screen.getByTestId("query-trace-asker-id").querySelector(".coa-asker-id"),
    ).toHaveTextContent(SERVICE_ID);
  });

  it("renders the configured name with the id as secondary text", () => {
    render(
      <QueryTraceAsker
        asker={{
          entry: "mcp-service",
          principal: SERVICE_ID,
          principalLabel: "launchpad",
        }}
      />,
    );
    const asker = screen.getByTestId("query-trace-service-asker");
    expect(asker).toHaveTextContent(`launchpad ${SERVICE_ID}`);
    expect(asker).not.toHaveTextContent("Service identity");
    expect(asker).toHaveAttribute("title", SERVICE_ID);
  });

  it("renders a person behind entry mcp-service like any other person", () => {
    render(
      <QueryTraceAsker
        asker={{
          entry: "mcp-service",
          principal: PERSON_ID,
          principalLabel: "analyst@example.com",
        }}
      />,
    );
    expect(screen.getByText("analyst@example.com")).toHaveAttribute(
      "title",
      PERSON_ID,
    );
    expect(screen.queryByTestId("query-trace-service-asker")).toBeNull();
    expect(screen.queryByTestId("query-trace-asker-id")).toBeNull();
  });

  it("renders a person's label alone, with the id as a tooltip", () => {
    render(
      <QueryTraceAsker
        asker={{
          entry: "playground",
          principal: PERSON_ID,
          principalLabel: "analyst@example.com",
        }}
      />,
    );
    expect(screen.getByText("analyst@example.com")).toHaveAttribute(
      "title",
      PERSON_ID,
    );
    expect(screen.queryByTestId("query-trace-service-asker")).toBeNull();
    expect(screen.queryByText("Service identity")).toBeNull();
  });
});
