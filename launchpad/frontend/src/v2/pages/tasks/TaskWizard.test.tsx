// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import i18next from "i18next";
import { useEffect } from "react";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../../auth/auth-context";
import { api, type V2Dataset } from "../../../lib/api";
import { resetModelDefaultsForTests, useModelDefaults } from "../../../lib/model-defaults";
import { ALLOWED_MODEL_IDS } from "../../../lib/models";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { TaskWizard } from "./TaskWizard";

const fixture = vi.hoisted(() => ({ datasets: [] as V2Dataset[], submit: vi.fn(), loadError: false }));
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api,
    listAgents: async () => ({ agents: [{ id: "agent-1", name: "Test agent", status: "active" }] }),
    v2Datasets: async () => { if (fixture.loadError) throw new Error("dataset read failed"); return { datasets: fixture.datasets }; },
    v2Evaluators: async () => ({ evaluators: [], builtin_count: 0 }),
    v2CreateRun: fixture.submit,
  } };
});
beforeAll(async () => {
  Element.prototype.scrollIntoView = () => undefined;
  await i18next.use(initReactI18next).init({ lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
// the environment of these tests has its `judge` model role chosen (the cases without one are below)
const ROLE_JUDGE = "modelgw.glm-5.3";
const OTHER_JUDGE = "modelgw.kimi-k3";
beforeEach(() => { resetModelDefaultsForTests({ judge: ROLE_JUDGE }); fixture.submit.mockReset(); fixture.submit.mockResolvedValue({ id: "run-new" }); fixture.loadError = false; });
afterEach(cleanup);

function dataset(size: number, id = "ds-1"): V2Dataset {
  return { id, name: id, kind: "predefined", locale: "zh-CN", description: "", item_count: size,
    items: Array.from({ length: size }, (_, i) => ({ scenario_id: `case-${i + 1}`, turns: [{ input: `Question ${i + 1}`, expected_response: "Expected" }] })),
    item_splits: Array.from({ length: size }, () => "tuning"), split_counts: { tuning: size, held_out: 0 },
    cloud: null, has_ground_truth: true, created_at: null, revision: 1 };
}
async function mount() {
  render(<MemoryRouter initialEntries={["/v2/eval/tasks?view=new&agent=agent-1&dataset=ds-1"]}><TaskWizard /></MemoryRouter>);
  fireEvent.change(await screen.findByTestId("v2-task-name"), { target: { value: "Preview regression" } });
  return within(await screen.findByTestId("v2-task-dataset-preview"));
}
async function select(testId: string, label: string | RegExp) {
  fireEvent.click(screen.getByTestId(testId));
  fireEvent.click(await screen.findByRole("option", { name: label }));
}
/** Step 2 and send. `judge`: the model the judge picker must show first. The picker takes
 *  the role's model in an effect, once the form and the roles are both there, so a run that
 *  is to carry it is sent when the picker shows it, not as soon as the button exists. */
async function submit(judge?: string) {
  fireEvent.click(screen.getByTestId("v2-task-next"));
  const send = await screen.findByTestId("v2-task-submit");
  if (judge) await waitFor(() => expect(screen.getByTestId("v2-task-judge-model").textContent).toContain(judge));
  fireEvent.click(send);
  await waitFor(() => expect(fixture.submit).toHaveBeenCalledTimes(1));
  return fixture.submit.mock.calls[0][0];
}

describe("TaskWizard dataset split preview", () => {
  it.each([5, 8])("shows every scenario for a %i-item dataset and uses that count at submission", async (size) => {
    fixture.datasets = [dataset(size)];
    const preview = await mount();
    expect(preview.getAllByText(/^Question /)).toHaveLength(size);
    expect(screen.getByTestId("v2-task-preview-range").textContent).toContain(`显示第 1–${size} 个`);
    expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain(`本次将评估 ${size} 个场景`);
    fireEvent.click(screen.getByTestId("v2-task-next"));
    expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain(`本次将评估 ${size} 个场景`);
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    await waitFor(() => expect(fixture.submit).toHaveBeenCalledTimes(1));
    expect(fixture.submit.mock.calls[0][0]).toMatchObject({ dataset_id: "ds-1" });
    expect(fixture.submit.mock.calls[0][0]).not.toHaveProperty("split");
    expect(fixture.submit.mock.calls[0][0]).not.toHaveProperty("items");
  });

  it("uses server-resolved splits even when raw scenarios omit split, and resets the page", async () => {
    const ds = dataset(22);
    ds.item_splits = ds.items.map((_, i) => i % 2 ? "held_out" : "tuning");
    fixture.datasets = [ds, dataset(5, "ds-2")];
    await mount();
    fireEvent.click(screen.getByTestId("v2-task-preview-pages-next"));
    expect(screen.getByTestId("v2-task-preview-range").textContent).toContain("11–20");
    await select("v2-task-split", zh.v2.tasks.splitOption.held_out);
    const preview = within(screen.getByTestId("v2-task-dataset-preview"));
    expect(preview.getByText("Question 2")).toBeTruthy();
    expect(preview.queryByText("Question 1")).toBeNull();
    expect(screen.getByTestId("v2-task-preview-range").textContent).toContain("1–10");
    expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain("11 个场景");
    fireEvent.click(screen.getByTestId("v2-task-preview-pages-next"));
    expect(preview.getAllByText(/^Question /)).toHaveLength(1);
    expect(preview.getByText("Question 22")).toBeTruthy();
    await select("v2-task-split", zh.v2.tasks.splitOption.tuning);
    expect(preview.getByText("Question 1")).toBeTruthy();
    expect(preview.queryByText("Question 2")).toBeNull();
    await select("v2-task-dataset", /^ds-2/);
    expect(screen.getByTestId("v2-task-preview-range").textContent).toContain("1–5");
  });

  it("paging the held-out preview never changes the selected request scope", async () => {
    const ds = dataset(22); ds.item_splits = ds.items.map(() => "held_out"); fixture.datasets = [ds];
    await mount();
    await select("v2-task-split", zh.v2.tasks.splitOption.held_out);
    fireEvent.click(screen.getByTestId("v2-task-preview-pages-next"));
    const payload = await submit(ROLE_JUDGE);
    expect(payload).toEqual({ agent_id: "agent-1", name: "Preview regression", description: undefined, evaluators: ["Builtin.Correctness", "Builtin.Helpfulness"], dataset_id: "ds-1", split: "held_out", judge_model_id: ROLE_JUDGE });
  });

  it.each(["all", "held_out"] as const)("shows 0 without a 1–0 range and refuses an empty %s selection", async (split) => {
    fixture.datasets = [dataset(split === "all" ? 0 : 8)];
    await mount();
    if (split !== "all") await select("v2-task-split", zh.v2.tasks.splitOption[split]);
    expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain("0 个场景");
    expect(screen.getByTestId("v2-task-preview-range").textContent).toContain("0–0");
    expect(screen.getByText(zh.v2.tasks.previewEmpty)).toBeTruthy();
    fireEvent.click(screen.getByTestId("v2-task-next"));
    expect(screen.queryByTestId("v2-task-submit")).toBeNull();
    expect(fixture.submit).not.toHaveBeenCalled();
  });

  it("does not guess missing or incomplete server split metadata", async () => {
    const ds = dataset(8); ds.item_splits = ["held_out"]; fixture.datasets = [ds];
    await mount(); await select("v2-task-split", zh.v2.tasks.splitOption.held_out);
    expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain(zh.v2.tasks.previewSplitUnavailable);
    expect(screen.queryByTestId("v2-task-preview-range")).toBeNull();
    fireEvent.click(screen.getByTestId("v2-task-next"));
    expect(fixture.submit).not.toHaveBeenCalled();
    await select("v2-task-split", zh.v2.tasks.splitOption.all);
    expect(within(screen.getByTestId("v2-task-dataset-preview")).getAllByText(/^Question /)).toHaveLength(8);
  });

  it("shows a dataset read failure without calling it an empty dataset", async () => {
    fixture.loadError = true; fixture.datasets = [];
    render(<MemoryRouter initialEntries={["/v2/eval/tasks?view=new&agent=agent-1&dataset=ds-1"]}><TaskWizard /></MemoryRouter>);
    expect(await screen.findByText("dataset read failed")).toBeTruthy();
    expect(screen.queryByTestId("v2-task-dataset-count")).toBeNull();
    expect(fixture.submit).not.toHaveBeenCalled();
  });

  it.each(["revision", "content", "removed"])("refreshes a changed dataset (%s) before creating a run", async (change) => {
    fixture.datasets = [dataset(8)];
    await mount();
    fireEvent.click(screen.getByTestId("v2-task-next"));
    fixture.datasets = change === "removed" ? [] : [dataset(5)];
    if (change === "revision") fixture.datasets[0].revision = 2;
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    expect(await screen.findByText(zh.v2.tasks.previewChanged)).toBeTruthy();
    expect(fixture.submit).not.toHaveBeenCalled();
    if (change !== "removed") {
      expect(screen.getByTestId("v2-task-dataset-count").textContent).toContain("5 个场景");
      expect(within(screen.getByTestId("v2-task-dataset-preview")).getAllByText(/^Question /)).toHaveLength(5);
    } else {
      expect(screen.queryByTestId("v2-task-dataset-count")).toBeNull();
    }
  });

  it("does not create a run when the submission refresh fails", async () => {
    fixture.datasets = [dataset(8)];
    await mount();
    fireEvent.click(screen.getByTestId("v2-task-next"));
    fixture.loadError = true;
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    expect(await screen.findByText("dataset read failed")).toBeTruthy();
    expect(fixture.submit).not.toHaveBeenCalled();
  });
});

describe("TaskWizard: the judge model of a run (role chosen or not × judge picked or not)", () => {
  beforeEach(() => { fixture.datasets = [dataset(5)]; ALLOWED_MODEL_IDS.splice(0, ALLOWED_MODEL_IDS.length, ROLE_JUDGE, OTHER_JUDGE); });
  afterEach(() => { ALLOWED_MODEL_IDS.splice(0, ALLOWED_MODEL_IDS.length); });
  const toStep2 = async () => { await mount(); fireEvent.click(screen.getByTestId("v2-task-next")); return screen.findByTestId("v2-task-submit"); };

  it("role chosen, nothing picked: the run is created on the role's model", async () => {
    await mount();
    expect((await submit(ROLE_JUDGE)).judge_model_id).toBe(ROLE_JUDGE);
    expect(screen.queryByText(zh.v2.tasks.errJudgeModel)).toBeNull();
  });

  it("a field changed as the roles' models arrive does not undo them", async () => {
    // The first page of a session: the form is open while the roles' models are still being
    // read. When they arrive the pickers take them in a later render (an effect, then a
    // state update). A field changed between the effect and that render is written by a
    // handler that still holds the form as it was before.
    resetModelDefaultsForTests();
    let arrive: (answer: unknown) => void = () => undefined;
    vi.spyOn(api, "modelDefaults").mockReturnValue(new Promise((resolve) => { arrive = resolve; }) as never);
    // changes the name in the same round of effects in which the wizard learns the models
    function ChangesAFieldAsTheyArrive() {
      const defaults = useModelDefaults();
      useEffect(() => {
        if (defaults) fireEvent.change(screen.getByTestId("v2-task-name"), { target: { value: "Preview regression" } });
      }, [defaults]);
      return null;
    }
    render(
      <MemoryRouter initialEntries={["/v2/eval/tasks?view=new&agent=agent-1&dataset=ds-1"]}>
        <TaskWizard />
        <ChangesAFieldAsTheyArrive />
      </MemoryRouter>,
    );
    await screen.findByTestId("v2-task-dataset-preview");
    await act(async () => { arrive({ roles: [{ role: "judge", model_id: ROLE_JUDGE }] }); });
    const payload = await submit(ROLE_JUDGE);
    expect(payload).toMatchObject({ name: "Preview regression", judge_model_id: ROLE_JUDGE });
  });

  it("role chosen, another model picked: the run is created on the picked model", async () => {
    await toStep2();
    await select("v2-task-judge-model", OTHER_JUDGE);
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    await waitFor(() => expect(fixture.submit).toHaveBeenCalledTimes(1));
    expect(fixture.submit.mock.calls[0][0].judge_model_id).toBe(OTHER_JUDGE);
  });

  it("role not chosen, a model picked: the run is created on the picked model", async () => {
    resetModelDefaultsForTests({});
    await toStep2();
    await select("v2-task-judge-model", OTHER_JUDGE);
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    await waitFor(() => expect(fixture.submit).toHaveBeenCalledTimes(1));
    expect(fixture.submit.mock.calls[0][0].judge_model_id).toBe(OTHER_JUDGE);
  });

  it("role not chosen, nothing picked: the page asks for a judge model and sends no request", async () => {
    resetModelDefaultsForTests({});
    const button = await toStep2();
    // the field says the role has no model and is marked required before anything is pressed
    expect(screen.getByText(zh.v2.tasks.judgeModelHintUnset)).toBeTruthy();
    expect(screen.queryByText(zh.v2.tasks.judgeModelHint)).toBeNull();
    expect(screen.getByText(zh.v2.tasks.judgeModel).querySelector(".req")).not.toBeNull();
    fireEvent.click(button);
    expect(await screen.findByText(zh.v2.tasks.errJudgeModel)).toBeTruthy();
    expect(fixture.submit).not.toHaveBeenCalled();
    // … and picking one is the way out
    await select("v2-task-judge-model", ROLE_JUDGE);
    fireEvent.click(screen.getByTestId("v2-task-submit"));
    await waitFor(() => expect(fixture.submit).toHaveBeenCalledTimes(1));
    expect(fixture.submit.mock.calls[0][0].judge_model_id).toBe(ROLE_JUDGE);
  });

  it("role not chosen, an analysis (no judge picker): the page points at the role and sends no request", async () => {
    resetModelDefaultsForTests({});
    await mount();
    fireEvent.click(screen.getByTestId("v2-task-mode-insights"));
    fireEvent.click(screen.getByTestId("v2-task-next"));
    fireEvent.click(await screen.findByTestId("v2-task-submit"));
    expect(await screen.findByText(zh.v2.tasks.errJudgeRole)).toBeTruthy();
    expect(screen.queryByTestId("v2-task-judge-model")).toBeNull();
    expect(fixture.submit).not.toHaveBeenCalled();
  });

  it("never sends an empty judge: evaluators that call no judge of the run are submitted without the field", async () => {
    resetModelDefaultsForTests({});
    render(<MemoryRouter initialEntries={["/v2/eval/tasks?view=new&agent=agent-1&dataset=ds-1&evaluators=Builtin.TrajectoryExactOrderMatch"]}><TaskWizard /></MemoryRouter>);
    fireEvent.change(await screen.findByTestId("v2-task-name"), { target: { value: "Trajectory only" } });
    await screen.findByTestId("v2-task-dataset-preview");
    const payload = await submit();
    expect(payload.evaluators).toEqual(["Builtin.TrajectoryExactOrderMatch"]);
    expect(payload).not.toHaveProperty("judge_model_id");
  });
});

describe("TaskWizard: a member's evaluation covers their own conversations", () => {
  const member: AuthContextValue = {
    authRequired: true, username: "eva", userId: "u-eva", role: "member", email: null, accountExpiresAt: null,
    isAdmin: false, can: (permission) => permission === "eval.run", logout: async () => undefined,
  };
  function open(auth?: AuthContextValue) {
    const page = <MemoryRouter initialEntries={["/v2/eval/tasks?view=new&agent=agent-1"]}><TaskWizard /></MemoryRouter>;
    render(auth ? <AuthContext.Provider value={auth}>{page}</AuthContext.Provider> : page);
  }

  it("says so on a passive scope and leaves the administrator-only options disabled, with the reason", async () => {
    open(member);
    fireEvent.click(await screen.findByTestId("v2-task-src-window"));
    expect(screen.getByTestId("v2-task-own-scope").textContent).toBe("这次评估只覆盖你自己开的对话。评估所有人的对话由管理员发起。");
    const logSource = screen.getByTestId("v2-task-target-cloudwatch") as HTMLButtonElement;
    expect(logSource.disabled).toBe(true);
    expect(logSource.textContent).toContain("由管理员发起");
    const online = screen.getByTestId("v2-task-strategy-continuous") as HTMLButtonElement;
    expect(online.disabled).toBe(true);
    expect(online.textContent).toContain("由管理员开启");
    // a dataset replay reads no conversation: nothing to say
    fireEvent.click(screen.getByTestId("v2-task-src-dataset"));
    expect(screen.queryByTestId("v2-task-own-scope")).toBeNull();
  });

  it("tells an administrator nothing and offers everything", async () => {
    open();
    fireEvent.click(await screen.findByTestId("v2-task-src-window"));
    expect(screen.queryByTestId("v2-task-own-scope")).toBeNull();
    expect((screen.getByTestId("v2-task-target-cloudwatch") as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByTestId("v2-task-strategy-continuous") as HTMLButtonElement).disabled).toBe(false);
  });
});
