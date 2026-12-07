// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../auth/auth-context";
import { ToastContext } from "../hooks";
import { type AgentInfo, ApiError } from "../../lib/api";
import en from "../../locales/en/common.json";
import { V2Agents } from "./Agents";

/**
 * The Agent detail mirrors the server's creator-or-admin gate on
 * redeploy / delete (`require_agent_creator`, 403 `agent.forbidden`) the way the canary /
 * dataset / evaluator pages do: a member who holds the permissions but
 * did not create the agent sees 删除 / 编辑 disabled with the creator-only hint and an
 * `Alert` naming the creator; the creator and administrators see them enabled; a NULL-creator
 * agent is an administrator's.
 */

let agent: AgentInfo;
// `getAgent` answers from `agent` until a test makes it reject (the agent was deleted)
let getAgentError: Error | null = null;
const base: AgentInfo = {
  id: "a1", name: "demo", method: "zip_runtime", status: "active", arn: null, resource_id: null,
  version: null, created_by: "u-ada", created_by_name: "ada", error: null, spec: {},
  invoke_capability: { eligible: false, reason: null, reason_code: null },
} as AgentInfo;

// what `agentVersions` answers (no rows unless a test sets them)
const NO_VERSIONS = { kind: "runtime", resource_id: "", versions: [], endpoints: [], latest_version: null,
  ledger_version: null, canary_endpoints: [] };
let versions: Record<string, unknown> = NO_VERSIONS;

// `deleteAgent` answers from `deleteAgentError` when a test sets it (409 agent.in_use)
let deleteAgentError: Error | null = null;
// a delete that is still running (the request takes a minute or two), and the deploy
// job the detail page reads
let deleteAgentPending: Promise<{ deleted: boolean }> | null = null;
let job: unknown = null;

vi.mock("../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getAgent: () => (getAgentError ? Promise.reject(getAgentError) : Promise.resolve(agent)),
      deleteAgent: () =>
        deleteAgentPending ?? (deleteAgentError ? Promise.reject(deleteAgentError) : Promise.resolve({ deleted: true })),
      getJob: () => Promise.resolve(job),
      agentVersions: () => Promise.resolve(versions),
    },
  };
});

const auth = (over: Partial<AuthContextValue>): AuthContextValue => ({
  authRequired: true, username: "bob", userId: "u-bob", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => true, logout: async () => undefined, ...over,
});

const toasts: Array<{ tone: string; text: string }> = [];

function mount(value: AuthContextValue) {
  toasts.length = 0;
  return render(
    <ToastContext.Provider value={(tone, text) => void toasts.push({ tone, text })}>
      <AuthContext.Provider value={value}>
        <MemoryRouter initialEntries={["/v2/agents?view=detail&id=a1"]}>
          <V2Agents />
        </MemoryRouter>
      </AuthContext.Provider>
    </ToastContext.Provider>,
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
afterEach(() => {
  cleanup();
  getAgentError = null;
  deleteAgentError = null;
  versions = NO_VERSIONS;
});

describe("AgentDetail delete refused by a running canary", () => {
  it("keeps the dialog open, names the canary and links to its detail page", async () => {
    agent = { ...base, created_by: null, created_by_name: null };
    deleteAgentError = new ApiError("agent.in_use", "1 Runtime canary(ies) on this agent are still running", {
      canaries: [{ id: "cn1", name: "CANARY-demo", status: "running", stage: "traffic" }],
    });
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-agent-delete"));
    await waitFor(() => expect(screen.getByTestId("v2-confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete-blocked")).toBeTruthy());
    // the dialog is still open (the delete did not happen), the reason is the 409's copy
    expect(screen.getByTestId("v2-confirm-ok")).toBeTruthy();
    expect(screen.getByTestId("v2-agent-delete-blocked").textContent).toContain("Runtime canary");
    const link = screen.getByTestId("v2-agent-delete-blocked-canary-cn1") as HTMLAnchorElement;
    expect(link.textContent).toContain("CANARY-demo");
    expect(link.textContent).toContain("Running"); // the canary status is worded
    expect(link.getAttribute("href")).toBe("/v2/eval/experiments?mode=canary&canary=cn1");
    // the 409 copy itself is the localized apiErrors entry — referrer-neutral
    expect(en.apiErrors["agent.in_use"]).toContain("canary");
    expect(en.apiErrors["agent.in_use"]).toContain("evaluation run");
    expect(en.apiErrors["agent.in_use"]).not.toContain("deleting");
    // the dialog is the message — no generic error toast above it
    expect(toasts.filter((x) => x.tone === "error")).toEqual([]);
  });
});

describe("AgentDetail delete refused by an ACTIVE evaluation run", () => {
  it("keeps the dialog open, names the run and links to the run detail page", async () => {
    agent = { ...base, created_by: null, created_by_name: null };
    deleteAgentError = new ApiError("agent.in_use", "1 evaluation run(s) on this agent are still active", {
      canaries: [],
      runs: [{ id: "run1", name: "nightly", status: "queued" }],
    });
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-agent-delete"));
    await waitFor(() => expect(screen.getByTestId("v2-confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete-blocked")).toBeTruthy());
    expect(screen.getByTestId("v2-confirm-ok")).toBeTruthy();
    expect(screen.getByTestId("v2-agent-delete-blocked").textContent).toContain("evaluation run");
    expect(screen.getByTestId("v2-agent-delete-blocked").textContent).not.toContain("Runtime canary");
    const link = screen.getByTestId("v2-agent-delete-blocked-run-run1") as HTMLAnchorElement;
    expect(link.textContent).toContain("nightly");
    expect(link.textContent).toContain("Queued"); // the run status is worded
    expect(link.getAttribute("href")).toBe("/v2/eval/tasks?view=detail&id=run1");
    // no canary-only toast above the dialog that lists the run
    expect(toasts.filter((x) => x.tone === "error")).toEqual([]);
  });

  it("still toasts an unrelated delete failure (the dialog has nothing to list)", async () => {
    agent = { ...base, created_by: null, created_by_name: null };
    deleteAgentError = new ApiError("agent.deploy_in_progress", "a deployment is in progress", {
      job_id: "j1", stage: "deploy", job_status: "running",
    });
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-agent-delete"));
    await waitFor(() => expect(screen.getByTestId("v2-confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(toasts.filter((x) => x.tone === "error")).toHaveLength(1));
    expect(screen.queryByTestId("v2-agent-delete-blocked")).toBeNull();
  });
});

describe("AgentDetail user-token carrier (Global parity, amendment 9)", () => {
  it("shows 携带用户令牌 yes / no from policy_carrier and nothing when the field is null", async () => {
    agent = { ...base, policy_carrier: true };
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-policy-carrier")).toBeTruthy());
    expect(screen.getByTestId("v2-agent-policy-carrier").textContent).toBe(en.v2.agents.policyCarrierYes);
    // there is no coverage tag
    expect(screen.queryByTestId("v2-agent-policy-coverage")).toBeNull();
    cleanup();
    agent = { ...base, policy_carrier: false };
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-policy-carrier").textContent).toBe(en.v2.agents.policyCarrierNo));
    cleanup();
    agent = { ...base, policy_carrier: null };
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-basic")).toBeTruthy());
    expect(screen.queryByTestId("v2-agent-policy-carrier")).toBeNull();
  });
});

describe("AgentDetail kb-stale notice", () => {
  it("is locatable by its testid and names the stripped knowledge base", async () => {
    agent = { ...base, kb_stale: true, last_strip: { kb_ids: ["KBGONE"], at: "2026-10-20T00:00:00Z", by: "root" } };
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    // Alert must keep `data-testid`, or this lookup fails
    await waitFor(() => expect(screen.getByTestId("v2-agent-kb-stale")).toBeTruthy());
    expect(screen.getByTestId("v2-agent-kb-stale").textContent).toContain("KBGONE");
    expect(screen.getByTestId("v2-agent-kb-stale").textContent).toContain("Re-publish");
  });
});

describe("AgentDetail Refresh after a delete", () => {
  it("replaces the stale ACTIVE view with the not-found notice when the refresh answers 404", async () => {
    agent = { ...base, created_by: null, created_by_name: null };
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete")).toBeTruthy());
    expect(screen.getByText(en.status.active)).toBeTruthy();
    // the agent is deleted elsewhere; the detail's Refresh re-reads it → 404 agent.not_found
    getAgentError = new ApiError("agent.not_found", "agent not found", null);
    fireEvent.click(screen.getByText(en.v2.common.refresh));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.getByRole("alert").textContent?.toLowerCase()).toContain("agent not found");
    expect(screen.queryByText(en.status.active)).toBeNull();
    expect(screen.queryByTestId("v2-agent-delete")).toBeNull();
  });
});

describe("AgentDetail creator-or-admin mirror", () => {
  it("disables delete / edit with the creator-only hint for a non-creator member", async () => {
    agent = { ...base };
    mount(auth({}));
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    expect((screen.getByTestId("v2-agent-edit") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("v2-agent-delete") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId("v2-agent-edit").getAttribute("title")).toBe(en.v2.common.creatorOnly);
    expect(screen.getByTestId("v2-agent-creator-only").textContent).toContain("ada");
  });

  it("keeps them enabled for the creator and for an administrator", async () => {
    agent = { ...base };
    mount(auth({ username: "ada", userId: "u-ada" }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    expect((screen.getByTestId("v2-agent-edit") as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByTestId("v2-agent-delete") as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByTestId("v2-agent-creator-only")).toBeNull();
    cleanup();
    agent = { ...base, created_by: null, created_by_name: null }; // a NULL-creator agent is an administrator's
    mount(auth({ username: "root", userId: null, role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    expect((screen.getByTestId("v2-agent-delete") as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByTestId("v2-agent-creator-only")).toBeNull();
  });

  it("treats a NULL-creator agent as an administrator's for a member", async () => {
    agent = { ...base, created_by: null, created_by_name: null };
    mount(auth({}));
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    expect((screen.getByTestId("v2-agent-edit") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId("v2-agent-creator-only")).toBeTruthy();
  });
});

/**
 * Somebody who holds "deploy" can build an Agent and may not delete it — deleting is a
 * permission of its own (`agents.delete`, users-and-ownership.md §9.2). Without it the
 * button is not simply absent: the page says what is missing and whom to ask. The rule
 * itself is the server's.
 */
describe("AgentDetail of one's own Agent without the delete permission", () => {
  const deployOnly = (permission: string) => permission === "agents.deploy";

  it("says that deleting needs its own permission and who grants it", async () => {
    agent = { ...base };
    mount(auth({ username: "ada", userId: "u-ada", can: deployOnly }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    const button = screen.getByTestId("v2-agent-delete") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.getAttribute("title")).toBe(en.v2.agents.deleteNeedsPermission);
    const note = screen.getByTestId("v2-agent-delete-needs-permission");
    expect(note.textContent).toContain(en.v2.users.perm.agents_delete);
    expect(note.textContent).toContain("agents.delete");
    expect(note.textContent).toMatch(/administrator/i);
    // editing one's own Agent needs no such permission
    expect((screen.getByTestId("v2-agent-edit") as HTMLButtonElement).disabled).toBe(false);
  });

  it("says nothing of the kind to the creator who holds it, or about somebody else's Agent", async () => {
    agent = { ...base };
    mount(auth({ username: "ada", userId: "u-ada" }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-delete")).toBeTruthy());
    expect(screen.queryByTestId("v2-agent-delete-needs-permission")).toBeNull();
    cleanup();
    mount(auth({ can: deployOnly })); // bob, who did not create it
    await waitFor(() => expect(screen.getByTestId("v2-agent-edit")).toBeTruthy());
    expect(screen.queryByTestId("v2-agent-delete")).toBeNull();
    expect(screen.queryByTestId("v2-agent-delete-needs-permission")).toBeNull();
  });

  it("never offers it for a platform preset", async () => {
    agent = { ...base, system: { key: "eval-worker" } } as AgentInfo;
    mount(auth({ username: "ada", userId: "u-ada", can: deployOnly }));
    await waitFor(() => expect(screen.getAllByText("demo").length).toBeGreaterThan(0));
    expect(screen.queryByTestId("v2-agent-delete")).toBeNull();
    expect(screen.queryByTestId("v2-agent-delete-needs-permission")).toBeNull();
  });
});

/** the 版本与端点 table reads the runtime version's status and the DEFAULT endpoint's
 *  through v2.awsStatus: never the raw AgentCore enum 「READY」 on the zh console. */
describe("AgentDetail versions and endpoints statuses", () => {
  it("words the version and endpoint statuses, the failure reason kept on hover", async () => {
    agent = { ...base, arn: "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/demo-x", resource_id: "demo-x" };
    versions = {
      kind: "runtime", resource_id: "demo-x", latest_version: "2", ledger_version: "2", canary_endpoints: [],
      versions: [{ version: "2", status: "READY", last_updated_at: null }, { version: "1", status: "CREATE_FAILED", last_updated_at: null }],
      endpoints: [{ name: "DEFAULT", live_version: "2", target_version: null, status: "UPDATING", failure_reason: "busy" }],
    };
    mount(auth({ userId: "u-ada", username: "ada" }));
    const card = await screen.findByTestId("v2-agent-versions");
    await waitFor(() => expect(card.textContent).toContain("Ready"));
    expect(card.textContent).toContain("Create failed");
    expect(card.textContent).toContain("Updating");
    for (const raw of ["READY", "CREATE_FAILED", "UPDATING"]) expect(card.textContent).not.toContain(raw);
    expect(screen.getByText("Updating").getAttribute("title")).toBe("busy");
  });
});

describe("AgentDetail deploy panel statuses", () => {
  it("names every stage state and the deploy stage's leading READY, the log left as data", async () => {
    agent = {
      ...base, status: "active", arn: "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/demo-x", resource_id: "demo-x",
      deployments: [{
        job_id: "job-12345678", status: "succeeded",
        stages: [
          { name: "generate", status: "succeeded", detail: "harness template · 14 files" },
          { name: "deploy", status: "succeeded", detail: "READY · arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/demo-x" },
          { name: "register", status: "cancelled", detail: "" },
        ],
      }],
    } as unknown as AgentInfo;
    mount(auth({ userId: "u-ada", username: "ada" }));
    const panel = await screen.findByTestId("v2-agent-deploy");
    expect(panel.textContent).toContain("Ready · arn:aws-cn:bedrock-agentcore");
    expect(panel.textContent).toContain(en.v2.agents.stage.cancelled);
    const stages = panel.querySelector(".v2-stages")?.textContent ?? "";
    for (const raw of ["READY", "SUCCEEDED", "CANCELLED", "RUNNING"]) expect(stages).not.toContain(raw);
  });
});

/** The evaluation centre's wizard has a direct entrance on the Agent's page: it carries the
 *  Agent, and it is shown to whoever may open the wizard (`eval.run`) — never for a preset. */
describe("AgentDetail entrance of the evaluation-plan wizard", () => {
  const holding = (...held: string[]) => auth({ can: (permission) => held.includes(permission) });

  it("is shown to a holder of eval.run and carries this Agent", async () => {
    agent = { ...base };
    mount(holding("eval.run"));
    const entry = await screen.findByTestId("v2-agent-eval-plan");
    expect(entry.textContent).toBe(en.evalWizard.fromAgent);
    expect(entry.getAttribute("title")).toBe(en.evalWizard.fromAgentHint);
  });

  it("is not shown without eval.run, and never for a platform preset", async () => {
    agent = { ...base };
    mount(holding("agents.deploy", "agents.delete"));
    await waitFor(() => expect(screen.getByTestId("v2-agent-basic")).toBeTruthy());
    expect(screen.queryByTestId("v2-agent-eval-plan")).toBeNull();
    cleanup();
    agent = { ...base, system: { key: "eval-worker" } } as AgentInfo;
    mount(auth({ role: "admin", isAdmin: true }));
    await waitFor(() => expect(screen.getByTestId("v2-agent-basic")).toBeTruthy());
    expect(screen.queryByTestId("v2-agent-eval-plan")).toBeNull();
  });
});

/** A system preset has nothing to edit:
 *  no edit and no delete on its detail — an administrator included — and the note
 *  links to the page where it is installed, repaired and uninstalled. */
describe("AgentDetail of a system preset", () => {
  const worker = { ...base, system: { key: "eval-worker", label: "Evaluation worker", version: "1.4.0" } } as AgentInfo;

  it("offers neither edit nor delete, and links to the system presets page", async () => {
    agent = worker;
    mount(auth({ role: "admin", isAdmin: true }));
    const link = await screen.findByTestId("v2-agent-system-page");
    expect(link.getAttribute("href")).toBe("/agents/new");
    expect(link.textContent).toBe(en.v2.agents.systemOpen);
    expect(screen.getByText(
      en.v2.agents.systemNote.replace("{{label}}", "Evaluation worker").replace("{{version}}", "1.4.0"),
    )).toBeTruthy();
    expect(screen.queryByTestId("v2-agent-edit")).toBeNull();
    expect(screen.queryByTestId("v2-agent-delete")).toBeNull();
  });

  it("a typed edit address of a preset lands on the system presets page, not on a wizard", async () => {
    agent = worker;
    const Where = () => <div data-testid="where">{useLocation().pathname}</div>;
    render(
      <ToastContext.Provider value={() => undefined}>
        <AuthContext.Provider value={auth({ role: "admin", isAdmin: true })}>
          <MemoryRouter initialEntries={["/v2/agents?view=edit&id=a1"]}>
            <Routes>
              <Route path="/v2/agents" element={<V2Agents />} />
              <Route path="*" element={<Where />} />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </ToastContext.Provider>,
    );
    expect((await screen.findByTestId("where")).textContent).toBe("/agents/new");
  });
});

/**
 * the longest step of a deployment takes about four minutes and a delete about two. Neither
 * shows a bare "running —" or a dialog standing still with its question unchanged: both
 * say what is being done, from what the backend records: the stage that is running
 * (its start time, the latest line of its own log) and, for a delete — one request with no
 * progress feed — the steps it performs, in order.
 */
describe("AgentDetail — a step that is running says what it is doing", () => {
  afterEach(() => {
    job = null;
    deleteAgentPending = null;
    vi.useRealTimers();
  });

  const deploying = (startedSecondsAgo: number): AgentInfo => ({
    ...base, status: "deploying", redeploying: true,
    deployments: [{
      id: "d2", agent_id: "a1", job_id: "j2", status: "running", started_at: null, ended_at: null,
      stages: [
        { name: "generate", status: "succeeded", detail: "harness template · 9 files" },
        { name: "package", status: "succeeded", detail: "pip+zip 21.0s · 48.2MB" },
        { name: "provision", status: "succeeded", detail: "execution role ready" },
        { name: "deploy", status: "running", detail: "",
          started_at: new Date(Date.now() - startedSecondsAgo * 1000).toISOString() },
        { name: "register", status: "pending", detail: "" },
      ],
    }],
  }) as AgentInfo;

  it("shows what the running step does, the latest thing its log says and how long it has run", async () => {
    agent = deploying(135);
    job = {
      id: "j2", type: "deploy", status: "running", error: null,
      events: [
        { ts: "2026-12-03T10:00:00+08:00", stage: "deploy", level: "info", msg: "stage started" },
        { ts: "2026-12-03T10:00:02+08:00", stage: "deploy", level: "info", msg: "runtime status: UPDATING" },
      ],
    };
    mount(auth({ userId: "u-ada", username: "ada" }));
    const line = await screen.findByTestId("v2-stage-activity-deploy");
    expect(line.textContent).toContain(en.create.stageDoing.deploy);
    // the log's own line, its status code read by its label
    expect(line.textContent).toContain(en.v2.agents.stageRuntimeStatus.replace("{{status}}", en.v2.awsStatus.UPDATING));
    expect(line.textContent).toMatch(/2 min 1\d s/);
    // a step that has not started, or has finished, keeps its own detail
    expect(screen.queryByTestId("v2-stage-activity-register")).toBeNull();
    expect(screen.queryByTestId("v2-stage-activity-package")).toBeNull();
  });

  it("falls back to the step's own description before its log says anything", async () => {
    agent = deploying(5);
    job = { id: "j2", type: "deploy", status: "running", error: null,
      events: [{ ts: "2026-12-03T10:00:00+08:00", stage: "deploy", level: "info", msg: "stage started" }] };
    mount(auth({ userId: "u-ada", username: "ada" }));
    const line = await screen.findByTestId("v2-stage-activity-deploy");
    expect(line.textContent).toContain(en.create.stageDoing.deploy);
    expect(line.textContent).not.toContain("stage started");
  });
});

/**
 * For the four minutes of a re-deploy the Chat page keeps the agent and says it cannot be
 * talked to for now. The detail page does the same: Chat and Edit stay, switched off, and
 * the page says that the agent is being re-deployed.
 */
describe("AgentDetail — a re-deploy keeps Chat and Edit, switched off, and says why", () => {
  const redeploying: AgentInfo = {
    ...base, status: "deploying", redeploying: true,
    invoke_capability: { eligible: false, reason: "agent is deploying", reason_code: "not-active" },
  } as AgentInfo;

  it("keeps both buttons, disabled, with the reason on each and in a note", async () => {
    agent = redeploying;
    mount(auth({ userId: "u-ada", username: "ada" }));
    const chat = (await screen.findByTestId("v2-agent-chat")) as HTMLButtonElement;
    expect(chat.textContent).toBe(en.v2.agents.chat);
    expect(chat.disabled).toBe(true);
    expect(chat.title).toBe(en.v2.agents.redeployingChat);
    const edit = screen.getByTestId("v2-agent-edit") as HTMLButtonElement;
    expect(edit.textContent).toBe(en.v2.common.edit);
    expect(edit.disabled).toBe(true);
    expect(edit.title).toBe(en.v2.agents.redeployingEdit);
    expect(screen.getByTestId("v2-agent-redeploying").textContent).toBe(en.v2.agents.redeployingNote);
  });

  it("gives both back when the new version is up", async () => {
    agent = { ...base, invoke_capability: { eligible: true, reason: null, reason_code: null } } as AgentInfo;
    mount(auth({ userId: "u-ada", username: "ada" }));
    const chat = (await screen.findByTestId("v2-agent-chat")) as HTMLButtonElement;
    expect(chat.disabled).toBe(false);
    expect(chat.title).toBe("");
    expect((screen.getByTestId("v2-agent-edit") as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByTestId("v2-agent-redeploying")).toBeNull();
  });

  it("a first deploy is unchanged: nothing to talk to or edit yet, and no note", async () => {
    agent = { ...redeploying, redeploying: false } as AgentInfo;
    mount(auth({ userId: "u-ada", username: "ada" }));
    await screen.findByTestId("v2-agent-delete");
    expect(screen.queryByTestId("v2-agent-chat")).toBeNull();
    expect(screen.queryByTestId("v2-agent-edit")).toBeNull();
    expect(screen.queryByTestId("v2-agent-redeploying")).toBeNull();
  });

  it("does not offer Edit to somebody who could not edit the agent anyway", async () => {
    agent = redeploying;
    mount(auth({ userId: "u-ada", username: "ada", can: (p: string) => p !== "agents.deploy" }));
    const chat = (await screen.findByTestId("v2-agent-chat")) as HTMLButtonElement;
    expect(chat.disabled).toBe(true);
    expect(screen.queryByTestId("v2-agent-edit")).toBeNull();
    // the note speaks of what this viewer has on the page
    expect(screen.getByTestId("v2-agent-redeploying").textContent).toBe(en.v2.agents.redeployingNoteChat);
  });

  it("another member's agent keeps the creator-only reason on Edit", async () => {
    agent = redeploying;
    mount(auth({ userId: "u-bob", username: "bob" }));
    const edit = (await screen.findByTestId("v2-agent-edit")) as HTMLButtonElement;
    expect(edit.disabled).toBe(true);
    expect(edit.title).toBe(en.v2.common.creatorOnly);
  });
});

describe("Agent delete — the dialog says what the delete is doing", () => {
  afterEach(() => {
    deleteAgentPending = null;
  });

  it("names the steps and counts the time while the request runs, and cannot be dismissed", async () => {
    agent = base;
    let finish!: (value: { deleted: boolean }) => void;
    deleteAgentPending = new Promise((resolve) => { finish = resolve; });
    mount(auth({ userId: "u-ada", username: "ada" }));
    fireEvent.click(await screen.findByTestId("v2-agent-delete"));
    expect(screen.queryByTestId("v2-agent-deleting")).toBeNull();
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));

    const doing = await screen.findByTestId("v2-agent-deleting");
    expect(doing.textContent).toContain(en.v2.agents.deletingBody.replace("{{name}}", "demo"));
    const ok = screen.getByTestId("v2-confirm-ok") as HTMLButtonElement;
    expect(ok.disabled).toBe(true);
    expect(ok.textContent).toBe(en.v2.agents.deleting);
    // "cancel" would only hide a delete that keeps running: it is not offered meanwhile
    const cancel = screen.getByText(en.v2.common.cancel).closest("button") as HTMLButtonElement;
    expect(cancel.disabled).toBe(true);
    fireEvent.click(cancel);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.getByTestId("v2-agent-deleting")).toBeTruthy();

    finish({ deleted: true });
    await waitFor(() => expect(toasts.some((x) => x.tone === "success")).toBe(true));
    await waitFor(() => expect(screen.queryByTestId("v2-agent-deleting")).toBeNull());
  });
});
