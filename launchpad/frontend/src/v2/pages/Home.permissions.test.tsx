// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, type MockInstance, vi } from "vitest";

import { AuthContext } from "../../auth/auth-context";
import { api, type AgentPermission } from "../../lib/api";
import en from "../../locales/en/common.json";
import { V2Home } from "./Home";

/**
 * A business user's workbench is the short one. The lifecycle strip and
 * the cards lead only to pages the viewer may open (`nav.ts` `canOpen`), so nothing on the
 * landing page ends on "you do not have permission".
 */
vi.mock("./home/AnnouncementBoard", () => ({ AnnouncementBoard: () => <div data-testid="board" /> }));
vi.mock("./home/ServiceHealth", () => ({ ServiceHealth: () => <div data-testid="health" /> }));
vi.mock("./home/RecentAgents", () => ({ RecentAgents: () => <div data-testid="recent-agents" /> }));
vi.mock("./videos/ModuleDemo", () => ({ ModuleDemoButton: () => null }));

function open(granted: AgentPermission[], isAdmin = false) {
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "someone", userId: "u-1", role: isAdmin ? "admin" : "member", email: null,
        accountExpiresAt: null, isAdmin, can: (permission) => isAdmin || granted.includes(permission), logout: async () => undefined,
      }}
    >
      <MemoryRouter initialEntries={["/v2"]}>
        <V2Home />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

const steps = () => [...document.querySelectorAll('[data-testid^="v2-home-step-"]')].map((a) => a.getAttribute("data-testid")!.replace("v2-home-step-", ""));
let runs: MockInstance<typeof api.listEvaluationRuns>;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
beforeEach(() => {
  vi.spyOn(api, "listAgents").mockResolvedValue({ agents: [] } as never);
  vi.spyOn(api, "getOverview").mockResolvedValue({ active_sessions: 0, eval_runs: 0, eval_pass_rate: null, registry_assets: null } as never);
  vi.spyOn(api, "overviewOnlineQuality").mockResolvedValue({ mean: null, configs: 0, scores: 0, sessions: 0, agents: 0 } as never);
  runs = vi.spyOn(api, "listEvaluationRuns").mockResolvedValue({ runs: [] } as never);
  vi.spyOn(api, "v2OnlineConfigs").mockResolvedValue({ configs: [] } as never);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("the workbench by permission", () => {
  it("a business user gets the chat step, the figures, the board and the service status — no build or evaluation card", async () => {
    open(["identity.grant"]);
    await waitFor(() => expect(api.listAgents).toHaveBeenCalled());
    expect(steps()).toEqual(["chat"]);
    expect(screen.queryByTestId("recent-agents")).toBeNull();
    expect(screen.queryByText("Recent tasks")).toBeNull();
    expect(screen.getByTestId("v2-kpi-agents")).toBeTruthy();
    expect(screen.getByTestId("board")).toBeTruthy();
    expect(screen.getByTestId("health")).toBeTruthy();
    // the card is not shown, so its list is not read either
    expect(runs).not.toHaveBeenCalled();
  });

  it("a member granted the deploy permission gets the whole strip and both cards", async () => {
    open(["identity.grant", "agents.deploy"]);
    await waitFor(() => expect(runs).toHaveBeenCalled());
    expect(steps()).toEqual(["create", "chat", "observe", "evaluate", "optimize", "govern"]);
    expect(screen.getByTestId("recent-agents")).toBeTruthy();
    expect(screen.getByText("Recent tasks")).toBeTruthy();
  });

  it("a member granted only the evaluation permission gets the steps evaluation reaches", async () => {
    open(["identity.grant", "eval.run"]);
    await waitFor(() => expect(runs).toHaveBeenCalled());
    expect(steps()).toEqual(["chat", "observe", "evaluate"]);
    expect(screen.queryByTestId("recent-agents")).toBeNull();
    expect(screen.getByText("Recent tasks")).toBeTruthy();
  });

  it("the evaluation figures say which evaluations they cover — the server names the scope", async () => {
    vi.spyOn(api, "getOverview").mockResolvedValue({ active_sessions: 0, eval_runs: 3, eval_pass_rate: 0.5, eval_scope: "own", registry_assets: null } as never);
    vi.spyOn(api, "overviewOnlineQuality").mockResolvedValue({ mean: null, configs: 0, scores: 0, sessions: 0, agents: 0, scope: "own" } as never);
    open(["identity.grant", "eval.run"]);
    await waitFor(() => expect(screen.getByTestId("v2-kpi-pass").textContent).toContain("evaluations you can open · 3 runs"));
    expect(screen.getByTestId("v2-kpi-quality").textContent).toContain("evaluations you can open · no online configs");
    cleanup();
    vi.spyOn(api, "getOverview").mockResolvedValue({ active_sessions: 0, eval_runs: 40, eval_pass_rate: 0.5, eval_scope: "environment", registry_assets: null } as never);
    vi.spyOn(api, "overviewOnlineQuality").mockResolvedValue({ mean: null, configs: 2, scores: 0, sessions: 0, agents: 0, scope: "environment" } as never);
    open([], true);
    await waitFor(() => expect(screen.getByTestId("v2-kpi-pass").textContent).toContain("whole workspace · 40 runs"));
    expect(screen.getByTestId("v2-kpi-quality").textContent).toContain("whole workspace · no scores in 24 h");
  });

  it("an administrator gets everything", async () => {
    open([], true);
    await waitFor(() => expect(runs).toHaveBeenCalled());
    expect(steps()).toHaveLength(6);
    expect(screen.getByTestId("recent-agents")).toBeTruthy();
  });
});
