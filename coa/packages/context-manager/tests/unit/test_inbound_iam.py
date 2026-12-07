# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""IAM inbound (``AGENTCORE_INBOUND_AUTH=iam``): the serve runtime verifies the forwarded user token itself."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
import requests
from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER
from coa_serve import auth, identity
from coa_serve.auth import InboundIdentityError, TokenClaims
from cryptography.hazmat.primitives.asymmetric import rsa

pytestmark = pytest.mark.unit

ISSUER = "https://203.0.113.10:8443/idp/realms/coa"
JWKS_URI = "http://idp.coa-dev.local:8081/idp/realms/coa/protocol/openid-connect/certs"
CLIENT_ID = "coa-web"
KID = "key-1"

_IDP_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(key=_IDP_KEY, *, alg: str = "RS256", kid: str | None = KID, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "user-123",
        "email": "analyst@example.com",
        "groups": ["Admin", "analysts"],
        "iat": now,
        "exp": now + 3600,
    }
    for name, value in overrides.items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid} if kid else {})


def _context(headers: dict[str, str] | None) -> SimpleNamespace:
    return SimpleNamespace(request_headers=headers)


class _Jwks:
    """Stands in for the identity provider's JWKS endpoint; counts fetches."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail = False

    def get(self, url: str, **_kwargs: Any) -> Any:
        self.calls.append(url)
        if self.fail:
            raise requests.ConnectionError(f"cannot reach {url}")
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_IDP_KEY.public_key()))
        body = {"keys": [{**jwk, "kid": KID, "use": "sig", "alg": "RS256"}]}
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: body)


@pytest.fixture
def jwks(monkeypatch: pytest.MonkeyPatch) -> _Jwks:
    endpoint = _Jwks()
    monkeypatch.setattr("coa_common.auth.token_authorizer.requests.get", endpoint.get)
    return endpoint


@pytest.fixture
def iam_mode(monkeypatch: pytest.MonkeyPatch, jwks: _Jwks) -> _Jwks:
    monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
    monkeypatch.setenv("JWT_ISSUER_URL", ISSUER)
    monkeypatch.setenv("JWT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("JWT_JWKS_URI", JWKS_URI)
    # The shared library accepts a plain-http JWKS URL on a host name only under a declared internal domain.
    monkeypatch.setenv("COA_OIDC_INTERNAL_JWKS_DOMAINS", "coa-dev.local")
    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    auth._get_authorizer.cache_clear()
    yield jwks
    auth._get_authorizer.cache_clear()


class TestForwardedTokenIsVerified:
    def test_valid_token_yields_the_same_identity_as_the_stock_path(self, iam_mode: _Jwks) -> None:
        token = _token()
        claims = TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: token}))
        assert claims == TokenClaims(user_id="user-123", email="analyst@example.com", groups=["Admin", "analysts"])
        # Same result as decoding the same token the stock way.
        assert claims == TokenClaims._from_auth_header(f"Bearer {token}")

    def test_header_name_is_matched_case_insensitively(self, iam_mode: _Jwks) -> None:
        # AgentCore hands custom headers over in lower case.
        claims = TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER.lower(): _token()}))
        assert claims.user_id == "user-123"

    def test_a_bearer_prefix_in_the_header_is_tolerated(self, iam_mode: _Jwks) -> None:
        claims = TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: f"Bearer {_token()}"}))
        assert claims.user_id == "user-123"

    def test_keys_come_from_the_configured_jwks_uri_and_are_cached(self, iam_mode: _Jwks) -> None:
        for _ in range(3):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token()}))
        assert iam_mode.calls == [JWKS_URI]  # no discovery through the public entry, one fetch

    def test_a_token_with_the_delegated_audience_is_marked_as_handed_on(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A user's access token that a service MCP runtime verified and forwarded carries the delegated audience."""
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web,coa-mcp-service,coa-mcp-delegated")
        monkeypatch.setenv("COA_DELEGATED_AUDIENCE", "coa-mcp-delegated")
        auth._get_authorizer.cache_clear()

        def claims_of(**overrides: Any) -> TokenClaims:
            return TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token(**overrides)}))

        handed_on = claims_of(aud="coa-mcp-delegated", azp="launchpad-web", groups=["launchpad-users"])
        assert handed_on == TokenClaims(
            user_id="user-123", email="analyst@example.com", groups=["launchpad-users"], delegated=True
        )
        assert claims_of(aud=["account", "coa-mcp-delegated"]).delegated is True
        # The web app's ID token and a service identity's own token are not.
        assert claims_of(aud="coa-web").delegated is False
        assert claims_of(aud="coa-mcp-service").delegated is False
        assert claims_of(aud=["coa-web", "coa-mcp-service"]).delegated is False

    def test_without_the_setting_no_token_is_taken_for_a_delegated_one(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web,coa-mcp-delegated")
        monkeypatch.delenv("COA_DELEGATED_AUDIENCE", raising=False)
        auth._get_authorizer.cache_clear()
        token = _token(aud="coa-mcp-delegated")
        assert TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: token})).delegated is False
        monkeypatch.setenv("COA_DELEGATED_AUDIENCE", "  ")
        assert TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: token})).delegated is False

    def test_the_delegated_audience_is_refused_unless_this_runtime_lists_it(self, iam_mode: _Jwks) -> None:
        # The default of the fixture: coa-web only, as on every verifier but serve behind a service runtime.
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token(aud="coa-mcp-delegated")}))

    def test_each_request_is_identified_by_its_own_token(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two users whose calls alternate on one serve process: nothing of one request's identity is kept."""
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web,coa-mcp-delegated")
        monkeypatch.setenv("COA_DELEGATED_AUDIENCE", "coa-mcp-delegated")
        auth._get_authorizer.cache_clear()
        first = _context({FORWARDED_TOKEN_HEADER: _token(aud="coa-mcp-delegated", groups=["launchpad-users"])})
        second = _context(
            {
                FORWARDED_TOKEN_HEADER: _token(
                    aud="coa-mcp-delegated", sub="user-456", email="steward@example.com", groups=["Admin"]
                )
            }
        )
        seen = [identity.extract_jwt_identity(context) for context in (first, second, first, second)]
        assert (
            seen
            == [
                ("user-123", "analyst@example.com", ["launchpad-users"]),
                ("user-456", "steward@example.com", ["Admin"]),
            ]
            * 2
        )

    def test_several_audiences_may_be_configured(self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web, coa-mcp")
        auth._get_authorizer.cache_clear()
        assert TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token(aud="coa-mcp")}))

    @pytest.mark.parametrize(
        "token_kwargs",
        [
            {"key": _ATTACKER_KEY},
            {"key": _ATTACKER_KEY, "sub": "victim", "email": "admin@example.com", "groups": ["Admin"]},
            {"exp": int(time.time()) - 300},
            {"iss": "https://evil.example/idp/realms/coa"},
            {"iss": ISSUER + "/"},
            {"aud": "another-client"},
            {"aud": None},
            {"kid": None},
            {"kid": "unknown"},
            {"sub": None},
        ],
        ids=[
            "forged-signature",
            "forged-admin",
            "expired",
            "wrong-issuer",
            "issuer-trailing-slash",
            "wrong-audience",
            "no-audience",
            "no-kid",
            "unknown-kid",
            "no-subject",
        ],
    )
    def test_invalid_tokens_are_refused(self, iam_mode: _Jwks, token_kwargs: dict) -> None:
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token(**token_kwargs)}))

    def test_unsigned_token_is_refused(self, iam_mode: _Jwks) -> None:
        unsigned = jwt.encode({"sub": "user-123", "iss": ISSUER, "aud": CLIENT_ID}, None, algorithm="none")
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: unsigned}))

    def test_hmac_signed_token_is_refused(self, iam_mode: _Jwks) -> None:
        # What the stock path accepts without looking (AgentCore has verified it there) must not pass here.
        forged = jwt.encode({"sub": "admin", "iss": ISSUER, "aud": CLIENT_ID}, "secret", algorithm="HS256")
        assert TokenClaims._from_auth_header(f"Bearer {forged}") is not None
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: forged}))

    @pytest.mark.parametrize(
        "headers",
        [None, {}, {FORWARDED_TOKEN_HEADER: ""}, {FORWARDED_TOKEN_HEADER: "   "}, {"x-other": "value"}],
    )
    def test_missing_token_is_refused(self, iam_mode: _Jwks, headers: dict | None) -> None:
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context(headers))
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(None)

    def test_authorization_header_is_not_an_identity_under_iam_inbound(self, iam_mode: _Jwks) -> None:
        # Under IAM inbound, Authorization carries the caller's SigV4 signature (and is not allow-listed).
        # A bearer token there, valid or not, must not be used.
        with pytest.raises(InboundIdentityError):
            TokenClaims.from_request_context(_context({"Authorization": f"Bearer {_token()}"}))

    def test_identity_provider_unreachable_refuses_without_leaking_the_address(self, iam_mode: _Jwks) -> None:
        iam_mode.fail = True
        with pytest.raises(InboundIdentityError) as caught:
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token()}))
        assert "idp.coa-dev.local" not in str(caught.value)

    @pytest.mark.parametrize("missing", ["JWT_ISSUER_URL", "JWT_CLIENT_ID"])
    def test_missing_verifier_settings_refuse_every_request(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        monkeypatch.delenv(missing)
        auth._get_authorizer.cache_clear()
        with pytest.raises(InboundIdentityError, match="not configured"):
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: _token()}))

    def test_error_messages_never_contain_the_token(self, iam_mode: _Jwks) -> None:
        token = _token(key=_ATTACKER_KEY)
        with pytest.raises(InboundIdentityError) as caught:
            TokenClaims.from_request_context(_context({FORWARDED_TOKEN_HEADER: token}))
        assert token not in str(caught.value) and token.split(".")[1] not in str(caught.value)


class TestIdentityResolutionUnderIamInbound:
    def test_extract_returns_the_verified_identity(self, iam_mode: _Jwks) -> None:
        context = _context({FORWARDED_TOKEN_HEADER: _token()})
        assert identity.extract_jwt_identity(context) == ("user-123", "analyst@example.com", ["Admin", "analysts"])

    @pytest.mark.parametrize(
        "context", [None, _context(None), _context({}), _context({FORWARDED_TOKEN_HEADER: "x.y.z"})]
    )
    def test_extract_raises_instead_of_returning_an_empty_identity(self, iam_mode: _Jwks, context: Any) -> None:
        # The stock path returns ("", "", []) here and the entrypoint then falls back to the request body.
        with pytest.raises(InboundIdentityError):
            identity.extract_jwt_identity(context)

    @pytest.mark.parametrize("claims", [None, TokenClaims(user_id="")])
    def test_extract_never_returns_an_empty_identity_whatever_the_parser_returns(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch, claims: TokenClaims | None
    ) -> None:
        # Second line of defence: should the parser ever come back without an identity, do not continue.
        monkeypatch.setattr(TokenClaims, "from_request_context", classmethod(lambda cls, context: claims))
        with pytest.raises(InboundIdentityError):
            identity.extract_jwt_identity(_context({FORWARDED_TOKEN_HEADER: _token()}))

    def test_body_profile_is_never_an_identity(self, iam_mode: _Jwks) -> None:
        spoof = {"profile": {"userId": "admin@example.com", "email": "admin@example.com", "groups": ["Admin"]}}
        assert identity.resolve_user_id(spoof, "", "") == ""
        assert identity.resolve_principal(spoof["profile"], "", "", []) == ("", [])
        # With a verified identity the body still cannot add groups or change the user.
        assert identity.resolve_principal(spoof["profile"], "user-123", "analyst@example.com", ["analysts"]) == (
            "user-123",
            ["analysts"],
        )
        assert identity.resolve_user_id(spoof, "user-123", "analyst@example.com") == "user-123"

    @pytest.mark.parametrize("value", ["none", "", "  "])
    def test_an_unknown_or_blank_mode_refuses_rather_than_guessing(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", value)
        with pytest.raises(InboundIdentityError):
            identity.extract_jwt_identity(_context({"Authorization": f"Bearer {_token()}"}))

    def test_an_unset_mode_in_china_refuses_and_the_body_is_not_an_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The hole this closes: IAM authorizer, variable forgotten -> jwt mode -> request-body fallback.
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        spoof = {"profile": {"userId": "admin@example.com", "groups": ["Admin"]}}
        for context in (None, _context(None), _context({}), _context({"Authorization": f"Bearer {_token()}"})):
            with pytest.raises(InboundIdentityError):
                identity.extract_jwt_identity(context)
        with pytest.raises(InboundIdentityError):
            identity.resolve_user_id(spoof, "", "")
        with pytest.raises(InboundIdentityError):
            identity.resolve_principal(spoof["profile"], "", "", [])

    def test_an_unset_mode_outside_china_is_the_stock_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        assert identity.extract_jwt_identity(None) == ("", "", [])
        assert identity.resolve_user_id({"profile": {"userId": "internal"}}, "", "") == "internal"


class TestStockModeIsUnchanged:
    """``jwt`` (unset or explicit): the stock behaviour, including the forwarded header being ignored."""

    @pytest.fixture(params=[None, "jwt", "JWT"])
    def jwt_mode(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, jwks: _Jwks) -> _Jwks:
        if request.param is None:
            monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        else:
            monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", request.param)
        return jwks

    def test_authorization_header_is_decoded_without_verification_or_network(self, jwt_mode: _Jwks) -> None:
        token = jwt.encode({"sub": "user-abc", "email": "u@x.com", "groups": ["g"]}, "secret", algorithm="HS256")
        context = _context({"authorization": f"Bearer {token}"})
        assert identity.extract_jwt_identity(context) == ("user-abc", "u@x.com", ["g"])
        assert jwt_mode.calls == []

    def test_forwarded_header_in_stock_mode_is_refused(self, jwt_mode: _Jwks) -> None:
        # The header reaches the container only if the allow-list was set up for IAM inbound. Then AgentCore
        # has verified no user, and continuing would end in the request-body fallback: refuse instead.
        spoof_body = {"profile": {"userId": "admin@example.com", "groups": ["Admin"]}}
        for headers in (
            {FORWARDED_TOKEN_HEADER: _token()},
            {FORWARDED_TOKEN_HEADER.lower(): "anything"},
            {FORWARDED_TOKEN_HEADER: _token(), "Authorization": "Bearer " + _token()},
        ):
            with pytest.raises(InboundIdentityError, match="misconfigured"):
                TokenClaims.from_request_context(_context(headers))
            with pytest.raises(InboundIdentityError):
                identity.extract_jwt_identity(_context(headers))
        # Without the header the stock fallback applies.
        assert identity.resolve_user_id(spoof_body, "", "") == "admin@example.com"
        assert jwt_mode.calls == []

    def test_body_fallback_still_applies_without_a_token(self, jwt_mode: _Jwks) -> None:
        assert identity.extract_jwt_identity(None) == ("", "", [])
        assert identity.resolve_user_id({"profile": {"userId": "internal"}}, "", "") == "internal"
        profile = {"userId": "internal", "groups": "a, b"}
        assert identity.resolve_principal(profile, "", "", []) == ("internal", ["a", "b"])


SPOOF = {"userId": "victim@example.com", "email": "victim@example.com", "groups": ["Admin"]}

_NO_SUB = jwt.encode({"email": "u@x.com"}, "secret", algorithm="HS256")
_DECODABLE = jwt.encode({"sub": "user-abc", "email": "u@x.com", "groups": ["g"]}, "secret", algorithm="HS256")

# An AgentCore context that carries no usable identity: the header is absent, or is not a bearer JWT with a subject.
NO_IDENTITY_HEADERS = {
    "no-headers": None,
    "empty": {},
    "other-header": {"x-other": "1"},
    "empty-authorization": {"authorization": ""},
    "none-authorization": {"Authorization": None},
    "sigv4-authorization": {"Authorization": "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261127/x/y/aws4_request"},
    "basic-authorization": {"Authorization": "Basic YWJjOmRlZg=="},
    "bearer-garbage": {"Authorization": "Bearer garbage"},
    "bearer-empty": {"Authorization": "Bearer "},
    "jwt-without-sub": {"Authorization": f"Bearer {_NO_SUB}"},
}


def _sdk_context(headers: dict[str, str] | None = None):
    """The object the AgentCore SDK server hands to the entrypoint."""
    from bedrock_agentcore.runtime.context import RequestContext

    return RequestContext(session_id="s-1", request_headers=headers)


def _mock_entrypoint(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import AsyncMock, MagicMock

    from coa_serve import main

    orchestrator, sessions = MagicMock(), MagicMock()
    sessions.list_sessions = AsyncMock(return_value=([], None))
    monkeypatch.setattr(main, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(main, "_orchestrator", orchestrator)
    monkeypatch.setattr(main, "_session_metadata", sessions)
    monkeypatch.setattr(main, "_sources_registry", None)
    return main, orchestrator, sessions


class TestCommercialPartitionKeepsTheStockMatrix:
    """``aws`` partition, ``jwt`` mode (unset or explicit): exactly the v0.3.11 behaviour for an absent, an
    unusable and a valid ``Authorization`` header, with and without a request context - including the body
    fallback when a context is present without identity, which is what a local run of the server produces.
    """

    @pytest.fixture(params=[None, "jwt"])
    def stock(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, jwks: _Jwks) -> None:
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        if request.param is None:
            monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        else:
            monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", request.param)

    @pytest.mark.parametrize("headers", NO_IDENTITY_HEADERS.values(), ids=NO_IDENTITY_HEADERS.keys())
    @pytest.mark.parametrize("make_context", [_context, _sdk_context], ids=["plain", "sdk"])
    def test_context_without_identity_falls_back_to_the_body_as_in_v0_3_11(
        self, stock: None, make_context, headers: dict | None
    ) -> None:
        if make_context is _sdk_context and headers is not None and None in headers.values():
            pytest.skip("the SDK model only carries string header values")
        context = make_context(headers)
        assert identity.extract_jwt_identity(context) == ("", "", [])
        assert identity.resolve_user_id({"profile": SPOOF}, "", "") == "victim@example.com"
        assert identity.resolve_principal(SPOOF, "", "", []) == ("victim@example.com", ["Admin"])

    def test_context_object_without_a_headers_attribute_yields_no_identity(self, stock: None) -> None:
        assert identity.extract_jwt_identity(SimpleNamespace(session_id="s-1")) == ("", "", [])

    def test_no_context_at_all_falls_back_to_the_body(self, stock: None) -> None:
        assert identity.extract_jwt_identity(None) == ("", "", [])
        assert identity.resolve_user_id({"profile": SPOOF}, "", "") == "victim@example.com"

    def test_a_bearer_jwt_is_decoded_and_wins_over_the_body(self, stock: None) -> None:
        for name in ("authorization", "Authorization"):
            for make_context in (_context, _sdk_context):
                extracted = identity.extract_jwt_identity(make_context({name: f"Bearer {_DECODABLE}"}))
                assert extracted == ("user-abc", "u@x.com", ["g"])
        assert identity.resolve_principal(SPOOF, "user-abc", "u@x.com", ["g"]) == ("user-abc", ["g"])

    def test_a_local_run_of_the_sdk_server_without_headers_reaches_the_handler_with_a_context(
        self, stock: None
    ) -> None:
        """What `python -m coa_serve.main` plus a bare POST produces: a context, no headers, body identity."""
        from bedrock_agentcore.runtime import BedrockAgentCoreApp
        from starlette.testclient import TestClient

        seen: dict[str, Any] = {}
        local = BedrockAgentCoreApp()

        @local.entrypoint
        def handler(payload: dict, context) -> dict:
            seen["context"] = context
            user_id, email, groups = identity.extract_jwt_identity(context)
            principal, principal_groups = identity.resolve_principal(payload["profile"], user_id, email, groups)
            return {"user": principal, "groups": principal_groups}

        with TestClient(local) as client:
            response = client.post("/invocations", json={"profile": SPOOF})
        assert seen["context"] is not None and not seen["context"].request_headers
        assert response.status_code == 200
        assert response.json() == {"user": "victim@example.com", "groups": ["Admin"]}

    async def test_through_invoke_a_context_without_headers_uses_the_body_identity(
        self, stock: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        main, _, sessions = _mock_entrypoint(monkeypatch)
        payload = {"action": "listSessions", "profile": dict(SPOOF), "requestId": "r-1"}
        for context in (_sdk_context(), _context({}), None):
            sessions.reset_mock()
            results = [item async for item in main.invoke(dict(payload), context)]
            assert [result["statusCode"] for result in results] == [200]
            assert sessions.list_sessions.await_args.args[0] == "victim@example.com"


class TestChinaPartitionNeverTakesIdentityFromTheBody:
    """``aws-cn``: with a request context present and no verified identity the request is refused, in ``jwt`` and
    in ``iam`` mode alike. The runtimes there sit behind an IAM authorizer by default, so whoever may invoke
    writes the body. A run-time consistency check; the commercial partition is untouched (class above).
    """

    @pytest.fixture
    def china_jwt(self, monkeypatch: pytest.MonkeyPatch, jwks: _Jwks) -> _Jwks:
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "jwt")
        return jwks

    @pytest.mark.parametrize("headers", NO_IDENTITY_HEADERS.values(), ids=NO_IDENTITY_HEADERS.keys())
    def test_jwt_mode_context_without_identity_is_refused(self, china_jwt: _Jwks, headers: dict | None) -> None:
        with pytest.raises(InboundIdentityError, match="verified user token"):
            identity.extract_jwt_identity(_context(headers))
        assert china_jwt.calls == []

    def test_jwt_mode_sdk_context_and_headerless_objects_are_refused(self, china_jwt: _Jwks) -> None:
        for context in (_sdk_context(), _sdk_context({}), SimpleNamespace(session_id="s-1")):
            with pytest.raises(InboundIdentityError):
                identity.extract_jwt_identity(context)

    def test_jwt_mode_a_bearer_jwt_from_the_jwt_authorizer_is_still_the_identity(self, china_jwt: _Jwks) -> None:
        context = _context({"Authorization": f"Bearer {_DECODABLE}"})
        assert identity.extract_jwt_identity(context) == ("user-abc", "u@x.com", ["g"])

    @pytest.mark.parametrize("headers", NO_IDENTITY_HEADERS.values(), ids=NO_IDENTITY_HEADERS.keys())
    @pytest.mark.parametrize(
        "payload",
        [
            {"action": "listSessions", "profile": dict(SPOOF)},
            {"query": "revenue", "namespace": "ns-1", "profile": dict(SPOOF)},
        ],
        ids=["listSessions", "query"],
    )
    async def test_jwt_mode_through_invoke_is_a_401_and_nothing_runs(
        self, china_jwt: _Jwks, monkeypatch: pytest.MonkeyPatch, headers: dict | None, payload: dict
    ) -> None:
        main, orchestrator, sessions = _mock_entrypoint(monkeypatch)
        results = [item async for item in main.invoke(dict(payload, requestId="r-1"), _context(headers))]
        assert [result["statusCode"] for result in results] == [401]
        assert "victim@example.com" not in json.dumps(results)
        assert orchestrator.method_calls == [] and sessions.method_calls == []

    @pytest.mark.parametrize(
        "headers",
        [
            *NO_IDENTITY_HEADERS.values(),
            {"Authorization": f"Bearer {_token()}"},
            {FORWARDED_TOKEN_HEADER: _token(key=_ATTACKER_KEY, sub="victim", groups=["Admin"])},
            {FORWARDED_TOKEN_HEADER: _token(exp=int(time.time()) - 600)},
            {FORWARDED_TOKEN_HEADER: _token(sub=None)},
            {FORWARDED_TOKEN_HEADER: "garbage"},
        ],
        ids=[*NO_IDENTITY_HEADERS.keys(), "valid-jwt-in-authorization", "forged", "expired", "no-sub", "garbage"],
    )
    async def test_iam_mode_through_invoke_is_a_401_and_nothing_runs(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch, headers: dict | None
    ) -> None:
        main, orchestrator, sessions = _mock_entrypoint(monkeypatch)
        payload = {"action": "listSessions", "profile": dict(SPOOF), "requestId": "r-1"}
        results = [item async for item in main.invoke(payload, _context(headers))]
        assert [result["statusCode"] for result in results] == [401]
        assert "victim@example.com" not in json.dumps(results)
        assert orchestrator.method_calls == [] and sessions.method_calls == []

    def test_the_sdk_server_without_headers_answers_401_in_both_modes(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bedrock_agentcore.runtime import BedrockAgentCoreApp
        from starlette.testclient import TestClient

        local = BedrockAgentCoreApp()

        @local.entrypoint
        def handler(payload: dict, context) -> dict:
            try:
                identity.extract_jwt_identity(context)
            except InboundIdentityError:
                return {"statusCode": 401}
            return {"statusCode": 200}

        with TestClient(local) as client:
            for mode in ("iam", "jwt"):
                monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", mode)
                assert client.post("/invocations", json={"profile": SPOOF}).json() == {"statusCode": 401}


class TestAgainstTheSharedLibrarysSelfSignedProvider:
    """IAM inbound with the library's real pieces (docs/cn/interfaces/idp.md section 6): keys fetched over HTTPS from a
    provider whose certificate is signed by a private CA (``coa_common.auth.testing.SelfSignedIdp``), trusted
    through ``coa_common.auth.resolve_oidc_ca_bundle``, and the library's rule for a plain-http JWKS URL.
    """

    @pytest.fixture
    def provider(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        from coa_common.auth.testing import SelfSignedIdp

        idp = SelfSignedIdp(tmp_path)
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        monkeypatch.setenv("JWT_ISSUER_URL", idp.issuer)
        monkeypatch.setenv("JWT_CLIENT_ID", "coa-web")
        monkeypatch.setenv("JWT_JWKS_URI", idp.jwks_uri)
        for name in ("COA_OIDC_CA_BUNDLE_PEM", "COA_OIDC_CA_BUNDLE_FILE", "COA_OIDC_INTERNAL_JWKS_DOMAINS"):
            monkeypatch.delenv(name, raising=False)
        auth._get_authorizer.cache_clear()
        yield idp
        auth._get_authorizer.cache_clear()
        idp.close()

    def test_with_the_ca_the_forwarded_token_verifies_and_discovery_is_never_fetched(
        self, provider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", provider.ca_pem)
        context = _context({FORWARDED_TOKEN_HEADER: provider.token()})
        assert identity.extract_jwt_identity(context) == ("user-1", "admin@example.com", ["Admin"])
        assert provider.discovery_requests == 0 and sum(provider.requests.values()) == 1

    def test_the_ca_may_come_from_a_file(self, provider, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        ca_file = tmp_path / "ca.pem"
        ca_file.write_text(provider.ca_pem)
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_FILE", str(ca_file))
        context = _context({FORWARDED_TOKEN_HEADER: provider.token()})
        assert identity.extract_jwt_identity(context)[0] == "user-1"

    def test_without_the_ca_the_request_is_refused_and_the_body_is_not_an_identity(self, provider) -> None:
        context = _context({FORWARDED_TOKEN_HEADER: provider.token()})
        with pytest.raises(InboundIdentityError, match="could not be verified") as refusal:
            identity.extract_jwt_identity(context)
        assert "127.0.0.1" not in str(refusal.value)  # the address stays in the log
        assert identity.resolve_user_id({"profile": {"userId": "admin@example.com"}}, "", "") == ""

    @pytest.mark.parametrize(
        "value",
        ["not a certificate", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"],
        ids=["not-pem", "a-private-key"],
    )
    def test_an_unusable_ca_variable_refuses_every_request_without_a_fetch(
        self, provider, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("COA_OIDC_CA_BUNDLE_PEM", value)
        with pytest.raises(InboundIdentityError, match="not configured"):
            identity.extract_jwt_identity(_context({FORWARDED_TOKEN_HEADER: provider.token()}))
        assert sum(provider.requests.values()) == 0

    @pytest.mark.parametrize(
        ("uri", "domains", "accepted"),
        [
            ("http://idp.coa-dev.local:8081/idp/realms/coa/protocol/openid-connect/certs", "coa-dev.local", True),
            ("http://idp.coa-dev.local:8081/idp/realms/coa/protocol/openid-connect/certs", "", False),
            ("http://203.0.113.10:8081/idp/realms/coa/protocol/openid-connect/certs", "coa-dev.local", False),
            ("http://10.0.3.7:8081/idp/realms/coa/protocol/openid-connect/certs", "", True),
        ],
        ids=["internal-name-declared", "internal-name-not-declared", "public-address", "private-address"],
    )
    def test_a_plain_http_jwks_url_is_accepted_only_for_an_internal_host(
        self, provider, monkeypatch: pytest.MonkeyPatch, jwks: _Jwks, uri: str, domains: str, accepted: bool
    ) -> None:
        # The internal JWKS-only listener (port 8081) is what a deployment uses; `jwks` stands in for it.
        monkeypatch.setenv("JWT_JWKS_URI", uri)
        monkeypatch.setenv("JWT_ISSUER_URL", ISSUER)
        monkeypatch.setenv("COA_OIDC_INTERNAL_JWKS_DOMAINS", domains)
        context = _context({FORWARDED_TOKEN_HEADER: _token()})
        if accepted:
            assert identity.extract_jwt_identity(context)[0] == "user-123"
            assert jwks.calls == [uri]
        else:
            with pytest.raises(InboundIdentityError, match="not configured"):
                identity.extract_jwt_identity(context)
            assert jwks.calls == []


class TestUserInNoGroup:
    """A self-hosted Keycloak omits the ``groups`` claim altogether for a user in no group (it does not send an
    empty list). Absent means no groups - never the groups the request body claims."""

    BODY = {"userId": "victim@example.com", "email": "victim@example.com", "groups": ["Admin"]}

    def test_iam_mode_forwarded_token_without_the_claim(self, iam_mode: _Jwks) -> None:
        token = _token(groups=None)
        assert "groups" not in jwt.decode(token, options={"verify_signature": False})
        context = _context({FORWARDED_TOKEN_HEADER: token})
        assert identity.extract_jwt_identity(context) == ("user-123", "analyst@example.com", [])
        assert identity.resolve_principal(self.BODY, "user-123", "analyst@example.com", []) == ("user-123", [])

    @pytest.mark.parametrize("region", ["us-east-1", "cn-northwest-1"])
    def test_jwt_mode_authorization_token_without_the_claim(self, monkeypatch: pytest.MonkeyPatch, region: str) -> None:
        monkeypatch.setenv("AWS_REGION", region)
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "jwt")
        token = jwt.encode({"sub": "user-abc", "email": "u@x.com"}, "secret", algorithm="HS256")
        assert identity.extract_jwt_identity(_context({"Authorization": f"Bearer {token}"})) == (
            "user-abc",
            "u@x.com",
            [],
        )
        # A JWT identity was extracted, so its (empty) groups stand; the body's groups are not consulted.
        assert identity.resolve_principal(self.BODY, "user-abc", "u@x.com", []) == ("user-abc", [])

    async def test_through_invoke_the_request_runs_for_the_user_with_no_groups(
        self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        main, _, sessions = _mock_entrypoint(monkeypatch)
        payload = {"action": "listSessions", "profile": dict(self.BODY), "requestId": "r-1"}
        context = _context({FORWARDED_TOKEN_HEADER: _token(groups=None)})
        results = [item async for item in main.invoke(payload, context)]
        assert [result["statusCode"] for result in results] == [200]
        assert sessions.list_sessions.await_args.args[0] == "user-123"
        assert "victim@example.com" not in json.dumps(results)


def test_header_name_is_the_agreed_one() -> None:
    # docs/cn/interfaces/entry.md; the entry service, the data-layer Lambda and the MCP server send this name.
    assert FORWARDED_TOKEN_HEADER == "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token"


class TestEntrypointUnderIamInbound:
    """``invoke`` answers 401 and does nothing else when the forwarded token is absent or does not verify."""

    @pytest.fixture
    def entrypoint(self, iam_mode: _Jwks, monkeypatch: pytest.MonkeyPatch):
        from unittest.mock import AsyncMock, MagicMock

        from coa_serve import main

        orchestrator = MagicMock()
        monkeypatch.setattr(main, "_ensure_initialized", AsyncMock())
        monkeypatch.setattr(main, "_orchestrator", orchestrator)
        monkeypatch.setattr(main, "_session_metadata", MagicMock())
        monkeypatch.setattr(main, "_sources_registry", None)

        async def call(payload: dict, context: Any) -> list:
            return [item async for item in main.invoke(payload, context)]

        return call, orchestrator, main

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {},
            {"Authorization": "Bearer " + _token()},
            {FORWARDED_TOKEN_HEADER: _token(key=_ATTACKER_KEY, sub="victim", groups=["Admin"])},
            {FORWARDED_TOKEN_HEADER: _token(exp=int(time.time()) - 600)},
        ],
        ids=["no-headers", "empty", "authorization-only", "forged", "expired"],
    )
    @pytest.mark.parametrize(
        "payload",
        [
            {"query": "revenue by region", "namespace": "ns-1", "profile": {"userId": "admin@example.com"}},
            {"action": "listSessions", "profile": {"userId": "admin@example.com", "groups": ["Admin"]}},
            {"action": "getSessionHistory", "sessionId": "s-1", "profile": {"userId": "admin@example.com"}},
            {"action": "kbSearch", "query": "x", "namespace": "ns-1"},
        ],
        ids=["query", "listSessions", "getSessionHistory", "kbSearch"],
    )
    async def test_unidentified_requests_get_401_and_nothing_runs(self, entrypoint, headers, payload) -> None:
        call, orchestrator, main = entrypoint
        results = await call(dict(payload, requestId="req-1"), _context(headers))
        assert results == [
            {"error": "Unauthorized", "message": results[0]["message"], "requestId": "req-1", "statusCode": 401}
        ]
        assert results[0]["message"].startswith("Unauthorized:")
        assert "admin@example.com" not in json.dumps(results)
        orchestrator.assert_not_called()
        assert orchestrator.method_calls == []
        assert main._session_metadata.method_calls == []

    async def test_streaming_callers_get_a_typed_error_envelope(self, entrypoint) -> None:
        call, orchestrator, _ = entrypoint
        results = await call({"query": "q", "namespace": "ns-1", "stream": True, "requestId": "req-2"}, _context({}))
        assert len(results) == 1
        envelope = results[0]
        assert envelope["type"] == "error"
        assert "Unauthorized" in json.dumps(envelope) and "401" in json.dumps(envelope)
        assert orchestrator.method_calls == []

    async def test_half_applied_switch_is_a_401_too(self, entrypoint, monkeypatch: pytest.MonkeyPatch) -> None:
        # jwt mode, but the forwarded header arrives: the allow-list was set for IAM inbound.
        call, orchestrator, _ = entrypoint
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "jwt")
        spoof = {"action": "listSessions", "profile": {"userId": "admin@example.com"}, "requestId": "req-3"}
        results = await call(spoof, _context({FORWARDED_TOKEN_HEADER: _token()}))
        assert results[0]["statusCode"] == 401
        assert orchestrator.method_calls == []

    async def test_unset_mode_in_china_is_a_401_whatever_the_body_says(
        self, entrypoint, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        call, orchestrator, _ = entrypoint
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        spoof = {"action": "listSessions", "profile": {"userId": "admin@example.com"}, "requestId": "req-4"}
        for context in (_context(None), _context({})):
            results = await call(dict(spoof), context)
            assert results[0]["statusCode"] == 401
        assert orchestrator.method_calls == []
