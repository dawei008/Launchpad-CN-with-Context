"""The command-line helper shipped with the product (`samples/api-client/lpapi.py`), driven
against this backend's own routes: it pairs when it has no credential or the one it has
stopped working, keeps the credential in a file only its owner can read, and never sends it
anywhere it should not go."""

from __future__ import annotations

import importlib.util
import json
import ssl
import stat
import sys
from pathlib import Path

import pytest

from tests.api_access.conftest import (
    ADA,
    BOB,
    approve,
    console,
    credentials,
    signed_in,
)
from tests.oidc_fakes import CONSOLE

SAMPLE = Path(__file__).resolve().parents[3] / "samples" / "api-client" / "lpapi.py"


@pytest.fixture(scope="module")
def lpapi():
    spec = importlib.util.spec_from_file_location("lpapi_sample", SAMPLE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["lpapi_sample"] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("lpapi_sample", None)


class Wire:
    """The helper's transport, carried by a `TestClient`: every request is kept."""

    def __init__(self, program) -> None:
        self.program, self.sent = program, []

    def __call__(self, method, url, headers, body, timeout):
        assert url.startswith(CONSOLE + "/"), url
        self.sent.append({"method": method, "path": url[len(CONSOLE):], "headers": dict(headers)})
        answer = self.program.request(method, url[len(CONSOLE):], headers=headers, content=body)
        return answer.status_code, dict(answer.headers), answer.content


class Person:
    """What the person does while the helper waits: confirm in the console."""

    def __init__(self, client, provider, claims=ADA, *, act: str = "confirm") -> None:
        self.client, self.provider, self.claims, self.act = client, provider, claims, act
        self.printed: list[str] = []
        self.opened: list[str] = []
        self.done = False

    def out(self, text: str) -> None:
        self.printed.append(text)

    def open_page(self, url: str) -> bool:
        self.opened.append(url)
        return True

    def sleep(self, _seconds: float) -> None:
        if self.done:
            return
        self.done = True
        code = next(line.split()[-1] for line in self.printed if "Code:" in line)
        if self.act == "confirm":
            back = approve(self.client, self.provider, code, self.claims)
            assert back.headers["location"].endswith("confirmed=1"), back.headers
        elif self.act == "deny":
            assert self.client.post(f"/api/auth/pairings/{code}/deny").status_code == 200


def helper(lpapi, program, person, tmp_path, **options):
    wire = Wire(program)
    store = lpapi.Store(tmp_path / "config" / "launchpad" / "credentials.json")
    client = lpapi.Client(CONSOLE, wire, store, out=person.out, open_page=person.open_page,
                          sleep=person.sleep, **options)
    return client, wire, store


@pytest.fixture(autouse=True)
def english(monkeypatch):
    monkeypatch.setenv("LPAPI_LANG", "en")


def test_the_first_call_pairs_then_calls_as_the_person(lpapi, browser, provider, admin, program,
                                                       tmp_path):
    ada = signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, wire, store = helper(lpapi, program, person, tmp_path)
    who = client.call("GET", "/v1/me")
    assert who["username"] == "ada"
    # it opened the console's confirmation page with the code, and printed both
    assert person.opened == [f"{CONSOLE}/v2/api-access?view=pair&code="
                             + next(line.split()[-1] for line in person.printed
                                    if "Code:" in line)]
    assert any(f"{CONSOLE}/v2/api-access?view=pair" in line for line in person.printed)
    assert any("Paired: account ada" in line for line in person.printed)
    # what it told the console about itself is what the list shows
    (row,) = credentials(ada.id)
    assert row.name == "lpapi 1.0" and row.origin == "pairing" and row.client_host
    # the second call uses the kept credential: no pairing, no browser
    wire.sent.clear()
    assert client.call("GET", "/v1/agents") == {"agents": []}
    assert [request["path"] for request in wire.sent] == ["/v1/agents"]
    assert len(person.opened) == 1


@pytest.mark.parametrize("machine", ["robotics-lab-3", "zhang-feishu-pc", "büro-pc"])
def test_a_machine_name_the_console_does_not_take_is_left_out(lpapi, browser, provider, admin,
                                                              program, tmp_path, monkeypatch,
                                                              machine):
    """A machine's name may read like a chat bot's, or hold letters the console does not
    show (`services/channels.name_refusal`); the person cannot always change it, so the
    helper pairs without it."""
    ada = signed_in(browser, provider, admin)
    monkeypatch.setattr(lpapi.socket, "gethostname", lambda: machine)
    person = Person(browser, provider)
    client, wire, _store = helper(lpapi, program, person, tmp_path)
    assert client.call("GET", "/v1/me")["username"] == "ada"
    asked = [request["path"] for request in wire.sent[:2]]
    assert asked == ["/v1/auth/pairings", "/v1/auth/pairings"]
    (row,) = credentials(ada.id)
    assert row.name == "lpapi 1.0" and row.client_host is None


def test_the_credential_is_kept_in_a_file_only_its_owner_can_read(lpapi, browser, provider, admin,
                                                                 program, tmp_path):
    signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, _wire, store = helper(lpapi, program, person, tmp_path)
    client.call("GET", "/v1/me")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    kept = json.loads(store.path.read_text())
    assert set(kept) == {CONSOLE} and kept[CONSOLE]["access_token"].startswith("lpat_")
    assert kept[CONSOLE]["username"] == "ada"
    # never printed, never left in a temporary file
    assert not any(kept[CONSOLE]["access_token"] in line for line in person.printed)
    assert [p.name for p in store.path.parent.iterdir()] == ["credentials.json"]
    # a file somebody loosened is made private again before it is used
    store.path.chmod(0o644)
    assert store.get(CONSOLE) is not None
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_a_credential_that_stopped_working_is_replaced_by_pairing_again_once(
        lpapi, browser, provider, admin, program, tmp_path):
    ada = signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, wire, store = helper(lpapi, program, person, tmp_path)
    client.call("GET", "/v1/me")
    first = store.get(CONSOLE)["access_token"]
    assert browser.delete("/api/auth/api-credentials").status_code == 200   # revoked
    person.done = False
    person.printed.clear()
    wire.sent.clear()
    assert client.call("GET", "/v1/me")["username"] == "ada"
    assert store.get(CONSOLE)["access_token"] != first
    assert [r["path"] for r in wire.sent][:2] == ["/v1/me", "/v1/auth/pairings"]
    assert len(credentials(ada.id)) == 1


def test_without_a_browser_it_prints_the_address_and_the_code(lpapi, browser, provider, admin,
                                                              program, tmp_path):
    signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, _wire, _store = helper(lpapi, program, person, tmp_path, browser=False)
    client.call("GET", "/v1/me")
    assert person.opened == []
    text = "\n".join(person.printed)
    assert f"{CONSOLE}/v2/api-access?view=pair" in text and "No browser is available" in text
    assert "&code=" not in text            # the code is typed, not carried by the address


def test_a_declined_or_unconfirmed_request_keeps_nothing(lpapi, browser, provider, admin, program,
                                                         tmp_path, monkeypatch):
    signed_in(browser, provider, admin)
    person = Person(browser, provider, act="deny")
    client, _wire, store = helper(lpapi, program, person, tmp_path)
    with pytest.raises(lpapi.Failure, match="declined"):
        client.call("GET", "/v1/me")
    assert store.get(CONSOLE) is None and credentials() == []
    # nobody confirms: it gives up when the pairing's time is over
    idle = Person(browser, provider, act="nothing")
    client, _wire, store = helper(lpapi, program, idle, tmp_path)
    ticks = iter(range(0, 100000, 400))
    monkeypatch.setattr(lpapi.time, "monotonic", lambda: next(ticks))
    with pytest.raises(lpapi.Failure, match="Not confirmed in time"):
        client.call("GET", "/v1/me")
    assert store.get(CONSOLE) is None


def test_somebody_else_confirming_is_noticed_when_the_account_is_named(
        lpapi, app, provider, admin, program, tmp_path):
    """Ada's script names her account; Bob confirms the code. The helper refuses to work
    as Bob, keeps nothing, and gives Bob's credential back."""
    with console(app) as his:
        bob = signed_in(his, provider, admin, BOB)
        person = Person(his, provider, BOB)
        client, _wire, store = helper(lpapi, program, person, tmp_path, expect_user="ada")
        with pytest.raises(lpapi.Failure, match="confirmed by account bob"):
            client.call("GET", "/v1/me")
        assert store.get(CONSOLE) is None
        assert credentials(bob.id) == []


def test_logout_gives_the_credential_back(lpapi, browser, provider, admin, program, tmp_path):
    ada = signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, _wire, store = helper(lpapi, program, person, tmp_path)
    client.call("GET", "/v1/me")
    token = store.get(CONSOLE)["access_token"]
    assert client.logout() is True
    assert store.get(CONSOLE) is None and credentials(ada.id) == []
    assert program.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.logout() is False
    assert browser.get("/api/auth/status").json()["authenticated"] is True   # not the console's


def test_the_credential_goes_to_the_server_it_came_from_and_nowhere_else(
        lpapi, browser, provider, admin, program, tmp_path):
    signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, wire, store = helper(lpapi, program, person, tmp_path)
    client.call("GET", "/v1/me")
    token = store.get(CONSOLE)["access_token"]
    carried = [r for r in wire.sent if token in json.dumps(r["headers"])]
    assert carried and all(r["path"].startswith("/v1/") for r in carried)
    assert all(r["headers"]["Authorization"] == f"Bearer {token}" for r in carried)
    # the pairing requests carry no credential at all
    assert all("Authorization" not in r["headers"] for r in wire.sent
               if r["path"].startswith("/v1/auth/pairings"))
    # a credential kept for one server is not offered to another
    other = lpapi.Client("https://other.example:8443", wire, store, out=person.out,
                         open_page=person.open_page, sleep=person.sleep)
    assert other.store.get(other.server) is None

    # a redirect is refused, not followed
    def redirecting(method, url, headers, body, timeout):
        return 302, {"Location": "https://elsewhere.example/v1/me"}, b""

    moved = lpapi.Client(CONSOLE, redirecting, store, out=person.out)
    with pytest.raises(lpapi.Failure, match="redirected"):
        moved.call("GET", "/v1/me")


def test_only_https_and_only_verified(lpapi, tmp_path):
    with pytest.raises(lpapi.Failure, match="https://"):
        lpapi.Client("http://console.test", lambda *a: (200, {}, b""), lpapi.Store(tmp_path / "c"))
    with pytest.raises(lpapi.Failure):
        lpapi.run(["--server", "http://console.test", "agents"])
    with pytest.raises(lpapi.Failure, match="no such file"):
        lpapi.run(["--server", CONSOLE, "--ca-file", str(tmp_path / "missing.pem"), "agents"])
    source = SAMPLE.read_text()
    # no way to switch verification off, and no redirect is ever followed
    for forbidden in ("CERT_NONE", "check_hostname = False", "_create_unverified_context",
                      "verify=False"):
        assert forbidden not in source
    opener_context = ssl.create_default_context()
    assert opener_context.verify_mode == ssl.CERT_REQUIRED and opener_context.check_hostname


def test_the_command_line(lpapi, browser, provider, admin, program, tmp_path, capsys):
    signed_in(browser, provider, admin)
    person = Person(browser, provider)
    wire = Wire(program)
    options = {"out": person.out, "open_page": person.open_page, "sleep": person.sleep}
    base = ["--server", CONSOLE, "--credentials", str(tmp_path / "creds.json"), "--no-browser"]
    assert lpapi.run([*base, "whoami"], transport=wire, client_options=options) == 0
    assert "Account ada (member)" in capsys.readouterr().out
    assert lpapi.run([*base, "agents"], transport=wire, client_options=options) == 0
    assert lpapi.run([*base, "logout"], transport=wire, client_options=options) == 0
    assert any("given back" in line for line in person.printed)
    assert credentials() == []


def test_too_many_calls_is_said_plainly(lpapi, browser, provider, admin, program, tmp_path,
                                        monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "api_access_user_rate_per_minute", 2)
    signed_in(browser, provider, admin)
    person = Person(browser, provider)
    client, _wire, _store = helper(lpapi, program, person, tmp_path)
    client.call("GET", "/v1/me")
    client.call("GET", "/v1/me")
    with pytest.raises(lpapi.Failure, match="Too many calls"):
        client.call("GET", "/v1/me")


# ─── the credentials directory, a credential that cannot be stored, a redirect ───


def test_a_directory_that_was_there_keeps_its_mode_and_the_file_is_private(
        lpapi, browser, provider, admin, program, tmp_path):
    """Only a directory the helper creates is made 0700: one the person already had is
    theirs, and pointing `--credentials` into a shared directory leaves its mode alone."""
    signed_in(browser, provider, admin)
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    person = Person(browser, provider)
    client = lpapi.Client(CONSOLE, Wire(program), lpapi.Store(shared / "c.json"),
                          out=person.out, open_page=person.open_page, sleep=person.sleep)
    client.call("GET", "/v1/me")
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE((shared / "c.json").stat().st_mode) == 0o600


def test_a_credential_that_cannot_be_stored_is_given_back(lpapi, browser, provider, admin,
                                                          program, tmp_path):
    """The credential was handed over and the file cannot be written: it is given back
    (nothing nobody holds stays valid on the server) and the helper says where it failed."""
    ada = signed_in(browser, provider, admin)
    blocked = tmp_path / "a-file"
    blocked.write_text("not a directory")
    person = Person(browser, provider)
    wire = Wire(program)
    client = lpapi.Client(CONSOLE, wire, lpapi.Store(blocked / "c.json"), out=person.out,
                          open_page=person.open_page, sleep=person.sleep)
    with pytest.raises(lpapi.Failure, match="could not be stored"):
        client.call("GET", "/v1/me")
    assert [r["path"] for r in wire.sent][-1] == "/v1/auth/logout"
    assert credentials(ada.id) == []
    assert not any("lpat_" in line for line in person.printed)


def test_a_redirect_is_not_followed_by_the_real_transport(lpapi, tmp_path):
    """The helper's own HTTPS transport against two local servers: the first answers 302
    to the second. Python's default handler would follow it and send `Authorization` along;
    the helper's must not — the second server sees nothing at all."""
    import http.server
    import threading

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from tests.test_oidc_rp import _certificate, _name, _pem  # the suite's throwaway PKI

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _certificate(_name("helper test CA"), _name("helper test CA"), ca_key.public_key(),
                      ca_key, ca=True)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = _certificate(_name("console"), ca.subject, key.public_key(), ca_key, ca=False)
    (tmp_path / "ca.pem").write_bytes(_pem(ca))
    (tmp_path / "cert.pem").write_bytes(_pem(cert))
    (tmp_path / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    seen: dict[str, list] = {"first": [], "second": []}

    def serve(name: str, answer):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen[name].append((self.path, self.headers.get("Authorization")))
                answer(self)

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def ok(handler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"{}")

    second = serve("second", ok)
    elsewhere = f"https://127.0.0.1:{second.server_address[1]}/v1/me"

    def moved(handler) -> None:
        handler.send_response(302)
        handler.send_header("Location", elsewhere)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    first = serve("first", moved)
    try:
        origin = f"https://127.0.0.1:{first.server_address[1]}"
        store = lpapi.Store(tmp_path / "c.json")
        store.put(origin, {"access_token": "lpat_" + "s" * 43, "username": "ada"})
        client = lpapi.Client(origin, lpapi.https_transport(str(tmp_path / "ca.pem")), store,
                              out=lambda _text: None)
        with pytest.raises(lpapi.Failure, match="redirected"):
            client.call("GET", "/v1/me")
        assert seen["first"] == [("/v1/me", "Bearer lpat_" + "s" * 43)]
        assert seen["second"] == []
    finally:
        for server in (first, second):
            server.shutdown()
            server.server_close()
