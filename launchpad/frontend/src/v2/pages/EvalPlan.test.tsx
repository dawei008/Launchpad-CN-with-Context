// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode } from "react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../auth/auth-context";
import { type AgentInfo, api, ApiError, type EvalPlanSource, type EvalPlanState } from "../../lib/api";
import en from "../../locales/en/common.json";
import { WorkspaceContext } from "../../workspace/workspace-context";
import { ToastContext } from "../hooks";
import { V2EvalPlan } from "./EvalPlan";

/**
 * The "generate an evaluation plan" wizard: step 1 (an Agent, the two statements, the
 * caller's own conversations), the background generation with its stages and its failure,
 * and the hand-over to the plan review. The plan review's own behaviour is in
 * `evalplan/PlanReview.history.test.tsx`.
 */

vi.mock("../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listAgents: vi.fn(), listChatSessions: vi.fn(), evalPlanSources: vi.fn(), evalPlanSourceStart: vi.fn(),
      evalPlanSource: vi.fn(), evalPlanSourceRestart: vi.fn(), evalPlanSourceDelete: vi.fn(), evalPlan: vi.fn(),
    },
  };
});

const agentRow = (id: string, name: string, over: Partial<AgentInfo> = {}): AgentInfo => ({
  id, name, method: "harness", status: "active", arn: null, resource_id: null, version: null, error: null,
  spec: { tools: [{ type: "gateway", name: "hr-tools" }], skills: ["meeting-summarizer"] },
  invoke_capability: { eligible: true, reason: null, reason_code: null }, ...over,
} as AgentInfo);

const AGENTS = [
  agentRow("agent-hr-0001", "hr-helpdesk"),
  agentRow("agent-itsm-0002", "itsm-helper", { status: "failed", spec: {} }),
  agentRow("agent-gone-0003", "old-agent", { status: "deleted" }),
  agentRow("agent-preset-04", "launchpad-eval-worker", { system: { key: "eval-worker" } } as Partial<AgentInfo>),
];

const source = (over: Partial<EvalPlanSource> = {}): EvalPlanSource => ({
  id: "src-1", agent_id: "agent-hr-0001", agent_name: "hr-helpdesk", agent_method: "harness",
  created_by: "u-ada", created_by_name: "ada", requirements: {}, seed_sessions: [], revision: 1,
  content_hash: null, status: "queued", stage: "collect", stages: ["collect", "generate", "validate", "draft"],
  attempts: 0, max_attempts: 2, model_id: null, error: null, error_code: null, error_details: [], notes: [],
  summary: "", golden_tests: 0, evaluator_recommendations: 0, tool_catalog: null,
  created_at: "2026-12-01T09:00:00+08:00", updated_at: null, ...over,
});

const READY = source({
  status: "ready", stage: "draft", attempts: 1, model_id: "global.zai.glm-5.3", content_hash: "c".repeat(64),
  summary: "Leave questions and the salary red line.", golden_tests: 3, evaluator_recommendations: 2,
  notes: ["leave-balance: expected_tools ['x'] removed — the Agent has no tool of that name"],
});

const EMPTY_PLAN: EvalPlanState = { source: READY, golden_tests: [], plans: [], operations: [], disclosure: "" };

const auth = (over: Partial<AuthContextValue> = {}): AuthContextValue => ({
  authRequired: true, username: "ada", userId: "u-ada", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => true, logout: async () => undefined, ...over,
});

const toasts: Array<{ tone: string; text: string }> = [];
let where = "";
function Where() {
  const location = useLocation();
  where = location.pathname + location.search;
  return null;
}

function mount(entry = "/v2/eval/plan", value: AuthContextValue = auth()) {
  toasts.length = 0;
  // StrictMode, as the console itself runs in development: effects mount twice
  return render(
    <StrictMode>
    <ToastContext.Provider value={(tone, text) => void toasts.push({ tone, text })}>
      <AuthContext.Provider value={value}>
        <WorkspaceContext.Provider value={{
          workspaces: [], current: { id: "default", name: "Default" } as never, allWorkspaces: false,
          select: () => undefined, refresh: async () => undefined,
        }}>
          <MemoryRouter initialEntries={[entry]}>
            <Where />
            <V2EvalPlan />
          </MemoryRouter>
        </WorkspaceContext.Provider>
      </AuthContext.Provider>
    </ToastContext.Provider>
    </StrictMode>,
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

beforeEach(() => {
  vi.mocked(api.listAgents).mockResolvedValue({ agents: AGENTS });
  vi.mocked(api.evalPlanSources).mockResolvedValue({ sources: [], total: 0 });
  vi.mocked(api.listChatSessions).mockResolvedValue({ sessions: [
    { session_id: "sess-1", actor_id: "ada", turns: 3, last_at: "2026-12-01T08:00:00+08:00", ended_at: null, preview: "Can I expense a desk?" },
    { session_id: "sess-empty", actor_id: "ada", turns: 0, last_at: null, ended_at: null, preview: "" },
  ] });
  vi.mocked(api.evalPlan).mockResolvedValue(EMPTY_PLAN);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("step 1 — an Agent, what matters, and the caller's own conversations", () => {
  it("lists the Agents one can choose: no deleted row, no platform preset", async () => {
    mount();
    const table = await screen.findByTestId("v2-evalplan-agents");
    // the card is there while the list is still loading: wait for the rows
    await waitFor(() => expect(table.textContent).toContain("hr-helpdesk"));
    expect(table.textContent).toContain("itsm-helper");
    expect(table.textContent).not.toContain("old-agent");
    expect(table.textContent).not.toContain("launchpad-eval-worker");
    expect(table.textContent).toContain("hr-tools (2 attached)");
    expect(table.textContent).toContain(en.evalWizard.agent.notActive); // a plan may still be generated
    expect(screen.getByTestId("v2-evalplan-wizard").getAttribute("data-step")).toBe("1");
    expect(screen.getByTestId("v2-evalplan-step-1").getAttribute("aria-current")).toBe("step");
    // nothing can start before an Agent is chosen, and the page says why
    expect((screen.getByTestId("v2-evalplan-start") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(en.evalWizard.pickFirst)).toBeTruthy();
    // the two statements are optional and say that filling them in helps
    expect(screen.getByTestId("v2-evalplan-requirements").textContent).toContain("strongly recommended");
    expect(screen.queryByTestId("v2-evalplan-seeds")).toBeNull();
  });

  it("the Agent's page entrance arrives with the Agent chosen and its conversations listed", async () => {
    mount("/v2/eval/plan?agent=agent-hr-0001");
    const radio = (await screen.findByTestId("v2-evalplan-agent-agent-hr-0001")) as HTMLInputElement;
    expect(radio.checked).toBe(true);
    const seeds = await screen.findByTestId("v2-evalplan-seeds");
    await within(seeds).findByTestId("v2-evalplan-seed-sess-1");
    expect(vi.mocked(api.listChatSessions).mock.calls[0][0]).toBe("agent-hr-0001");
    expect(seeds.textContent).toContain("Can I expense a desk?");
    expect(within(seeds).queryByTestId("v2-evalplan-seed-sess-empty")).toBeNull(); // nothing to learn from
    expect(seeds.textContent).toContain("only your own conversations");
    expect((screen.getByTestId("v2-evalplan-start") as HTMLButtonElement).disabled).toBe(false);
  });

  it("starts the generation with exactly what was chosen and moves to step 2", async () => {
    vi.mocked(api.evalPlanSourceStart).mockResolvedValue({ source: source() });
    mount("/v2/eval/plan?agent=agent-hr-0001");
    fireEvent.click(await screen.findByTestId("v2-evalplan-seed-sess-1"));
    fireEvent.change(screen.getByTestId("v2-evalplan-should-do"), { target: { value: "  answer leave balances  " } });
    fireEvent.change(screen.getByTestId("v2-evalplan-must-not"), { target: { value: "disclose salaries" } });
    fireEvent.click(screen.getByTestId("v2-evalplan-start"));
    await screen.findByTestId("v2-evalplan-generation");
    expect(vi.mocked(api.evalPlanSourceStart).mock.calls[0]).toEqual([{
      agent_id: "agent-hr-0001", should_do: "answer leave balances", must_not: "disclose salaries",
      // the scenarios are written in the console's language (unit tests run in English)
      language: "en", session_ids: ["sess-1"],
    }, "default"]);
    expect(where).toBe("/v2/eval/plan?source=src-1");
    expect(screen.getByTestId("v2-evalplan-wizard").getAttribute("data-step")).toBe("2");
  });

  it("shows the generation on step 2, never under step 1's form on the way there", async () => {
    // The answer to the start sets the generation at once and the address a moment later
    // (a navigation is a transition), so the page is committed once in between. Every
    // state it is committed in from the click on is looked at.
    vi.mocked(api.evalPlanSourceStart).mockResolvedValue({ source: source() });
    mount("/v2/eval/plan?agent=agent-hr-0001");
    fireEvent.click(await screen.findByTestId("v2-evalplan-seed-sess-1"));
    const seen: string[] = [];
    const observer = new MutationObserver(() => {
      const step = screen.queryByTestId("v2-evalplan-wizard")?.getAttribute("data-step");
      const state = `step ${step}${screen.queryByTestId("v2-evalplan-generation") ? " + generation" : ""}`;
      if (seen[seen.length - 1] !== state) seen.push(state);
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true });
    fireEvent.click(screen.getByTestId("v2-evalplan-start"));
    await waitFor(() => expect(seen[seen.length - 1]).toBe("step 2 + generation"));
    observer.disconnect();
    expect(seen).not.toContain("step 1 + generation");
  });

  it("a refused start stays on step 1 with the server's reason", async () => {
    vi.mocked(api.evalPlanSourceStart).mockRejectedValue(
      new ApiError("eval_plan.generation_in_progress", "you already have an evaluation plan being generated", null));
    mount("/v2/eval/plan?agent=agent-hr-0001");
    await screen.findByTestId("v2-evalplan-seeds");
    fireEvent.click(screen.getByTestId("v2-evalplan-start"));
    const error = await screen.findByTestId("v2-evalplan-start-error");
    expect(error.textContent).toContain("already have an evaluation plan being generated");
    expect(where).toBe("/v2/eval/plan?agent=agent-hr-0001");
  });

  it("without eval.run the generation cannot be started", async () => {
    mount("/v2/eval/plan?agent=agent-hr-0001", auth({ can: (p) => p !== "eval.run" }));
    await screen.findByTestId("v2-evalplan-seeds");
    expect((screen.getByTestId("v2-evalplan-start") as HTMLButtonElement).disabled).toBe(true);
  });

  it("lists earlier generations: open one, discard one that created nothing", async () => {
    vi.mocked(api.evalPlanSources).mockResolvedValue({ total: 2, sources: [
      { ...READY, id: "src-kept", plans: 2, operations: 1 },
      { ...source({ status: "failed", error: "x" }), id: "src-failed", plans: 0, operations: 0 },
    ] });
    vi.mocked(api.evalPlanSourceDelete).mockResolvedValue({ ok: true });
    vi.mocked(api.evalPlanSource).mockResolvedValue({ source: { ...READY, id: "src-kept" } });
    mount();
    const recent = await screen.findByTestId("v2-evalplan-recent");
    expect(recent.textContent).toContain("3 scenario(s) · 2 suggestion(s)");
    const rows = within(recent).getAllByRole("row");
    // ONE status per row (never "to review" and "created" side by side):
    // a generation whose assets exist reads "created" and nothing else
    expect(within(rows[1]).getByTestId("v2-evalplan-recent-status-src-kept").textContent).toBe(en.evalWizard.recent.created);
    expect(rows[1].textContent).not.toContain(en.evalWizard.status.ready);
    expect(within(rows[2]).getByTestId("v2-evalplan-recent-status-src-failed").textContent).toBe(en.evalWizard.status.failed);
    // a generation whose assets exist is not offered for discarding
    expect(within(rows[1]).queryByText(en.evalWizard.recent.discard)).toBeNull();
    fireEvent.click(within(rows[2]).getByText(en.evalWizard.recent.discard));
    expect(api.evalPlanSourceDelete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    expect(vi.mocked(api.evalPlanSourceDelete).mock.calls[0]).toEqual(["src-failed", "default"]);
    await waitFor(() => expect(vi.mocked(api.evalPlanSources).mock.calls.length).toBe(2));
    expect(screen.getByTestId("v2-evalplan-agents").textContent).toContain("2 generated");
    fireEvent.click(screen.getByTestId("v2-evalplan-open-src-kept"));
    expect(where).toBe("/v2/eval/plan?source=src-kept");
  });
});

describe("step 2 — the background generation", () => {
  it("shows where the task is and follows it until the plan is ready", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // what the server answers at each moment (the page asks more than once per moment
    // under StrictMode, so the answers follow the test's clock, not the call count)
    const moments = [
      source({ status: "generating", stage: "generate", attempts: 1, model_id: "global.zai.glm-5.3" }),
      source({ status: "generating", stage: "generate", attempts: 2, model_id: "global.zai.glm-5.3" }),
      READY,
    ];
    let moment = 0;
    vi.mocked(api.evalPlanSource).mockImplementation(async () => ({ source: moments[moment] }));
    mount("/v2/eval/plan?source=src-1");
    const panel = await screen.findByTestId("v2-evalplan-generation");
    expect(within(panel).getByTestId("v2-evalplan-stage-collect").getAttribute("data-state")).toBe("done");
    expect(within(panel).getByTestId("v2-evalplan-stage-generate").getAttribute("data-state")).toBe("on");
    expect(within(panel).getByTestId("v2-evalplan-stage-validate").getAttribute("data-state")).toBe("");
    expect(panel.textContent).toContain("attempt 1 of 2");
    expect(panel.textContent).toContain("global.zai.glm-5.3");
    expect(panel.textContent).not.toContain(en.evalWizard.generation.retrying);
    moment = 1;
    await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
    expect(screen.getByTestId("v2-evalplan-generation").textContent).toContain("attempt 2 of 2");
    expect(screen.getByTestId("v2-evalplan-generation").textContent).toContain(en.evalWizard.generation.retrying);
    moment = 2;
    await act(async () => { await vi.advanceTimersByTimeAsync(2600); });
    await waitFor(() => expect(screen.queryByTestId("v2-evalplan-generation")).toBeNull());
    // ready: what the model says it covered, what the platform adjusted, and the plan review
    const note = screen.getByTestId("v2-evalplan-generated-note");
    expect(note.textContent).toContain("Leave questions and the salary red line.");
    expect(note.textContent).toContain("adjusted 1 item(s)");
    await screen.findByTestId("v2-evalplan");
    expect(vi.mocked(api.evalPlan).mock.calls[0]).toEqual(["src-1", "default"]);
    expect((screen.getByTestId("v2-evalplan-to-confirm") as HTMLButtonElement).disabled).toBe(true); // no plan yet
  });

  it("a failed generation says why, lists what did not pass, and can be started again", async () => {
    const failed = source({
      status: "failed", stage: "validate", attempts: 2,
      error: "the model's answer did not pass the plan checks after 2 attempts",
      error_code: "eval_plan.generation_invalid",
      error_details: [{ code: "evaluation_plan.validation_error", params: {}, message: "test_scenarios[0] (a): pass_criteria is required" }],
    });
    vi.mocked(api.evalPlanSource).mockResolvedValue({ source: failed });
    vi.mocked(api.evalPlanSourceRestart).mockResolvedValue({ source: source({ status: "queued" }) });
    mount("/v2/eval/plan?source=src-1");
    const error = await screen.findByTestId("v2-evalplan-generation-error");
    expect(error.textContent).toContain("did not pass the plan checks after 2 attempts");
    expect(within(error).getByTestId("v2-evalplan-generation-errors").textContent).toContain("pass_criteria is required");
    expect(screen.getByTestId("v2-evalplan-stage-validate").getAttribute("data-state")).toBe("failed");
    expect(screen.queryByTestId("v2-evalplan")).toBeNull(); // nothing to review
    fireEvent.click(screen.getByTestId("v2-evalplan-regenerate"));
    await waitFor(() => expect(screen.queryByTestId("v2-evalplan-generation-error")).toBeNull());
    expect(vi.mocked(api.evalPlanSourceRestart).mock.calls[0]).toEqual(["src-1", "default"]);
    expect(screen.getByTestId("v2-evalplan-generation").textContent).toContain("Generating the plan for hr-helpdesk");
  });

  it("a generation that is not the caller's reads as missing, with the way back", async () => {
    vi.mocked(api.evalPlanSource).mockRejectedValue(new ApiError("eval_plan.source_not_found", "evaluation plan not found", null));
    mount("/v2/eval/plan?source=someone-elses");
    const missing = await screen.findByTestId("v2-evalplan-source-missing");
    expect(missing.textContent).toContain(en.evalWizard.sourceMissing);
    fireEvent.click(within(missing).getByText(en.evalWizard.generation.backToAgent));
    expect(where).toBe("/v2/eval/plan");
    await screen.findByTestId("v2-evalplan-agents");
  });
});
