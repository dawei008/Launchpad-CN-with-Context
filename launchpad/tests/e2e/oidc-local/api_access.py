#!/usr/bin/env python3
"""A person's access credential for `/v1`, end to end on one machine: the command-line
helper pairs, the person confirms in the console and enters the password again at the real
Keycloak, the helper calls an Agent, and COA's dedicated service sees that PERSON.

Contract: launchpad/docs/cn/interfaces/api-access.md (and coa-delegation.md beside it for
what COA is shown). `env.sh up` gives the real Keycloak — realm and `launchpad-web` created by the
platform's own initializer, which is where the client's longer refresh maximum comes from —
and this checkout's backend. `delegation.py`'s loopback runtime, gateway and COA's real
service stand behind the backend (its header says what stands in there), on the sealed
path: the interceptor is attached once, with the product's own command, the hub seals
the person's token into its principal token and the gateway's interceptor puts it on the call.

    the helper (samples/api-client/lpapi.py, a subprocess, verified TLS against the CA)
        └─ POST /v1/auth/pairings ─▶ backend                          real
    the person (HTTP walk of the console's API and of Keycloak's pages)
        └─ approve ─▶ Keycloak asks for the password again ─▶ callback  real
    the helper ─ poll ─▶ credential ─ /v1 invoke ─▶ backend ─▶ runtime ─▶ gateway ─▶ COA
                                                 (sealed)        (the interceptor opens it)

Groups (all by default; name some to run only those):

    pair      the walk; what the confirmation shows; the password is asked again; the
              credential file; COA's audit line names the person, the entrance is `api`
    attacks   guessed codes, a replayed device code, somebody else confirming, another
              person's password at the provider, a link instead of a POST, the credential
              on the console's own API
    ends      sign-out, the provider's notice (disabled there), disabled in the console:
              the same credential is a 401 at once
    lapse     the console sign-in's time runs out while the credential lives: the
              credential still gets the person's token from Keycloak (the sign-in's refresh
              token is held, not revoked), and both are revoked when the credential ends
    limits    the credential's own lifetime and idle limit, on shortened settings
    provider  Keycloak's own lifetimes shortened (the console client's idle limit one
              minute, its maximum the realm's as the initializer sets it): a credential
              confirmed two minutes into a session at the provider still gets its whole
              lifetime, and a console sign-in whose token ran out there ends nothing else
    browser   the console pages in a real Chromium (needs the console bundle of THIS
              checkout: OIDC_E2E_DIST or frontend/dist): the confirmation page reached
              through the sign-in, what it shows, the tick, Keycloak's password page, the
              list, "revoke all", and the one-time display of a credential asked for there

Exit status 0 when every check passes. Results: `<state>/api-access/results.json`.
Nothing here touches AWS or a deployed environment; every account is synthetic.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))

import delegation as d  # noqa: E402 — the loopback runtime, gateway and COA's real service

LPAPI = d.REPO / "launchpad" / "samples" / "api-client" / "lpapi.py"
GROUPS = ("pair", "attacks", "ends", "lapse", "limits", "provider", "roles", "browser")
check = d.check


def coa_python_path() -> str:
    """This checkout's COA sources first, whatever the borrowed interpreter has installed."""
    roots = [*d.COA_DIR.glob("packages/*/src"), *d.COA_DIR.glob("libs/*/src"),
             *d.COA_DIR.glob("*/src")]
    return os.pathsep.join(str(root) for root in roots)


def main() -> int:
    wanted = [name for name in sys.argv[1:] if name in GROUPS] or list(GROUPS)
    v = d.env_vars()
    state = Path(v["STATE"])
    out_dir = state / "api-access"
    out_dir.mkdir(exist_ok=True)
    os.environ.update({
        "LAUNCHPAD_ENV_NAME": d.ENV, "LAUNCHPAD_DATABASE_URL": f"sqlite:///{out_dir}/driver.db",
        "LAUNCHPAD_COA_GATEWAY_TARGET": d.TARGET, "AWS_ACCESS_KEY_ID": d.HUB_KEY,
        "AWS_SECRET_ACCESS_KEY": "e2e-none", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_DEFAULT_REGION": d.REGION, "NO_PROXY": "*", "no_proxy": "*"})
    d.publish_model()
    os.environ["PYTHONPATH"] = coa_python_path()
    try:
        coa = d.CoaService(v, state, out_dir)
    finally:
        os.environ.pop("PYTHONPATH", None)
    try:
        return walk(v, state, out_dir, coa, wanted)
    finally:
        coa.stop()
        (out_dir / "results.json").write_text(json.dumps(d.RESULTS, indent=2))


def walk(v: dict[str, str], state: Path, out_dir: Path, coa: Any,  # noqa: PLR0915
         wanted: list[str]) -> int:
    ca_file = str(state / "certs" / "ca.pem")
    secret = lambda name: (state / "secrets" / name).read_text().strip()  # noqa: E731
    users = json.loads((state / "users.json").read_text())
    _kms, _aws, gateway, runtime, deployed = d.behind_the_backend(coa)
    origin = v["LP_ORIGIN"]
    agents: dict[str, str] = {}

    def backend(**settings: str) -> None:
        """(Re)start the backend with the deployed settings plus `settings`."""
        env = {**d.backend_environment(deployed), **settings}
        subprocess.run([d.ENV_SH, "backend"], check=True, env=env, capture_output=True)
        agents.update(d.seed(state / "launchpad.db", runtime, gateway))

    backend()
    # the gateway's interceptor, attached once the way a deployment attaches it (the ledger
    # row and the bucket outlive the restarts below): from here the hub seals
    d.interceptor_command(state, deployed, "--apply")
    shutil.rmtree(out_dir / "helpers", ignore_errors=True)   # a rerun starts without credentials

    import idp_init
    from lpcoa_acceptance import idp
    from lpcoa_acceptance.console import Console
    from lpcoa_acceptance.http import Agent, UrllibTransport

    config = idp_init.config_from_env({
        "IDP_BASE_URL": v["KC_INTERNAL"], "IDP_ENTRY_ORIGIN": v["KC_ORIGIN"],
        "IDP_REALM": v["REALM"], "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap",
        "IDP_BOOTSTRAP_CLIENT_SECRET": secret("kc-bootstrap"),
        "IDP_LAUNCHPAD_ORIGIN": origin})
    keycloak = idp_init.KeycloakAdmin(config)

    def console() -> Console:
        return Console(Agent(UrllibTransport(ca_file)), origin, "default")

    def account(email: str) -> Any:
        return idp.Account(email, users[email]["password"])

    def admin() -> Console:
        session = console()
        assert session.login_local("local-admin", secret("launchpad-admin-password")).status == 200
        return session

    def sign_in(email: str) -> Console:
        """A console session of `email` — with no credential left from an earlier run."""
        session = console()
        result = session.sso_sign_in(account(email), v["ISSUER"])
        if result.kind == "pending":
            row = admin().find_user(email)
            admin().patch_user(row["id"], {"status": "active", "workspace_ids": ["default"]})
            result = session.sso_sign_in(account(email), v["ISSUER"])
        assert result.kind == "console", result.brief()
        session.revoke_all_credentials()
        return session

    def ledger(query: str, *args: Any) -> list[tuple]:
        with sqlite3.connect(state / "launchpad.db", timeout=30) as db:
            return db.execute(query, args).fetchall()

    def user_id(email: str) -> str:
        return ledger("SELECT id FROM users WHERE email = ?", email)[0][0]

    def provider_sessions(email: str) -> int:
        person = idp_init.find_user(keycloak, config, email)
        _s, _h, sessions = keycloak.request("GET", f"/{idp_init.REALM}/users/{person['id']}/sessions")
        return len(sessions or [])

    def end_provider_sessions(email: str) -> None:
        """Nothing of `email` is left at Keycloak (what an administrator's "sign out" does
        there; Keycloak tells the console, which ends what it holds of those sessions)."""
        person = idp_init.find_user(keycloak, config, email)
        keycloak.request("POST", f"/{idp_init.REALM}/users/{person['id']}/logout")

    def set_enabled(email: str, enabled: bool) -> None:
        person = idp_init.find_user(keycloak, config, email)
        keycloak.request("PUT", f"/{idp_init.REALM}/users/{person['id']}",
                         {**person, "enabled": enabled})
        if not enabled:   # what the identity stack's disable-user does: end the sessions too
            keycloak.request("POST", f"/{idp_init.REALM}/users/{person['id']}/logout")

    class Helper:
        """One run of the command-line helper, with its own credential file."""

        def __init__(self, name: str) -> None:
            self.store = out_dir / "helpers" / name / "credentials.json"
            self.store.parent.parent.mkdir(exist_ok=True)

        def start(self, *args: str) -> subprocess.Popen:
            env = {"PATH": os.environ["PATH"], "HOME": str(out_dir), "LPAPI_LANG": "en",
                   "NO_PROXY": "*", "no_proxy": "*"}
            return subprocess.Popen(  # noqa: S603
                [sys.executable, "-I", str(LPAPI), "--server", origin, "--ca-file", ca_file,
                 "--no-browser", "--credentials", str(self.store), *args],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def run(self, *args: str, timeout: float = 180) -> tuple[int, str, str]:
            process = self.start(*args)
            out, err = process.communicate(timeout=timeout)
            return process.returncode, out, err

        def pair(self, *args: str, confirm: Any) -> tuple[int, str, str]:
            """Run a command that has to pair first; `confirm(user_code, said)` is the
            person's part. Returns `(exit status, stdout, stderr)`."""
            process = self.start(*args)
            said: list[str] = []
            assert process.stderr is not None
            for line in process.stderr:
                said.append(line.rstrip("\n"))
                if "Waiting for the confirmation" in line:
                    break
            code = next((s.split()[-1] for s in said if s.strip().startswith("Code:")), "")
            confirm(code, said)
            out, err = process.communicate(timeout=120)
            return process.returncode, out, "\n".join(said) + "\n" + err

        def credential(self) -> str | None:
            try:
                return json.loads(self.store.read_text())[origin]["access_token"]
            except (OSError, KeyError, ValueError):
                return None

    def a_second() -> None:
        """Keycloak's `auth_time` is whole seconds and a confirmation must be STRICTLY later
        than the person's last authentication: a person typing a password is never in the
        same second as their last one; this walk would be."""
        time.sleep(1.1)

    def confirmed_by(session: Console, email: str):
        def confirm(code: str, _said: list[str]) -> None:
            a_second()
            outcome = session.pairing_approve(code, account(email), v["ISSUER"])
            assert outcome.kind == "confirmed", outcome.brief()
        return confirm

    def paired(name: str, session: Console, email: str) -> tuple[Helper, str]:
        helper = Helper(name)
        status, _out, err = helper.pair("whoami", confirm=confirmed_by(session, email))
        assert status == 0 and helper.credential(), err[-400:]
        return helper, str(helper.credential())

    def v1_me(credential: str) -> int:
        return console().v1("GET", "/v1/me", credential).status

    class Mark:
        def __init__(self) -> None:
            self.before = coa.state()

        def new(self) -> dict[str, list[dict[str, Any]]]:
            now = coa.state()
            return {key: now[key][len(self.before[key]):] for key in ("audit", "serve", "traces")}

    analyst = {"resource_roles": [{"role": "data-analyst", "resourceUID": d.NAMESPACE}]}
    coa.grants({f"email:{email}": analyst for email in users})

    # ── the deployment's client registration ─────────────────────────────────────────
    client = idp_init.find_login_client(keycloak, config, idp_init.LAUNCHPAD_CLIENT_ID)
    attributes = client.get("attributes", {})
    _s, _h, realm = keycloak.request("GET", f"/{idp_init.REALM}")
    check("the initializer gave the console's client eight idle hours and NO maximum of its "
          "own below the realm's thirty days (the credential's seven days are the console's "
          "to enforce)",
          (attributes.get("client.session.idle.timeout"),
           attributes.get("client.session.max.lifespan")) == ("28800", "2592000")
          and (realm or {}).get("ssoSessionMaxLifespan") == 2592000,
          {**{k: attributes.get(k) for k in ("client.session.idle.timeout",
                                             "client.session.max.lifespan")},
           "realm": (realm or {}).get("ssoSessionMaxLifespan")})

    def not_entered(session: Console, email: str, name: str) -> tuple[Any, int, dict[str, str]]:
        """A program asks; the person presses confirm and follows the address WITHOUT the
        two parameters that ask Keycloak for the password. Returns what came of it, what
        the program is answered afterwards, and what the address asked for."""
        opened = console().pairing_start(name, "walk-host")
        asked = session.call("POST", f"/api/auth/pairings/{opened['user_code']}/approve",
                             {"workspace_id": "default"})
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
            str((asked.json() or {}).get("redirect") or "")).query))
        result = session.pairing_approve(str(opened["user_code"]), account(email), v["ISSUER"],
                                         password=False)
        return result, console().pairing_collect(str(opened["device_code"])).status, query

    if not ledger("SELECT count(*) FROM oidc_sessions")[0][0]:
        # an emptied ledger (`env.sh fresh-console`) knows nothing of the sessions earlier
        # runs left at Keycloak, and the checks below count a person's sessions there
        for email in users:
            end_provider_sessions(email)

    if "pair" in wanted:
        alice = sign_in("alice@example.com")
        # within seconds of the sign-in: an authentication made for the sign-in confirms nothing
        skipped, program, asked_for = not_entered(alice, "alice@example.com", "right after sign-in")
        check("seconds after signing in, the confirmation address WITHOUT prompt=login and "
              "max_age=0: Keycloak shows no password page and answers from its session — "
              "the console does not confirm and the program is still waiting",
              skipped.brief() == {"kind": "refused", "code": "api_access.password_not_entered",
                                  "form_shown": False, "prompt": "login", "max_age": "0"}
              and program == 202 and alice.list_credentials() == [],
              {**skipped.brief(), "program": program})
        sign_in_scope = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(
            console().call("GET", "/api/auth/oidc/login").location or "").query)).get("scope", "")
        check("a confirmation asks Keycloak for the console's own scopes only; a sign-in also "
              "asks for the data pages' (the token a credential keeps cannot be traded for "
              "one COA's entry accepts)",
              asked_for.get("scope") == "openid email profile"
              and "coa-console" in sign_in_scope.split(), {"confirmation": asked_for.get("scope"),
                                                           "sign-in": sign_in_scope})
        helper = Helper("alice")
        shown: dict[str, Any] = {}
        outcome: dict[str, Any] = {}

        def alice_confirms(code: str, said: list[str]) -> None:
            shown.update(said=said, code=code,
                         before=alice.list_credentials(),
                         pairing=alice.pairing_show(code).json())
            a_second()
            result = alice.pairing_approve(code, account("alice@example.com"), v["ISSUER"])
            outcome.update(result.brief())

        status, out, err = helper.pair("whoami", confirm=alice_confirms)
        check("the helper printed the console's confirmation address and a code, and no "
              "browser was opened",
              any(f"{origin}/v2/api-access?view=pair" in s for s in shown.get("said", []))
              and len(shown.get("code", "")) == 9 and "No browser is available" in err,
              shown.get("said"))
        pairing = shown.get("pairing") or {}
        check("the confirmation shows what the program says it is, the machine it reports, "
              "when it asked and for how long the credential would last — and no address the "
              "request came from (behind a load balancer that is the balancer's)",
              pairing.get("client_name") == "lpapi 1.0"
              and pairing.get("client_host") == socket.gethostname()[:128]
              and bool(pairing.get("requested_at")) and "requested_from" not in pairing
              and pairing.get("credential_ttl_seconds") == 7 * 86400
              and pairing.get("user_code") == shown.get("code"),
              {k: pairing.get(k) for k in ("client_name", "client_host", "requested_at",
                                           "credential_ttl_seconds")})
        check("confirming sends the person to Keycloak with prompt=login and max_age=0, and "
              "Keycloak asks for the password although the person is signed in",
              outcome == {"kind": "confirmed", "code": "", "form_shown": True,
                          "prompt": "login", "max_age": "0"}, outcome)
        check("nothing existed before the confirmation; the helper then says whose "
              "credential it holds",
              shown.get("before") == [] and status == 0 and "Account alice" in out
              and "Paired: account alice" in err, {"status": status, "out": out[:200]})
        mode = stat.S_IMODE(helper.store.stat().st_mode) if helper.store.exists() else None
        credential = helper.credential() or ""
        check("the credential is kept in a file only its owner can read, and was never printed",
              mode == 0o600 and credential.startswith("lpat_") and credential not in out + err,
              {"mode": oct(mode) if mode is not None else None})
        listed = alice.list_credentials()
        check("the console lists it: name, machine, when — and not the credential",
              len(listed) == 1 and listed[0]["origin"] == "pairing"
              and listed[0]["name"] == "lpapi 1.0"
              and listed[0]["client_host"] == socket.gethostname()[:128]
              and listed[0]["last_used_at"] is not None and credential not in json.dumps(listed),
              [{k: c.get(k) for k in ("name", "origin", "client_host")} for c in listed])
        hashed = ledger("SELECT token_hash, refresh_token FROM api_credentials")
        check("the ledger holds its hash and a sealed refresh token of its own",
              len(hashed) == 1 and len(hashed[0][0]) == 64 and credential not in str(hashed)
              and bool(hashed[0][1]) and not hashed[0][1].startswith("ey"), len(hashed))

        # a turn through the helper: COA sees the person
        sealed_before = hashed[0][1] if hashed else None
        mark, sent = Mark(), len(gateway.received)
        status, out, err = helper.run("invoke", agents["launchpad"], "revenue by region")
        new = mark.new()
        audit = new["audit"][-1] if new["audit"] else {}
        check("a /v1 turn with the credential reaches COA as that person: identity user, the "
              "person's subject and e-mail, the question answered",
              status == 0 and audit.get("identity") == "user" and audit.get("outcome") == "ok"
              and audit.get("end_user") == users["alice@example.com"]["sub"]
              and audit.get("end_user_email") == "alice@example.com" and len(new["serve"]) == 1,
              {"status": status, "audit": {k: audit.get(k) for k in (
                  "identity", "outcome", "reason", "end_user_email")}, "err": err[-200:]})
        # what the gateway's interceptor put on the call (the runtime holds neither key)
        shown = (gateway.shown_to_coa(sent) or [{}])[-1]
        caller = shown.get(d.CALLER_KEY) or {}
        check("the caller reference says the turn came through the API (display only)",
              caller.get("entry") == "api"
              and caller.get("userSub") == users["alice@example.com"]["sub"], caller)
        token = shown.get(d.TOKEN_KEY) or ""
        claims = d.unverified(token)[1] if token.count(".") == 2 else {}
        check("the token COA was shown is the console client's own, for the delegated "
              "audience alone, 15 minutes: nothing COA verifies changed",
              claims.get("azp") == d.CLIENT and claims.get("aud") == d.AUDIENCE
              and 0 < claims.get("exp", 0) - claims.get("iat", 0) <= 900,
              {k: claims.get(k) for k in ("azp", "aud")})
        sealed_after = ledger("SELECT refresh_token FROM api_credentials")
        check("the turn traded the CREDENTIAL's refresh token (it was replaced by the one "
              "Keycloak returned); the console sign-in's was not touched",
              bool(sealed_after) and sealed_after[0][0] != sealed_before,
              None)
        check("a second command uses the kept credential without pairing",
              helper.run("agents")[0] == 0 and len(alice.list_credentials()) == 1, None)
        # right after a confirmation: its password does not
        # confirm the next request
        skipped, program, _ = not_entered(alice, "alice@example.com", "after a confirmation")
        check("the password entered for one confirmation does not confirm the next: the "
              "address without the two parameters is answered from that authentication and "
              "refused",
              (skipped.kind, skipped.code, skipped.form_shown, program)
              == ("refused", "api_access.password_not_entered", False, 202)
              and len(alice.list_credentials()) == 1, {**skipped.brief(), "program": program})
        # … and an authentication the console has no record of (as if made for another
        # application of the provider) is refused for being older than the request
        ledger("UPDATE users SET idp_auth_time = NULL WHERE email = ?", "alice@example.com")
        time.sleep(3)
        skipped, program, _ = not_entered(alice, "alice@example.com", "nothing recorded")
        check("with nothing recorded about the person's earlier authentications, one made "
              "before the request is still refused: by Keycloak's own clock it was older "
              "than the request when the token was issued",
              (skipped.kind, skipped.code, skipped.form_shown, program)
              == ("refused", "api_access.password_not_entered", False, 202),
              {**skipped.brief(), "program": program})

    if "attacks" in wanted:
        bob = sign_in("bob@example.com")
        opened = console().pairing_start("some program")
        wrong = [bob.pairing_show(f"BCDF-GHJ{letter}").status for letter in "BCDFGHJKLM"]
        limited = bob.pairing_show(str(opened["user_code"]))
        check("ten wrong codes from one account, then every lookup is 429 — the right code "
              "included; another account is not affected",
              wrong == [404] * 10 and limited.status == 429
              and limited.code == "auth.rate_limited"
              and sign_in("carol@example.com").pairing_show(str(opened["user_code"])).status == 200,
              {"wrong": wrong, "then": limited.status})
        # (bob's window is full for ten minutes: the rest of this group uses carol and alice)
        carol = sign_in("carol@example.com")
        attempts = [console().pairing_collect(guess).status for guess in (
            str(opened["user_code"]), "lpdc_" + "x" * 43)]
        check("the user code, or a made-up device code, collects nothing",
              attempts == [404, 404], attempts)
        a_second()
        result = carol.pairing_approve(str(opened["user_code"]), account("carol@example.com"),
                                       v["ISSUER"])
        first = console().pairing_collect(str(opened["device_code"]))
        replay = console().pairing_collect(str(opened["device_code"]))
        check("the credential is handed over once: the same device code again is 404",
              result.kind == "confirmed" and first.status == 200
              and (first.json() or {}).get("username") == "carol" and replay.status == 404,
              {"confirm": result.brief(), "first": first.status, "replay": replay.status})
        # somebody else confirms a code shown to a script that named its account
        helper = Helper("expects-alice")
        status, _out, err = helper.pair("--expect-user", "alice", "whoami",
                                        confirm=confirmed_by(carol, "carol@example.com"))
        check("carol confirms a code of a helper that expects alice: the helper refuses to "
              "work as carol, keeps nothing and gives the credential back",
              status == 1 and "confirmed by account carol" in err and helper.credential() is None
              and len(carol.list_credentials()) == 1,   # only the one from above
              {"status": status, "err": err[-200:], "carol holds": len(carol.list_credentials())})
        # another person's password at the provider's page
        alice = sign_in("alice@example.com")
        opened = console().pairing_start("some program")
        other = alice.pairing_approve(str(opened["user_code"]), account("dave@example.com"),
                                      v["ISSUER"])
        pending = console().pairing_collect(str(opened["device_code"]))
        check("alice confirms, but dave's password is entered at Keycloak: nothing is "
              "confirmed and nothing of dave's is kept",
              other.kind != "confirmed" and pending.status == 202
              and ledger("SELECT count(*) FROM api_credentials WHERE user_id IN "
                         "(SELECT id FROM users WHERE email = 'dave@example.com')")[0][0] == 0,
              {"outcome": other.brief(), "poll": pending.status})
        link = alice.call("GET", f"/api/auth/pairings/{opened['user_code']}/approve")
        check("a link cannot confirm: the confirmation starts with a POST of the console's "
              "own session only", link.status == 405
              and console().call("POST", f"/api/auth/pairings/{opened['user_code']}/approve",
                                 {"workspace_id": "default"}).status == 401,
              link.status)
        credential = str((first.json() or {}).get("access_token") or "")
        on_console = [
            console().agent.request("GET", origin + path, cookies=False, headers={
                "Accept": "application/json", "Authorization": f"Bearer {credential}"}).status
            for path in ("/api/agents", "/api/auth/api-credentials", "/api/users")]
        check("the credential is good on /v1 and nowhere else: the console's own API "
              "refuses it", v1_me(credential) == 200 and on_console == [401, 401, 401],
              on_console)

    if "ends" in wanted:
        alice = sign_in("alice@example.com")
        _helper, credential = paired("alice-signs-out", alice, "alice@example.com")
        before = v1_me(credential)
        alice.logout()
        check("signing out of the console: the same credential is a 401 at once",
              before == 200 and v1_me(credential) == 401, None)
        carol = sign_in("carol@example.com")
        _helper, credential = paired("carol-disabled-at-keycloak", carol, "carol@example.com")
        before = v1_me(credential)
        set_enabled("carol@example.com", False)
        deadline = time.time() + 30
        while v1_me(credential) != 401 and time.time() < deadline:
            time.sleep(1)
        after = v1_me(credential)
        set_enabled("carol@example.com", True)
        check("disabled at Keycloak (and its sessions ended there): Keycloak's notice ends "
              "the credential within seconds", before == 200 and after == 401,
              {"before": before, "after": after})
        other = sign_in("alice@example.org")
        _helper, credential = paired("disabled-in-console", other, "alice@example.org")
        before = v1_me(credential)
        admin().patch_user(user_id("alice@example.org"), {"status": "disabled"})
        after = v1_me(credential)
        admin().patch_user(user_id("alice@example.org"), {"status": "active"})
        check("disabled in the console: 401 at once, and re-enabling does not bring it back",
              before == 200 and after == 401 and v1_me(credential) == 401, None)

    if "lapse" in wanted:
        backend(OIDC_E2E_SESSION_TTL="60")       # console sessions of one minute
        # this group counts alice's sessions at Keycloak, so none may be left from before:
        # a console sign-in whose token ran out is forgotten, not revoked, and its session
        # there lives on — the `provider` group of an earlier run leaves one like that
        end_provider_sessions("alice@example.com")
        time.sleep(2)                            # Keycloak's notice has reached the console
        started = time.time()
        alice = sign_in("alice@example.com")
        helper, credential = paired("alice-outlives-the-console", alice, "alice@example.com")
        uid = user_id("alice@example.com")
        time.sleep(max(0, 66 - (time.time() - started)))
        sign_in("bob@example.com")               # any sign-in forgets what lapsed
        rows = ledger("SELECT count(*) FROM oidc_sessions WHERE user_id = ?", uid)[0][0]
        held = ledger("SELECT count(*) FROM pending_revocations WHERE held = 1")[0][0]
        check("the console sign-in ran out and was forgotten; its refresh token waits in the "
              "queue instead of being revoked, because the credential uses the same "
              "provider session",
              alice.call("GET", "/api/auth/status").json().get("authenticated") is False
              and rows == 0 and held >= 1 and provider_sessions("alice@example.com") >= 1,
              {"console sign-ins": rows, "held": held,
               "provider sessions": provider_sessions("alice@example.com")})
        mark = Mark()
        status, _out, err = helper.run("invoke", agents["launchpad"], "revenue by region")
        audit = (mark.new()["audit"] or [{}])[-1]
        check("the credential still works after the console session is gone, and COA still "
              "sees the person (Keycloak honours the credential's refresh token)",
              status == 0 and audit.get("identity") == "user" and audit.get("outcome") == "ok"
              and audit.get("end_user_email") == "alice@example.com",
              {"status": status, "audit": {k: audit.get(k) for k in ("identity", "outcome",
                                                                    "reason")}, "err": err[-200:]})
        status, _out, _err = helper.run("logout")
        owed = lambda: ledger("SELECT count(*) FROM pending_revocations")[0][0]  # noqa: E731
        deadline = time.time() + 20   # the revocations are sent after the answer, one by one
        while (provider_sessions("alice@example.com") or owed()) and time.time() < deadline:
            time.sleep(1)
        left = owed()
        check("giving the credential back releases what waited: Keycloak has no session of "
              "the person left and nothing is owed",
              status == 0 and v1_me(credential) == 401
              and provider_sessions("alice@example.com") == 0 and left == 0,
              {"provider sessions": provider_sessions("alice@example.com"), "owed": left})
        backend()

    if "limits" in wanted:
        backend(LAUNCHPAD_API_ACCESS_TTL_SECONDS="150", LAUNCHPAD_API_ACCESS_IDLE_SECONDS="60")
        alice = sign_in("alice@example.com")
        _helper, idle = paired("idle", alice, "alice@example.com")
        _helper, busy = paired("busy", alice, "alice@example.com")
        born = time.time()
        first = v1_me(idle)
        seen: list[tuple[int, int]] = []
        while time.time() - born < 170:
            time.sleep(20)
            seen.append((int(time.time() - born), v1_me(busy)))
        check("a credential nobody uses for the idle limit (60 s here) is over, although its "
              "lifetime is not", first == 200 and v1_me(idle) == 401, None)
        alive = [age for age, status in seen if status == 200]
        dead = [age for age, status in seen if status == 401]
        check("a credential in constant use ends at its lifetime (150 s here), not before",
              bool(alive) and bool(dead) and max(alive) < 150 <= min(dead) <= 175
              and all(status in (200, 401) for _age, status in seen), seen)
        check("both are gone from the list", alice.list_credentials() == [], None)
        backend()

    if "provider" in wanted:
        # Keycloak counts a client's maximum from the FIRST
        # sign-in of that client in the person's session there; a later confirmation does
        # not start it again. Scaled down: the realm's session maximum 420 s, the console
        # client's idle limit 60 s and — as the initializer sets it — its maximum the
        # realm's; the credential's own lifetime 150 s. (Were the client's maximum the
        # lifetime + one console session = 210 s, a credential confirmed at
        # 120 s would be refused by Keycloak at 210 s, 90 s old.)
        login_client = idp_init.find_login_client(keycloak, config, idp_init.LAUNCHPAD_CLIENT_ID)

        def lifetimes(realm_max: int, idle: int, client_max: int) -> None:
            keycloak.request("PUT", f"/{idp_init.REALM}", {"ssoSessionMaxLifespan": realm_max})
            attributes = {**(login_client.get("attributes") or {}),
                          "client.session.idle.timeout": str(idle),
                          "client.session.max.lifespan": str(client_max)}
            keycloak.request("PUT", f"/{idp_init.REALM}/clients/{login_client['id']}",
                             {**login_client, "attributes": attributes})

        backend(LAUNCHPAD_API_ACCESS_TTL_SECONDS="150")
        # nothing of alice's from the groups before: a sign-in whose session at Keycloak is
        # older than the maximum set below would be answered "Session not active", which is
        # a statement about the person
        sign_in("alice@example.com").logout()
        earlier = sign_in("alice@example.com")   # a token issued under the product's limits
        # … and again in the same browser: a second console sign-in of the SAME session at
        # Keycloak (it answers from its session), also issued under the product's limits
        again = earlier.sso_sign_in(account("alice@example.com"), v["ISSUER"])
        assert again.kind == "console", again.brief()
        lifetimes(420, 60, 420)
        try:
            alice = sign_in("alice@example.com")     # second 0 of her session at Keycloak
            started = time.time()
            uid = user_id("alice@example.com")
            kept = lambda: ledger(  # noqa: E731 — the console sign-ins that still hold a token
                "SELECT count(*) FROM oidc_sessions WHERE user_id = ? AND refresh_token "
                "IS NOT NULL", uid)[0][0]
            before = kept()
            time.sleep(max(0, 120 - (time.time() - started)))
            # three console sign-ins, none traded for two minutes. Keycloak says "Token is
            # not active" for the one made under the short limits (past its own expiry);
            # "Client session not active" for one from before them (its expiry is hours
            # ahead; the client's part of the session is past the idle limit) — and then
            # drops the client's part of that session, so the other sign-in of the same
            # session gets "Session doesn't have required client". All three are about one
            # token only: the person's session at Keycloak is alive.
            turned_away = alice.call("POST", f"/api/agents/{agents['launchpad']}/invoke",
                                     {"prompt": "revenue by region"}, timeout=120)
            after = kept()
            _helper, late = paired("confirmed-late", alice, "alice@example.com")
            born = time.time()
            check("three console sign-ins whose tokens ran out at Keycloak (unused past the "
                  "client's idle limit; two of one session issued before the limit was "
                  "shortened, one after — Keycloak has three wordings for them): the turn is "
                  "refused with 'sign in again', all three tokens are forgotten — and nothing "
                  "else ends: the "
                  "console sessions stay, and a credential can still be confirmed and used",
                  (turned_away.status, turned_away.code) == (401, "auth.sign_in_again")
                  and (before, after) == (3, 0)
                  and alice.call("GET", "/api/auth/status").json().get("authenticated") is True
                  and earlier.call("GET", "/api/auth/status").json().get("authenticated") is True
                  and v1_me(late) == 200
                  and ledger("SELECT session_epoch FROM users WHERE id = ?", uid)[0][0]
                  == ledger("SELECT session_epoch FROM api_credentials")[0][0],
                  {"turn": [turned_away.status, turned_away.code],
                   "sign-ins holding a token": [before, after]})
            seen: list[tuple[int, int, str | None]] = []
            while time.time() - born < 172:
                mark = Mark()
                answer = console().v1("POST", f"/v1/agents/{agents['launchpad']}/invoke", late,
                                      {"prompt": "revenue by region"}, timeout=120)
                audit = (mark.new()["audit"] or [{}])[-1]
                seen.append((int(time.time() - born), answer.status,
                             audit.get("identity") if answer.status == 200 else answer.code))
                time.sleep(20)
            alive = [age for age, status, _who in seen if status == 200]
            ended = [(age, why) for age, status, why in seen if status != 200]
            check("a credential confirmed 120 s into the person's session at Keycloak keeps "
                  "working — COA seeing the person on every turn — for its whole lifetime "
                  "(150 s here), and ends by the console's rule, not Keycloak's",
                  bool(alive) and max(alive) >= 120
                  and all(who == "user" for _age, status, who in seen if status == 200)
                  and bool(ended) and min(age for age, _why in ended) >= 150
                  and {why for _age, why in ended} == {"auth.invalid_token"}, seen)
        finally:
            lifetimes(idp_init.SSO_SESSION_MAX_S, idp_init.LOGIN_SESSION_S,
                      idp_init.LAUNCHPAD_SESSION_MAX_S)
            backend()

    if "roles" in wanted:
        # Console administrators by Keycloak's group (users-and-ownership.md §9.8). The
        # confirmation of a credential is an authentication like a sign-in, and what its
        # ID token says about the group is applied the same way. (This harness has no
        # directory function: a token that lists no group is not contradicted by anything.)
        group_id = idp_init.find_group(keycloak, idp_init.CONSOLE_ADMIN_GROUP)
        assert group_id, "the realm has no administrators' group: run env.sh down / up"
        person = idp_init.find_user(keycloak, config, "bob@example.com")
        membership = f"/{idp_init.REALM}/users/{person['id']}/groups/{group_id}"
        role = lambda: tuple(ledger(  # noqa: E731
            "SELECT role, role_source FROM users WHERE email = ?", "bob@example.com")[0])
        sign_in("bob@example.com")               # approved: a member
        keycloak.request("PUT", membership)
        try:
            bob = sign_in("bob@example.com")
            at_sign_in = role()
            _helper, credential = paired("bob-administers", bob, "bob@example.com")
            check("an administrator by Keycloak's group confirms a credential: the "
                  "confirmation's ID token lists the group as a sign-in's does, the account "
                  "stays an administrator and the credential works",
                  at_sign_in == ("admin", "idp_group") and role() == at_sign_in
                  and v1_me(credential) == 200, {"at sign-in": at_sign_in, "after": role()})
            # Taken out of the group; nobody signs in or confirms anything, the program
            # just goes on. Its next turn trades the credential's refresh token, and
            # Keycloak's answer restates the person's groups.
            keycloak.request("DELETE", membership)
            still = v1_me(credential)            # no trade: nothing has told the console yet
            turn = console().v1("POST", f"/v1/agents/{agents['launchpad']}/invoke", credential,
                                {"prompt": "revenue by region"}, timeout=120)
            check("taken out of the group, the credential's next turn — which trades its "
                  "refresh token — hears it from Keycloak's answer: the turn is refused, the "
                  "account is a member again, its console session is over and the "
                  "credential is a 401",
                  still == 200 and turn.status == 401 and role() == ("member", None)
                  and bob.call("GET", "/api/auth/status").json().get("authenticated") is False
                  and v1_me(credential) == 401,
                  {"before the turn": still, "turn": [turn.status, turn.code], "role": role()})
            # … and the same at a confirmation, with the console session still open
            keycloak.request("PUT", membership)
            bob = sign_in("bob@example.com")
            back = role()
            keycloak.request("DELETE", membership)
            opened = console().pairing_start("after the group")
            a_second()
            late = bob.pairing_approve(str(opened["user_code"]), account("bob@example.com"),
                                       v["ISSUER"])
            pending = console().pairing_collect(str(opened["device_code"]))
            check("taken out of the group, the same person confirms another one with the "
                  "console session still open: nothing is issued, the account is a member "
                  "again and the session is over",
                  back == ("admin", "idp_group")
                  and late.kind == "refused" and late.code == "api_access.session_changed"
                  and pending.status == 202 and role() == ("member", None)
                  and bob.call("GET", "/api/auth/status").json().get("authenticated") is False,
                  {"outcome": late.brief(), "poll": pending.status, "role": role()})
        finally:
            keycloak.request("DELETE", membership)

    if "browser" in wanted:
        from playwright.sync_api import sync_playwright

        import run as walk_helpers   # the browser helpers of the sign-in walk

        sign_in("alice@example.com")             # approved, and nothing left from before
        opened = console().pairing_start("browser walk", "walk-host")
        code = str(opened["user_code"])
        with sync_playwright() as playwright:
            with walk_helpers.browser_context(playwright) as context:
                page = context.new_page()
                # the address the program opens, in a browser that is not signed in
                page.goto(str(opened["verification_uri_complete"]))
                page.get_by_test_id("auth-sso-button").click()
                page.wait_for_load_state("networkidle")
                walk_helpers.keycloak_login(page, "alice@example.com")
                details = page.get_by_test_id("v2-api-pair-details")
                details.wait_for()
                text = details.inner_text()
                check("browser: the address the program opens leads, through the sign-in, to "
                      "the confirmation of that code — shown, not confirmed",
                      "view=pair" in page.url and page.get_by_test_id("v2-api-pair-usercode")
                      .inner_text() == code and console().pairing_collect(
                          str(opened["device_code"])).status == 202, page.url.split("?")[-1])
                check("browser: the page says which program and machine (as the program "
                      "reports them) and when it asked, shows no source address, and warns "
                      "in plain words",
                      all(part in text for part in ("browser walk", "walk-host", "程序（它自报的名称）",
                                                    "发起时间", "只确认你自己发起的请求",
                                                    "别人发给你的", "最长 7 天"))
                      and "请求来自" not in text, text[:400])
                page.screenshot(path=str(out_dir / "confirm-page.png"), full_page=True)
                confirm = page.get_by_test_id("v2-api-pair-confirm")
                disabled_first = confirm.is_disabled()
                page.get_by_test_id("v2-api-pair-tick").check()
                confirm.click()
                page.wait_for_selector("#password")
                asked = walk_helpers.at_keycloak(page)
                page.wait_for_timeout(1100)   # (a person: not in the second of the sign-in)
                walk_helpers.keycloak_login(page, "alice@example.com")
                done = page.get_by_test_id("v2-api-pair-confirmed")
                done.wait_for()
                check("browser: the button works only after the tick; Keycloak then asks for "
                      "the password although the person signed in a moment ago; back in the "
                      "console the page says the program is connected",
                      disabled_first and asked and "confirmed=1" in page.url
                      and "已连接" in page.inner_text("body"), page.url.split("?")[-1])
                collected = console().pairing_collect(str(opened["device_code"]))
                credential = str((collected.json() or {}).get("access_token") or "")
                check("browser: the program is handed the person's credential",
                      collected.status == 200 and (collected.json() or {}).get("username") == "alice"
                      and v1_me(credential) == 200, collected.status)

                page.get_by_test_id("v2-api-pair-to-list").click()
                table = page.get_by_test_id("v2-api-access-table")
                table.wait_for()
                table.get_by_text("browser walk").first.wait_for()  # (the page's CSP: no eval)
                listed = table.inner_text()
                note = page.get_by_test_id("v2-api-access-signout-note").inner_text()
                check("browser: the list shows the credential with its machine and when it "
                      "was last used — not the credential, no source address — and says "
                      "outright that signing out of the console revokes them all",
                      all(part in listed for part in ("browser walk", "walk-host", "程序配对",
                                                      "机器（程序自报）"))
                      and "请求来自" not in listed and "退出登录" in note and "全部访问凭证" in note
                      and credential not in page.content(), listed[:300])
                page.screenshot(path=str(out_dir / "list-page.png"), full_page=True)

                # a credential asked for on the page: the password again, shown once
                page.get_by_test_id("v2-api-access-new").click()
                page.get_by_test_id("v2-api-access-create-name").fill("browser notebook")
                page.get_by_test_id("v2-api-access-create-submit").click()
                page.wait_for_selector("#password")
                page.wait_for_timeout(1100)
                walk_helpers.keycloak_login(page, "alice@example.com")
                shown = page.get_by_test_id("v2-api-issued-token")
                shown.wait_for()
                issued = shown.inner_text().strip()
                storage = page.evaluate(
                    "() => JSON.stringify([Object.entries(localStorage),"
                    " Object.entries(sessionStorage)])")
                check("browser: a credential asked for on the page is shown after the password "
                      "page, works, and is in neither the address nor the browser's storage",
                      issued.startswith("lpat_") and v1_me(issued) == 200
                      and "lpat_" not in page.url and "lpat_" not in storage
                      and "只显示这一次" in page.inner_text("body"), page.url.split("?")[-1])
                page.reload()
                page.get_by_test_id("v2-api-issued-nothing").wait_for()
                check("browser: it is shown once — reloading the page shows nothing to collect",
                      issued not in page.content(), None)

                page.goto(f"{origin}/v2/api-access")
                page.get_by_test_id("v2-api-access-revoke-all").click()
                page.get_by_test_id("v2-confirm-ok").click()
                page.get_by_text("你还没有访问凭证").first.wait_for()
                check("browser: one click revokes all of one's own; both credentials are 401 "
                      "at once and the console session stays",
                      (v1_me(credential), v1_me(issued)) == (401, 401)
                      and walk_helpers.status_of(page).get("authenticated") is True, None)
                cookies = {c["name"]: c for c in context.cookies()}
                check("browser: no cookie holds a credential, and the confirmation's cookies "
                      "are gone or HttpOnly",
                      not any(str(c["value"]).startswith(("lpat_", "lpdc_")) and not c["httpOnly"]
                              for c in cookies.values())
                      and "launchpad_api_confirm" not in cookies, sorted(cookies))

    failed = [r for r in d.RESULTS if not r["ok"]]
    print(f"\n{len(d.RESULTS) - len(failed)} of {len(d.RESULTS)} checks passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
