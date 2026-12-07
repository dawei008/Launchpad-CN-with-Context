// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { QueryTraceRecord, QueryTraceStep } from "@app-types";
import {
  DEEP_REASONING_RESPONSE,
  TIER2_SQL_RESPONSE,
  TIMEOUT_RESPONSE,
} from "../app-types/query-trace.fixtures";
import { computeTimelineLayout, formatMs } from "./trace-timeline";

const TIER2 = TIER2_SQL_RESPONSE.trace as QueryTraceRecord;
const DEEP = DEEP_REASONING_RESPONSE.trace as QueryTraceRecord;
const TIMEOUT = TIMEOUT_RESPONSE.trace as QueryTraceRecord;

function layoutOf(record: QueryTraceRecord, steps = record.steps) {
  return computeTimelineLayout({
    steps,
    totalMs: record.totalMs,
    mode: record.mode,
    answeredBy: record.answeredBy,
  });
}

function withoutAtMs(steps: QueryTraceStep[]): QueryTraceStep[] {
  return steps.map((step) => {
    const rest = { ...step };
    delete rest.atMs;
    return rest;
  });
}

describe("computeTimelineLayout — contract example 10.1 (standard, Tier 2 SQL)", () => {
  const layout = layoutOf(TIER2);
  const bars = layout.rows.map((r) => r.bars[0]);

  it("uses the recorded times and the query's total as the axis", () => {
    expect(layout.timing).toBe("recorded");
    expect(layout.axisMs).toBe(3412);
    expect(layout.rows).toHaveLength(7);
    expect(layout.rows.every((r) => r.bars.length === 1)).toBe(true);
  });

  it("draws each bar from atMs - durationMs to atMs", () => {
    expect(bars.map((b) => [b.step, b.startMs, b.endMs])).toEqual([
      ["query.embed", 2, 182],
      ["t1.metric_match", 184, 279],
      ["t2.sql.generate", 281, 1521],
      ["t2.sql.authorize", 1522, 1534],
      ["t2.sql.firewall", 1535, 1543],
      ["t2.sql.execute", 1551, 3391],
      ["response.assemble", 3410, 3410],
    ]);
  });

  it("positions the bars as percentages of the axis", () => {
    const execute = bars[5];
    expect(execute.leftPct).toBeCloseTo((1551 / 3412) * 100, 1);
    expect(execute.widthPct).toBeCloseTo((1840 / 3412) * 100, 1);
    expect(bars[6].widthPct).toBe(0);
    for (const b of bars) {
      expect(b.leftPct + b.widthPct).toBeLessThanOrEqual(100.01);
    }
  });

  it("marks the steps of the answering tier and no others", () => {
    expect(bars.filter((b) => b.answering).map((b) => b.step)).toEqual([
      "t2.sql.generate",
      "t2.sql.authorize",
      "t2.sql.firewall",
      "t2.sql.execute",
    ]);
  });

  it("tones a miss as neutral and a success as ok", () => {
    expect(bars[1].tone).toBe("neutral");
    expect(bars[0].tone).toBe("ok");
  });
});

describe("computeTimelineLayout — contract example 10.2 (Deep Reasoning)", () => {
  const layout = layoutOf(DEEP);
  const bars = layout.rows.map((r) => r.bars[0]);

  it("positions by atMs only: each bar runs from the previous step's atMs", () => {
    expect(layout.timing).toBe("recorded-order");
    expect(layout.axisMs).toBe(31240);
    expect(bars.map((b) => [b.step, b.startMs, b.endMs])).toEqual([
      ["agentic_session_start", 0, 3],
      ["decompose", 3, 2114],
      ["find_documents_preload", 2114, 2981],
      ["subquestion_start", 2981, 2985],
      ["next_step_select", 2985, 5121],
      ["read_document", 5121, 6242],
      ["subquestion_stop", 6242, 8011],
      ["subquestion_start", 8011, 8015],
      ["next_step_select", 8015, 9871],
      ["nl_to_sql", 9871, 29951],
      ["agentic_retrieval_stop", 29951, 30005],
      ["llm_synthesize", 30005, 31236],
    ]);
  });

  it("never adds the cumulative durations up", () => {
    const sum = DEEP.steps.reduce((n, s) => n + s.durationMs, 0);
    expect(sum).toBeGreaterThan(100000);
    expect(layout.axisMs).toBe(DEEP.totalMs);
  });

  it("tones the failed step as a problem and highlights no tier", () => {
    expect(bars.find((b) => b.step === "nl_to_sql")?.tone).toBe("problem");
    expect(bars.some((b) => b.answering)).toBe(false);
  });
});

describe("computeTimelineLayout — Deep Reasoning never highlights by name prefix", () => {
  it("marks no step even when a step name carries a tier prefix", () => {
    const layout = computeTimelineLayout({
      steps: [
        { step: "t3.vector_search", status: "success", durationMs: 5, atMs: 5 },
        { step: "nl_to_sql", status: "success", durationMs: 9, atMs: 9 },
      ],
      mode: "deep-reasoning",
      answeredBy: "tier3",
    });
    expect(layout.rows.some((r) => r.bars.some((b) => b.answering))).toBe(
      false,
    );
  });
});

describe("computeTimelineLayout — the closing query.aborted step (10.3)", () => {
  it("is a marker at the end of the query", () => {
    const layout = layoutOf(TIMEOUT);
    const last = layout.rows.at(-1)!.bars[0];
    expect(last).toMatchObject({
      step: "query.aborted",
      status: "timeout",
      marker: true,
      startMs: 120004,
      endMs: 120004,
      leftPct: 100,
      widthPct: 0,
    });
    expect(layout.axisMs).toBe(120004);
  });

  it("is clamped to the start of the axis for a negative atMs", () => {
    const layout = computeTimelineLayout({
      steps: [
        { step: "query.aborted", status: "error", durationMs: 0, atMs: -40 },
      ],
      totalMs: 1000,
    });
    expect(layout.rows[0].bars[0]).toMatchObject({
      marker: true,
      startMs: 0,
      endMs: 0,
      leftPct: 0,
    });
  });

  it("stays at the end of the axis when the record has no step times", () => {
    const layout = layoutOf(TIMEOUT, withoutAtMs(TIMEOUT.steps));
    const last = layout.rows.at(-1)!.bars[0];
    expect(layout.timing).toBe("estimated");
    expect(last.marker).toBe(true);
    expect(last.leftPct).toBe(100);
  });
});

describe("computeTimelineLayout — records without atMs", () => {
  it("lays standard steps end to end by duration", () => {
    const layout = layoutOf(TIER2, withoutAtMs(TIER2.steps));
    expect(layout.timing).toBe("estimated");
    expect(
      layout.rows.map((r) => [r.bars[0].startMs, r.bars[0].endMs]),
    ).toEqual([
      [0, 180],
      [180, 275],
      [275, 1515],
      [1515, 1527],
      [1527, 1535],
      [1535, 3375],
      [3375, 3375],
    ]);
    // The total is longer than the durations add up to (gaps are not known).
    expect(layout.axisMs).toBe(3412);
  });

  it("falls back as a whole when a single step lacks atMs", () => {
    const steps = TIER2.steps.map((s, i) =>
      i === 3 ? withoutAtMs([s])[0] : s,
    );
    expect(layoutOf(TIER2, steps).timing).toBe("estimated");
  });

  it("reads Deep Reasoning durations as time since the start where they grow", () => {
    const layout = layoutOf(DEEP, withoutAtMs(DEEP.steps));
    const bars = layout.rows.map((r) => r.bars[0]);
    expect(layout.timing).toBe("estimated");
    expect([bars[1].startMs, bars[1].endMs]).toEqual([0, 2110]);
    expect([bars[9].startMs, bars[9].endMs]).toEqual([9870, 29950]);
    // llm_synthesize reports its own 1,190 ms, so it follows the last step.
    expect([bars[11].startMs, bars[11].endMs]).toEqual([30004, 31194]);
    expect(layout.axisMs).toBe(31240);
  });
});

describe("computeTimelineLayout — parallel groups", () => {
  const steps: QueryTraceStep[] = [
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
      status: "failed",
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
    { step: "t3.synthesize", status: "success", durationMs: 900, atMs: 1420 },
  ];

  it("puts the group and its members on one row, the group's span first", () => {
    const layout = computeTimelineLayout({
      steps,
      totalMs: 1425,
      mode: "standard",
      answeredBy: "tier3",
    });
    expect(layout.rows).toHaveLength(3);
    const group = layout.rows[1];
    expect(group.parallelGroup).toBe("t3.retrieve");
    expect(group.bars.map((b) => b.step)).toEqual([
      "t3.retrieve",
      "t3.vector_search",
      "t3.graph_traverse",
    ]);
    expect(group.bars[0].groupParent).toBe(true);
    // The group's span is its elapsed time (wallMs), not the summed durations.
    expect([group.bars[0].startMs, group.bars[0].endMs]).toEqual([102, 512]);
    // The members overlap in time.
    expect([group.bars[1].startMs, group.bars[1].endMs]).toEqual([110, 510]);
    expect([group.bars[2].startMs, group.bars[2].endMs]).toEqual([110, 360]);
    expect(group.bars[2].tone).toBe("problem");
    expect(group.bars.every((b) => b.answering)).toBe(true);
  });

  it("starts the members together when there are no recorded times", () => {
    const layout = computeTimelineLayout({
      steps: withoutAtMs(steps),
      totalMs: 1425,
      mode: "standard",
    });
    const group = layout.rows[1];
    expect(group.bars.map((b) => [b.step, b.startMs, b.endMs])).toEqual([
      ["t3.retrieve", 100, 510],
      ["t3.vector_search", 100, 500],
      ["t3.graph_traverse", 100, 350],
    ]);
    // The next step starts after the group's elapsed time, not after the sum.
    expect(layout.rows[2].bars[0].startMs).toBe(510);
  });
});

describe("computeTimelineLayout — edge cases", () => {
  it("returns an empty layout with a non-zero axis for no steps", () => {
    expect(computeTimelineLayout({ steps: [] })).toEqual({
      rows: [],
      axisMs: 1,
      timing: "recorded",
    });
  });

  it("clamps a bar that would start before the query did", () => {
    const layout = computeTimelineLayout({
      steps: [{ step: "x", status: "success", durationMs: 500, atMs: 200 }],
      totalMs: 1000,
    });
    expect(layout.rows[0].bars[0]).toMatchObject({ startMs: 0, endMs: 200 });
  });

  it("extends the axis when a step ends after the reported total", () => {
    const layout = computeTimelineLayout({
      steps: [{ step: "x", status: "success", durationMs: 10, atMs: 1500 }],
      totalMs: 1000,
    });
    expect(layout.axisMs).toBe(1500);
  });

  it("tones denied as a problem and timeout as a warning", () => {
    const layout = computeTimelineLayout({
      steps: [
        { step: "a", status: "denied", durationMs: 1, atMs: 1 },
        { step: "b", status: "timeout", durationMs: 1, atMs: 2 },
      ],
    });
    expect(layout.rows.map((r) => r.bars[0].tone)).toEqual([
      "problem",
      "warning",
    ]);
  });
});

describe("formatMs", () => {
  it("shows milliseconds below ten seconds and seconds from there on", () => {
    expect(formatMs(0, "en")).toBe("0 ms");
    expect(formatMs(3412, "en")).toBe("3,412 ms");
    expect(formatMs(31240, "en")).toBe("31.2 s");
  });
});
