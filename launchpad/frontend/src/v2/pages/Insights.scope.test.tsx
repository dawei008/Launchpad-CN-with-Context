// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, type MockInstance, vi } from "vitest";

import { AuthContext } from "../../auth/auth-context";
import { api } from "../../lib/api";
import en from "../../locales/en/common.json";
import { V2Insights } from "./Insights";

/**
 * 评估总览 is a summary over evaluations: it is built from every task the caller may open
 * (the server decides: `scope=all`) and says which evaluations that is.
 */
vi.mock("../InsightsPanel", () => ({ InsightsPanel: () => null }));
vi.mock("../ResultsView", () => ({ EvaluatorBreakdown: () => null, ResultsTable: () => null, SummaryKpis: () => null }));
vi.mock("../useEvaluatorNames", () => ({ useEvaluatorNames: () => undefined }));

function open(isAdmin: boolean) {
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "someone", userId: "u-1", role: isAdmin ? "admin" : "member", email: null,
        accountExpiresAt: null, isAdmin, can: () => true, logout: async () => undefined,
      }}
    >
      <MemoryRouter initialEntries={["/v2/eval/insights"]}>
        <V2Insights />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

let runs: MockInstance<typeof api.listEvaluationRuns>;
let online: MockInstance<typeof api.v2OnlineConfigs>;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
beforeEach(() => {
  runs = vi.spyOn(api, "listEvaluationRuns").mockResolvedValue({ runs: [], total: 0 } as never);
  online = vi.spyOn(api, "v2OnlineConfigs").mockResolvedValue({ configs: [], total: 0 } as never);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("评估总览 says which evaluations it covers", () => {
  it("a member's is over what they may open: asked with scope=all, and said so", async () => {
    open(false);
    await waitFor(() => expect(runs).toHaveBeenCalled());
    expect(runs.mock.calls[0][0]).toMatchObject({ scope: "all" });
    expect(online).toHaveBeenCalledWith("all");
    expect(screen.getByTestId("v2-insights-scope").textContent).toContain(
      "Covers the evaluations you started and those on agents you created.",
    );
  });

  it("an administrator's is the environment's, and said so", async () => {
    open(true);
    await waitFor(() => expect(runs).toHaveBeenCalled());
    expect(screen.getByTestId("v2-insights-scope").textContent).toContain("Covers every evaluation in this workspace.");
  });
});
