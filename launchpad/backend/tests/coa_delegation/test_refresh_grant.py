"""The refresh grant below the fake provider: ``services.oidc.refresh_access_token`` against
a real HTTPS server on loopback behind the test's private CA. What matters is the sorting of
the provider's answers — ``invalid_grant`` is a statement about the USER (the turn is
refused), a 5xx or no answer is an outage (the turn runs without a user token), any other
refusal is this console's configuration — and that nothing of the exchange is logged."""

from __future__ import annotations

import http.server
import json
import ssl
import threading
import urllib.parse

import pytest

from app.core.config import Settings
from app.services import oidc
from tests.coa_delegation.conftest import synthetic_jwt
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER
from tests.test_oidc_rp import pki  # noqa: F401 — the private CA and server certificate

REFRESH = "refresh-token-that-must-never-be-logged"
ACCESS = synthetic_jwt("sub-ada")

ANSWERS: dict[str, tuple[int, bytes]] = {
    "/ok": (200, json.dumps({"access_token": ACCESS, "expires_in": 900,
                             "refresh_token": "refresh-next", "token_type": "Bearer"}).encode()),
    "/ok-same-refresh": (200, json.dumps({"access_token": ACCESS, "expires_in": 900}).encode()),
    "/invalid-grant": (400, b'{"error":"invalid_grant","error_description":"Session not active"}'),
    "/disabled": (400, b'{"error":"invalid_grant","error_description":"User disabled"}'),
    "/bad-client": (401, b'{"error":"unauthorized_client",'
                         b'"error_description":"Invalid client or Invalid client credentials"}'),
    "/invalid-client": (400, b'{"error":"invalid_client"}'),
    "/bad-request": (400, b"<html>Bad Request</html>"),
    "/forbidden": (403, b'{"error":"Not A Code!"}'),
    "/500": (500, b'{"error":"server_error"}'),
    "/502": (502, b"<html>Bad Gateway</html>"),
    "/503": (503, b""),
    "/html": (200, b"<html>maintenance</html>"),
    "/no-token": (200, b'{"token_type":"Bearer"}'),
    "/array": (200, b"[1]"),
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        self.server.seen.append((self.path, body))
        status, answer = ANSWERS[self.path]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, format, *args):  # noqa: A002
        pass


@pytest.fixture(scope="module")
def idp(pki):  # noqa: F811
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.seen = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pki["cert"], pki["key"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_address[1]}", server
    server.shutdown()
    server.server_close()


def settings_for(pki, **overrides) -> Settings:  # noqa: F811
    return Settings(**{"env_name": "t1", "auth_password": "s3cret-pass",
                       "public_base_url": CONSOLE, "oidc_issuer": ISSUER,
                       "oidc_client_secret": CLIENT_SECRET, "oidc_ca_bundle": pki["ca"],
                       **overrides})


@pytest.fixture
def at(idp, monkeypatch):
    """Point the discovered token endpoint at one of the server's answers."""
    base, _server = idp

    def use(path: str) -> None:
        endpoint = path if path.startswith("http") else f"{base}{path}"
        monkeypatch.setattr(oidc, "provider", lambda _settings, **_kw: oidc.Provider(
            issuer=ISSUER, authorization_endpoint=f"{base}/auth", end_session_endpoint=None,
            token_endpoint=endpoint, jwks_uri=f"{base}/certs"))

    return use


def test_a_refresh_is_the_confidential_clients_grant_and_yields_the_three_values(idp, pki, at):  # noqa: F811
    at("/ok")
    grant = oidc.refresh_access_token(settings_for(pki), REFRESH)
    assert grant == oidc.AccessGrant(access_token=ACCESS, expires_in=900,
                                     refresh_token="refresh-next")
    path, body = idp[1].seen[-1]
    assert path == "/ok"
    assert dict(urllib.parse.parse_qsl(body)) == {
        "grant_type": "refresh_token", "refresh_token": REFRESH,
        "client_id": "launchpad-web", "client_secret": CLIENT_SECRET}


def test_a_scope_narrows_the_request_and_is_absent_when_not_given(idp, pki, at):  # noqa: F811
    at("/ok")
    oidc.refresh_access_token(settings_for(pki), REFRESH, scope="openid email profile")
    assert dict(urllib.parse.parse_qsl(idp[1].seen[-1][1]))["scope"] == "openid email profile"
    oidc.refresh_access_token(settings_for(pki), REFRESH, scope=None)
    assert "scope" not in dict(urllib.parse.parse_qsl(idp[1].seen[-1][1]))


def test_a_provider_that_keeps_the_refresh_token_returns_none_for_it(idp, pki, at):  # noqa: F811
    at("/ok-same-refresh")
    assert oidc.refresh_access_token(settings_for(pki), REFRESH).refresh_token is None


@pytest.mark.parametrize("path", ["/invalid-grant", "/disabled"])
def test_invalid_grant_is_the_provider_turning_the_user_away(idp, pki, at, path):  # noqa: F811
    at(path)
    with pytest.raises(oidc.RefreshRefused):
        oidc.refresh_access_token(settings_for(pki), REFRESH)


@pytest.mark.parametrize("path", ["/bad-client", "/invalid-client", "/bad-request", "/forbidden"])
def test_any_other_refusal_is_about_this_console_not_the_user(idp, pki, at, path):  # noqa: F811
    at(path)
    with pytest.raises(oidc.RefreshMisconfigured):
        oidc.refresh_access_token(settings_for(pki), REFRESH)


@pytest.mark.parametrize("path", ["/500", "/502", "/503", "/html", "/no-token", "/array"])
def test_no_usable_answer_is_an_outage(idp, pki, at, path):  # noqa: F811
    at(path)
    with pytest.raises(oidc.RefreshUnavailable):
        oidc.refresh_access_token(settings_for(pki), REFRESH)


def test_nothing_listening_and_an_untrusted_certificate_are_outages(idp, pki, at):  # noqa: F811
    at("https://127.0.0.1:1/token")
    with pytest.raises(oidc.RefreshUnavailable):
        oidc.refresh_access_token(settings_for(pki), REFRESH)
    at("/ok")
    seen = len(idp[1].seen)
    with pytest.raises(oidc.RefreshUnavailable):
        oidc.refresh_access_token(settings_for(pki, oidc_ca_bundle=pki["other_ca"]), REFRESH)
    assert len(idp[1].seen) == seen  # the handshake failed: the refresh token was never sent


def test_a_token_endpoint_that_is_not_https_is_never_dialled(pki, at):  # noqa: F811
    at("http://127.0.0.1:9/token")
    with pytest.raises(oidc.RefreshMisconfigured):
        oidc.refresh_access_token(settings_for(pki), REFRESH)


def test_without_a_provider_there_is_nothing_to_ask(pki):  # noqa: F811
    with pytest.raises(oidc.RefreshMisconfigured):
        oidc.refresh_access_token(Settings(env_name="t1"), REFRESH)


def test_discovery_being_down_is_an_outage(pki, monkeypatch):  # noqa: F811
    def down(_settings, **_kw):
        raise oidc.OidcError(oidc.CODE_UNAVAILABLE, "The identity provider cannot be reached")

    monkeypatch.setattr(oidc, "provider", down)
    with pytest.raises(oidc.RefreshUnavailable):
        oidc.refresh_access_token(settings_for(pki), REFRESH)


@pytest.mark.parametrize("path", sorted(ANSWERS))
def test_no_answer_puts_a_credential_into_the_log(idp, pki, at, path, caplog):  # noqa: F811
    at(path)
    with caplog.at_level("DEBUG"):
        try:
            oidc.refresh_access_token(settings_for(pki), REFRESH)
        except (oidc.RefreshRefused, oidc.RefreshUnavailable, oidc.RefreshMisconfigured):
            pass
    for secret in (REFRESH, CLIENT_SECRET, ACCESS, ACCESS.split(".")[2], "Session not active",
                   "Not A Code!"):
        assert secret not in caplog.text
    if path == "/invalid-grant":
        assert "invalid_grant" in caplog.text  # the provider's error code is worth a line
