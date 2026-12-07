// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Layout of a stored query trace on one shared time axis. Pure: the component
 * that draws it (components/TraceTimeline) only turns the numbers into CSS.
 *
 * Three ways to place a step, in order of preference:
 *
 * - `recorded`: every step carries `atMs` (the moment it ended). A bar runs
 *   from `max(0, atMs - length)` to `atMs`, where the length is `wallMs` when
 *   the step has one (a parallel group's elapsed time) and `durationMs`
 *   otherwise.
 * - `recorded-order`: Deep Reasoning with `atMs`. Most of its steps report the
 *   time since the query started as `durationMs`, so durations are not used at
 *   all: a bar runs from the previous step's `atMs` to its own.
 * - `estimated`: at least one step has no `atMs` (a record written before the
 *   feature stored it). Steps are laid end to end by their durations; the
 *   members of a parallel group start together.
 */
import type { QueryTraceStep } from "@app-types";
import { QUERY_ABORTED_STEP } from "@app-types";
import { mapTraceStatus } from "@components/Chat/step-labels";

export type TimelineTiming = "recorded" | "recorded-order" | "estimated";

/** How a bar reads: fine, failed or denied, degraded, or did not run. */
export type TimelineTone = "ok" | "problem" | "warning" | "neutral";

export interface TimelineBar {
  /** Position of the step in the record's `steps`. */
  index: number;
  step: string;
  status: string;
  startMs: number;
  endMs: number;
  /** Start of the bar, in percent of the axis. */
  leftPct: number;
  /** Length of the bar, in percent of the axis. Zero for a marker. */
  widthPct: number;
  tone: TimelineTone;
  /** The step belongs to the tier that produced the answer. */
  answering: boolean;
  /** The closing `query.aborted` step: a point, not a span. */
  marker: boolean;
  /** The step that names a parallel group (its bar is the group's span). */
  groupParent: boolean;
}

export interface TimelineRow {
  key: string;
  /** Set when the row holds a parallel group; its bars overlap in time. */
  parallelGroup?: string;
  bars: TimelineBar[];
}

export interface TimelineLayout {
  rows: TimelineRow[];
  /** Length of the axis in milliseconds (never zero). */
  axisMs: number;
  timing: TimelineTiming;
}

export interface TimelineInput {
  steps: readonly QueryTraceStep[];
  /** Total time of the query; the axis is at least this long. */
  totalMs?: number;
  mode?: string;
  answeredBy?: string;
}

/** Trace step prefix of each answering tier (contract §8.2). */
const ANSWERING_PREFIX: Readonly<Record<string, string>> = {
  tier1: "t1.",
  "tier2-sql": "t2.sql.",
  "tier2-vkg": "t2.vkg.",
  "tier2-sparql": "t2.sparql.",
  tier3: "t3.",
};

function toneOf(status: string): TimelineTone {
  switch (mapTraceStatus(status)) {
    case "success":
      return "ok";
    case "error":
      return "problem";
    case "warning":
      return "warning";
    default:
      return "neutral";
  }
}

function isNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

interface Span {
  startMs: number;
  endMs: number;
}

function recordedSpans(steps: readonly QueryTraceStep[]): Span[] {
  return steps.map((s) => {
    const endMs = Math.max(0, s.atMs ?? 0);
    const length = Math.max(0, isNumber(s.wallMs) ? s.wallMs : s.durationMs);
    return { startMs: Math.max(0, endMs - length), endMs };
  });
}

function recordedOrderSpans(steps: readonly QueryTraceStep[]): Span[] {
  let previous = 0;
  return steps.map((s) => {
    const endMs = Math.max(0, s.atMs ?? 0);
    const span = { startMs: Math.min(previous, endMs), endMs };
    previous = Math.max(previous, endMs);
    return span;
  });
}

/**
 * Deep Reasoning without `atMs`. A duration at least as large as the time
 * already covered is read as "time since the query started" (what most of its
 * steps report); a smaller one as the step's own duration.
 */
function estimatedDeepReasoningSpans(steps: readonly QueryTraceStep[]): Span[] {
  let cursor = 0;
  return steps.map((s) => {
    const duration = Math.max(0, s.durationMs);
    const endMs = duration >= cursor ? duration : cursor + duration;
    const span = { startMs: cursor, endMs };
    cursor = endMs;
    return span;
  });
}

function estimatedSpans(
  steps: readonly QueryTraceStep[],
  groups: ReadonlySet<string>,
): Span[] {
  let cursor = 0;
  // Start and furthest end of each parallel group seen so far.
  const open = new Map<string, Span>();
  const closeGroups = () => {
    for (const span of open.values()) cursor = Math.max(cursor, span.endMs);
    open.clear();
  };
  return steps.map((s) => {
    const duration = Math.max(0, s.durationMs);
    if (s.parallelGroup) {
      const group = open.get(s.parallelGroup) ?? {
        startMs: cursor,
        endMs: cursor,
      };
      const span = { startMs: group.startMs, endMs: group.startMs + duration };
      group.endMs = Math.max(group.endMs, span.endMs);
      open.set(s.parallelGroup, group);
      return span;
    }
    if (groups.has(s.step)) {
      // The step that names the group spans it.
      const group = open.get(s.step);
      const startMs = group ? group.startMs : cursor;
      const length = isNumber(s.wallMs) ? Math.max(0, s.wallMs) : duration;
      const span = { startMs, endMs: startMs + length };
      open.set(s.step, {
        startMs,
        endMs: Math.max(span.endMs, group?.endMs ?? 0),
      });
      cursor = Math.max(cursor, span.endMs);
      return span;
    }
    closeGroups();
    const span = { startMs: cursor, endMs: cursor + duration };
    cursor = span.endMs;
    return span;
  });
}

export function computeTimelineLayout(input: TimelineInput): TimelineLayout {
  const { steps, totalMs, mode, answeredBy } = input;
  const deepReasoning = mode === "deep-reasoning";
  const groups = new Set(
    steps.flatMap((s) => (s.parallelGroup ? [s.parallelGroup] : [])),
  );

  const timing: TimelineTiming = !steps.every((s) => isNumber(s.atMs))
    ? "estimated"
    : deepReasoning
      ? "recorded-order"
      : "recorded";

  const spans =
    timing === "recorded"
      ? recordedSpans(steps)
      : timing === "recorded-order"
        ? recordedOrderSpans(steps)
        : deepReasoning
          ? estimatedDeepReasoningSpans(steps)
          : estimatedSpans(steps, groups);

  const furthest = spans.reduce((max, s) => Math.max(max, s.endMs), 0);
  const axisMs = Math.max(isNumber(totalMs) ? totalMs : 0, furthest, 1);
  // Deep Reasoning steps carry plain names and tool names, not tier prefixes:
  // the answer came from the run as a whole, so no single step is marked.
  const prefix =
    answeredBy && !deepReasoning ? ANSWERING_PREFIX[answeredBy] : undefined;

  const rows: TimelineRow[] = [];
  const groupRows = new Map<string, TimelineRow>();

  steps.forEach((s, index) => {
    const marker = s.step === QUERY_ABORTED_STEP;
    // The closing marker sits at the end of the query whatever its own timing says.
    const markerAt = isNumber(s.atMs) ? Math.max(0, s.atMs) : axisMs;
    const span = marker ? { startMs: markerAt, endMs: markerAt } : spans[index];
    const bar: TimelineBar = {
      index,
      step: s.step,
      status: s.status,
      startMs: span.startMs,
      endMs: span.endMs,
      leftPct: round2((span.startMs / axisMs) * 100),
      widthPct: round2(((span.endMs - span.startMs) / axisMs) * 100),
      tone: toneOf(s.status),
      answering: prefix !== undefined && s.step.startsWith(prefix),
      marker,
      groupParent: groups.has(s.step),
    };
    const group = s.parallelGroup ?? (bar.groupParent ? s.step : undefined);
    if (!group) {
      rows.push({ key: `${index}-${s.step}`, bars: [bar] });
      return;
    }
    let row = groupRows.get(group);
    if (!row) {
      row = { key: `${index}-${group}`, parallelGroup: group, bars: [] };
      groupRows.set(group, row);
      rows.push(row);
    }
    // The group's own span first, then its members in the order recorded.
    if (bar.groupParent) row.bars.unshift(bar);
    else row.bars.push(bar);
  });

  return { rows, axisMs, timing };
}

/** `1,840 ms` below ten seconds, `41.2 s` from there on. */
export function formatMs(ms: number, locale?: string): string {
  if (ms < 10000)
    return `${new Intl.NumberFormat(locale).format(Math.round(ms))} ms`;
  return `${new Intl.NumberFormat(locale, {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  }).format(ms / 1000)} s`;
}
