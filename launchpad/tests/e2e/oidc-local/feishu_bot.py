#!/usr/bin/env python3
"""A bot in Feishu answers with a Launchpad Agent AS THE PERSON WHO ASKED, end to end on one
machine (`launchpad/docs/cn/interfaces/channels.md`).

    a person in "Feishu"                 channels/feishu/tests/fake_feishu.py: the long
        │  im.message.receive_v1         connection and the message API, as the platform's
        ▼                                own SDK expects them (loopback)
    the channel process                  `python -m feishu_channel`, the REAL lark-oapi
        │  /v1 on the back end's         client; holds the channel key and one access
        ▼  loopback port                 credential per BOUND sender
    backend ─▶ runtime ─▶ gateway ─▶ COA  this checkout's backend, the real Keycloak, and
              (sealed)   (interceptor)   what `delegation.py` stands behind them

The person's side of a binding is the console's own: the binding page's API, Keycloak's
password page (the password is asked again), then the number the console shows. The
public entrance is the product's own nginx site, so what it refuses is refused here too.

    ./env.sh up
    ../../../backend/.venv/bin/python feishu_bot.py
    ./env.sh down

Needs the channel process's environment: `(cd launchpad/channels/feishu && uv sync --frozen)`,
or `FEISHU_CHANNEL_PYTHON=<an interpreter with its dependencies>`.
Results: `<state>/feishu-bot/results.json`. Nothing here reaches Feishu or AWS; every
account, id and secret is made up for the run.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import api_access as base  # noqa: E402 — COA's interpreter path
import delegation as d  # noqa: E402 — the loopback runtime, gateway and COA's real service

check = d.check
CHANNEL = d.REPO / "launchpad" / "channels" / "feishu"
COMMAND = d.REPO / "launchpad" / "backend" / "scripts" / "feishu_channel.py"
TENANT, APP, OTHER_APP = "tenante2e0001", "cli_e2e0a1b2c3d4", "cli_e2effffffff"
KEY_HEADER, SENDER_HEADER = "X-Launchpad-Channel", "X-Launchpad-Channel-Subject"
BOT = "数据助手"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def subject(open_id: str, app: str = APP) -> str:
    return f"{app}:{TENANT}:{open_id}"


def main() -> int:
    v = d.env_vars()
    state = Path(v["STATE"])
    out_dir = state / "feishu-bot"
    out_dir.mkdir(exist_ok=True)
    os.environ.update({
        "LAUNCHPAD_ENV_NAME": d.ENV, "LAUNCHPAD_DATABASE_URL": f"sqlite:///{out_dir}/driver.db",
        "LAUNCHPAD_COA_GATEWAY_TARGET": d.TARGET, "AWS_ACCESS_KEY_ID": d.HUB_KEY,
        "AWS_SECRET_ACCESS_KEY": "e2e-none", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_DEFAULT_REGION": d.REGION, "NO_PROXY": "*", "no_proxy": "*"})
    d.publish_model()
    os.environ["PYTHONPATH"] = base.coa_python_path()
    try:
        coa = d.CoaService(v, state, out_dir)
    finally:
        os.environ.pop("PYTHONPATH", None)
    started: list[subprocess.Popen] = []
    try:
        return walk(v, state, out_dir, coa, started)
    finally:
        for process in started:
            process.terminate()
        coa.stop()
        (out_dir / "results.json").write_text(json.dumps(d.RESULTS, indent=2, ensure_ascii=False))


def walk(v: dict[str, str], state: Path, out_dir: Path, coa: Any,  # noqa: PLR0915
         started: list[subprocess.Popen]) -> int:
    ca_file = str(state / "certs" / "ca.pem")
    secret = lambda name: (state / "secrets" / name).read_text().strip()  # noqa: E731
    users = json.loads((state / "users.json").read_text())
    _kms, _aws, gateway, runtime, deployed = d.behind_the_backend(coa)
    origin = v["LP_ORIGIN"]                        # the public entrance (nginx, TLS)
    # the back end's own loopback port (env.sh: 28800 + the shift): where the channel
    # process connects, past the entrance
    local = f"http://127.0.0.1:{28800 + int(os.environ.get('OIDC_E2E_PORT_SHIFT') or 0)}"

    subprocess.run([d.ENV_SH, "backend"], check=True, env=d.backend_environment(deployed),
                   capture_output=True)
    agents = d.seed(state / "launchpad.db", runtime, gateway)
    d.interceptor_command(state, deployed, "--apply")

    from lpcoa_acceptance import idp
    from lpcoa_acceptance.console import Console
    from lpcoa_acceptance.http import Agent, UrllibTransport

    def console() -> Console:
        return Console(Agent(UrllibTransport(ca_file)), origin, "default")

    def account(email: str) -> Any:
        return idp.Account(email, users[email]["password"])

    def admin() -> Console:
        session = console()
        assert session.login_local("local-admin", secret("launchpad-admin-password")).status == 200
        return session

    def sign_in(email: str) -> Console:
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

    tls = ssl.create_default_context(cafile=ca_file)

    def http(base_url: str, method: str, path: str, body: Any = None, *,
             credential: str | None = None, key: str | None = None,
             sender: str | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Accept": "application/json"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        if key:
            headers[KEY_HEADER] = key
        if sender:
            headers[SENDER_HEADER] = sender
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        request = urllib.request.Request(base_url + path, data=data, headers=headers,  # noqa: S310
                                         method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             urllib.request.HTTPSHandler(context=tls))
        try:
            with opener.open(request, timeout=120) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        try:
            document = json.loads(raw.decode()) if raw else {}
        except ValueError:
            document = {}
        return status, document if isinstance(document, dict) else {}

    def on_host(method: str, path: str, body: Any = None, **who: Any):
        """A request from the host itself, straight to the back end (as the channel process)."""
        return http(local, method, path, body, **who)

    def from_outside(method: str, path: str, body: Any = None, **who: Any):
        """The same request through the public entrance."""
        return http(origin, method, path, body, **who)

    class Mark:
        def __init__(self) -> None:
            self.before, self.sent = coa.state(), len(gateway.received)

        def audit(self) -> list[dict[str, Any]]:
            return coa.state()["audit"][len(self.before["audit"]):]

        def reached_gateway(self) -> int:
            return len(gateway.received) - self.sent

        def shown(self) -> dict[str, Any]:
            return (gateway.shown_to_coa(self.sent) or [{}])[-1]

    analyst = {"resource_roles": [{"role": "data-analyst", "resourceUID": d.NAMESPACE}]}
    coa.grants({f"email:{email}": analyst for email in users})

    # ── "Feishu", an operator's registration, the channel process ───────────────────
    python = os.environ.get("FEISHU_CHANNEL_PYTHON") or str(CHANNEL / ".venv" / "bin" / "python")
    if not Path(python).exists():
        raise SystemExit(f"{python} is missing: (cd {CHANNEL} && uv sync --frozen)")
    work = out_dir / "run"
    if work.exists():
        for leftover in sorted(work.rglob("*"), reverse=True):
            leftover.unlink() if leftover.is_file() else leftover.rmdir()
    for directory in (work, work / "credentials", work / "state"):
        directory.mkdir(exist_ok=True)
    app_secret = secrets.token_urlsafe(24)
    (work / "app-secret").write_text(app_secret)
    http_port, ws_port = free_port(), free_port()
    feishu = f"http://127.0.0.1:{http_port}"
    quiet = {"PATH": os.environ["PATH"], "NO_PROXY": "*", "no_proxy": "*"}
    platform_log = (work / "platform.log").open("w")
    started.append(subprocess.Popen(  # noqa: S603
        [python, str(CHANNEL / "tests" / "fake_feishu.py"), "--http-port", str(http_port),
         "--ws-port", str(ws_port), "--app-id", APP, "--app-secret-file", str(work / "app-secret"),
         "--retry", "4"], env=quiet, stdout=platform_log, stderr=subprocess.STDOUT))

    def platform(method: str, path: str, body: Any = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(feishu + path, data=data, method=method)  # noqa: S310
        with urllib.request.urlopen(request, timeout=40) as response:  # noqa: S310
            return json.loads(response.read().decode())

    for _ in range(50):
        try:
            platform("GET", "/_test/stats")
            break
        except OSError:
            time.sleep(0.2)

    backend_python = str(d.REPO / "launchpad" / "backend" / ".venv" / "bin" / "python")
    # the operator's command runs with the back end's own settings, as on a host (where
    # the wrapper reads the back end's environment file): the ledger, and the identity
    # provider — ending a channel hands its bindings' kept sign-ins to the revocation queue
    tool_env = {**quiet, "LAUNCHPAD_ENV_NAME": d.ENV, "AWS_EC2_METADATA_DISABLED": "true",
                "LAUNCHPAD_DATABASE_URL": f"sqlite:///{state}/launchpad.db",
                "LAUNCHPAD_SESSION_SECRET_FILE": str(state / "session_secret"),
                "LAUNCHPAD_OIDC_ISSUER": v["ISSUER"], "LAUNCHPAD_OIDC_CLIENT_ID": "launchpad-web",
                "LAUNCHPAD_OIDC_CLIENT_SECRET": secret("launchpad-web-client"),
                "LAUNCHPAD_OIDC_CA_BUNDLE": ca_file, "LAUNCHPAD_RUN_MODE": "prod",
                "LAUNCHPAD_PUBLIC_BASE_URL": origin, "LAUNCHPAD_AUTH_USERNAME": "local-admin",
                "LAUNCHPAD_AUTH_PASSWORD": secret("launchpad-admin-password")}

    def operator(*args: str) -> dict[str, Any]:
        """The operator's ledger command, its answer read from a pipe."""
        done = subprocess.run([backend_python, str(COMMAND), *args], env=tool_env,  # noqa: S603
                              capture_output=True, text=True, check=False,
                              cwd=d.REPO / "launchpad" / "backend")
        assert done.stdout.strip(), done.stderr[-600:]
        return json.loads(done.stdout.strip().splitlines()[-1])

    registered = operator("register", "--agent", agents["launchpad"], "--name", BOT,
                          "--app-id", APP, "--emit-key")
    channel_key = registered.pop("key")
    (work / "credentials" / "channel-key").write_text(channel_key)
    (work / "credentials" / "app-secret").write_text(app_secret)
    # a second channel of the same environment: another bot, another Agent
    other = operator("register", "--agent", agents["zip"], "--name", "排班助手", "--app-id",
                     OTHER_APP, "--tenant-key", TENANT, "--emit-key")
    other_key = other.pop("key")

    def start_process(tenant: str) -> subprocess.Popen:
        log = (work / "process.log").open("a")
        process = subprocess.Popen(  # noqa: S603
            [python, "-m", "feishu_channel"], cwd=CHANNEL,
            env={**quiet, "FEISHU_APP_ID": APP, "FEISHU_TENANT_KEY": tenant,
                 "FEISHU_DOMAIN": feishu, "LAUNCHPAD_URL": local,
                 "LAUNCHPAD_AGENT_ID": agents["launchpad"],
                 "CREDENTIALS_DIRECTORY": str(work / "credentials"),
                 "STATE_DIRECTORY": str(work / "state")},
            stdout=log, stderr=subprocess.STDOUT)
        started.append(process)
        return process

    def connected(count: int = 1) -> bool:
        for _ in range(100):
            if platform("GET", "/_test/stats")["connections"] == count:
                return True
            time.sleep(0.2)
        return False

    def outbox() -> list[dict[str, Any]]:
        return platform("GET", "/_test/outbox")["messages"]

    acks: list[dict[str, Any]] = []

    def say(open_id: str, text: str, **more: Any) -> dict[str, Any]:
        sent = platform("POST", "/_test/send", {"open_id": open_id, "text": text,
                                                "tenant_key": TENANT, **more})
        acks.append({**sent, "said": text[:12]})
        return sent

    def answer_to(message_id: str, wait: float = 150) -> str | None:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            found = [m for m in outbox() if m["reply_to"] == message_id]
            if found:
                return str(found[0]["text"])
            time.sleep(0.3)
        return None

    def ask(open_id: str, text: str, **more: Any) -> str:
        return answer_to(say(open_id, text, **more)["message_id"]) or ""

    def stored(open_id: str) -> str | None:
        """What the channel process holds for a sender — read the way somebody with its
        store AND its channel key could read it."""
        cipher_key = base64.urlsafe_b64encode(
            hashlib.sha256(b"feishu-channel-store|" + channel_key.encode()).digest())
        from cryptography.fernet import Fernet
        with sqlite3.connect(work / "state" / "store.db", timeout=30) as db:
            row = db.execute("SELECT sealed FROM bindings WHERE subject = ?",
                             (subject(open_id),)).fetchone()
        return Fernet(cipher_key).decrypt(row[0].encode()).decode() if row else None

    def code_in(text: str) -> str:
        found = re.search(r"绑定码 ([A-Z]{5}-[A-Z]{5})", text)
        return found.group(1) if found else ""

    def a_second() -> None:
        time.sleep(1.1)   # a confirmation must be strictly later than the last authentication

    def confirm(session: Console, code: str, email: str) -> Any:
        """The person confirms a binding request on its own page and enters the password."""
        a_second()
        asked = session.call("POST", f"/api/auth/channel-bindings/{code}/approve")
        return session._reauthenticate(asked, account(email), v["ISSUER"])

    def number(session: Console, code: str) -> str:
        return str(session.call("GET", f"/api/auth/channel-bindings/{code}/number").json()
                   .get("number") or "")

    def bind(open_id: str, session: Console, email: str, *, full_width: bool = False) -> str:
        """The whole binding of one sender; returns the bot's last sentence. `full_width`:
        the number is typed as an input method in full-width mode types it."""
        said = ask(open_id, "绑定")
        outcome = confirm(session, code_in(said), email)
        assert outcome.kind == "confirmed", outcome.brief()
        digits = number(session, code_in(said))
        if full_width:
            digits = digits.translate({ord("0") + n: 0xFF10 + n for n in range(10)})
        return ask(open_id, digits)

    ALICE, ALICE2, BOB, MALLORY, CAROL = ("ou_alice0a1b2c", "ou_alice2z9y8x", "ou_bob0d4e5f6",
                                          "ou_mallory9z8y", "ou_carol7x6w5v")
    question = "revenue by region"
    invoke = f"/v1/agents/{agents['launchpad']}/invoke"
    alice = sign_in("alice@example.com")
    bob = sign_in("bob@example.com")
    alice_sub, bob_sub = users["alice@example.com"]["sub"], users["bob@example.com"]["sub"]
    alice_id = ledger("SELECT id FROM users WHERE email = 'alice@example.com'")[0][0]

    # ── 1. a channel without an organization answers nobody ──────────────────────────
    process = start_process("")
    assert connected(), (work / "process.log").read_text()[-600:]
    mark = Mark()
    silent = say(ALICE, question)
    time.sleep(2)
    check("a channel whose organization nobody registered: the process takes the event "
          "(inside the three seconds), answers nothing, asks Launchpad nothing — and its log "
          "names the organization the message came from, for the operator to register",
          silent["acked"] and [m for m in outbox() if m["reply_to"] == silent["message_id"]] == []
          and mark.reached_gateway() == 0
          and ledger("SELECT count(*) FROM api_pairings")[0][0] == 0
          and TENANT in (work / "process.log").read_text(), None)
    set_ = operator("set-tenant", "--channel", registered["channel_id"], "--tenant-key", TENANT)
    process.terminate()
    process.wait(10)
    started.remove(process)
    assert connected(0)          # the platform has seen the connection go
    start_process(TENANT)
    wrong = platform("POST", "/callback/ws/endpoint", {"AppID": APP, "AppSecret": "not-it"})
    check("the operator sets the organization (once) and restarts the process: the official "
          "SDK's client opens the long connection itself; the platform refuses another secret",
          set_.get("tenant_key") == TENANT and connected() and wrong.get("code") != 0
          and operator("set-tenant", "--channel", registered["channel_id"], "--tenant-key",
                       "another").get("error") == "channel.tenant_set", set_)

    # ── 2. nobody bound: no data, no call ────────────────────────────────────────────
    mark = Mark()
    said = ask(ALICE, question)
    alice_code = code_in(said)
    check("a sender nobody bound asks a data question: the bot answers with the console's "
          "BINDING page, a ten-letter binding code and the end of the sender's own id — and "
          "nothing reached the Agent, the gateway or COA",
          bool(alice_code) and f"{origin}/v2/api-access?view=bind" in said
          and "…" + ALICE[-6:] in said and "view=pair" not in said
          and mark.reached_gateway() == 0 and mark.audit() == []
          and ledger("SELECT count(*) FROM chat_sessions WHERE source = 'feishu'")[0][0] == 0,
          {"said": said[:90], "gateway": mark.reached_gateway()})
    check("the question of an unbound sender is kept nowhere: not in the ledger's request, "
          "not in the channel's store",
          question not in json.dumps(ledger("SELECT * FROM api_pairings"), default=str)
          and question.encode() not in (work / "state" / "store.db").read_bytes(), None)
    row = ledger("SELECT p.origin, p.status, length(p.user_code), c.subject FROM api_pairings p "
                 "JOIN channel_pairings c ON c.pairing_id = p.id")
    check("the request is a pairing row with origin `channel` and a ten-letter code, opened "
          "for THAT sender of this application and organization; no credential exists yet",
          row == [("channel", "pending", 10, subject(ALICE))]
          and ledger("SELECT count(*) FROM api_credentials")[0][0] == 0, row)

    # ── 3. the channel key: what it does alone, and from where ───────────────────────
    alone = [on_host("POST", invoke, {"prompt": question}, key=channel_key)[0],
             on_host("POST", invoke, {"prompt": question}, key=channel_key,
                     sender=subject(ALICE))[0],
             on_host("POST", invoke, {"prompt": question}, credential=channel_key)[0],
             on_host("GET", "/v1/agents", key=channel_key)[0],
             on_host("GET", "/v1/me", key=channel_key, sender=subject(ALICE))[0]]
    check("the channel key alone invokes nothing and names nobody: with or without a sender "
          "beside it, or sent as a bearer credential, every /v1 call is 401",
          alone == [401] * 5 and mark.reached_gateway() == 0, alone)
    opened = {"sender": subject(CAROL)}
    without = on_host("POST", "/v1/channel/bindings", opened)[0]
    made_up = on_host("POST", "/v1/channel/bindings", opened,
                      key="lpch_" + secrets.token_urlsafe(32))[0]
    stranger = on_host("POST", "/v1/channel/bindings", {"sender": f"{APP}:another:{CAROL}"},
                       key=channel_key)[0]
    other_app = on_host("POST", "/v1/channel/bindings", {"sender": subject(CAROL, OTHER_APP)},
                        key=channel_key)[0]
    check("a binding request is opened with the channel's key only (401 without, 401 for a "
          "made-up one), and only for a sender of the channel's own application and "
          "organization (422 for another organization's, 422 for another application's)",
          (without, made_up, stranger, other_app) == (401, 401, 422, 422),
          (without, made_up, stranger, other_app))
    outside = [from_outside("POST", "/v1/channel/bindings", opened, key=channel_key)[0],
               from_outside("POST", "/v1/channel/bindings/token", {"device_code": "lpdc_x"},
                            key=channel_key, sender=subject(CAROL))[0]]
    check("through the public entrance the channel's routes do not exist: 404 with the real "
          "key, and no request was opened",
          outside == [404, 404] and ledger(
              "SELECT count(*) FROM channel_pairings WHERE subject = ?", subject(CAROL))[0][0] == 0,
          outside)

    # ── 4. a binding is not a program's pairing ──────────────────────────────────────
    posing = [from_outside("POST", "/v1/auth/pairings", {"client_name": name})[0]
              for name in (BOT, f"{BOT} v2", "飞书机器人", "Feishu Bot", "排班助手")]
    posing.append(from_outside("POST", "/v1/auth/pairings",
                               {"client_name": "lpapi", "client_host": "飞书 …" + ALICE[-6:]})[0])
    _s, program = from_outside("POST", "/v1/auth/pairings", {"client_name": "a script"})
    check("a program may not be called like a channel or its bot: 422 for the channels' names, "
          "for 飞书 / Feishu / 机器人 in the name or the machine it reports; another name pairs "
          "as before", posing == [422] * 6 and len(program.get("user_code", "")) == 9, posing)
    # names that the first form of the rule let through
    disguised = [(lambda status, said: (status, said.get("code")))(
        *from_outside("POST", "/v1/auth/pairings", {"client_name": name}))
        for name in ("飞\u1160书机器人", "F\u0435ishu", "机器入", "数据Bot", "Fe1shu")]
    check("the same in disguise is refused as well: an invisible Hangul 'letter' inside the "
          "word and a Cyrillic look-alike (letters that are neither ASCII nor Chinese), a "
          "variant character, 'Bot', a digit for a letter",
          disguised == [(422, "pairing.name_characters")] * 2
          + [(422, "pairing.name_reserved")] * 3, disguised)
    crossed = [alice.call("GET", f"/api/auth/pairings/{alice_code}").status,
               alice.call("POST", f"/api/auth/pairings/{alice_code}/approve",
                          {"workspace_id": "default"}).status,
               alice.call("GET", f"/api/auth/channel-bindings/{program['user_code']}").status,
               alice.call("POST", f"/api/auth/channel-bindings/{program['user_code']}/approve"
                          ).status]
    check("neither page finds the other kind's request: the program's page does not know a "
          "binding code, the binding page does not know a program's code (404 each, for "
          "looking and for confirming)", crossed == [404] * 4, crossed)

    # ── 5. a confirmation is not enough: the sender, the number ──────────────────────
    _s, probe = on_host("POST", "/v1/channel/bindings", {"sender": subject(MALLORY)},
                        key=channel_key)
    shown = alice.call("GET", f"/api/auth/channel-bindings/{probe['code']}").json()
    check("the binding page is told what the console KNOWS — the registered channel, its "
          "Agent, its environment, the end of the sender's id — and offers nothing to choose",
          shown.get("channel") == {"kind": "feishu", "name": BOT}
          and (shown.get("agent") or {}).get("id") == agents["launchpad"]
          and (shown.get("workspace") or {}).get("id") == "default"
          and shown.get("sender") == "…" + MALLORY[-6:] and "client_name" not in shown, shown)
    token_path = "/v1/channel/bindings/token"
    device = {"device_code": probe["device_code"]}
    # the forwarded-code case: Mallory opened a request for HER Feishu id and got Alice to
    # confirm it in the console, password and all
    before = on_host("POST", token_path, {**device, "number": "123456"}, key=channel_key,
                     sender=subject(MALLORY))
    assert confirm(alice, probe["code"], "alice@example.com").kind == "confirmed"
    early = [on_host("POST", token_path, {**device, "number": digits}, key=channel_key,
                     sender=subject(MALLORY)) for digits in ("123456", "000000")]
    misses = ledger("SELECT echo, echo_misses FROM channel_pairings WHERE subject = ?",
                    subject(MALLORY))
    check("CONFIRMED, but no number was shown yet: nothing handed in is \"the number\" — the "
          "answer is `awaiting_number`, no credential, and none of it counted as a wrong one",
          before[0] == 202 and before[1].get("status") == "pending"
          and [e[0] for e in early] == [202, 202]
          and all(e[1].get("status") == "awaiting_number" for e in early)
          and misses == [(None, 0)]
          and ledger("SELECT count(*) FROM api_credentials")[0][0] == 0, {"early": early})
    echo_route = f"/api/auth/channel-bindings/{probe['code']}/number"
    seen_by_bob = bob.call("GET", echo_route).status
    seen_by_nobody = console().call("GET", echo_route).status
    answer = alice.call("GET", echo_route)
    digits = str(answer.json().get("number") or "")
    check("the number is shown to the account that confirmed, after the password, and to "
          "nobody else (another account 404, no session 401); the answer may not be stored "
          "by anything in between",
          seen_by_bob == 404 and seen_by_nobody == 401 and re.fullmatch(r"\d{6}", digits)
          and answer.header("Cache-Control") == "no-store"
          and number(alice, probe["code"]) == digits,
          {"bob": seen_by_bob, "nobody": seen_by_nobody,
           "cache": answer.header("Cache-Control")})
    malformed = [on_host("POST", token_path, {**device, "number": odd}, key=channel_key,
                         sender=subject(MALLORY))
                 for odd in ("４８２９１３", "٤٨٢٩١٣", "12345", " 123456")]
    left = alice.call("GET", echo_route).json().get("tries")
    check("what is not six ASCII digits — full-width, another script's, too short, a stray "
          "space — is the channel process's own mistake (422 `channel.number_malformed`, "
          "not a failure of the back end) and spends none of the five tries",
          all(m[0] == 422 and m[1].get("code") == "channel.number_malformed" for m in malformed)
          and left == 5, {"answers": [m[0] for m in malformed], "tries": left})
    elsewhere = [
        from_outside("POST", "/v1/auth/pairings/token", device)[0],                 # a program's route
        on_host("POST", token_path, {**device, "number": digits})[0],                # no key
        on_host("POST", token_path, {**device, "number": digits}, key=other_key,     # another
                sender=subject(MALLORY))[0],                                         # channel's key
        on_host("POST", token_path, {**device, "number": digits}, key=channel_key)[0],   # no sender
        on_host("POST", token_path, {**device, "number": digits}, key=channel_key,
                sender=subject(ALICE))[0],                                           # another sender
    ]
    check("the RIGHT number collects nothing on a program's route (404), without the "
          "channel's key (401), with another channel's key (404), without the sender or for "
          "another sender than the request was opened for (403)",
          elsewhere == [404, 401, 404, 403, 403]
          and ledger("SELECT count(*) FROM api_credentials")[0][0] == 0, elsewhere)
    # twenty-four wrong numbers at once, each on its own connection to the running back end
    wrong_number = f"{(int(digits) + 1) % 1000000:06d}"
    with concurrent.futures.ThreadPoolExecutor(24) as pool:
        statuses = list(pool.map(lambda _n: on_host(
            "POST", token_path, {**device, "number": wrong_number}, key=channel_key,
            sender=subject(MALLORY))[0], range(24)))
    after = on_host("POST", token_path, {**device, "number": digits}, key=channel_key,
                    sender=subject(MALLORY))[0]
    check("wrong numbers handed in together are counted one after another: of twenty-four at "
          "once exactly four are told to try again (403), one spends the request (410), the "
          "rest find nothing (404), none fails — and the right number afterwards finds "
          "nothing: Alice's confirmation gave Mallory's Feishu id nothing",
          sorted(statuses) == [403] * 4 + [404] * 19 + [410] and after == 404
          and ledger("SELECT count(*) FROM api_credentials")[0][0] == 0
          and ledger("SELECT count(*) FROM channel_binding_events")[0][0] == 0,
          {s: statuses.count(s) for s in sorted(set(statuses))})

    # ── 6. Alice binds her own Feishu id ─────────────────────────────────────────────
    outcome = confirm(alice, alice_code, "alice@example.com")
    check("Alice confirms her own request: Keycloak asks for the password again although "
          "she is signed in",
          outcome.brief() == {"kind": "confirmed", "code": "", "form_shown": True,
                              "prompt": "login", "max_age": "0"}, outcome.brief())
    mark = Mark()
    between = ask(ALICE, question)
    check("between the confirmation and the number a question still gets no answer: the bot "
          "repeats the same code and nothing is sent to the Agent",
          code_in(between) == alice_code and mark.reached_gateway() == 0, between[:60])
    alice_number = number(alice, alice_code)
    said_wrong = ask(ALICE, f"{(int(alice_number) + 7) % 1000000:06d}")
    said_mallory = ask(MALLORY, alice_number)
    check("a wrong number from Alice is counted and binds nothing; the RIGHT number typed by "
          "another Feishu sender binds nothing either (she is given a request of her own)",
          "数字不对" in said_wrong and bool(code_in(said_mallory))
          and code_in(said_mallory) != alice_code and stored(ALICE) is None
          and stored(MALLORY) is None, {"alice": said_wrong[:30], "mallory": said_mallory[:30]})
    said = ask(ALICE, alice_number)
    check("the right number from the sender the request was opened for: bound, and the bot "
          "says to WHICH account — the one sign that somebody else confirmed it",
          "绑定完成：账户 alice" in said and stored(ALICE) is not None, said[:60])
    held = ledger("SELECT c.origin, length(c.token_hash), c.workspace_id, b.subject, b.channel_id, "
                  "b.user_id FROM api_credentials c JOIN channel_bindings b "
                  "ON b.credential_id = c.id")
    listed = alice.list_credentials()
    record = operator("bindings", "--account", "alice")["events"]
    check("the ledger holds the credential's hash and its binding (channel, sender, account), "
          "for the channel's environment; the console's list names the bot and the end of the "
          "sender's id; the record has the binding with the WHOLE sender id; the channel's "
          "store holds no credential in the clear",
          held == [("channel", 64, "default", subject(ALICE), registered["channel_id"], alice_id)]
          and len(listed) == 1 and listed[0].get("channel") == {
              "kind": "feishu", "name": BOT, "agent_id": agents["launchpad"],
              "sender": "…" + ALICE[-6:]}
          and [(e["event"], e["sender"], e["username"]) for e in record] == [
              ("bound", subject(ALICE), "alice")]
          and b"lpat_" not in (work / "state" / "store.db").read_bytes(),
          {"held": held, "record": record})

    # ── 7. a turn as the person ──────────────────────────────────────────────────────
    mark = Mark()
    said = ask(ALICE, question)
    audit = (mark.audit() or [{}])[-1]
    check("Alice's question in Feishu reaches COA as ALICE: identity user, her subject and "
          "e-mail, the question answered, and the bot replies with the Agent's answer",
          bool(said) and "绑定" not in said and audit.get("identity") == "user"
          and audit.get("outcome") == "ok" and audit.get("end_user") == alice_sub
          and audit.get("end_user_email") == "alice@example.com",
          {"said": said[:60], "audit": {k: audit.get(k) for k in ("identity", "outcome", "reason",
                                                                  "end_user_email")}})
    shown_to_coa = mark.shown()
    caller = shown_to_coa.get(d.CALLER_KEY) or {}
    token = shown_to_coa.get(d.TOKEN_KEY) or ""
    claims = d.unverified(token)[1] if token.count(".") == 2 else {}
    check("the call went through the gateway's interceptor like any person's: the caller "
          "reference names the entrance `feishu` and Alice, and the token COA was shown is "
          "her own 15-minute token for the delegated audience",
          caller.get("entry") == "feishu" and caller.get("userSub") == alice_sub
          and claims.get("sub") == alice_sub and claims.get("aud") == d.AUDIENCE
          and 0 < claims.get("exp", 0) - claims.get("iat", 0) <= 900,
          {"caller": caller, "aud": claims.get("aud")})
    sessions = ledger("SELECT session_id, source, created_by, agent_id, turns FROM chat_sessions "
                      "WHERE source = 'feishu'")
    check("the conversation is ledgered as Alice's, on the channel's Agent, with source "
          "`feishu` — where the console lists her conversations",
          len(sessions) == 1 and sessions[0][1:4] == ("feishu", alice_id, agents["launchpad"]),
          sessions)
    ask(ALICE, "and by quarter")
    again = ledger("SELECT session_id, turns FROM chat_sessions WHERE source = 'feishu'")
    check("her next question continues the same Launchpad conversation",
          len(again) == 1 and again[0][0] == sessions[0][0] and again[0][1] == sessions[0][4] + 1,
          again)

    # ── 8. a second person; what the stored credentials are good for ─────────────────
    said = bind(BOB, bob, "bob@example.com", full_width=True)
    mark = Mark()
    ask(BOB, question)
    audit = (mark.audit() or [{}])[-1]
    check("Bob binds his own Feishu id — typing the number in full-width digits, as an "
          "input method does: the bot folds them — and his question reaches COA as BOB",
          "绑定完成：账户 bob" in said and audit.get("end_user") == bob_sub
          and audit.get("end_user_email") == "bob@example.com", {"said": said[:40]})
    alice_credential, bob_credential = stored(ALICE) or "", stored(BOB) or ""
    a_sender, b_sender = subject(ALICE), subject(BOB)
    mark = Mark()
    turn = {"prompt": question}
    misuse = {
        "without the channel key":
            on_host("POST", invoke, turn, credential=alice_credential, sender=a_sender)[0],
        "with ANOTHER channel's key":
            on_host("POST", invoke, turn, credential=alice_credential, key=other_key,
                    sender=a_sender)[0],
        "with the key, no sender":
            on_host("POST", invoke, turn, credential=alice_credential, key=channel_key)[0],
        "with the key, for Bob's Feishu id":
            on_host("POST", invoke, turn, credential=alice_credential, key=channel_key,
                    sender=b_sender)[0],
        "with the key and her id, on another Agent":
            on_host("POST", f"/v1/agents/{agents['zip']}/invoke", turn,
                    credential=alice_credential, key=channel_key, sender=a_sender)[0],
        "on the other channel's Agent with that channel's key":
            on_host("POST", f"/v1/agents/{agents['zip']}/invoke", turn,
                    credential=alice_credential, key=other_key, sender=a_sender)[0],
        "everything right, but through the public entrance":
            from_outside("POST", invoke, turn, credential=alice_credential, key=channel_key,
                         sender=a_sender)[0],
        "on the console's own API":
            console().call("GET", "/api/auth/api-credentials",
                           headers={"Authorization": f"Bearer {alice_credential}"}).status,
    }
    listed_agents = on_host("GET", "/v1/agents", credential=alice_credential, key=channel_key,
                            sender=a_sender)[1].get("agents") or []
    check("a bound sender's credential taken out of the channel is narrow: 401 without the "
          "channel's key or with another channel's, 403 without the sender or for another "
          "sender, 404 on any other Agent, 401 on the other channel's Agent with that "
          "channel's key, 401 through the public entrance (which drops the key), 401 on the "
          "console's API; it lists the channel's one Agent — and none of it reached the gateway",
          list(misuse.values()) == [401, 401, 403, 403, 404, 401, 401, 401]
          and [a["id"] for a in listed_agents] == [agents["launchpad"]]
          and mark.reached_gateway() == 0 and alice_credential != bob_credential, misuse)
    # an ordinary program's credential of the same person does not combine with the channel
    assert alice.pairing_approve(program["user_code"], account("alice@example.com"),
                                 v["ISSUER"]).kind == "confirmed"
    _s, issued = from_outside("POST", "/v1/auth/pairings/token",
                              {"device_code": program["device_code"]})
    script = issued.get("access_token") or ""
    check("an ordinary /v1 credential still works as before, and is refused when a channel "
          "key is sent with it (the two kinds do not mix)",
          from_outside("GET", "/v1/me", credential=script)[0] == 200
          and on_host("GET", "/v1/me", credential=script)[0] == 200
          and on_host("GET", "/v1/me", credential=script, key=channel_key,
                      sender=a_sender)[0] == 401, None)
    alice.revoke_credential(issued.get("credential_id") or "")
    mark = Mark()
    said = ask(CAROL, question)
    check("a sender who never bound has nothing in the channel's store, and there is no call "
          "the channel could make for her: she is asked to bind, nothing reaches the gateway",
          stored(CAROL) is None and bool(code_in(said)) and mark.reached_gateway() == 0,
          said[:40])
    # a channel credential whose binding row is gone (taken out behind the service's back)
    gone = bob.call("GET", "/api/auth/api-credentials").json()["credentials"][0]["id"]
    with sqlite3.connect(state / "launchpad.db", timeout=30) as db:
        db.execute("DELETE FROM channel_bindings WHERE credential_id = ?", (gone,))
    orphan = [on_host("GET", "/v1/me", credential=bob_credential, key=channel_key,
                      sender=b_sender)[0],
              on_host("GET", "/v1/me", credential=bob_credential)[0],
              from_outside("GET", "/v1/me", credential=bob_credential)[0],
              from_outside("POST", invoke, turn, credential=bob_credential)[0]]
    check("a channel credential whose binding row is gone is nothing: not a channel's (with "
          "the key), not a program's (without it, from the host or from outside)",
          orphan == [401] * 4, orphan)
    bob.revoke_all_credentials()
    ask(BOB, "解绑")

    # ── 9. one account, one sender ───────────────────────────────────────────────────
    before_notices = len([m for m in outbox() if m["api"] == "create"])
    said = bind(ALICE2, alice, "alice@example.com")       # Alice's account, a second Feishu id
    notices = [m for m in outbox() if m["api"] == "create"][before_notices:]
    first_now = on_host("GET", "/v1/me", credential=alice_credential, key=channel_key,
                        sender=a_sender)[0]
    record = operator("bindings", "--account", "alice")["events"]
    check("Alice's account is bound to a SECOND Feishu id: the first id's binding ends in the "
          "same step, the bot tells the first id — by the one message it sends unasked, a fixed "
          "sentence without a name or data — and the record says why it ended",
          "绑定完成：账户 alice" in said and first_now == 401
          and [(m["open_id"], m["chat_type"]) for m in notices] == [(ALICE, "p2p")]
          and "另一个飞书用户" in notices[0]["text"] and "alice" not in notices[0]["text"]
          and ledger("SELECT subject FROM channel_bindings WHERE user_id = ?", alice_id) == [
              (subject(ALICE2),)]
          and [(e["event"], e["reason"], e["sender"]) for e in record][:2] == [
              ("bound", None, subject(ALICE2)),
              ("ended", "account_bound_elsewhere", subject(ALICE))],
          {"first": first_now, "notices": [(m["open_id"], m["text"][:20]) for m in notices]})
    mark = Mark()
    told = ask(ALICE, question)
    check("the first Feishu id asks again: no data — it is told to bind again",
          bool(code_in(told)) and mark.reached_gateway() == 0, told[:40])
    said = bind(ALICE, alice, "alice@example.com")        # and back: ALICE2 is told in turn
    assert "绑定完成" in said, said
    alice_credential = stored(ALICE) or ""

    # ── 10. delivery: groups, strangers, re-pushes, a dropped connection, a late event ─
    mark = Mark()
    in_group = ask(ALICE, question, chat_type="group", chat_id="oc_team_room")
    ignored = [say("ou_stranger01", question, tenant_key="another"),
               say("ou_guest00001", question, sender_tenant_key="another"),
               say(ALICE, question, app_id="cli_another"),
               say(ALICE, question, sender_type="bot")]
    time.sleep(2)
    check("in a group even a bound sender gets one fixed sentence and no data; a message "
          "from another organization, from a guest of another organization, of another "
          "application or from another bot is taken and not answered at all",
          "单聊" in in_group and mark.reached_gateway() == 0 and all(i["acked"] for i in ignored)
          and not [m for m in outbox() if m["reply_to"] in {i["message_id"] for i in ignored}],
          in_group[:40])
    mark = Mark()
    event = platform("POST", "/_test/event", {"open_id": ALICE, "text": question,
                                              "tenant_key": TENANT})["event"]
    pushes = [platform("POST", "/_test/resend", {"event": event}) for _ in range(3)]
    message_id = event["event"]["message"]["message_id"]
    first = answer_to(message_id)
    time.sleep(3)
    replies = [m for m in outbox() if m["reply_to"] == message_id]
    check("the platform delivers at least once: the same event pushed three times is taken "
          "three times and answered ONCE (one reply, sent by `reply` with an id of its own, "
          "one call to COA)",
          all(p["acked"] for p in pushes) and bool(first) and len(replies) == 1
          and replies[0]["api"] == "reply" and bool(replies[0]["uuid"])
          and len(mark.audit()) == 1, {"replies": len(replies), "coa": len(mark.audit())})
    closed = platform("POST", "/_test/drop")["closed"]
    assert connected()
    after_drop = ask(ALICE, "我是谁")
    check("the long connection is dropped by the platform: the SDK connects again by itself "
          "and the next message is answered",
          closed == 1 and "当前绑定：账户 alice" in after_drop, after_drop[:40])
    mark = Mark()
    late = ask(ALICE, question, age_seconds=900)
    check("an event that arrives fifteen minutes old (a re-push after an outage) is not "
          "answered with data: the sender is asked to send it again",
          "太晚" in late and mark.reached_gateway() == 0, late[:30])
    answers = [m for m in outbox() if m["reply_to"]]
    unasked = [m for m in outbox() if m["api"] == "create"]
    slowest = max(a["seconds"] if a.get("seconds") is not None else 9 for a in acks)
    check("every event of this walk was taken inside the platform's three seconds, whatever "
          "the turn took afterwards; every answer was a reply to the message it answers, and "
          "the only messages nobody asked for were the notices of an ended binding",
          all(a.get("acked") for a in acks) and slowest < 3
          and all(m["api"] == "reply" for m in answers)
          and all("另一个飞书用户" in m["text"] for m in unasked) and len(unasked) == 2,
          {"events": len(acks), "slowest": slowest, "unasked": len(unasked),
           "not taken": [(n, a["said"], a.get("why")) for n, a in enumerate(acks)
                         if not a.get("acked")]})

    # ── 11. endings ──────────────────────────────────────────────────────────────────
    def reason() -> str | None:
        return operator("bindings", "--sender", subject(ALICE), "--limit", "1")["events"][0].get(
            "reason")

    said = ask(ALICE, "解绑")
    mark = Mark()
    after_unbind = ask(ALICE, question)
    check("Alice unbinds in the chat: the credential is deleted in the ledger, the same "
          "string is a 401, the record says who ended it, and her next question is answered "
          "with the binding instructions",
          "已解绑" in said and ledger("SELECT count(*) FROM api_credentials WHERE user_id = ?",
                                    alice_id)[0][0] == 0
          and on_host("GET", "/v1/me", credential=alice_credential, key=channel_key,
                      sender=a_sender)[0] == 401
          and reason() == "unbound_in_chat"
          and bool(code_in(after_unbind)) and mark.reached_gateway() == 0, said)

    assert "绑定完成" in bind(ALICE, alice, "alice@example.com")
    alice.revoke_all_credentials()          # in the console: the API access page
    mark = Mark()
    revoked = ask(ALICE, question)
    check("Alice revokes it in the console instead: her next question in Feishu is refused "
          "(\"绑定已经失效\"), nothing reaches the gateway, the channel forgets the credential",
          "失效" in revoked and mark.reached_gateway() == 0 and stored(ALICE) is None
          and reason() == "revoked_by_owner", revoked[:30])

    assert "绑定完成" in bind(ALICE, alice, "alice@example.com")
    alice.logout()                          # signing out of the console ends every credential
    mark = Mark()
    signed_out = ask(ALICE, question)
    check("Alice signs out of the console: the binding ends with her other credentials",
          "失效" in signed_out and mark.reached_gateway() == 0 and reason() == "signed_out",
          signed_out[:30])

    bob = sign_in("bob@example.com")
    assert "绑定完成" in bind(BOB, bob, "bob@example.com")
    bob_row = admin().find_user("bob@example.com")
    admin().patch_user(bob_row["id"], {"status": "disabled"})
    mark = Mark()
    disabled = ask(BOB, question)
    check("an administrator disables Bob's account: his next question in Feishu is refused "
          "at once, nothing reaches the gateway or COA, and his credential is gone from the "
          "ledger",
          "失效" in disabled and mark.reached_gateway() == 0 and mark.audit() == []
          and ledger("SELECT count(*) FROM api_credentials WHERE user_id = ?",
                     bob_row["id"])[0][0] == 0
          and operator("bindings", "--account", "bob", "--limit", "1")["events"][0].get(
              "reason") == "account_disabled", disabled[:30])
    mark = Mark()
    still = ask(BOB, question)
    check("while the account is disabled Bob cannot bind again: the bot can only repeat the "
          "instructions, and the console would not let him sign in to confirm",
          bool(code_in(still)) and mark.reached_gateway() == 0
          and console().sso_sign_in(account("bob@example.com"), v["ISSUER"]).kind != "console",
          still[:30])
    admin().patch_user(bob_row["id"], {"status": "active", "workspace_ids": ["default"]})

    # ── 12. the environment is the channel's ─────────────────────────────────────────
    alice = sign_in("alice@example.com")
    admin().patch_user(alice_id, {"workspace_ids": []})
    said = ask(ALICE, "绑定")
    a_second()
    page = alice.call("GET", f"/api/auth/channel-bindings/{code_in(said)}")
    refused = alice.call("POST", f"/api/auth/channel-bindings/{code_in(said)}/approve")
    admin().patch_user(alice_id, {"workspace_ids": ["default"]})
    check("an account without access to the channel's environment cannot bind (403), the "
          "binding page tells it neither the Agent nor the environment, and the route takes "
          "no environment from the person",
          refused.status == 403 and refused.code == "channel.no_environment_grant"
          and page.status == 403 and page.code == "channel.no_environment_grant"
          and BOT not in page.text and agents["launchpad"] not in page.text,
          {"status": refused.status, "code": refused.code, "page": page.status})

    # ── 13. the stop-loss: an operator ends the channel ──────────────────────────────
    alice = sign_in("alice@example.com")
    assert "绑定完成" in bind(ALICE, alice, "alice@example.com")
    bob = sign_in("bob@example.com")
    assert "绑定完成" in bind(BOB, bob, "bob@example.com")
    last = stored(ALICE) or ""
    waiting = code_in(ask(CAROL, "绑定"))
    bound_before = ledger("SELECT count(*) FROM api_credentials WHERE origin = 'channel'")[0][0]
    owed_before = ledger("SELECT count(*) FROM pending_revocations")[0][0]
    ended = operator("end", "--channel", registered["channel_id"])
    mark = Mark()
    key_now = [on_host("GET", "/v1/me", credential=last, key=channel_key, sender=a_sender)[0],
               on_host("POST", "/v1/channel/bindings", {"sender": subject(CAROL)},
                       key=channel_key)[0],
               alice.call("GET", f"/api/auth/channel-bindings/{waiting}").status]
    off = ask(ALICE, question)
    record = operator("bindings", "--channel", registered["channel_id"], "--limit", "2")["events"]
    check("the operator ends the channel: BOTH credentials are gone from the ledger with "
          "their bindings (not merely refused), their kept sign-ins are handed to the "
          "revocation queue, what waited to be confirmed is gone, the key opens nothing, the "
          "record says `channel_ended` — and a question gets no data",
          bound_before == 2 and ended.get("ended_credentials") == 2
          and ledger("SELECT count(*) FROM api_credentials WHERE origin = 'channel'")[0][0] == 0
          and ledger("SELECT count(*) FROM channel_bindings")[0][0] == 0
          and ledger("SELECT count(*) FROM channel_pairings")[0][0] == 0
          and ledger("SELECT count(*) FROM pending_revocations")[0][0] > owed_before
          and key_now == [401, 401, 404] and mark.reached_gateway() == 0 and "失效" in off
          and {e["reason"] for e in record} == {"channel_ended"},
          {"ended": ended, "key": key_now, "record": [e["reason"] for e in record]})
    whole = operator("bindings", "--limit", "500")["events"]
    made = [e for e in whole if e["event"] == "bound"]
    over = {e["credential_id"] for e in whole if e["event"] == "ended"}
    open_ended = [e["credential_id"] for e in made if e["credential_id"] not in over]
    check("the record outlives all of it: every binding of this walk and how it ended, each "
          "with the whole sender id, the account and the credential's id (the one binding "
          "without an end is the one whose row this walk deleted behind the service's back)",
          len(made) >= 9 and open_ended == [gone]
          and all(e["sender"].startswith(f"{APP}:{TENANT}:ou_") and e["username"]
                  and e["credential_id"] for e in whole),
          {"bound": len(made), "without an end": len(open_ended)})

    logs = (work / "process.log").read_text() + (work / "platform.log").read_text()
    backend_log = Path(v["BACKEND_LOG"]).read_text(errors="replace")
    leaked = [name for name, value in (
        ("channel key", channel_key), ("other channel key", other_key), ("credential", last),
        ("credential 2", bob_credential), ("app secret", app_secret), ("question", question),
        ("a number", alice_number), ("a sender id", ALICE), ("device id", "device_id="),
        ("the connection's address", "ws://")) if value and value in logs]
    check("the channel process's log holds no secret, nothing anybody wrote, no whole sender "
          "id and no address of the long connection; the back end's log holds no key and no "
          "credential either",
          leaked == [] and "…" + ALICE[-6:] in logs
          and not [s for s in (channel_key, other_key, last, bob_credential, alice_number)
                   if s and s in backend_log], leaked)

    failed = [r for r in d.RESULTS if not r["ok"]]
    print(f"\n{len(d.RESULTS) - len(failed)} / {len(d.RESULTS)} checks passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
