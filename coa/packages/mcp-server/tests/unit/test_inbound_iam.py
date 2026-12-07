# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""IAM inbound (``AGENTCORE_INBOUND_AUTH=iam``): where the MCP server reads the user's token from, and how it
calls the Context Manager runtime (SigV4, token in the forwarded header)."""

from __future__ import annotations

import json
import re
import time

import httpx
import jwt
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, ReadOnlyCredentials
from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER, inbound_auth_mode
from coa_mcp import server
from coa_mcp.auth.claims import ClaimsExtractionError
from coa_mcp.auth.inbound import inbound_authorization
from coa_mcp.clients import context_manager
from coa_mcp.clients.context_manager import RUNTIME_SESSION_HEADER, ContextManagerClient, ContextManagerError
from cryptography.hazmat.primitives.asymmetric import rsa

from .conftest import _TEST_AUDIENCE, _TEST_ISSUER, _TEST_KID, _jwk, create_test_token
from .test_server import _FakeRequest, _FakeRequestContext

pytestmark = pytest.mark.unit

REGION = "cn-northwest-1"
RUNTIME_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:111122223333:runtime/coa_dev_context_manager-AbCd1234"
ACCESS_KEY, SECRET_KEY, SESSION_TOKEN = "AKIDEXAMPLEMCPTEST", "mcp-test-secret", "mcp-test-session-token"  # noqa: S105
HEADER = FORWARDED_TOKEN_HEADER.lower()
GENERIC_MISCONFIGURATION = "Inbound authentication is misconfigured: token verification is not configured"


class _Ctx:
    """FastMCP context with arbitrary inbound request headers (lower-case keys, as Starlette exposes them)."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.request_context = _FakeRequestContext(_FakeRequest(headers))


@pytest.fixture
def iam(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
    monkeypatch.setattr(server.config, "auth_enabled", True)


class TestInboundAuthorization:
    def test_stock_mode_reads_authorization_and_ignores_the_forwarded_header(self, monkeypatch) -> None:
        for value in (None, "jwt", "JWT"):
            if value is None:
                monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
            else:
                monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", value)
            assert inbound_auth_mode() == "jwt"
            assert inbound_authorization({"authorization": "Bearer a.b.c", HEADER: "x.y.z"}) == "Bearer a.b.c"
            assert inbound_authorization({HEADER: "x.y.z"}) is None
            assert inbound_authorization({}) is None
            assert inbound_authorization(None) is None

    def test_iam_mode_reads_the_forwarded_header_and_ignores_authorization(self, iam: None) -> None:
        assert inbound_auth_mode() == "iam"
        assert inbound_authorization({HEADER: "x.y.z", "authorization": "AWS4-HMAC-SHA256 Credential=..."}) == (
            "Bearer x.y.z"
        )
        assert inbound_authorization({HEADER: "Bearer x.y.z"}) == "Bearer x.y.z"
        assert inbound_authorization({"authorization": "Bearer a.b.c"}) is None
        assert inbound_authorization({HEADER: "  "}) is None
        assert inbound_authorization({}) is None

    @pytest.mark.parametrize("value", ["off", "", "  "])
    def test_unknown_or_blank_mode_is_refused(self, monkeypatch, value) -> None:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", value)
        with pytest.raises(ValueError, match="AGENTCORE_INBOUND_AUTH"):
            inbound_authorization({"authorization": "Bearer a.b.c"})

    async def test_unset_mode_in_china_fails_every_tool_call(self, monkeypatch) -> None:
        # No mode stated where the default deployment is IAM inbound: nothing is read from either header.
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        monkeypatch.setattr(server.config, "auth_enabled", True)
        token = create_test_token(user_id="alice")
        for headers in ({"authorization": f"Bearer {token}"}, {HEADER: token}):
            with pytest.raises(ClaimsExtractionError):
                await server._resolve_caller_and_profile("sales", _Ctx(headers))
            with pytest.raises(ValueError):
                server._extract_bearer_token(_Ctx(headers))

    def test_header_name_is_the_agreed_one(self) -> None:
        assert FORWARDED_TOKEN_HEADER == "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token"


class TestAgainstTheSharedLibrarysSelfSignedProvider:
    """The MCP server's verifier with the shared library's real pieces: a provider behind a private CA
    (``coa_common.auth.testing.SelfSignedIdp``) trusted through ``resolve_oidc_ca_bundle``."""

    @pytest.fixture
    def provider(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        from coa_common.auth.testing import SelfSignedIdp
        from coa_mcp.auth import claims

        idp = SelfSignedIdp(tmp_path)
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
        monkeypatch.setenv("AWS_REGION", REGION)
        monkeypatch.setenv("JWT_ISSUER_URL", idp.issuer)
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web")
        monkeypatch.setenv("JWT_JWKS_URI", idp.jwks_uri)
        for name in ("COA_OIDC_CA_BUNDLE_PEM", "COA_OIDC_CA_BUNDLE_FILE", "COA_OIDC_INTERNAL_JWKS_DOMAINS"):
            monkeypatch.delenv(name, raising=False)
        claims._get_authorizer.cache_clear()
        yield idp
        claims._get_authorizer.cache_clear()
        idp.close()

    def test_with_the_ca_the_token_verifies_without_discovery(self, provider, monkeypatch) -> None:
        from coa_mcp.auth.claims import extract_caller_identity

        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", provider.ca_pem)
        caller = extract_caller_identity(inbound_authorization({HEADER: provider.token()}))
        assert (caller.user_id, caller.roles) == ("user-1", ["Admin"])
        assert provider.discovery_requests == 0

    def test_without_the_ca_every_token_is_refused(self, provider) -> None:
        from coa_mcp.auth.claims import extract_caller_identity

        with pytest.raises(Exception) as refusal:  # noqa: B017, PT011 - the library's TLS error, never an identity
            extract_caller_identity(inbound_authorization({HEADER: provider.token()}))
        assert not isinstance(refusal.value, AssertionError)

    @pytest.mark.parametrize(
        "settings",
        [
            {"COA_OIDC_CA_BUNDLE_PEM": "not a certificate"},
            {"JWT_JWKS_URI": "http://203.0.113.10:8081/idp/realms/coa/protocol/openid-connect/certs"},
            {"JWT_JWKS_URI": "http://idp.coa-dev.local:8081/idp/realms/coa/protocol/openid-connect/certs"},
        ],
        ids=["unusable-ca", "plain-http-public-address", "plain-http-undeclared-name"],
    )
    def test_unusable_trust_settings_refuse_every_token_without_a_fetch(self, provider, monkeypatch, settings) -> None:
        from coa_mcp.auth.claims import extract_caller_identity

        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(ClaimsExtractionError, match="misconfigured") as refusal:
            extract_caller_identity(inbound_authorization({HEADER: provider.token()}))
        assert sum(provider.requests.values()) == 0
        assert str(refusal.value) == GENERIC_MISCONFIGURATION

    @pytest.mark.parametrize("region", ["cn-northwest-1", "us-east-1"])
    @pytest.mark.parametrize(
        ("settings", "secrets"),
        [
            (
                {"JWT_JWKS_URI": "http://idp.public.example:8081/certs"},
                ["idp.public.example", "COA_OIDC_INTERNAL_JWKS_DOMAINS", "jwks_uri"],
            ),
            (
                {"COA_OIDC_CA_BUNDLE_FILE": "/etc/coa/private/ca-does-not-exist.pem"},
                ["/etc/coa", "COA_OIDC_CA_BUNDLE_FILE", "ca-does-not-exist"],
            ),
            ({"COA_OIDC_CA_BUNDLE_PEM": "not a certificate"}, ["COA_OIDC_CA_BUNDLE_PEM", "PEM"]),
            ({"JWT_CLIENT_ID": " , "}, ["JWT_CLIENT_ID", "AGENTCORE_INBOUND_AUTH"]),
        ],
        ids=["jwks-host", "ca-file-path", "ca-pem", "no-audience"],
    )
    async def test_a_misconfigured_verifier_tells_the_mcp_client_nothing_about_the_configuration(
        self, provider, monkeypatch, caplog, region: str, settings: dict[str, str], secrets: list[str]
    ) -> None:
        """The message of this error is what a tool call returns to the client (server.py re-raises it)."""
        monkeypatch.setenv("AWS_REGION", region)
        monkeypatch.setattr(server.config, "auth_enabled", True)
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(ClaimsExtractionError) as refusal:
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: provider.token()}))
        assert str(refusal.value) == GENERIC_MISCONFIGURATION
        for secret in secrets:
            assert secret not in str(refusal.value)
        assert sum(provider.requests.values()) == 0


class TestUserInNoGroup:
    """A self-hosted Keycloak omits the ``groups`` claim altogether for a user in no group."""

    @staticmethod
    def _token_without_groups() -> str:
        from .conftest import _private_key

        claims = {
            "sub": "alice",
            "email": "alice@example.com",
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(time.time()) + 600,
        }
        return jwt.encode(claims, _private_key, algorithm="RS256", headers={"kid": _TEST_KID})

    @pytest.mark.parametrize("mode", ["iam", "jwt"])
    def test_the_caller_is_identified_with_no_roles(self, monkeypatch, mode: str) -> None:
        from coa_mcp.auth.claims import extract_caller_identity

        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", mode)
        token = self._token_without_groups()
        headers = {HEADER: token} if mode == "iam" else {"authorization": f"Bearer {token}"}
        caller = extract_caller_identity(inbound_authorization(headers))
        assert (caller.user_id, caller.email, caller.roles, caller.namespaces) == ("alice", "alice@example.com", [], [])
        assert "groups" not in caller.raw_claims

    async def test_a_tool_call_resolves_the_caller_and_asks_for_a_grant_without_roles(
        self, iam: None, monkeypatch
    ) -> None:
        from types import SimpleNamespace

        seen = {}

        async def fake_grant(caller, namespace_id, *, cedar_action=None):
            seen["roles"] = caller.roles
            return SimpleNamespace(to_profile_dict=lambda: {"namespace": namespace_id})

        monkeypatch.setattr(server, "resolve_grant", fake_grant)
        caller, profile = await server._resolve_caller_and_profile(
            "sales", _Ctx({HEADER: self._token_without_groups()})
        )
        assert caller.user_id == "alice" and seen == {"roles": []}
        assert profile["userId"] == "alice@example.com"


class TestServerIdentityUnderIamInbound:
    @pytest.fixture(autouse=True)
    def _grants(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        async def fake_grant(caller, namespace_id, *, cedar_action=None):
            return SimpleNamespace(to_profile_dict=lambda: {"namespace": namespace_id})

        monkeypatch.setattr(server, "resolve_grant", fake_grant)

    async def test_verified_forwarded_token_identifies_the_caller(self, iam: None) -> None:
        token = create_test_token(user_id="alice", roles=["viewer"], email="alice@example.com")
        caller, profile = await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))
        assert caller.user_id == "alice" and caller.roles == ["viewer"]
        assert profile["userId"] == "alice@example.com"
        assert server._extract_bearer_token(_Ctx({HEADER: token})) == token

    async def test_a_verified_token_without_an_address_is_refused(self, iam: None) -> None:
        """An account without an address is an application nobody approved: no tool call under its token."""
        from coa_mcp.auth.claims import ClaimsExtractionError

        token = create_test_token(user_id="applicant", roles=["viewer"])  # verifies; names no e-mail
        with pytest.raises(ClaimsExtractionError, match="names no e-mail address"):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))

    async def test_a_token_whose_address_the_issuer_calls_unverified_is_refused(self, iam: None) -> None:
        """An address nobody vouched for is not who COA grants access to: ``email_verified: false`` is refused."""
        from coa_mcp.auth.claims import ClaimsExtractionError

        token = create_test_token(user_id="alice", roles=["viewer"], email="alice@example.com", email_verified=False)
        with pytest.raises(ClaimsExtractionError, match="e-mail address is not verified"):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))

    @pytest.mark.parametrize("verified", [True, None])
    async def test_a_verified_address_and_an_issuer_that_does_not_say_are_taken(self, iam: None, verified) -> None:
        # ``None``: the claim is absent - another issuer's way of saying nothing, not "unverified".
        token = create_test_token(user_id="alice", roles=["viewer"], email="alice@example.com", email_verified=verified)
        caller, profile = await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))
        assert (caller.user_id, profile["userId"]) == ("alice", "alice@example.com")

    @pytest.mark.parametrize("email", ["", "   "])
    async def test_a_blank_address_is_no_address(self, iam: None, email: str) -> None:
        from coa_mcp.auth.claims import ClaimsExtractionError

        token = create_test_token(user_id="applicant", roles=["viewer"], email=email, email_verified=True)
        with pytest.raises(ClaimsExtractionError, match="names no e-mail address"):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))

    async def test_stock_mode_does_not_look_at_the_address_at_all(self, monkeypatch) -> None:
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setattr(server.config, "auth_enabled", True)
        token = create_test_token(user_id="alice", email="alice@example.com", email_verified=False)
        caller, _ = await server._resolve_caller_and_profile("sales", _Ctx({"authorization": f"Bearer {token}"}))
        assert caller.user_id == "alice"

    async def test_forged_forwarded_token_is_rejected(self, iam: None) -> None:
        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = jwt.encode(
            {
                "sub": "attacker",
                "groups": ["admin"],
                "iss": _TEST_ISSUER,
                "aud": _TEST_AUDIENCE,
                "exp": int(time.time()) + 3600,
            },
            attacker_key,
            algorithm="RS256",
            headers={"kid": _TEST_KID},
        )
        with pytest.raises(ClaimsExtractionError, match="JWT verification failed"):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: forged}))

    @pytest.mark.parametrize(
        "exp_offset,issuer,audience",
        [
            (-600, _TEST_ISSUER, _TEST_AUDIENCE),
            (600, "https://evil.example", _TEST_AUDIENCE),
            (600, _TEST_ISSUER, "other"),
        ],
    )
    async def test_expired_or_foreign_tokens_are_rejected(self, iam: None, exp_offset, issuer, audience) -> None:
        token = create_test_token(exp_offset=exp_offset, issuer=issuer, audience=audience)
        with pytest.raises(ClaimsExtractionError):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))

    async def test_no_forwarded_token_is_rejected_even_with_a_valid_bearer_in_authorization(self, iam: None) -> None:
        token = create_test_token(user_id="alice")
        with pytest.raises(ClaimsExtractionError, match="Missing Authorization header"):
            await server._resolve_caller_and_profile("sales", _Ctx({"authorization": f"Bearer {token}"}))
        with pytest.raises(ValueError, match="Bearer token extraction failed"):
            server._extract_bearer_token(_Ctx({"authorization": f"Bearer {token}"}))

    async def test_stock_mode_ignores_the_forwarded_header(self, monkeypatch) -> None:
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setattr(server.config, "auth_enabled", True)
        token = create_test_token(user_id="alice")
        with pytest.raises(ClaimsExtractionError, match="Missing Authorization header"):
            await server._resolve_caller_and_profile("sales", _Ctx({HEADER: token}))
        # Outside IAM inbound the caller is keyed by "sub": this token names no e-mail and is taken.
        caller, _ = await server._resolve_caller_and_profile("sales", _Ctx({"authorization": f"Bearer {token}"}))
        assert caller.user_id == "alice" and caller.email == ""


_AUTH_RE = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/\d{8}/(?P<region>[\w-]+)/(?P<service>[\w-]+)/aws4_request, "
    r"SignedHeaders=(?P<signed>[\w;-]+), Signature=(?P<signature>[0-9a-f]{64})"
)


def _signature_problem(request: httpx.Request) -> str | None:
    """Recompute the SigV4 signature of the request exactly as it went on the wire."""
    match = _AUTH_RE.fullmatch(request.headers.get("authorization", ""))
    if match is None:
        return "not a SigV4 Authorization header"
    if (match["key"], match["region"], match["service"]) != (ACCESS_KEY, REGION, "bedrock-agentcore"):
        return "wrong credential scope"
    signed = match["signed"].split(";")
    for required in ("host", "x-amz-date", "x-amz-security-token", HEADER, "content-type"):
        if required not in signed:
            return f"{required} is not signed"
    raw_target = request.url.raw_path.decode("ascii")
    rebuilt = AWSRequest(
        method=request.method,
        url=f"https://{request.headers['host']}{raw_target}",
        data=request.content,
        headers={name: request.headers[name] for name in signed if name != "host"},
    )
    rebuilt.context["timestamp"] = request.headers["x-amz-date"]
    auth = SigV4Auth(Credentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN), "bedrock-agentcore", REGION)
    expected = auth.signature(auth.string_to_sign(rebuilt, auth.canonical_request(rebuilt)), rebuilt)
    return None if expected == match["signature"] else "signature mismatch"


class TestContextManagerInvocationUnderIamInbound:
    @pytest.fixture
    def wire(self, iam: None, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
        """A client whose HTTP transport is a local function: requests are captured exactly as serialized."""
        monkeypatch.setattr(
            context_manager, "current_credentials", lambda: ReadOnlyCredentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN)
        )
        monkeypatch.setattr(context_manager, "_CONFLICT_RETRY_DELAYS_S", (0.0,))
        seen: list[httpx.Request] = []
        self.responses: list[httpx.Response] = []
        self.require_signature = True

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            problem = _signature_problem(request) if self.require_signature else None
            if problem:
                return httpx.Response(403, json={"message": problem})
            if self.responses:
                return self.responses.pop(0)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=b'data: {"answer": "ok"}\n\n'
            )

        self.client = ContextManagerClient(runtime_arn=RUNTIME_ARN, region=REGION)
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return seen

    async def test_request_is_sigv4_signed_and_carries_the_token_in_the_forwarded_header(self, wire) -> None:
        result = await self.client.invoke(
            {"query": "q", "namespace": "ns"}, "user.id.token", runtime_session_id="s" * 40
        )
        assert result == {"answer": "ok"}  # the fake answers 200 only if the signature verifies
        (request,) = wire
        assert request.headers[HEADER] == "user.id.token"
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert "Bearer" not in request.headers["authorization"]
        assert request.headers[RUNTIME_SESSION_HEADER] == "s" * 40
        assert request.headers["x-amz-security-token"] == SESSION_TOKEN
        assert json.loads(request.content) == {"query": "q", "namespace": "ns"}
        assert request.url.raw_path.decode() == (
            "/runtimes/" + RUNTIME_ARN.replace(":", "%3A").replace("/", "%2F") + "/invocations?qualifier=DEFAULT"
        )
        assert request.url.host == f"bedrock-agentcore.{REGION}.amazonaws.com.cn"

    async def test_each_retry_is_signed_afresh(self, wire) -> None:
        self.responses.append(httpx.Response(409, json={"message": "RetryableConflictException: please retry"}))
        assert await self.client.invoke({"query": "q"}, "user.id.token") == {"answer": "ok"}
        assert len(wire) == 2
        assert all(_signature_problem(request) is None for request in wire)

    async def test_missing_credentials_fail_the_call_without_sending_anything(self, wire, monkeypatch) -> None:
        def no_credentials():
            raise RuntimeError("No AWS credentials available")

        monkeypatch.setattr(context_manager, "current_credentials", no_credentials)
        with pytest.raises(ContextManagerError) as caught:
            await self.client.invoke({"query": "q"}, "user.id.token")
        assert caught.value.status_code == 502 and wire == []

    async def test_stock_mode_sends_the_bearer_token_unsigned(self, wire, monkeypatch) -> None:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "jwt")
        self.require_signature = False
        await self.client.invoke({"query": "q"}, "user.id.token", runtime_session_id="s" * 40)
        (request,) = wire
        assert request.headers["authorization"] == "Bearer user.id.token"
        assert HEADER not in request.headers and "x-amz-date" not in request.headers
        assert request.content == b'{"query":"q"}'  # httpx's own JSON encoding


class TestAudienceIsMandatoryUnderIamInbound:
    """With IAM inbound the MCP server's audience check is the only one; it cannot be left unconfigured."""

    @staticmethod
    def _token_for(audience: str) -> str:
        return create_test_token(user_id="alice", roles=["analysts"], audience=audience, email="alice@example.com")

    @pytest.mark.parametrize("value", [None, "", "  ", ","])
    def test_missing_audience_refuses_every_token(self, iam: None, monkeypatch, value) -> None:
        from coa_mcp.auth import claims

        if value is None:
            monkeypatch.delenv("JWT_CLIENT_ID", raising=False)
        else:
            monkeypatch.setenv("JWT_CLIENT_ID", value)
        claims._get_authorizer.cache_clear()
        try:
            for audience in ("admin-cli", _TEST_AUDIENCE):
                with pytest.raises(ClaimsExtractionError, match="token verification is not configured"):
                    claims.extract_caller_identity(f"Bearer {self._token_for(audience)}")
        finally:
            claims._get_authorizer.cache_clear()

    def test_a_token_issued_for_another_client_is_refused(self, iam: None) -> None:
        from coa_mcp.auth import claims

        with pytest.raises(ClaimsExtractionError, match="[Aa]udience"):
            claims.extract_caller_identity(f"Bearer {self._token_for('admin-cli')}")

    def test_several_audiences_may_be_listed(self, iam: None, monkeypatch) -> None:
        from coa_mcp.auth import claims

        monkeypatch.setenv("JWT_CLIENT_ID", f"other-client, {_TEST_AUDIENCE}")
        claims._get_authorizer.cache_clear()
        authorizer = claims._get_authorizer()
        monkeypatch.setattr(authorizer, "_get_jwks", lambda: {"keys": [_jwk()]})
        try:
            assert claims.extract_caller_identity(f"Bearer {self._token_for(_TEST_AUDIENCE)}").user_id == "alice"
            with pytest.raises(ClaimsExtractionError):
                claims.extract_caller_identity(f"Bearer {self._token_for('admin-cli')}")
        finally:
            claims._get_authorizer.cache_clear()

    def test_stock_mode_keeps_the_stock_rule(self, monkeypatch) -> None:
        # Behind the JWT authorizer an unset JWT_CLIENT_ID means "no audience check here".
        from coa_mcp.auth import claims

        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.delenv("JWT_CLIENT_ID", raising=False)
        claims._get_authorizer.cache_clear()
        authorizer = claims._get_authorizer()
        monkeypatch.setattr(authorizer, "_get_jwks", lambda: {"keys": [_jwk()]})
        try:
            assert claims.extract_caller_identity(f"Bearer {self._token_for('admin-cli')}").user_id == "alice"
        finally:
            claims._get_authorizer.cache_clear()
