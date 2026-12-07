// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, it, expect } from "vitest";
import {
  mapTraceStatus,
  humanizeStepId,
  STEP_LABELS,
  STEP_DISPLAY_NAMES,
  CEDAR_STEP_IDS,
  FIREWALL_STEP_IDS,
  cedarStatus,
  firewallStatus,
  localizeDisplayStep,
  localizeLiveStep,
  localizeTraceStep,
  firewallLabel,
  isGraphAnswer,
  toolName,
} from "./step-labels";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import { MESSAGES_ZH_CN } from "../../i18n/messages.zh-CN";

describe("mapTraceStatus", () => {
  it("maps success-like statuses to success", () => {
    for (const s of ["success", "completed", "ok", "allow"]) {
      expect(mapTraceStatus(s)).toBe("success");
    }
  });

  it("maps hard-failure statuses to error", () => {
    for (const s of ["error", "denied", "failed"]) {
      expect(mapTraceStatus(s)).toBe("error");
    }
  });

  it("maps degraded-but-continued statuses to warning", () => {
    for (const s of ["retry", "retrying", "timeout", "degraded"]) {
      expect(mapTraceStatus(s)).toBe("warning");
    }
  });

  it("maps routine not-applicable statuses to stopped (muted)", () => {
    for (const s of [
      "skipped",
      "miss",
      "empty",
      "multi_metric_bypass",
      "residual_qualifier_bypass",
      "not_a_data_query",
    ]) {
      expect(mapTraceStatus(s)).toBe("stopped");
    }
  });

  it("does not show a statement that was not a data query as a refusal", () => {
    expect(mapTraceStatus("not_a_data_query")).not.toBe("error");
    expect(mapTraceStatus("denied")).toBe("error");
  });

  it("falls back to info for unknown statuses", () => {
    expect(mapTraceStatus("something_else")).toBe("info");
  });
});

describe("humanizeStepId", () => {
  it("strips tier prefix and title-cases", () => {
    expect(humanizeStepId("t3.vector_search")).toBe("Vector Search");
    expect(humanizeStepId("t2.vkg.compile")).toBe("Vkg Compile");
  });
});

describe("label maps cover the boundary-control step IDs", () => {
  it("every Cedar/Firewall step ID has a display name", () => {
    for (const id of [...CEDAR_STEP_IDS, ...FIREWALL_STEP_IDS]) {
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
  });

  it("live STEP_LABELS and plan STEP_DISPLAY_NAMES share the core tier IDs", () => {
    for (const id of [
      "t1.metric_match",
      "t2.sql.generate",
      "t2.vkg.translate",
      "t3.synthesize",
    ]) {
      expect(STEP_LABELS[id]).toBeTruthy();
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
  });
});

describe("agentic mode trace rendering", () => {
  const AGENTIC_STEP_IDS = [
    "agentic_session_start",
    "decompose",
    "subquestion_start",
    "next_step_select",
    "tools_gated",
    "ontology_resolved",
    "ontology_edge_filter",
    "present_edges_discovered",
    "exploration_branch",
    "no_progress_step",
    "ad_hoc_query",
    "agentic_working_answer",
    "agentic_final_semantic_search",
    "agentic_retrieval_stop",
    "stop_signals",
    "subquestion_stop",
    "sufficiency_confidence_hold",
    "answer_stability",
    "llm_synthesize",
  ];

  it("every agentic step ID has a live label", () => {
    for (const id of AGENTIC_STEP_IDS) {
      expect(STEP_LABELS[id]).toBeTruthy();
    }
  });

  it("labels the stop-signal steps in the live and trace maps", () => {
    const translate: AppTranslate = (message) => message;
    expect(localizeLiveStep(translate, "stop_signals")).toBe(
      "Checking stop signals",
    );
    expect(localizeLiveStep(translate, "sufficiency_confidence_hold")).toBe(
      "Confidence too low, continuing",
    );
    expect(localizeTraceStep(translate, "subquestion_stop")).toBe(
      "Subquestion Stop",
    );
    expect(localizeTraceStep(translate, "answer_stability")).toBe(
      "Answer Stability",
    );
  });

  it("has a Chinese translation for every stop-signal label", () => {
    for (const id of [
      "stop_signals",
      "subquestion_stop",
      "sufficiency_confidence_hold",
      "answer_stability",
    ]) {
      expect(MESSAGES_ZH_CN).toHaveProperty([STEP_LABELS[id]]);
    }
    for (const traceName of [
      "Stop Signals",
      "Subquestion Stop",
      "Sufficiency Confidence Hold",
      "Answer Stability",
    ]) {
      expect(MESSAGES_ZH_CN).toHaveProperty(traceName);
    }
  });

  it('maps "succeeded" to success, not the info default', () => {
    // The controller/retriever record "succeeded" (not "success") on the paths that
    // report a tool actually working; falling through to `default` rendered every
    // successful agentic tool call as a neutral info dot.
    expect(mapTraceStatus("succeeded")).toBe("success");
    expect(mapTraceStatus("success")).toBe("success");
  });

  it("maps agentic per-step degradations to warning", () => {
    expect(mapTraceStatus("timeout")).toBe("warning");
    expect(mapTraceStatus("unknown_tool")).toBe("warning");
    expect(mapTraceStatus("invalid_input")).toBe("warning");
  });
});

describe("the two steps of a follow-up question", () => {
  // serve records them before routing when a question comes with earlier turns of
  // its session: how many turns went along, and the follow-up restated on its own
  const english: AppTranslate = (message) => message;
  const chinese: AppTranslate = (message) => MESSAGES_ZH_CN[message];

  it.each([
    ["session.context", "Reading earlier turns", "Earlier turns of the session", "Context"],
    ["query.rewrite", "Restating the follow-up", "Follow-up restated", "Rewrite"],
  ])("%s has a label while it runs, in the plan and in the trace table", (id, live, name, short) => {
    expect(localizeLiveStep(english, id)).toBe(live);
    expect(localizeDisplayStep(english, id)).toBe(name);
    expect(localizeTraceStep(english, id)).toBe(short);
    // not the fallback made from the key
    for (const label of [live, name, short]) {
      expect(label).not.toBe(humanizeStepId(id));
    }
  });

  it.each([
    ["session.context", "正在读取上文", "会话上文", "上文"],
    ["query.rewrite", "正在补全追问", "追问改写", "改写"],
  ])("%s reads in Chinese, never as its key", (id, live, name, short) => {
    expect(localizeLiveStep(chinese, id)).toBe(live);
    expect(localizeDisplayStep(chinese, id)).toBe(name);
    expect(localizeTraceStep(chinese, id)).toBe(short);
  });

  it("their statuses are ones the trace already colours", () => {
    expect(["success", "skipped", "degraded"].map(mapTraceStatus)).toEqual([
      "success",
      "stopped",
      "warning",
    ]);
  });
});

describe("native SPARQL steps", () => {
  const ids = [
    "t2.sparql.context",
    "t2.sparql.translate",
    "t2.sparql.validate",
    "t2.sparql.firewall",
    "t2.sparql.execute",
  ];

  it("labels every t2.sparql.* step the backend emits", () => {
    for (const id of ids) {
      expect(STEP_LABELS[id]).toBeTruthy();
      expect(STEP_DISPLAY_NAMES[id]).toBeTruthy();
    }
    expect(STEP_DISPLAY_NAMES["t2.sparql.failed"]).toBeTruthy();
  });

  it("treats the SPARQL firewall as a boundary control with its own label", () => {
    expect(FIREWALL_STEP_IDS.has("t2.sparql.firewall")).toBe(true);
    expect(firewallLabel("t2.sparql.firewall")).toBe("SPARQL Firewall");
    expect(firewallLabel("t2.sql.firewall")).toBe("SQL Firewall");
    expect(firewallLabel(undefined)).toBe("SQL Firewall");
  });

  it("recognizes a graph answer only from a successful graph execution", () => {
    expect(
      isGraphAnswer([{ step: "t2.sparql.execute", status: "success" }]),
    ).toBe(true);
    expect(
      isGraphAnswer([{ step: "t2.sparql.execute", status: "error" }]),
    ).toBe(false);
    expect(isGraphAnswer([{ step: "t2.vkg.execute", status: "success" }])).toBe(
      false,
    );
  });
});

describe("the tool of a step, as the page names it", () => {
  const zh = ((message: string) =>
    (MESSAGES_ZH_CN as Record<string, string>)[message] ??
    message) as AppTranslate;
  const en = ((message: string) => message) as AppTranslate;

  it("shows the model step's tool as the model, in either language", () => {
    // The services still send a provider's name for this tool; the page does not show it.
    expect(toolName("bedrock", en)).toBe("Model");
    expect(toolName("bedrock", zh)).toBe("模型");
  });

  it("keeps the name the services send for every other tool", () => {
    for (const tool of ["neptune", "opensearch", "sql-firewall", "toString"]) {
      expect(toolName(tool, zh)).toBe(tool);
    }
  });
});

describe("boundary-control badges", () => {
  const step = (name: string, status: string) => ({ step: name, status });

  // The steps each way to an engine leaves in a trace when a statement ran, as
  // the services write them (pinned on their side by
  // test_executed_queries_show_their_firewall_step.py).
  const RAN_A_QUERY: Record<string, { step: string; status: string }[]> = {
    "tier 1 metric": [
      step("t1.metric_match", "success"),
      step("t1.authorize", "allow"),
      step("t1.firewall", "success"),
      step("t1.execute", "success"),
    ],
    "NL to SQL": [
      step("t2.sql.generate", "success"),
      step("t2.sql.authorize", "allow"),
      step("t2.sql.firewall", "success"),
      step("t2.sql.execute", "success"),
    ],
    VKG: [
      step("t2.vkg.compile", "success"),
      step("t2.vkg.authorize", "success"),
      step("t2.vkg.firewall", "success"),
      step("t2.vkg.execute", "success"),
    ],
    "Deep Reasoning, the prefetch": [
      step("agentic_session_start", "success"),
      step("decompose", "success"),
      step("t2.sql.generate", "success"),
      step("t2.sql.authorize", "allow"),
      step("t2.sql.firewall", "success"),
      step("t2.sql.execute", "success"),
      step("prefetch_sql", "success"),
      step("prefetch_done", "success"),
      step("llm_synthesize", "success"),
    ],
    "Deep Reasoning, a step of the loop over the ontology": [
      step("agentic_session_start", "success"),
      step("next_step_select", "success"),
      step("t2.vkg.authorize", "success"),
      step("t2.vkg.firewall", "success"),
      step("t2.vkg.execute", "success"),
      step("nl_to_sparql", "succeeded"),
    ],
    "the SQL agent": [
      step("t2.sql.authorize", "allow"),
      step("t2.sql.firewall", "success"),
      step("t2.sql.execute", "success"),
    ],
    "the first route wrote no data query, the second ran one": [
      step("t2.sql.firewall", "not_a_data_query"),
      step("t2.vkg.authorize", "success"),
      step("t2.vkg.firewall", "success"),
      step("t2.vkg.execute", "success"),
    ],
    "an unsafe statement was stopped, the next route ran one": [
      step("t2.sql.firewall", "error"),
      step("t2.vkg.authorize", "success"),
      step("t2.vkg.firewall", "success"),
      step("t2.vkg.execute", "success"),
    ],
  };

  it.each(Object.entries(RAN_A_QUERY))(
    "a trace that ran a query never reads n/a: %s",
    (_name, trace) => {
      expect(trace.some((s) => s.step.endsWith(".execute"))).toBe(true);
      expect(firewallStatus(trace)).toBe("ok");
      expect(cedarStatus(trace)).toBe("allow");
    },
  );

  it("reads n/a when no judgment was made (a document answer)", () => {
    const trace = [
      step("agentic_session_start", "success"),
      step("strategy:chunk_based_semantic", "succeeded"),
      step("llm_synthesize", "success"),
    ];
    expect(firewallStatus(trace)).toBe("n/a");
    expect(cedarStatus(trace)).toBe("n/a");
  });

  it("reads n/a when the only statement was not a data query and nothing ran", () => {
    const trace = [step("t2.sql.firewall", "not_a_data_query")];
    expect(firewallStatus(trace)).toBe("n/a");
    expect(cedarStatus(trace)).toBe("n/a");
  });

  it("reads blocked when a later statement was denied after one had passed", () => {
    const trace = [
      step("t2.sql.authorize", "allow"),
      step("t2.sql.firewall", "success"),
      step("t2.sql.execute", "success"),
      step("prefetch_sql", "success"),
      step("t2.sql.authorize", "denied"),
      step("t2.sql.firewall", "denied"),
    ];
    expect(firewallStatus(trace)).toBe("blocked");
    expect(cedarStatus(trace)).toBe("blocked");
  });

  it("reads blocked when the only statement was stopped as unsafe", () => {
    expect(firewallStatus([step("t2.vkg.firewall", "error")])).toBe("blocked");
  });

  it("ignores steps that are not a judgment", () => {
    const trace = [step("t2.sql.execute", "denied"), step("nl_to_sql", "error")];
    expect(firewallStatus(trace)).toBe("n/a");
    expect(cedarStatus(trace)).toBe("n/a");
  });
});
