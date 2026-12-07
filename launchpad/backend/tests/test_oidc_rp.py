"""The relying party below the routes: the HTTPS calls to the provider (which CA they
trust), the discovery / JWKS caches and the settings that switch the sign-in on.

The TLS tests talk to a real HTTPS server on loopback whose certificate is signed by a
private CA made for the test — the shape of the deployment, where the provider sits behind
the certificate authority the two products share and no public CA knows it.
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import ssl
import threading
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

from app.core.config import Settings
from app.routers import auth
from app.services import oidc
from tests import oidc_fakes
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER

# ─── a private CA, a server certificate, an HTTPS provider on loopback ─────────


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject, issuer, public_key, signing_key, *, ca: bool):
    """A certificate as a careful CA issues it. Python 3.13 verifies with
    `VERIFY_X509_STRICT` by default, which refuses a chain without the key identifier
    extensions — the private CA of a deployment has to carry them too."""
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=ca, crl_sign=ca,
                content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
    )
    if not ca:
        # no host name anywhere: the deployment is reached by IP address
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
    return builder.sign(signing_key, hashes.SHA256())


def _pem(certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """`{ca: path, other_ca: path, cert: path, key: path}` — a CA, a server certificate
    it signed for 127.0.0.1, and an unrelated CA."""
    root = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _certificate(_name("test shared CA"), _name("test shared CA"), ca_key.public_key(),
                      ca_key, ca=True)
    server_key = ec.generate_private_key(ec.SECP256R1())
    server = _certificate(_name("idp"), ca.subject, server_key.public_key(), ca_key, ca=False)
    other_key = ec.generate_private_key(ec.SECP256R1())
    other = _certificate(_name("another CA"), _name("another CA"), other_key.public_key(),
                         other_key, ca=True)
    paths = {name: root / f"{name}.pem" for name in ("ca", "other_ca", "cert", "key")}
    paths["ca"].write_bytes(_pem(ca))
    paths["other_ca"].write_bytes(_pem(other))
    paths["cert"].write_bytes(_pem(server))
    paths["key"].write_bytes(server_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return {name: str(path) for name, path in paths.items()}


class _Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.server.seen.append(("GET", self.path, ""))
        if self.path.startswith("/status/"):
            self._answer(int(self.path.rsplit("/", 1)[1]), b"<html>Bad Gateway</html>")
        elif self.path == "/array":
            self._answer(200, b"[1, 2]")
        elif self.path == "/html":
            self._answer(200, b"<html>502 Bad Gateway</html>")
        else:
            self._answer(200, json.dumps({"path": self.path}).encode())

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        self.server.seen.append(("POST", self.path, body))
        if self.path.split("?", 1)[0] == "/refuse":
            self._answer(400, b'{"error":"invalid_grant"}')
        else:
            self._answer(200, b'{"ok": true}')

    def log_message(self, format, *args):  # noqa: A002 — keep the test output quiet
        pass


@pytest.fixture(scope="module")
def https_provider(pki):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.seen = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pki["cert"], pki["key"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{server.server_address[1]}", server
    server.shutdown()
    server.server_close()


def _settings(**overrides) -> Settings:
    values = {
        "auth_password": "s3cret-pass",
        "public_base_url": CONSOLE,
        "oidc_issuer": ISSUER,
        "oidc_client_secret": CLIENT_SECRET,
        **overrides,
    }
    return Settings(**values)


# ─── which certificates the backend trusts ─────────────────────────────────────


def test_the_shared_ca_makes_the_provider_reachable(https_provider, pki):
    base, _ = https_provider
    settings = _settings(oidc_ca_bundle=pki["ca"])
    assert oidc._fetch(settings, f"{base}/discovery") == {"path": "/discovery"}


def test_without_the_ca_the_provider_is_unreachable_not_trusted_anyway(https_provider):
    base, server = https_provider
    seen = len(server.seen)
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(), f"{base}/discovery")
    assert refused.value.code == "auth.oidc_unavailable"
    assert len(server.seen) == seen  # the handshake failed: no request was sent at all


def test_another_ca_does_not_do(https_provider, pki):
    base, _ = https_provider
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(oidc_ca_bundle=pki["other_ca"]), f"{base}/discovery")
    assert refused.value.code == "auth.oidc_unavailable"


def test_the_ca_is_trusted_for_these_calls_only(https_provider, pki):
    """The bundle goes into a context built per call; the process default stays as it was."""
    base, _ = https_provider
    oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), f"{base}/discovery")
    import urllib.error
    import urllib.request

    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"{base}/discovery", timeout=5)  # noqa: S310


def test_the_certificate_must_name_the_address_that_was_dialled(https_provider, pki):
    base, _ = https_provider
    port = base.rsplit(":", 1)[1]
    with pytest.raises(oidc.OidcError) as refused:
        # the certificate's only name is the IP address 127.0.0.1
        oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), f"https://localhost:{port}/discovery")
    assert refused.value.code == "auth.oidc_unavailable"


def test_a_form_is_posted_urlencoded(https_provider, pki):
    base, server = https_provider
    settings = _settings(oidc_ca_bundle=pki["ca"])
    assert oidc._fetch(settings, f"{base}/token", {"code": "a b", "client_secret": "s&=x"}) == {
        "ok": True
    }
    assert server.seen[-1] == ("POST", "/token", "code=a+b&client_secret=s%26%3Dx")


def test_an_http_error_is_a_refusal_and_never_logs_the_request(https_provider, pki, caplog):
    base, _ = https_provider
    settings = _settings(oidc_ca_bundle=pki["ca"])
    with caplog.at_level("WARNING", logger="launchpad.oidc"), pytest.raises(
        oidc.OidcError
    ) as refused:
        oidc._fetch(settings, f"{base}/refuse?hint=query-secret",
                    {"code_verifier": "verifier-secret", "client_secret": "client-secret"})
    assert refused.value.code == "auth.oidc_exchange_failed"
    assert "invalid_grant" in caplog.text  # the provider's own error name is useful
    for secret in ("verifier-secret", "client-secret", "query-secret"):
        assert secret not in caplog.text


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_is_an_outage_not_a_refusal(https_provider, pki, status):
    """With the provider down, the entry in front of it answers 502: the user must be told
    the sign-in service is unavailable (and the administrator pointed at the local form),
    not that the sign-in "did not complete"."""
    base, _ = https_provider
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), f"{base}/status/{status}")
    assert refused.value.code == "auth.oidc_unavailable"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_4xx_is_a_refusal(https_provider, pki, status):
    base, _ = https_provider
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), f"{base}/status/{status}")
    assert refused.value.code == "auth.oidc_exchange_failed"


@pytest.mark.parametrize("path", ["/array", "/html"])
def test_an_answer_that_is_not_a_json_object_is_an_outage(https_provider, pki, path):
    base, _ = https_provider
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), f"{base}{path}")
    assert refused.value.code == "auth.oidc_unavailable"


def test_nothing_listening_is_an_outage(pki):
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(oidc_ca_bundle=pki["ca"]), "https://127.0.0.1:9/discovery")
    assert refused.value.code == "auth.oidc_unavailable"


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/x", "file:///etc/passwd", "ftp://idp/x"])
def test_only_https_is_ever_dialled(url):
    with pytest.raises(oidc.OidcError) as refused:
        oidc._fetch(_settings(), url)
    assert refused.value.code == "auth.oidc_misconfigured"


# ─── discovery and JWKS caches ─────────────────────────────────────────────────


@pytest.fixture
def provider(monkeypatch):
    yield oidc_fakes.FakeProvider().install(monkeypatch)
    oidc.reset_cache()


def test_discovery_is_fetched_once_and_served_from_the_cache(provider):
    settings = _settings()
    first = oidc.provider(settings)
    assert oidc.provider(settings) is first
    assert provider.fetched("/openid-configuration") == 1
    assert first.token_endpoint == f"{ISSUER}/protocol/openid-connect/token"


def _age(cache: dict, seconds: float) -> None:
    """Make every entry of a cache `seconds` older. The clock itself is left alone: token
    validation reads it too."""
    for key, entry in list(cache.items()):
        cache[key] = (entry[0] - seconds, *entry[1:])


def test_a_stale_discovery_document_outlives_an_outage_but_not_a_sign_in(provider):
    settings = _settings()
    cached = oidc.provider(settings)
    _age(oidc._PROVIDERS, 3601)  # past its lifetime
    provider.down = True
    assert oidc.provider(settings) is cached  # sign-out and logout tokens keep working
    with pytest.raises(oidc.OidcError) as refused:
        oidc.provider(settings, fresh=True)  # the start of a sign-in asks the provider
    assert refused.value.code == "auth.oidc_unavailable"
    provider.down = False
    _age(oidc._FAILURES, 11)  # the failure is no longer remembered
    assert oidc.provider(settings) is not cached  # refreshed once it answers again


def test_a_stale_discovery_document_is_not_used_for_ever(provider):
    settings = _settings()
    cached = oidc.provider(settings)
    provider.down = True
    _age(oidc._PROVIDERS, 2 * 3600 - 60)
    assert oidc.provider(settings) is cached
    _age(oidc._PROVIDERS, 61)  # two hours old now
    with pytest.raises(oidc.OidcError) as refused:
        oidc.provider(settings)
    assert refused.value.code == "auth.oidc_unavailable"


def test_the_start_of_a_sign_in_reuses_an_answer_only_for_a_few_seconds(provider):
    settings = _settings()
    for _ in range(10):
        oidc.provider(settings, fresh=True)
    assert provider.fetched("/openid-configuration") == 1
    _age(oidc._PROVIDERS, 4)
    oidc.provider(settings, fresh=True)
    assert provider.fetched("/openid-configuration") == 1
    _age(oidc._PROVIDERS, 2)  # six seconds old
    oidc.provider(settings, fresh=True)
    assert provider.fetched("/openid-configuration") == 2


def test_a_failed_discovery_is_remembered_briefly_and_never_cached_as_an_answer(provider):
    """A provider that is down is asked once per ten seconds, not once per request: each
    attempt holds a worker thread for up to the HTTP timeout, and the two routes that
    trigger it need no session."""
    settings = _settings()
    provider.down = True
    for _ in range(5):
        with pytest.raises(oidc.OidcError) as refused:
            oidc.provider(settings)
        assert refused.value.code == "auth.oidc_unavailable"
    assert provider.fetched("/openid-configuration") == 1
    provider.down = False
    _age(oidc._FAILURES, 9)
    with pytest.raises(oidc.OidcError):  # still inside the ten seconds: not asked
        oidc.provider(settings)
    assert provider.fetched("/openid-configuration") == 1
    _age(oidc._FAILURES, 2)
    assert oidc.provider(settings).issuer == ISSUER
    assert provider.fetched("/openid-configuration") == 2
    assert oidc._FAILURES == {}  # an answer clears the memory of the failure


def test_forged_logout_tokens_during_an_outage_cost_one_outbound_call_not_one_each(provider):
    """`POST /api/auth/oidc/backchannel-logout` is public. With the provider down and the
    keys past their lifetime, a forged token must not mean fresh outbound attempts."""
    settings = _settings()
    token = provider.logout_token()
    oidc.validate_logout_token(settings, token)
    _age(oidc._JWKS, 3601)  # the keys are too old to stand in
    provider.down = True
    before = len(provider.calls)
    for _ in range(10):
        with pytest.raises(oidc.OidcError) as refused:
            oidc.validate_logout_token(settings, token)
        assert refused.value.code == "auth.oidc_unavailable"
    assert len(provider.calls) - before == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "https://evil.example/realms/test"},
        {"token_endpoint": "http://idp.test/token"},  # the code + secret would go in the clear
        {"jwks_uri": None},
        {"authorization_endpoint": 7},
        {"end_session_endpoint": "http://idp.test/logout"},
    ],
)
def test_a_discovery_document_that_cannot_be_used_is_a_misconfiguration(provider, overrides):
    provider.discovery_overrides = overrides
    with pytest.raises(oidc.OidcError) as refused:
        oidc.provider(_settings())
    assert refused.value.code == "auth.oidc_misconfigured"


def test_a_provider_without_an_end_session_endpoint_has_no_logout_url(provider):
    provider.discovery_overrides = {"end_session_endpoint": None}
    assert oidc.logout_url(_settings(), "the-id-token") is None


def test_the_jwks_is_cached_and_kept_through_an_outage(provider, monkeypatch):
    settings = _settings()
    token = provider.id_token(nonce="n")
    assert oidc.validate_id_token(settings, token, "n")["sub"] == "sub-ada"
    assert oidc.validate_id_token(settings, token, "n")["sub"] == "sub-ada"
    assert provider.fetched("/certs") == 1
    monkeypatch.setattr(oidc, "_JWKS_TTL_S", 0)  # the cached copy is past its lifetime
    assert oidc.validate_id_token(settings, token, "n")["sub"] == "sub-ada"
    assert provider.fetched("/certs") == 2  # ... so it is fetched again
    provider.down = True
    assert oidc.validate_id_token(settings, token, "n")["sub"] == "sub-ada"  # ... or kept


def test_keys_the_provider_cannot_confirm_stop_verifying_after_an_hour(provider):
    """A key the provider withdrew (it was stolen) must not verify tokens for as long as
    the provider happens to be unreachable from here."""
    settings = _settings()
    token = provider.id_token(nonce="n")
    oidc.validate_id_token(settings, token, "n")
    provider.down = True
    _age(oidc._JWKS, 3600 - 60)
    assert oidc.validate_id_token(settings, token, "n")["sub"] == "sub-ada"
    _age(oidc._JWKS, 61)
    with pytest.raises(oidc.OidcError) as refused:
        oidc.validate_id_token(settings, token, "n")
    assert refused.value.code == "auth.oidc_unavailable"


def test_the_encryption_key_in_the_jwks_never_verifies_a_signature(provider):
    forged = oidc_fakes.FakeProvider(key=oidc_fakes._rsa_key("enc"), kid="enc-1")
    with pytest.raises(oidc.OidcError) as refused:
        oidc.validate_id_token(_settings(), forged.id_token(nonce="n"), "n")
    assert refused.value.code == "auth.oidc_invalid_token"


def test_pkce_challenge_is_the_rfc_7636_example():
    # RFC 7636 appendix B
    assert oidc.code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == (
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_a_new_transaction_is_unguessable_and_within_the_pkce_bounds():
    one, two = oidc.new_transaction("/v2/agents"), oidc.new_transaction(None)
    assert one.next_path == "/v2/agents" and two.next_path == "/"
    assert 43 <= len(one.verifier) <= 128
    assert len({one.state, two.state, one.nonce, two.nonce, one.verifier, two.verifier}) == 6


# ─── the transaction cookie ────────────────────────────────────────────────────


def test_the_transaction_cookie_round_trips_and_is_bound_to_the_session_secret():
    settings = _settings(session_secret="one-secret")
    tx = oidc.new_transaction("/v2/chat")
    cookie = auth._encode_transaction(tx, settings)
    assert auth._decode_transaction(cookie, settings) == tx
    for field in (tx.state, tx.nonce, tx.verifier):
        assert field not in cookie
    # another installation's (or a rotated) secret cannot open it
    assert auth._decode_transaction(cookie, _settings(session_secret="other-secret")) is None
    # and it is not the session-signing key in another role
    assert auth._decode(cookie, settings) is None
    flipped = cookie[:40] + ("A" if cookie[40] != "A" else "B") + cookie[41:]
    for junk in (None, "", "abc", cookie[:-8], flipped, "é"):
        assert auth._decode_transaction(junk, settings) is None


# ─── settings ──────────────────────────────────────────────────────────────────


def test_no_issuer_means_no_provider_and_needs_nothing_else():
    settings = Settings()
    assert settings.oidc_issuer == "" and not oidc.enabled(settings)
    assert settings.oidc_client_id == "launchpad-web"


def test_a_complete_configuration_is_accepted(pki):
    settings = _settings(oidc_ca_bundle=pki["ca"], oidc_issuer=f"  {ISSUER}  ")
    assert oidc.enabled(settings) and settings.oidc_issuer == ISSUER
    assert oidc.redirect_uri(settings) == f"{CONSOLE}/api/auth/oidc/callback"
    assert oidc.post_logout_redirect_uri(settings) == f"{CONSOLE}/"
    # the secret does not print
    assert CLIENT_SECRET not in repr(settings)


@pytest.mark.parametrize(
    ("overrides", "names"),
    [
        ({"oidc_issuer": "http://idp.test/realms/test"}, "https://"),
        ({"oidc_issuer": f"{ISSUER}/"}, "trailing slash"),
        ({"oidc_issuer": "idp.test"}, "https://"),
        ({"oidc_client_secret": None}, "oidc_client_secret"),
        ({"oidc_client_secret": ""}, "oidc_client_secret"),
        ({"oidc_client_id": " "}, "oidc_client_id"),
        ({"auth_password": None}, "auth_password"),
        ({"public_base_url": "http://console.test"}, "public_base_url"),
        ({"oidc_ca_bundle": "/nonexistent/ca.pem"}, "oidc_ca_bundle"),
    ],
)
def test_a_half_configured_provider_stops_the_start(overrides, names):
    with pytest.raises(ValidationError) as refused:
        _settings(**overrides)
    assert names in str(refused.value)


def test_the_session_lifetime_is_eight_hours_at_most():
    assert Settings().auth_session_ttl_seconds == auth.SESSION_TTL_SECONDS == 8 * 3600
    assert Settings(auth_session_ttl_seconds=900).auth_session_ttl_seconds == 900
    with pytest.raises(ValidationError):
        Settings(auth_session_ttl_seconds=8 * 3600 + 1)


# ─── the ID token a refresh is answered with ─────────────────────────────────────


def test_the_id_token_of_a_refresh_answer_is_verified_before_it_says_anything(provider):
    """`refreshed_claims`: the provider's word about the person NOW (their groups) — no
    nonce, no authentication to check; everything else is checked as for a sign-in's."""
    settings = _settings()

    def read(token, subject="sub-ada"):
        grant = oidc.AccessGrant(access_token="opaque", expires_in=900, id_token=token)
        return oidc.refreshed_claims(settings, grant, subject=subject)

    good = provider.id_token(drop=("nonce", "auth_time"), group_paths=["/launchpad-admins"])
    assert read(good)["group_paths"] == ["/launchpad-admins"]
    assert read(None) is None and read(good, subject=None) is None
    assert read(good, subject="sub-bob") is None  # another person's
    # signed by somebody else's key under the provider's key id
    forger = oidc_fakes.FakeProvider(key=oidc_fakes._rsa_key("somebody-else"), kid=provider.kid)
    assert read(forger.id_token(group_paths=["/launchpad-admins"])) is None
    assert read(provider.id_token(aud="another-client", azp="another-client")) is None
    assert read(provider.id_token(azp="another-client")) is None
    assert read(provider.id_token(exp=1_000_000_000)) is None
    assert read(provider.id_token(iss="https://elsewhere.example/realms/platform")) is None
    assert read(provider.access_token()) is None  # an access token is not an ID token
    assert read("not-a-token") is None


# ─── "the password was entered again, for this request" ─────────────────────────
#
# `require_new_authentication`: what stands between a console session and a `/v1` access
# credential once the browser has been sent to the provider. ASKED is the moment the
# request was made (this host's clock); the claims are a validated ID token's.

ASKED = 1_800_000_000.0


def _answered(auth_time, issued, now, *, seen=None, **settings):
    """The check on an answer whose token says `auth_time` / `iat`, read at `now`; `seen`
    is the latest authentication of the account the console knows (None: none)."""
    claims = {"sub": "sub-ada", "iat": issued}
    if auth_time is not oidc_fakes.ABSENT:
        claims["auth_time"] = auth_time
    taken: list[int] = []

    def claim(moment: int) -> bool:
        taken.append(moment)
        return seen is None or moment > seen

    result = oidc.require_new_authentication(
        _settings(**settings), claims, asked_at=ASKED, claim=claim, now=now)
    return result, taken


def test_a_password_entered_after_the_request_is_a_new_authentication():
    assert _answered(ASKED + 3, ASKED + 4, ASKED + 4.5) == (int(ASKED) + 3, [int(ASKED) + 3])
    # whole-second claims: asked at .95, typed at .99 (floor: the second BEFORE the
    # request), token issued two seconds on — still the answer to this request
    late = oidc.require_new_authentication(
        _settings(), {"auth_time": int(ASKED), "iat": int(ASKED) + 2},
        asked_at=ASKED + 0.95, claim=lambda moment: True, now=ASKED + 2.02)
    assert late == int(ASKED)


@pytest.mark.parametrize("auth_time, issued, now, why", [
    # (claims are whole seconds: what can be told apart is two seconds and more)
    (ASKED - 3, ASKED + 4, ASKED + 4.5, "entered three seconds before the request"),
    (ASKED - 20, ASKED + 1, ASKED + 1.2, "r6: within the old half-minute allowance"),
    (ASKED - 120, ASKED + 1, ASKED + 1.2, "the provider's session, two minutes old"),
    # a provider that stamps the token with the authentication's own time says nothing
    # with `iat - auth_time`: the comparison across the two clocks is what is left
    (ASKED - 60, ASKED - 60, ASKED + 4.5, "iat no later than the authentication"),
    (ASKED + 3, ASKED + 4, ASKED - 1, "read before it was asked"),
])
def test_an_authentication_older_than_the_request_is_refused_and_never_claimed(
        auth_time, issued, now, why):
    with pytest.raises(oidc.OidcError) as refused:
        _answered(auth_time, issued, now)
    assert refused.value.code == "auth.oidc_not_reauthenticated", why


def test_the_allowance_between_the_two_clocks_is_seconds_not_half_a_minute():
    assert oidc.REAUTH_CLOCK_LEEWAY_S <= 5 < oidc._CLOCK_LEEWAY_S


def test_an_authentication_the_console_has_seen_is_refused_however_recent():
    """Strictly later than the latest one recorded for the account — the provider's clock
    against itself, so there is no allowance at all."""
    for seen in (int(ASKED) + 3, int(ASKED) + 9):
        with pytest.raises(oidc.OidcError) as refused:
            _answered(ASKED + 3, ASKED + 4, ASKED + 4.5, seen=seen)
        assert refused.value.code == "auth.oidc_not_reauthenticated"
    assert _answered(ASKED + 3, ASKED + 4, ASKED + 4.5, seen=int(ASKED) + 2)[0] == ASKED + 3


@pytest.mark.parametrize("auth_time", [oidc_fakes.ABSENT, None, "just now", True, [1]])
def test_a_token_that_does_not_say_when_is_refused(auth_time):
    with pytest.raises(oidc.OidcError):
        _answered(auth_time, ASKED + 4, ASKED + 4.5)
    for issued in (None, "now", True):
        with pytest.raises(oidc.OidcError):
            _answered(ASKED + 3, issued, ASKED + 4.5)


def test_a_provider_that_never_promised_the_claim_is_believed_without_it():
    """`generic`: no `auth_time`, so nothing to check and nothing recorded — the missing
    capability the adapter announces. One that does send the claim is held to it."""
    assert _answered(oidc_fakes.ABSENT, ASKED + 4, ASKED + 4.5, oidc_provider="generic") == (
        None, [])
    with pytest.raises(oidc.OidcError):
        _answered(ASKED - 120, ASKED + 1, ASKED + 1.2, oidc_provider="generic")
