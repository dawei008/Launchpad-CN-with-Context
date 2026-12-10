// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import {
  api,
  ApiError,
  AUTH_ACCESS_REFUSED_EVENT,
  AUTH_UNAUTHORIZED_EVENT,
  type AuthLoginResult,
  type AuthStatus,
} from "../lib/api";
import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { useAccessWatch, useAuth } from "./auth-context";
import {
  AUTO_STARTS_MOST,
  AUTO_STARTS_WINDOW_MS,
  AuthGate,
  autoStartAllowed,
  browserNavigation,
  goesStraightToProvider,
  LOCAL_SIGN_IN_URL,
  loginErrorKey,
  ssoErrorKey,
  ssoLoginHref,
} from "./AuthGate";

/**
 * The sign-in page under unified sign-in: everyone signs in at the identity provider. A
 * console opened without a session goes straight on to the provider's sign-in (a
 * `location.replace` to `sso_login_url`) unless it has something to say first: then it shows
 * its own page with one button, a plain navigation to the same place. The built-in
 * administrator's local password form opens by its own address (`/?auth=local`) and is linked
 * only when a sign-in found the provider unusable; a refused provider sign-in comes back as
 * `/?auth_error=<code>`, and sign-out follows the provider's `logout_url`. The console has no
 * registration of its own.
 */

const SSO_LOGIN_URL = "/api/auth/oidc/login";

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en",
    fallbackLng: "en",
    resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

afterEach(async () => {
  cleanup();
  vi.restoreAllMocks();
  window.sessionStorage.clear();
  window.localStorage.removeItem(AUTO_STARTS_KEY);
  window.history.replaceState(null, "", "/");
  await i18next.changeLanguage("en");
});

const loggedOut = (sso_login_url: string | null = SSO_LOGIN_URL): AuthStatus => ({
  auth_required: true,
  authenticated: false,
  sso_login_url,
  username: null,
  user_id: null,
  role: null,
  email: null,
  account_expires_at: null,
  permissions: [],
});

const signedIn = (overrides: Partial<AuthStatus> = {}): AuthStatus => ({
  ...loggedOut(),
  authenticated: true,
  username: "ada",
  user_id: "u-ada",
  role: "member",
  email: "ada@acme-corp.com",
  ...overrides,
});

const ADMIN_LOGIN: AuthLoginResult = {
  ok: true,
  auth_required: true,
  expires_at: 1_900_000_000,
  username: "local-admin", // the built-in administrator; `admin` is a person at the provider
  user_id: null,
  role: "admin",
  email: null,
  account_expires_at: null,
  permissions: [],
};

function Console() {
  const { username, logout } = useAuth();
  return (
    <div data-testid="console">
      <span data-testid="console-user">{username}</span>
      <button
        type="button"
        data-testid="console-logout"
        onClick={() => void logout().catch(() => undefined)}
      >
        out
      </button>
    </div>
  );
}

/**
 * The sign-in page takes `auth_error` out of the address in an effect, which React runs
 * after the page is on screen. So the address is not asked in the same breath as the page:
 * it is awaited. (A test that finds the page by element alone can read the address before
 * the effect has run.)
 */
async function addressIs(pathname: string, search: string) {
  await waitFor(() => {
    expect(window.location.pathname).toBe(pathname);
    expect(window.location.search).toBe(search);
  });
}

function renderGate(status: AuthStatus, url = "/") {
  window.history.replaceState(null, "", url);
  vi.spyOn(api, "authStatus").mockResolvedValue(status);
  render(
    <AuthGate>
      <Console />
    </AuthGate>,
  );
}

/** Where the console counts its automatic starts of a sign-in, for all tabs of the browser. */
const AUTO_STARTS_KEY = "console.autoSignIns";

/** The mark the console leaves in the tab before it goes to the provider's end-session page. */
const SIGNED_OUT_MARK = "console.signedOut";

/**
 * The console's own sign-in page for somebody without a session and with nothing else to be
 * told: what the console shows when it comes back from the provider's end-session page (the
 * one case in which such a person is not sent straight on to the provider).
 */
function renderSignInPage(status: AuthStatus, url = "/") {
  window.sessionStorage.setItem(SIGNED_OUT_MARK, "1");
  vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
  renderGate(status, url);
}

/** Render the gate and wait for its first read of the session to have been answered. */
async function renderGateRead(status: AuthStatus, url = "/") {
  renderGate(status, url);
  await waitFor(() => expect(api.authStatus).toHaveBeenCalled());
}

describe("opening the console without a session goes straight to the provider's sign-in", () => {
  it("replaces the console's address by the provider sign-in, with the current page as next", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    const assign = vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
    renderGate({ ...loggedOut(), apply_url: "/api/auth/oidc/apply" }, "/v2/agents?view=detail&id=a1");
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith(
        `${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/agents?view=detail&id=a1")}`,
      ),
    );
    expect(replace).toHaveBeenCalledTimes(1);
    expect(assign).not.toHaveBeenCalled();
    // nothing of the console's sign-in page in between: the spinner stays until the page goes
    expect(screen.queryByTestId("auth-page")).toBeNull();
    expect(screen.getByTestId("v2-auth-loading").textContent).toBe(en.auth.leavingForSso);
  });

  it("does the same for another provider (the generic adapter: no applying through the console)", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    renderGate({ ...loggedOut(), apply_url: null });
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith(`${SSO_LOGIN_URL}?next=${encodeURIComponent("/")}`),
    );
  });

  it.each([
    ["a refused sign-in came back", loggedOut(), "/?auth_error=auth.oidc_denied", "auth-sso-error"],
    ["the provider could not be reached", loggedOut(), "/?auth_error=auth.oidc_unavailable", "auth-sso-error"],
    ["the account waits for approval", loggedOut(), "/?auth_error=auth.account_pending", "auth-sso-pending"],
    ["the session was ended", { ...loggedOut(), session_ended: "auth.account_disabled" }, "/", "auth-ended"],
    ["the built-in administrator's form was asked for", loggedOut(), LOCAL_SIGN_IN_URL, "auth-local-form"],
    ["no provider is configured", loggedOut(null), "/", "auth-local-form"],
  ])("stays on the console's page when %s", async (_why, status, url, shown) => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    renderGate(status, url);
    expect(await screen.findByTestId(shown)).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });

  it("stays on the console's page once after a sign-out at the provider, and says so", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    window.sessionStorage.setItem(SIGNED_OUT_MARK, "1");
    renderGate(loggedOut());
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(en.auth.ended.self);
    expect(screen.getByTestId("auth-sso-button")).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
    // the mark is read once: the next time the console is opened it goes straight on again
    expect(window.sessionStorage.getItem(SIGNED_OUT_MARK)).toBeNull();
    cleanup();
    renderGate(loggedOut());
    await waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
  });

  it("a signed-in console is not sent anywhere, and the mark of an earlier sign-out is spent", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    window.sessionStorage.setItem(SIGNED_OUT_MARK, "1");
    renderGate(signedIn());
    await screen.findByTestId("console");
    expect(replace).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(SIGNED_OUT_MARK)).toBeNull();
  });

  it("an open console whose session ends shows the page instead of leaving by itself", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn());
    render(<AuthGate><Console /></AuthGate>);
    await screen.findByTestId("console");
    status.mockResolvedValue(loggedOut()); // the cookie ran out: no reason is named
    window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    expect(await screen.findByTestId("auth-sso-button")).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });

  it("stops on the console's own page once it went to the provider by itself too often", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    const now = Date.now();
    window.localStorage.setItem(
      AUTO_STARTS_KEY,
      JSON.stringify(Array.from({ length: AUTO_STARTS_MOST }, (_, n) => now - 1_000 * n)),
    );
    renderGate(loggedOut(), "/v2/agents");
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(en.auth.ended.autoStopped);
    // the way on is the same button, by hand
    expect(screen.getByTestId("auth-sso-button").getAttribute("href")).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/agents")}`,
    );
    expect(replace).not.toHaveBeenCalled();
  });

  it("says in zh-CN why it stopped", async () => {
    await i18next.changeLanguage("zh-CN");
    vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    window.localStorage.setItem(AUTO_STARTS_KEY, JSON.stringify(Array(AUTO_STARTS_MOST).fill(Date.now())));
    renderGate(loggedOut());
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(
      "控制台一分钟里已经自动去了好几次统一登录，这次先停在这里。点下面的按钮再试；还是这样的话，请联系管理员。",
    );
  });

  it("counts every automatic start of the browser, and forgets them after the window", () => {
    const start = 1_900_000_000_000;
    for (let n = 0; n < AUTO_STARTS_MOST; n += 1) expect(autoStartAllowed(start + n)).toBe(true);
    expect(autoStartAllowed(start + AUTO_STARTS_MOST)).toBe(false);
    expect(autoStartAllowed(start + AUTO_STARTS_WINDOW_MS - 1)).toBe(false);
    // once the first ones are older than the window there is room again
    expect(autoStartAllowed(start + AUTO_STARTS_WINDOW_MS + 1)).toBe(true);
    // a stored value it does not understand is no count
    window.localStorage.setItem(AUTO_STARTS_KEY, "{not json");
    expect(autoStartAllowed(start)).toBe(true);
  });

  it("restoring a few tabs at once stays under the brake", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    for (const page of ["/v2/agents", "/v2/chat", "/v2/eval", "/v2/settings/users"]) {
      renderGate(loggedOut(), page);
      await waitFor(() => expect(replace).toHaveBeenCalledWith(`${SSO_LOGIN_URL}?next=${encodeURIComponent(page)}`));
      cleanup();
    }
    expect(replace).toHaveBeenCalledTimes(4);
  });

  it("is asked of what the first read says and of the address", () => {
    const page = { search: "" };
    expect(goesStraightToProvider(loggedOut(), page, false)).toBe(true);
    expect(goesStraightToProvider(loggedOut(), { search: "?auth=sso&x=1" }, false)).toBe(true);
    expect(goesStraightToProvider(loggedOut(), page, true)).toBe(false);
    expect(goesStraightToProvider(loggedOut(null), page, false)).toBe(false);
    expect(goesStraightToProvider(signedIn(), page, false)).toBe(false);
    expect(goesStraightToProvider({ ...loggedOut(), auth_required: false }, page, false)).toBe(false);
    expect(goesStraightToProvider({ ...loggedOut(), session_ended: "auth.session_ended" }, page, false)).toBe(false);
    expect(goesStraightToProvider(loggedOut(), { search: "?auth_error=" }, false)).toBe(false);
    expect(goesStraightToProvider(loggedOut(), { search: "?v=1&auth=local" }, false)).toBe(false);
  });
});

describe("single sign-on is the way in", () => {
  it("offers one button that navigates to the provider sign-in with the current page as next", async () => {
    renderSignInPage(loggedOut(), "/v2/agents?view=detail&id=a1");
    const button = await screen.findByTestId("auth-sso-button");
    expect(button.tagName).toBe("A"); // a navigation, never a fetch
    expect(button.textContent).toBe(en.auth.sso.signIn);
    expect(button.getAttribute("href")).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/agents?view=detail&id=a1")}`,
    );
    // the local password form is not on the page, and nothing on the page leads to it
    expect(screen.queryByTestId("auth-local-form")).toBeNull();
    expect(screen.queryByTestId("auth-local-toggle")).toBeNull();
    expect(screen.getByTestId("auth-sso").querySelectorAll("button")).toHaveLength(0);
    expect(screen.queryByLabelText(en.auth.v2.password)).toBeNull();
    expect(screen.getByTestId("auth-sso-error").textContent).toBe("");
    expect(screen.queryByTestId("auth-sso-pending")).toBeNull();
  });

  it("never carries auth_error on into next", () => {
    expect(
      ssoLoginHref(SSO_LOGIN_URL, { pathname: "/v2/chat", search: "?auth_error=auth.oidc_denied&agent=a1" }),
    ).toBe(`${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/chat?agent=a1")}`);
    expect(ssoLoginHref(SSO_LOGIN_URL, { pathname: "/", search: "?auth_error=x" })).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/")}`,
    );
  });

  it("never carries the local form's address on into next", () => {
    expect(ssoLoginHref(SSO_LOGIN_URL, { pathname: "/v2/chat", search: "?auth=local&agent=a1" })).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/chat?agent=a1")}`,
    );
  });

  it("says in zh-CN what the button does, with full-width punctuation in the subtitle", async () => {
    await i18next.changeLanguage("zh-CN");
    renderSignInPage(loggedOut());
    expect((await screen.findByTestId("auth-sso-button")).textContent).toBe("通过统一登录进入");
    // an ordinary person reads nothing about the built-in administrator
    expect(screen.queryByTestId("auth-local-toggle")).toBeNull();
    expect(screen.getByTestId("auth-page").textContent).not.toMatch(/应急|内置管理员|本地登录/);
    expect(screen.getByTestId("auth-sso").textContent).toContain("首次登录后需要管理员审批。");
  });
});

describe("a refused provider sign-in comes back as ?auth_error=<code>", () => {
  it.each([
    ["auth.account_disabled", en.auth.accountDisabled],
    ["auth.account_expired", en.auth.accountExpired],
    ["auth.oidc_unavailable", en.auth.sso.unavailable],
    ["auth.oidc_no_email", en.auth.sso.noEmail],
    ["auth.oidc_identity_conflict", en.auth.sso.identityConflict],
    ["auth.oidc_denied", en.auth.sso.denied],
    ["auth.oidc_state_mismatch", en.auth.sso.failed],
    ["auth.oidc_exchange_failed", en.auth.sso.failed],
    ["auth.oidc_invalid_token", en.auth.sso.failed],
    ["auth.oidc_misconfigured", en.auth.sso.failed],
    ["something.nobody.knows", en.auth.sso.failed],
  ])("%s shows its copy and leaves the address bar clean", async (code, copy) => {
    renderGate(loggedOut(), `/v2/agents?view=list&auth_error=${code}`);
    const alert = await screen.findByTestId("auth-sso-error");
    expect(alert.textContent).toBe(copy);
    expect(alert.getAttribute("role")).toBe("alert");
    // a reload must not show it again; the rest of the address survives
    await addressIs("/v2/agents", "?view=list");
    // the way forward is still one click away, and next never repeats the error
    expect(screen.getByTestId("auth-sso-button").getAttribute("href")).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/v2/agents?view=list")}`,
    );
  });

  it("a first sign-in waiting for approval is information, not a failure", async () => {
    renderGate(loggedOut(), "/?auth_error=auth.account_pending");
    const pending = await screen.findByTestId("auth-sso-pending");
    expect(pending.textContent).toContain(en.auth.sso.pendingTitle);
    expect(pending.textContent).toContain(en.auth.sso.pendingBody);
    expect(screen.getByTestId("auth-sso-error").textContent).toBe(""); // nothing in the alert
    expect(screen.getByTestId("auth-sso-button")).toBeTruthy(); // sign in again once approved
    await addressIs("/", "");
  });

  it("an identity-provider outage points the operator at the built-in administrator's form (zh-CN)", async () => {
    await i18next.changeLanguage("zh-CN");
    renderGate(loggedOut(), "/?auth_error=auth.oidc_unavailable");
    expect((await screen.findByTestId("auth-sso-error")).textContent).toBe(
      "暂时无法连接统一登录服务，请稍后重试。",
    );
    expect(screen.getByTestId("auth-local-way").textContent).toBe("仅供运维： 内置管理员应急登录");
    // the way to try again is still the first thing on the page
    expect(screen.getByTestId("auth-sso-button").textContent).toBe("通过统一登录进入");
  });

  it.each(["auth.oidc_unavailable", "auth.oidc_misconfigured"])(
    "%s links to the built-in administrator's form by its own address",
    async (code) => {
      renderGate(loggedOut(), `/?auth_error=${code}`);
      const link = await screen.findByTestId("auth-local-link");
      expect(link.tagName).toBe("A");
      expect(link.getAttribute("href")).toBe(LOCAL_SIGN_IN_URL);
      expect(link.textContent).toBe(en.auth.local.title);
    },
  );

  it.each(["auth.account_disabled", "auth.account_pending", "auth.oidc_denied", "auth.oidc_state_mismatch"])(
    "%s says nothing about the built-in administrator",
    async (code) => {
      renderGate(loggedOut(), `/?auth_error=${code}`);
      await screen.findByTestId("auth-sso-button");
      expect(screen.queryByTestId("auth-local-link")).toBeNull();
      expect(screen.getByTestId("auth-page").textContent).not.toMatch(/break-glass|built-in administrator/i);
    },
  );

  it("the generic line is the one the product asked for (zh-CN)", async () => {
    await i18next.changeLanguage("zh-CN");
    renderGate(loggedOut(), "/?auth_error=auth.oidc_invalid_token");
    expect((await screen.findByTestId("auth-sso-error")).textContent).toBe(
      "统一登录没有完成，请重试或联系管理员。",
    );
  });

  it("maps codes to copy keys; unknown codes share the generic key", () => {
    expect(ssoErrorKey("auth.oidc_unavailable")).toBe("auth.sso.unavailable");
    expect(ssoErrorKey("auth.oidc_state_mismatch")).toBe("auth.sso.failed");
    expect(ssoErrorKey("")).toBe("auth.sso.failed");
  });
});

describe("the built-in administrator's local form", () => {
  it("is not offered on the sign-in page: single sign-on and applying are all there is", async () => {
    renderSignInPage({ ...loggedOut(), apply_url: "/api/auth/oidc/apply" });
    const page = await screen.findByTestId("auth-page");
    await screen.findByTestId("auth-sso-button");
    expect(screen.queryByTestId("auth-local-toggle")).toBeNull();
    expect(screen.queryByTestId("auth-local-form")).toBeNull();
    // the card holds two links and nothing to type into or to click open
    const card = screen.getByTestId("auth-sso");
    expect(card.querySelectorAll("button, input")).toHaveLength(0);
    expect([...card.querySelectorAll("a")].map((a) => a.dataset.testid)).toEqual([
      "auth-sso-button",
      "auth-apply-button",
    ]);
    expect(page.textContent).not.toMatch(/break-glass|built-in administrator|local password/i);
  });

  it("opens by its own address, says whose it is, and has a way back to single sign-on", async () => {
    expect(LOCAL_SIGN_IN_URL).toBe("/?auth=local");
    renderGate(loggedOut(), LOCAL_SIGN_IN_URL);
    const form = await screen.findByTestId("auth-local-form");
    expect(form.querySelector("h2")?.textContent).toBe(en.auth.local.title);
    expect(form.textContent).toContain(en.auth.local.subtitle);
    expect(screen.getByLabelText(en.auth.v2.username)).toBeTruthy();
    expect(screen.getByLabelText(en.auth.v2.password)).toBeTruthy();
    expect(screen.queryByTestId("auth-sso-button")).toBeNull();
    expect(window.location.search).toBe("?auth=local"); // a reload keeps the form

    fireEvent.click(screen.getByTestId("auth-sso-back"));
    expect(screen.getByTestId("auth-sso-button")).toBeTruthy();
    expect(screen.queryByTestId("auth-local-form")).toBeNull();
    expect(window.location.search).toBe(""); // and the address is the ordinary one again
  });

  it("says in zh-CN that this is the built-in administrator's break-glass sign-in", async () => {
    await i18next.changeLanguage("zh-CN");
    renderGate(loggedOut(), LOCAL_SIGN_IN_URL);
    const form = await screen.findByTestId("auth-local-form");
    expect(form.querySelector("h2")?.textContent).toBe("内置管理员应急登录");
    expect(form.textContent).toContain("统一登录出故障时");
    expect(form.textContent).not.toContain("账号");
  });

  it("opens on any page's address and keeps the rest of it", async () => {
    vi.spyOn(api, "login").mockResolvedValue(ADMIN_LOGIN);
    renderGate(loggedOut(), "/v2/agents?view=list&auth=local");
    fireEvent.change(await screen.findByLabelText(en.auth.v2.username), { target: { value: "local-admin" } });
    fireEvent.change(screen.getByLabelText(en.auth.v2.password), { target: { value: "s3cret-pass" } });
    fireEvent.submit(screen.getByTestId("auth-local-form"));
    await screen.findByTestId("console-user");
    expect(window.location.pathname).toBe("/v2/agents");
    expect(window.location.search).toBe("?view=list");
  });

  it("any other value of the parameter is the ordinary way in", async () => {
    const replace = vi.spyOn(browserNavigation, "replace").mockImplementation(() => undefined);
    await renderGateRead(loggedOut(), "/?auth=sso");
    await waitFor(() => expect(replace).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId("auth-local-form")).toBeNull();
  });

  it("is the whole page when no identity provider is configured", async () => {
    renderGate(loggedOut(null), "/?auth_error=auth.oidc_unavailable");
    expect(await screen.findByTestId("auth-local-form")).toBeTruthy();
    expect(screen.queryByTestId("auth-sso")).toBeNull();
    expect(screen.queryByTestId("auth-sso-button")).toBeNull();
    expect(screen.queryByTestId("auth-sso-back")).toBeNull(); // nothing to go back to
    // without a provider it is the console's sign-in, not an emergency
    expect(screen.getByTestId("auth-local-form").querySelector("h2")?.textContent).toBe(en.auth.title);
    await addressIs("/", ""); // still taken out of the address bar
  });

  it("signs the administrator in and opens the console", async () => {
    const login = vi.spyOn(api, "login").mockResolvedValue(ADMIN_LOGIN);
    renderGate(loggedOut(), LOCAL_SIGN_IN_URL);
    fireEvent.change(await screen.findByLabelText(en.auth.v2.username), { target: { value: " local-admin " } });
    fireEvent.change(screen.getByLabelText(en.auth.v2.password), { target: { value: "s3cret-pass" } });
    fireEvent.submit(screen.getByTestId("auth-local-form"));
    expect((await screen.findByTestId("console-user")).textContent).toBe("local-admin");
    expect(login).toHaveBeenCalledWith("local-admin", "s3cret-pass");
    expect(window.location.search).toBe(""); // the console's address does not carry it on
  });

  it("asks for both fields before calling the API", async () => {
    const login = vi.spyOn(api, "login");
    renderGate(loggedOut(null));
    fireEvent.submit(await screen.findByTestId("auth-local-form"));
    expect(screen.getByRole("alert").textContent).toBe(en.auth.missingCredentials);
    expect(login).not.toHaveBeenCalled();
  });

  it("words a wrong password and a tripped rate limit from the backend code", async () => {
    const login = vi
      .spyOn(api, "login")
      .mockRejectedValueOnce(new ApiError("auth.invalid_credentials", "Invalid username or password", null))
      .mockRejectedValueOnce(
        new ApiError("auth.rate_limited", "Too many failed sign-in attempts", { retry_after: 41.2 }),
      );
    renderGate(loggedOut(null));
    const form = await screen.findByTestId("auth-local-form");
    fireEvent.change(screen.getByLabelText(en.auth.v2.username), { target: { value: "local-admin" } });
    fireEvent.change(screen.getByLabelText(en.auth.v2.password), { target: { value: "nope" } });
    fireEvent.submit(form);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(en.auth.invalidCredentials));
    fireEvent.submit(form);
    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toBe(
        "Too many failed sign-in attempts from this address. Try again in 42 seconds.",
      ),
    );
    expect(login).toHaveBeenCalledTimes(2);
    expect(screen.queryByTestId("console")).toBeNull();
  });

  it("only knows the two codes the administrator's sign-in can answer", () => {
    expect(loginErrorKey(new ApiError("auth.invalid_credentials", "x", null))).toEqual({
      key: "auth.invalidCredentials",
      seconds: 0,
    });
    // there is no per-name lockout: its code is not a special one
    expect(loginErrorKey(new ApiError("auth.locked", "x", { retry_after: 60 }))).toEqual({
      key: "auth.loginFailed",
      seconds: 0,
    });
    expect(loginErrorKey(new Error("network"))).toEqual({ key: "auth.loginFailed", seconds: 0 });
  });
});

describe("sign-out", () => {
  it("follows the provider's end-session URL when the session came from the provider", async () => {
    const providerLogout =
      "https://198.51.100.7:8443/idp/realms/platform/protocol/openid-connect/logout?client_id=launchpad-web";
    vi.spyOn(api, "logout").mockResolvedValue({ ok: true, logout_url: providerLogout });
    const assign = vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
    renderGate(signedIn());
    expect(window.sessionStorage.getItem(SIGNED_OUT_MARK)).toBeNull();
    fireEvent.click(await screen.findByTestId("console-logout"));
    await waitFor(() => expect(assign).toHaveBeenCalledWith(providerLogout));
    expect(assign).toHaveBeenCalledTimes(1);
    // the page is about to unload: no sign-in page flashes in between
    expect(screen.queryByTestId("auth-page")).toBeNull();
    // and the console the provider sends the browser back to waits instead of going on
    expect(window.sessionStorage.getItem(SIGNED_OUT_MARK)).toBe("1");
  });

  it("stays on the console's own sign-in page when there is no provider session to end", async () => {
    vi.spyOn(api, "logout").mockResolvedValue({ ok: true, logout_url: null });
    const assign = vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
    renderGate(signedIn({ username: "local-admin", user_id: null, role: "admin", email: null }));
    fireEvent.click(await screen.findByTestId("console-logout"));
    // the sign-in page still knows where single sign-on starts
    expect((await screen.findByTestId("auth-sso-button")).getAttribute("href")).toBe(
      `${SSO_LOGIN_URL}?next=${encodeURIComponent("/")}`,
    );
    expect(assign).not.toHaveBeenCalled();
    expect(screen.queryByTestId("console")).toBeNull();
  });

  it("signs out locally even when the sign-out call fails", async () => {
    vi.spyOn(api, "logout").mockRejectedValue(new Error("network"));
    const assign = vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
    renderGate(signedIn());
    fireEvent.click(await screen.findByTestId("console-logout"));
    expect(await screen.findByTestId("auth-sso-button")).toBeTruthy();
    expect(assign).not.toHaveBeenCalled();
  });

  it("keeps the single sign-on entry after the administrator's local sign-in and sign-out", async () => {
    vi.spyOn(api, "login").mockResolvedValue(ADMIN_LOGIN); // the login response has no sso_login_url
    vi.spyOn(api, "logout").mockResolvedValue({ ok: true, logout_url: null });
    renderGate(loggedOut(), LOCAL_SIGN_IN_URL);
    fireEvent.change(await screen.findByLabelText(en.auth.v2.username), { target: { value: "local-admin" } });
    fireEvent.change(screen.getByLabelText(en.auth.v2.password), { target: { value: "s3cret-pass" } });
    fireEvent.submit(screen.getByTestId("auth-local-form"));
    fireEvent.click(await screen.findByTestId("console-logout"));
    expect(await screen.findByTestId("auth-sso-button")).toBeTruthy();
  });
});

describe("applying for an account", () => {
  const APPLY_URL = "/api/auth/oidc/apply";

  it("is a navigation to the provider's own page, offered under the sign-in button", async () => {
    renderSignInPage({ ...loggedOut(), apply_url: APPLY_URL });
    const link = await screen.findByTestId("auth-apply-button");
    expect(link.tagName).toBe("A"); // a navigation: nothing is typed or posted here
    expect(link.getAttribute("href")).toBe(APPLY_URL);
    expect(link.textContent).toBe(en.auth.apply.button);
    expect(screen.getByTestId("auth-apply").textContent).toContain(en.auth.apply.hint);
    // the console itself still asks for nothing: no field on the page
    expect(screen.getByTestId("auth-page").querySelectorAll("input")).toHaveLength(0);
    // the sign-in button comes first
    const buttons = [...screen.getByTestId("auth-sso").querySelectorAll("a")];
    expect(buttons.map((a) => a.dataset.testid)).toEqual(["auth-sso-button", "auth-apply-button"]);
  });

  it.each([[null], [undefined]])("is absent when the backend does not offer it (%s)", async (apply_url) => {
    renderSignInPage({ ...loggedOut(), apply_url });
    await screen.findByTestId("auth-sso-button");
    expect(screen.queryByTestId("auth-apply")).toBeNull();
  });

  it("is absent without an identity provider, and on the administrator's local form", async () => {
    renderGate({ ...loggedOut(null), apply_url: null });
    await screen.findByTestId("auth-local-form");
    expect(screen.queryByTestId("auth-apply")).toBeNull();
    cleanup();
    renderGate({ ...loggedOut(), apply_url: APPLY_URL }, LOCAL_SIGN_IN_URL);
    await screen.findByTestId("auth-local-form");
    expect(screen.queryByTestId("auth-apply")).toBeNull();
  });

  it("says in zh-CN what happens next, in the console's word for an account", async () => {
    await i18next.changeLanguage("zh-CN");
    renderSignInPage({ ...loggedOut(), apply_url: APPLY_URL });
    expect((await screen.findByTestId("auth-apply-button")).textContent).toBe("申请账户");
    expect(screen.getByTestId("auth-apply").textContent).toContain("管理员通过申请之后才能登录");
  });

  it("stays offered after the administrator's local sign-in and sign-out", async () => {
    vi.spyOn(api, "login").mockResolvedValue(ADMIN_LOGIN);
    vi.spyOn(api, "logout").mockResolvedValue({ ok: true, logout_url: null });
    renderGate({ ...loggedOut(), apply_url: APPLY_URL }, LOCAL_SIGN_IN_URL);
    fireEvent.change(await screen.findByLabelText(en.auth.v2.username), { target: { value: "local-admin" } });
    fireEvent.change(screen.getByLabelText(en.auth.v2.password), { target: { value: "pw" } });
    fireEvent.submit(screen.getByTestId("auth-local-form"));
    fireEvent.click(await screen.findByTestId("console-logout"));
    expect((await screen.findByTestId("auth-apply-button")).getAttribute("href")).toBe(APPLY_URL);
  });
});

describe("the sign-in page says why the session ended", () => {
  it.each([
    ["auth.account_disabled", en.auth.accountDisabled],
    ["auth.account_expired", en.auth.accountExpired],
    ["auth.account_removed", en.auth.ended.removed],
    ["auth.session_ended", en.auth.ended.signedOut],
  ])("a page opened with an ended session reads %s at once", async (session_ended, copy) => {
    renderGate({ ...loggedOut(), session_ended });
    const notice = await screen.findByTestId("auth-ended");
    expect(notice.textContent).toBe(copy);
    // it is on the page before the person presses anything
    expect(screen.getByTestId("auth-sso-button")).toBeTruthy();
  });


  it("a refused request in an open page brings the sign-in page with the reason", async () => {
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn());
    render(<AuthGate><Console /></AuthGate>);
    await screen.findByTestId("console");
    status.mockResolvedValue({ ...loggedOut(), session_ended: "auth.account_disabled" });
    window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(en.auth.accountDisabled);
    expect(screen.queryByTestId("console")).toBeNull();
  });

  it("a refused request without a reason still says that the sign-in is over", async () => {
    // signed out in another tab: the cookie is gone, so the backend has nothing to name
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn());
    render(<AuthGate><Console /></AuthGate>);
    await screen.findByTestId("console");
    status.mockResolvedValue(loggedOut());
    window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(en.auth.ended.expired);
  });

  it("a request refused as not signed in while the session is good still brings the sign-in page, without a reason", async () => {
    // the data pages' "sign in again": the console's session is alive, the provider no longer
    // renews the person's data token. Staying would leave the page waiting for ever (the
    // workspace list is dropped on the same event); one click on the button brings it back.
    vi.spyOn(api, "authStatus").mockResolvedValue(signedIn());
    render(<AuthGate><Console /></AuthGate>);
    await screen.findByTestId("console");
    window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    expect(await screen.findByTestId("auth-sso-button")).toBeTruthy();
    expect(screen.queryByTestId("console")).toBeNull();
    expect(screen.queryByTestId("auth-ended")).toBeNull();
  });

  it("still leaves the console when the status cannot be read", async () => {
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn());
    render(<AuthGate><Console /></AuthGate>);
    await screen.findByTestId("console");
    status.mockRejectedValue(new Error("network"));
    window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    expect((await screen.findByTestId("auth-ended")).textContent).toBe(en.auth.ended.expired);
    expect(screen.getByTestId("auth-sso-button")).toBeTruthy();
  });

  it("signing out oneself says so, and nothing more", async () => {
    vi.spyOn(api, "logout").mockResolvedValue({ ok: true, logout_url: null });
    renderGate(signedIn());
    fireEvent.click(await screen.findByTestId("console-logout"));
    await screen.findByTestId("auth-sso-button");
    expect(screen.getByTestId("auth-ended").textContent).toBe(en.auth.ended.self);
  });

  it("says in zh-CN that the person signed out", async () => {
    await i18next.changeLanguage("zh-CN");
    renderSignInPage(loggedOut());
    expect((await screen.findByTestId("auth-ended")).textContent).toBe("你已退出登录。");
  });
});

describe("a role or permission changed under an open page", () => {
  function Access() {
    const { isAdmin, can } = useAuth();
    const { accessChanged } = useAccessWatch();
    return (
      <div data-testid="access">
        {isAdmin ? "admin" : "member"}|{can("agents.deploy") ? "deploy" : "-"}|{accessChanged}
      </div>
    );
  }

  it("a request refused for the role re-reads the account: the page follows the new role", async () => {
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn({ role: "admin" }));
    render(<AuthGate><Access /></AuthGate>);
    expect((await screen.findByTestId("access")).textContent).toBe("admin|deploy|0");
    status.mockResolvedValue(signedIn({ role: "member", permissions: [] }));
    window.dispatchEvent(new Event(AUTH_ACCESS_REFUSED_EVENT));
    await waitFor(() => expect(screen.getByTestId("access").textContent).toBe("member|-|1"));
  });

  it("a refusal that changes nothing about the account is not announced", async () => {
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn({ permissions: ["agents.deploy"] }));
    render(<AuthGate><Access /></AuthGate>);
    expect((await screen.findByTestId("access")).textContent).toBe("member|deploy|0");
    window.dispatchEvent(new Event(AUTH_ACCESS_REFUSED_EVENT));
    await waitFor(() => expect(status).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("access").textContent).toBe("member|deploy|0");
  });

  it("a grant shows up when the page asks again, without a reload", async () => {
    const status = vi.spyOn(api, "authStatus").mockResolvedValue(signedIn({ permissions: [] }));
    function Asker() {
      const { refreshAccess } = useAccessWatch();
      return <button type="button" data-testid="ask" onClick={() => refreshAccess(true)} />;
    }
    render(<AuthGate><Access /><Asker /></AuthGate>);
    expect((await screen.findByTestId("access")).textContent).toBe("member|-|0");
    status.mockResolvedValue(signedIn({ permissions: ["agents.deploy"] }));
    fireEvent.click(screen.getByTestId("ask"));
    await waitFor(() => expect(screen.getByTestId("access").textContent).toBe("member|deploy|1"));
  });
});

describe("the sign-in page describes the way in that exists", () => {
  it("does not speak of approval after a first sign-in where accounts are applied for", async () => {
    await i18next.changeLanguage("zh-CN");
    renderSignInPage({ ...loggedOut(), apply_url: "/api/auth/oidc/apply" });
    const page = await screen.findByTestId("auth-sso");
    expect(page.textContent).not.toContain("首次登录后需要管理员审批");
    expect(page.textContent).toContain("使用统一登录账户进入控制台。");
    expect(screen.getByTestId("auth-apply").textContent).toContain("管理员通过申请之后才能登录");
  });

  it("keeps the sentence where a first sign-in is how an account begins", async () => {
    await i18next.changeLanguage("zh-CN");
    renderSignInPage({ ...loggedOut(), apply_url: null });
    expect((await screen.findByTestId("auth-sso")).textContent).toContain("首次登录后需要管理员审批。");
  });
});
