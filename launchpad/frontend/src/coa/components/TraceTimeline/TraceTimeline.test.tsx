// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { QueryTraceRecord, QueryTraceStep } from "@app-types";
import { TIER2_SQL_RESPONSE } from "../../app-types/query-trace.fixtures";
import { TraceTimeline } from "./TraceTimeline";

const TIER2 = TIER2_SQL_RESPONSE.trace as QueryTraceRecord;

const PARALLEL: QueryTraceStep[] = [
  { step: "query.embed", status: "success", durationMs: 100, atMs: 100 },
  {
    step: "t3.vector_search",
    status: "success",
    durationMs: 400,
    atMs: 510,
    parallelGroup: "t3.retrieve",
  },
  {
    step: "t3.graph_traverse",
    status: "denied",
    durationMs: 250,
    atMs: 360,
    parallelGroup: "t3.retrieve",
  },
  {
    step: "t3.retrieve",
    status: "success",
    durationMs: 650,
    wallMs: 410,
    atMs: 512,
  },
  { step: "t3.synthesize", status: "skipped", durationMs: 0, atMs: 520 },
];

describe("TraceTimeline", () => {
  it("is a table inside a labelled, keyboard-reachable region", () => {
    render(<TraceTimeline steps={TIER2.steps} totalMs={TIER2.totalMs} />);
    const region = screen.getByRole("region", { name: "Step timeline" });
    expect(region).toHaveAttribute("tabindex", "0");
    const table = within(region).getByRole("table");
    expect(
      within(table)
        .getAllByRole("columnheader")
        .slice(0, 4)
        .map((h) => h.textContent),
    ).toEqual(["Step", "Status", "Start", "End"]);
    expect(within(table).getAllByRole("rowheader")).toHaveLength(7);
  });

  it("gives every bar a text alternative in its row and hides the drawing", () => {
    render(<TraceTimeline steps={TIER2.steps} totalMs={TIER2.totalMs} />);
    const row = screen.getByTestId("timeline-row-5");
    expect(row).toHaveTextContent("Sql Execute");
    expect(row).toHaveTextContent("Resolved");
    expect(row).toHaveTextContent("1,551 ms");
    expect(row).toHaveTextContent("3,391 ms");
    const bar = screen.getByTestId("timeline-bar-5");
    expect(bar.closest("[aria-hidden='true']")).not.toBeNull();
    expect(bar).toHaveAttribute(
      "title",
      "Sql Execute — Resolved — 1,551 ms → 3,391 ms",
    );
  });

  it("places and sizes the bar from the layout", () => {
    render(<TraceTimeline steps={TIER2.steps} totalMs={TIER2.totalMs} />);
    const bar = screen.getByTestId("timeline-bar-5");
    expect(bar.style.left).toBe("45.46%");
    expect(bar.style.width).toBe("53.93%");
  });

  it("shows the axis from zero to the total time", () => {
    render(<TraceTimeline steps={TIER2.steps} totalMs={TIER2.totalMs} />);
    const header = screen.getAllByRole("columnheader")[4];
    expect(header).toHaveTextContent("0 ms");
    expect(header).toHaveTextContent("3,412 ms");
  });

  it("draws a parallel group's members inside the group's row", () => {
    render(<TraceTimeline steps={PARALLEL} totalMs={520} answeredBy="tier3" />);
    const groupRow = screen.getByTestId("timeline-row-3");
    expect(groupRow).toHaveTextContent("Retrieve");
    expect(groupRow).toHaveTextContent("Parallel");
    expect(within(groupRow).getByTestId("timeline-bar-3")).toHaveAttribute(
      "data-group-parent",
      "true",
    );
    expect(
      within(groupRow).getByTestId("timeline-member-3-1"),
    ).toBeInTheDocument();
    expect(within(groupRow).getByTestId("timeline-member-3-2")).toHaveAttribute(
      "data-tone",
      "problem",
    );
    // The group comes before its members, which keep their own rows.
    const order = screen
      .getAllByRole("rowheader")
      .map((h) => h.textContent?.trim().split(" ")[0]);
    expect(order).toEqual([
      "Embed",
      "Retrieve",
      "Vector",
      "Graph",
      "Synthesize",
    ]);
  });

  it("marks denied and skipped steps differently from successful ones, in words too", () => {
    render(<TraceTimeline steps={PARALLEL} totalMs={520} />);
    expect(screen.getByTestId("timeline-bar-2")).toHaveAttribute(
      "data-tone",
      "problem",
    );
    expect(screen.getByTestId("timeline-row-2")).toHaveTextContent("Denied");
    expect(screen.getByTestId("timeline-bar-4")).toHaveAttribute(
      "data-tone",
      "neutral",
    );
    expect(screen.getByTestId("timeline-row-4")).toHaveTextContent("Skipped");
    expect(screen.getByTestId("timeline-bar-0")).toHaveAttribute(
      "data-tone",
      "ok",
    );
  });

  it("lists Answering tier in the legend only when a tier is highlighted", () => {
    const { unmount } = render(
      <TraceTimeline steps={TIER2.steps} totalMs={TIER2.totalMs} />,
    );
    expect(screen.queryByText("Answering tier")).toBeNull();
    unmount();
    render(
      <TraceTimeline
        steps={TIER2.steps}
        totalMs={TIER2.totalMs}
        answeredBy="tier2-sql"
      />,
    );
    // Four step rows and the legend entry.
    expect(screen.getAllByText("Answering tier")).toHaveLength(5);
  });

  it("says so when there are no steps", () => {
    render(<TraceTimeline steps={[]} totalMs={0} />);
    expect(
      screen.getByText("No steps were recorded for this query."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });
});
