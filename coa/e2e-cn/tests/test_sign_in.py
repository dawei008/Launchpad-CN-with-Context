"""Simulated-page tests of the sign-in the items share (lib/browser.py, lib/auth.py, lib/oidc.py).

A local HTTP server plays what a sign-in passes through, with the ids and routes the real
ones have (the real ones are walked in tests/console_local, on a real Keycloak):

- the console: opened without a session it goes straight on to the realm's sign-in; its own
  page, with the one unified sign-in button, only when a sign-in came back with something to
  say (``auth_error``: the "waiting for approval" state of an account at its first sign-in
  among them); the shell once signed in; Simplified
  Chinese unless the browser's storage holds the reader's choice of English (key
  ``console.language``); and the part of its API the built-in administrator approves with;
- the realm under /idp/realms/platform/: the sign-in form, the "choose a new password" form a
  temporary password leads to, and the form again with an error;
- what the console's host does with a data page's request (/api/coa/...): refused without a
  console session, refused when it changes something without the pages' header, else answered.

Run with the system interpreter (needs playwright with chromium), like test_table_wait.py.
"""

from __future__ import annotations

import http.server
import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

pytest.importorskip("playwright")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import CONSOLE_ADMIN

from lib import auth
from lib.browser import open_browser

CONSOLE = """<!doctype html><title>console</title><main id=m></main><script>
const english = localStorage.getItem('console.language') === 'en';
const state = %s;
const m = document.getElementById('m');
if (state.user) {
  m.innerHTML = '<div data-testid="v2-shell"><button data-testid="v2-sign-out">' + state.user + '</button></div>';
} else if (!state.says && !location.search.includes('auth_error=')) {
  // nothing to say: straight on to the realm's sign-in, the console's own address not kept
  location.replace('/api/auth/oidc/login?next=' + encodeURIComponent(location.pathname));
} else {
  const pending = location.search.includes('auth_error=auth.account_pending');
  const label = english ? 'Sign in' : '统一登录';
  m.innerHTML = '<div data-testid="auth-sso">'
    + (pending ? '<div data-testid="auth-sso-pending">pending</div>' : '')
    + '<a data-testid="auth-sso-button" href="/api/auth/oidc/login">' + label + '</a></div>';
}
</script>"""
FORM = """<!doctype html><title>realm</title>%s
<form method=post action="/idp/realms/platform/login">
<input id=username name=username><input id=password name=password type=password>
<input id=kc-login type=submit value="Sign In"></form>"""
NEW_PASSWORD = """<!doctype html><title>realm</title>
<form method=post action="/idp/realms/platform/update">
<input id=password-new name=new type=password><input id=password-confirm name=confirm type=password>
<input type=submit value="Submit"></form>"""
REALM = "/idp/realms/platform"
SESSION_COOKIE = "console_session"


@pytest.fixture
def world():
    """The stand-in console and realm. `users`: realm login -> [password, temporary];
    `accounts`: console accounts by e-mail -> status."""
    state = SimpleNamespace(
        users={}, accounts={}, realm_user=None, console_user=None, console_says=False, updating=None, posts=[],
        patched=[],
        data_requests=[], admin_password="built-in-administrator-password", session="s-" + "7" * 24,
    )  # fmt: skip

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send(self, status: int, body: bytes, kind: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def page(self, html: str):
            self.send(200, html.encode(), "text/html; charset=utf-8")

        def data(self, body: object, status: int = 200, extra: dict | None = None):
            self.send(status, json.dumps(body).encode(), "application/json", extra)

        def go(self, where: str, extra: dict | None = None):
            self.send(303, b"", "text/plain", {"Location": where, **(extra or {})})

        def callback(self):
            """The console's end of the sign-in: an account is created pending and waits for approval."""
            email = state.realm_user
            status = state.accounts.setdefault(email, "pending")
            if status != "active":
                return self.go("/?auth_error=auth.account_pending")
            state.console_user = email
            # The console's session: a cookie no script of the page can read.
            return self.go("/", {"Set-Cookie": f"{SESSION_COOKIE}={state.session}; Path=/; HttpOnly; SameSite=Lax"})

        def data_page_request(self, method: str, path: str, raw: str = ""):
            """What the console's host does with a data page's request: no session, 401; a request
            that is not a read without the pages' header, 403; else it reaches "COA" as that user."""
            seen = {k: self.headers.get(k) for k in ("Authorization", "X-Launchpad-Data", "Sec-Fetch-Site")}
            state.data_requests.append({"method": method, "path": path, **seen})
            if not state.console_user or f"{SESSION_COOKIE}={state.session}" not in (self.headers.get("Cookie") or ""):
                return self.data({"code": "auth.required"}, 401)
            if method != "GET" and self.headers.get("X-Launchpad-Data") != "1":
                return self.data({"code": "data_pages.cross_site"}, 403)
            if path.startswith("/api/coa/agentcore/serve"):
                answer = {"asked": json.loads(raw).get("action"), "as": state.console_user}
                frame = "data: " + json.dumps(answer) + "\n\n"
                return self.send(200, frame.encode(), "text/event-stream")
            return self.data({"namespaces": [], "as": state.console_user})

        def do_GET(self):  # noqa: N802
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/api/auth/oidc/login":
                return self.callback() if state.realm_user else self.go(f"{REALM}/login")
            if url.path == f"{REALM}/login":
                return self.page(FORM % "")
            if url.path.startswith("/api/coa/data/"):
                return self.data_page_request("GET", url.path)
            if url.path == "/api/users":
                rows = [{"id": f"u-{e}", "email": e, "status": s} for e, s in state.accounts.items()]
                return self.data({"items": [r for r in rows if query.get("q", "") in r["email"]]})
            return self.page(CONSOLE % json.dumps({"user": state.console_user, "says": state.console_says}))

        def do_PATCH(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            email = unquote(self.path).rsplit("/u-", 1)[-1]
            state.patched.append((email, body, self.headers.get("Origin")))
            state.accounts[email] = body["status"]
            return self.data({"id": f"u-{email}", "status": body["status"]})

        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            state.posts.append(self.path)
            if self.path == "/api/auth/login":
                sent = json.loads(raw)
                ok = sent.get("username") == CONSOLE_ADMIN and sent.get("password") == state.admin_password
                return self.data({"authenticated": ok}, 200 if ok else 401)
            if self.path == "/api/auth/logout":
                return self.data({})
            form = parse_qs(raw)
            if self.path.startswith("/api/coa/"):
                return self.data_page_request("POST", self.path, raw)
            if self.path.endswith("/login"):
                user = form.get("username", [""])[0]
                record = state.users.get(user)
                if not record or record[0] != form.get("password", [""])[0]:
                    return self.page(FORM % '<span class="alert-error">Invalid username or password.</span>')
                if record[1]:
                    state.updating = user
                    return self.page(NEW_PASSWORD)
                state.realm_user = user
            else:
                state.users[state.updating] = [form["new"][0], False]
                state.realm_user = state.updating
            return self.callback()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    here = f"http://127.0.0.1:{server.server_address[1]}"
    state.cfg = SimpleNamespace(
        base_url=here, browser_url=here, console_url=here, idp_realm_url=here + REALM,
        tls="strict", ca_file=None, headed=False,
        admin_user="admin", admin_password=None, admin_new_password=None, admin_email=None,
        console_user=None, console_password=None, console_workspace=None,
    )  # fmt: skip
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def page(world):
    with open_browser(world.cfg) as (_browser, new_context, _facts):
        context = new_context()
        context.set_default_timeout(5000)
        yield context.new_page()
        context.close()


def approved(world, email: str) -> None:
    world.accounts[email] = "active"


def test_the_console_is_read_in_english_although_it_starts_in_chinese(world, page):
    """Every label the items look for is the English one; the console's own default is Chinese."""
    page.goto("/?auth_error=auth.oidc_denied")  # the console's own page, not the realm's

    assert page.evaluate("localStorage.getItem('console.language')") == "en"
    assert page.locator(auth.SSO_BUTTON).inner_text() == "Sign in"


def test_without_the_stored_choice_the_same_console_is_chinese(world):
    """The control: a context of the same browser that does not store the choice."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context(base_url=world.cfg.base_url, locale="en-US").new_page()
        page.goto("/?auth_error=auth.oidc_denied")
        assert page.locator(auth.SSO_BUTTON).inner_text() == "统一登录"
        browser.close()


def test_a_sign_in_with_the_password_in_use_reaches_the_shell_and_changes_nothing(world, page):
    world.users["admin"] = ["Chosen-Password-1", False]
    approved(world, "admin")

    changed = auth.sign_in(page, world.cfg, "admin", "Chosen-Password-1", "Another-Password-2")

    assert changed is False and page.locator(auth.SHELL).is_visible()
    assert world.users["admin"] == ["Chosen-Password-1", False]


def test_item_2_finds_the_realm_s_form_a_signed_out_visitor_is_sent_to_and_signs_in(world, page, tmp_path, monkeypatch):
    """The acceptance item itself, not only the helper it calls: opening the console without a
    session lands on the realm's sign-in form (the console's button shows only when it has
    something to say), and the sign-in goes on from there to the shell."""
    from items import flows  # noqa: PLC0415 - the items need lib on the path, set above
    from lib.evidence import Item, Masker  # noqa: PLC0415

    waited = flows._wait_visible  # noqa: SLF001 - the stand-in has no data pages: do not wait a minute for one
    monkeypatch.setattr(flows, "_wait_visible", lambda locator, timeout=30_000: waited(locator, min(timeout, 5000)))
    world.users["admin"] = ["Chosen-Password-1", False]
    approved(world, "admin")
    world.cfg.admin_password = "Chosen-Password-1"
    world.cfg.evidence_dir, world.cfg.run_id = tmp_path / "evidence", "t"
    world.cfg.login, world.cfg.ns_language = "keycloak", "en"
    with Item(world.cfg, 2, "sign-in", Masker([])) as it:
        flows.item2_login(it, world.cfg, page, {})
    results = {check["name"]: check["status"] for check in it.checks}
    assert results["signed-out visitor is taken straight to the realm's sign-in form"] == "pass", it.checks
    assert results["the console's shell is shown after sign-in"] == "pass", it.checks


def test_a_console_that_shows_its_own_page_first_is_passed_by_its_button(world, page):
    """A session that ended for a reason, a sign-out: the console says so on its own page before
    it goes on to the realm, and the sign-in goes on from that page's button."""
    world.users["admin"] = ["Chosen-Password-1", False]
    approved(world, "admin")
    world.console_says = True

    assert auth.sign_in(page, world.cfg, "admin", "Chosen-Password-1") is False
    assert page.locator(auth.SHELL).is_visible()


def test_a_temporary_password_is_replaced_at_the_first_sign_in_and_the_run_goes_on_with_the_new_one(world, page):
    world.users["admin"] = ["Temporary-Password-1", True]
    approved(world, "admin@platform.invalid")
    world.cfg.admin_password, world.cfg.admin_new_password = "Temporary-Password-1", "Chosen-Password-1"
    world.accounts["admin"] = "active"

    done = auth.sign_in_admin(page, world.cfg)

    assert done == {"changed": True, "approved": False}
    assert world.users["admin"] == ["Chosen-Password-1", False]
    assert (world.cfg.admin_password, world.cfg.admin_new_password) == ("Chosen-Password-1", None)
    assert page.locator(auth.SHELL).is_visible()


def test_a_temporary_password_without_a_new_one_stops_with_the_reason(world, page):
    world.users["admin"] = ["Temporary-Password-1", True]

    with pytest.raises(RuntimeError, match="asks admin for a new password and none was given"):
        auth.sign_in(page, world.cfg, "admin", "Temporary-Password-1")

    assert world.users["admin"] == ["Temporary-Password-1", True] and world.console_user is None


def test_a_refused_sign_in_says_what_the_realm_said(world, page, monkeypatch):
    """Not a bare timeout: the realm's own words, e.g. after the temporary password stopped working."""
    world.users["admin"] = ["Chosen-Password-1", False]
    real = auth.expect

    def impatient(target):
        waiting = real(target)
        return SimpleNamespace(to_be_visible=lambda timeout=0: waiting.to_be_visible(timeout=1500))

    monkeypatch.setattr(auth, "expect", impatient)

    with pytest.raises(RuntimeError, match="did not sign admin in: Invalid username or password."):
        auth.sign_in(page, world.cfg, "admin", "Temporary-Password-1", "Chosen-Password-1")


def test_a_first_sign_in_waits_for_the_consoles_administrator_and_says_how_to_go_on(world, page):
    world.users["viewer@example.com"] = ["Viewer-Password-1", False]

    with pytest.raises(auth.PendingApproval, match="--console-user, --console-password-parameter, --console-workspace"):
        auth.sign_in_approved(page, world.cfg, "viewer@example.com", "Viewer-Password-1", None, "viewer@example.com")

    assert world.accounts == {"viewer@example.com": "pending"} and world.console_user is None


def test_the_built_in_administrator_approves_the_account_and_the_sign_in_goes_on(world, page):
    world.users["viewer@example.com"] = ["Temporary-Password-1", True]
    world.cfg.console_user, world.cfg.console_password = CONSOLE_ADMIN, world.admin_password
    world.cfg.console_workspace = "default"

    done = auth.sign_in_approved(
        page, world.cfg, "viewer@example.com", "Temporary-Password-1", "Chosen-Password-1", "viewer@example.com"
    )

    assert done == {"changed": True, "approved": True}
    assert world.console_user == "viewer@example.com" and page.locator(auth.SHELL).is_visible()
    body = {"status": "active", "workspace_ids": ["default"]}
    assert world.patched == [("viewer@example.com", body, world.cfg.browser_url)]  # from the console's own origin
    # One sign-in of the built-in administrator and no sign-out: signing out ends that account's
    # sessions everywhere, other people's included.
    assert world.posts.count("/api/auth/login") == 1 and "/api/auth/logout" not in world.posts


def test_a_wrong_administrator_password_approves_nothing(world, page):
    world.users["viewer@example.com"] = ["Viewer-Password-1", False]
    world.cfg.console_user, world.cfg.console_password, world.cfg.console_workspace = CONSOLE_ADMIN, "wrong", "default"

    with pytest.raises(RuntimeError, match="built-in administrator could not sign in"):
        auth.sign_in_approved(page, world.cfg, "viewer@example.com", "Viewer-Password-1", None, "viewer@example.com")

    assert world.accounts == {"viewer@example.com": "pending"} and world.patched == []


def signed_in(world, page) -> None:
    world.users["admin"] = ["Chosen-Password-1", False]
    approved(world, "admin")
    auth.sign_in(page, world.cfg, "admin", "Chosen-Password-1")


def test_a_check_beside_the_page_is_made_by_the_signed_in_page_with_its_session_and_no_token(world, page):
    signed_in(world, page)
    where = page.url

    got = auth.session_request(page, world.cfg, "GET", "/api/coa/data/namespaces")

    assert got["http_status"] == 200 and got["json"] == {"namespaces": [], "as": "admin"}
    sent = world.data_requests[-1]
    assert sent["Authorization"] is None  # the browser has none to send
    assert sent["Sec-Fetch-Site"] == "same-origin"  # the page's own request, as the console requires
    assert page.url == where  # the page the items drive is untouched


def test_a_request_that_changes_something_carries_the_data_pages_header_unless_told_not_to(world, page):
    signed_in(world, page)
    payload = {"action": "listQueryTraces", "namespace": "n"}

    marked = auth.session_serve_action(page, world.cfg, "/api/coa/agentcore/serve/", payload)
    unmarked = auth.session_request(page, world.cfg, "POST", "/api/coa/agentcore/serve/", payload, marked=False)

    assert marked == {"http_status": 200, "answer": {"asked": "listQueryTraces", "as": "admin"}, "text": ""}
    assert unmarked["http_status"] == 403 and unmarked["json"] == {"code": "data_pages.cross_site"}
    assert [r["X-Launchpad-Data"] for r in world.data_requests[-2:]] == ["1", None]


def test_without_a_console_session_the_same_request_is_refused(world, page):
    page.goto("/")

    got = auth.session_request(page, world.cfg, "GET", "/api/coa/data/namespaces")

    assert got["http_status"] == 401 and got["json"] == {"code": "auth.required"}


def test_a_session_request_never_leaves_the_consoles_address(world, page):
    signed_in(world, page)

    with pytest.raises(ValueError, match="is not on the console's address"):
        auth.session_request(page, world.cfg, "GET", "http://127.0.0.1:9/api/namespaces")  # nothing listens there

    assert world.data_requests == []


def test_a_token_a_script_could_read_is_found(world, page):
    """The console keeps every token on the server; the check that says so must be able to say no."""
    signed_in(world, page)
    assert auth.tokens_in_browser(page) == []

    token = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    page.evaluate("t => { sessionStorage.setItem('oidc.user:x', JSON.stringify({id_token: t})); }", token)
    page.evaluate("t => { document.cookie = 'leaked=' + t + '; path=/'; }", token)

    assert auth.tokens_in_browser(page) == ["sessionStorage:oidc.user:x", "cookie:leaked"]


def test_a_page_that_takes_longer_than_five_seconds_to_load_is_waited_for(world):
    """A data page is fetched the first time it is opened; over the internet that can take more than
    Playwright's own five seconds, and an expectation that names no time gives up on "Loading page"."""
    from playwright.sync_api import expect

    with open_browser(world.cfg) as (_browser, new_context, _facts):
        page = new_context().new_page()
        page.goto("/")
        page.evaluate("setTimeout(() => { document.body.innerHTML += '<h1>Create namespace</h1>'; }, 6500)")
        expect(page.get_by_role("heading", name="Create namespace", level=1)).to_be_visible()


def test_the_time_a_page_may_take_can_be_set(world):
    from playwright.sync_api import expect

    world.cfg.t_page = 1
    with open_browser(world.cfg) as (_browser, new_context, _facts):
        page = new_context().new_page()
        page.goto("/")
        page.evaluate("setTimeout(() => { document.body.innerHTML += '<h1>Create namespace</h1>'; }, 3000)")
        with pytest.raises(AssertionError, match="timeout 1000ms"):
            expect(page.get_by_role("heading", name="Create namespace", level=1)).to_be_visible()


def test_the_browser_opens_the_console_and_not_the_entry(world):
    """Two addresses: the pages are at the console's; the entry's root is a notice (here: nothing)."""
    world.cfg.base_url = "http://127.0.0.1:9"  # nothing listens there

    with open_browser(world.cfg) as (_browser, new_context, _facts):
        page = new_context().new_page()
        page.goto("/?auth_error=auth.oidc_denied")
        assert page.url.startswith(world.cfg.browser_url) and page.locator(auth.SSO_BUTTON).is_visible()


def test_the_first_administrators_console_account_is_filed_under_its_address():
    """A login name gets the address the realm gives it: ``<name>@<realm>.invalid``, the realm being
    the identity provider's one fixed realm (no setting names it, and the configuration has no such field)."""
    initializer = (Path(__file__).resolve().parents[2] / "idp" / "init" / "idp_init.py").read_text()
    realm = re.search(r'^REALM = "([a-z0-9-]+)"$', initializer, re.M).group(1)
    cfg = SimpleNamespace(admin_user="admin", admin_email=None)
    assert auth.admin_email(cfg) == f"admin@{realm}.invalid" == "admin@platform.invalid"
    cfg.admin_user = "someone@example.com"
    assert auth.admin_email(cfg) == "someone@example.com"
    cfg.admin_email = "given@example.com"
    assert auth.admin_email(cfg) == "given@example.com"


def test_settling_the_password_only_follows_a_change():
    cfg = SimpleNamespace(admin_password="in-use", admin_new_password="to-choose")

    auth.settle_admin_password(cfg, False)
    assert (cfg.admin_password, cfg.admin_new_password) == ("in-use", "to-choose")

    auth.settle_admin_password(cfg, True)
    assert (cfg.admin_password, cfg.admin_new_password) == ("to-choose", None)
