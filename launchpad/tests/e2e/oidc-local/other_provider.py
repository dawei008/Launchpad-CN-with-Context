#!/usr/bin/env python3
"""The console on an identity provider that is NOT Keycloak, in a real browser.

`env.sh other-up` starts Dex (one confidential client, one person — what an administrator
of an external provider registers) and the Launchpad backend with `LAUNCHPAD_OIDC_PROVIDER=generic`. This walk shows that
the interface is not decoration: sign-in, the first sign-in waiting for approval, and
sign-out work through the generic adapter, and what this provider cannot do is absent and
said so in words — never a broken page, never a failure of something else.

    ./env.sh other-up && ../../../backend/.venv/bin/python other_provider.py; ./env.sh down
"""

from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import run  # noqa: E402  (the Keycloak walk's helpers: the browser, the administrator's API)
from run import LP, RESULTS, STATE, USERS, V, check  # noqa: E402

DEX = V["DEX_ISSUER"]
ALICE = "alice@example.com"
DATA = "/api/coa/data/namespaces"


def at_dex(page: Page) -> bool:
    return page.url.startswith(f"{DEX}/")


def sign_in_at_dex(page: Page, path: str = "/") -> bool:
    """Open the console, which goes on to Dex by itself (or shows its own page, whose button
    does); fill Dex's form when it shows one. True when Dex asked for the password."""
    page.goto(f"{LP}{path}")
    run.reach_provider(page, at_dex)
    asked = at_dex(page)
    if asked:
        page.fill('input[name="login"]', ALICE)
        page.fill('input[name="password"]', USERS[ALICE]["password"])
        page.locator('button[type="submit"]').first.click()
        page.wait_for_load_state("networkidle")
    return asked


def fetched(page: Page, path: str) -> dict:
    return page.evaluate(
        """path => fetch(path, {headers: {'X-Launchpad-Data': '1'}})
           .then(async r => ({status: r.status, body: (await r.text()).slice(0, 600)}))""", path)


def main() -> int:
    discovery = json.loads(_discovery())
    check("the provider is not Keycloak and lacks what only the bundled one has: no "
          "end-session endpoint, no logout notification, no auth_time claim, no "
          "revocation endpoint",
          "/realms/" not in discovery["issuer"]
          and discovery.get("end_session_endpoint") is None
          and discovery.get("backchannel_logout_supported") is not True
          and "auth_time" not in discovery.get("claims_supported", [])
          and discovery.get("revocation_endpoint") is None,
          {key: discovery.get(key) for key in (
              "issuer", "end_session_endpoint", "backchannel_logout_supported",
              "revocation_endpoint", "scopes_supported", "claims_supported")})

    admin = run.admin_api()
    stale = run.console_user(admin, ALICE)
    if stale is not None:
        admin.call("DELETE", f"/api/users/{stale['id']}")

    with sync_playwright() as playwright, run.browser_context(playwright) as context:
        page = context.new_page()
        page.goto(f"{LP}/")
        page.wait_for_selector('input[name="password"]')
        check("a console opened without a session goes straight to the other provider's own "
              "sign-in page (no button of the console's first, no applying through the console)",
              at_dex(page) and page.locator('input[name="login"]').count() == 1, page.url.split("?")[0])
        asked = sign_in_at_dex(page)
        page.wait_for_selector('[data-testid="auth-sso-pending"]')
        pending = run.console_user(admin, ALICE)
        check("first sign-in at the other provider: its own form, then the console says "
              "'waiting for approval' and has created a pending account keyed by this issuer",
              asked and page.url.startswith(f"{LP}/") and pending is not None
              and pending["status"] == "pending" and pending["role"] == "member",
              {k: pending[k] for k in ("username", "email", "status", "role")} if pending else None)
        check("... and there is no console session yet",
              run.status_of(page)["authenticated"] is False
              and run.api_status(page, "/api/agents") == 401)

        run.approve(admin, ALICE)
        sign_in_at_dex(page)
        status = run.status_of(page)
        check("approved by the built-in administrator: the next sign-in opens the console",
              run.in_console(page) and status["authenticated"] is True
              and status["email"] == ALICE and status["user_id"] == pending["id"],
              {k: status[k] for k in ("username", "role", "email")})
        cookies = run.cookie_facts(context)
        check("the session is the console's own cookie, as with the bundled provider; no "
              "token of the provider reaches the browser",
              cookies[run.SESSION_COOKIE]["httpOnly"]
              and cookies[run.SESSION_COOKIE]["path"] == "/api"
              and not any(fact["looksLikeAToken"] for name, fact in cookies.items()
                          if fact["path"].startswith("/api")),
              {name: {k: fact[k] for k in ("path", "httpOnly", "sameSite")}
               for name, fact in cookies.items() if fact["path"].startswith("/api")})
        check("the console's own pages work for this person",
              run.api_status(page, "/api/agents") == 200
              and run.api_status(page, "/api/workspaces") == 200)

        # --- what this provider cannot do: absent, and said so ---------------------
        answer = fetched(page, DATA)
        said = json.loads(answer["body"]) if answer["body"].startswith("{") else {}
        check("the data pages are not served on this provider: 503 with the reason in "
              "words, both languages — not a sign-in loop, not a blank error",
              answer["status"] == 503 and said.get("code") == "data_pages.not_supported"
              and "这个身份提供方不支持数据页面" in said.get("message", "")
              and "not available with this identity provider" in said.get("message", ""), answer)
        page.goto(f"{LP}/namespaces")
        notice = page.get_by_test_id("coa-not-supported")
        notice.wait_for()
        check("... and a data page shows that sentence in place of the page, inside the "
              "console, with the person still signed in",
              "这个身份提供方不支持数据页面" in notice.inner_text()
              and urllib.parse.urlsplit(page.url).path == "/namespaces"
              and page.locator('[data-testid="v2-shell"]').count() == 1
              and run.status_of(page)["authenticated"] is True, notice.inner_text()[:160])
        log = Path(V["BACKEND_LOG"]).read_text()
        missing = "applications, console_token, delegated_token, directory, " \
                  "logout_notification, reauthentication, rp_logout, token_revocation"
        check("the back end's log names the adapter and every capability this provider "
              "lacks, each with what follows",
              f"identity provider adapter generic; not available with this provider: {missing}"
              in log and log.count("oidc: without ") == 8,
              [line.split("oidc: ", 1)[1][:110] for line in log.splitlines() if "oidc: " in line
               and ("adapter" in line or "without" in line)])

        # --- sign-out --------------------------------------------------------------
        page.goto(f"{LP}/")
        run.in_console(page)
        cookie = next(c for c in context.cookies() if c["name"] == run.SESSION_COOKIE)
        run.sign_out(page)
        page.get_by_test_id("auth-sso-button").wait_for()
        check("sign-out through the console's own control: back on the console's sign-in "
              "page (the provider has no end-session page to visit), the session is over",
              page.url.startswith(f"{LP}/") and run.status_of(page)["authenticated"] is False
              and run.api_status(page, "/api/agents") == 401, page.url)
        log = Path(V["BACKEND_LOG"]).read_text()
        check("... and the provider, which has no revocation endpoint, was asked to revoke "
              "nothing: the log said once what follows from that, and no attempt was made",
              log.count("oidc: without token_revocation — ") == 1
              and "stays valid at the provider" in log
              and "kept refresh token(s) revoked" not in log,
              [line.split("oidc: ", 1)[1][:150] for line in log.splitlines()
               if "token_revocation" in line])
        with run.browser_context(playwright) as copy:
            copy.add_cookies([{key: cookie[key] for key in
                               ("name", "value", "domain", "path", "secure", "httpOnly")}])
            other = copy.new_page()
            other.goto(f"{LP}/")
            check("... and a copy of the old session cookie is refused",
                  run.api_status(other, "/api/agents") == 401)
        again = sign_in_at_dex(page)
        check("signing in again works (this provider asks for the password every time)",
              run.in_console(page) and run.status_of(page)["authenticated"] is True,
              {"asked": again})

    failed = [r for r in RESULTS if not r["pass"]]
    (STATE / "results-other-provider.json").write_text(
        json.dumps(RESULTS, indent=2, ensure_ascii=False))
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


def _discovery() -> str:
    import ssl
    import urllib.request

    context = ssl.create_default_context(cafile=run.CA_FILE)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPSHandler(context=context))
    with opener.open(f"{DEX}/.well-known/openid-configuration", timeout=10) as response:
        return response.read().decode()


if __name__ == "__main__":
    raise SystemExit(main())
