// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { EvalPlanOperation } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { V2ToastProvider } from "../../ui";
import { NextStepsCard } from "./NextSteps";

const create = vi.hoisted(() => vi.fn());

vi.mock("../../../auth/auth-context", () => ({ useAuth: () => ({ isAdmin: false, can: () => true }) }));
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getAgent: () => Promise.resolve({ id: "agent-a", name: "aftersales", status: "active" }),
      listEvaluationRuns: () => Promise.resolve([]),
      createEvaluationRun: create,
    },
  };
});
// the notice about whose questions are replayed asks the backend; it is not what is under test
vi.mock("../../ReplayIdentityNotice", () => ({ ReplayIdentityNotice: () => null }));

const operation = {
  id: "op-1", dataset_id: "ds-1",
  resources: [
    { kind: "dataset", name: "售后黄金测试", status: "ready", result: { dataset_id: "ds-1", item_count: 6 } },
    { kind: "evaluator", name: "answers the refund question", status: "ready", result: { evaluator_id: "ev-1" } },
  ],
} as unknown as EvalPlanOperation;
const deployed = { agentId: "agent-a", agentName: "aftersales", agentStatus: "active", jobStatus: "succeeded" };

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  create.mockReset();
  create.mockImplementation((body: { name?: string }) => Promise.resolve({ id: "run-1", name: body.name ?? null, status: "queued", scores: [], evaluators: [], session_ids: [] }));
});
afterEach(cleanup);

describe("the run the plan's one-click start submits", () => {
  it("has a name: the dataset it runs on and the day", async () => {
    render(
      <MemoryRouter>
        <V2ToastProvider>
          <NextStepsCard operation={operation} deployed={deployed} />
        </V2ToastProvider>
      </MemoryRouter>,
    );
    const start = await screen.findByTestId("v2-evalplan-next-start-run");
    await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(start);
    fireEvent.click(await screen.findByTestId("v2-confirm-ok"));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    const body = create.mock.calls[0][0];
    expect(body.name).toMatch(/^售后黄金测试 · \d\d-\d\d$/);
    expect(body).toMatchObject({ agent_id: "agent-a", dataset_id: "ds-1", evaluators: ["ev-1"] });
  });
});
