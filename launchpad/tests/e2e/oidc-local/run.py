#!/usr/bin/env python3
"""Browser checks of unified sign-in against the local environment `env.sh up` started.

A real Chromium (Playwright) walks the console and Keycloak's own pages; the built-in
administrator's API session and Keycloak's Admin API do what an operator would do in
between. Run it with the Python of the backend's virtualenv (it ships Playwright):

    ./env.sh up
    ../../../backend/.venv/bin/python run.py [group ...]     # default: every group
    ./env.sh down

Every check is one line, `PASS` / `FAIL` plus what was observed; the same goes to
`<state>/results.json`. No password, token or cookie VALUE is printed or recorded —
cookies are reported by name and attributes only.
"""

from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import os
import re
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, sync_playwright

HERE = Path(__file__).resolve().parent
ENV_SH = str(HERE / "env.sh")


def _vars() -> dict[str, str]:
    out = subprocess.run([ENV_SH, "vars"], check=True, capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


V = _vars()
STATE = Path(V["STATE"])
LP = V["LP_ORIGIN"]
KC = V["KC_ORIGIN"]
ISSUER = V["ISSUER"]
REALM = V["REALM"]
KC_NAME = V["KC_NAME"]
CA_FILE = str(STATE / "certs" / "ca.pem")
SESSION_COOKIE = "launchpad_session"
USERS: dict[str, dict[str, Any]] = json.loads((STATE / "users.json").read_text())

RESULTS: list[dict[str, Any]] = []


def check(name: str, ok: bool, observed: Any = None) -> bool:
    RESULTS.append({"check": name, "pass": bool(ok), "observed": observed})
    shown = json.dumps(observed, ensure_ascii=False, default=str)[:300]
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {shown}", flush=True)
    return bool(ok)


def secret(name: str) -> str:
    return (STATE / "secrets" / name).read_text().strip()


# --- the built-in administrator's API session ---------------------------------------


class Api:
    """A cookie-keeping HTTPS client that trusts only the environment's CA."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        context = ssl.create_default_context(cafile=CA_FILE)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self.jar),
            _NoRedirect(),
        )

    def call(self, method: str, path: str, body: Any = None, form: dict | None = None):
        data, headers = None, {}
        if body is not None:
            data, headers = json.dumps(body).encode(), {"Content-Type": "application/json"}
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
        url = path if path.startswith("http") else f"{LP}{path}"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, _headers(response.headers), _json(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, _headers(exc.headers), _json(exc.read())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _headers(message) -> dict[str, str]:
    return {name.lower(): value for name, value in message.items()}


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:200]


# The console's built-in administrator (env.sh: LAUNCHPAD_AUTH_USERNAME). `admin` is a
# person: the provider's first administrator, who signs in through unified sign-in.
BUILTIN_ADMIN = "local-admin"
# the built-in administrator's local form: not offered on the sign-in page, opened by its
# own address (`LOCAL_SIGN_IN_URL` in the console's auth/AuthGate.tsx)
LOCAL_SIGN_IN = f"{LP}/?auth=local"


def admin_api() -> Api:
    api = Api()
    status, _, body = api.call(
        "POST", "/api/auth/login",
        {"username": BUILTIN_ADMIN, "password": secret("launchpad-admin-password")},
    )
    assert status == 200, (status, body)
    return api


def console_user(admin: Api, email: str) -> dict | None:
    _, _, body = admin.call("GET", f"/api/users?q={urllib.parse.quote(email)}")
    items = [item for item in body["items"] if item["email"] == email]
    return items[0] if items else None


def approve(admin: Api, email: str) -> dict:
    user = console_user(admin, email)
    assert user is not None, email
    status, _, body = admin.call(
        "PATCH", f"/api/users/{user['id']}", {"status": "active", "workspace_ids": ["default"]}
    )
    assert status == 200, (status, body)
    return body


def patch(admin: Api, email: str, body: dict) -> dict:
    status, _, answer = admin.call(
        "PATCH", f"/api/users/{console_user(admin, email)['id']}", body
    )
    assert status == 200, (status, answer)
    return answer


# --- Keycloak's Admin API (COA's own helper, the bootstrap client) -------------------


def keycloak_admin():
    """COA's Admin-API helper on the bootstrap client, as `env.sh` configures the
    initializer (the secrets are read from the state directory, never printed)."""
    env = {
        "IDP_BASE_URL": V["KC_INTERNAL"],
        "IDP_ENTRY_ORIGIN": KC,
        "IDP_REALM": REALM,
        "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap",
        "IDP_BOOTSTRAP_CLIENT_SECRET": secret("kc-bootstrap"),
    }
    sys.dont_write_bytecode = True
    coa = os.environ.get("OIDC_E2E_COA_SRC") or str(HERE.parents[3] / "coa")
    sys.path.insert(0, str(Path(coa) / "idp" / "init"))
    import idp_init

    os.environ["NO_PROXY"] = "*"
    return idp_init.KeycloakAdmin(idp_init.config_from_env(env))


def keycloak(action: str) -> None:
    subprocess.run(["docker", action, KC_NAME], check=True, capture_output=True)
    if action == "start":
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                context = ssl.create_default_context(cafile=CA_FILE)
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
                )
                with opener.open(f"{ISSUER}/.well-known/openid-configuration", timeout=5):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(2)
        raise RuntimeError("Keycloak did not come back")


def backend(**env: str) -> None:
    """Restart the Launchpad backend with other settings (`env.sh backend`)."""
    subprocess.run([ENV_SH, "backend"], check=True, env={**os.environ, **env},
                   capture_output=True)


# --- the browser ---------------------------------------------------------------------


@contextmanager
def browser_context(playwright):
    """A Chromium that trusts nothing but accepts this environment's certificate — what a
    user who clicked through the warning (or imported the CA) has."""
    browser = playwright.chromium.launch(args=["--no-proxy-server"])
    context = browser.new_context(ignore_https_errors=True, locale="zh-CN")
    context.set_default_timeout(60_000)
    try:
        yield context
    finally:
        context.close()
        browser.close()


def at_keycloak(page: Page) -> bool:
    return page.url.startswith(f"{ISSUER}/")


def reach_provider(page: Page, at_provider: Callable[[Page], bool] | None = None) -> None:
    """After opening the console without a session: it goes straight on to Keycloak's sign-in
    unless it shows its own page first (a reason to give, a refused sign-in, a sign-out);
    then that page's button. Ends at Keycloak, or — its session being alive — back on the
    console."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if (at_provider or at_keycloak)(page) or page.locator('[data-testid="v2-shell"]').count():
                break
            button = page.get_by_test_id("auth-sso-button")
            if button.count() and button.is_visible():
                button.click()
                break
        except Exception:  # noqa: BLE001 — a navigation in flight; ask again
            pass
        time.sleep(0.2)
    page.wait_for_load_state("networkidle")


def start_sso(page: Page, path: str = "/") -> None:
    page.goto(f"{LP}{path}")
    reach_provider(page)


def keycloak_login(page: Page, email: str, password: str | None = None) -> None:
    page.wait_for_selector("#password")
    # asked again for the password only (max_age passed): the user name is not a field
    name = page.locator("#username")
    if name.count() and name.is_editable():
        name.fill(email)
    page.fill("#password", password or USERS[email]["password"])
    page.click("#kc-login")
    page.wait_for_load_state("networkidle")


def sso(page: Page, email: str, path: str = "/") -> None:
    """Click the console's sign-in button and, if Keycloak asks, sign in there."""
    start_sso(page, path)
    if at_keycloak(page):
        keycloak_login(page, email)


def sign_out(page: Page) -> None:
    """The console's own sign-out: in the user menu at the right end of the top bar."""
    page.get_by_test_id("v2-user-menu").click()
    page.get_by_test_id("v2-sign-out").click()


def in_console(page: Page) -> bool:
    try:
        page.wait_for_selector('[data-testid="v2-shell"]', timeout=20_000)
        return True
    except Exception:  # noqa: BLE001 — a timeout is the answer "no"
        return False


def on_console(page: Page) -> bool:
    return page.url == LP or page.url.startswith(f"{LP}/")


def _from_console(page: Page, script: str, fallback: Callable[[], Any]) -> Any:
    """`script` in the console's page; through the context's own request client (the same
    cookies) when the page is not the console's: a console opened without a session goes
    on to the provider by itself, and may be on its way there while the script runs."""
    if on_console(page):
        try:
            return page.evaluate(script)
        except Exception as exc:  # noqa: BLE001 — only a navigation under the script
            if "context was destroyed" not in str(exc):
                raise
    return fallback()


def status_of(page: Page) -> dict:
    return _from_console(page, "fetch('/api/auth/status').then(r => r.json())",
                         lambda: page.request.get(f"{LP}/api/auth/status").json())


def api_status(page: Page, path: str) -> int:
    return _from_console(page, f"fetch({path!r}).then(r => r.status)",
                         lambda: page.request.get(f"{LP}{path}").status)


def cookie_facts(context: BrowserContext) -> dict[str, dict]:
    """Cookies by name, attributes only (never a value)."""
    facts = {}
    for cookie in context.cookies():
        facts[cookie["name"]] = {
            "domain": cookie["domain"], "path": cookie["path"], "httpOnly": cookie["httpOnly"],
            "secure": cookie["secure"], "sameSite": cookie["sameSite"],
            "ttl": None if cookie["expires"] in (-1, None) else int(cookie["expires"] - time.time()),
            "looksLikeAToken": cookie["value"].startswith("eyJ"),
        }
    return facts


def ensure_approved(playwright, admin: Api, email: str, **extra: Any) -> dict:
    """An approved console account for `email` (signing in once if it has no row yet)."""
    if console_user(admin, email) is None:
        with browser_context(playwright) as context:
            page = context.new_page()
            sso(page, email)
            page.wait_for_selector('[data-testid="auth-sso-pending"]')
    if console_user(admin, email)["status"] == "pending":
        approve(admin, email)
    return patch(admin, email, extra) if extra else console_user(admin, email)


# --- groups --------------------------------------------------------------------------


def group_core(playwright) -> None:
    """First sign-in waits for approval; the session; role and validity; sign-out."""
    alice = "alice@example.com"
    admin = admin_api()
    anon = Api()
    status, _, body = anon.call("GET", "/api/auth/status")
    check("status names the provider sign-in, nothing about registration",
          status == 200 and body["sso_login_url"] == "/api/auth/oidc/login"
          and "registration_enabled" not in body, sorted(body))
    status, headers, _ = anon.call("GET", "/api/auth/oidc/login?next=/v2/agents")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(headers.get("location", "")).query))
    check("authorization request: code flow, PKCE S256, exact redirect URI, no secret",
          status == 302 and query.get("response_type") == "code"
          and query.get("code_challenge_method") == "S256" and len(query.get("code_challenge", "")) == 43
          and query.get("redirect_uri") == f"{LP}/api/auth/oidc/callback"
          and "client_secret" not in query,
          {k: (v if k in ("response_type", "code_challenge_method", "redirect_uri", "scope",
                          "client_id") else "…") for k, v in query.items()})

    with browser_context(playwright) as context:
        page = context.new_page()
        deep_link = "/v2/agents?view=list"
        to_idp: list[dict] = []
        page.on("request", lambda r: to_idp.append(r.all_headers()) if r.url.startswith(KC) else None)
        # the state of every sign-in started here, and of every one that came back
        started: set[str] = set()
        answered: set[str] = set()

        def note_state(request) -> None:
            state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.url).query)).get("state")
            if state and "/protocol/openid-connect/auth" in request.url:
                started.add(state)
            if state and "/api/auth/oidc/callback" in request.url:
                answered.add(state)

        page.on("request", note_state)
        page.goto(f"{LP}{deep_link}")
        page.wait_for_selector("#username")
        check("a console opened without a session goes straight to Keycloak's sign-in page, "
              "login name and password on it",
              at_keycloak(page) and page.locator("#username").count() == 1
              and page.locator("#password").count() == 1, page.url.split("?")[0])
        page.go_back()
        check("... and the console's own address is not left in the history to bounce back to",
              page.url == "about:blank", page.url.split("?")[0])
        page.goto(f"{LP}{deep_link}")
        page.wait_for_selector("#username")
        keycloak_login(page, alice)
        page.wait_for_selector('[data-testid="auth-sso-pending"]')
        check("first sign-in: back on the console, waiting for approval, no session",
              not status_of(page)["authenticated"] and "auth_error" not in page.url, page.url)
        pending = console_user(admin, alice)
        check("first sign-in created a pending member row",
              pending is not None and pending["status"] == "pending"
              and pending["role"] == "member" and pending["username"] == "alice"
              and pending["expires_at"] is None,
              {k: pending[k] for k in ("username", "role", "status", "workspaces")})
        check("the users payload carries no credential or lockout fields",
              not {"failed_logins", "locked_until", "password_hash", "idp_subject"} & set(pending))

        approved = approve(admin, alice)
        check("an administrator approves it with a workspace; the validity window starts",
              approved["state"] == "active" and approved["days_remaining"] in (89, 90)
              and approved["workspaces"] == ["default"])
        start_sso(page, deep_link)
        check("after approval: one click, no password again, lands on the page asked for",
              in_console(page) and page.url == f"{LP}{deep_link}", page.url)
        status = status_of(page)
        check("the console session is the approved account",
              status["authenticated"] and status["username"] == "alice"
              and status["role"] == "member" and status["user_id"] == pending["id"],
              {k: status[k] for k in ("username", "role", "email")})

        cookies = cookie_facts(context)
        session = cookies.get(SESSION_COOKIE, {})
        check("session cookie: HttpOnly, Secure, SameSite=Lax, path /api, at most 8 hours",
              session.get("httpOnly") and session.get("secure") and session.get("sameSite") == "Lax"
              and session.get("path") == "/api" and 0 < (session.get("ttl") or 0) <= 8 * 3600,
              session)
        check("no cookie holds a token; the kept-ID-token handle is HttpOnly on /api/auth",
              not any(c["looksLikeAToken"] for n, c in cookies.items() if n.startswith("launchpad_"))
              and cookies.get("launchpad_oidc_session", {}).get("path") == "/api/auth"
              and cookies.get("launchpad_oidc_session", {}).get("httpOnly"),
              sorted(n for n in cookies if n.startswith("launchpad_")))
        def tx_name(state: str) -> str:  # routers/auth.oidc_tx_cookie
            return f"launchpad_oidc_tx_{hashlib.sha256(state.encode('utf-8')).hexdigest()[:24]}"

        held = {name for name in cookies if name.startswith("launchpad_oidc_tx")}
        check("the transaction cookie of every sign-in that finished is gone; what is left is the "
              "one the walk abandoned at the provider's page (it expires in ten minutes)",
              len(answered) >= 2 and not held & {tx_name(state) for state in answered}
              and held == {tx_name(state) for state in started - answered},
              {"held": len(held), "started": len(started), "answered": len(answered)})

        # the console's cookie must not travel to the provider (same IP, another port)
        to_idp.clear()
        page.goto(f"{KC}/idp/realms/{REALM}/account/")
        page.wait_for_load_state("networkidle")
        leaked = [h for h in to_idp if SESSION_COOKIE in h.get("cookie", "")]
        check("the session cookie is never sent to the provider's address",
              bool(to_idp) and not leaked, {"requests": len(to_idp), "leaked": len(leaked)})
        page.goto(f"{LP}/")
        check("the provider's cookies are not sent to the console's API",
              in_console(page) and all(
                  c["path"].startswith("/idp/") for n, c in cookie_facts(context).items()
                  if n.startswith(("KEYCLOAK", "AUTH_SESSION", "KC_"))))

        check("API: member reaches member routes, not admin ones",
              (api_status(page, "/api/agents"), api_status(page, "/api/users")) == (200, 403))
        check("API: no session, no access", Api().call("GET", "/api/agents")[0] == 401)

        # the last-admin guard pins the only administrator row, so another one comes first
        ensure_approved(playwright, admin, "bob@example.com", role="admin")
        patch(admin, alice, {"role": "admin"})
        check("a role change reaches the live session on the next request",
              api_status(page, "/api/users") == 200 and status_of(page)["role"] == "admin")
        patch(admin, alice, {"role": "member"})

        patch(admin, alice, {"expires_at": "2020-01-01T00:00:00Z"})
        check("expiring the account ends the live session at once",
              api_status(page, "/api/agents") == 401)
        start_sso(page)
        page.wait_for_selector('[data-testid="auth-sso-error"]')
        check("signing in again: Keycloak lets them through, the console says expired",
              "过期" in page.get_by_test_id("auth-sso-error").inner_text()
              and not status_of(page)["authenticated"],
              page.get_by_test_id("auth-sso-error").inner_text())
        patch(admin, alice, {"extend_days": 7})

        patch(admin, alice, {"status": "disabled"})
        start_sso(page)
        page.wait_for_selector('[data-testid="auth-sso-error"]')
        check("a disabled account is told so",
              "停用" in page.get_by_test_id("auth-sso-error").inner_text(),
              page.get_by_test_id("auth-sso-error").inner_text())
        patch(admin, alice, {"status": "active"})
        start_sso(page)
        check("enabled again: signs in with one click", in_console(page))

        # sign-out through the console's own control
        before = next(c for c in context.cookies() if c["name"] == SESSION_COOKIE)
        sign_out(page)
        page.wait_for_selector('[data-testid="auth-sso-button"]')
        with browser_context(playwright) as other:
            # a copy of the cookie value from before the sign-out, in another browser
            other.add_cookies([{k: before[k] for k in
                                ("name", "value", "domain", "path", "secure", "httpOnly")}])
            replay = other.new_page()
            replay.goto(f"{LP}/")
            check("sign-out killed the session itself: a copy of the old cookie is refused",
                  api_status(replay, "/api/agents") == 401
                  and not status_of(replay)["authenticated"])
        check("sign-out: via the provider (no confirmation page) back to the console",
              page.url.rstrip("/") == LP and not status_of(page)["authenticated"], page.url)
        check("sign-out cleared the console's cookies",
              not {SESSION_COOKIE, "launchpad_oidc_session"} & set(cookie_facts(context)))
        check("after sign-out the console says so and waits: nothing signs anybody in again",
              page.get_by_test_id("auth-ended").inner_text().strip() == "你已退出登录。"
              and not status_of(page)["authenticated"],
              page.get_by_test_id("auth-ended").inner_text())
        page.reload()
        page.wait_for_load_state("networkidle")
        check("opened again after the sign-out it goes on to the provider, which asks for the password",
              at_keycloak(page) and page.locator("#password").count() == 1, page.url.split("?")[0])


def group_identities(playwright) -> None:
    """User names, the provider's admin group, a temporary password."""
    admin = admin_api()
    ensure_approved(playwright, admin, "alice@example.com")  # takes the name `alice`
    cases = [
        ("alice@example.org", "alice-2"),  # `alice` is taken by alice@example.com
        ("zhang.san+ops_01@example.com", "zhang.sanops_01"),
        ("carol@example.com", "carol"),
    ]
    for email, expected in cases:
        with browser_context(playwright) as context:
            page = context.new_page()
            sso(page, email)
            page.wait_for_selector('[data-testid="auth-sso-pending"]')
            row = console_user(admin, email)
            check(f"console user name for {email}", row is not None and row["username"] == expected,
                  row and row["username"])
    carol = approve(admin, "carol@example.com")
    with browser_context(playwright) as context:
        page = context.new_page()
        sso(page, "carol@example.com")
        check("COA's platform admin (provider group Admin) is an ordinary member here",
              in_console(page) and carol["role"] == "member"
              and api_status(page, "/api/users") == 403)

    erin = "erin@example.com"
    with browser_context(playwright) as context:
        page = context.new_page()
        start_sso(page)
        keycloak_login(page, erin)
        forced = page.locator("#password-new").count() == 1
        if forced:
            new_password = "E2e-" + os.urandom(12).hex()
            page.fill("#password-new", new_password)
            page.fill("#password-confirm", new_password)
            page.click('input[type="submit"], button[type="submit"]')
            page.wait_for_load_state("networkidle")
        page.wait_for_selector('[data-testid="auth-sso-pending"]')
        check("temporary password: Keycloak forces a change mid-flow, then the console continues",
              forced and console_user(admin, erin)["status"] == "pending")


def group_refusals(playwright) -> None:
    """Callbacks that are not the answer to our own request; where `next` may point."""
    admin = admin_api()
    bob = "bob@example.com"
    with browser_context(playwright) as context:
        page = context.new_page()
        ensure_approved(playwright, admin, bob)

        page.goto(f"{LP}/api/auth/oidc/callback?code=forged&state=forged")
        page.wait_for_selector('[data-testid="auth-sso-error"]')
        check("a forged callback (no transaction) signs nobody in",
              not status_of(page)["authenticated"]
              and page.get_by_test_id("auth-sso-error").inner_text() != "")

        callbacks: list[str] = []
        page.on("request", lambda r: callbacks.append(r.url)
                if "/api/auth/oidc/callback?" in r.url else None)
        sso(page, bob, "/v2/chat")
        check("a genuine sign-in lands on the page asked for", in_console(page)
              and page.url == f"{LP}/v2/chat", page.url)
        sign_out(page)
        page.wait_for_selector('[data-testid="auth-sso-button"]')
        page.goto(callbacks[-1])
        page.wait_for_selector('[data-testid="auth-sso-error"]')
        check("replaying that callback URL after sign-out does not sign in",
              not status_of(page)["authenticated"])

    with browser_context(playwright) as context:
        page = context.new_page()
        page.goto(f"{LP}/api/auth/oidc/login?next=//evil.example/x")
        keycloak_login(page, bob)
        check("`next` pointing off the console is not followed",
              in_console(page) and page.url.startswith(f"{LP}/") and "evil" not in page.url,
              page.url)

    status, headers, _ = Api().call(
        "GET", f"{ISSUER}/protocol/openid-connect/auth?response_type=code&client_id=launchpad-web"
        f"&redirect_uri={urllib.parse.quote(LP + '/api/auth/oidc/callback')}&scope=openid&state=x")
    check("Keycloak refuses an authorization request without PKCE",
          status in (302, 400) and "code=" not in headers.get("location", ""),
          {"status": status})
    status, _, _ = Api().call(
        "GET", f"{ISSUER}/protocol/openid-connect/auth?response_type=code&client_id=launchpad-web"
        f"&redirect_uri={urllib.parse.quote(LP + '/somewhere-else')}&scope=openid&state=x"
        "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM&code_challenge_method=S256")
    check("Keycloak refuses a redirect URI that is not the registered one", status == 400,
          {"status": status})
    status, _, body = Api().call(
        "POST", "/api/auth/oidc/backchannel-logout", form={"logout_token": "not-a-token"})
    check("a made-up logout token is refused", status == 400
          and body.get("code") == "auth.oidc_invalid_token", {"status": status})


def group_backchannel(playwright) -> None:
    """Keycloak ending a session ends the console's; a disable alone does not."""
    admin = admin_api()
    kc = keycloak_admin()
    alice, bob = "alice@example.com", "bob@example.com"
    ensure_approved(playwright, admin, alice)
    ensure_approved(playwright, admin, bob)
    with browser_context(playwright) as first, browser_context(playwright) as second:
        a, b = first.new_page(), second.new_page()
        sso(a, alice)
        sso(b, bob)
        check("two accounts signed in", in_console(a) and in_console(b))

        kc.request("POST", f"/{REALM}/users/{USERS[alice]['sub']}/logout")
        ended = False
        for _ in range(20):  # the notification is asynchronous on Keycloak's side
            if api_status(a, "/api/agents") == 401:
                ended = True
                break
            time.sleep(0.5)
        check("Keycloak 'sign out all sessions' ends that account's console session "
              "(logout token delivered over https, CA in Keycloak's truststore)", ended)
        check("nobody else's session is touched", api_status(b, "/api/agents") == 200)
        check("the account itself is untouched: still active in the console",
              console_user(admin, alice)["state"] == "active")

        # a disable at the provider sends no notification
        sso(a, alice)
        user = kc.request("GET", f"/{REALM}/users/{USERS[alice]['sub']}")[2]
        kc.request("PUT", f"/{REALM}/users/{USERS[alice]['sub']}", {**user, "enabled": False})
        time.sleep(3)
        check("KNOWN LIMIT: disabling the account at Keycloak alone leaves the console "
              "session alive (until its 8 h run out)", api_status(a, "/api/agents") == 200)
        kc.request("POST", f"/{REALM}/users/{USERS[alice]['sub']}/logout")
        ended = False
        for _ in range(20):
            if api_status(a, "/api/agents") == 401:
                ended = True
                break
            time.sleep(0.5)
        check("... the operator's second step, 'sign out all sessions', ends it", ended)
        start_sso(a)
        keycloak_login(a, alice)
        check("and Keycloak refuses the disabled account a new sign-in",
              at_keycloak(a) and not in_console(a))
        kc.request("PUT", f"/{REALM}/users/{USERS[alice]['sub']}", {**user, "enabled": True})


def group_admin_and_outage(playwright) -> None:
    """The built-in administrator's local form; Keycloak down."""
    admin_password = secret("launchpad-admin-password")
    bob = "bob@example.com"
    ensure_approved(playwright, admin_api(), bob)
    with browser_context(playwright) as context, browser_context(playwright) as member:
        page, b = context.new_page(), member.new_page()
        sso(b, bob)
        check("a member is signed in before the outage", in_console(b))

        page.goto(f"{LP}/")
        page.wait_for_selector("#username")
        check("the way in an ordinary person sees does not offer the built-in administrator's form",
              at_keycloak(page) and "内置管理员" not in page.inner_text("body"))
        page.goto(LOCAL_SIGN_IN)
        check("the built-in administrator's form opens by its own address and says whose it is",
              "内置管理员应急登录" in page.get_by_test_id("auth-local-form").inner_text())
        page.fill("#auth-username", bob)
        page.fill("#auth-password", USERS[bob]["password"])
        page.locator('[data-testid="auth-local-form"] button[type="submit"]').click()
        page.locator('[data-testid="auth-local-form"] [role="alert"]').filter(
            has_text=re.compile(r"\S")
        ).wait_for()
        check("the local form refuses a provider account, even with its real password",
              not status_of(page)["authenticated"])

        keycloak("stop")
        # The start of a sign-in reuses the provider's answer of the last 5 seconds (rationed
        # outbound calls, `oidc._FRESH_FOR_S`); the sign-in page opened just above was one. In
        # that window a new sign-in is still sent to the provider's address.
        time.sleep(6)
        try:
            check("Keycloak down: a live session keeps working",
                  api_status(b, "/api/agents") == 200 and status_of(b)["authenticated"])
            page.goto(f"{LP}/")  # it goes on to the provider by itself, and is sent back
            page.wait_for_selector('[data-testid="auth-sso-error"]')
            check("Keycloak down: opening the console is told so on the console's own page",
                  page.url.startswith(f"{LP}/")
                  and "暂时无法连接统一登录服务" in page.get_by_test_id("auth-sso-error").inner_text(),
                  page.get_by_test_id("auth-sso-error").inner_text())
            link = page.get_by_test_id("auth-local-link")
            check("... with the way in for the built-in administrator, and no loop back to the provider",
                  link.get_attribute("href") == "/?auth=local" and page.url.startswith(f"{LP}/")
                  and "内置管理员应急登录" in link.inner_text(),
                  {"href": link.get_attribute("href"), "at": page.url})
            link.click()
            page.wait_for_selector('[data-testid="auth-local-form"]')
            page.fill("#auth-username", BUILTIN_ADMIN)
            page.fill("#auth-password", admin_password)
            page.locator('[data-testid="auth-local-form"] button[type="submit"]').click()
            check("Keycloak down: the built-in administrator signs in with the local form",
                  in_console(page) and status_of(page)["role"] == "admin"
                  and api_status(page, "/api/users") == 200)
            sign_out(page)
            page.wait_for_selector('[data-testid="auth-sso-button"]')
            check("the built-in administrator's sign-out stays on the console",
                  page.url.startswith(f"{LP}/") and not status_of(page)["authenticated"])
        finally:
            keycloak("start")


def group_trust(playwright) -> None:
    """The backend's trust in the shared CA; the client secret; the session lifetime."""
    bob = "bob@example.com"
    ensure_approved(playwright, admin_api(), bob)
    try:
        backend(OIDC_E2E_BACKEND_CA="off")
        with browser_context(playwright) as context:
            page = context.new_page()
            page.goto(f"{LP}/")
            page.wait_for_selector('[data-testid="auth-sso-error"]')
            log = Path(V["BACKEND_LOG"]).read_text()
            check("backend WITHOUT the CA bundle: cannot reach the provider, sign-in refused",
                  not status_of(page)["authenticated"] and "CERTIFICATE_VERIFY_FAILED" in log)

        backend(OIDC_E2E_BACKEND_CLIENT_SECRET="wrong-secret")
        with browser_context(playwright) as context:
            page = context.new_page()
            sso(page, bob)
            page.wait_for_selector('[data-testid="auth-sso-error"]')
            log = Path(V["BACKEND_LOG"]).read_text()
            check("a wrong client secret fails the code exchange (and is not logged)",
                  not status_of(page)["authenticated"] and "unauthorized_client" in log
                  and "wrong-secret" not in log)

        backend(OIDC_E2E_SESSION_TTL="60")
        with browser_context(playwright) as context:
            page = context.new_page()
            sso(page, bob)
            check("backend WITH the CA bundle and the right secret: sign-in works",
                  in_console(page))
            ttl = cookie_facts(context)[SESSION_COOKIE]["ttl"]
            time.sleep(63)
            check("a 60-second session ends by itself", 0 < ttl <= 60
                  and api_status(page, "/api/agents") == 401, {"ttl": ttl})
            # the authorization request carries max_age = the session lifetime: with the
            # provider session still alive, the provider must ask for the password again
            start_sso(page)
            check("... and the provider asks for the password again (max_age), not one click",
                  at_keycloak(page) and page.locator("#password").count() == 1, page.url)
            keycloak_login(page, bob)
            check("... after which the user is back in", in_console(page))
    finally:
        backend()


JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")


def group_data_pages(playwright) -> None:
    """The console's data pages against COA's entry, with the console's back end holding
    the token (launchpad/docs/cn/interfaces/deploy.md §11.0). The runtime configuration, the
    forwarding and the question to the back end are the host's own (infra/ec2/data-pages.sh,
    infra/ec2/nginx-site.sh, as env.sh ran them); the entry is a stand-in that checks every
    token with COA's verifier, for the audience the console's back end asks for."""
    alice, dave = "alice@example.com", "dave@example.com"   # dave: this group's alone
    admin = admin_api()
    ensure_approved(playwright, admin, alice)
    patch(admin, alice, {"status": "active", "extend_days": 7})
    log = Path(V["COA_ENTRY_LOG"])
    data = "/api/coa/data"
    entry_host = urllib.parse.urlsplit(KC).netloc

    def arrived() -> list[dict]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def fetched(page: Page, path: str, method: str = "GET", headers: dict | None = None,
                marked: bool = True) -> dict:
        """What a script of the console's own page gets for a request (with the header the
        pages' request layer adds, unless `marked` is off)."""
        return page.evaluate(
            """([path, method, headers]) => fetch(path, {method, headers,
                 body: method === 'GET' || method === 'HEAD' ? undefined : '{}'})
               .then(async r => ({status: r.status,
                 csp: r.headers.get('content-security-policy'),
                 cookie: r.headers.get('set-cookie'),
                 leaked: r.headers.get('x-coa-authorization'),
                 body: (await r.text()).slice(0, 600)}))""",
            [path, method, {**({"X-Launchpad-Data": "1"} if marked else {}), **(headers or {})}])

    def code_of(answer: dict) -> Any:
        try:
            return json.loads(answer["body"]).get("code")
        except (ValueError, AttributeError):
            return None

    def refused_before_the_entry(name: str, page: Page, status: int, code: str,
                                 path: str = f"{data}/namespaces") -> None:
        before = len(arrived())
        answer = fetched(page, path)
        check(name, answer["status"] == status and code_of(answer) == code
              and answer["leaked"] is None and arrived()[before:] == [],
              {"status": answer["status"], "code": code_of(answer),
               "reached_the_entry": len(arrived()) - before})

    # ─── alice: the pages work, and the browser holds nothing COA accepts ───────────
    with browser_context(playwright) as context:
        page = context.new_page()
        sent: list[dict] = []        # every request of this browser, with all its headers
        answers: list = []           # every response
        context.on("request", lambda request: sent.append(
            {"url": request.url, "method": request.method, "headers": request.all_headers(),
             "body": request.post_data or ""}))
        context.on("response", lambda response: answers.append(response))
        sso(page, alice)
        check("signed in to the console", in_console(page))
        signed_in_at = len(sent)

        config = json.loads(fetched(page, "/runtime-config.json")["body"])
        check("the console's address serves the runtime configuration the host generated: "
              "the two endpoints requests go to are paths on this address",
              config == {"region": "cn-northwest-1", "apiEndpoint": data,
                         "agentCoreEndpoint": "/api/coa/agentcore/serve/",
                         "entryCaCertificateUrl": "/downloads/coa-entry-ca.pem",
                         "mcpEndpoint": f"{KC}/agentcore/mcp/", "authority": ISSUER,
                         "clientId": "coa-mcp-cli"}, config)

        before = len(arrived())
        page.goto(f"{LP}/namespaces")
        page.get_by_text("销售数据域").first.wait_for()
        since = sent[signed_in_at:]
        check("a data page opens inside the console: no sign-in form, no trip to the "
              "identity provider, no /authenticate/ address",
              urllib.parse.urlsplit(page.url).path == "/namespaces"
              and page.locator('[data-testid="v2-shell"]').count() == 1
              and not any(call["url"].startswith(KC) or "/authenticate" in call["url"]
                          for call in since),
              sorted({urllib.parse.urlsplit(call["url"]).path for call in since
                      if "/assets/" not in call["url"]})[:12])
        calls = [call for call in since if call["url"].startswith(f"{LP}{data}/")]
        check("the page calls COA's API at the console's own address with the session "
              "cookie, the marker header and NO Authorization header",
              bool(calls) and all(
                  "authorization" not in call["headers"]
                  and call["headers"].get("x-launchpad-data") == "1"
                  and f"{SESSION_COOKIE}=" in call["headers"].get("cookie", "")
                  for call in calls),
              [(call["method"], urllib.parse.urlsplit(call["url"]).path) for call in calls][:6])
        rows = [row for row in arrived()[before:] if row["target"] == "/api/namespaces"]
        audiences = [] if not rows else (
            [rows[0]["aud"]] if isinstance(rows[0]["aud"], str) else rows[0]["aud"])
        check("the call reaches COA's entry with a token the console's back end obtained: "
              "COA's own verifier accepts it (issuer, signature, expiry, audience "
              "coa-console), issued to launchpad-web, short-lived",
              bool(rows) and all(row["accepted"] for row in rows) and "coa-console" in audiences
              and "coa-web" not in audiences and rows[0]["azp"] == "launchpad-web"
              and rows[0]["typ"] == "Bearer" and 0 < rows[0]["lifetime"] <= 900, rows[:1])
        check("COA sees the person the console's session belongs to; no console cookie and "
              "no header of the console's own travelled with the token",
              bool(rows) and rows[0]["email"] == alice and rows[0]["sub"] == USERS[alice]["sub"]
              and rows[0]["cookie"] is False and rows[0]["host"] == entry_host
              and rows[0]["posed"] == [], rows[0] if rows else None)

        # the raw request target, byte for byte (an identifier is ONE percent-encoded segment)
        raw = ("/namespaces/ns-sales/ontologies/http%3A%2F%2Fexample.org%2Fonto%23Order"
               "/download?x=a%2Fb")
        before = len(arrived())
        answer = fetched(page, data + raw)
        # the open page asks for things of its own at any moment (the person's
        # grants — the controls a role does not include are disabled from them): what is
        # checked is the request for the ontology, and that there was exactly one
        last = [row for row in arrived()[before:] if "/ontologies/" in row["target"]]
        check("an encoded identifier arrives at the entry exactly as the page sent it",
              len(last) == 1 and last[0]["target"] == "/api" + raw and last[0]["accepted"],
              {"status": answer["status"], "arrived": arrived()[before:]})

        before = len(arrived())
        answer = fetched(page, f"{data}/namespaces", headers={
            "Authorization": "Bearer chosen-by-a-page-script",
            "X-Forwarded-For": "198.51.100.7", "X-Coa-User-Authorization": "Bearer forged",
            "X-Coa-Authorizer-Context": '{"sub": "somebody-else"}', "x-apigw-api-id": "abc",
            "X-Amz-Security-Token": "forged"})
        last = arrived()[before:]
        check("a page script cannot choose the credential or pose as COA's front: its "
              "Authorization header is replaced by the session's token, its internal "
              "headers are dropped",
              answer["status"] == 200 and len(last) == 1 and last[0]["accepted"] is True
              and last[0]["sub"] == USERS[alice]["sub"] and last[0]["posed"] == [], last)

        before = len(arrived())
        refused = {path: fetched(page, path)["status"] for path in (
            f"/api/coa/idp/realms/{REALM}/.well-known/openid-configuration",
            "/api/coa/agentcore/mcp/", "/api/coa/healthz", "/api/coa/",
            # the entry's own addresses, which only a browser holding a token could use
            "/coa/api/namespaces", "/coa/agentcore/serve/invocations", "/files/ontology.x")}
        check("nothing else is forwarded — not the entry's identity provider, not the MCP "
              "endpoint, not the entry's own /coa/ and /files/ addresses",
              set(refused.values()) == {404} and arrived()[before:] == [], refused)
        asked = {name: fetched(page, "/api/coa/authorize", headers=headers) for name, headers in (
            ("plain", {}), ("posing as nginx", {"X-Launchpad-Subrequest": "data-pages",
                                                "X-Original-Method": "GET"}))}
        check("the back end's answer to nginx cannot be had from a page: the address is 404, "
              "also for a request that poses as nginx",
              all(answer["status"] == 404 and answer["leaked"] is None
                  and not JWT.search(answer["body"]) for answer in asked.values()),
              {name: answer["status"] for name, answer in asked.items()})

        questions = fetched(page, "/questions/ns-sales.json")
        certificate = fetched(page, "/downloads/coa-entry-ca.pem")
        check("the site bucket's files come through, as data that can never be a console page",
              questions["status"] == 200
              and json.loads(questions["body"])["questions"][0]["label"] == "订单总额"
              and certificate["body"].startswith("-----BEGIN CERTIFICATE-----")
              and questions["csp"] == "default-src 'none'; sandbox; frame-ancestors 'none'"
              and fetched(page, "/questions/x.json", "POST")["status"] == 403,
              {"questions": questions["status"], "csp": questions["csp"],
               "certificate": certificate["body"][:27]})

        # --- a download. COA's API answers with a one-time ticket, `/files/<ticket>`; the
        # page redeems it under /api/coa/files/ with its session (the pages' own helper,
        # coa/utils/download-reference.ts) and saves it the way the pages save a file.
        before = len(arrived())
        with page.expect_download() as saving:
            redeemed = page.evaluate(
                """async (data) => {
                  const marked = {'X-Launchpad-Data': '1'};
                  const options = {method: 'GET', headers: marked, credentials: 'same-origin',
                                   redirect: 'error', cache: 'no-store'};
                  const api = await fetch(data + '/namespaces/ns-sales/ontologies/sales/download',
                                          {headers: marked});
                  const {downloadUrl} = await api.json();
                  const here = '/api/coa/files/' + downloadUrl.slice('/files/'.length);
                  const file = await fetch(here, options);
                  const blob = await file.blob();
                  const link = Object.assign(document.createElement('a'),
                      {href: URL.createObjectURL(blob), download: 'sales.ttl'});
                  document.body.appendChild(link); link.click(); link.remove();
                  const again = await fetch(here, options);
                  const posted = await fetch(here, {...options, method: 'POST', body: '{}'});
                  const bare = await fetch(downloadUrl, options);
                  return {reference: downloadUrl.replace(/[^/]+$/, '<ticket>'),
                          status: file.status, size: blob.size,
                          disposition: file.headers.get('content-disposition'),
                          cache: file.headers.get('cache-control'),
                          csp: file.headers.get('content-security-policy'),
                          again: again.status, posted: posted.status, bare: bare.status};
                }""", data)
        saved = Path(saving.value.path()).read_text()
        rows = [row for row in arrived()[before:] if row["target"].startswith("/files/")]
        check("a download: the API hands out a ticket, the page redeems it at the console's "
              "address with its session — the file arrives and is saved",
              redeemed["reference"] == "/files/<ticket>" and redeemed["status"] == 200
              and saved.startswith("@prefix ex:") and len(saved.encode()) == redeemed["size"]
              and saving.value.suggested_filename == "sales.ttl", redeemed)
        check("... redeemed at the entry with that person's token, without a console cookie",
              bool(rows) and rows[0]["accepted"] is True and rows[0]["sub"] == USERS[alice]["sub"]
              and rows[0]["cookie"] is False and rows[0]["method"] == "GET", rows[:1])
        check("... as an attachment that is never cached and can never be shown as a page",
              redeemed["disposition"] == "attachment" and redeemed["cache"] == "no-store"
              and redeemed["csp"] == "default-src 'none'; sandbox; frame-ancestors 'none'",
              redeemed)
        check("... once: a second time is the entry's 410; nothing but GET gets through; "
              "the address /files/<ticket> itself is 404 at the console",
              (redeemed["again"], redeemed["posted"], redeemed["bare"]) == (410, 405, 404),
              redeemed)

        # --- an answer that says nothing for 90 seconds and then streams
        silent = 90
        before = len(arrived())
        answer = page.evaluate(
            """async (silentSeconds) => {
              const started = performance.now();
              const response = await fetch('/api/coa/agentcore/serve/invocations', {
                method: 'POST',
                headers: {'X-Launchpad-Data': '1', 'Content-Type': 'application/json'},
                body: JSON.stringify({prompt: '上个月的订单总额是多少？', stream: true,
                                      silentSeconds})});
              const headersAt = (performance.now() - started) / 1000;
              const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
              const pieces = [];
              for (;;) {
                const {done, value} = await reader.read();
                if (done) break;
                pieces.push({at: (performance.now() - started) / 1000, text: value});
              }
              return {status: response.status, headersAt, pieces,
                      type: response.headers.get('content-type')};
            }""", silent)
        pieces = answer["pieces"]
        text = "".join(piece["text"] for piece in pieces)
        check(f"an answer that is silent for {silent} seconds is not cut off: its first words "
              "arrive after the silence",
              answer["status"] == 200 and len(pieces) >= 2
              and silent <= pieces[0]["at"] < silent + 10 and "静默之后的第一段" in pieces[0]["text"],
              {"status": answer["status"], "headers_after_s": round(answer["headersAt"], 1),
               "pieces_at_s": [round(piece["at"], 1) for piece in pieces]})
        check("... and it streams: the first piece reaches the page before the last is written",
              len(pieces) >= 2 and pieces[-1]["at"] - pieces[0]["at"] >= 1.5
              and "第二段，回答结束" in text and text.count("data: ") == 2,
              [round(piece["at"], 1) for piece in pieces])
        rows = [row for row in arrived()[before:]
                if row["target"] == "/agentcore/serve/invocations"]
        check("... asked with the session's token, through the console",
              len(rows) == 1 and rows[0]["accepted"] is True and rows[0]["email"] == alice,
              rows[:1])

        # --- requests another site makes with the user's cookie -----------------------
        before = len(arrived())
        unmarked = fetched(page, f"{data}/namespaces", "POST", marked=False)
        check("a request that changes something without the header a form cannot add is "
              "refused by the console, not forwarded",
              unmarked["status"] == 403 and code_of(unmarked) == "data_pages.cross_site"
              and arrived()[before:] == [], unmarked)
        typed = context.new_page()
        direct = typed.goto(f"{LP}{data}/namespaces")
        check("an address typed into the address bar (or a link in a mail) gets no data",
              direct.status == 403 and "data_pages.cross_site" in typed.content()
              and arrived()[before:] == [], direct.status)
        # another port of the same address is the SAME SITE: SameSite=Lax sends the cookie.
        # The page there cannot read the answer (no cross-origin grant), so the console's
        # own access log says what it was: 401 would mean "no cookie came", 403 is the
        # back end refusing a request that did carry the session.
        access = STATE / "nginx" / "access.log"
        logged = len(access.read_text().splitlines())
        typed.goto(f"{ISSUER}/.well-known/openid-configuration")
        elsewhere = typed.evaluate(
            """async (target) => {
              const out = {};
              for (const [name, init] of [
                ['read', {credentials: 'include', mode: 'no-cors'}],
                ['write', {credentials: 'include', mode: 'no-cors', method: 'POST',
                           headers: {'Content-Type': 'text/plain'}, body: '{}'}]]) {
                try { out[name] = (await fetch(target, init)).type; }
                catch (error) { out[name] = 'failed: ' + error.name; }
              }
              return out;
            }""", f"{LP}{data}/namespaces")
        time.sleep(1)
        from_there = re.findall(
            rf'"(GET|POST) {data}/namespaces HTTP/1\.1" (\d+) ',
            "\n".join(access.read_text().splitlines()[logged:]))
        check("a page on another port of the same address makes the browser send the "
              "session cookie — and the console refuses both its read and its write",
              from_there == [("GET", "403"), ("POST", "403")] and arrived()[before:] == []
              and set(elsewhere.values()) == {"opaque"},
              {"the_page_there_sees": elsewhere, "the_console_answered": from_there,
               "reached_the_entry": len(arrived()) - before})
        typed.close()

        # --- nowhere a token: what a script on any console page could read or watch ----
        seen = page.evaluate(
            """async () => ({
              local: JSON.stringify(Object.entries(localStorage)),
              session: JSON.stringify(Object.entries(sessionStorage)),
              cookie: document.cookie,
              databases: indexedDB.databases ? (await indexedDB.databases()).map(d => d.name) : [],
            })""")
        ours = [call for call in sent if call["url"].startswith(LP)]
        in_requests = [call["url"][:80] for call in ours if JWT.search(
            call["url"] + call["body"] + json.dumps(
                {name: value for name, value in call["headers"].items() if name != "cookie"}))]
        in_cookies = [name for name, fact in cookie_facts(context).items()
                      if fact["looksLikeAToken"] and not fact["path"].startswith("/idp/")]
        in_answers, read = [], 0
        for response in answers:
            if not response.url.startswith(LP) or "/assets/" in response.url:
                continue
            try:
                headers = json.dumps(response.all_headers())
                kind = response.headers.get("content-type", "")
                body = response.text() if re.search("json|text/plain|event-stream", kind) else ""
            except Exception:  # noqa: BLE001 — a body the browser no longer holds
                continue
            read += 1
            if JWT.search(headers + body) or "x-coa-authorization" in headers.lower():
                in_answers.append(response.url[:80])
        check("there is no token in the browser: not in storage, not in a cookie a script "
              "can read, not in any request the pages sent, not in any answer they got",
              not JWT.search(json.dumps(seen)) and seen["databases"] == []
              and in_requests == [] and in_cookies == [] and in_answers == []
              and len(ours) > 20 and read > 10,
              {"requests_searched": len(ours), "answers_searched": read,
               "storage_keys": [key for key, _ in json.loads(seen["local"])],
               "in_requests": in_requests, "in_cookies": in_cookies, "in_answers": in_answers})
        host = urllib.parse.urlsplit(LP).hostname
        mine = sorted({c["name"] for c in context.cookies() if c["domain"] == host
                       and c["path"].startswith("/api")})
        # (a cookie is scoped by host, not port: the provider's own, under /idp/, are its)
        others = sorted(c["name"] for c in context.cookies() if c["domain"] == host
                        and not c["path"].startswith(("/api", "/idp/")))
        check("on the console's address there are the console's own cookies and no other",
              SESSION_COOKIE in mine and others == [], {"console": mine, "others": others})

        # --- signing out ends the data pages at once ----------------------------------
        cookie = next(c for c in context.cookies() if c["name"] == SESSION_COOKIE)
        out = page.evaluate("fetch('/api/auth/logout', {method: 'POST'}).then(r => r.status)")
        refused_before_the_entry(
            "signing out of the console: the very next data request is 401, although the "
            "token traded a moment ago is still valid at the provider", page, 401,
            "auth.required")
        with browser_context(playwright) as copy:
            copy.add_cookies([{key: cookie[key] for key in
                               ("name", "value", "domain", "path", "secure", "httpOnly")}])
            other = copy.new_page()
            other.goto(f"{LP}/")
            refused_before_the_entry(
                "... and a copy of the session cookie from before the sign-out is no better",
                other, 401, "auth.required")
        check("(the sign-out itself was accepted)", out == 200, out)

    # ─── who gets no data: the console's session decides, not the provider's ────────
    with browser_context(playwright) as context:
        page = context.new_page()
        page.goto(f"{LP}/")
        refused_before_the_entry("without a console session: 401, and COA's entry is not "
                                 "reached", page, 401, "auth.required")

    stale = console_user(admin, dave)
    if stale is not None:   # the first sign-in has to happen again
        status, _, body = admin.call("DELETE", f"/api/users/{stale['id']}")
        assert status in (200, 204), (status, body)
    with browser_context(playwright) as context:
        page = context.new_page()
        sso(page, dave)
        page.wait_for_selector('[data-testid="auth-sso-pending"]')
        refused_before_the_entry(
            "an account waiting for approval — signed in at the provider, which would give "
            "it a token — gets 401 from the console", page, 401, "auth.required")
        approve(admin, dave)
        sso(page, dave)
        check("(approved, the same person signs in)", in_console(page))
        before = len(arrived())
        answer = fetched(page, f"{data}/namespaces")
        rows = arrived()[before:]
        check("approved: the data arrive, as that person's",
              answer["status"] == 200 and len(rows) == 1 and rows[0]["email"] == dave
              and rows[0]["sub"] == USERS[dave]["sub"], rows)

        patch(admin, dave, {"status": "disabled"})
        refused_before_the_entry(
            "disabled in the console: the next data request is 401, with the provider's "
            "session alive and a token cached a moment ago", page, 401, "auth.required")
        patch(admin, dave, {"status": "active"})
        sso(page, dave)
        check("(enabled again, the same person signs in)", in_console(page)
              and fetched(page, f"{data}/namespaces")["status"] == 200)

        patch(admin, dave, {"expires_at": "2020-01-01T00:00:00Z"})
        refused_before_the_entry(
            "expired in the console: the next data request is 401", page, 401, "auth.required")
        before = len(arrived())
        start_sso(page)
        if at_keycloak(page):
            keycloak_login(page, dave)
        expired = fetched(page, f"{data}/namespaces") if page.url.startswith(LP) else {}
        check("... and signing in again does not help while the provider's session is "
              "alive: no console session, no token, no data",
              not in_console(page) and expired.get("status") == 401
              and arrived()[before:] == [],
              {"url": page.url.split("?")[0], "status": expired.get("status")})
        patch(admin, dave, {"extend_days": 7})

    # ─── the built-in administrator has no identity at the provider ─────────────────
    with browser_context(playwright) as context:
        page = context.new_page()
        requested: list[str] = []
        page.on("request", lambda request: requested.append(
            urllib.parse.urlsplit(request.url).path))
        page.goto(LOCAL_SIGN_IN)
        page.fill("#auth-username", BUILTIN_ADMIN)
        page.fill("#auth-password", secret("launchpad-admin-password"))
        page.locator('[data-testid="auth-local-form"] button[type="submit"]').click()
        check("(the built-in administrator signs in with the local form)", in_console(page))
        del requested[:]
        page.goto(f"{LP}/namespaces")
        notice = page.get_by_test_id("coa-no-identity")
        notice.wait_for()
        check("the built-in administrator sees a notice instead of the data pages, and the "
              "pages request nothing — no sign-in form of the provider either",
              "内置管理员" in notice.inner_text() and page.url == f"{LP}/namespaces"
              and not any(path.startswith(("/api/coa/", "/runtime-config", "/idp/"))
                          for path in requested),
              notice.inner_text())
        refused_before_the_entry(
            "... and a request made by hand is 403 with the reason: it cannot borrow "
            "another account's identity", page, 403, "data_pages.no_identity")

    # ─── a sign-in older than the console's access to the data service ──────────────
    try:
        backend(LAUNCHPAD_COA_CONSOLE_SCOPE="")
        with browser_context(playwright) as context:
            page = context.new_page()
            sso(page, alice)
            check("(a console that does not ask for the scope: signed in)", in_console(page)
                  and fetched(page, f"{data}/namespaces")["status"] == 503)
            backend()
            refused_before_the_entry(
                "a sign-in from before the console asked for the scope: the provider "
                "answers the refresh without it, the console says 'sign in again'", page,
                401, "auth.sign_in_again")
            check("... without signing anybody out", status_of(page)["authenticated"] is True)
            # what the person sees: the data page's own request is refused that way, and
            # the console shows its sign-in page; one click, and the page is back with data
            page.goto(f"{LP}/namespaces")
            page.get_by_test_id("auth-sso-button").click()
            page.wait_for_load_state("networkidle")
            if at_keycloak(page):
                keycloak_login(page, alice)
            page.get_by_text("销售数据域").first.wait_for()
            check("... opening a data page then shows the console's sign-in page, and after "
                  "signing in the person is back on that page with the data",
                  urllib.parse.urlsplit(page.url).path == "/namespaces"
                  and fetched(page, f"{data}/namespaces")["status"] == 200, page.url)
    finally:
        backend()


def group_data_limits(playwright) -> None:
    """Four limits of the data pages, on the host's own nginx site,
    the real back end and the real Keycloak. What is in flight is counted per account,
    not per cookie. Requests that fail the session check take nothing from people who
    are signed in. A provider that hangs does not take the console with it. A
    refresh token the console stops keeping is revoked at the provider."""
    alice, dave = "alice@example.com", "dave@example.com"
    admin = admin_api()
    for who in (alice, dave):
        ensure_approved(playwright, admin, who)
        patch(admin, who, {"status": "active", "extend_days": 7})
    entry_log = Path(V["COA_ENTRY_LOG"])
    data, serve = "/api/coa/data/namespaces", "/api/coa/agentcore/serve/invocations"
    tls = ssl.create_default_context(cafile=CA_FILE)

    def arrived() -> int:
        return len(entry_log.read_text().splitlines()) if entry_log.exists() else 0

    def ask(cookie: str | None, path: str = data, method: str = "GET", body: dict | None = None,
            timeout: float = 60) -> tuple[int, Any, float]:
        """One request as a page of the console makes it, the Cookie header given as TEXT
        (a browser cannot spell a cookie the ways this group needs): status, body, seconds."""
        headers = {"X-Launchpad-Data": "1"}
        if cookie is not None:
            headers["Cookie"] = cookie
        payload = None
        if body is not None:
            payload, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=tls))
        request = urllib.request.Request(f"{LP}{path}", data=payload, method=method,
                                         headers=headers)
        started = time.monotonic()
        try:
            with opener.open(request, timeout=timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        return status, _json(raw), time.monotonic() - started

    def code_of(answer: tuple) -> Any:
        return answer[1].get("code") if isinstance(answer[1], dict) else None

    def at_once(calls: list) -> tuple[list, list[threading.Thread]]:
        """Start every call on its own thread; the results fill in as they end."""
        results: list = [None] * len(calls)

        def run(index: int) -> None:
            results[index] = calls[index]()

        threads = [threading.Thread(target=run, args=(index,), daemon=True)
                   for index in range(len(calls))]
        for thread in threads:
            thread.start()
        return results, threads

    def session_of(context: BrowserContext) -> str:
        value = next(c["value"] for c in context.cookies() if c["name"] == SESSION_COOKIE)
        return f"{SESSION_COOKIE}={value}"

    def kept(email: str) -> list[str]:
        """The refresh tokens the console keeps for `email`, opened the way the back end
        opens them (services/coa_delegation._cipher) with this harness's own session
        secret. Local Keycloak, test users; the values go nowhere but back to Keycloak."""
        from cryptography.fernet import Fernet

        own = (STATE / "session_secret").read_text().strip()
        material = f"agentcore-launchpad-coa-refresh:{own}"
        cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(material.encode()).digest()))
        with sqlite3.connect(STATE / "launchpad.db", timeout=30) as db:
            sealed = [row[0] for row in db.execute(
                "SELECT s.refresh_token FROM oidc_sessions s JOIN users u ON u.id = s.user_id "
                "WHERE u.email = ? AND s.refresh_token IS NOT NULL", (email,))]
        return [cipher.decrypt(value.encode()).decode() for value in sealed]

    def keycloak_trades(token: str) -> tuple[int, Any]:
        """Does Keycloak still honour this refresh token (as the console's own client)?"""
        status, _, body = Api().call(
            "POST", f"{ISSUER}/protocol/openid-connect/token",
            form={"grant_type": "refresh_token", "refresh_token": token,
                  "client_id": "launchpad-web", "client_secret": secret("launchpad-web-client")})
        return status, body.get("error") if isinstance(body, dict) else None

    def refused_soon(tokens: list[str], seconds: float = 15) -> list[tuple[int, Any]]:
        """The revocation is sent after the answer, on a thread of the back end's own."""
        deadline = time.monotonic() + seconds
        while True:
            answers = [keycloak_trades(token) for token in tokens]
            if all(status == 400 for status, _ in answers) or time.monotonic() > deadline:
                return answers
            time.sleep(0.5)

    with browser_context(playwright) as one, browser_context(playwright) as two, \
            browser_context(playwright) as his:
        page, again, other = one.new_page(), two.new_page(), his.new_page()
        sso(page, alice)
        signed_in = in_console(page)
        time.sleep(1.2)   # a session cookie names the second it ends at
        sso(again, alice)
        sso(other, dave)
        signed_in = signed_in and in_console(again) and in_console(other)
        first, second, third = session_of(one), session_of(two), session_of(his)
        check("(one person signed in twice holds two different session cookies; somebody "
              "else is signed in as well)", signed_in and len({first, second, third}) == 3)

        # ─── Counted per account ────────────────────────────────────────────────
        slow = {"prompt": "上个月的订单总额是多少？", "stream": True, "silentSeconds": 6}
        quick = {"prompt": "上个月的订单总额是多少？"}
        before = arrived()
        held, threads = at_once([
            (lambda cookie=cookie: ask(cookie, serve, "POST", slow))
            for cookie in (first, second, first, second)])
        deadline = time.monotonic() + 20
        while arrived() < before + 4 and time.monotonic() < deadline:
            time.sleep(0.1)
        fifth, sixth = ask(second, serve, "POST", slow), ask(first, serve, "POST", slow)
        reached = arrived() - before
        elsewhere, somebody_else = ask(first), ask(third, serve, "POST", quick)
        for thread in threads:
            thread.join(60)
        check("a person's answers in flight are counted per ACCOUNT — signed in twice "
              "(two cookies), four are under way and a fifth is 429 whichever cookie "
              "carries it, without reaching the entry",
              [answer[0] for answer in held] == [200] * 4 and reached == 4
              and (fifth[0], sixth[0]) == (429, 429)
              and code_of(fifth) == "data_pages.too_many_requests",
              {"held": [answer[0] for answer in held], "fifth": fifth[0], "sixth": sixth[0],
               "reached_the_entry": reached, "code": code_of(fifth)})
        check("... the person's other pages go on meanwhile, and so do somebody else's answers",
              elsewhere[0] == 200 and somebody_else[0] == 200,
              {"own_data_request": elsewhere[0], "another_persons_answer": somebody_else[0]})
        check("... and once an answer has ended there is room for the next",
              ask(second, serve, "POST", quick)[0] == 200)

        value = first.split("=", 1)[1]
        forged = base64.urlsafe_b64encode(b"3:nobody::0:1").decode().rstrip("=") + "." + "0" * 64
        spelled = {
            "in quotes": f'{SESSION_COOKIE}="{value}"',
            "a backslash inside the quotes": f'{SESSION_COOKIE}="{value[:5]}\\{value[5:]}"',
            "after another cookie of the name": f"{SESSION_COOKIE}={forged}; {first}",
        }
        before = arrived()
        seen = {name: {"host": ask(cookie)[0],
                       "back_end_reads_it_as_the_session":
                           ask(cookie, "/api/auth/status")[1].get("authenticated")}
                for name, cookie in spelled.items()}
        check("the same session spelled another way — in quotes, with a backslash, after "
              "a second cookie of that name — is the same session to the back end, and the "
              "host refuses it before anybody is asked: it is never one more session to "
              "count by",
              all(entry["back_end_reads_it_as_the_session"] is True for entry in seen.values())
              and [entry["host"] for entry in seen.values()] == [401, 401, 400]
              and arrived() == before, seen)

        # ─── Failing the session check takes nothing from anybody ───────────────
        flood: list[int] = []

        def refused(start: int) -> None:
            for number in range(start, start + 100):
                payload = base64.urlsafe_b64encode(f"3:nobody::0:{number}".encode()).decode()
                cookie = f"{SESSION_COOKIE}={payload.rstrip('=')}.{number:064x}"
                flood.append(ask(cookie)[0])

        before = arrived()
        flooding = [threading.Thread(target=refused, args=(index * 1000,), daemon=True)
                    for index in range(6)]
        started = time.monotonic()
        for thread in flooding:
            thread.start()
        served: list[int] = []
        while any(thread.is_alive() for thread in flooding):
            served.append(ask(first)[0])
        for thread in flooding:
            thread.join(120)
        rate = len(flood) / max(time.monotonic() - started, 0.001)
        served += [ask(first)[0] for _ in range(12)]
        check("600 requests that fail the session check (each with a well-shaped cookie "
              "of its own) are all 401 and take nothing from a signed-in person: every "
              "request of hers during and after them is 200",
              set(flood) == {401} and len(flood) == 600 and set(served) == {200}
              and len(served) >= 12 and arrived() - before == len(served),
              {"refused": len(flood), "per_second": round(rate), "hers": len(served),
               "hers_not_200": [status for status in served if status != 200]})

        # ─── A provider that hangs ──────────────────────────────────────────────
        backend()            # nobody's token is cached (the sessions survive a restart) …
        # … and the provider's metadata is in memory again, as after anybody's sign-in
        ask(None, "/api/auth/oidc/login")
        mine, theirs = first, third
        waiting: list = []
        took = admin_took = 0.0
        admin_status, late = None, (0, None, 0.0)
        keycloak("pause")                        # it accepts connections and says nothing
        try:
            started = time.monotonic()
            waiting, threads = at_once(
                [(lambda cookie=cookie: ask(cookie, timeout=45))
                 for cookie in [mine] * 12 + [theirs] * 12])
            time.sleep(0.5)
            asked = time.monotonic()
            admin_status = admin.call("GET", "/api/users")[0]
            admin_took = time.monotonic() - asked
            for thread in threads:
                thread.join(60)
            took = time.monotonic() - started
            late = ask(mine)
        finally:
            keycloak("unpause")
        check("Keycloak accepts connections and answers nothing; 24 data requests of two "
              "people with no token cached are each 503 data_pages.unavailable within "
              "seconds — not after ten seconds each, one behind the other",
              all(answer is not None and answer[0] == 503
                  and code_of(answer) == "data_pages.unavailable" for answer in waiting)
              and took < 8,
              {"statuses": sorted({answer[0] if answer else None for answer in waiting}),
               "all_done_after_s": round(took, 1),
               "slowest_s": round(max((a[2] for a in waiting if a), default=0), 1)})
        check("... while they wait, the built-in administrator's own page answers at once",
              admin_status == 200 and admin_took < 2,
              {"status": admin_status, "seconds": round(admin_took, 2)})
        check("... and for the next few seconds a data request is refused at once, without "
              "the provider being asked again",
              late[0] == 503 and code_of(late) == "data_pages.unavailable" and late[2] < 1,
              {"status": late[0], "seconds": round(late[2], 2)})
        deadline = time.monotonic() + 60
        recovered = ask(mine)
        while recovered[0] != 200 and time.monotonic() < deadline:
            time.sleep(2)
            recovered = ask(mine)
        check("... and when the provider answers again, so do the data pages; nobody was "
              "signed out", recovered[0] == 200 and status_of(page)["authenticated"] is True,
              {"status": recovered[0]})

        # ─── Revoked at the provider ────────────────────────────────────────────
        tokens = kept(alice)
        good_before = [keycloak_trades(token)[0] for token in tokens]
        marker = len(Path(V["BACKEND_LOG"]).read_text())
        # the console's own sign-out and nothing else: the browser never visits the
        # provider's logout page (a closed tab, a lost connection)
        out = page.evaluate("fetch('/api/auth/logout', {method: 'POST'}).then(r => r.status)")
        after = refused_soon(tokens)
        check("signing out without the browser ever reaching the provider's logout page: "
              "every refresh token the console kept for the person is refused by Keycloak "
              "afterwards",
              out == 200 and len(tokens) >= 1 and set(good_before) == {200}
              and all(answer == (400, "invalid_grant") for answer in after),
              {"kept": len(tokens), "honoured_before": good_before, "after": after})
        said = Path(V["BACKEND_LOG"]).read_text()[marker:]
        check("... the back end's log counts what was revoked and holds none of the tokens",
              re.search(r"oidc: \d+ of \d+ kept refresh token\(s\) revoked at the provider", said)
              is not None and not any(token in said for token in tokens)
              and kept(alice) == [],
              re.findall(r"oidc: \d+ of \d+ kept refresh token\(s\) revoked[^\n]*", said))
        start_sso(page)
        asked_again = at_keycloak(page)
        if asked_again:
            keycloak_login(page, alice)
        check("... and the person signs in again as before",
              in_console(page) and status_of(page)["authenticated"] is True,
              {"keycloak_asked_for_the_password": asked_again})

        tokens = kept(dave)
        good_before = [keycloak_trades(token)[0] for token in tokens]
        patch(admin, dave, {"status": "disabled"})
        try:
            after = refused_soon(tokens)
            check("an account disabled in the console: its kept refresh tokens are "
                  "refused by Keycloak too, and its session is over",
                  len(tokens) >= 1 and set(good_before) == {200}
                  and all(answer == (400, "invalid_grant") for answer in after)
                  and ask(theirs)[0] == 401 and kept(dave) == [],
                  {"kept": len(tokens), "after": after})
        finally:
            patch(admin, dave, {"status": "active", "extend_days": 7})


def group_query_history(playwright) -> None:
    """Query history in the console: every question a data domain answered, step by step.

    It is always there: the console's
    runtime-config.json carries no key for it and the pages ask for none. Walked where
    it can break — the sidebar, the Rationale
    panel's link, choosing another data domain on the list, and whose data domain a record's
    page shows. The entry's stand-in answers the questions and keeps their records
    (coa_entry_stub.py); two data domains, the first being what a page gets when its address
    names none. Every step starts from an address of its own, so one that fails (or cannot
    even be walked) is one FAIL and the others are still judged."""
    alice = "alice@example.com"
    admin = admin_api()
    ensure_approved(playwright, admin, alice)
    patch(admin, alice, {"status": "active", "extend_days": 7})
    sales, supply = "销售数据域", "供应链数据域"
    asked = {sales: f"各状态的订单数是多少？（{secrets_token()}）",
             supply: f"上周到货的批次有多少？（{secrets_token()}）"}

    with browser_context(playwright) as context:
        context.set_default_timeout(20_000)
        # English, chosen the way a reader chooses it (the console's one language preference)
        context.add_init_script(
            "if (!window.sessionStorage.getItem('walk.zh')) "
            "window.localStorage.setItem('console.language', 'en')")
        page = context.new_page()
        broke: list[str] = []
        page.on("pageerror", lambda error: broke.append(str(error)[:200]))
        sent: dict[str, str] = {}    # question -> the address of the record serve keeps of it

        def note(request) -> None:
            if request.method != "POST" or "/api/coa/agentcore/serve" not in request.url:
                return
            try:
                body = json.loads(request.post_data or "{}")
            except ValueError:
                return
            if isinstance(body.get("query"), str) and body.get("requestId"):
                sent[body["query"]] = f"/query-history/{body['namespace']}/{body['requestId']}"

        page.on("request", note)
        sso(page, alice)
        check("signed in to the console", in_console(page))

        def attempt(name: str, walk) -> None:
            try:
                ok, observed = walk()
            except Exception as exc:  # noqa: BLE001 — a step that cannot be walked has failed
                ok, observed = False, f"{type(exc).__name__}: {exc}"[:240]
            check(name, ok, observed)

        def path() -> str:
            return urllib.parse.urlsplit(page.url).path

        def domain() -> str:
            return page.locator('[data-testid="coa-domain-select"] b').inner_text()

        def choose(name: str) -> None:
            page.get_by_test_id("coa-domain-select").click()
            page.get_by_role("option", name=name).click()

        def tab_marked() -> bool:
            tab = page.get_by_test_id("coa-domain-bar").get_by_role("tab", name="Query history")
            return tab.count() == 1 and tab.get_attribute("aria-selected") == "true"

        def listed() -> list[str]:
            """The questions on the list, once it has answered."""
            page.get_by_test_id("query-history-summary").wait_for()
            return [q for q in asked.values() if page.get_by_text(q, exact=False).count()]

        def on_record(question: str) -> None:
            page.get_by_test_id("query-trace-sql").wait_for()   # the record itself has arrived
            page.get_by_text(question, exact=False).first.wait_for()

        def ask(name: str) -> None:
            """One question in `name`'s Playground, its Rationale panel opened."""
            page.goto(f"{LP}/playground")
            page.get_by_role("textbox", name="Query").wait_for()
            if domain() != name:
                choose(name)
            page.get_by_role("textbox", name="Query").fill(asked[name])
            page.get_by_role("button", name="Run query").click()
            page.get_by_role("button", name="Show trace").last.click()
            page.get_by_text("Open full trace").wait_for()

        config = page.evaluate("fetch('/runtime-config.json').then(r => r.json())")
        check("the console's runtime configuration has no key for query history (nor any "
              "other switch): the pages may not wait for one",
              not any(key.endswith("Enabled") for key in config), sorted(config))

        # ─── the Rationale panel's link ────────────────────────────────────────────
        def the_link(name: str, namespace_id: str):
            ask(name)
            record = sent.get(asked[name], "")
            link = page.get_by_test_id("rationale-query-history-link")
            href = link.get_attribute("href") if link.count() else None
            return (href == record and record.startswith(f"/query-history/{namespace_id}/")
                    and path() == "/playground"), {"link": href, "record": record}

        attempt("the Playground's Rationale panel links the answer to its stored record, in "
                "the data domain the question was asked in",
                lambda: the_link(sales, "ns-sales"))

        def the_link_opens():
            page.get_by_test_id("rationale-query-history-link").click()
            on_record(asked[sales])
            steps = page.locator("main").inner_text()
            return (path() == sent[asked[sales]] and "Tier 2" in steps and "Tier 1" in steps
                    and page.get_by_test_id("query-trace-error").count() == 0
                    and domain() == sales and tab_marked()), {
                        "path": path(), "tier 1": "Tier 1" in steps, "tier 2": "Tier 2" in steps,
                        "domain": domain(), "tab marked": tab_marked()}

        attempt("the link opens that record — the question, the tier that answered, the steps "
                "of every tier it went through, the SQL — under the record's data domain",
                the_link_opens)
        attempt("a question asked in the other data domain is linked to that domain's record",
                lambda: the_link(supply, "ns-supply"))

        # ─── the sidebar entry (the reader is in the second data domain's Playground) ───
        def the_entry():
            entry = page.get_by_test_id("v2-nav-/query-history")
            if entry.count() != 1:
                return False, "no such entry in the sidebar"
            name = entry.inner_text().strip()
            entry.click()
            return (name == "Query history" and path() == "/query-history" and domain() == supply
                    and listed() == [asked[supply]] and tab_marked()
                    and page.locator('[data-testid="v2-shell"]').count() == 1), {
                        "entry": name, "path": path(), "domain": domain(), "listed": listed()}

        attempt("the sidebar lists Query history with the data pages, and it opens the list "
                "of the data domain the reader was in: its question, not the other domain's",
                the_entry)

        # ─── the list ───────────────────────────────────────────────────────────────
        def by_address():
            page.goto(f"{LP}/query-history")
            return domain() == sales and listed() == [asked[sales]], {
                "domain": domain(), "listed": listed()}

        attempt("the list opened by its address is the first data domain's, as every page "
                "without a data domain in its address", by_address)

        def choosing_on_the_list():
            page.goto(f"{LP}/query-history")
            listed()
            choose(supply)
            page.get_by_text(asked[supply], exact=False).first.wait_for()
            return path() == "/query-history" and domain() == supply and listed() == [
                asked[supply]], {"path": path(), "domain": domain(), "listed": listed()}

        attempt("choosing another data domain on the list stays on the list and shows that "
                "domain's questions", choosing_on_the_list)

        def a_row():
            page.goto(f"{LP}/query-history")
            listed()
            page.get_by_role("link", name=re.compile(re.escape(asked[sales][:20]))).first.click()
            on_record(asked[sales])
            return (path() == sent[asked[sales]] and "ts=" in page.url
                    and domain() == sales), page.url

        attempt("a row of the list opens its record (the row it was, by its time)", a_row)

        # ─── a record opened by its address: the page loads afresh, and a fresh page's
        #     data domain is the first of the list — unless the address names another
        def a_record_by_address():
            page.goto(f"{LP}{sent[asked[supply]]}")
            on_record(asked[supply])
            return domain() == supply and tab_marked(), {"domain": domain(),
                                                         "tab marked": tab_marked()}

        attempt("a record opened by its address shows the record's data domain, not the "
                "first one", a_record_by_address)

        def back_from_a_record():
            page.goto(f"{LP}{sent[asked[supply]]}")
            on_record(asked[supply])
            page.get_by_test_id("query-trace-back").click()
            return path() == "/query-history" and domain() == supply and listed() == [
                asked[supply]], {"path": path(), "domain": domain(), "listed": listed()}

        attempt("the list reached from a record is that record's data domain's",
                back_from_a_record)

        def choosing_on_a_record():
            page.goto(f"{LP}{sent[asked[supply]]}")
            on_record(asked[supply])
            choose(sales)
            page.get_by_text(asked[sales], exact=False).first.wait_for()
            return path() == "/query-history" and domain() == sales and listed() == [
                asked[sales]], {"path": path(), "domain": domain(), "listed": listed()}

        attempt("choosing another data domain on a record goes to that domain's list",
                choosing_on_a_record)

        # ─── the console's own language: Chinese unless English was chosen ───────────
        def in_chinese():
            page.evaluate("window.sessionStorage.setItem('walk.zh', '1'); "
                          "window.localStorage.removeItem('console.language')")
            page.goto(f"{LP}/query-history")
            page.get_by_test_id("query-history-summary").wait_for()
            names = {"sidebar": page.get_by_test_id("v2-nav-/query-history").inner_text().strip(),
                     "tab": page.get_by_test_id("coa-domain-bar").get_by_role(
                         "tab", selected=True).inner_text().strip(),
                     "heading": page.get_by_role("heading", level=1).first.inner_text().strip()}
            return all("查询历史" in name for name in names.values()), names

        attempt("in Chinese the entry, the tab and the page all say 查询历史", in_chinese)
        check("no script error on any of these pages", broke == [], broke)


def group_breadcrumbs(playwright) -> None:
    """The breadcrumb trail above every data page, in a browser.

    A crumb that leads to a page is a link to that page's own address and a click opens it;
    a group that has no page (the data semantics centre "数据语义中心",
    COA's menu sections) and the page
    that is open are text. No crumb is a link to the page it stands on, or one that
    leads nowhere, and none carries a
    placeholder address (#0, #1 …). Every page below is opened by its address; every link of
    its trail is clicked from a fresh copy of the page; every text crumb is clicked too."""
    alice = "alice@example.com"
    admin = admin_api()
    ensure_approved(playwright, admin, alice)
    patch(admin, alice, {"status": "active", "extend_days": 7})
    sales = "/namespaces/ns-sales"
    asked = f"面包屑用例问的一个问题（{secrets_token()}）"
    # address → where each crumb leads (None: text). The first crumb is always the group.
    pages: dict[str, list[str | None]] = {
        "/namespaces": [None, None, None],
        "/namespaces/create": [None, None, "/namespaces", None],
        sales: [None, "/namespaces", None],
        f"{sales}/sources": [None, sales, None],
        f"{sales}/sources/src-orders": [None, sales, f"{sales}/sources", None],
        f"{sales}/metrics": [None, sales, None, None],
        f"{sales}/ontology": [None, sales, None, None],
        f"{sales}/ontology/graph": [None, sales, None, None],
        "/playground": [None, None, None],
        "/query-history": [None, None, None],
        "/mcp": [None, None],
        # (/profile and /identity are not data pages: they redirect to the console's
        # "My access" and Users pages, whose trail the shell draws)
        "/system-health": [None, None, None],
    }
    read_trail = """() => {
      const nav = document.querySelector('[data-testid="coa-breadcrumbs"]')
        || document.querySelector('.coa-root nav');
      const list = nav && nav.querySelector('ol');
      if (!list) return null;
      const shown = (li) => li.textContent.trim() && li.getBoundingClientRect().width > 0;
      const crumbs = [...list.children].map((li, at) => ({li, at}));
      return crumbs.filter((x) => shown(x.li)).map(({li, at}) => {
        const a = li.querySelector('a');
        return {at, text: li.textContent.trim(), href: a ? a.getAttribute('href') : null,
                link: Boolean(a), button: Boolean(a) && a.getAttribute('role') === 'button',
                current: Boolean(li.querySelector('[aria-current="page"]'))};
      });
    }"""

    with browser_context(playwright) as context:
        context.set_default_timeout(20_000)
        page = context.new_page()
        broke: list[str] = []
        page.on("pageerror", lambda error: broke.append(str(error)[:200]))
        sso(page, alice)
        check("signed in to the console", in_console(page))

        def where() -> str:
            parts = urllib.parse.urlsplit(page.url)
            return parts.path + (f"?{parts.query}" if parts.query else "") + (
                f"#{parts.fragment}" if parts.fragment else "")

        def trail() -> list[dict]:
            """The trail once it has stopped changing (a page publishes its own after it
            mounts; a data domain's link appears when the domain has answered)."""
            page.wait_for_load_state("networkidle")
            seen, same = None, 0
            for _ in range(40):
                now = page.evaluate(read_trail)
                same = same + 1 if now and now == seen else 0
                if same >= 3:
                    return now
                seen = now
                page.wait_for_timeout(250)
            return seen or []

        def crumb(found: dict):
            nav = page.locator('[data-testid="coa-breadcrumbs"], .coa-root nav').first
            return nav.locator("ol").first.locator(":scope > li").nth(found["at"])

        # a stored question, for the one trail that leads back to the history list
        record = page.evaluate(
            """async ([question, id]) => {
              const answer = await fetch('/api/coa/agentcore/serve/', {method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-Launchpad-Data': '1'},
                body: JSON.stringify({query: question, namespace: 'ns-sales', requestId: id,
                                      stream: true})});
              await answer.text();
              return answer.status;
            }""", [asked, f"crumbs-{secrets_token()}"])
        page.goto(f"{LP}/query-history")
        page.get_by_text(asked, exact=False).first.wait_for()
        page.get_by_role("link", name=re.compile(re.escape(asked[:12]))).first.click()
        page.get_by_test_id("query-trace-sql").wait_for()
        record_address = where()
        check("a stored question to walk back from", record == 200
              and record_address.startswith("/query-history/ns-sales/"), record_address)
        pages[record_address] = [None, None, "/query-history", None]

        shapes, placeholders, moved, strayed, wrong_page = {}, [], [], [], []
        links = 0
        for address in pages:
            page.goto(f"{LP}{address}")
            found = trail()
            shapes[address] = [c["href"] if c["link"] and not c["button"] else None for c in found]
            placeholders += [f"{address}: {c['text']} → {c['href']}" for c in found
                             if c["link"] and not c["button"]
                             and not (c["href"] or "").startswith("/")]
            # a crumb that is text: clicking it changes nothing
            for c in found:
                if c["link"]:
                    continue
                crumb(c).click()
                page.wait_for_timeout(150)
                if where() != address:
                    moved.append(f"{address}: {c['text']} → {where()}")
                    page.goto(f"{LP}{address}")
                    trail()
            # a crumb that is a link: from a fresh copy of the page, it opens its page
            for c in found:
                if not c["link"] or c["button"]:
                    continue
                links += 1
                page.goto(f"{LP}{address}")
                trail()
                crumb(c).locator("a").click()
                page.wait_for_timeout(300)
                there = trail()
                if where() != c["href"]:
                    strayed.append(f"{address}: {c['text']} → {where()}, not {c['href']}")
                elif not there or there[-1]["text"] != c["text"]:
                    wrong_page.append(
                        f"{address}: {c['text']} opened a page that calls itself "
                        f"{there[-1]['text'] if there else None}")

        check("every data page has a trail, and it starts with the sidebar's group as text",
              all(found for found in shapes.values())
              and page.evaluate(read_trail) is not None, {a: len(s) for a, s in shapes.items()})
        check("no crumb is a link to a placeholder (#0, #1 …): a link carries the address of "
              "a page of the console", placeholders == [], placeholders[:6])
        wrong = {a: {"found": shapes[a], "expected": leads} for a, leads in pages.items()
                 if shapes[a] != leads}
        check("which crumbs are links, and where each leads, is as designed on all "
              f"{len(pages)} pages: a group without a page and the open page are text",
              wrong == {}, wrong)
        check("clicking a text crumb leaves the reader where they are (数据语义中心 and 管理 "
              "on the data-domain list)", moved == [], moved[:6])
        check(f"each of the {links} links, clicked from a fresh copy of its page, lands on "
              "the address it carries", links >= 8 and strayed == [], strayed[:6])
        check("and the page it lands on is the one the crumb names (that page's own trail "
              "ends with the crumb's words)", wrong_page == [], wrong_page[:6])

        # ─── the data-domain list, read as a person sees it ──────────────────────────
        page.goto(f"{LP}/namespaces")
        found = trail()
        check("the data-domain list reads 数据语义中心 › 管理 › 数据域, none of them a link, the "
              "last marked as the page that is open",
              [c["text"] for c in found] == ["数据语义中心", "管理", "数据域"]
              and not any(c["link"] for c in found)
              and [c["current"] for c in found] == [False, False, True],
              [{k: c[k] for k in ("text", "href", "link", "current")} for c in found])

        # ─── a link is a real address: opened in a new tab it is the same page ───────
        page.goto(f"{LP}{sales}/sources")
        found = trail()
        target = next((c["href"] for c in found if c["link"]), None)
        other = context.new_page()
        other.goto(f"{LP}{target}" if target and target.startswith("/") else f"{LP}/")
        other.wait_for_load_state("networkidle")
        opened = urllib.parse.urlsplit(other.url)
        check("a crumb's address opened in a new tab is that page (not the page one came "
              "from with #1 after it)",
              target == sales and opened.path == sales and not opened.fragment
              and other.locator('[data-testid="v2-shell"]').count() == 1, other.url)
        other.close()
        # The stand-in answers a handful of reads; a page that asks for more gets its 404
        # ("no canned answer"), and the induction page lets that one escape as an uncaught
        # error. That is the stand-in's limit and the page's own business, not a trail's.
        refused = [error for error in broke if "no canned answer" in error]
        check("no script error on any of these pages (other than a page's own uncaught "
              "refusal from the stand-in)", [e for e in broke if e not in refused] == [],
              {"errors": [e for e in broke if e not in refused],
               "uncaught refusals of the stand-in": len(refused)})


def group_product_name(playwright) -> None:
    """The product's name wherever a person reads it: the sign-in page, the top bar, a data
    page and the browser tab — "Launchpad-CN with Context", with the region note in the
    reader's language on the pages, as a small tag beside the name (frontend/src/lib/product.ts,
    frontend/src/v2/Brand.tsx, `v2.brandRegion`)."""
    alice = "alice@example.com"
    admin = admin_api()
    ensure_approved(playwright, admin, alice)
    patch(admin, alice, {"status": "active", "extend_days": 7})
    name, zh, en = ("Launchpad-CN with Context", "Launchpad-CN with Context · 中国区专用",
                    "Launchpad-CN with Context · China Region")

    def brand(page: Page) -> str:
        """The name and the tag beside it, as "<name> · <tag>"."""
        mark = page.locator(".v2-brand").first
        return (f'{mark.locator(".v2-brand-name").inner_text().strip()} · '
                f'{mark.get_by_test_id("v2-brand-region").inner_text().strip()}')

    with browser_context(playwright) as context:
        page = context.new_page()
        page.goto(LOCAL_SIGN_IN)  # the console's own sign-in page (the way in goes straight on)
        page.get_by_test_id("auth-local-form").wait_for()
        check("the sign-in page shows the product's name, and so does the browser tab",
              brand(page) == zh and page.title() == name,
              {"page": brand(page), "tab": page.title()})
        sso(page, alice)
        check("signed in to the console", in_console(page))
        check("the top bar shows it", brand(page) == zh and page.title() == name,
              {"page": brand(page), "tab": page.title()})
        page.goto(f"{LP}/namespaces")
        page.get_by_test_id("coa-root").wait_for()
        page.wait_for_load_state("networkidle")
        check("and it stays on a data page", brand(page) == zh and page.title() == name,
              {"page": brand(page), "tab": page.title()})

        page.set_viewport_size({"width": 390, "height": 800})
        page.goto(f"{LP}/v2")
        page.locator(".v2-brand").first.wait_for()
        fits = page.evaluate(
            "() => ({page: document.documentElement.scrollWidth <= window.innerWidth,"
            " bar: (() => { const b = document.querySelector('.v2-top');"
            " return b.scrollWidth <= b.clientWidth + 1; })()})")
        check("on a phone-wide window the longer name does not push the page or the top bar "
              "sideways", fits["page"] and fits["bar"], fits)
        page.set_viewport_size({"width": 1280, "height": 720})

        page.evaluate("window.localStorage.setItem('console.language', 'en')")
        page.goto(f"{LP}/v2")
        page.locator(".v2-brand").first.wait_for()
        check("in English the region note is English", brand(page) == en and page.title() == name,
              {"page": brand(page), "tab": page.title()})


def group_navigation(playwright) -> None:
    """The shell's navigation:
    the top bar switches between the workbench, chat and the centres; the sidebar is the open
    centre's pages; every page has its breadcrumbs in the bar under the top bar; a business
    user has the workbench and chat and their own pages under their name. On an ordinary
    computer's window: 1280 to 1920 px wide."""
    # bob is the administrator (as the core walk leaves him: the last-admin guard pins the
    # only administrator row, so he stays one); alice is the business user
    alice, bob = "alice@example.com", "bob@example.com"
    admin = admin_api()
    ensure_approved(playwright, admin, bob, role="admin")
    patch(admin, bob, {"status": "active", "extend_days": 7})
    ensure_approved(playwright, admin, alice)
    patch(admin, alice, {"status": "active", "extend_days": 7, "role": "member"})

    def top(page: Page) -> list[str]:
        return [text.strip() for text in page.locator('[data-testid="v2-centers"] a').all_inner_texts()]

    def open_entry(page: Page) -> str | None:
        on = page.locator('[data-testid="v2-centers"] a.on')
        return on.inner_text().strip() if on.count() else None

    def sidebar(page: Page) -> list[tuple[str, str]]:
        return page.locator("aside.v2-side a.v2-side-item").evaluate_all(
            "links => links.map(a => [a.textContent.trim(), a.getAttribute('href')])")

    def crumbs(page: Page) -> list[str]:
        return [text.strip() for text in page.locator('[data-testid="v2-crumb-bar"] li').all_inner_texts()]

    def settled(page: Page) -> None:
        page.wait_for_selector('[data-testid="v2-shell"]')
        page.wait_for_load_state("networkidle")

    def open_centre(page: Page, centre: str) -> None:
        page.locator('[data-testid="v2-centers"] a', has_text=centre).click()
        page.locator('[data-testid="v2-centers"] a.on', has_text=centre).wait_for()
        page.locator('[data-testid="v2-side-title"]', has_text=centre).wait_for()
        settled(page)

    centres = ["Agent 中心", "数据语义中心", "评估中心", "配置中心"]
    with browser_context(playwright) as context:
        page = context.new_page()
        page.set_viewport_size({"width": 1440, "height": 900})
        sso(page, bob)
        check("signed in as an administrator", in_console(page) and status_of(page)["role"] == "admin")
        settled(page)
        page.wait_for_function(
            "() => document.querySelectorAll('[data-testid=\"v2-centers\"] a').length >= 6")
        check("the top bar: the workbench, chat and the four centres, in this order",
              top(page) == ["工作台", "对话", *centres], top(page))
        check("the workbench is open, has no sidebar, and its breadcrumb is its own name",
              open_entry(page) == "工作台" and page.locator("aside.v2-side").count() == 0
              and crumbs(page) == ["工作台"],
              {"open": open_entry(page), "sidebar": page.locator("aside.v2-side").count(), "crumbs": crumbs(page)})

        # the workbench carries the data semantics centre for whoever has it in the top bar:
        # a tile among the figures, the centre's four pages and the
        # data domains under the lifecycle
        page.get_by_test_id("v2-home-data-domain").first.wait_for()
        data_card = {
            "tile": page.get_by_test_id("v2-kpi-domains").locator(".v").inner_text().strip(),
            "entries": page.locator('[data-testid^="v2-home-data-entry-"]').evaluate_all(
                "links => links.map(a => [a.querySelector('.t').textContent.trim(), a.getAttribute('href')])"),
            "domains": page.get_by_test_id("v2-home-data-domain").evaluate_all(
                "links => links.map(a => [a.textContent.trim(), a.getAttribute('href')])"),
            "after": page.evaluate(
                "() => [...document.querySelector('.v2-home-main').children].map(c => c.getAttribute('data-testid'))"
                ".indexOf('v2-home-data')"),
        }
        check("the workbench shows the data semantics centre: the number of data domains among the figures, "
              "its four pages and the domains in a card right under the lifecycle",
              data_card == {"tile": "2",
                            "entries": [["数据域", "/namespaces"], ["演练场", "/playground"],
                                        ["查询历史", "/query-history"], ["MCP 接入", "/mcp"]],
                            "domains": [["销售数据域", "/namespaces/ns-sales"], ["供应链数据域", "/namespaces/ns-supply"]],
                            "after": 1}, data_card)
        page.get_by_test_id("v2-home-data-domain").first.click()
        page.wait_for_url(re.compile(r"/namespaces/ns-sales$"))
        try:   # the data pages' chunk loads first; until then the shell still shows the workbench
            page.locator('[data-testid="v2-centers"] a.on', has_text="数据语义中心").wait_for(timeout=30_000)
        except Exception:  # noqa: BLE001 — reported below with what is on the page
            pass
        settled(page)
        check("a data domain on the workbench opens that domain, in the data semantics centre",
              open_entry(page) == "数据语义中心", {"url": page.url, "open": open_entry(page)})

        # the data service does not answer: the card says so and asks again on request; the
        # rest of the workbench is whole, and nothing is asked a second time by itself
        # (counted by the page that asked: the data page left behind may still be reading)
        asked: list[str] = []
        page.on("request", lambda request: asked.append(urllib.parse.urlsplit(request.url).path)
                if "/api/coa/data/" in request.url
                and urllib.parse.urlsplit(request.headers.get("referer", "")).path == "/v2" else None)
        down = re.compile(r"/api/coa/data/namespaces(\?.*)?$")
        context.route(down, lambda route: route.fulfill(
            status=503, content_type="application/json", body='{"message": "Service Unavailable"}'))
        page.goto(f"{LP}/v2")
        page.get_by_test_id("v2-home-data-unavailable").wait_for()
        settled(page)
        page.wait_for_timeout(1500)
        outage = {
            "notice": page.get_by_test_id("v2-home-data-unavailable").inner_text().strip(),
            "tile": page.get_by_test_id("v2-kpi-domains").locator(".v").inner_text().strip(),
            "figures": page.locator('[data-testid^="v2-kpi-"]').count(),
            "steps": page.locator('[data-testid^="v2-home-step-"]').count(),
            "entries": page.locator('[data-testid^="v2-home-data-entry-"]').count(),
            "centre listed": "数据语义中心" in top(page),
            "errors": page.locator('.v2-alert.error').count(),
            # the shell's check and the workbench's one request: two, and no more while waiting
            "list requests": asked.count("/api/coa/data/namespaces"),
        }
        check("while the data service does not answer, the card says so with a way to try again, "
              "and the rest of the workbench is as it was",
              "数据语义服务暂时没有应答（HTTP 503）" in outage["notice"] and outage["tile"] == "—"
              and outage["figures"] == 6 and outage["steps"] == 6 and outage["entries"] == 4
              and outage["centre listed"] and outage["errors"] == 0 and outage["list requests"] == 2, outage)
        context.unroute(down)
        page.get_by_test_id("v2-home-data-retry").click()
        page.get_by_test_id("v2-home-data-domain").first.wait_for()
        check("asked again once the service answers: the data domains are back",
              page.get_by_test_id("v2-home-data-unavailable").count() == 0
              and page.get_by_test_id("v2-kpi-domains").locator(".v").inner_text().strip() == "2",
              page.get_by_test_id("v2-kpi-domains").inner_text())

        # every centre: its entry opens its first page; the sidebar is that centre's pages
        # and nothing else; each of them opens, is marked, and is named in the breadcrumbs
        walked: dict[str, list[str]] = {}
        problems: list[Any] = []
        for centre in centres:
            open_centre(page, centre)
            entries = sidebar(page)
            first = entries[0][1] if entries else None
            if (open_entry(page) != centre or page.get_by_test_id("v2-side-title").inner_text().strip() != centre
                    or first is None or urllib.parse.urlsplit(page.url).path != first):
                problems.append({"centre": centre, "open": open_entry(page), "url": page.url, "first": first})
                continue
            walked[centre] = [label for label, _ in entries]
            for label, href in entries:
                page.locator(f'aside.v2-side a.v2-side-item[href="{href}"]').click()
                try:   # the page's chunk loads, then the shell follows the address
                    page.locator(f'aside.v2-side a.v2-side-item.active[href="{href}"]').wait_for(timeout=20_000)
                    # a data page publishes its own trail once its layout is up (the first one
                    # loads the data pages' chunk: on a busy machine after the network is idle)
                    page.locator('[data-testid="v2-crumb-bar"] li').first.wait_for(timeout=20_000)
                except Exception:  # noqa: BLE001 — reported below with what is on the page
                    pass
                settled(page)
                active = page.locator("aside.v2-side a.v2-side-item.active")
                trail = crumbs(page)
                refused = (page.get_by_test_id("v2-no-permission").count()
                           + page.get_by_test_id("notfound-body").count())
                if (urllib.parse.urlsplit(page.url).path != href or active.count() != 1
                        or active.inner_text().strip() != label or open_entry(page) != centre
                        or not trail or trail[0] != centre or refused):
                    problems.append({"centre": centre, "page": label, "url": page.url, "crumbs": trail,
                                     "active": active.all_inner_texts(), "refused": refused})
        check("each centre's entry opens its first page, and every page of its sidebar opens, "
              "is marked as open and starts its breadcrumbs with the centre", problems == [],
              problems or walked)
        check("the sidebars are the centres' own pages",
              # no page about people there: a person's roles are under "My access" and in Users
              walked.get("数据语义中心") == ["数据域", "演练场", "查询历史", "MCP 接入"]
              # the evaluation centre's second entry is the plan wizard (frontend nav.ts)
              and walked.get("评估中心", [])[:2] == ["评估总览", "生成评估方案"]
              and walked.get("Agent 中心", [None])[0] == "Agent"
              and walked.get("配置中心", [None])[0] == "模型" and "用户" in walked.get("配置中心", []), walked)
        # the tool policy is a page of the Agent centre, not of the configuration centre, right
        # after the gateways it guards. It is listed only while the
        # deployment exposes the module: the navigation is asked what the back end says
        policy_on = "policy" in page.evaluate("fetch('/api/capabilities').then(r => r.json())").get("features", [])
        agent_side = walked.get("Agent 中心", [])
        after_gateway = (agent_side[agent_side.index("工具与网关") + 1]
                         if "工具与网关" in agent_side and agent_side.index("工具与网关") + 1 < len(agent_side) else None)
        check("the tool policy is a page of the Agent centre, right after the gateways, "
              "and not of the configuration centre",
              "工具策略" not in walked.get("配置中心", [])
              and (after_gateway == "工具策略" if policy_on else "工具策略" not in agent_side),
              {"policy feature": policy_on, "Agent 中心": agent_side, "配置中心": walked.get("配置中心")})

        # the playground is 演练场, and says under its
        # title what it is for — in words, not as a warning
        page.goto(f"{LP}/playground")
        page.locator("h1", has_text="演练场").wait_for()
        settled(page)
        purpose = "这里只用于测试和演练数据问答，正式使用请通过 Agent。"
        playground = {
            "title": page.locator("h1").first.inner_text().strip(),
            "crumbs": crumbs(page),
            "active": page.locator("aside.v2-side a.v2-side-item.active").all_inner_texts(),
            "purpose": page.get_by_text(purpose, exact=True).count(),
            "as a warning": page.locator('[class*="awsui_alert"], [class*="awsui_flash"]', has_text=purpose).count(),
        }
        check("the playground is named 演练场 in the sidebar, the breadcrumbs and its title, and says "
              "under the title that it is for testing and rehearsal only",
              playground["title"] == "演练场" and playground["crumbs"][-1:] == ["演练场"]
              and playground["active"] == ["演练场"] and playground["purpose"] == 1
              and playground["as a warning"] == 0, playground)

        page.locator('[data-testid="v2-centers"] a', has_text="对话").click()
        page.locator('[data-testid="v2-centers"] a.on', has_text="对话").wait_for()
        settled(page)
        check("chat has no sidebar", open_entry(page) == "对话" and page.locator("aside.v2-side").count() == 0,
              {"open": open_entry(page), "url": page.url})

        # addresses do not follow the grouping: a classic address lands on its page as well
        landed = {}
        for address, path, centre in (("/agents", "/v2/agents", "Agent 中心"), ("/chat", "/v2/chat", "对话"),
                                  ("/registry", "/v2/registry", "Agent 中心"),
                                  ("/v2/connections", "/v2/connections", "Agent 中心"),
                                  ("/v2/policy", "/v2/policy", "Agent 中心"),
                                  ("/v2/settings/model-providers", "/v2/settings/model-providers", "配置中心"),
                                  ("/v2/eval/tasks", "/v2/eval/tasks", "评估中心"),
                                  ("/query-history", "/query-history", "数据语义中心")):
            page.goto(f"{LP}{address}")
            settled(page)
            landed[address] = (urllib.parse.urlsplit(page.url).path, open_entry(page))
            if landed[address] == (path, centre):
                del landed[address]
        check("every address opens its page under its centre, a classic address included",
              landed == {}, landed)

        # a sub-page: the page's own crumb becomes the way back
        page.goto(f"{LP}/v2/agents?view=new")
        settled(page)
        back = page.get_by_test_id("v2-crumb-link")
        check("on a sub-page the page's crumb is a link back to it, the centre stays text",
              crumbs(page) == ["Agent 中心", "Agent"] and back.count() == 1
              and back.get_attribute("href") == "/v2/agents"
              and page.get_by_test_id("v2-crumb-text").inner_text().strip() == "Agent 中心", crumbs(page))

        # a data page: its own trail, drawn in the same bar, starting with its centre
        page.goto(f"{LP}/namespaces/ns-sales/sources")
        page.get_by_test_id("coa-root").wait_for()
        page.wait_for_load_state("networkidle")
        in_bar = page.locator('[data-testid="v2-crumb-bar"] [data-testid="coa-breadcrumbs"]')
        check("a data page's breadcrumbs are in the shell's bar, not in a toolbar of their own, "
              "and start with the data semantics centre",
              in_bar.count() == 1 and page.get_by_test_id("coa-breadcrumbs").count() == 1
              and crumbs(page)[:1] == ["数据语义中心"] and len(crumbs(page)) >= 3, crumbs(page))

        # fold the sidebar away; the choice is kept across a reload
        page.goto(f"{LP}/v2/agents")
        settled(page)
        page.get_by_test_id("v2-side-toggle").click()
        gone = page.locator("aside.v2-side").count() == 0
        page.reload()
        settled(page)
        kept = page.locator("aside.v2-side").count() == 0
        page.get_by_test_id("v2-side-toggle").click()
        check("the sidebar folds away, stays folded after a reload, and comes back",
              gone and kept and page.locator("aside.v2-side").count() == 1, {"gone": gone, "kept": kept})

        # Help and announcements
        page.get_by_test_id("v2-help").click()
        videos = page.get_by_test_id("v2-help-list").get_by_role("menuitem")
        names = videos.all_inner_texts()
        videos.first.click()
        settled(page)
        at_videos = urllib.parse.urlsplit(page.url).path
        page.get_by_test_id("v2-top-announcements").click()
        settled(page)
        check("Help leads to the video introductions, the bell to the announcements",
              names == ["视频介绍"] and at_videos == "/v2/videos"
              and urllib.parse.urlsplit(page.url).path == "/v2/announcements",
              {"help": names, "videos": at_videos, "bell": page.url})

        # an ordinary computer's window: everything of the top bar is on it, the product's
        # name whole, nothing scrolls sideways
        fits = {}
        for width, height in ((1280, 720), (1366, 768), (1440, 900), (1920, 1080)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto(f"{LP}/v2/eval/tasks")
            settled(page)
            fits[width] = page.evaluate(
                "() => { const bar = document.querySelector('.v2-top');"
                " const name = document.querySelector('.v2-brand-name');"
                " const inside = (e) => { const b = e.getBoundingClientRect(); return b.left >= 0 && b.right <= window.innerWidth + 0.5 && b.width > 0; };"
                " return { page: document.documentElement.scrollWidth <= window.innerWidth,"
                " bar: bar.scrollWidth <= bar.clientWidth + 1, name: name.scrollWidth <= name.clientWidth + 1,"
                " tag: inside(document.querySelector('[data-testid=\"v2-brand-region\"]')),"
                " entries: [...document.querySelectorAll('[data-testid=\"v2-centers\"] a')].filter(inside).length,"
                " right: [...document.querySelector('.v2-top-right').children].every(inside),"
                " sidebar: inside(document.querySelector('aside.v2-side')) }; }")
        ok = all(f["page"] and f["bar"] and f["name"] and f["tag"] and f["entries"] == 6 and f["right"]
                 and f["sidebar"] for f in fits.values())
        check("at 1280, 1366, 1440 and 1920 px wide: six entries, the environment, announcements, Help, "
              "the language and the user menu all on the window, the product's name whole, "
              "no sideways scrolling", ok, fits)
        page.set_viewport_size({"width": 1440, "height": 900})

        # English
        page.evaluate("window.localStorage.setItem('console.language', 'en')")
        page.goto(f"{LP}/v2/agents")
        settled(page)
        check("in English the entries carry their English names",
              top(page) == ["Workbench", "Chat", "Agents", "Data semantics", "Evaluation", "Configuration"]
              and page.get_by_test_id("v2-side-title").inner_text().strip() == "Agents", top(page))
        page.evaluate("window.localStorage.removeItem('console.language')")

        # sign-out is in the user menu
        page.goto(f"{LP}/v2")
        settled(page)
        page.get_by_test_id("v2-user-menu").click()
        items = [text.strip() for text in
                 page.get_by_test_id("v2-user-menu-list").get_by_role("menuitem").all_inner_texts()]
        page.get_by_test_id("v2-sign-out").click()
        page.wait_for_selector('[data-testid="auth-sso-button"]')
        check("an administrator's user menu is the sign-out, and it signs out",
              items == ["退出登录"], items)

    # ─── a business user: the default of a newly approved member ───────────────────
    with browser_context(playwright) as context:
        # what COA says to somebody who holds no grant on any data domain (this
        # environment's stand-in for COA answers everybody; the refusal is put in front)
        def no_grant(route):
            path = urllib.parse.urlsplit(route.request.url).path
            if path.endswith("/principals/me/grants"):
                return route.fulfill(status=200, content_type="application/json", body='{"grants": []}')
            return route.fulfill(status=403, content_type="application/json", body='{"message": "Forbidden"}')

        context.route(re.compile(r"/api/coa/data/(namespaces|principals/me/grants)(\?.*)?$"), no_grant)
        page = context.new_page()
        page.set_viewport_size({"width": 1366, "height": 768})
        data_requests: list[str] = []
        page.on("request", lambda request: data_requests.append(urllib.parse.urlsplit(request.url).path)
                if "/api/coa/data/" in request.url else None)
        sso(page, alice)
        check("signed in as a business user",
              in_console(page) and status_of(page)["role"] == "member"
              and status_of(page)["permissions"] == ["identity.grant"], status_of(page).get("permissions"))
        settled(page)
        page.wait_for_function(
            "() => document.querySelectorAll('[data-testid=\"v2-centers\"] a').length >= 2")
        page.wait_for_timeout(1500)   # the answer about data grants has arrived
        entries = top(page)
        check("a business user without a grant on the data pages: the top bar is the workbench and chat",
              entries == ["工作台", "对话"], entries)
        check("no sidebar on the workbench", page.locator("aside.v2-side").count() == 0, page.url)
        # the workbench of somebody without a grant: nothing of the data semantics centre, no
        # error, and no request COA would refuse beyond the shell's own check (a refused list,
        # then the person's grants: the workbench's reader would add a list without that pair)
        lists = data_requests.count("/api/coa/data/namespaces")
        own = data_requests.count("/api/coa/data/principals/me/grants")
        without = {
            "card": page.get_by_test_id("v2-home-data").count(),
            "tile": page.get_by_test_id("v2-kpi-domains").count(),
            "row": page.get_by_test_id("v2-health-data").count(),
            "figures": page.locator('[data-testid^="v2-kpi-"]').count(),
            "errors": page.locator(".v2-alert.error, .v2-alert.warn").count(),
            "requests": sorted(set(data_requests)), "lists": lists, "grants": own,
        }
        check("without a grant the workbench shows nothing of the data semantics centre, reports no "
              "error, and asks COA nothing beyond the shell's one check",
              without["card"] == 0 and without["tile"] == 0 and without["row"] == 0
              and without["figures"] == 5 and without["errors"] == 0
              and without["requests"] == ["/api/coa/data/namespaces", "/api/coa/data/principals/me/grants"]
              and 1 <= lists == own, without)
        page.locator('[data-testid="v2-centers"] a', has_text="对话").click()
        page.locator('[data-testid="v2-centers"] a.on', has_text="对话").wait_for()
        settled(page)
        chat_sidebar = page.locator("aside.v2-side").count()
        page.get_by_test_id("v2-user-menu").click()
        mine = [text.strip() for text in
                page.get_by_test_id("v2-user-menu-list").get_by_role("menuitem").all_inner_texts()]
        check("no sidebar on chat either; their own page and the sign-out are under their name",
              # nav.ts: the personal pages (external credentials, API access, what the account
              # may do), then the sign-out
              chat_sidebar == 0 and mine == ["外部凭证", "API 访问", "我的权限", "退出登录"],
              {"sidebar": chat_sidebar, "user menu": mine})
        page.get_by_test_id("v2-account-/v2/connections").click()
        page.locator('[data-testid="v2-crumb-current"]', has_text="外部凭证").wait_for()
        settled(page)
        check("their own page opens from the user menu, without a sidebar; its breadcrumb is its own name",
              urllib.parse.urlsplit(page.url).path == "/v2/connections"
              and page.locator("aside.v2-side").count() == 0 and crumbs(page) == ["外部凭证"]
              and open_entry(page) is None,
              {"url": page.url, "crumbs": crumbs(page), "open": open_entry(page)})

        page.goto(f"{LP}/v2/agents")
        page.get_by_test_id("v2-no-permission").wait_for()
        check("a page of another permission, typed by hand: told so, the page is not opened",
              "需要" in page.get_by_test_id("v2-no-permission").inner_text(), page.url)

        page.goto(f"{LP}/namespaces")
        page.get_by_test_id("coa-no-grant").wait_for()
        check("a data page typed by hand still answers (no grant yet), and its centre is shown while "
              "it is open", open_entry(page) == "数据语义中心"
              # four pages: the pages about people are in the configuration centre
              and page.locator("aside.v2-side a.v2-side-item").count() == 4,
              {"open": open_entry(page), "top": top(page),
               "sidebar": page.locator("aside.v2-side a.v2-side-item").all_inner_texts()})

        # the same person once COA answers: the centre is listed
        context.unroute(re.compile(r"/api/coa/data/(namespaces|principals/me/grants)(\?.*)?$"))
        page.goto(f"{LP}/v2")
        settled(page)
        page.wait_for_function(
            "() => [...document.querySelectorAll('[data-testid=\"v2-centers\"] a')]"
            ".some(a => a.textContent.trim() === '数据语义中心')")
        check("holding a grant there, the same business user has the data semantics centre too",
              top(page) == ["工作台", "对话", "数据语义中心"], top(page))
        page.get_by_test_id("v2-home-data-domain").first.wait_for()
        mine = {
            "steps": page.locator('[data-testid^="v2-home-step-"]').evaluate_all(
                "links => links.map(a => a.getAttribute('data-testid'))"),
            "entries": page.locator('[data-testid^="v2-home-data-entry-"]').count(),
            "domains": page.get_by_test_id("v2-home-data-domain").all_inner_texts(),
            "tile": page.get_by_test_id("v2-kpi-domains").locator(".v").inner_text().strip(),
        }
        check("and their workbench: the one step they have, and the data semantics card with the "
              "domains they may see",
              mine == {"steps": ["v2-home-step-chat"], "entries": 4,
                       "domains": ["销售数据域", "供应链数据域"], "tile": "2"}, mine)


def secrets_token() -> str:
    """A few characters that make a question this walk's own."""
    return base64.b32encode(os.urandom(5)).decode().lower()


def group_tabs(playwright) -> None:
    """Several tabs of one browser opened at once without a console session (a browser that
    restores its tabs): each starts a sign-in of its own, and each must land on its own page."""
    print("== several tabs at once", flush=True)
    admin = admin_api()
    bob = "bob@example.com"
    ensure_approved(playwright, admin, bob)
    pages = ["/v2/agents", "/v2/chat", "/v2/settings/users", "/v2/eval"]

    with browser_context(playwright) as context:
        page = context.new_page()
        sso(page, bob)
        check("tabs: signed in once, so the provider's session is alive", in_console(page))
        # the console's cookies go (they are all under /api); the provider's stay
        kept = [c for c in context.cookies() if not c["path"].startswith("/api")]
        context.clear_cookies()
        context.add_cookies(kept)
        page.close()
        tabs = [context.new_page() for _ in pages]
        callbacks: list[str] = []
        context.on("response", lambda r: callbacks.append(r.headers.get("location", ""))
                   if "/api/auth/oidc/callback" in r.url else None)
        for tab, path in zip(tabs, pages, strict=True):
            tab.goto(f"{LP}{path}", wait_until="commit")  # all four start before any is back
        landed = {}
        for tab, path in zip(tabs, pages, strict=True):
            in_console(tab)
            landed[path] = tab.url.removeprefix(LP)
        check("tabs: four tabs opened at once with the provider's session alive each land on "
              "their own page, none told that the sign-in did not complete",
              landed == {path: path for path in pages}
              and not any("auth_error" in location for location in callbacks),
              {"landed": landed, "callbacks": [location.split("?")[0] for location in callbacks]})

    with browser_context(playwright) as context:
        first, second = context.new_page(), context.new_page()
        first.goto(f"{LP}/v2/agents")
        first.wait_for_selector("#username")
        second.goto(f"{LP}/v2/chat")
        second.wait_for_selector("#username")
        keycloak_login(first, bob)  # the password typed in the tab opened first
        check("tabs: two tabs at the provider's page, the password typed in the first: that tab "
              "lands on its own page", in_console(first) and first.url == f"{LP}/v2/agents", first.url)
        second.reload()
        in_console(second)
        check("tabs: ... and the second, opened again, is signed in on its own page",
              second.url == f"{LP}/v2/chat", second.url)

    with browser_context(playwright) as context:
        page = context.new_page()
        for _ in range(6):  # the console goes to the provider's page by itself, six times
            page.goto(f"{LP}/")
            page.wait_for_selector("#username")
        page.goto(f"{LP}/v2/agents")
        page.get_by_test_id("auth-ended").wait_for()
        check("brake: the seventh time within a minute the console stops on its own page, says "
              "why and offers the button",
              on_console(page) and "自动去了好几次统一登录" in page.get_by_test_id("auth-ended").inner_text()
              and page.get_by_test_id("auth-sso-button").is_visible(),
              page.get_by_test_id("auth-ended").inner_text())
        page.get_by_test_id("auth-sso-button").click()
        page.wait_for_selector("#username")
        check("brake: ... and the button still leads to the provider's sign-in", at_keycloak(page))


def group_cookie_budget(playwright) -> None:
    """Sign-ins started over and over, each returning to a page of the longest address a
    transaction carries (256 characters, `auth.OIDC_TX_NEXT_MOST`; a longer one is not carried
    and makes a smaller cookie): the browser's cookies must never grow past what nginx takes
    in one header line, or every /api/auth/* request of that browser is refused (400) until
    they expire. A page of another site can open these in a window."""
    print("== sign-ins started over and over", flush=True)
    longest = "/v2/agents?q=" + "a" * (256 - len("/v2/agents?q="))
    with browser_context(playwright) as context:
        page = context.new_page()
        answers = []
        for _ in range(20):
            answer = page.goto(f"{LP}/api/auth/oidc/login?next={urllib.parse.quote(longest)}")
            answers.append(answer.status if answer else None)
        held = [c for c in context.cookies() if c["name"].startswith("launchpad_oidc_tx")]
        size = sum(len(c["name"]) + 1 + len(c["value"]) + 2 for c in held)
        status = page.request.get(f"{LP}/api/auth/status")
        check("budget: twenty sign-ins started with the longest page leave the browser's "
              "transaction cookies within 4 KB, and /api/auth/status still answers 200 through nginx",
              status.status == 200 and size <= 4096 and all(code == 200 for code in answers),
              {"status": status.status, "cookies": len(held), "bytes": size, "answers": sorted(set(answers))})
        page.goto(f"{LP}/")
        page.wait_for_selector("#username, [data-testid=auth-local-form], [data-testid=auth-sso-button]")
        check("budget: ... and opening the console still goes on to the provider's sign-in",
              at_keycloak(page), page.url.split("?")[0])


GROUPS = {
    "core": group_core,
    "tabs": group_tabs,
    "cookiebudget": group_cookie_budget,
    "identities": group_identities,
    "refusals": group_refusals,
    "backchannel": group_backchannel,
    "outage": group_admin_and_outage,
    "trust": group_trust,
    "datapages": group_data_pages,
    "datalimits": group_data_limits,
    "queryhistory": group_query_history,
    "breadcrumbs": group_breadcrumbs,
    "productname": group_product_name,
    "navigation": group_navigation,
}


def main(argv: list[str]) -> int:
    names = argv or list(GROUPS)
    with sync_playwright() as playwright:
        for name in names:
            print(f"== {name}", flush=True)
            try:
                GROUPS[name](playwright)
            except Exception as exc:  # noqa: BLE001 — a broken walk is a failed check
                check(f"{name}: the walk itself broke", False, f"{type(exc).__name__}: {exc}"[:400])
    failed = [r for r in RESULTS if not r["pass"]]
    (STATE / "results.json").write_text(json.dumps(RESULTS, indent=2, ensure_ascii=False))
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
