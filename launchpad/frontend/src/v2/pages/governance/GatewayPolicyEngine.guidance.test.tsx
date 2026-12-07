// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { GatewayPolicyEngine, GovernanceGatewayDetail, PolicyEngine } from "../../../lib/api";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { GatewayDetail } from "./GatewayDetail";

/**
 * A member without the 策略 permission is not
 * offered 「打开策略引擎」 on the gateway's 策略引擎 section, which would end on the
 * no-permission page. A link is
 * offered only to somebody who may open its page (`nav.ts` `canOpen`, the rule the sidebar
 * and the route gate use), and the page is called by its sidebar name, 工具策略.
 */
let viewer = { isAdmin: false, granted: [] as string[] };
vi.mock("../../../auth/auth-context", () => ({
  useAuth: () => ({ isAdmin: viewer.isAdmin, can: (p: string) => viewer.isAdmin || viewer.granted.includes(p) }),
}));

const GATEWAY = {
  id: "gw_hr", name: "hr-gw", arn: "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:gateway/gw_hr", status: "READY", managed: true, description: "",
  url: null, authorizer_type: "CUSTOM_JWT", protocol_type: "MCP", role_arn: null, updated_at: "2026-10-28T09:00:00+08:00",
  status_reasons: [], targets: [], actions: [], actions_uncovered_targets: [], external_tools_list_command: null,
} as unknown as GovernanceGatewayDetail;
let attachment: GatewayPolicyEngine;
let engines: PolicyEngine[];
vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getGovernanceGateway: vi.fn(async () => GATEWAY),
      gatewayPolicyEngine: vi.fn(async () => attachment),
      listPolicyEngines: vi.fn(async () => ({ engines })),
    },
  };
});

beforeAll(async () => {
  Element.prototype.scrollIntoView = () => undefined;
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "zh-CN", resources: { "zh-CN": { common: zh } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

const mount = () =>
  render(
    <ToastContext.Provider value={() => undefined}>
      <MemoryRouter initialEntries={["/v2/governance?view=gateway&gateway=gw_hr&section=policy-engine"]}>
        <GatewayDetail gatewayId="gw_hr" section="policy-engine" />
      </MemoryRouter>
    </ToastContext.Provider>,
  );
const NONE: GatewayPolicyEngine = { attached: false, engine_id: null, engine_name: null, mode: null, interceptor: { attached: false } };
const PAGE = zh.nav.policy; // 工具策略

describe("gateway 策略引擎 section — where it sends a member", () => {
  it("no engine yet, a member without the 策略 permission: no link, and what is needed from whom", async () => {
    viewer = { isAdmin: false, granted: ["agents.deploy", "identity.manage", "memory.manage"] };
    attachment = NONE;
    engines = [];
    mount();
    const note = await screen.findByTestId("v2-governance-policy-engine-none");
    expect(screen.queryByTestId("v2-governance-policy-engine-open")).toBeNull();
    expect(note.textContent).toContain(`「${PAGE}」`);
    expect(note.textContent).toContain("“策略”权限");
    expect(note.textContent).toContain("管理员");
    expect(note.textContent).not.toContain("「策略」页");
  });

  it("no engine yet, a member holding the 策略 permission: the link, named like the sidebar entry", async () => {
    viewer = { isAdmin: false, granted: ["policy.manage"] };
    attachment = NONE;
    engines = [];
    mount();
    const link = await screen.findByTestId("v2-governance-policy-engine-open");
    expect(link.getAttribute("href")).toBe("/v2/policy");
    expect(link.textContent).toContain(PAGE);
    const note = screen.getByTestId("v2-governance-policy-engine-none");
    expect(note.textContent).toContain(`「${PAGE}」`);
    // the last step is not theirs — said here, not only inside the create dialog
    expect(note.textContent).toContain("附加");
    expect(note.textContent).toContain("管理员");
  });

  it("an attached engine's name is a link only for somebody who may open the page", async () => {
    attachment = { attached: true, engine_id: "pe_hr", engine_name: "hr_engine", mode: "LOG_ONLY", interceptor: { attached: true } };
    engines = [{ id: "pe_hr", name: "hr_engine", description: null, policy_count: 1, attachments: [], created_at: "2026-10-28T08:00:00+08:00" } as unknown as PolicyEngine];
    viewer = { isAdmin: false, granted: ["agents.deploy"] };
    const first = mount();
    await waitFor(() => expect(screen.getByTestId("v2-governance-policy-engine-name").textContent).toBe("hr_engine"));
    expect(screen.getByTestId("v2-governance-policy-engine-name").tagName).toBe("SPAN");
    first.unmount();
    viewer = { isAdmin: false, granted: ["policy.manage"] };
    mount();
    await waitFor(() => expect(screen.getByTestId("v2-governance-policy-engine-name").tagName).toBe("A"));
  });
});
