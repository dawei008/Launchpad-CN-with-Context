// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The example responses of docs/cn/interfaces/query-trace-history.md, copied
 * verbatim (generated from the JSON blocks of the contract;
 * all data in them is synthetic). Test fixtures only.
 */

interface WireResponse {
  [key: string]: unknown;
}

/** §4.2: one page of `listQueryTraces`. */
export const LIST_RESPONSE: WireResponse = {
  items: [
    {
      requestId: "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
      namespaceId: "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
      ts: "2026-11-30T09:02:11.418Z",
      entry: "mcp-service",
      principal: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
      principalLabel: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
      mode: "standard",
      answeredBy: "tier2-sql",
      status: "ok",
      totalMs: 3412,
      stepCount: 7,
      truncated: false,
      question: "上个月各地区的退货率是多少？",
    },
  ],
  nextToken:
    "eyJkIjoiMjAyNjExMzAiLCJzIjoiMjAyNi0xMS0zMFQwOTowMjoxMS40MThaIzBiNmY2YzFlIn0",
  scope: "namespace",
  scanned: 412,
  retentionDays: 30,
  requestId: "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c33",
  statusCode: 200,
};

/** §10.1: standard query answered by Tier 2 (SQL), viewer is the namespace owner. */
export const TIER2_SQL_RESPONSE: WireResponse = {
  trace: {
    requestId: "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
    namespaceId: "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    ts: "2026-11-30T09:02:11.418Z",
    entry: "mcp-service",
    principal: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    principalLabel: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    mode: "standard",
    answeredBy: "tier2-sql",
    status: "ok",
    totalMs: 3412,
    stepCount: 7,
    truncated: false,
    question: "上个月各地区的退货率是多少？",
    answerPreview: "华东 4.2%，华北 3.9%，华南 3.1%，西部 2.8%。",
    sql: "SELECT r.region_name, SUM(o.returned_qty) * 1.0 / SUM(o.shipped_qty) AS return_rate FROM retail_demo.orders o JOIN retail_demo.regions r ON o.region_id = r.region_id WHERE o.order_month = DATE '2026-10-01' GROUP BY r.region_name",
    steps: [
      {
        step: "query.embed",
        status: "success",
        durationMs: 180,
        atMs: 182,
        toolUsed: "bedrock",
        detail: {
          dimensions: 1024,
        },
      },
      {
        step: "t1.metric_match",
        status: "miss",
        durationMs: 95,
        atMs: 279,
      },
      {
        step: "t2.sql.generate",
        status: "success",
        durationMs: 1240,
        atMs: 1521,
        toolUsed: "bedrock",
        detail: {
          confidence: 0.86,
          tables: ["orders", "regions"],
          shot: 1,
        },
      },
      {
        step: "t2.sql.authorize",
        status: "allow",
        durationMs: 12,
        atMs: 1534,
        toolUsed: "cedar",
        detail: {
          principal: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
          decision: "allow",
        },
      },
      {
        step: "t2.sql.firewall",
        status: "success",
        durationMs: 8,
        atMs: 1543,
        toolUsed: "sql-firewall",
      },
      {
        step: "t2.sql.execute",
        status: "success",
        durationMs: 1840,
        atMs: 3391,
        toolUsed: "sql-engine",
        detail: {
          rowCount: 4,
          tables: ["orders", "regions"],
          truncated: false,
          shot: 1,
          engine: "athena",
          deterministicEmpty: false,
          userValueFilter: false,
        },
      },
      {
        step: "response.assemble",
        status: "success",
        durationMs: 0,
        atMs: 3410,
      },
    ],
    expiresAt: "2026-12-30T09:02:11.000Z",
    schemaVersion: 1,
  },
  withheld: [],
  requestId: "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c34",
  statusCode: 200,
};

/** §10.2: Deep Reasoning query with a failed step, viewer is a platform admin. */
export const DEEP_REASONING_RESPONSE: WireResponse = {
  trace: {
    requestId: "7c1d2e3f-4a5b-4c6d-8e7f-90a1b2c3d4e5",
    namespaceId: "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    ts: "2026-11-30T09:01:02.007Z",
    sessionId: "01JDXK4T6Q8Z3M5N7P9R2S4V6W",
    entry: "playground",
    principal: "3a2b1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d",
    principalLabel: "analyst@example.com",
    mode: "deep-reasoning",
    answeredBy: "deep-reasoning",
    status: "ok",
    partial: true,
    totalMs: 31240,
    stepCount: 12,
    truncated: false,
    question: "配送延迟的主要原因是什么？和上个月相比有什么变化？",
    answerPreview:
      "10 月延迟配送率为 5%（40 单中有 2 单），主要原因是华东枢纽 10 月 12 日的分拣设备故障。与 9 月相比的变化未能确认：销售数据查询超时。",
    steps: [
      {
        step: "agentic_session_start",
        status: "success",
        durationMs: 0,
        atMs: 3,
        detail: "配送延迟的主要原因是什么？和上个月相比有什么变化？",
      },
      {
        step: "decompose",
        status: "success",
        durationMs: 2110,
        atMs: 2114,
        toolUsed: "bedrock",
        detail: {
          subQuestions: 2,
        },
      },
      {
        step: "find_documents_preload",
        status: "success",
        durationMs: 2980,
        atMs: 2981,
        detail:
          "find_documents: 2 document(s) — 1. 5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c/raw/1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d/03-east-hub-incident.md [terms: late delivery; 3 mention(s)]",
      },
      {
        step: "subquestion_start",
        status: "success",
        durationMs: 2985,
        atMs: 2985,
        detail: "配送延迟的主要原因是什么？",
      },
      {
        step: "next_step_select",
        status: "success",
        durationMs: 5120,
        atMs: 5121,
        toolUsed: "bedrock",
        detail: "read_document: the incident report names the cause",
      },
      {
        step: "read_document",
        status: "success",
        durationMs: 6240,
        atMs: 6242,
        detail:
          "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c/raw/1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d/03-east-hub-incident.md characters 0-1720",
      },
      {
        step: "subquestion_stop",
        status: "success",
        durationMs: 8010,
        atMs: 8011,
        detail: "sufficient",
      },
      {
        step: "subquestion_start",
        status: "success",
        durationMs: 8015,
        atMs: 8015,
        detail: "和上个月相比有什么变化？",
      },
      {
        step: "next_step_select",
        status: "success",
        durationMs: 9870,
        atMs: 9871,
        toolUsed: "bedrock",
        detail: "nl_to_sql: compare the two months",
      },
      {
        step: "nl_to_sql",
        status: "error",
        durationMs: 29950,
        atMs: 29951,
        detail: "nl_to_sql timeout",
      },
      {
        step: "agentic_retrieval_stop",
        status: "success",
        durationMs: 30004,
        atMs: 30005,
        detail: "time_budget_expired",
      },
      {
        step: "llm_synthesize",
        status: "success",
        durationMs: 1190,
        atMs: 31236,
        toolUsed: "bedrock",
      },
    ],
    expiresAt: "2026-12-30T09:01:02.000Z",
    schemaVersion: 1,
  },
  withheld: [],
  requestId: "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c35",
  statusCode: 200,
};

/** §10.3: a query that timed out. */
export const TIMEOUT_RESPONSE: WireResponse = {
  trace: {
    requestId: "2f4e6a8c-1b3d-4f5a-9c7e-0d2b4f6a8c1e",
    namespaceId: "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    ts: "2026-11-30T08:51:40.250Z",
    entry: "mcp-service",
    principal: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    principalLabel: "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    mode: "standard",
    answeredBy: "none",
    status: "timeout",
    errorType: "TimeoutError",
    totalMs: 120004,
    stepCount: 3,
    truncated: false,
    question: "仓库 B 的库存周转",
    steps: [
      {
        step: "query.embed",
        status: "success",
        durationMs: 175,
        atMs: 177,
        toolUsed: "bedrock",
        detail: {
          dimensions: 1024,
        },
      },
      {
        step: "t1.metric_match",
        status: "miss",
        durationMs: 88,
        atMs: 266,
      },
      {
        step: "query.aborted",
        status: "timeout",
        durationMs: 0,
        atMs: 120004,
      },
    ],
    expiresAt: "2026-12-30T08:51:40.000Z",
    schemaVersion: 1,
  },
  withheld: [],
  requestId: "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c36",
  statusCode: 200,
};
