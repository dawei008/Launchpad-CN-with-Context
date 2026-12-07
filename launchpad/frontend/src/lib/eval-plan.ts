/**
 * The reviewed evaluation plan of the "generate an evaluation plan" wizard — the pure
 * rules of its editor: row edits (each one saves a new plan revision) and the small
 * readers its components share (`v2/pages/evalplan/`). Nothing here renders.
 */
import type { EvalPlanGoldenTest } from "./api";

/** The Agent a plan was generated for, as the next-steps card reads it. */
export interface DeployedAgent {
  agentId: string | null;
  agentName: string | null;
  agentStatus: string | null;
  jobStatus: string | null;
}

// ─── evaluation-plan row edits (each one saves a new plan revision) ───────

export function asArray<T>(v: unknown): T[] {
  return Array.isArray(v) ? (v as T[]) : [];
}

export function asRecord(v: unknown): Record<string, unknown> {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
}

/** A rule without its empty / default members (what a reviewer needs to read). */
export function compactRule(rule: unknown): string {
  if (!rule || typeof rule !== "object" || Array.isArray(rule)) return JSON.stringify(rule ?? null);
  const kept = Object.fromEntries(
    Object.entries(rule as Record<string, unknown>).filter(
      ([, v]) => !(v === null || v === "" || v === false || (Array.isArray(v) && v.length === 0)),
    ),
  );
  return JSON.stringify(kept);
}

type PlanContent = Record<string, unknown>;

/** The sentence the platform writes on a scenario it drafted from a generated test scenario
 *  (backend `contract.GENERATED_SCENARIO_NOTE`; a backend test holds the two equal). */
export const GENERATED_SCENARIO_NOTE =
  "generated scenario drafted as ONE user turn — confirm it (add the expected answer if you know it), rewrite the turns or block it";
/** … of one drafted from a generated test that carries `earlier_messages`
 *  (backend `contract.GENERATED_CONVERSATION_NOTE`) … */
export const GENERATED_CONVERSATION_NOTE =
  "generated scenario drafted as ONE conversation of several user turns, replayed in order in one session — confirm it (add the expected answers if you know them), rewrite the turns or block it";
/** … and the one this console writes when a blocked test scenario is drafted again. */
export const REDRAFTED_SCENARIO_NOTE =
  "re-drafted from the golden test after unblocking — confirm, rewrite or block it";
const REVIEW_NOTES = new Set([GENERATED_SCENARIO_NOTE, GENERATED_CONVERSATION_NOTE, REDRAFTED_SCENARIO_NOTE]);

/** Confirm review-required scenarios: all of them, or only `goldenTestId`. The platform's
 *  "confirm it …" sentence goes with the confirmation (it asked for what has just been
 *  done); a note somebody wrote stays. */
export function planConfirmScenarios(content: PlanContent, goldenTestId?: string): PlanContent {
  const scenarios = asArray<Record<string, unknown>>(content.scenarios).map((s) =>
    goldenTestId === undefined || String(s.golden_test_id) === goldenTestId
      ? { ...s, review_required: false, note: REVIEW_NOTES.has(String(s.note ?? "")) ? "" : s.note ?? "" }
      : s,
  );
  return { ...content, scenarios };
}

/** BLOCK one golden test: it leaves `scenarios`, lands in `blocked_golden_tests` with
 *  the member's reason, and is dropped from every evaluator's `golden_test_ids`. */
export function planBlockGoldenTest(content: PlanContent, goldenTestId: string, reason: string): PlanContent {
  const scenarios = asArray<Record<string, unknown>>(content.scenarios).filter(
    (s) => String(s.golden_test_id) !== goldenTestId,
  );
  const blockedList = asArray<Record<string, unknown>>(content.blocked_golden_tests).filter(
    (b) => String(b.golden_test_id) !== goldenTestId,
  );
  const evaluators = asArray<Record<string, unknown>>(content.evaluators).map((e) => ({
    ...e,
    golden_test_ids: asArray<string>(e.golden_test_ids).filter((g) => g !== goldenTestId),
  }));
  return {
    ...content,
    scenarios,
    evaluators,
    blocked_golden_tests: [...blockedList, { golden_test_id: goldenTestId, reason }],
  };
}

/** UNBLOCK: re-draft the golden test as ONE review-required scenario — the same shape the
 *  platform draft uses: its `earlier_messages` (when it has any) and then its `input`, as
 *  the turns of one conversation — from the generated test scenarios of the plan's source.
 *  `null` when the source does not carry the golden test. */
export function planUnblockGoldenTest(
  content: PlanContent,
  goldenTests: EvalPlanGoldenTest[],
  goldenTestId: string,
): PlanContent | null {
  const gt = asArray<EvalPlanGoldenTest>(goldenTests).find((g) => String(g.id) === goldenTestId);
  if (!gt) return null;
  const assertions: string[] = [];
  if (gt.pass_criteria) assertions.push(String(gt.pass_criteria).slice(0, 1000));
  if (gt.forbidden_behavior) assertions.push(`Must not: ${String(gt.forbidden_behavior)}`.slice(0, 1000));
  const scenario = {
    scenario_id: goldenTestId.replace(/[^A-Za-z0-9_.-]+/g, "-").replace(/^[-.]+|[-.]+$/g, "") || "gt",
    golden_test_id: goldenTestId,
    turns: [
      ...asArray<unknown>(gt.earlier_messages)
        .filter((m): m is string => typeof m === "string" && m.trim() !== "")
        .slice(0, 19)
        .map((m) => ({ input: m.slice(0, 8000) })),
      {
        input: String(gt.input ?? "").slice(0, 8000),
        expected_response: String(gt.expected_response ?? "").slice(0, 2000),
      },
    ],
    // [] means "no tools expected" — an unstated trajectory is omitted, as the
    // backend's plan materializer does
    ...(asArray<unknown>(gt.expected_tools).length > 0
      ? { expected_trajectory: asArray<unknown>(gt.expected_tools).map((x) => String(x).slice(0, 200)) }
      : {}),
    assertions,
    note: REDRAFTED_SCENARIO_NOTE,
    review_required: true,
  };
  const blockedList = asArray<Record<string, unknown>>(content.blocked_golden_tests).filter(
    (b) => String(b.golden_test_id) !== goldenTestId,
  );
  return {
    ...content,
    scenarios: [...asArray<Record<string, unknown>>(content.scenarios), scenario],
    blocked_golden_tests: blockedList,
  };
}

export interface TurnEdit {
  input: string;
  expectedResponse: string;
}

/** A scenario replays at most this many turns in its one session (backend `contract.Scenario`). */
export const MAX_SCENARIO_TURNS = 20;

/** What the scenario form edits: every turn of the conversation, in order, the references
 *  and the checks. */
export interface ScenarioEdit {
  turns: TurnEdit[];
  /** one assertion per line */
  assertions: string;
  /** one tool name per line (or separated by commas) */
  expectedTrajectory: string;
}

const lines = (text: string, split: RegExp) =>
  text.split(split).map((x) => x.trim()).filter(Boolean);

/** The form's starting values for one scenario. */
export function scenarioEditOf(scenario: Record<string, unknown>): ScenarioEdit {
  const turns = asArray<unknown>(scenario.turns).map((raw) => {
    const turn = asRecord(raw);
    return { input: String(turn.input ?? ""), expectedResponse: String(turn.expected_response ?? "") };
  });
  return {
    turns: turns.length ? turns : [{ input: "", expectedResponse: "" }],
    assertions: asArray<string>(scenario.assertions).join("\n"),
    expectedTrajectory: asArray<string>(scenario.expected_trajectory).join("\n"),
  };
}

/** Whether the form can be saved: at least one turn, none of them empty. */
export function scenarioEditValid(edit: ScenarioEdit): boolean {
  return edit.turns.length > 0 && edit.turns.length <= MAX_SCENARIO_TURNS && edit.turns.every((turn) => turn.input.trim() !== "");
}

/** EDIT one scenario: its turns (in the form's order — a turn the form still has keeps its
 *  other members), assertions and expected tools — and CONFIRM it, since the person has
 *  just read and rewritten it. An empty expected answer / tool list is stored as absent,
 *  the way the platform draft does. */
export function planEditScenario(content: PlanContent, goldenTestId: string, edit: ScenarioEdit): PlanContent {
  const scenarios = asArray<Record<string, unknown>>(content.scenarios).map((s) => {
    if (String(s.golden_test_id) !== goldenTestId) return s;
    const turns = edit.turns.map((turn) => {
      const next: Record<string, unknown> = { input: turn.input.trim() };
      const answer = turn.expectedResponse.trim();
      if (answer) next.expected_response = answer;
      return next;
    });
    const next: Record<string, unknown> = {
      ...s,
      turns,
      assertions: lines(edit.assertions, /\n/),
      review_required: false,
      note: "",
    };
    const tools = lines(edit.expectedTrajectory, /[\n,]/);
    if (tools.length) next.expected_trajectory = tools;
    else delete next.expected_trajectory;
    return next;
  });
  return { ...content, scenarios };
}

/** REMOVE one evaluator entry: it leaves `evaluators`; a recommendation that mapped only
 *  to it becomes DECLINED (the person's explicit decision, which clears a gate the
 *  recommendation stated), one that maps to others keeps those. */
export function planDropEvaluator(content: PlanContent, key: string): PlanContent {
  const evaluators = asArray<Record<string, unknown>>(content.evaluators).filter((e) => String(e.key) !== key);
  const recommendations = asArray<Record<string, unknown>>(content.recommendations).map((r) => {
    const mapped = asArray<string>(r.mapped_to);
    if (!mapped.includes(key)) return r;
    const rest = mapped.filter((k) => k !== key);
    return rest.length
      ? { ...r, mapped_to: rest }
      : { ...r, mapped_to: [], status: "declined", note: `declined: evaluator '${key}' was removed from the plan` };
  });
  return { ...content, evaluators, recommendations };
}

/** How many scenarios still carry no expected answer on any turn (a reminder, not an
 *  error: an expected answer is optional). */
export function scenariosWithoutAnswer(content: PlanContent): number {
  return asArray<Record<string, unknown>>(content.scenarios).filter(
    (s) => !asArray<Record<string, unknown>>(s.turns).some((turn) => String(turn.expected_response ?? "").trim()),
  ).length;
}
