import { describe, expect, it } from "vitest";

import type { EvalPlanGoldenTest } from "./api";
import {
  GENERATED_SCENARIO_NOTE,
  planConfirmScenarios,
  planDropEvaluator,
  planEditScenario,
  planUnblockGoldenTest,
  scenarioEditOf,
  scenariosWithoutAnswer,
} from "./eval-plan";

// `expected_trajectory: []` means "no tools expected" (and is scored),
// so a golden test without expected tools must re-draft WITHOUT the field.
function goldenTests(expected_tools?: string[]): EvalPlanGoldenTest[] {
  return [{ id: "gt1", input: "hi", expected_response: "hello", expected_tools }];
}
const plan = { source_revision: 1, scenarios: [], evaluators: [], blocked_golden_tests: [{ golden_test_id: "gt1", reason: "x" }] } as unknown as Parameters<typeof planUnblockGoldenTest>[0];

describe("planUnblockGoldenTest trajectory", () => {
  it("omits the trajectory of a golden test that names no tools", () => {
    const out = planUnblockGoldenTest(plan, goldenTests(), "gt1");
    const scenario = (out?.scenarios as Record<string, unknown>[])[0];
    expect("expected_trajectory" in scenario).toBe(false);
    expect(scenario.review_required).toBe(true);
    expect(out?.blocked_golden_tests).toEqual([]);
  });

  it("keeps the tools a golden test names", () => {
    const out = planUnblockGoldenTest(plan, goldenTests(["kb_search"]), "gt1");
    expect((out?.scenarios as Record<string, unknown>[])[0].expected_trajectory).toEqual(["kb_search"]);
  });

  it("answers null for a golden test the source does not carry", () => {
    expect(planUnblockGoldenTest(plan, goldenTests(), "gone")).toBeNull();
    expect(planUnblockGoldenTest(plan, [], "gt1")).toBeNull();
  });
});

const drafted = {
  scenarios: [
    {
      scenario_id: "s1", golden_test_id: "gt1", review_required: true, note: "generated scenario …",
      turns: [{ input: "old question" }, { input: "second turn", expected_response: "kept" }],
      assertions: ["old"], expected_trajectory: ["old_tool"],
    },
    { scenario_id: "s2", golden_test_id: "gt2", review_required: true, turns: [{ input: "other" }], assertions: ["x"] },
  ],
};

describe("planEditScenario", () => {
  it("rewrites the turns, the checks and the tools of ONE scenario and confirms it", () => {
    const out = planEditScenario(drafted, "gt1", {
      turns: [{ input: "  new question ", expectedResponse: " the answer " }, { input: "second turn", expectedResponse: "kept" }],
      assertions: "first\n\n  second ", expectedTrajectory: "tool_a, tool_b\ntool_c",
    });
    const [first, second] = out.scenarios as Record<string, unknown>[];
    expect(first.turns).toEqual([
      { input: "new question", expected_response: "the answer" },
      { input: "second turn", expected_response: "kept" },
    ]);
    expect(first.assertions).toEqual(["first", "second"]);
    expect(first.expected_trajectory).toEqual(["tool_a", "tool_b", "tool_c"]);
    expect(first.review_required).toBe(false);
    expect(first.note).toBe("");
    // the other scenario still awaits its own review
    expect(second).toEqual(drafted.scenarios[1]);
    // the input was not mutated
    expect(drafted.scenarios[0].turns[0]).toEqual({ input: "old question" });
  });

  it("stores an empty answer and an empty tool list as absent", () => {
    const withAnswer = planEditScenario(drafted, "gt1", { turns: [{ input: "q", expectedResponse: "a" }], assertions: "c", expectedTrajectory: "t" });
    const out = planEditScenario(withAnswer, "gt1", { turns: [{ input: "q", expectedResponse: "  " }], assertions: "c", expectedTrajectory: " \n " });
    const first = (out.scenarios as Record<string, unknown>[])[0];
    expect("expected_response" in (first.turns as Record<string, unknown>[])[0]).toBe(false);
    expect("expected_trajectory" in first).toBe(false);
  });

  it("reads a scenario back into the form's values", () => {
    expect(scenarioEditOf(drafted.scenarios[0])).toEqual({
      turns: [{ input: "old question", expectedResponse: "" }, { input: "second turn", expectedResponse: "kept" }],
      assertions: "old", expectedTrajectory: "old_tool",
    });
    expect(scenarioEditOf({})).toEqual({ turns: [{ input: "", expectedResponse: "" }], assertions: "", expectedTrajectory: "" });
  });

  it("a blocked test that spans turns is drafted again as ONE conversation", () => {
    // "remember two things, then ask" must stay one scenario
    const out = planUnblockGoldenTest(
      { scenarios: [], blocked_golden_tests: [{ golden_test_id: "recall", reason: "later" }] },
      [{ id: "recall", earlier_messages: ["Remember: umbrella and power bank."], input: "Which two things?", expected_response: "Umbrella and power bank." }],
      "recall",
    );
    expect((out?.scenarios as { turns: unknown[] }[])[0].turns).toEqual([
      { input: "Remember: umbrella and power bank." },
      { input: "Which two things?", expected_response: "Umbrella and power bank." },
    ]);
  });

  it("counts the scenarios that carry no expected answer on any turn", () => {
    expect(scenariosWithoutAnswer(drafted)).toBe(1); // s1 has one on its second turn
    expect(scenariosWithoutAnswer({})).toBe(0);
  });
});

describe("planDropEvaluator", () => {
  const content = {
    evaluators: [{ key: "a" }, { key: "b" }, { key: "c" }],
    recommendations: [
      { index: 0, text: "only a", mapped_to: ["a"], status: "mapped", blocking: true },
      { index: 1, text: "a and b", mapped_to: ["a", "b"], status: "mapped" },
      { index: 2, text: "c", mapped_to: ["c"], status: "mapped" },
      { index: 3, text: "nothing", mapped_to: [], status: "unresolved" },
    ],
  };

  it("removes the entry and declines a recommendation that mapped only to it", () => {
    const out = planDropEvaluator(content, "a");
    expect((out.evaluators as { key: string }[]).map((e) => e.key)).toEqual(["b", "c"]);
    const recs = out.recommendations as Record<string, unknown>[];
    expect(recs[0]).toMatchObject({ mapped_to: [], status: "declined", blocking: true });
    expect(String(recs[0].note)).toContain("'a' was removed");
    expect(recs[1]).toMatchObject({ mapped_to: ["b"], status: "mapped" });
    expect(recs[2]).toBe(content.recommendations[2]);
    expect(recs[3]).toBe(content.recommendations[3]);
  });

  it("leaves a plan without that key as it is", () => {
    const out = planDropEvaluator(content, "zzz");
    expect(out.evaluators).toEqual(content.evaluators);
    expect(out.recommendations).toEqual(content.recommendations);
  });
});

describe("planConfirmScenarios", () => {
  const content = {
    scenarios: [
      { golden_test_id: "a", review_required: true, note: GENERATED_SCENARIO_NOTE },
      { golden_test_id: "b", review_required: true, note: "the reviewer's own remark" },
      { golden_test_id: "c", review_required: true },
    ],
  };

  it("confirms every scenario and takes the platform's 'confirm it' sentence away with it", () => {
    const out = planConfirmScenarios(content).scenarios as Record<string, unknown>[];
    expect(out.map((s) => s.review_required)).toEqual([false, false, false]);
    expect(out.map((s) => s.note)).toEqual(["", "the reviewer's own remark", ""]);
  });

  it("confirms only the one named", () => {
    const out = planConfirmScenarios(content, "b").scenarios as Record<string, unknown>[];
    expect(out.map((s) => s.review_required)).toEqual([true, false, true]);
    expect(out[0].note).toBe(GENERATED_SCENARIO_NOTE);
  });
});
