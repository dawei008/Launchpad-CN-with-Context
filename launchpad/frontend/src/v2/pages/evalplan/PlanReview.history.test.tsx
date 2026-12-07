// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { api, type EvalPlan, type EvalPlanOperation, type EvalPlanSource, type EvalPlanState } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import { PlanReview, type PlanProgress, type PlanStage } from "./PlanReview";

/**
 * Once a newer plan revision
 * exists, an earlier plan's SUCCEEDED operation moves to 「更早的操作」. The dataset,
 * evaluators and Lambda it created are not hidden behind the destructive cleanup as the
 * row's only action: a history row opens the same resource table read-only
 * (「查看」, placed BEFORE the cleanup), and a newer draft says an earlier revision already
 * created assets.
 */

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: { ...actual.api, evalPlan: vi.fn(), evalPlanEdit: vi.fn(), evalPlanPrepare: vi.fn(), evalPlanMaterialize: vi.fn() },
  };
});

const plan = (revision: number, status: EvalPlan["status"]): EvalPlan => ({
  id: `plan-${revision}`, source_id: "e6ca9126", source_revision: 1,
  source_content_hash: "h", revision, origin: "platform", status,
  content: { scenarios: [], evaluators: [], blocked_golden_tests: [], recommendations: [] },
  content_hash: `hash${revision}`.padEnd(64, "0"), validation_errors: [], summary: null,
  created_by: "demo-admin", created_at: null, operation_id: null,
});

const op = (status: EvalPlanOperation["status"], overrides: Partial<EvalPlanOperation> = {}): EvalPlanOperation => ({
  id: "8ef184fd", source_id: "e6ca9126", plan_id: "plan-2", plan_revision: 2,
  plan_hash: "hash2".padEnd(64, "0"), source_revision: 1, approved_by: "demo-admin",
  account_id: "100000000001", region: "cn-northwest-1", pinned: {}, status, attempts: 1,
  max_attempts: 3, dataset_id: "2c3d4e5f6a7b", error: null, created_at: null, updated_at: null,
  running: false, requires_new_plan: false,
  resources: [
    { kind: "dataset", key: "dataset", name: "travel-expense-golden", status: "ready",
      result: { dataset_id: "2c3d4e5f6a7b", item_count: 6 } },
    { kind: "evaluator", key: "ev:policy", name: "policy_compliance", status: "ready",
      result: { evaluator_id: "policy_compliance-Ab12Cd", level: "TRACE" } },
    { kind: "lambda_function", key: "fn:amount", name: "lp-eval-amount-check", status: "ready",
      result: { function_arn: "arn:aws-cn:lambda:cn-northwest-1:100000000001:function:lp-eval-amount-check" } },
  ],
  ...overrides,
});

const SOURCE = { id: "e6ca9126", agent_id: "a1", agent_name: "travel-desk", status: "ready" } as EvalPlanSource;
const GOLDEN = [{ id: "gt1", input: "How do I book a flight?", pass_criteria: "names the booking tool" }];

function show(state: EvalPlanState, canMaterialize = true, stage: PlanStage = "edit",
  hooks: { onProgress?: (p: PlanProgress) => void; onStage?: (s: PlanStage) => void } = {}) {
  vi.mocked(api.evalPlan).mockResolvedValue(state);
  return render(
    <MemoryRouter>
      <PlanReview sourceId="e6ca9126" stage={stage} canMaterialize={canMaterialize} workspaceId="default"
        apiMessage={String} onError={() => undefined}
        agent={{ agentId: "a1", agentName: "travel-desk", agentStatus: "active", jobStatus: "succeeded" }}
        onProgress={hooks.onProgress} onStage={hooks.onStage} />
    </MemoryRouter>,
  );
}

const live = (): EvalPlanState => ({
  source: SOURCE, golden_tests: GOLDEN,
  plans: [plan(2, "approved"), plan(3, "draft")], operations: [op("succeeded")], disclosure: "",
});

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("earlier plan operations", () => {
  it("a history row offers 「View」 before the destructive cleanup", async () => {
    show(live());
    const history = await screen.findByTestId("v2-evalplan-history");
    const view = within(history).getByTestId("v2-evalplan-history-view-8ef184fd");
    const cleanupLink = within(history).getByText(en.evalPlan.cleanup);
    expect(view.compareDocumentPosition(cleanupLink) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("「View」 opens the operation's resources read-only: dataset link, evaluator, Lambda", async () => {
    show(live());
    fireEvent.click(await screen.findByTestId("v2-evalplan-history-view-8ef184fd"));
    const panel = screen.getByTestId("v2-evalplan-history-operation");
    expect(panel.textContent).toContain("r2");
    const table = within(panel).getByTestId("v2-evalplan-history-resources");
    const dataset = within(table).getAllByRole("link").find((a) => a.getAttribute("href")?.includes("2c3d4e5f6a7b"));
    expect(dataset?.getAttribute("href")).toBe("/v2/eval/data?tab=datasets&view=dataset&id=2c3d4e5f6a7b");
    expect(table.textContent).toContain("policy_compliance-Ab12Cd");
    expect(table.textContent).toContain("function:lp-eval-amount-check");
    // read-only: no retry / cleanup inside the view, and the live view's test ids stay unique
    expect(within(panel).queryByTestId("v2-evalplan-cleanup")).toBeNull();
    expect(within(panel).queryByTestId("v2-evalplan-retry")).toBeNull();
    expect(screen.queryByTestId("v2-evalplan-operation")).toBeNull();
    fireEvent.click(screen.getByTestId("v2-evalplan-history-view-8ef184fd"));
    expect(screen.queryByTestId("v2-evalplan-history-operation")).toBeNull();
  });

  it("a viewer who may not clean up still sees the assets", async () => {
    show(live(), false);
    const history = await screen.findByTestId("v2-evalplan-history");
    expect(within(history).queryByText(en.evalPlan.cleanup)).toBeNull();
    fireEvent.click(within(history).getByTestId("v2-evalplan-history-view-8ef184fd"));
    expect(screen.getByTestId("v2-evalplan-history-resources").textContent).toContain("2c3d4e5f6a7b");
  });

  it("a newer draft says the earlier revision already created assets, with a way to see them", async () => {
    show(live());
    const notice = await screen.findByTestId("v2-evalplan-earlier-assets");
    expect(notice.textContent).toContain("r2");
    expect(notice.textContent).toContain("2c3d4e5f6a7b");
    fireEvent.click(within(notice).getByTestId("v2-evalplan-earlier-assets-view"));
    expect(screen.getByTestId("v2-evalplan-history-operation").textContent).toContain("r2");
  });

  it("no notice when the current plan has its own operation, or the earlier one created nothing live", async () => {
    show({ ...live(), plans: [plan(2, "approved")] }, true, "create");
    await screen.findByTestId("v2-evalplan-operation");
    expect(screen.queryByTestId("v2-evalplan-earlier-assets")).toBeNull();
    cleanup();
    show({ ...live(), operations: [op("failed")] });
    await screen.findByTestId("v2-evalplan-history");
    expect(screen.queryByTestId("v2-evalplan-earlier-assets")).toBeNull();
    cleanup();
    show({ ...live(), operations: [op("cleaned")] });
    await screen.findByTestId("v2-evalplan-history");
    expect(screen.queryByTestId("v2-evalplan-earlier-assets")).toBeNull();
  });
});

const REVIEW = "scenarios need review before assets can be created: gt1 (confirm each as typed turns — review_required: false — or block the golden test)";

function drafted(reviewed: boolean): EvalPlan {
  return {
    ...plan(1, reviewed ? "draft" : "invalid"),
    content: {
      version: 1, source_revision: 1, source_content_hash: "h",
      dataset: { name: "travel-desk-golden-r1", locale: "en", description: "" },
      scenarios: [{
        scenario_id: "gt1", golden_test_id: "gt1", turns: [{ input: "How do I book a flight?" }],
        assertions: ["names the booking tool"], review_required: !reviewed,
        note: reviewed ? "" : "generated scenario drafted as ONE user turn — confirm it (add the expected answer if you know it), rewrite the turns or block it",
      }],
      evaluators: [
        { kind: "existing", key: "Builtin_Helpfulness", title: "Builtin.Helpfulness", evaluator_id: "Builtin.Helpfulness", golden_test_ids: [], blocking: false, threshold: null },
      ],
      recommendations: [{ index: 0, text: "Answers must be useful.", mapped_to: ["Builtin_Helpfulness"], status: "mapped" }],
      blocked_golden_tests: [], grant_workspace_execution_role: true,
    },
    validation_errors: reviewed ? [] : [REVIEW],
    validation_error_details: reviewed ? [] : [{ code: "evaluation_plan.review_pending", params: { golden_tests: ["gt1"] }, message: REVIEW }],
    note_details: {
      evaluators: {}, recommendations: {},
      scenarios: reviewed ? {} : { gt1: {
        message: "generated scenario drafted as ONE user turn — confirm it (add the expected answer if you know it), rewrite the turns or block it",
        parts: [{ code: "evaluation_plan.note.generated_scenario", params: {}, text: "x" }],
      } },
    },
    summary: reviewed ? {
      scenarios: 1, blocked_golden_tests: 0, evaluators_by_kind: { existing: 1 }, cloud_evaluators: 0,
      lambda_functions: 0, iam_roles: 0, role_grants: 0, unresolved_recommendations: 0,
    } : null,
  };
}

const fresh = (reviewed: boolean): EvalPlanState => ({
  source: SOURCE, golden_tests: GOLDEN, plans: [drafted(reviewed)], operations: [], disclosure: "",
});

describe("step 2 — the generated draft is reviewed and edited", () => {
  it("every generated scenario waits for the person, and the wizard may not go on", async () => {
    const seen: PlanProgress[] = [];
    show(fresh(false), true, "edit", { onProgress: (p) => seen.push(p) });
    const table = await screen.findByTestId("v2-evalplan-scenarios");
    expect(table.textContent).toContain(en.evalPlan.reviewRequired);
    // the question itself is in the row — a reviewer does not unfold twelve rows to read them
    const row = within(table).getByTestId("v2-evalplan-scenario-gt1");
    expect(row.textContent).toContain("How do I book a flight?");
    expect(row.textContent).toContain("expected answer: not filled in · 1 check(s)");
    // the platform's own sentence is said once above the table, not once per row
    expect(table.textContent).not.toContain("generated scenario drafted as ONE user turn");
    expect(table.textContent).not.toContain(en.evalPlan.note.generatedScenario);
    expect(screen.getByTestId("v2-evalplan").textContent).toContain("Every generated scenario waits for you.");
    expect(screen.getByTestId("v2-evalplan-errors").textContent).toContain("1 scenario(s) still wait for your confirmation: gt1.");
    expect(screen.queryByTestId("v2-evalplan-create")).toBeNull(); // creating is step 3
    const last = seen[seen.length - 1];
    expect(last).toMatchObject({ loaded: true, creatable: false, hasOperation: false });
    expect(last.reason).toBe("1 scenario(s) still need review — confirm or block each one.");
  });

  it("「Confirm all」 saves a revision with every scenario confirmed", async () => {
    vi.mocked(api.evalPlanEdit).mockResolvedValue({ plan: drafted(true), ...fresh(true) });
    const seen: PlanProgress[] = [];
    show(fresh(false), true, "edit", { onProgress: (p) => seen.push(p) });
    fireEvent.click(await screen.findByTestId("v2-evalplan-confirm-all"));
    await screen.findByTestId("v2-evalplan-unanswered"); // the reminder: no expected answer yet
    const [sourceId, content, workspace] = vi.mocked(api.evalPlanEdit).mock.calls[0];
    expect([sourceId, workspace]).toEqual(["e6ca9126", "default"]);
    expect((content.scenarios as { review_required: boolean }[])[0].review_required).toBe(false);
    expect(seen[seen.length - 1]).toMatchObject({ creatable: true, reason: undefined });
  });

  it("「Edit」 rewrites one scenario — an expected answer may be added — and confirms it", async () => {
    vi.mocked(api.evalPlanEdit).mockResolvedValue({ plan: drafted(true), ...fresh(true) });
    show(fresh(false));
    fireEvent.click(await screen.findByTestId("v2-evalplan-edit-gt1"));
    const form = screen.getByTestId("v2-evalplan-scenario-form");
    expect((within(form).getByTestId("v2-evalplan-scenario-input") as HTMLTextAreaElement).value).toBe("How do I book a flight?");
    expect((within(form).getByTestId("v2-evalplan-scenario-answer") as HTMLTextAreaElement).value).toBe("");
    fireEvent.change(within(form).getByTestId("v2-evalplan-scenario-answer"), { target: { value: "Use the booking tool." } });
    fireEvent.change(within(form).getByTestId("v2-evalplan-scenario-tools"), { target: { value: "book_flight" } });
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-save"));
    const content = vi.mocked(api.evalPlanEdit).mock.calls[0][1];
    expect((content.scenarios as Record<string, unknown>[])[0]).toMatchObject({
      turns: [{ input: "How do I book a flight?", expected_response: "Use the booking tool." }],
      expected_trajectory: ["book_flight"], review_required: false,
    });
  });

  it("「Remove」 drops an evaluator and declines the suggestion that named only it", async () => {
    vi.mocked(api.evalPlanEdit).mockResolvedValue({ plan: drafted(true), ...fresh(true) });
    show(fresh(true));
    fireEvent.click(await screen.findByTestId("v2-evalplan-drop-Builtin_Helpfulness"));
    const content = vi.mocked(api.evalPlanEdit).mock.calls[0][1];
    expect(content.evaluators).toEqual([]);
    expect((content.recommendations as Record<string, unknown>[])[0]).toMatchObject({ mapped_to: [], status: "declined" });
  });

  it("「Draft again」 asks first, then takes a fresh platform draft", async () => {
    vi.mocked(api.evalPlanPrepare).mockResolvedValue({ plan: drafted(false), ...fresh(false) });
    show(fresh(true));
    fireEvent.click(await screen.findByTestId("v2-evalplan-redraft"));
    expect(api.evalPlanPrepare).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    expect(vi.mocked(api.evalPlanPrepare).mock.calls[0]).toEqual(["e6ca9126", "default"]);
  });
});

describe("step 3 — confirmation, then one click", () => {
  it("shows what will be created and creates only after the box is ticked", async () => {
    const created = op("queued", { plan_id: "plan-1", plan_revision: 1, resources: [] });
    vi.mocked(api.evalPlanMaterialize).mockResolvedValue({ operation: created, started: true });
    show(fresh(true), true, "confirm");
    const panel = await screen.findByTestId("v2-evalplan-confirm");
    expect(panel.textContent).toContain("travel-desk-golden-r1");
    expect(panel.textContent).toContain("1 in the dataset · 0 blocked · 1 without an expected answer");
    expect(panel.textContent).toContain(en.evalPlan.disclosure);
    // read-only here: no row action, no toolbar
    expect(screen.queryByTestId("v2-evalplan-edit-gt1")).toBeNull();
    expect(screen.queryByTestId("v2-evalplan-edit-json")).toBeNull();
    const create = screen.getByTestId("v2-evalplan-create") as HTMLButtonElement;
    expect(create.disabled).toBe(true);
    fireEvent.click(create);
    expect(api.evalPlanMaterialize).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("v2-evalplan-acknowledge"));
    expect(create.disabled).toBe(false);
    fireEvent.click(create);
    // exactly the revision and hash that were shown
    expect(vi.mocked(api.evalPlanMaterialize).mock.calls[0]).toEqual(["e6ca9126", 1, drafted(true).content_hash, "default"]);
  });

  it("sends the wizard back to the editor when the plan cannot be created as it stands", async () => {
    const stages: PlanStage[] = [];
    show(fresh(false), true, "confirm", { onStage: (s) => stages.push(s) });
    await screen.findByTestId("v2-evalplan-scenarios");
    expect(stages).toEqual(["edit"]);
    expect(screen.queryByTestId("v2-evalplan-create")?.hasAttribute("disabled") ?? true).toBe(true);
  });

  it("without the permission nothing can be created, and the reason is said", async () => {
    const seen: PlanProgress[] = [];
    show(fresh(true), false, "edit", { onProgress: (p) => seen.push(p) });
    await screen.findByTestId("v2-evalplan-scenarios");
    expect(seen[seen.length - 1]).toMatchObject({ creatable: false, reason: en.evalPlan.noPermission });
  });
});

describe("step 4 — the creation", () => {
  it("a plan that has its operation belongs on the last step, with retry and cleanup", async () => {
    const stages: PlanStage[] = [];
    const state: EvalPlanState = {
      ...fresh(true),
      plans: [{ ...drafted(true), status: "approved" }],
      operations: [op("partial", { plan_id: "plan-1", plan_revision: 1 })],
    };
    show(state, true, "edit", { onStage: (s) => stages.push(s) });
    await screen.findByTestId("v2-evalplan");
    expect(stages).toEqual(["create"]);
    cleanup();
    show(state, true, "create");
    const panel = await screen.findByTestId("v2-evalplan-operation");
    expect(panel.getAttribute("data-status")).toBe("partial");
    expect(within(panel).getByTestId("v2-evalplan-retry")).toBeTruthy();
    expect(within(panel).getByTestId("v2-evalplan-cleanup")).toBeTruthy();
    expect(within(panel).getByTestId("v2-evalplan-resources").textContent).toContain("travel-expense-golden");
    // the plan tables are not repeated on the last step
    expect(screen.queryByTestId("v2-evalplan-scenarios")).toBeNull();
  });
});

describe("a plan that only waits for confirmation is not 'invalid'", () => {
  it("the tag says how many scenarios wait, in the waiting colour", async () => {
    show(fresh(false));
    const tag = await screen.findByTestId("v2-evalplan-status");
    expect(tag.textContent).toBe("1 scenario(s) to confirm");
    expect(tag.className).toContain("orange");
    expect(tag.className).not.toContain("red");
    expect(screen.getByTestId("v2-evalplan").textContent).not.toContain("INVALID");
  });

  it("a plan with a real error still reads invalid", async () => {
    const broken = drafted(true);
    const errors = ["evaluators.x: instructions need at least one {placeholder}"];
    show({ ...fresh(true), plans: [{ ...broken, status: "invalid", validation_errors: errors,
      validation_error_details: [{ code: "evaluation_plan.validation_error", params: {}, message: errors[0] }] }] });
    const tag = await screen.findByTestId("v2-evalplan-status");
    expect(tag.textContent).toBe(en.evalPlan.planStatus.invalid);
    expect(tag.className).toContain("red");
  });

  it("a confirmed plan reads draft", async () => {
    show(fresh(true));
    expect((await screen.findByTestId("v2-evalplan-status")).textContent).toBe(en.evalPlan.planStatus.draft);
  });
});

describe("a scenario of several turns is read and edited as one conversation", () => {
  const twoTurns = (): EvalPlanState => {
    const p = drafted(false);
    const scenario = (p.content.scenarios as Record<string, unknown>[])[0];
    scenario.turns = [{ input: "Remember: umbrella and power bank." }, { input: "Which two things?", expected_response: "Umbrella and power bank." }];
    p.note_details!.scenarios!.gt1.parts = [{ code: "evaluation_plan.note.generated_conversation", params: { turns: 2 }, text: "x" }];
    return { ...fresh(false), plans: [p] };
  };

  it("the row shows every turn in order and says they run in one conversation", async () => {
    show(twoTurns());
    const row = await screen.findByTestId("v2-evalplan-scenario-gt1");
    expect(row.textContent).toContain("Remember: umbrella and power bank.");
    expect(row.textContent).toContain("Which two things?");
    expect(row.textContent).toContain("2 turns in one conversation");
    // the platform's own sentence on a generated scenario stays out of the row
    expect(screen.getByTestId("v2-evalplan-scenarios").textContent).not.toContain("generated scenario drafted");
  });

  it("the form edits each turn; a turn can be added and removed", async () => {
    vi.mocked(api.evalPlanEdit).mockClear();
    vi.mocked(api.evalPlanEdit).mockResolvedValue({ plan: drafted(true), ...fresh(true) });
    show(twoTurns());
    fireEvent.click(await screen.findByTestId("v2-evalplan-edit-gt1"));
    const form = screen.getByTestId("v2-evalplan-scenario-form");
    const inputs = () => within(form).getAllByTestId(/^v2-evalplan-scenario-input/) as HTMLTextAreaElement[];
    expect(inputs().map((i) => i.value)).toEqual(["Remember: umbrella and power bank.", "Which two things?"]);
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-add-turn"));
    expect(inputs()).toHaveLength(3);
    // an empty turn cannot be saved
    expect((within(form).getByTestId("v2-evalplan-scenario-save") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(inputs()[2], { target: { value: "And which one is for rain?" } });
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-remove-turn-0"));
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-save"));
    const content = vi.mocked(api.evalPlanEdit).mock.calls[0][1];
    expect((content.scenarios as Record<string, unknown>[])[0]).toMatchObject({
      turns: [{ input: "Which two things?", expected_response: "Umbrella and power bank." }, { input: "And which one is for rain?" }],
      review_required: false,
    });
  });

  it("a one-turn scenario can be made a two-turn one in the form", async () => {
    vi.mocked(api.evalPlanEdit).mockClear();
    vi.mocked(api.evalPlanEdit).mockResolvedValue({ plan: drafted(true), ...fresh(true) });
    show(fresh(false));
    fireEvent.click(await screen.findByTestId("v2-evalplan-edit-gt1"));
    const form = screen.getByTestId("v2-evalplan-scenario-form");
    // one turn: nothing to remove
    expect(within(form).queryByTestId("v2-evalplan-scenario-remove-turn-0")).toBeNull();
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-add-turn"));
    fireEvent.change(within(form).getByTestId("v2-evalplan-scenario-input-1"), { target: { value: "And a hotel?" } });
    fireEvent.click(within(form).getByTestId("v2-evalplan-scenario-save"));
    const content = vi.mocked(api.evalPlanEdit).mock.calls[0][1];
    expect((content.scenarios as { turns: unknown[] }[])[0].turns).toEqual([{ input: "How do I book a flight?" }, { input: "And a hotel?" }]);
  });
});

describe("the creation result names no cloud account for a member", () => {
  const created = (operation: EvalPlanOperation): EvalPlanState => ({
    source: SOURCE, golden_tests: GOLDEN, plans: [plan(2, "approved")], operations: [operation], disclosure: "",
  });

  it("a member's operation line carries who, which plan and which attempt — no account, no region", async () => {
    // what the server sends a member: no account_id, resources by name
    show(created(op("succeeded", { account_id: null, resources: [
      { kind: "lambda_function", key: "fn:amount", name: "lp-eval-amount-check", status: "ready",
        result: { function_arn: "function:lp-eval-amount-check" } }] })), true, "create");
    const meta = await screen.findByTestId("v2-evalplan-operation-meta");
    expect(meta.textContent).toBe("created by demo-admin · plan r2 · hash20000000… · attempt 1/3");
    expect(screen.getByTestId("v2-evalplan-operation").textContent).not.toMatch(/\d{12}|cn-northwest-1|arn:/);
    expect(screen.getByTestId("v2-evalplan-resources").textContent).toContain("function:lp-eval-amount-check");
  });

  it("an administrator's line names the account and the region", async () => {
    show(created(op("succeeded")), true, "create");
    const meta = await screen.findByTestId("v2-evalplan-operation-meta");
    expect(meta.textContent).toContain("100000000001 / cn-northwest-1");
  });
});
