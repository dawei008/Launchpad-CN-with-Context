// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import {
  QUERY_TRACE_ANSWERED_BY,
  QUERY_TRACE_ENTRIES,
  QUERY_TRACE_STATUSES,
} from "@app-types";
import { formatAppMessage, type AppMessage } from "../i18n/appMessages";
import type { AppTranslate } from "../i18n/LocaleProvider";
import {
  answeredByColor,
  answeredByLabel,
  callerRefItems,
  describeQueryTraceError,
  entryLabel,
  modeLabel,
  queryStatusLabel,
  queryStatusType,
  withheldLabel,
} from "./query-trace-labels";
import { QUERY_HISTORY_PATH, queryTraceDetailPath } from "./query-trace-paths";
import { DEFAULT_TIME_RANGE, resolveTimeRange } from "./query-trace-range";

const en: AppTranslate = (m: AppMessage, v) => formatAppMessage("en", m, v);
const zh: AppTranslate = (m: AppMessage, v) => formatAppMessage("zh-CN", m, v);

describe("query history paths", () => {
  it("names a list row by its ts in a query parameter, and works without one", () => {
    expect(
      queryTraceDetailPath("ns-1", "req-1", "2026-11-30T09:02:11.418Z"),
    ).toBe("/query-history/ns-1/req-1?ts=2026-11-30T09%3A02%3A11.418Z");
    expect(queryTraceDetailPath("ns-1", "req-1")).toBe(
      "/query-history/ns-1/req-1",
    );
  });

  it("encodes both ids as path segments", () => {
    expect(QUERY_HISTORY_PATH).toBe("/query-history");
    expect(queryTraceDetailPath("ns-1", "req:1/2")).toBe(
      "/query-history/ns-1/req%3A1%2F2",
    );
  });
});

describe("resolveTimeRange", () => {
  const now = new Date("2026-11-30T12:00:00.000Z");

  it("resolves the default to the last 24 hours ending now", () => {
    expect(resolveTimeRange(DEFAULT_TIME_RANGE, now)).toEqual({
      from: "2026-11-29T12:00:00.000Z",
      to: "2026-11-30T12:00:00.000Z",
    });
  });

  it.each([
    [15, "minute", "2026-11-30T11:45:00.000Z"],
    [1, "hour", "2026-11-30T11:00:00.000Z"],
    [7, "day", "2026-11-23T12:00:00.000Z"],
    [2, "week", "2026-11-16T12:00:00.000Z"],
  ] as const)("resolves the last %i %s", (amount, unit, from) => {
    expect(resolveTimeRange({ type: "relative", amount, unit }, now)).toEqual({
      from,
      to: "2026-11-30T12:00:00.000Z",
    });
  });

  it("converts an absolute range with a zone offset to UTC instants", () => {
    expect(
      resolveTimeRange(
        {
          type: "absolute",
          startDate: "2026-11-30T00:00:00+08:00",
          endDate: "2026-11-30T23:59:59+08:00",
        },
        now,
      ),
    ).toEqual({
      from: "2026-11-29T16:00:00.000Z",
      to: "2026-11-30T15:59:59.000Z",
    });
  });

  it.each([
    ["nothing", null],
    [
      "a unit the page does not offer",
      { type: "relative", amount: 1, unit: "month" },
    ],
    ["a zero amount", { type: "relative", amount: 0, unit: "day" }],
    [
      "an unparsable date",
      { type: "absolute", startDate: "soon", endDate: "2026-11-30T00:00:00Z" },
    ],
    [
      "a start after the end",
      {
        type: "absolute",
        startDate: "2026-11-30T10:00:00Z",
        endDate: "2026-11-30T09:00:00Z",
      },
    ],
  ])("has no range for %s", (_name, value) => {
    expect(
      resolveTimeRange(value as Parameters<typeof resolveTimeRange>[0], now),
    ).toBeUndefined();
  });
});

describe("enumeration labels", () => {
  it("has a human label for every entry of the contract", () => {
    expect(QUERY_TRACE_ENTRIES.map((e) => entryLabel(e, en))).toEqual([
      "Playground",
      "MCP",
      "MCP (an Agent, as the asker)",
      "REST API",
    ]);
  });

  it("has a human label for every answering tier of the contract", () => {
    expect(QUERY_TRACE_ANSWERED_BY.map((a) => answeredByLabel(a, en))).toEqual([
      "Tier 1 — Metric Match",
      "Tier 2 — NL→SQL",
      "Tier 2 — VKG (Ontop)",
      "Tier 2 — NL→SPARQL (graph)",
      "Tier 3 — Knowledge Retrieval",
      "Deep Reasoning",
      "No answer",
    ]);
  });

  it("has a human label and an indicator for every status of the contract", () => {
    expect(
      QUERY_TRACE_STATUSES.map((s) => [
        queryStatusLabel(s, en),
        queryStatusType(s),
      ]),
    ).toEqual([
      ["Answered", "success"],
      ["No result", "stopped"],
      ["Denied", "error"],
      ["Timed out", "warning"],
      ["Error", "error"],
      ["Cancelled", "stopped"],
    ]);
  });

  it("names the two modes as the Playground does", () => {
    expect(modeLabel("standard", en)).toBe("Standard");
    expect(modeLabel("deep-reasoning", en)).toBe("Deep Reasoning");
    expect(modeLabel("deep-reasoning", zh)).toBe("深度推理");
  });

  it("follows the UI language", () => {
    expect(entryLabel("mcp-service", zh)).toBe("MCP（Agent 代提问人）");
    expect(queryStatusLabel("timeout", zh)).toBe("超时");
    expect(answeredByLabel("none", zh)).toBe("无回答");
    expect(withheldLabel("steps.detail", zh)).toBe("步骤详情");
  });

  it("shows a value it does not know raw", () => {
    expect(entryLabel("batch", en)).toBe("batch");
    expect(answeredByLabel("tier4", en)).toBe("tier4");
    expect(queryStatusLabel("paused", en)).toBe("paused");
    expect(queryStatusType("paused")).toBe("info");
    expect(modeLabel("turbo", en)).toBe("turbo");
    expect(withheldLabel("rows", en)).toBe("rows");
    // Names inherited from Object.prototype are not labels.
    expect(entryLabel("constructor", en)).toBe("constructor");
  });

  it("colours the answering tier as the Trace detail page does", () => {
    expect(answeredByColor("tier1")).toBe("green");
    expect(answeredByColor("tier2-vkg")).toBe("blue");
    expect(answeredByColor("tier3")).toBe("grey");
    expect(answeredByColor("deep-reasoning")).toBe("severity-low");
  });
});

describe("callerRefItems", () => {
  it("shows the calling agent, its conversation and the turn, saying they are the caller's word", () => {
    expect(
      callerRefItems(
        { agentId: "hub", sessionId: "ses_88a0", turn: "t-5c1e" },
        en,
      ),
    ).toEqual([
      { label: "Calling agent (self-reported)", value: "hub" },
      { label: "Caller's conversation", value: "ses_88a0" },
      { label: "Caller's turn", value: "t-5c1e" },
    ]);
    expect(
      callerRefItems(
        { agentId: "hub", sessionId: "ses_88a0", turn: "t-5c1e" },
        zh,
      ).map((item) => item.label),
    ).toEqual(["调用方 Agent（调用方自报）", "调用方的对话", "调用方的轮次"]);
  });

  it("shows a numbered turn as its number, the first turn included", () => {
    expect(callerRefItems({ turn: 3 }, en)).toEqual([
      { label: "Caller's turn", value: "3" },
    ]);
    expect(callerRefItems({ turn: 0 }, en)).toEqual([
      { label: "Caller's turn", value: "0" },
    ]);
  });

  it("shows only what the record has, and nothing for a record without a reference", () => {
    expect(callerRefItems({ agentId: "hr-assistant" }, en)).toEqual([
      { label: "Calling agent (self-reported)", value: "hr-assistant" },
    ]);
    expect(
      callerRefItems({ agentId: "", sessionId: "", turn: "" }, en),
    ).toEqual([]);
    expect(callerRefItems({}, en)).toEqual([]);
    expect(callerRefItems(undefined, en)).toEqual([]);
  });
});

describe("describeQueryTraceError", () => {
  it("has its own text for a request that names no field", () => {
    expect(describeQueryTraceError({ kind: "validation" }, en)).toBe(
      "The request was not accepted.",
    );
  });

  it("says when the deployment has no query endpoint", () => {
    expect(describeQueryTraceError({ kind: "not-configured" }, en)).toBe(
      "Query endpoint not configured.",
    );
  });

  it("is translated", () => {
    expect(describeQueryTraceError({ kind: "disabled" }, zh)).toBe(
      "此部署已关闭查询历史。",
    );
  });
});
