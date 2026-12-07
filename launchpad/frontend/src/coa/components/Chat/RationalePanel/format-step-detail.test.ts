// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { formatStepDetail, STEPS_WITH_FALLBACK } from "./format-step-detail";
import { STEP_DISPLAY_NAMES, STEP_LABELS } from "../step-labels";
import { formatAppMessage } from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";

const jaTranslate: AppTranslate = (message, values) =>
  formatAppMessage("zh-CN", message, values);

describe("formatStepDetail", () => {
  it("formats application-owned trace details in Chinese", () => {
    expect(
      formatStepDetail(
        "t1.metric_match",
        {
          metricName: "total_revenue",
          matchSource: "exact",
          confidence: 0.95,
        },
        jaTranslate,
      ),
    ).toBe("已解析为 total_revenue（精确，置信度 0.95）。");
    expect(
      formatStepDetail("t2.vkg.firewall", { denied: false }, jaTranslate),
    ).toBe("SQL 防火墙检查通过 — 查询是安全的只读 SELECT。");
  });

  describe("returns fallback for missing/empty detail", () => {
    it("returns fallback when detail is undefined", () => {
      expect(formatStepDetail("t1.metric_match", undefined)).toBe(
        "Checked metric catalog.",
      );
    });

    it("returns fallback when detail is null", () => {
      expect(formatStepDetail("t1.metric_match", null)).toBe(
        "Checked metric catalog.",
      );
    });

    it("returns fallback when detail is empty object", () => {
      expect(formatStepDetail("t1.metric_match", {})).toBe(
        "Checked metric catalog.",
      );
    });

    it("returns empty string for unknown step with no detail", () => {
      expect(formatStepDetail("unknown_step", undefined)).toBe("");
    });
  });

  describe("t1.metric_match formatter", () => {
    it("formats success with metricName, matchSource, confidence", () => {
      const result = formatStepDetail("t1.metric_match", {
        metricName: "loss_ratio",
        matchSource: "fuzzy",
        confidence: 0.92,
      });
      expect(result).toBe("Resolved to loss_ratio (fuzzy, confidence 0.92).");
    });

    it("uses defaults for matchSource and confidence", () => {
      const result = formatStepDetail("t1.metric_match", {
        metricName: "claim_count",
      });
      expect(result).toBe("Resolved to claim_count (exact, confidence 1).");
    });

    it("formats miss without echoing the query", () => {
      const result = formatStepDetail("t1.metric_match", {
        query: "total revenue",
      });
      expect(result).toBe("No matching metric; routing to structured query.");
    });

    it("treats the {query_length} miss detail as a miss", () => {
      const result = formatStepDetail("t1.metric_match", { query_length: 53 });
      expect(result).toBe("No matching metric; routing to structured query.");
    });

    it("names the qualifier Tier 1 could not apply", () => {
      const result = formatStepDetail("t1.metric_match", {
        metricName: "total_revenue",
        matchSource: "name",
        unhandledQualifier: "gold loyalty tier",
      });
      expect(result).toBe(
        'Matched total_revenue but "gold loyalty tier" can\'t be applied to it; routing to structured query.',
      );
    });

    it("prefers the bypass wording over the resolved wording", () => {
      // A bypass detail carries metricName too (the metric that matched), but it
      // is NOT a resolution — the confidence branch must not win.
      const result = formatStepDetail("t1.metric_match", {
        metricName: "total_revenue",
        unhandledQualifier: "last quarter",
      });
      expect(result).not.toContain("Resolved to");
      expect(result).toContain("last quarter");
    });

    it("falls back to a generic subject when the bypass omits metricName", () => {
      const result = formatStepDetail("t1.metric_match", {
        unhandledQualifier: "north region",
      });
      expect(result).toBe(
        'Matched a metric but "north region" can\'t be applied to it; routing to structured query.',
      );
    });

    // The backend records match_count > 1 as a bare string ("3 metrics").
    it("explains the multi-metric bypass instead of showing the raw count", () => {
      const result = formatStepDetail("t1.metric_match", "3 metrics");
      expect(result).toBe(
        "Question matched 3 metrics, so it is ambiguous for the single-metric path; routing to structured query.",
      );
    });

    it("pluralizes the count rather than interpolating it bare", () => {
      expect(formatStepDetail("t1.metric_match", "1 metric")).toBe(
        "Question matched 1 metric, so it is ambiguous for the single-metric path; routing to structured query.",
      );
      expect(formatStepDetail("t1.metric_match", "1 metrics")).toContain(
        "matched 1 metric,",
      );
    });

    it("leaves an unrelated string detail alone", () => {
      // Guard the regex: only "<n> metric(s)" is the bypass shape.
      expect(formatStepDetail("t1.metric_match", "3 metrics matched foo")).toBe(
        "3 metrics matched foo",
      );
    });
  });

  describe("t2.sql.generate error humanization", () => {
    // The backend records this step's FAILURE detail as a bare string
    // (nl_to_sql/strategy.py records detail=err), not an object — so these
    // string cases are the ones that actually reach the UI in production.
    it("humanizes the retrieve_failed proxy error string as a fallthrough", () => {
      const result = formatStepDetail(
        "t2.sql.generate",
        "retrieve_failed: Vector search proxy returned an error",
      );
      expect(result).toBe(
        "NL→SQL skipped (the search backend was unavailable); falling back to VKG.",
      );
    });

    it("humanizes the empty_sql error string via the code label", () => {
      const result = formatStepDetail("t2.sql.generate", "empty_sql");
      expect(result).toBe(
        "NL→SQL skipped (the model returned no SQL); falling back to VKG.",
      );
    });

    it("humanizes an unmapped snake_case error string", () => {
      const result = formatStepDetail("t2.sql.generate", "generate_failed");
      expect(result).toBe(
        "NL→SQL skipped (generate failed); falling back to VKG.",
      );
    });

    it("also humanizes the object error shape (defensive)", () => {
      const result = formatStepDetail("t2.sql.generate", {
        error: "retrieve_failed: Vector search proxy returned an error",
      });
      expect(result).toBe(
        "NL→SQL skipped (the search backend was unavailable); falling back to VKG.",
      );
    });

    it("formats the success object shape (not the skipped copy)", () => {
      const result = formatStepDetail("t2.sql.generate", {
        confidence: 0.9,
        tables: ["claim", "policy"],
      });
      expect(result).not.toContain("skipped");
      expect(result).toContain("0.9");
    });
  });

  describe("the two steps of a follow-up", () => {
    it("says how many earlier turns went along, never what they said", () => {
      expect(formatStepDetail("session.context", { turns: 2 })).toBe(
        "2 earlier turns of this conversation were read.",
      );
      expect(formatStepDetail("session.context", { turns: 1 })).toBe(
        "1 earlier turn of this conversation was read.",
      );
      expect(formatStepDetail("session.context", { turns: 2 }, jaTranslate)).toBe(
        "已读取本次对话的前 2 轮。",
      );
      // nothing to say for no turns, or a detail without the count
      expect(formatStepDetail("session.context", { turns: 0 })).toBe("");
      expect(formatStepDetail("session.context", { withheld: 1 })).toBe("");
      expect(formatStepDetail("session.context", undefined)).toBe("");
    });

    it("quotes the restated question, and says so when the follow-up was not restated", () => {
      const detail = {
        rewritten: true,
        original: "那华东区呢？",
        question: "2026 年 11 月华东区的销售额是多少？",
      };
      expect(formatStepDetail("query.rewrite", detail)).toBe(
        "Restated as: 2026 年 11 月华东区的销售额是多少？",
      );
      expect(formatStepDetail("query.rewrite", detail, jaTranslate)).toBe(
        "改写为：2026 年 11 月华东区的销售额是多少？",
      );
      // degraded or skipped: in words, not as the reason's key
      for (const reason of ["timeout", "unavailable", "invalid", "no_time", "long_question"]) {
        expect(formatStepDetail("query.rewrite", { rewritten: false, reason }, jaTranslate)).toBe(
          "未改写，按原问题作答。",
        );
      }
      // a role that may not read the step's detail gets none: nothing is made up
      expect(formatStepDetail("query.rewrite", undefined)).toBe("");
      expect(formatStepDetail("query.rewrite", { rewritten: true })).toBe("");
    });
  });

  describe("query.embed formatter", () => {
    it("formats success with dimensions", () => {
      const result = formatStepDetail("query.embed", { dimensions: 1536 });
      expect(result).toBe("Embedded query (1536 dimensions).");
    });

    it("formats error with message", () => {
      const result = formatStepDetail("query.embed", {
        error: "ModelTimeout",
        message: "Embedding model timed out",
      });
      expect(result).toBe("Embedding failed: Embedding model timed out");
    });

    it("formats error without message (uses error string)", () => {
      const result = formatStepDetail("query.embed", {
        error: "ServiceUnavailable",
      });
      expect(result).toBe("Embedding failed: ServiceUnavailable");
    });
  });

  describe("t2.sql.vote formatter", () => {
    it("reports how many candidates agreed", () => {
      expect(formatStepDetail("t2.sql.vote", { k: 3, votes: 2 })).toBe(
        "2 of 3 SQL candidates agreed on the result.",
      );
    });

    it("explains a deadline skip", () => {
      expect(
        formatStepDetail("t2.sql.vote", { k: 3, skippedReason: "deadline" }),
      ).toBe("Vote skipped: not enough time left before the deadline.");
    });

    it("translates the agreement summary", () => {
      expect(
        formatStepDetail("t2.sql.vote", { k: 3, votes: 3 }, jaTranslate),
      ).toBe("3 个 SQL 候选中有 3 个结果一致。");
    });
  });

  describe("t1.execute formatter", () => {
    it("formats with rowCount and table", () => {
      const result = formatStepDetail("t1.execute", {
        rowCount: 42,
        table: "claims",
      });
      expect(result).toBe("42 row(s) returned from claims.");
    });

    it("appends truncated indicator", () => {
      const result = formatStepDetail("t1.execute", {
        rowCount: 1000,
        table: "policies",
        truncated: true,
      });
      expect(result).toBe("1000 row(s) returned from policies. (truncated)");
    });

    it("uses defaults for missing fields", () => {
      const result = formatStepDetail("t1.execute", { truncated: false });
      expect(result).toBe("0 row(s) returned.");
    });

    it("reads an object without a field as no detail", () => {
      expect(formatStepDetail("t1.execute", {}, undefined, "success")).toBe(
        "Query executed.",
      );
      expect(formatStepDetail("t1.execute", {}, undefined, "error")).toBe(
        "Query execution failed.",
      );
    });

    // A statement the engine refused returned nothing because it never ran.
    // "0 row(s) returned" next to the status "Error" would read as an empty
    // result marked wrong.
    it("says a statement the engine refused could not be run, not that it returned 0 rows", () => {
      for (const step of ["t1.execute", "t2.sql.execute", "t2.vkg.execute"]) {
        const result = formatStepDetail(step, {
          error: "AthenaQueryError",
          shot: 1,
          candidate: 0,
        });
        expect(result).toBe("The statement could not be run by the engine.");
        expect(result).not.toMatch(/row\(s\) returned/);
      }
    });

    it("names the reason it knows", () => {
      expect(
        formatStepDetail("t2.sql.execute", { error: "TimeoutError", shot: 1 }),
      ).toBe("The statement could not be run: the request timed out.");
    });

    it("says so in Chinese", () => {
      expect(
        formatStepDetail(
          "t2.sql.execute",
          { error: "AthenaQueryError", shot: 2 },
          jaTranslate,
        ),
      ).toBe("执行引擎没能运行这条语句。");
    });

    it("still reports a real empty result as 0 rows", () => {
      expect(
        formatStepDetail("t2.sql.execute", { rowCount: 0, tables: ["orders"] }),
      ).toBe("0 row(s) returned from orders.");
    });
  });

  describe("t2.strategy_selected formatter", () => {
    it("renders the chosen strategy with a friendly name", () => {
      expect(
        formatStepDetail("t2.strategy_selected", { strategy: "ontop" }),
      ).toBe("Chose VKG (Ontop).");
      expect(
        formatStepDetail("t2.strategy_selected", { strategy: "nl_to_sql" }),
      ).toBe("Chose NL→SQL.");
    });

    it("falls back gracefully for an unknown/absent strategy", () => {
      expect(
        formatStepDetail("t2.strategy_selected", {}, undefined, "success"),
      ).toBe("Strategy selected.");
      expect(formatStepDetail("t2.strategy_selected", { strategy: "" })).toBe(
        "Strategy selected.",
      );
    });
  });

  describe("table-list capping and error suppression", () => {
    it("caps a long table list to 5 with +N more", () => {
      const result = formatStepDetail("t2.sql.generate", {
        confidence: 0.2,
        tables: ["a", "b", "c", "d", "e", "f", "g"],
      });
      expect(result).toBe(
        "SQL generated (confidence 0.2, tables: a, b, c, d, e, +2 more).",
      );
    });

    it("shows full list when 5 or fewer", () => {
      const result = formatStepDetail("t2.sql.generate", {
        confidence: 0.5,
        tables: ["a", "b", "c"],
      });
      expect(result).toBe("SQL generated (confidence 0.5, tables: a, b, c).");
    });

    it("suppresses a raw exception class name on vkg compile failure", () => {
      const result = formatStepDetail("t2.vkg.compile", {
        error: "VKGTranslationError",
      });
      expect(result).toBe("Ontop could not translate SPARQL to SQL.");
    });

    it("keeps a meaningful error code on vkg compile failure", () => {
      const result = formatStepDetail("t2.vkg.compile", {
        error: "vkg_translation_error",
      });
      expect(result).toBe(
        "Ontop could not translate SPARQL to SQL: Ontop could not translate the SPARQL to SQL.",
      );
    });
  });

  describe("t1.authorize formatter", () => {
    it("formats allow decision", () => {
      const result = formatStepDetail("t1.authorize", {
        principal: "user::alice",
        decision: "allow",
      });
      expect(result).toBe(
        "Access authorized for user::alice (no row/column restrictions).",
      );
    });

    it("formats deny decision", () => {
      const result = formatStepDetail("t1.authorize", {
        principal: "user::bob",
        decision: "deny",
      });
      expect(result).toBe("Access denied for principal user::bob.");
    });

    it("names a person without an e-mail address by login name", () => {
      expect(
        formatStepDetail("t1.authorize", {
          principal: "zhang-san@platform.invalid",
          decision: "allow",
        }),
      ).toBe("Access authorized for zhang-san (no row/column restrictions).");
      expect(
        formatStepDetail("t1.authorize", {
          principal: "zhang-san@platform.invalid",
          decision: "deny",
        }),
      ).toBe("Access denied for principal zhang-san.");
    });

    it("uses unknown for missing principal", () => {
      const result = formatStepDetail("t1.authorize", {
        decision: "allow",
      });
      expect(result).toBe(
        "Access authorized for unknown (no row/column restrictions).",
      );
    });
  });

  describe("firewall formatter", () => {
    it("formats the VKG pass path ({denied:false}) as passed", () => {
      const result = formatStepDetail("t2.vkg.firewall", { denied: false });
      expect(result).toBe(
        "SQL firewall passed — query is a safe read-only SELECT.",
      );
    });

    it("formats the authorized path as passed", () => {
      const result = formatStepDetail("t2.sql.firewall", {
        decision: "authorized",
      });
      expect(result).toBe(
        "SQL firewall passed — query is a safe read-only SELECT.",
      );
    });

    it("formats a block ({denied:true})", () => {
      const result = formatStepDetail("t2.vkg.firewall", { denied: true });
      expect(result).toBe("SQL firewall blocked the query.");
    });

    it("humanizes an error detail (UnsafeSQLError) instead of showing the raw name", () => {
      const result = formatStepDetail("t2.vkg.firewall", {
        error: "UnsafeSQLError",
      });
      expect(result).toBe(
        "SQL firewall blocked the query — the generated SQL was not a safe read-only SELECT.",
      );
    });

    it("falls back to passed when a step that passed has no detail", () => {
      const result = formatStepDetail(
        "t2.vkg.firewall",
        undefined,
        undefined,
        "success",
      );
      expect(result).toBe("SQL firewall passed.");
    });
  });

  describe("lexical_baseline_retrieve formatter", () => {
    it("parses the backend success string into a clean sentence", () => {
      const result = formatStepDetail(
        "lexical_baseline_retrieve",
        "strategy=chunk_based_semantic; 5 nodes retrieved",
      );
      expect(result).toBe("Retrieved 5 document chunk(s).");
    });

    it("parses a graph error string as a retrieval failure", () => {
      const result = formatStepDetail(
        "lexical_baseline_retrieve",
        "strategy=chunk_based_semantic; GraphQueryError",
      );
      expect(result).toBe(
        "No documents retrieved — the graph store did not respond in time.",
      );
    });

    it("parses a timeout string as a retrieval failure", () => {
      const result = formatStepDetail(
        "lexical_baseline_retrieve",
        "strategy=chunk_based_semantic; TimeoutError after 15.0s",
      );
      expect(result).toBe(
        "No documents retrieved — the graph store timed out.",
      );
    });

    it("formats a structured detail object", () => {
      const result = formatStepDetail("lexical_baseline_retrieve", {
        nodes: 5,
        strategy: "chunk_based_semantic",
      });
      expect(result).toBe(
        "Retrieved 5 document chunk(s) via chunk_based_semantic.",
      );
    });

    it("falls back when no detail", () => {
      const result = formatStepDetail(
        "lexical_baseline_retrieve",
        undefined,
        undefined,
        "success",
      );
      expect(result).toBe("Document chunks retrieved.");
    });
  });

  describe("t2.vkg.translate formatter", () => {
    it("formats with dialect and tables array", () => {
      const result = formatStepDetail("t2.vkg.translate", {
        dialect: "Athena",
        tables: ["claims", "policies"],
      });
      expect(result).toBe("Dialect=Athena. Tables: claims, policies.");
    });

    it("formats with dialect only", () => {
      const result = formatStepDetail("t2.vkg.translate", {
        dialect: "Presto",
      });
      expect(result).toBe("Dialect=Presto.");
    });

    it("formats with tables string (non-array)", () => {
      const result = formatStepDetail("t2.vkg.translate", { tables: "claims" });
      expect(result).toBe("Tables: claims.");
    });
  });

  describe("legacy string details", () => {
    it("passes through clean strings", () => {
      expect(
        formatStepDetail("t1.metric_match", "Query matched successfully"),
      ).toBe("Query matched successfully");
    });

    it("converts snake_case strings to Title Case", () => {
      expect(formatStepDetail("t1.metric_match", "query_executed_ok")).toBe(
        "Query Executed Ok",
      );
    });
  });

  describe("noise filtering", () => {
    it('filters "ok"', () => {
      expect(formatStepDetail("t1.metric_match", "ok")).toBe(
        "Checked metric catalog.",
      );
    });

    it('filters "empty"', () => {
      expect(
        formatStepDetail("query.embed", "empty", undefined, "success"),
      ).toBe("Query embedded.");
    });

    it('filters "{}"', () => {
      expect(formatStepDetail("t1.execute", "{}", undefined, "success")).toBe(
        "Query executed.",
      );
    });

    it('filters "[]"', () => {
      expect(
        formatStepDetail("t2.vkg.translate", "[]", undefined, "success"),
      ).toBe("SPARQL generated.");
    });

    it("is case-insensitive for noise values", () => {
      expect(formatStepDetail("t1.metric_match", "OK")).toBe(
        "Checked metric catalog.",
      );
    });
  });

  describe("Python-style dicts (single quotes)", () => {
    it("prefers the error field over message in a Python dict", () => {
      const pyDict = "{'error': 'timeout', 'message': 'Connection timed out'}";
      expect(formatStepDetail("t1.execute", pyDict)).toBe("timeout");
    });

    it("extracts message when only message is present", () => {
      const pyDict = "{'message': 'Connection timed out'}";
      expect(formatStepDetail("t1.execute", pyDict)).toBe(
        "Connection timed out",
      );
    });

    it("returns fallback for empty Python dict values", () => {
      const pyDict = "{'items': [], 'rows': []}";
      expect(formatStepDetail("t1.metric_match", pyDict)).toBe(
        "Checked metric catalog.",
      );
    });
  });

  describe("unknown structured objects", () => {
    it("extracts message from unknown step", () => {
      const result = formatStepDetail("unknown_step", {
        message: "Something happened",
      });
      expect(result).toBe("Something happened");
    });

    it("extracts error from unknown step", () => {
      const result = formatStepDetail("unknown_step", {
        error: "Unexpected failure",
      });
      expect(result).toBe("Unexpected failure");
    });

    it("extracts reason from unknown step", () => {
      const result = formatStepDetail("unknown_step", {
        reason: "Rate limited",
      });
      expect(result).toBe("Rate limited");
    });

    it("returns fallback for step with no extractable fields", () => {
      const result = formatStepDetail("t1.metric_match", {
        foo: 123,
        bar: true,
      });
      expect(result).toBe("Checked metric catalog.");
    });
  });

  describe("native SPARQL (t2.sparql.*) steps", () => {
    it("explains a firewall rejection by rule", () => {
      expect(
        formatStepDetail("t2.sparql.firewall", {
          strategy: "nl_to_sparql",
          reason: "sparql_firewall_rejected",
          rule: "F1_read_only",
        }),
      ).toBe("Blocked — only read-only queries are allowed");
    });

    it("reports the row cap of a passed firewall check", () => {
      expect(
        formatStepDetail("t2.sparql.firewall", { form: "SELECT", limit: 100 }),
      ).toBe("Passed; capped at 100 rows.");
    });

    it("reports rows and source of a graph query", () => {
      expect(
        formatStepDetail("t2.sparql.execute", {
          rowCount: 3,
          dataSourceId: "src-g1",
        }),
      ).toBe("Returned 3 row(s) from source src-g1.");
    });

    it("reports rows of a graph query without a source", () => {
      expect(formatStepDetail("t2.sparql.execute", { rowCount: 0 })).toBe(
        "Returned 0 row(s).",
      );
    });

    it("falls back when a graph query reports no row count", () => {
      expect(
        formatStepDetail("t2.sparql.execute", { dataSourceId: "src-g1" }),
      ).toBe("Graph query executed.");
    });

    it("passes a firewall check without a row cap", () => {
      expect(formatStepDetail("t2.sparql.firewall", { form: "SELECT" })).toBe(
        "Passed.",
      );
    });

    it("translates the native SPARQL firewall and execute details", () => {
      expect(
        formatStepDetail(
          "t2.sparql.firewall",
          { form: "SELECT", limit: 100 },
          jaTranslate,
        ),
      ).toBe("已通过；上限为 100 行。");
      expect(
        formatStepDetail(
          "t2.sparql.execute",
          { rowCount: 3, dataSourceId: "src-g1" },
          jaTranslate,
        ),
      ).toBe("从数据源 src-g1 返回 3 行。");
      expect(
        formatStepDetail("t2.sparql.execute", { rowCount: 3 }, jaTranslate),
      ).toBe("返回 3 行。");
    });

    it("humanizes a graph query failure", () => {
      expect(
        formatStepDetail("t2.sparql.execute", {
          reason: "sparql_strategy_exec_failed",
          error: "TimeoutError",
        }),
      ).toBe("Graph query failed — the request timed out");
    });

    it("explains a misconfigured graph namespace", () => {
      expect(
        formatStepDetail("t2.sparql.failed", {
          strategy: "nl_to_sparql",
          reason: "sparql_strategy_misconfigured",
        }),
      ).toBe(
        "Abandoned — no imported ontology links a class to this namespace's graph source.",
      );
    });

    it("names the graph strategy when it is selected", () => {
      expect(
        formatStepDetail("t2.strategy_selected", { strategy: "nl_to_sparql" }),
      ).toBe("Chose NL→SPARQL (graph).");
    });
  });
});

// A reader without the schema rights gets no detail, so the row's sentence
// comes from the step's status as well as its name — a blocked firewall step
// never reads "SQL firewall passed." beside "Error".
describe("a step without a detail reads as its status says", () => {
  const said = (
    step: string,
    status: string | undefined,
    detail?: string | Record<string, unknown> | null,
    translate?: AppTranslate,
  ) => formatStepDetail(step, detail, translate, status);

  /** Every step the page names, and every step with a sentence of its own. */
  const STEPS = [
    ...new Set([
      ...STEPS_WITH_FALLBACK,
      ...Object.keys(STEP_DISPLAY_NAMES),
      ...Object.keys(STEP_LABELS),
    ]),
  ];
  const REFUSING = ["error", "denied", "failed"];
  const NO_DETAIL = [
    undefined,
    null,
    "",
    "ok",
    "empty",
    "none",
    "{}",
    "[]",
    {},
  ];
  // True of the step whatever its status: the step IS the strategy giving up.
  const STATUS_FREE = ["t2.sql.failed", "t2.vkg.failed", "t2.sparql.failed"];

  it("covers the steps of the fallback table", () => {
    expect(STEPS_WITH_FALLBACK.length).toBeGreaterThanOrEqual(34);
    expect(STEPS).toEqual(expect.arrayContaining(["t2.sql.firewall"]));
  });

  it.each(["t1.firewall", "t2.sql.firewall", "t2.vkg.firewall"])(
    "%s stopped a statement: it blocked the query, in both languages",
    (step) => {
      for (const status of ["error", "denied"]) {
        expect(said(step, status)).toBe("SQL firewall blocked the query.");
        expect(said(step, status, undefined, jaTranslate)).toBe(
          "SQL 防火墙拦截了查询。",
        );
      }
      expect(said(step, "success")).toBe("SQL firewall passed.");
      expect(said(step, "success", null, jaTranslate)).toBe(
        "SQL 防火墙检查通过。",
      );
    },
  );

  it("the SPARQL firewall says the same of itself", () => {
    for (const status of ["error", "denied"]) {
      expect(said("t2.sparql.firewall", status)).toBe(
        "SPARQL firewall blocked the query.",
      );
      expect(said("t2.sparql.firewall", status, null, jaTranslate)).toBe(
        "SPARQL 防火墙拦截了查询。",
      );
    }
    expect(said("t2.sparql.firewall", "success")).toBe(
      "SPARQL firewall passed.",
    );
  });

  it.each(STEPS)(
    "%s never reads as passed while its status is an error or a refusal",
    (step) => {
      for (const status of REFUSING) {
        for (const detail of NO_DETAIL) {
          const en = said(step, status, detail);
          const zh = said(step, status, detail, jaTranslate);
          const where = `${step} / ${status} / ${JSON.stringify(detail)}`;
          expect(en, where).not.toMatch(/pass|authorized|succe/i);
          expect(zh, where).not.toMatch(/通过|成功/);
          expect(zh, where).not.toMatch(/pass|authorized|succe/i);
        }
      }
    },
  );

  it.each(STEPS_WITH_FALLBACK.filter((step) => !STATUS_FREE.includes(step)))(
    "%s has other words for a failure than for a success",
    (step) => {
      for (const translate of [undefined, jaTranslate]) {
        const done = said(step, "success", undefined, translate);
        expect(done).not.toBe("");
        for (const status of REFUSING) {
          const failed = said(step, status, undefined, translate);
          expect(failed, `${step} / ${status}`).not.toBe("");
          expect(failed, `${step} / ${status}`).not.toBe(done);
        }
      }
    },
  );

  it.each(STATUS_FREE)("%s says the same whatever its status", (step) => {
    const sentence = said(step, "error");
    expect(sentence).toMatch(/strategy abandoned\.$/);
    for (const status of ["success", "skipped", undefined]) {
      expect(said(step, status)).toBe(sentence);
    }
  });

  it("an authorization that was refused is not 'Authorized.'", () => {
    for (const step of [
      "t1.authorize",
      "t2.sql.authorize",
      "t2.vkg.authorize",
    ]) {
      expect(said(step, "allow")).toBe("Authorized.");
      expect(said(step, "denied")).toBe("Access denied.");
      expect(said(step, "denied", null, jaTranslate)).toBe("访问被拒绝。");
      expect(said(step, "error")).toBe("The access check failed.");
      expect(said(step, "error", null, jaTranslate)).toBe("鉴权检查失败。");
    }
  });

  it("a statement that failed or did not run is not 'Query executed.'", () => {
    for (const step of ["t1.execute", "t2.sql.execute", "t2.vkg.execute"]) {
      expect(said(step, "success")).toBe("Query executed.");
      expect(said(step, "error")).toBe("Query execution failed.");
      expect(said(step, "error", null, jaTranslate)).toBe("查询执行失败。");
      expect(said(step, "skipped")).toBe("");
    }
  });

  it("claims no outcome for a status it does not know, or none at all", () => {
    for (const status of [
      undefined,
      "skipped",
      "not_a_data_query",
      "timeout",
      "?",
    ]) {
      for (const step of [
        "t2.sql.firewall",
        "t2.sparql.firewall",
        "t2.sql.generate",
      ]) {
        expect(said(step, status), `${step} / ${status}`).toBe("");
      }
    }
    // The catalog was checked whether or not a metric matched.
    expect(said("t1.metric_match", "miss")).toBe("Checked metric catalog.");
  });

  it("a detail that says 'passed' does not outvote a refusing status", () => {
    for (const status of REFUSING) {
      expect(said("t2.vkg.firewall", status, { denied: false })).toBe(
        "SQL firewall blocked the query.",
      );
      expect(said("t2.sql.firewall", status, { decision: "authorized" })).toBe(
        "SQL firewall blocked the query.",
      );
      expect(
        said("t2.sparql.firewall", status, { form: "SELECT", limit: 100 }),
      ).toBe("SPARQL firewall blocked the query.");
      expect(
        said("t2.sql.authorize", status, { decision: "allow", principal: "u" }),
      ).not.toMatch(/authorized/i);
    }
    // … and with a passing status the detail is read.
    expect(said("t2.vkg.firewall", "success", { denied: false })).toBe(
      "SQL firewall passed — query is a safe read-only SELECT.",
    );
    expect(
      said("t2.sparql.firewall", "success", { form: "SELECT", limit: 100 }),
    ).toBe("Passed; capped at 100 rows.");
  });
});
