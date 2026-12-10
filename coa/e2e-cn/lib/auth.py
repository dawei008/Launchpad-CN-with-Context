"""Sign-in the way a person does it: at the Launchpad console, through the platform's own
identity provider (Keycloak, served by the COA entry under its realm's path).

The console keeps its session, and every token, on the server. The data pages call COA's API
at the console's own address with nothing but the session cookie; the console's back end puts
the user's token on the request it forwards. ``session_request`` makes such a call from the
signed-in page, for the checks that call COA's API beside the page.

A person who signs in to the console through the realm for the first time is a pending
member; the console's built-in administrator approves the account
(``approve_console_account``), and the next sign-in reaches the pages.
"""

from __future__ import annotations

import contextlib
import json
import re
from urllib.parse import quote

import httpx
from playwright.sync_api import Page, expect

from . import tls
from .config import IDP_REALM  # the one realm, fixed (the identity provider's own constant; not a setting)

# What the console's pages are found by (launchpad/frontend/src: auth/AuthGate.tsx, v2/V2Shell.tsx).
SSO_BUTTON = '[data-testid="auth-sso-button"]'  # only on the console's own page, when it has something to say
# The realm's sign-in form, where a console opened without a session goes by itself.
REALM_SIGN_IN_FORM = "#username"
SSO_PENDING = '[data-testid="auth-sso-pending"]'
SSO_ERROR = '[data-testid="auth-sso-error"]'
SHELL = '[data-testid="v2-shell"]'
SIGN_OUT = '[data-testid="v2-sign-out"]'
_IDP_ERROR = "#input-error, #input-error-username, #input-error-password, .alert-error, .pf-m-error"


class PendingApproval(RuntimeError):  # noqa: N818 - a state of the account, not a fault of the run
    """The realm signed the user in and the console holds the account for approval."""

    password_changed = False


def _fill_keycloak(page: Page, user: str, password: str, new_password: str | None) -> bool:
    """Fills the realm's sign-in form. Returns whether a new password was chosen on the way."""
    page.locator("#username").wait_for(state="visible", timeout=30_000)
    page.locator("#username").fill(user)
    page.locator("#password").fill(password)
    page.locator('#kc-login, button[type="submit"], input[type="submit"]').first.click()
    # A password handed out by an operator is temporary: the first administrator's initial one
    # and that of a user created with add-user. The realm asks for a new one before anything else.
    try:
        page.wait_for_function(
            "() => !!document.querySelector('#password-new') || !location.pathname.startsWith('/idp/')"
            " || !!document.querySelector('#input-error, .pf-m-error, .alert-error')",
            timeout=30_000,
        )
    except Exception:
        return False
    if page.locator("#password-new").count():
        if not new_password:
            raise RuntimeError(
                f"the identity provider asks {user} for a new password and none was given: "
                "the administrator's first sign-in needs --first-admin-login (run.py) or E2E_ADMIN_NEW_PASSWORD"
            )
        page.locator("#password-new").fill(new_password)
        page.locator("#password-confirm").fill(new_password)
        page.locator('button[type="submit"], input[type="submit"]').first.click()
        return True
    return False


def fill_idp_form(page: Page, cfg, user: str, password: str, new_password: str | None = None) -> bool:
    return _fill_keycloak(page, user, password, new_password)


def idp_refusal(page: Page) -> str:
    """What the realm's page says when it did not sign the user in ('' when it says nothing)."""
    with contextlib.suppress(Exception):
        if "/idp/" not in page.url:
            return ""
        said = [t.strip() for t in page.locator(_IDP_ERROR).all_inner_texts() if t.strip()]
        return " | ".join(dict.fromkeys(said))[:300]
    return ""


def to_realm(page: Page) -> None:
    """Opens the console without a session. It goes straight on to the realm's sign-in, unless
    it has something to say first (a session that ended, a refused sign-in): then its own page,
    whose button leads to the same place. Either way the browser ends up at the realm, or,
    the realm's session being alive, back on the console."""
    page.goto("/")
    page.wait_for_function(
        "() => location.pathname.startsWith('/idp/')"
        f" || !!document.querySelector('{SHELL}') || !!document.querySelector('{SSO_BUTTON}')",
        timeout=30_000,
    )
    if "/idp/" not in page.url and not page.locator(SHELL).count():
        page.locator(SSO_BUTTON).click()


def sign_in(page: Page, cfg, user: str, password: str, new_password: str | None = None, on_idp_page=None) -> bool:
    """Console sign-in page -> the realm's form -> the console's shell.

    Returns whether the identity provider asked for, and got, a new password. Raises
    ``PendingApproval`` when the console holds the account for its administrator."""
    to_realm(page)
    page.wait_for_url(re.compile(r"/idp/realms/"), timeout=30_000)
    if on_idp_page:
        on_idp_page(page)
    changed = fill_idp_form(page, cfg, user, password, new_password)
    landed = page.locator(f"{SHELL}, {SSO_PENDING}")
    try:
        expect(landed.first).to_be_visible(timeout=60_000)
    except AssertionError as error:
        said = idp_refusal(page)
        if said:
            raise RuntimeError(f"the identity provider did not sign {user} in: {said}") from error
        with contextlib.suppress(Exception):
            said = page.locator(SSO_ERROR).inner_text(timeout=1000).strip()
        if said:
            raise RuntimeError(f"the console did not sign {user} in: {said}") from error
        raise
    if page.locator(SSO_PENDING).count() and not page.locator(SHELL).count():
        pending = PendingApproval(f"the console holds the account of {user} for its administrator's approval")
        pending.password_changed = changed
        raise pending
    return changed


def settle_admin_password(cfg, changed: bool) -> None:
    """After the administrator signed in: when a new password was chosen on the way, it is the
    password from now on (a later sign-in of this run, e.g. the external MCP client's)."""
    if changed and cfg.admin_new_password:
        cfg.admin_password, cfg.admin_new_password = cfg.admin_new_password, None


def sign_in_approved(page: Page, cfg, user: str, password: str, new_password, email: str, on_idp_page=None) -> dict:
    """Signs in; when the console holds the account, has it approved and signs in again.

    Returns {"changed": the realm took a new password, "approved": the account was approved here}.
    After a change the new password is the one the second sign-in uses."""
    try:
        return {"changed": sign_in(page, cfg, user, password, new_password, on_idp_page), "approved": False}
    except PendingApproval as pending:
        changed = pending.password_changed
        approve_console_account(cfg, email)
        # The realm's session is open: the second walk shows no form, or the same form once more.
        sign_in_with_session(page, cfg, user, new_password if changed else password)
        return {"changed": changed, "approved": True}


def sign_in_with_session(page: Page, cfg, user: str, password: str) -> None:
    """The console's sign-in for a browser the realm may already know: the form is filled only if shown."""
    to_realm(page)
    page.wait_for_function(
        "() => !!document.querySelector('#username') || !location.pathname.startsWith('/idp/')", timeout=30_000
    )
    if page.locator("#username").count() and "/idp/" in page.url:
        fill_idp_form(page, cfg, user, password, None)
    expect(page.locator(SHELL).first).to_be_visible(timeout=60_000)


def sign_in_admin(page: Page, cfg, on_idp_page=None) -> dict:
    if not (cfg.admin_user and cfg.admin_password):
        raise RuntimeError("E2E_ADMIN_USER / E2E_ADMIN_PASSWORD not set")
    done = sign_in_approved(
        page, cfg, cfg.admin_user, cfg.admin_password, cfg.admin_new_password, admin_email(cfg), on_idp_page
    )
    settle_admin_password(cfg, done["changed"])
    return done


def admin_email(cfg) -> str:
    """The e-mail the console files the first administrator under: given, the login name when
    it is an address, else the address the realm gives a login name (``<name>@<realm>.invalid``)."""
    if cfg.admin_email:
        return cfg.admin_email
    return cfg.admin_user if "@" in (cfg.admin_user or "") else f"{cfg.admin_user}@{IDP_REALM}.invalid"


def sign_out(page: Page, cfg) -> None:
    page.locator(SIGN_OUT).click()
    expect(page.locator(SSO_BUTTON)).to_be_visible(timeout=30_000)


# ---------------------------------------------------------------- the console's built-in administrator


def approve_console_account(cfg, email: str) -> dict:
    """Has the console's built-in administrator approve the pending account of ``email``.

    Through the console's own API, as its Users page does: sign in with the local form,
    find the account, set it active in the given workspace. Needs the administrator's name,
    password and the workspace (run.py: --console-user, --console-password-parameter,
    --console-workspace). Returns what was done; raises with the reason when it cannot.
    """
    if not (cfg.console_user and cfg.console_password and cfg.console_workspace):
        raise PendingApproval(
            f"the console holds the account of {email} for approval, and the built-in administrator "
            "was not given (--console-user, --console-password-parameter, --console-workspace): "
            "approve it in the console's Users page, or give them"
        )
    verify = tls.httpx_verify(cfg) if cfg.browser_url.startswith("https://") else True
    # The console checks where a changing request comes from: its own address.
    headers = {"Origin": cfg.browser_url, "Referer": cfg.browser_url + "/"}
    with httpx.Client(base_url=cfg.browser_url, verify=verify, timeout=30, headers=headers) as console:
        signed = console.post("/api/auth/login", json={"username": cfg.console_user, "password": cfg.console_password})
        if signed.status_code != 200:
            raise RuntimeError(f"the console's built-in administrator could not sign in ({signed.status_code})")
        found = console.get(f"/api/users?q={quote(email)}&limit=50")
        rows = found.json().get("items", []) if found.status_code == 200 else []
        row = next((r for r in rows if str(r.get("email", "")).lower() == email.lower()), None)
        if row is None:
            raise RuntimeError(f"the console has no account for {email} ({found.status_code})")
        before = row.get("status")
        if before != "active":
            body = {"status": "active", "workspace_ids": [cfg.console_workspace]}
            changed = console.patch(f"/api/users/{quote(str(row['id']), safe='')}", json=body)
            if changed.status_code != 200:
                raise RuntimeError(f"the console did not approve {email} ({changed.status_code}: {changed.text[:200]})")
        # No sign-out: the console ends every session of an account when one of them signs out,
        # and the built-in administrator is used by other people and scripts at the same time.
        # The session made here is dropped with this client and expires by itself.
    return {"email": email, "was": before, "now": "active"}


# ---------------------------------------------------------------- calls with the console's session
# The browser holds no token COA accepts. A data page's request carries the console's session
# cookie and goes to the console's own address; the console's back end vouches for the session
# and puts the user's token on the request it forwards to COA's entry. The checks that call
# COA's API beside the page are made the same way: by the signed-in page itself.

DATA_HEADER = "X-Launchpad-Data"  # what a data page puts on every request that is not a plain read
_FETCH = """
async ([url, method, body, marked, header]) => {
  const headers = {Accept: 'application/json, text/event-stream'};
  if (body !== null) headers['Content-Type'] = 'application/json';
  if (marked) headers[header] = '1';
  const answer = await fetch(url, {
    method, headers, credentials: 'same-origin', body: body === null ? undefined : JSON.stringify(body),
  });
  return {status: answer.status, text: await answer.text()};
}
"""


def session_request(page: Page, cfg, method: str, url: str, body: dict | None = None, marked: bool = True) -> dict:
    """One request of the page signed in on ``page``, as its data pages make them: to the console's
    own address, with the session cookie the browser holds and the data pages' header.

    ``url`` is an address on the console (absolute, or a path). Returns ``{"http_status",
    "text", "json"}``; ``json`` is the body when it is JSON, else None. ``marked=False`` leaves
    the header out, as a page of another site would have to.
    """
    target = url if url.startswith("http") else cfg.browser_url + url
    if not target.startswith(cfg.browser_url + "/"):
        raise ValueError(f"{target} is not on the console's address: a session request never leaves it")
    if not page.url.startswith(cfg.browser_url + "/"):
        page.goto("/")  # the request is the console page's own: it has to be made from one
    answer = page.evaluate(_FETCH, [target, method, body, marked, DATA_HEADER])
    try:
        parsed = json.loads(answer["text"])
    except ValueError:
        parsed = None
    return {"http_status": answer["status"], "text": answer["text"], "json": parsed}


def session_serve_action(page: Page, cfg, serve_url: str, payload: dict) -> dict:
    """One action of the question-answering runtime, asked the way the data pages ask it: with
    the console's session. The answer is the first SSE ``data:`` frame, else the body as JSON.

    Returns {"http_status": ..., "answer": <object or None>, "text": <start of an unreadable body>}."""
    got = session_request(page, cfg, "POST", serve_url, payload)
    answer = None
    for line in got["text"].split("\n"):
        if line.startswith("data: "):
            try:
                answer = json.loads(line[6:])
                break
            except ValueError:
                continue
    if answer is None:
        answer = got["json"]
    return {
        "http_status": got["http_status"],
        "answer": answer,
        "text": "" if answer is not None else got["text"][:300],
    }


_TOKEN_SHAPED = r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"


def tokens_in_browser(page: Page) -> list[str]:
    """Where a script of the page could read something shaped like a signed token: the names of
    the storage entries and cookies that hold one. Empty is what the console promises: it keeps
    every token on the server. (The session cookie itself is HttpOnly and not seen here.)"""
    return page.evaluate(
        """(shape) => {
          const found = [], token = new RegExp(shape);
          for (const [name, store] of [['localStorage', localStorage], ['sessionStorage', sessionStorage]]) {
            for (let i = 0; i < store.length; i++) {
              const key = store.key(i);
              if (token.test(store.getItem(key) || '')) found.push(name + ':' + key);
            }
          }
          for (const part of document.cookie.split(';')) {
            if (token.test(part)) found.push('cookie:' + part.split('=')[0].trim());
          }
          return found;
        }""",
        _TOKEN_SHAPED,
    )
