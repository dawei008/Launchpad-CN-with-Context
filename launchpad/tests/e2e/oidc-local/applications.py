"""Applying for an account, and console administrators by group: both products, one machine.

After `./env.sh up` (a fresh one: this walk expects a console nobody applied to yet):

    ../../../backend/.venv/bin/python applications.py

What stands where (nothing here can reach AWS, every account is synthetic):

    the identity provider   the real Keycloak image, initialized by COA's own initializer
    COA's entry             COA's real entry (`coa_entry_real.py`) on the ONE path the
                            registration form is submitted to: its bounds and its login-name
                            rule are the product's, not a copy
    the two functions       COA's own handler (`coa/idp/init/handler.py`) behind a loopback
                            Lambda Invoke endpoint: `…-idp-directory` (read-only) and
                            `…-idp-applications`, the two the console's host may invoke. The
                            administration function is called by this walk only, as an operator
    the console             this checkout's backend and bundle, in a real browser

The walk: somebody applies on the provider's page (reached from the console's sign-in page) →
while they wait they hold nothing on either side (no console session, no code from any client
of the provider) → an administrator approves in Users → one sign-in and they are in → another
application is rejected → the abuse cases (a name that is taken, reserved or somebody's address,
too many submissions, the limit of waiting applications) → an approved account is disabled while
it is signed in, then deleted in Users (gone on both sides; an account an operator opened is
refused) → an operator puts the new account in the console administrators' group and takes it
out again.

Contract: `docs/cn/interfaces/users-and-ownership.md` §9.7 and §9.8; `coa/docs/cn/interfaces/idp.md` §8a.
"""

from __future__ import annotations

import http.cookiejar
import http.server
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

import run
from run import BUILTIN_ADMIN, CA_FILE, ISSUER, KC, LP, REALM, STATE, V, admin_api, check, secret

HERE = Path(__file__).resolve().parent
COA = Path(os.environ.get("OIDC_E2E_COA_SRC") or HERE.parents[3] / "coa")
DIRECTORY = "local-e2e-idp-directory"
APPLICATIONS = "local-e2e-idp-applications"
SECRET_PREFIX = "local-e2e-idp/"  # noqa: S105 - a name prefix
REGISTRATION = f"/idp/realms/{REALM}/login-actions/registration"
# What the walk submits from one address before the entry says "too often".
PER_ADDRESS = 9
PASSWORD = "Applicant-" + secrets.token_hex(8)
ZHANG, LI = "zhangsan", "lisi"


# ─── what stands behind the console and in front of the provider ────────────────────


class Secrets:
    """Secrets Manager, as far as the functions use it: the bootstrap credential."""

    class exceptions:  # noqa: N801 - boto3's attribute name
        class ResourceExistsException(Exception):  # noqa: N818
            pass

        class ResourceNotFoundException(Exception):  # noqa: N818
            pass

    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        return {"SecretString": self.values[SecretId]}

    def create_secret(self, Name: str, SecretString: str, Description: str = "") -> None:  # noqa: N803
        self.values[Name] = SecretString

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.values[SecretId] = SecretString

    def delete_secret(self, SecretId: str, ForceDeleteWithoutRecovery: bool = False) -> None:  # noqa: N803
        self.values.pop(SecretId, None)


def coa_handler():
    """COA's Lambda handler on this Keycloak, with the environment the identity stack gives it."""
    os.environ.update({
        "IDP_INTERNAL_URL": V["KC_INTERNAL"], "IDP_ENTRY_ORIGIN": KC,
        "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap",
        "IDP_BOOTSTRAP_SECRET_ARN": f"{SECRET_PREFIX}bootstrap",
        "IDP_ADMIN_USERNAME": "admin", "IDP_ADMIN_EMAIL": "coa.admin@example.com",
        "IDP_ADMIN_PASSWORD_SECRET_ARN": f"{SECRET_PREFIX}initial-admin-password",
        "IDP_USER_SECRET_PREFIX": f"{SECRET_PREFIX}users/",
        "IDP_LOGIN_SECRET_PREFIX": f"{SECRET_PREFIX}login/",
        "IDP_LAUNCHPAD_ORIGIN": LP, "AWS_DEFAULT_REGION": "cn-northwest-1",
        "AWS_EC2_METADATA_DISABLED": "true", "NO_PROXY": "*", "no_proxy": "*",
    })
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(COA / "idp" / "init"))
    import handler  # noqa: PLC0415 - reads the environment set above

    handler._secrets_client = Secrets({  # noqa: SLF001
        f"{SECRET_PREFIX}bootstrap": secret("kc-bootstrap"),
        f"{SECRET_PREFIX}initial-admin-password": secret("coa-admin-password"),
    })
    return handler


def lambda_endpoint(handler) -> http.server.ThreadingHTTPServer:
    """Lambda's Invoke API on loopback, for the two functions the console's host may invoke.
    The administration function is NOT behind it: the console has no way to reach it here,
    as it has no permission to in a deployment."""
    entry_points = {DIRECTORY: handler.directory_handler, APPLICATIONS: handler.applications_handler}
    lock = threading.Lock()
    asked: list[tuple[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            match = re.fullmatch(r"/2015-03-31/functions/([^/]+)/invocations", self.path.split("?")[0])
            function = entry_points.get(match.group(1)) if match else None
            if function is None:
                self.send_response(404)
                self.end_headers()
                return
            event = json.loads(body or b"{}")
            with lock:  # the handler keeps module state
                asked.append((match.group(1), str(event.get("action"))))
                try:
                    ok, result = True, function(event, None)
                except Exception as error:  # noqa: BLE001 - what Lambda reports as a function error
                    ok, result = False, {"errorType": type(error).__name__, "errorMessage": str(error)[:300]}
            payload = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if not ok:
                self.send_header("X-Amz-Function-Error", "Unhandled")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked = asked  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def free_port() -> int:
    import socket  # noqa: PLC0415

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start_real_entry() -> tuple[subprocess.Popen, int]:
    """COA's entry on loopback, and the stand-in nginx handing it the registration form."""
    port = free_port()
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, str(HERE / "coa_entry_real.py")],
        env={**os.environ, "PYTHONPATH": str(COA / "entry" / "src"), "PYTHONDONTWRITEBYTECODE": "1",
             "COA_ENTRY_PORT": str(port), "COA_ENTRY_IDP": V["KC_INTERNAL"].removesuffix("/idp"),
             "COA_ENTRY_PUBLIC": KC, "COA_ENTRY_PER_ADDRESS": str(PER_ADDRESS), "COA_ENTRY_TOTAL": "100",
             "NO_PROXY": "*", "no_proxy": "*"},
        stdout=(STATE / "coa-entry-real.log").open("w"), stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/healthz", timeout=2)
            break
        except urllib.error.HTTPError:
            break
        except OSError:
            time.sleep(0.3)
    else:
        raise RuntimeError(f"COA's entry did not start; see {STATE}/coa-entry-real.log")
    conf = STATE / "nginx" / "nginx.conf"
    text = conf.read_text()
    if "# applications.py" not in text:
        location = (
            f"  location = {REGISTRATION} {{   # applications.py: COA's real entry screens the form\n"
            f"    proxy_pass http://127.0.0.1:{port};\n    proxy_http_version 1.1;\n"
            f"    proxy_set_header Host $host;\n  }}\n"
        )
        marker = f"  location /idp/realms/{REALM}/ {{"
        assert text.count(marker) == 1, "the stand-in for COA's entry is not what this walk expects"
        text = text.replace(marker, location + marker)
    text = re.sub(r"(# applications.py[^\n]*\n\s*proxy_pass http://127\.0\.0\.1:)\d+", rf"\g<1>{port}", text)
    conf.write_text(text)
    subprocess.run(["nginx", "-p", f"{STATE}/nginx/", "-c", str(conf), "-s", "reload"],  # noqa: S603, S607
                   check=True, capture_output=True)
    time.sleep(1)
    return process, port


# ─── somebody without a browser: the same journey over HTTP ─────────────────────────


class Visitor:
    """A cookie-keeping client that follows the console's "apply" link to the provider's form."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        context = ssl.create_default_context(cafile=CA_FILE)
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self.jar), run._NoRedirect(),  # noqa: SLF001
        )

    def fetch(self, url: str, form: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        try:
            with self.opener.open(urllib.request.Request(url, data=data), timeout=30) as response:
                return response.status, run._headers(response.headers), response.read().decode("utf-8", "replace")  # noqa: SLF001
        except urllib.error.HTTPError as exc:
            return exc.code, run._headers(exc.headers), exc.read().decode("utf-8", "replace")  # noqa: SLF001

    def form(self) -> tuple[str | None, str]:
        """The registration form's action (None when the provider shows no form) and the page's text."""
        status, headers, _ = self.fetch(f"{LP}/api/auth/oidc/apply")
        assert status == 302, status
        _, _, page = self.fetch(headers["location"])
        found = re.search(r'<form[^>]*id="kc-register-form"[^>]*action="([^"]+)"', page)
        return (found.group(1).replace("&amp;", "&") if found else None), text_of(page)

    def apply(self, username: str, contact: str | None = None, password: str = PASSWORD) -> tuple[int, str, dict]:
        action, said = self.form()
        if action is None:
            return 0, said, {}
        status, headers, page = self.fetch(action, {
            "username": username, "password": password, "password-confirm": password,
            "contactEmail": contact or f"{username}@corp.example",
        })
        return status, text_of(page), headers

    def sign_in(self, client_id: str, redirect_uri: str, username: str, password: str = PASSWORD) -> tuple[str, str]:
        """A sign-in at the provider with the right password: (the redirect it ended in, the page shown)."""
        import base64  # noqa: PLC0415
        import hashlib  # noqa: PLC0415

        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=").decode()
        query = urllib.parse.urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": "openid email profile", "state": "s", "nonce": "n",
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        _, _, page = self.fetch(f"{ISSUER}/protocol/openid-connect/auth?{query}")
        action = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
        if not action:
            return "", text_of(page)
        _, headers, answered = self.fetch(action.group(1).replace("&amp;", "&"),
                                          {"username": username, "password": password})
        return headers.get("location", ""), text_of(answered)


def text_of(page: str) -> str:
    import html  # noqa: PLC0415

    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.DOTALL)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()


# ─── the browser ───────────────────────────────────────────────────────────────────


def open_form(page: Page) -> None:
    """Open the console: it goes straight on to the provider's sign-in page, whose "申请账户"
    leads to the provider's own registration page."""
    page.goto(f"{LP}/")
    run.reach_provider(page)  # a console that went there by itself often stops first: its button
    page.locator("#kc-registration a").click()
    page.wait_for_selector("#kc-register-form")


def fill_and_submit(page: Page, username: str, contact: str, password: str = PASSWORD) -> str:
    page.fill("#username", username)
    page.fill("#password", password)
    page.fill("#password-confirm", password)
    page.fill("#contactEmail", contact)
    page.click('#kc-register-form input[type="submit"]')
    page.wait_for_load_state("networkidle")
    return page.inner_text("body")


def provider_sign_in(page: Page, username: str, password: str = PASSWORD) -> None:
    """Open the console (it goes on to the provider by itself), then the provider's form."""
    run.start_sso(page)
    if page.url.startswith(f"{ISSUER}/") and page.locator("#password").count():
        if page.locator("#username").count() and page.locator("#username").is_editable():
            page.fill("#username", username)
        page.fill("#password", password)
        page.click("#kc-login")
        page.wait_for_load_state("networkidle")


def builtin_admin_in_browser(page: Page) -> None:
    page.goto(f"{LP}/?auth=local")  # the built-in administrator's form, by its own address
    page.fill("#auth-username", BUILTIN_ADMIN)
    page.fill("#auth-password", secret("launchpad-admin-password"))
    page.locator('[data-testid="auth-local-form"] button[type="submit"]').click()
    page.wait_for_selector('[data-testid="v2-shell"]')


def applications_of(admin) -> dict:
    status, _, body = admin.call("GET", "/api/users/applications")
    assert status == 200, (status, body)
    return body


def console_account(admin, username: str) -> dict | None:
    _, _, body = admin.call("GET", f"/api/users?q={urllib.parse.quote(username)}")
    return next((item for item in body["items"] if item["username"] == username), None)


# ─── the walk ──────────────────────────────────────────────────────────────────────


def walk(playwright, handler, endpoint) -> None:  # noqa: PLR0915
    import idp_init  # noqa: PLC0415 - COA's own helper, on the path since coa_handler()

    kc_admin = run.keycloak_admin()
    config = handler._config()  # noqa: SLF001
    account = lambda name: idp_init.describe_user(kc_admin, config, username=name)  # noqa: E731
    admin = admin_api()
    shots = STATE / "applications-shots"
    shots.mkdir(exist_ok=True)

    print("== applying", flush=True)
    with run.browser_context(playwright) as context:
        page = context.new_page()
        page.goto(f"{LP}/")
        page.wait_for_selector("#kc-registration a")
        check("the console opens on the provider's sign-in page: login name, password and 申请账户 on one page",
              page.url.startswith(f"{ISSUER}/") and page.locator("#username").count() == 1
              and page.locator("#password").count() == 1
              and page.locator("#kc-registration a").inner_text().strip() == "申请账户",
              page.locator("#kc-registration").inner_text())
        page.screenshot(path=str(shots / "1-sign-in-page.png"))
        open_form(page)
        fields = page.eval_on_selector_all("#kc-register-form input:not([type=hidden]):not([type=submit])",
                                           "els => els.map(e => e.name)")
        check("it leads to the provider's own page, in Chinese, with a login name, a password twice and an e-mail",
              page.url.startswith(f"{ISSUER}/") and fields == ["username", "password", "password-confirm", "contactEmail"]
              and "申请账户" in page.inner_text("body") and "登录名" in page.inner_text("body"),
              {"fields": fields, "at": urllib.parse.urlsplit(page.url).path})
        page.screenshot(path=str(shots / "2-application-form.png"))

        # what the form says before it is submitted: the password's length beside its
        # label, and a login name outside the rule in red as soon as the field is left
        colour = "el => getComputedStyle(el).color"
        beside = page.eval_on_selector('#kc-register-form label[for="password"]',
                                       "el => getComputedStyle(el, '::after').content")
        page.fill("#username", "ZhangSan")
        page.locator("#password").focus()
        marked = page.eval_on_selector("#form-help-text-after-username", colour)
        page.fill("#username", "zhangsan")
        page.locator("#password").focus()
        unmarked = page.eval_on_selector("#form-help-text-after-username", colour)
        page.fill("#password", "short")
        page.locator("#contactEmail").focus()
        page.wait_for_timeout(300)
        too_short = page.inner_text("#input-error-container-password")
        check("the form states the password's length, marks a login name outside the rule once the field is "
              "left, and says a short password is too short — all before it is submitted",
              "12" in beside and marked == "rgb(219, 0, 0)" and unmarked != marked
              and "密码至少要 12 位。" in too_short,
              {"beside the label": beside, "outside the rule": marked, "inside": unmarked, "short": too_short})
        page.screenshot(path=str(shots / "2b-form-says-the-rules.png"))

        said = fill_and_submit(page, "ZhangSan", "zhang.san@corp.example")
        check("a login name outside the rule is refused by COA's entry, before the provider sees it",
              "3 到 32 位" in said and account("zhangsan") is None, said[:120])
        page.screenshot(path=str(shots / "2c-refused-by-the-entry.png"))
        page.locator("#back").click()
        page.wait_for_selector("#kc-register-form")
        check("the refusal page's button goes back to the form, with what was typed still in it",
              page.input_value("#username") == "ZhangSan"
              and page.input_value("#contactEmail") == "zhang.san@corp.example",
              {"login name": page.input_value("#username")})
        open_form(page)
        said = fill_and_submit(page, "local-admin", "x@corp.example")
        check("a reserved login name is refused with the sentence for a name that is taken",
              "这个登录名不能用，请换一个。" in said and account("local-admin") is None, said[:120])

        open_form(page)
        said = fill_and_submit(page, ZHANG, "zhang.san@corp.example")
        back = page.locator(f'a[href="{LP}/"]')
        check("a good application ends on the provider's notice, with a way back to the console",
              "申请已提交" in said and back.count() == 1, said[-160:])
        page.screenshot(path=str(shots / "3-application-received.png"))
        back.click()
        run.reach_provider(page)  # the console, without a session, goes on to the sign-in
        page.wait_for_selector("#username")
        check("back at the console the applicant has no session", not run.status_of(page)["authenticated"])

        print("== while the application waits", flush=True)
        pending = account(ZHANG) or {}
        check("at the provider the account has no e-mail, no group and is not approved",
              pending.get("approved") is False and not pending.get("email") and pending.get("groups") == [],
              {key: pending.get(key) for key in ("approved", "email", "emailVerified", "groups")})
        time.sleep(1.2)  # two refusals within a second trip the provider's quick-login lock
        provider_sign_in(page, ZHANG)
        check("the right password gets no further than the provider's notice: no console session",
              "等待管理员批准" in page.inner_text("body") and page.url.startswith(f"{ISSUER}/"),
              page.inner_text("body")[-120:])
        page.screenshot(path=str(shots / "4-waiting.png"))
        page.goto(f"{LP}/")
        run.reach_provider(page)  # no session: the console goes on to the provider
        page.wait_for_selector("#username")
        statuses = {path: run.api_status(page, path) for path in
                    ("/api/agents", "/api/coa/data/principals/me/grants", "/api/users", "/api/users/applications")}
        check("the console answers the applicant's browser as it answers anybody without a session",
              set(statuses.values()) == {401} and not run.status_of(page)["authenticated"], statuses)
        check("the console has no account for the applicant", console_account(admin, ZHANG) is None)
    visitor = Visitor()
    time.sleep(1.2)
    for client_id, redirect_uri in (("coa-mcp-cli", "http://localhost:9876/oauth/callback"),
                                    ("launchpad-web", f"{LP}/api/auth/oidc/callback")):
        location, shown = Visitor().sign_in(client_id, redirect_uri, ZHANG)
        check(f"the provider issues the applicant no code for {client_id}: nothing to present to COA",
              "code=" not in location and "等待管理员批准" in shown, shown[-80:])
        time.sleep(1.2)
    coa = {path: visitor.fetch(f"{KC}{path}")[0] for path in ("/api/principals/me/grants", "/agentcore/mcp/")}
    check("and COA's entry answers a caller without a token as before", all(code in (401, 403, 404, 405) for code in coa.values()), coa)

    print("== the administrator", flush=True)
    listed = applications_of(admin)
    mine = next((item for item in listed["items"] if item["username"] == ZHANG), {})
    check("Users lists the application: login name, the address as typed, when, from where",
          mine.get("contact_email") == "zhang.san@corp.example" and bool(mine.get("applied_at"))
          and mine.get("source") == "127.0.0.1" and mine.get("approvable") is True
          and listed["groups"] == ["launchpad-users"] and listed["registration"]["open"] is True,
          {**mine, "id": "<id>"})
    with run.browser_context(playwright) as context:
        page = context.new_page()
        builtin_admin_in_browser(page)
        page.goto(f"{LP}/v2/users")
        page.wait_for_selector('[data-testid="v2-applications-table"]')
        block = page.get_by_test_id("v2-applications").inner_text()
        check("the Users page shows it above the accounts, the address marked as unverified",
              ZHANG in block and "zhang.san@corp.example" in block and "申请人填写，未经验证" in block and "账户申请（1）" in block,
              block[:200])
        page.screenshot(path=str(shots / "5-users-applications.png"), full_page=True)
        page.get_by_test_id(f"v2-applications-approve-{mine['id']}").click()
        page.wait_for_selector('[data-testid="v2-applications-approve"]')
        dialog = page.get_by_test_id("v2-applications-approve").inner_text()
        group_on = page.get_by_test_id("v2-applications-approve-group-launchpad-users").get_attribute("aria-pressed")
        check("approving asks for the environments, the validity, the permissions and the group to join (ticked), "
              "and reminds that the address is not verified",
              group_on == "true" and "没有经过验证" in dialog and "launchpad-users" in dialog, dialog[:160])
        page.screenshot(path=str(shots / "6-approve-dialog.png"))
        page.get_by_test_id("v2-applications-approve-ok").click()
        page.wait_for_function("() => !document.querySelector('[data-testid=\"v2-applications-approve\"]')")
        deadline = time.time() + 30
        while time.time() < deadline and console_account(admin, ZHANG) is None:
            time.sleep(0.5)
    approved, console = account(ZHANG) or {}, console_account(admin, ZHANG) or {}
    check("approved at the provider: an address of the account's own, the group, and it may sign in",
          approved.get("approved") is True and approved.get("email") == f"{ZHANG}@{REALM}.invalid"
          and approved.get("emailVerified") is True and approved.get("groups") == ["launchpad-users"],
          {key: approved.get(key) for key in ("approved", "email", "emailVerified", "groups")})
    check("and in the console: the account exists, active, a business user in the default environment",
          console.get("status") == "active" and console.get("role") == "member"
          and console.get("email") == f"{ZHANG}@{REALM}.invalid" and console.get("workspaces") == ["default"]
          and console.get("permissions", {}).get("agents.deploy") is False,
          {key: console.get(key) for key in ("status", "role", "email", "workspaces", "days_remaining")})
    check("the console reached the applications function and the read-only one, and no other",
          {name for name, _ in endpoint.asked} <= {APPLICATIONS, DIRECTORY}
          and (APPLICATIONS, "approve-application") in endpoint.asked,
          sorted(set(endpoint.asked)))

    print("== the approved applicant", flush=True)
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, ZHANG)
        me = run.status_of(page) if run.in_console(page) else {}
        check("one sign-in with the password they chose and they are in, without a second approval",
              me.get("authenticated") is True and me.get("username") == ZHANG and me.get("role") == "member", me)
        data = page.evaluate(
            "fetch('/api/coa/data/principals/me/grants', {headers: {'X-Launchpad-Data': '1'}}).then(r => r.status)")
        check("the data pages are theirs to open: the console forwards their request to COA's entry",
              data == 200, data)
    time.sleep(1.2)
    location, _shown = Visitor().sign_in("coa-mcp-cli", "http://localhost:9876/oauth/callback", ZHANG)
    check("and an MCP client of their own now gets a code", "code=" in location)

    print("== rejecting; names that are taken", flush=True)
    status, said, _ = Visitor().apply(ZHANG)
    check("a login name that is taken is refused with the one sentence, by the provider",
          status == 200 and "这个登录名不能用，请换一个。" in said, said[-80:])
    status, said, _ = Visitor().apply(LI, "li.si@corp.example")
    listed = applications_of(admin)
    li = next((item for item in listed["items"] if item["username"] == LI), {})
    check("a second person applies", "申请已提交" in said and bool(li))
    status, _, body = admin.call("POST", f"/api/users/applications/{li.get('id')}/reject")
    time.sleep(1.2)
    location, shown = Visitor().sign_in("coa-mcp-cli", "http://localhost:9876/oauth/callback", LI)
    check("rejected: the application is gone at the provider, its password signs nobody in, the console has no account",
          status == 200 and body == {"ok": True, "rejected": True} and account(LI) is None
          and "code=" not in location and console_account(admin, LI) is None
          and all(item["username"] != LI for item in applications_of(admin)["items"]),
          shown[-60:])
    check("what the rejected applicant reads says what may have become of an application, and it is the "
          "sentence anybody with a wrong password reads",
          "登录名或密码不正确" in shown and "申请可能没有通过：" in shown and "过期" not in shown
          and Visitor().sign_in("coa-mcp-cli", "http://localhost:9876/oauth/callback", "nobody-of-that-name")[1]
          .count("登录名或密码不正确。如果你申请过账户") == 1,
          shown[-80:])
    status, said, _ = Visitor().apply(LI, "li.si@corp.example")
    check("the login name can be applied for again", "申请已提交" in said and (account(LI) or {}).get("approved") is False)
    status, _, body = admin.call("POST", f"/api/users/applications/{(account(ZHANG) or {}).get('id')}/reject")
    check("an account that was approved cannot be rejected through the console any more",
          status == 404 and (account(ZHANG) or {}).get("approved") is True, body)
    try:
        handler.handler({"action": "add-user", "username": LI, "email": "li.si@corp.example", "groups": ["Admin"]}, None)
        adopted = True
    except ValueError:
        adopted = False
    check("an operator's add-user does not take over the login name of a waiting application",
          not adopted and not (account(LI) or {}).get("email") and (account(LI) or {}).get("groups") == [])
    status, said, _ = Visitor().apply("alice@example.com")
    check("asking for somebody's address as a login name is refused by the entry: nothing is said about addresses",
          status == 400 and "3 到 32 位" in said, said[:80])

    print("== an operator closes the application page; the number of waiting applications does not", flush=True)
    waiting = applications_of(admin)
    check("applications wait and the page is open: no number of them closes it",
          waiting["total"] >= 1 and waiting["registration"] == {"open": True, "reason": None}, waiting["registration"])
    handler.handler({"action": "set-applications", "open": False}, None)
    closed = applications_of(admin)
    status, said, _ = Visitor().apply("toolate")
    with run.browser_context(playwright) as context:
        page = context.new_page()
        # the console reads the provider's own description again at the start of a sign-in, when
        # its copy is older than a few seconds; until one starts it offers what it last heard
        time.sleep(6)
        page.goto(f"{LP}/")
        page.wait_for_selector("#username")
        offered = page.locator("#kc-registration a").count()
        # and where the console shows its own page (here: after a refused sign-in), it does not either
        page.goto(f"{LP}/?auth_error=auth.oidc_denied")
        page.wait_for_selector('[data-testid="auth-sso-button"]')
        offered += page.locator('[data-testid="auth-apply-button"]').count()
    check("closed by an operator the provider's page says so, takes nothing, and the console stops offering it",
          closed["registration"] == {"open": False, "reason": "closed by an operator"}
          and status == 0 and "现在不接受新的账户申请" in said and account("toolate") is None and offered == 0,
          {"registration": closed["registration"], "said": said[-60:], "offered": offered})
    handler.handler({"action": "set-applications", "open": True}, None)
    reopened = applications_of(admin)
    check("the operator opens it again, and the applications that waited still wait",
          reopened["registration"]["open"] is True and reopened["total"] == waiting["total"])

    print("== an account that is disabled, then deleted, in Users", flush=True)
    li = next((item for item in applications_of(admin)["items"] if item["username"] == LI), {})
    status, _, approved = admin.call("POST", f"/api/users/applications/{li.get('id')}/approve",
                                     {"groups": ["launchpad-users"], "workspace_ids": ["default"]})
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, LI)
        signed_in = run.in_console(page) and run.status_of(page).get("username") == LI
        admin.call("PATCH", f"/api/users/{approved.get('id')}", {"status": "disabled"})
        # the person presses something: the page is left, and the sign-in page says why at once
        page.get_by_test_id("v2-center-chat").click()
        page.wait_for_selector('[data-testid="auth-ended"]')
        told = page.get_by_test_id("auth-ended").inner_text().strip()
        check("disabled while using the console: the sign-in page says so before they press anything",
              status == 200 and signed_in and told == "该账户已被停用，请联系管理员。", told)
        page.screenshot(path=str(shots / "5-disabled-while-signed-in.png"))
    admin.call("PATCH", f"/api/users/{approved.get('id')}", {"status": "active"})
    status, _, body = admin.call("DELETE", f"/api/users/{approved.get('id')}")
    time.sleep(1.2)
    location, shown = Visitor().sign_in("coa-mcp-cli", "http://localhost:9876/oauth/callback", LI)
    check("deleted in Users: gone at the provider too — its password signs nobody in, and no account comes back",
          status == 200 and body == {"ok": True, "identity": "deleted"} and account(LI) is None
          and "code=" not in location and "登录名或密码不正确" in shown and console_account(admin, LI) is None,
          {"answer": body, "at the provider": account(LI)})
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, LI)
        check("the deleted person's sign-in ends at the provider's own page, and Users gains no pending account",
              not page.url.startswith(LP) and console_account(admin, LI) is None, page.url[:60])
    # an account an operator opened is not the console's to delete: both sides stay
    operator_opened = "alice@example.com"
    kept = run.ensure_approved(playwright, admin, operator_opened)
    status, _, body = admin.call("DELETE", f"/api/users/{kept['id']}")
    still = run.console_user(admin, operator_opened) or {}
    check("an account an operator opened is refused: neither side changes, and the answer says why",
          status == 409 and body.get("code") == "users.identity_kept"
          and "an operator opened it" in (body.get("detail") or {}).get("reason", "")
          and still.get("status") == "active"
          and (account(operator_opened) or {}).get("enabled") is True,
          {"status": status, "code": body.get("code")})

    print("== too many submissions from one address", flush=True)
    outcomes = []
    for index in range(4):
        status, said, headers = Visitor().apply(f"flood{index}")
        outcomes.append((status, headers.get("retry-after")))
        if status == 429:
            break
    created = [index for index in range(4) if account(f"flood{index}") is not None]
    check(f"after {PER_ADDRESS} submissions from one address COA's entry answers 429 and the provider sees no more",
          outcomes[-1][0] == 429 and int(outcomes[-1][1] or 0) > 0 and "申请过于频繁" in said
          and len(created) == len(outcomes) - 1, {"outcomes": outcomes, "created": created})
    minutes = -(-int(outcomes[-1][1] or 0) // 60)
    check("and the page says for how long, as its header does", f"请在约 {minutes} 分钟后再试" in said, said[-60:])
    for item in applications_of(admin)["items"]:
        admin.call("POST", f"/api/users/applications/{item['id']}/reject")
    check("the administrator clears the list", applications_of(admin)["total"] == 0)

    print("== console administrators by group", flush=True)
    first = account("admin") or {}
    check("the provider's first administrator is in the console administrators' group since the initializer ran",
          "launchpad-admins" in first.get("groups", []), first.get("groups"))
    handler.handler({"action": "add-user", "username": ZHANG, "groups": ["launchpad-admins"]}, None)
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, ZHANG)
        me = run.status_of(page) if run.in_console(page) else {}
        row = console_account(admin, ZHANG) or {}
        check("put in the group by an operator: an administrator at the next sign-in, no approval, no expiry",
              me.get("role") == "admin" and row.get("role_source") == "idp_group" and row.get("expires_at") is None
              and run.api_status(page, "/api/users") == 200,
              {"role": me.get("role"), "role_source": row.get("role_source"), "expires_at": row.get("expires_at")})
        page.goto(f"{LP}/v2/users?view=detail&user={ZHANG}")
        page.wait_for_selector('[data-testid="v2-users-role"]')
        check("Users says where the role comes from and offers no way to change it",
              "来自身份源的用户组" in page.get_by_test_id("v2-users-role").inner_text()
              and page.get_by_test_id("v2-users-role-toggle").is_disabled()
              and page.get_by_test_id("v2-users-extend7").is_disabled())
        page.screenshot(path=str(shots / "7-administrator-by-group.png"), full_page=True)
        status, _, body = admin.call("PATCH", f"/api/users/{row['id']}", {"role": "member"})
        check("and the API refuses to demote it by hand", status == 409 and body.get("code") == "users.role_from_provider", body.get("code"))

        removed = handler.handler({"action": "remove-from-group", "username": ZHANG, "group": "launchpad-admins"}, None)
        deadline = time.time() + 100
        while time.time() < deadline and (console_account(admin, ZHANG) or {}).get("role") == "admin":
            time.sleep(3)
        row = console_account(admin, ZHANG) or {}
        check("taken out of the group by an operator: within the console's next directory check a member again, "
              "and the administrator's session is over",
              removed.get("removed") is True and row.get("role") == "member" and row.get("role_source") is None
              and row.get("status") == "active" and not run.status_of(page)["authenticated"],
              {"role": row.get("role"), "status": row.get("status"), "days_remaining": row.get("days_remaining"),
               "waited_s": int(100 - (deadline - time.time()))})
        provider_sign_in(page, ZHANG)
        me = run.status_of(page) if run.in_console(page) else {}
        check("their next sign-in is a member's", me.get("role") == "member" and run.api_status(page, "/api/users") == 403, me.get("role"))

    # A token that lists no administrators' group, for an administrator the group made: the provider leaves
    # the claim out for somebody in no group, and a mapper somebody broke looks the same. The console asks
    # the directory before it takes the role away.
    print("== a token without the group, and what the directory says", flush=True)
    idp = handler.idp_init
    provider_admin = idp.KeycloakAdmin(config)
    handler.handler({"action": "add-user", "username": ZHANG, "groups": ["launchpad-admins"]}, None)
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, ZHANG)
        row = console_account(admin, ZHANG) or {}
        again_admin = run.in_console(page) and row.get("role") == "admin" and row.get("role_source") == "idp_group"
    client = idp.find_login_client(provider_admin, config, "launchpad-web") or {}
    mappers_path = f"/{idp.REALM}/clients/{client.get('id')}/protocol-mappers/models"
    _s, _h, mappers = provider_admin.request("GET", mappers_path)
    for mapper in mappers or []:
        if mapper.get("name") == idp.GROUP_PATH_MAPPER_NAME:  # the mapper is "broken" by hand
            provider_admin.request("DELETE", f"{mappers_path}/{mapper['id']}")
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, ZHANG)
        refused = not run.in_console(page)
        said = page.get_by_test_id("auth-sso-error").inner_text() if page.get_by_test_id("auth-sso-error").count() else ""
        row = console_account(admin, ZHANG) or {}
        check("the group mapper broken by hand, the person still in the group: the token lists no group, the "
              "directory says they are in it - the sign-in is refused and the administrator stays one",
              again_admin and refused and bool(said) and row.get("role") == "admin"
              and row.get("role_source") == "idp_group" and row.get("status") == "active",
              {"was_admin": again_admin, "refused": refused, "said": said[:60], "role": row.get("role")})
        page.screenshot(path=str(shots / "8-token-and-directory-disagree.png"), full_page=True)
    restored = handler.handler({"action": "initialize"}, None)
    time.sleep(6)  # (the console reads the provider's metadata afresh after five seconds)
    with run.browser_context(playwright) as context:
        page = context.new_page()
        provider_sign_in(page, ZHANG)
        me = run.status_of(page) if run.in_console(page) else {}
        check("the next run of the initializer puts the mapper back, and the administrator signs in again",
              restored.get("consoleAdminGroup") == "launchpad-admins" and me.get("role") == "admin", me.get("role"))


def main() -> int:
    handler = coa_handler()
    endpoint = lambda_endpoint(handler)
    entry, _port = start_real_entry()
    # the backend with the two functions it may invoke behind the loopback endpoint; the
    # applications function's name is the one next to the read-only one's
    run.backend(LAUNCHPAD_OIDC_DIRECTORY_FUNCTION=DIRECTORY, LAUNCHPAD_OIDC_DIRECTORY_CHECK_SECONDS="60",
                AWS_ENDPOINT_URL_LAMBDA=f"http://127.0.0.1:{endpoint.server_address[1]}")
    try:
        with sync_playwright() as playwright:
            try:
                walk(playwright, handler, endpoint)
            except Exception as exc:  # noqa: BLE001 — a broken walk is a failed check
                check("the walk itself broke", False, f"{type(exc).__name__}: {exc}"[:400])
    finally:
        entry.terminate()
        entry.wait(timeout=10)
    failed = [r for r in run.RESULTS if not r["pass"]]
    (STATE / "applications-results.json").write_text(json.dumps(run.RESULTS, indent=2, ensure_ascii=False))
    print(f"\n{len(run.RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
