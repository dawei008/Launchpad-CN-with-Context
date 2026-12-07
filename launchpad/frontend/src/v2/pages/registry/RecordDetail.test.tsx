// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../../../auth/auth-context";
import type { RegistryRecordOut } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { REGISTRY_CHANGED_EVENT } from "../../registryPending";
import { RecordDetail } from "./RecordDetail";

/**
 * The registry review decision is an administrator's.
 * A member sees only 提交审批 / "Submit for approval" (DRAFT, REJECTED) and, while the record
 * is PENDING_APPROVAL, a muted 等待管理员审批 / "Waiting for administrator approval" — never
 * 批准并发布 / 拒绝 / 停用. Administrators keep every lifecycle button.
 */

let current: RegistryRecordOut;
const decisions: { action: string; version?: string }[] = [];
let refuse: Error | null = null;
let reads = 0;
const record = (status: string): RegistryRecordOut => ({
  record_id: "rec-1", name: "srv-one", description: "", type: "MCP", status,
  status_reason: null, version: "1.0.0-mcp", created_at: "2026-10-22T00:00:00Z",
  updated_at: "2026-10-22T00:00:00Z", created_by: "u-bob", created_by_name: "bob",
});

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      registryRecord: () => {
        reads += 1;
        return Promise.resolve(current);
      },
      registryAction: (_id: string, action: string, version?: string) => {
        decisions.push({ action, version });
        if (refuse) return Promise.reject(refuse);
        current = { ...current, status: action === "approve" ? "APPROVED" : "REJECTED" };
        return Promise.resolve(current);
      },
      listAgents: () => Promise.resolve({ agents: [] }),
      registryDiscoverable: () => Promise.resolve({ records: [], count: 0 }),
    },
  };
});

const auth = (over: Partial<AuthContextValue>): AuthContextValue => ({
  authRequired: true, username: "bob", userId: "u-bob", role: "member", email: null,
  accountExpiresAt: null, isAdmin: false, can: () => true, logout: async () => undefined, ...over,
});
const MEMBER = auth({});
const ADMIN = auth({ username: "root", userId: null, role: "admin", isAdmin: true });

function mount(value: AuthContextValue, status: string) {
  current = record(status);
  return render(
    <AuthContext.Provider value={value}>
      <MemoryRouter initialEntries={["/v2/registry?view=detail&id=rec-1"]}>
        <RecordDetail id="rec-1" />
      </MemoryRouter>
    </AuthContext.Provider>,
  );
}

const ready = () => waitFor(() => expect(screen.getByTestId("v2-registry-flow")).toBeTruthy());
const has = (id: string) => screen.queryByTestId(id) !== null;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(async () => {
  cleanup();
  await i18next.changeLanguage("en");
});

describe("RecordDetail lifecycle by role", () => {
  it.each(["DRAFT", "REJECTED"])("a member may only submit a %s record", async (status) => {
    mount(MEMBER, status);
    await ready();
    expect(screen.getByTestId("v2-registry-submit").textContent).toBe("Submit for approval");
    for (const id of ["v2-registry-approve", "v2-registry-reject", "v2-registry-disable"]) expect(has(id)).toBe(false);
  });

  it("a member waits on a pending record instead of approving it", async () => {
    mount(MEMBER, "PENDING_APPROVAL");
    await ready();
    expect(screen.getByTestId("v2-registry-awaiting-admin").textContent).toBe("Waiting for administrator approval");
    for (const id of ["v2-registry-submit", "v2-registry-approve", "v2-registry-reject"]) expect(has(id)).toBe(false);
  });

  it("a member cannot disable an approved record", async () => {
    mount(MEMBER, "APPROVED");
    await ready();
    expect(has("v2-registry-disable")).toBe(false);
    expect(has("v2-registry-awaiting-admin")).toBe(false);
  });

  it("an administrator keeps approve / reject / disable", async () => {
    mount(ADMIN, "PENDING_APPROVAL");
    await ready();
    expect(screen.getByTestId("v2-registry-approve").textContent).toBe("Approve & publish");
    expect(has("v2-registry-reject")).toBe(true);
    expect(has("v2-registry-awaiting-admin")).toBe(false);
    cleanup();
    mount(ADMIN, "REJECTED");
    await ready();
    expect(has("v2-registry-approve")).toBe(true);
    expect(has("v2-registry-submit")).toBe(false); // admins unchanged: REJECTED → approve
    cleanup();
    mount(ADMIN, "APPROVED");
    await ready();
    expect(has("v2-registry-disable")).toBe(true);
  });

  it("names who submits and who approves in the flow card, in both languages", async () => {
    mount(MEMBER, "DRAFT");
    await ready();
    expect(screen.getByText("Draft → Submit (member) → Approve (administrator)")).toBeTruthy();
    cleanup();
    await i18next.changeLanguage("zh-CN");
    mount(MEMBER, "PENDING_APPROVAL");
    await ready();
    expect(screen.getByText("草稿 → 提交（成员）→ 批准（管理员）")).toBeTruthy();
    expect(screen.getByTestId("v2-registry-awaiting-admin").textContent).toBe("等待管理员审批");
  });
});

describe("RecordDetail decisions refresh the pending badge", () => {
  it.each([["approve", "v2-registry-approve"], ["reject", "v2-registry-reject"]])(
    "an administrator's %s tells the shell to re-read the pending count",
    async (_action, testId) => {
      const seen = vi.fn();
      window.addEventListener(REGISTRY_CHANGED_EVENT, seen);
      try {
        mount(ADMIN, "PENDING_APPROVAL");
        await ready();
        expect(seen).not.toHaveBeenCalled();
        fireEvent.click(screen.getByTestId(testId));
        await waitFor(() => expect(seen).toHaveBeenCalledTimes(1));
      } finally {
        window.removeEventListener(REGISTRY_CHANGED_EVENT, seen);
      }
    },
  );
});

describe("a decision is on the version the page shows", () => {
  beforeEach(() => {
    decisions.length = 0;
    refuse = null;
  });

  it("sends the record version with the decision", async () => {
    mount(ADMIN, "PENDING_APPROVAL");
    await ready();
    fireEvent.click(screen.getByTestId("v2-registry-approve"));
    await waitFor(() => expect(decisions).toEqual([{ action: "approve", version: "1.0.0-mcp" }]));
  });

  it("reads the record again when the decision is refused because it was edited", async () => {
    mount(ADMIN, "PENDING_APPROVAL");
    await ready();
    // the creator edited it after this page was opened: the server refuses and the page
    // must show what the record is now, so the next decision is on that
    refuse = new Error("registry.record_changed");
    current = { ...current, version: "1.1.0-mcp" };
    const before = reads;
    fireEvent.click(screen.getByTestId("v2-registry-approve"));
    await waitFor(() => expect(reads).toBeGreaterThan(before));
    await ready();
    refuse = null;
    await waitFor(() => expect(screen.getByTestId("v2-registry-approve").hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByTestId("v2-registry-approve"));
    await waitFor(() => expect(decisions.at(-1)).toEqual({ action: "approve", version: "1.1.0-mcp" }));
  });
});

/**
 * After 提交审批 / 批准 the record's notice does not read "submitted via launchpad
 * console" / "approved via launchpad console" in the Chinese
 * console. The backend records why a record is in its state as a fixed sentence; the page
 * says the ones it knows in the console's language and leaves any other text as written.
 */
describe("a record's status reason is said in the console's language", () => {
  const cases: [string, string, string][] = [
    ["PENDING_APPROVAL", "submitted via launchpad console", "已在控制台提交审批，等待管理员批准。"],
    ["APPROVED", "approved via launchpad console", "已由管理员在控制台批准并发布。"],
    ["REJECTED", "rejected via launchpad console", "已由管理员在控制台拒绝。修改后可以重新提交审批。"],
    ["DEPRECATED", "disabled via launchpad console", "已由管理员在控制台停用。"],
    // the reason an edit of a published record leaves
    ["DRAFT", "updated — awaiting review", "内容已修改，记录回到草稿。重新提交审批并获批准后，新内容才会发布。"],
    [
      "PENDING_APPROVAL",
      "refreshed from the gateway's tool list · awaiting administrator approval",
      "已按网关现在的工具列表刷新，等待管理员批准。",
    ],
  ];
  it.each(cases)("%s: %s", async (status, reason, said) => {
    await i18next.changeLanguage("zh-CN");
    current = { ...record(status), status_reason: reason };
    render(
      <AuthContext.Provider value={MEMBER}>
        <MemoryRouter initialEntries={["/v2/registry?view=detail&id=rec-1"]}>
          <RecordDetail id="rec-1" />
        </MemoryRouter>
      </AuthContext.Provider>,
    );
    const note = await screen.findByTestId("v2-registry-status-reason");
    expect(note.textContent).toBe(said);
    expect(note.textContent).not.toContain("launchpad console");
    expect(note.textContent).not.toMatch(/[A-Za-z]{3,}/);
  });

  it("a platform target's origin is said too, and an unknown reason stays as written", async () => {
    await i18next.changeLanguage("zh-CN");
    current = { ...record("APPROVED"), status_reason: "platform gateway target · system-owned · auto-approved by bootstrap/sync-defaults" };
    const first = render(
      <AuthContext.Provider value={MEMBER}>
        <MemoryRouter initialEntries={["/v2/registry?view=detail&id=rec-1"]}>
          <RecordDetail id="rec-1" />
        </MemoryRouter>
      </AuthContext.Provider>,
    );
    expect((await screen.findByTestId("v2-registry-status-reason")).textContent).toContain("平台网关目标");
    first.unmount();
    current = { ...record("REJECTED"), status_reason: "the tool description names a customer" };
    render(
      <AuthContext.Provider value={MEMBER}>
        <MemoryRouter initialEntries={["/v2/registry?view=detail&id=rec-1"]}>
          <RecordDetail id="rec-1" />
        </MemoryRouter>
      </AuthContext.Provider>,
    );
    expect((await screen.findByTestId("v2-registry-status-reason")).textContent).toBe("the tool description names a customer");
  });
});

/**
 * A skill whose SKILL.md says 0.1.0 is not listed as version 「1.0.0-skill」, which is
 * the catalogue's own number for the record. A skill
 * record shows the version its package states, and the record's number under its own name.
 */
describe("a skill record shows the version its package states", () => {
  const skill = (version?: string): RegistryRecordOut => ({
    ...record("APPROVED"), type: "AGENT_SKILLS", name: "notice-rewriter", version: "1.0.0-skill",
    descriptors: { agentSkills: {
      skillMd: { inlineContent: "---\nname: notice-rewriter\n---\nbody" },
      skillDefinition: { inlineContent: JSON.stringify({ name: "notice-rewriter", path: "s3://b/skills/notice-rewriter/", ...(version ? { version } : {}) }) },
    } },
  });

  it("the package's version as the skill's version, the record's number beside it", async () => {
    await i18next.changeLanguage("zh-CN");
    current = skill("0.1.0");
    render(
      <AuthContext.Provider value={MEMBER}>
        <MemoryRouter initialEntries={["/v2/registry?view=detail&id=rec-1"]}>
          <RecordDetail id="rec-1" />
        </MemoryRouter>
      </AuthContext.Provider>,
    );
    expect((await screen.findByTestId("v2-registry-skill-version")).textContent).toBe("0.1.0");
    expect(screen.getByTestId("v2-registry-record-version").textContent).toBe("1.0.0-skill");
    expect(document.body.textContent).toContain("技能版本");
    expect(document.body.textContent).toContain("记录版本");
  });

  it("a record that is not a skill keeps its one version", async () => {
    mount(MEMBER, "APPROVED");
    await ready();
    expect(screen.queryByTestId("v2-registry-skill-version")).toBeNull();
    expect(screen.getByTestId("v2-registry-record-version").textContent).toBe("1.0.0-mcp");
  });
});
