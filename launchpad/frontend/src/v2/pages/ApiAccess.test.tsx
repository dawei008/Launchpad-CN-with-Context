// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "../../auth/auth-context";
import { browserNavigation } from "../../auth/AuthGate";
import { ApiError, apiAccessApi, type ApiCredentialInfo, type ApiCredentialList, type Workspace } from "../../lib/api";
import en from "../../locales/en/common.json";
import { WorkspaceContext } from "../../workspace/workspace-context";
import { ToastContext } from "../hooks";
import { V2ApiAccess } from "./ApiAccess";
import { errorText, isWholeBindCode, isWholeCode, tidyBindCode, tidyCode } from "./apiAccess/common";

/**
 * API 访问: the credential list, the pairing confirmation and the one-time display
 * (`docs/cn/interfaces/api-access.md` §5). What these tests hold on to is what the page is
 * for: a person sees enough to refuse a request that is not theirs, nothing is confirmed
 * by opening an address, confirming leaves for the password page (a navigation), and the
 * credential is fetched once and never put anywhere but the page.
 */
const WS = { id: "teaching", name: "Teaching" } as Workspace;
const POLICY = { ttl_seconds: 7 * 86400, idle_seconds: 3 * 86400, max_per_user: 10, calls_per_minute: 60 };
const ROW: ApiCredentialInfo = {
  id: "c-1", name: "analysis notebook", prefix: "lpat_ab12…", origin: "pairing", client_host: "build-box-3",
  workspace_id: "teaching", user_id: "u-1", username: "ada",
  created_at: "2026-12-01T02:00:00+08:00", last_used_at: "2026-12-01T03:00:00+08:00",
  expires_at: "2026-12-08T02:00:00+08:00", idle_expires_at: "2026-12-04T03:00:00+08:00",
};
const LIST: ApiCredentialList = { credentials: [ROW], available: true, reason: null, policy: POLICY };
const PAIRING = {
  user_code: "BCDF-GHJK", client_name: "lpapi 1.0", client_host: "build-box-3",
  requested_at: "2026-12-01T02:00:00+08:00", expires_at: "2026-12-01T02:10:00+08:00",
  credential_ttl_seconds: 7 * 86400,
};

const toasts: string[] = [];

function open(at: string, { admin = false, workspace = WS as Workspace | null } = {}) {
  return render(
    <AuthContext.Provider
      value={{
        authRequired: true, username: "ada", userId: "u-1", role: admin ? "admin" : "member", email: null,
        accountExpiresAt: null, isAdmin: admin, can: () => admin, logout: async () => undefined,
      }}
    >
      <WorkspaceContext.Provider
        value={{ workspaces: [WS], current: workspace, allWorkspaces: admin, select: () => undefined, refresh: async () => undefined }}
      >
        <ToastContext.Provider value={(_tone, text) => void toasts.push(text)}>
          <MemoryRouter initialEntries={[at]}>
            <V2ApiAccess />
          </MemoryRouter>
        </ToastContext.Provider>
      </WorkspaceContext.Provider>
    </AuthContext.Provider>,
  );
}

beforeAll(async () => {
  await i18next.use(initReactI18next).init({ lng: "en", resources: { en: { common: en } }, defaultNS: "common", interpolation: { escapeValue: false } });
});
beforeEach(() => {
  toasts.length = 0;
  vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("the credential list", () => {
  it("says which machine, when paired and when last used — never the credential, never a source address", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue(LIST);
    open("/v2/api-access");
    const table = await screen.findByTestId("v2-api-access-table");
    await waitFor(() => expect(table.textContent).toContain("analysis notebook"));
    const text = table.textContent ?? "";
    for (const shown of ["lpat_ab12…", "A program was paired", "build-box-3", "Teaching",
      "2026-12-01 02:00:00", "2026-12-01 03:00:00", "2026-12-08 02:00:00", "2026-12-04 03:00:00"]) {
      expect(text).toContain(shown);
    }
    expect(text).toContain("as reported by the program"); // the machine name is a claim
    // behind the load balancer the address a request came from is the balancer's: not shown
    expect(text).not.toMatch(/Requested from|\d+\.\d+\.\d+\.\d+/);
    // where the credentials are listed, said outright: signing out of the console ends them
    expect(screen.getByTestId("v2-api-access-signout-note").textContent).toContain(
      "Signing out of the console revokes all of your access credentials");
    const rules = screen.getByTestId("v2-api-access-rules").textContent ?? "";
    expect(rules).toContain("7 days");
    expect(rules).toContain("3 days");
    expect(rules).toContain("60 calls a minute");
    expect(rules).toContain("Signing out");
  });

  it("revokes one after a confirmation, and all of one's own with one click", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue(LIST);
    const remove = vi.spyOn(apiAccessApi, "remove").mockResolvedValue({ deleted: true, credential_id: "c-1" });
    const removeAll = vi.spyOn(apiAccessApi, "removeAll").mockResolvedValue({ deleted: 1 });
    open("/v2/api-access");
    fireEvent.click(await screen.findByTestId("v2-api-access-revoke-c-1"));
    expect(remove).not.toHaveBeenCalled(); // asked first
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(remove).toHaveBeenCalledWith("c-1"));
    fireEvent.click(screen.getByTestId("v2-api-access-revoke-all"));
    expect(screen.getByTestId("v2-confirm").textContent).toContain("1 credential(s)");
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(removeAll).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(toasts).toContain("1 credential(s) revoked"));
  });

  it("asking for one leaves for the password page with the name and the current workspace", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue({ ...LIST, credentials: [] });
    const request = vi.spyOn(apiAccessApi, "request").mockResolvedValue({ redirect: "https://idp.test/auth?x=1" });
    open("/v2/api-access");
    fireEvent.click(await screen.findByTestId("v2-api-access-new"));
    const submit = screen.getByTestId("v2-api-access-create-submit") as HTMLButtonElement;
    expect(submit.disabled).toBe(true); // a name first
    fireEvent.change(screen.getByTestId("v2-api-access-create-name"), { target: { value: " notebook " } });
    expect(screen.getByTestId("v2-api-access-create").textContent).toContain("password again");
    fireEvent.click(submit);
    await waitFor(() => expect(request).toHaveBeenCalledWith("notebook", "teaching"));
    await waitFor(() => expect(browserNavigation.assign).toHaveBeenCalledWith("https://idp.test/auth?x=1"));
  });

  it("a refusal stays on the page, in the page's own words", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue({ ...LIST, credentials: [] });
    vi.spyOn(apiAccessApi, "request").mockRejectedValue(new ApiError("api_access.too_many", "raw", null));
    open("/v2/api-access");
    fireEvent.click(await screen.findByTestId("v2-api-access-new"));
    fireEvent.change(screen.getByTestId("v2-api-access-create-name"), { target: { value: "x" } });
    fireEvent.click(screen.getByTestId("v2-api-access-create-submit"));
    await waitFor(() => expect(screen.getByTestId("v2-api-access-create").textContent).toContain("Revoke one first"));
    expect(browserNavigation.assign).not.toHaveBeenCalled();
  });

  it("the built-in administrator is told why there is nothing to ask for", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue({ credentials: [], available: false, reason: "no_identity", policy: POLICY });
    open("/v2/api-access", { admin: true });
    expect((await screen.findByTestId("v2-api-access-unavailable")).textContent).toContain("built-in administrator");
    expect(screen.queryByTestId("v2-api-access-new")).toBeNull();
    expect(screen.queryByTestId("v2-api-access-revoke-all")).toBeNull();
  });

  it("an administrator may look at everyone's; revoke-all stays about one's own", async () => {
    const list = vi.spyOn(apiAccessApi, "list").mockResolvedValue(LIST);
    open("/v2/api-access", { admin: true });
    await screen.findByTestId("v2-api-access-revoke-c-1");
    expect(list).toHaveBeenLastCalledWith(false);
    fireEvent.click(screen.getByRole("radio", { name: "Everyone's" }));
    await waitFor(() => expect(list).toHaveBeenLastCalledWith(true));
    await waitFor(() => expect((screen.getByTestId("v2-api-access-revoke-all") as HTMLButtonElement).disabled).toBe(true));
    expect(screen.getByTestId("v2-api-access-table").textContent).toContain("ada");
  });

  it("a member has no switch to everyone's", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue(LIST);
    open("/v2/api-access");
    await screen.findByTestId("v2-api-access-revoke-c-1");
    expect(screen.queryByRole("radio")).toBeNull();
  });
});

describe("confirming a program", () => {
  it("a code in the address is looked up, shown with the warning, and NOT confirmed", async () => {
    const pairing = vi.spyOn(apiAccessApi, "pairing").mockResolvedValue(PAIRING);
    const approve = vi.spyOn(apiAccessApi, "approve");
    open("/v2/api-access?view=pair&code=bcdf-ghjk");
    const details = await screen.findByTestId("v2-api-pair-details");
    expect(pairing).toHaveBeenCalledWith("BCDF-GHJK");
    expect(screen.getByTestId("v2-api-pair-usercode").textContent).toBe("BCDF-GHJK");
    const text = details.textContent ?? "";
    for (const shown of ["lpapi 1.0", "build-box-3", "2026-12-01 02:00:00", "Teaching"]) {
      expect(text).toContain(shown);
    }
    expect(text).not.toMatch(/Requested from|\d+\.\d+\.\d+\.\d+/); // no source address
    expect(text).toContain("as it reports itself"); // claims are labelled as claims
    const warning = screen.getByTestId("v2-api-pair-warning").textContent ?? "";
    expect(warning).toContain("If somebody sent you this link or this code, decline");
    expect(warning).toContain("up to 7 days");
    expect(approve).not.toHaveBeenCalled();
    expect(browserNavigation.assign).not.toHaveBeenCalled();
  });

  it("the button works only after the tick, and then leaves for the password page", async () => {
    vi.spyOn(apiAccessApi, "pairing").mockResolvedValue(PAIRING);
    const approve = vi.spyOn(apiAccessApi, "approve").mockResolvedValue({ redirect: "https://idp.test/auth?y=2" });
    open("/v2/api-access?view=pair&code=BCDF-GHJK");
    const confirm = (await screen.findByTestId("v2-api-pair-confirm")) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.click(confirm);
    expect(approve).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("v2-api-pair-tick"));
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(approve).toHaveBeenCalledWith("BCDF-GHJK", "teaching"));
    await waitFor(() => expect(browserNavigation.assign).toHaveBeenCalledWith("https://idp.test/auth?y=2"));
  });

  it("without a code the person types it; a wrong one is said in the page's words", async () => {
    const pairing = vi.spyOn(apiAccessApi, "pairing").mockRejectedValue(new ApiError("pairing.not_found", "raw", null));
    open("/v2/api-access?view=pair");
    const input = (await screen.findByTestId("v2-api-pair-code")) as HTMLInputElement;
    const lookUp = screen.getByTestId("v2-api-pair-lookup") as HTMLButtonElement;
    expect(pairing).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "bcdf gh" } });
    expect(input.value).toBe("BCDF-GH");
    expect(lookUp.disabled).toBe(true);
    fireEvent.change(input, { target: { value: "bcdf ghjk" } });
    expect(input.value).toBe("BCDF-GHJK");
    fireEvent.click(lookUp);
    await waitFor(() => expect(screen.getByTestId("v2-api-pair-enter").textContent).toContain("No program is waiting with this code"));
    expect(screen.queryByTestId("v2-api-pair-details")).toBeNull();
  });

  it("declining tells the program and confirms nothing", async () => {
    vi.spyOn(apiAccessApi, "pairing").mockResolvedValue(PAIRING);
    const deny = vi.spyOn(apiAccessApi, "deny").mockResolvedValue({ denied: true });
    open("/v2/api-access?view=pair&code=BCDF-GHJK");
    fireEvent.click(await screen.findByTestId("v2-api-pair-deny"));
    await waitFor(() => expect(deny).toHaveBeenCalledWith("BCDF-GHJK"));
    expect((await screen.findByTestId("v2-api-pair-denied")).textContent).toContain("Declined");
    expect(browserNavigation.assign).not.toHaveBeenCalled();
  });

  it("back from the password page: confirmed, or why not — and nothing is looked up again", async () => {
    const pairing = vi.spyOn(apiAccessApi, "pairing");
    open("/v2/api-access?view=pair&confirmed=1");
    expect((await screen.findByTestId("v2-api-pair-confirmed")).textContent).toContain("revoke it at any time");
    expect(screen.getByTestId("v2-api-pair-signout-note").textContent).toContain("Signing out of the console revokes");
    cleanup();
    open("/v2/api-access?view=pair&error=api_access.other_account");
    expect((await screen.findByTestId("v2-api-pair-error")).textContent).toContain("another account");
    cleanup();
    // the two refusals of a confirmation that was not a password entered for this request
    open("/v2/api-access?view=pair&error=api_access.password_not_entered");
    expect((await screen.findByTestId("v2-api-pair-error")).textContent).toContain("did not ask for your password");
    cleanup();
    open("/v2/api-access?view=pair&error=api_access.confirmation_replaced");
    expect((await screen.findByTestId("v2-api-pair-error")).textContent).toContain("not the confirmation under way");
    cleanup();
    open("/v2/api-access?view=pair&error=%3Cscript%3Ealert(1)%3C/script%3E");
    const strange = (await screen.findByTestId("v2-api-pair-error")).textContent ?? "";
    expect(strange).toContain("scriptalert1script"); // a made-up code is text, cut to plain characters
    expect(document.querySelector("script")).toBeNull();
    expect(pairing).not.toHaveBeenCalled();
  });

  it("no workspace selected: nothing leaves the page", async () => {
    vi.spyOn(apiAccessApi, "pairing").mockResolvedValue(PAIRING);
    const approve = vi.spyOn(apiAccessApi, "approve");
    open("/v2/api-access?view=pair&code=BCDF-GHJK", { workspace: null });
    fireEvent.click(await screen.findByTestId("v2-api-pair-tick"));
    fireEvent.click(screen.getByTestId("v2-api-pair-confirm"));
    await waitFor(() => expect(screen.getByTestId("v2-api-pair-details").textContent).toContain("Select a workspace first"));
    expect(approve).not.toHaveBeenCalled();
  });
});

describe("the one-time display", () => {
  it("collects once and shows the credential with the warning", async () => {
    const collect = vi.spyOn(apiAccessApi, "collect").mockResolvedValue({ ...ROW, origin: "console", token: "lpat_synthetic-value-for-this-test" });
    open("/v2/api-access?view=issued&confirmed=1");
    expect((await screen.findByTestId("v2-api-issued-token")).textContent).toBe("lpat_synthetic-value-for-this-test");
    expect(screen.getByTestId("v2-api-issued").textContent).toContain("shown this once");
    expect(collect).toHaveBeenCalledTimes(1);
    // not in the address, not in storage
    expect(window.location.href).not.toContain("lpat_");
    expect(JSON.stringify({ ...window.localStorage, ...window.sessionStorage })).not.toContain("lpat_");
  });

  it("nothing to collect (shown already, or never confirmed) is said, not retried", async () => {
    const collect = vi.spyOn(apiAccessApi, "collect").mockRejectedValue(new ApiError("api_access.nothing_to_collect", "raw", null));
    open("/v2/api-access?view=issued&confirmed=1");
    expect((await screen.findByTestId("v2-api-issued-nothing")).textContent).toContain("no credential to show");
    expect(collect).toHaveBeenCalledTimes(1);
  });

  it("without the confirmation mark, or with an error, nothing is collected", async () => {
    const collect = vi.spyOn(apiAccessApi, "collect");
    open("/v2/api-access?view=issued");
    await screen.findByTestId("v2-api-issued-nothing");
    cleanup();
    open("/v2/api-access?view=issued&error=api_access.reauth_cancelled");
    expect((await screen.findByTestId("v2-api-issued-error")).textContent).toContain("did not enter your password");
    expect(collect).not.toHaveBeenCalled();
  });
});

describe("helpers", () => {
  it("tidies a code as it is typed", () => {
    expect(tidyCode("bcdf-ghjk")).toBe("BCDF-GHJK");
    expect(tidyCode(" b c d f g h j k l m ")).toBe("BCDF-GHJK");
    expect(tidyCode("bc1d")).toBe("BCD");
    expect(isWholeCode("BCDF-GHJK")).toBe(true);
    expect(isWholeCode("BCDF-GHJ")).toBe(false);
  });

  it("has copy for every code the console sends back", () => {
    const t = i18next.t.bind(i18next);
    for (const code of ["pairing.not_found", "pairing.expired", "auth.rate_limited", "api_access.session_changed",
      "api_access.reauth_cancelled", "api_access.other_account", "api_access.too_many", "api_access.no_identity",
      "api_access.provider_unavailable", "auth.oidc_invalid_token", "workspace.not_found"]) {
      const text = errorText(t, code);
      expect(text).not.toContain(code);
      expect(text.length).toBeGreaterThan(20);
    }
    expect(errorText(t, "something.new")).toContain("something.new");
  });
});

/**
 * An administrator ends somebody else's
 * credential. The example program names every credential it pairs the same, so the dialog
 * says whose it is; and its owner reads on their own page who ended which one.
 */
describe("an administrator ends somebody else's credential", () => {
  const BOBS: ApiCredentialInfo = { ...ROW, id: "c-9", name: "lpapi 1.0", prefix: "lpat_zz99…", user_id: "u-2", username: "bob" };

  it("the confirmation names the owner, the credential and the machine", async () => {
    vi.spyOn(apiAccessApi, "list").mockImplementation((everyone) =>
      Promise.resolve(everyone ? { ...LIST, credentials: [ROW, BOBS] } : LIST));
    open("/v2/api-access", { admin: true });
    fireEvent.click(await screen.findByText("Everyone's"));
    fireEvent.click(await screen.findByTestId("v2-api-access-revoke-c-9"));
    const dialog = screen.getByTestId("v2-confirm").textContent ?? "";
    expect(dialog).toContain("bob");
    expect(dialog).toContain("lpapi 1.0");
    expect(dialog).toContain("lpat_zz99…");
    expect(dialog).toContain("build-box-3");
    // and that the owner will be told
    expect(dialog).toMatch(/bob will read/i);
  });

  it("one's own is still worded as one's own, with what tells it apart", async () => {
    vi.spyOn(apiAccessApi, "list").mockResolvedValue(LIST);
    open("/v2/api-access");
    fireEvent.click(await screen.findByTestId("v2-api-access-revoke-c-1"));
    const dialog = screen.getByTestId("v2-confirm").textContent ?? "";
    expect(dialog).toContain("analysis notebook");
    expect(dialog).toContain("lpat_ab12…");
    expect(dialog).not.toMatch(/will read/i);
  });

  it("the owner reads who ended which credential, and can put the note away", async () => {
    const note = { id: "n-1", name: "lpapi 1.0", prefix: "lpat_zz99…", ended_by: "carol", ended_at: "2026-12-03T10:00:00+08:00" };
    vi.spyOn(apiAccessApi, "list").mockResolvedValue({ ...LIST, credentials: [], ended_by_administrator: [note] });
    open("/v2/api-access");
    const shown = await screen.findByTestId("v2-api-access-ended-n-1");
    for (const text of ["carol", "lpapi 1.0", "lpat_zz99…", "2026-12-03 10:00:00"]) {
      expect(shown.textContent).toContain(text);
    }
    expect(shown.textContent).toMatch(/pair .* again|new credential/i);
    fireEvent.click(screen.getByTestId("v2-api-access-ended-dismiss-n-1"));
    expect(screen.queryByTestId("v2-api-access-ended-n-1")).toBeNull();
    // put away in this browser: it does not come back with the next load
    cleanup();
    open("/v2/api-access");
    await screen.findByTestId("v2-api-access-table");
    expect(screen.queryByTestId("v2-api-access-ended-n-1")).toBeNull();
  });
});

/**
 * 绑定飞书 (`docs/cn/interfaces/channels.md` §2, §3): binding the account to a sender of a
 * chat channel is not connecting a program. Its own page and code; what it shows is what the
 * console knows about a registered channel; nothing is chosen; and after the password page
 * it shows the number that goes back to the bot — and says what handing it over gives away.
 */
const BINDING = {
  code: "BCDFG-HJKLM", channel: { kind: "feishu", name: "Data helper" },
  agent: { id: "a-1", name: "sales analyst" }, workspace: { id: "teaching", name: "Teaching" },
  sender: "…st0001", requested_at: "2026-12-01T02:00:00+08:00", expires_at: "2026-12-01T02:10:00+08:00",
  credential_ttl_seconds: 7 * 86400,
};
const NUMBER = {
  number: "482913", tries: 5, expires_at: "2026-12-01T02:10:00+08:00",
  channel: { kind: "feishu", name: "Data helper" }, sender: "…st0001", credential_ttl_seconds: 7 * 86400,
};

describe("binding a Feishu sender", () => {
  it("has its own page and code, and shows what the console knows — with nothing to choose", async () => {
    const binding = vi.spyOn(apiAccessApi, "binding").mockResolvedValue(BINDING);
    const program = vi.spyOn(apiAccessApi, "pairing");
    const approve = vi.spyOn(apiAccessApi, "approveBinding");
    open("/v2/api-access?view=bind");
    fireEvent.change(screen.getByTestId("v2-api-bind-code"), { target: { value: "bcdfg hjklm" } });
    fireEvent.click(screen.getByTestId("v2-api-bind-lookup"));
    const details = await screen.findByTestId("v2-api-bind-details");
    expect(binding).toHaveBeenCalledWith("BCDFG-HJKLM");
    expect(program).not.toHaveBeenCalled(); // never the program's lookup
    expect(screen.getByTestId("v2-api-bind-usercode").textContent).toBe("BCDFG-HJKLM");
    const text = details.textContent ?? "";
    for (const shown of ["Data helper", "sales analyst", "Teaching", "…st0001", "2026-12-01 02:00:00"]) {
      expect(text).toContain(shown);
    }
    expect(text).toContain("a Feishu channel registered in this environment"); // a fact, not a claim
    expect(text).not.toContain("as it reports itself");
    expect(details.querySelector("select")).toBeNull(); // no environment to pick
    const warning = screen.getByTestId("v2-api-bind-warning").textContent ?? "";
    expect(warning).toContain("If somebody sent you this code, decline");
    expect(warning).toContain("…st0001");
    expect(warning).toContain("up to 7 days");
    expect(approve).not.toHaveBeenCalled();
  });

  it("a program's eight-letter code is not a binding code: nothing is looked up", () => {
    const binding = vi.spyOn(apiAccessApi, "binding");
    open("/v2/api-access?view=bind");
    fireEvent.change(screen.getByTestId("v2-api-bind-code"), { target: { value: "BCDF-GHJK" } });
    expect((screen.getByTestId("v2-api-bind-lookup") as HTMLButtonElement).disabled).toBe(true);
    expect(binding).not.toHaveBeenCalled();
  });

  it("confirming needs the tick, names no environment and leaves for the password page", async () => {
    vi.spyOn(apiAccessApi, "binding").mockResolvedValue(BINDING);
    const approve = vi.spyOn(apiAccessApi, "approveBinding").mockResolvedValue({ redirect: "https://idp.test/auth?z=3" });
    open("/v2/api-access?view=bind", { workspace: null }); // even with no environment selected
    fireEvent.change(screen.getByTestId("v2-api-bind-code"), { target: { value: "BCDFG-HJKLM" } });
    fireEvent.click(screen.getByTestId("v2-api-bind-lookup"));
    const confirm = (await screen.findByTestId("v2-api-bind-confirm")) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.click(screen.getByTestId("v2-api-bind-tick"));
    fireEvent.click(confirm);
    await waitFor(() => expect(approve).toHaveBeenCalledWith("BCDFG-HJKLM"));
    await waitFor(() => expect(browserNavigation.assign).toHaveBeenCalledWith("https://idp.test/auth?z=3"));
  });

  it("back from the password page: the number, to whom it goes and what it gives away", async () => {
    const number = vi.spyOn(apiAccessApi, "bindingNumber").mockResolvedValue(NUMBER);
    const binding = vi.spyOn(apiAccessApi, "binding");
    open("/v2/api-access?view=bind&confirmed=1&code=BCDFG-HJKLM");
    expect((await screen.findByTestId("v2-api-bind-number")).textContent).toBe("482913");
    expect(number).toHaveBeenCalledTimes(1);
    expect(number).toHaveBeenCalledWith("BCDFG-HJKLM");
    expect(binding).not.toHaveBeenCalled(); // nothing is looked up again
    const card = screen.getByTestId("v2-api-bind-number-card").textContent ?? "";
    expect(card).toContain("“Data helper”");
    const warning = screen.getByTestId("v2-api-bind-number-warning").textContent ?? "";
    expect(warning).toContain("Send it to the bot only, tell nobody");
    expect(warning).toContain("Feishu user …st0001 can ask as you for up to 7 days");
    expect(warning).toContain("are unbound and told so");
    expect(screen.getByTestId("v2-api-bind-signout-note").textContent).toContain("Signing out of the console");
    // the number is in the page and nowhere else
    for (const store of [window.localStorage, window.sessionStorage]) {
      for (let i = 0; i < store.length; i += 1) {
        expect(store.getItem(store.key(i) ?? "") ?? "").not.toContain("482913");
      }
    }
    expect(window.location.href).not.toContain("482913");
  });

  it("back with a refusal: why not, and no number is asked for", async () => {
    const number = vi.spyOn(apiAccessApi, "bindingNumber");
    open("/v2/api-access?view=bind&code=BCDFG-HJKLM&error=channel.no_environment_grant");
    const refused = await screen.findByTestId("v2-api-bind-error");
    expect(refused.textContent).toContain("no access to the workspace this bot answers in");
    expect(number).not.toHaveBeenCalled();
    expect(screen.queryByTestId("v2-api-bind-number")).toBeNull();
  });

  it("a number that cannot be shown any more is said, and nothing else is shown", async () => {
    vi.spyOn(apiAccessApi, "bindingNumber").mockRejectedValue(new ApiError("channel.binding_not_found", "raw", null));
    open("/v2/api-access?view=bind&confirmed=1&code=BCDFG-HJKLM");
    const card = await screen.findByTestId("v2-api-bind-number-card");
    await waitFor(() => expect(card.textContent).toContain("No binding request is waiting with this code"));
    expect(screen.queryByTestId("v2-api-bind-number")).toBeNull();
  });

  it("declining binds nothing", async () => {
    vi.spyOn(apiAccessApi, "binding").mockResolvedValue(BINDING);
    const deny = vi.spyOn(apiAccessApi, "denyBinding").mockResolvedValue({ denied: true });
    open("/v2/api-access?view=bind");
    fireEvent.change(screen.getByTestId("v2-api-bind-code"), { target: { value: "BCDFG-HJKLM" } });
    fireEvent.click(screen.getByTestId("v2-api-bind-lookup"));
    fireEvent.click(await screen.findByTestId("v2-api-bind-deny"));
    await screen.findByTestId("v2-api-bind-denied");
    expect(deny).toHaveBeenCalledWith("BCDFG-HJKLM");
    expect(browserNavigation.assign).not.toHaveBeenCalled();
  });

  it("the program's page says it is not a Feishu bot's binding and what confirming gives away", async () => {
    vi.spyOn(apiAccessApi, "pairing").mockResolvedValue(PAIRING);
    open("/v2/api-access?view=pair&code=BCDF-GHJK");
    const said = (await screen.findByTestId("v2-api-pair-not-channel")).textContent ?? "";
    expect(said).toContain("This is not a Feishu bot's binding");
    expect(said).toContain("every Agent you can see");
    expect(said).toContain("up to 7 days");
    expect(screen.getByTestId("v2-api-pair-to-bind")).toBeTruthy();
  });

  it("the list names a binding by its bot and the end of the sender's id", async () => {
    const bound: ApiCredentialInfo = {
      ...ROW, id: "c-2", name: "Data helper", origin: "channel", client_host: "…st0001",
      channel: { kind: "feishu", name: "Data helper", agent_id: "a-1", sender: "…st0001" },
    };
    vi.spyOn(apiAccessApi, "list").mockResolvedValue({ ...LIST, credentials: [bound] });
    open("/v2/api-access");
    const row = await screen.findByText("Feishu binding");
    const cell = row.closest("td")?.textContent ?? "";
    expect(cell).toContain("Data helper · Feishu user …st0001");
    expect(cell).not.toContain("reported by the program");
  });

  it("tidies a binding code as it is typed and has copy for its refusals", () => {
    expect(tidyBindCode("bcdfg hjklm")).toBe("BCDFG-HJKLM");
    expect(tidyBindCode("bcdfghjklmnp")).toBe("BCDFG-HJKLM");
    expect(isWholeBindCode("BCDFG-HJKLM")).toBe(true);
    expect(isWholeBindCode("BCDF-GHJK")).toBe(false); // a program's code
    expect(isWholeCode("BCDFG-HJKLM")).toBe(false); // and the other way round
    const t = i18next.t.bind(i18next);
    for (const code of ["channel.binding_not_found", "channel.no_environment_grant"]) {
      expect(errorText(t, code)).not.toContain(code);
    }
  });
});
