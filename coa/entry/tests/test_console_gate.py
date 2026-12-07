"""Whose request it is, on the routes the Launchpad console's host forwards (docs/cn/interfaces/entry.md).

No browser holds a token COA accepts. The console's back end keeps each signed-in user's token and puts it on the
requests of COA's pages that its host forwards to the entry: an access token of the console's login client, asked
for with the scope that adds the console audience. The entry accepts that token - and nothing else - for the API,
the question service and downloads, only from the console host's address, and only while the identity provider
still stands behind it. A person's own MCP client keeps its own client and its own route.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from coa_entry.config import ConfigError, load_config
from coa_entry.tokens import (
    CONFIRMATION_CACHE_ENTRIES,
    CONFIRMATION_TTL_SECONDS,
    CONSOLE_TOKEN_MAX_LIFETIME_SECONDS,
    ConfirmationUnavailableError,
    ConsoleGate,
    KeysUnavailableError,
    TokenError,
    TokenVerifier,
)

from .conftest import World, WorldFactory
from .fakes import (
    CLIENT_ID,
    CONSOLE_AUDIENCE,
    CONSOLE_PARTY,
    DELEGATED_AUDIENCE,
    ISSUER,
    SigningKey,
    make_mcp_token,
    make_token,
)
from .fakes_iam import allow
from .test_api_auth import call
from .test_downloads import claimed, get, mint

HOST = "203.0.113.30"  # the console host's own address
NOW = int(time.time())  # one instant for a token's iat and exp, so their distance is exact
NS = "0b6f5c0e-1111-4222-8333-444455556666"


class Jwks:
    def __init__(self, key: SigningKey, *, fail: bool = False) -> None:
        self.key, self.fail, self.fetches = key, fail, 0

    async def __call__(self) -> dict[str, Any]:
        self.fetches += 1
        if self.fail:
            raise OSError("identity provider down")
        return {"keys": [self.key.jwk()]}


class Provider:
    """The identity provider's word on a token: good, not good, or no answer."""

    def __init__(self) -> None:
        self.answer: bool | Exception = True
        self.asked: list[str] = []

    async def __call__(self, token: str) -> bool:
        self.asked.append(token)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def gate_for(
    key: SigningKey,
    provider: Provider,
    *,
    addresses: tuple[str, ...] = (HOST,),
    clock: Clock | None = None,
    jwks: Jwks | None = None,
    wall_clock: Any = time.time,
) -> ConsoleGate:
    # The key set is the MCP endpoint's verifier's: the gate must not take that verifier's audience with it.
    verifier = TokenVerifier(issuer=ISSUER, audiences=[CLIENT_ID], fetch_jwks=jwks or Jwks(key))
    return ConsoleGate(
        verifier=verifier,
        audience=CONSOLE_AUDIENCE,
        authorized_parties=[CONSOLE_PARTY],
        addresses=addresses,
        confirm=provider,
        clock=clock or Clock(),
        wall_clock=wall_clock,
    )


def bearer(token: str) -> str:
    return f"Bearer {token}"


# ── the rule ─────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_consoles_token_from_the_consoles_host_is_admitted_with_its_claims(signing_key: SigningKey) -> None:
    provider = Provider()
    token = make_token(signing_key)
    claims = await gate_for(signing_key, provider).admit(bearer(token), HOST)
    assert (claims["sub"], claims["email"], claims["groups"]) == ("5f0c0f6e-user", "analyst@example.com", ["Admin"])
    assert claims["azp"] == CONSOLE_PARTY and CONSOLE_AUDIENCE in claims["aud"]
    assert provider.asked == [token]


@pytest.mark.parametrize("audience", [CONSOLE_AUDIENCE, [CONSOLE_AUDIENCE], [DELEGATED_AUDIENCE, CONSOLE_AUDIENCE]])
async def test_the_audience_is_named_alone_or_next_to_the_delegated_one(signing_key: SigningKey, audience: Any) -> None:
    assert await gate_for(signing_key, Provider()).admit(bearer(make_token(signing_key, aud=audience)), HOST)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        # The token every call of an agent carries: the same client, the same user, not the console audience.
        ({"aud": DELEGATED_AUDIENCE, "scope": "openid email profile"}, "wrong audience"),
        ({"aud": [DELEGATED_AUDIENCE]}, "wrong audience"),
        ({"aud": CONSOLE_PARTY}, "wrong audience"),  # the client's ID token
        ({"aud": "coa-web"}, "wrong audience"),  # a name that is not the console's audience
        ({"aud": "coa-mcp-service"}, "wrong audience"),
        ({"aud": None}, "invalid token"),
        # The audience is there, but the token was issued to somebody else's client.
        ({"azp": CLIENT_ID}, "not issued to the console's client"),
        ({"azp": "other-web"}, "not issued to the console's client"),
        ({"azp": None}, "not issued to the console's client"),
        ({"azp": [CONSOLE_PARTY]}, "not issued to the console's client"),
        # Longer-lived than the client is set to issue, or not saying how long.
        ({"iat": NOW, "exp": NOW + CONSOLE_TOKEN_MAX_LIFETIME_SECONDS + 1}, "lifetime"),
        ({"iat": NOW, "exp": NOW + 3600}, "lifetime"),
        ({"iat": None}, "iat or exp"),
        ({"iat": str(int(time.time()))}, "iat or exp"),
        ({"iat": True}, "iat or exp"),
        ({"iat": int(time.time()) + 900}, "invalid token"),  # issued "after" it expires
        ({"email": None}, "no email"),
        ({"email": "  "}, "no email"),
        ({"email": ["analyst@example.com"]}, "no email"),
        ({"sub": None}, "invalid token"),
        ({"exp": int(time.time()) - 300, "iat": int(time.time()) - 900}, "expired"),
        ({"iss": "https://evil.example/idp/realms/platform"}, "wrong issuer"),
        ({"_alg": "none", "_key": None}, "algorithm"),
        ({"_kid": "invented"}, "unknown signing key"),
    ],
)
async def test_what_is_not_the_consoles_token_is_refused_and_the_provider_is_not_asked(
    signing_key: SigningKey, overrides: dict[str, Any], reason: str
) -> None:
    provider = Provider()
    with pytest.raises(TokenError, match=reason):
        await gate_for(signing_key, provider).admit(bearer(make_token(signing_key, **overrides)), HOST)
    assert provider.asked == []


async def test_a_persons_own_mcp_client_is_not_the_console(signing_key: SigningKey) -> None:
    provider = Provider()
    gate = gate_for(signing_key, provider)
    for token in (make_mcp_token(signing_key), make_mcp_token(signing_key, typ="Bearer", exp=int(time.time()) + 900)):
        with pytest.raises(TokenError, match="wrong audience"):
            await gate.admit(bearer(token), HOST)
    assert provider.asked == []


@pytest.mark.parametrize("header", [None, "", "Basic YWxpY2U6cHc=", "Bearer ", "bearer", "Bearer a b"])
async def test_something_that_is_not_a_bearer_token_is_refused(signing_key: SigningKey, header: str | None) -> None:
    with pytest.raises(TokenError):
        await gate_for(signing_key, Provider()).admit(header, HOST)


# ── where it comes from ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "peer", ["203.0.113.31", "198.51.100.7", "127.0.0.1", "", "203.0.113.30 ", "::ffff:203.0.113.30"]
)
async def test_the_right_token_from_another_address_is_refused_before_anything_is_fetched_or_asked(
    signing_key: SigningKey, peer: str
) -> None:
    """The console's host forwards every request of the pages: the same token from elsewhere was taken from it."""
    provider, jwks = Provider(), Jwks(signing_key)
    with pytest.raises(TokenError, match="not the console host's"):
        await gate_for(signing_key, provider, jwks=jwks).admit(bearer(make_token(signing_key)), peer)
    assert (jwks.fetches, provider.asked) == (0, [])


async def test_an_entry_that_was_not_told_the_hosts_address_accepts_no_console_token(signing_key: SigningKey) -> None:
    provider = Provider()
    gate = gate_for(signing_key, provider, addresses=())
    for peer in (HOST, "127.0.0.1", ""):
        with pytest.raises(TokenError, match="no console host address is configured"):
            await gate.admit(bearer(make_token(signing_key)), peer)
    assert provider.asked == []


async def test_several_hosts_may_be_named(signing_key: SigningKey) -> None:
    gate = gate_for(signing_key, Provider(), addresses=(HOST, "203.0.113.31"))
    for peer in (HOST, "203.0.113.31"):
        assert await gate.admit(bearer(make_token(signing_key)), peer)
    with pytest.raises(TokenError):
        await gate.admit(bearer(make_token(signing_key)), "203.0.113.32")


# ── still good at the identity provider ──────────────────────────────────────────────────────────────────


async def test_the_providers_yes_is_believed_for_a_minute_and_asked_again_after_it(signing_key: SigningKey) -> None:
    provider, clock = Provider(), Clock()
    gate = gate_for(signing_key, provider, clock=clock)
    token = make_token(signing_key)
    for _ in range(5):
        await gate.admit(bearer(token), HOST)
    assert provider.asked == [token]
    clock.now += CONFIRMATION_TTL_SECONDS - 1
    await gate.admit(bearer(token), HOST)
    assert len(provider.asked) == 1
    clock.now += 1
    await gate.admit(bearer(token), HOST)
    assert provider.asked == [token, token]
    assert CONFIRMATION_TTL_SECONDS <= 60


async def test_a_disabled_account_stops_within_the_minute_and_a_no_is_never_remembered(signing_key: SigningKey) -> None:
    provider, clock = Provider(), Clock()
    gate = gate_for(signing_key, provider, clock=clock)
    token = make_token(signing_key)
    await gate.admit(bearer(token), HOST)

    provider.answer = False  # disabled, or the session ended, at the identity provider
    clock.now += CONFIRMATION_TTL_SECONDS
    for _ in range(3):
        with pytest.raises(TokenError, match="no longer accepts this token"):
            await gate.admit(bearer(token), HOST)
    assert len(provider.asked) == 4  # asked every time: a "no" is not kept

    provider.answer = True  # enabled again: the same token works again, at once
    await gate.admit(bearer(token), HOST)


async def test_no_answer_is_not_a_yes_and_is_not_remembered_either(signing_key: SigningKey) -> None:
    provider = Provider()
    gate = gate_for(signing_key, provider)
    token = make_token(signing_key)
    provider.answer = ConfirmationUnavailableError("HTTP 502")
    for _ in range(2):
        with pytest.raises(ConfirmationUnavailableError):
            await gate.admit(bearer(token), HOST)
    provider.answer = True
    await gate.admit(bearer(token), HOST)
    assert len(provider.asked) == 3


async def test_each_token_is_asked_about_itself(signing_key: SigningKey) -> None:
    provider = Provider()
    gate = gate_for(signing_key, provider)
    first, second = make_token(signing_key), make_token(signing_key, sub="another-user")
    await gate.admit(bearer(first), HOST)
    provider.answer = False
    with pytest.raises(TokenError):
        await gate.admit(bearer(second), HOST)  # the first one's "yes" says nothing about this one
    await gate.admit(bearer(first), HOST)
    assert provider.asked == [first, second]


async def test_a_token_past_its_expiry_but_within_the_leeway_is_not_asked_about(signing_key: SigningKey) -> None:
    """The identity provider would only answer "expired"; the 30 seconds are for a request already on its way."""
    provider = Provider()
    now = int(time.time())
    token = make_token(signing_key, iat=now - 910, exp=now - 10)
    assert await gate_for(signing_key, provider).admit(bearer(token), HOST)
    assert provider.asked == []


async def test_what_is_remembered_is_bounded_and_holds_no_token(signing_key: SigningKey) -> None:
    provider = Provider()
    gate = gate_for(signing_key, provider)
    gate._confirmed.update({bytes([index % 256]) * 31 + index.to_bytes(4, "big"): 1e12 for index in range(5000)})
    token = make_token(signing_key)
    await gate.admit(bearer(token), HOST)
    assert len(gate._confirmed) == CONFIRMATION_CACHE_ENTRIES
    assert all(isinstance(key, bytes) and len(key) in (32, 35) for key in gate._confirmed)
    assert token.encode() not in b"".join(gate._confirmed)


async def test_keys_that_cannot_be_had_are_our_fault_not_the_callers(signing_key: SigningKey) -> None:
    with pytest.raises(KeysUnavailableError):
        await gate_for(signing_key, Provider(), jwks=Jwks(signing_key, fail=True)).admit(
            bearer(make_token(signing_key)), HOST
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"audience": "", "authorized_parties": [CONSOLE_PARTY]},
        {"audience": CONSOLE_AUDIENCE, "authorized_parties": []},
        {"audience": CONSOLE_AUDIENCE, "authorized_parties": [""]},
    ],
)
def test_a_gate_that_would_accept_anything_is_not_built(signing_key: SigningKey, kwargs: dict[str, Any]) -> None:
    verifier = TokenVerifier(issuer=ISSUER, audiences=[CLIENT_ID], fetch_jwks=Jwks(signing_key))
    with pytest.raises(ValueError, match="audience and at least one authorized party"):
        ConsoleGate(verifier=verifier, addresses=[HOST], confirm=Provider(), **kwargs)


# ── the question service, through the entry ──────────────────────────────────────────────────────────────


async def test_the_question_service_asks_the_provider_inside_the_vpc_as_the_public_origin(
    world: World, signing_key: SigningKey
) -> None:
    token = make_token(signing_key)
    for _ in range(3):
        response = await world.client.post("/agentcore/serve/", json={}, headers={"Authorization": bearer(token)})
        assert response.status == 200
    (asked,) = world.idp.userinfo_requests  # once: the answer is kept for a minute
    assert (asked.method, asked.raw_path) == ("GET", "/idp/realms/platform/protocol/openid-connect/userinfo")
    assert asked.header("authorization") == bearer(token)
    # The provider derives its issuer from these: the public origin, not the address the entry reached it at.
    assert (asked.header("x-forwarded-proto"), asked.header("x-forwarded-host"), asked.header("x-forwarded-port")) == (
        "https",
        "203.0.113.10:8443",  # as on every request the entry forwards to the provider (headers.forwarding_metadata)
        "8443",
    )
    assert asked.header("cookie") is None
    assert len(world.agentcore.requests) == 3


@pytest.mark.parametrize(
    ("status", "expected"), [(401, 401), (500, 503), (502, 503), (403, 503), (302, 503), (204, 503)]
)
async def test_only_a_plain_yes_from_the_provider_lets_a_question_through(
    world: World, signing_key: SigningKey, status: int, expected: int
) -> None:
    world.idp.userinfo_status = status
    response = await world.client.post(
        "/agentcore/serve/", json={}, headers={"Authorization": bearer(make_token(signing_key))}
    )
    assert response.status == expected
    assert world.agentcore.requests == []
    text = await response.text()
    assert "userinfo" not in text and "idp" not in text.lower().replace("identity provider", "")


async def test_a_console_token_from_another_address_never_reaches_the_runtime(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(env={"ENTRY_OIDC_CONSOLE_ADDRESSES": HOST})  # the test's own address is not the host's
    response = await world.client.post(
        "/agentcore/serve/", json={}, headers={"Authorization": bearer(make_token(signing_key))}
    )
    assert response.status == 401
    assert (world.agentcore.requests, world.idp.userinfo_requests, world.idp.jwks_fetches) == ([], [], 0)


async def test_the_mcp_endpoint_does_not_ask_the_provider_and_takes_no_console_token(
    world: World, signing_key: SigningKey
) -> None:
    ok = await world.client.post(
        "/agentcore/mcp/", json={}, headers={"Authorization": bearer(make_mcp_token(signing_key))}
    )
    assert ok.status == 200 and world.idp.userinfo_requests == []
    refused = await world.client.post(
        "/agentcore/mcp/", json={}, headers={"Authorization": bearer(make_token(signing_key))}
    )
    assert refused.status == 401
    assert len(world.agentcore.requests) == 1


# ── the API and downloads, through the entry ─────────────────────────────────────────────────────────────


@pytest.fixture
async def gated(moto_aws: None, make_world: WorldFactory) -> World:
    """entry-iam mode with the real gate; the authorizer function allows whoever the gate let through."""
    world = await make_world(iam=True, real_gate=True)
    world.authorizer.decide = allow
    return world


async def test_the_api_takes_the_consoles_token_and_hands_the_same_one_to_the_authorizer(
    gated: World, signing_key: SigningKey
) -> None:
    token = make_token(signing_key)
    status, _, answer = await call(gated, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {bearer(token)}")
    assert status == 200
    assert answer["authorization"] == bearer(token)
    (event,) = gated.authorizer.events
    assert event["headers"] == {"Authorization": bearer(token)}
    assert len(gated.idp.userinfo_requests) == 1


async def test_the_api_refuses_what_the_gate_refuses_before_the_authorizer_or_the_api_is_asked(
    gated: World, signing_key: SigningKey
) -> None:
    refused = [
        make_mcp_token(signing_key),  # a person's own MCP client
        make_token(signing_key, aud=DELEGATED_AUDIENCE),  # the token an agent's call carries
        make_token(signing_key, azp="other-web"),
        make_token(signing_key, exp=int(time.time()) + 3600),
        "alice",
    ]
    for token in refused:
        for method, body in (("GET", b""), ("POST", b'{"name": "m"}')):
            status, _, answer = await call(
                gated, method, f"/api/namespaces/{NS}/metrics", f"Authorization: {bearer(token)}", body=body
            )
            assert (status, answer) == (401, {"message": "Unauthorized"}), token[:20]
    assert gated.authorizer.events == [] and gated.iam_api.requests == []
    assert gated.idp.userinfo_requests == []


@pytest.mark.parametrize(("userinfo", "expected"), [(401, 401), (500, 503)])
async def test_the_api_stops_when_the_provider_says_no_or_says_nothing(
    gated: World, signing_key: SigningKey, userinfo: int, expected: int
) -> None:
    gated.idp.userinfo_status = userinfo
    status, _, answer = await call(
        gated, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {bearer(make_token(signing_key))}"
    )
    assert status == expected
    assert answer == ({"message": "Unauthorized"} if expected == 401 else {"message": "Service unavailable"})
    assert gated.authorizer.events == []


async def test_operations_that_need_no_user_need_no_token(gated: World) -> None:
    status, _, _ = await call(gated, "GET", "/api/health")
    assert status == 200
    assert gated.idp.userinfo_requests == []


async def test_a_download_is_the_consoles_users_too_and_a_refused_caller_spends_no_ticket(
    gated: World, signing_key: SigningKey
) -> None:
    reference = mint(gated)
    for token in (make_mcp_token(signing_key), make_token(signing_key, aud=DELEGATED_AUDIENCE)):
        status, _, body = await get(gated, reference, f"Authorization: {bearer(token)}")
        assert (status, body) == (401, b'{"message":"Unauthorized"}')
    assert claimed(gated) == 0 and gated.authorizer.events == []

    status, _, body = await get(gated, reference, f"Authorization: {bearer(make_token(signing_key))}")
    assert status == 200 and body.startswith(b"@prefix")
    assert claimed(gated) == 1


async def test_without_the_gate_the_api_and_downloads_are_closed_not_open(
    moto_aws: None, make_world: WorldFactory, signing_key: SigningKey
) -> None:
    """An entry not told which tokens are the console's must not fall back to "whatever the authorizer takes"."""
    world = await make_world(
        iam=True,
        real_gate=True,
        env={
            "ENTRY_OIDC_CONSOLE_AUDIENCE": "",
            "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": "",
            "ENTRY_OIDC_CONSOLE_ADDRESSES": "",
        },
    )
    world.authorizer.decide = allow
    reference = mint(world)
    for token in (make_token(signing_key), make_mcp_token(signing_key)):
        status, _, answer = await call(world, "GET", f"/api/namespaces/{NS}/metrics", f"Authorization: {bearer(token)}")
        assert (status, answer) == (503, {"message": "Service unavailable"})
        assert (await get(world, reference, f"Authorization: {bearer(token)}"))[0] == 503
    assert world.authorizer.events == [] and claimed(world) == 0
    assert (await call(world, "GET", "/api/health"))[0] == 200


# ── configuration ────────────────────────────────────────────────────────────────────────────────────────

BASE = {
    "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
    "AWS_REGION": "cn-northwest-1",
    "ENTRY_ALLOW_PLAINTEXT": "true",
}
OIDC = {
    **BASE,
    "ENTRY_IDP_ORIGIN": "http://idp.coa-dev.local:8080",
    "ENTRY_OIDC_ISSUER": ISSUER,
    "ENTRY_OIDC_JWKS_URI": "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
    "ENTRY_OIDC_USERINFO_URL": "http://idp.coa-dev.local:8080/idp/realms/platform/protocol/openid-connect/userinfo",
    "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS": "coa-dev.local",
    "ENTRY_OIDC_MCP_AUDIENCES": CLIENT_ID,
    "ENTRY_OIDC_CONSOLE_AUDIENCE": CONSOLE_AUDIENCE,
    "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": CONSOLE_PARTY,
    "ENTRY_OIDC_CONSOLE_ADDRESSES": HOST,
}


def test_the_two_rules_are_read_apart() -> None:
    config = load_config(OIDC)
    assert config.oidc_mcp_audiences == (CLIENT_ID,)
    assert (config.oidc_console_audience, config.oidc_console_authorized_parties) == (
        CONSOLE_AUDIENCE,
        (CONSOLE_PARTY,),
    )
    assert config.oidc_console_addresses == (HOST,)
    # Either alone is a deployment too: no console (only MCP clients), or no MCP endpoint.
    without_console = {k: v for k, v in OIDC.items() if "CONSOLE" not in k}
    assert load_config(without_console).oidc_console_audience is None
    assert load_config({**OIDC, "ENTRY_OIDC_MCP_AUDIENCES": ""}).oidc_mcp_audiences == ()
    # The host's address may come later (the host is built after the entry): no address, no console token.
    assert load_config({**OIDC, "ENTRY_OIDC_CONSOLE_ADDRESSES": ""}).oidc_console_addresses == ()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": ""}, "must be set together"),
        ({"ENTRY_OIDC_CONSOLE_AUDIENCE": ""}, "must be set together"),
        ({"ENTRY_OIDC_CONSOLE_AUDIENCE": CLIENT_ID}, "must not be one of ENTRY_OIDC_MCP_AUDIENCES"),
        (
            {"ENTRY_OIDC_MCP_AUDIENCES": f"{CLIENT_ID} {CONSOLE_AUDIENCE}"},
            "must not be one of ENTRY_OIDC_MCP_AUDIENCES",
        ),
        ({"ENTRY_OIDC_CONSOLE_ADDRESSES": "console.example.com"}, "ENTRY_OIDC_CONSOLE_ADDRESSES must be IP addresses"),
        ({"ENTRY_OIDC_CONSOLE_ADDRESSES": "203.0.113.0/24"}, "ENTRY_OIDC_CONSOLE_ADDRESSES must be IP addresses"),
        ({"ENTRY_OIDC_USERINFO_URL": ""}, "needs ENTRY_OIDC_USERINFO_URL"),
        # The provider's address is asked with a user's token: in clear text only inside the VPC.
        ({"ENTRY_OIDC_USERINFO_URL": "http://login.example.com/userinfo"}, "ENTRY_OIDC_USERINFO_URL must be https"),
        ({"ENTRY_OIDC_USERINFO_URL": "ftp://idp.coa-dev.local/userinfo"}, "ENTRY_OIDC_USERINFO_URL must be https"),
        ({"ENTRY_OIDC_INTERNAL_JWKS_DOMAINS": ""}, "ENTRY_OIDC_USERINFO_URL must be https"),
        # Switching the check off is said in one of two words; anything else is a typo, not a decision.
        ({"ENTRY_OIDC_ONLINE_CHECK": "false"}, "ENTRY_OIDC_ONLINE_CHECK must be 'on' or 'off'"),
        ({"ENTRY_OIDC_ONLINE_CHECK": "0"}, "ENTRY_OIDC_ONLINE_CHECK must be 'on' or 'off'"),
        (
            {
                "ENTRY_OIDC_MCP_AUDIENCES": "",
                "ENTRY_OIDC_CONSOLE_AUDIENCE": "",
                "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": "",
                "ENTRY_OIDC_CONSOLE_ADDRESSES": "",
            },
            "must be set together with",
        ),
    ],
)
def test_a_configuration_that_blurs_the_two_rules_stops_the_entry(change: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config({**OIDC, **change})


def test_addresses_without_an_audience_mean_nothing() -> None:
    env = {
        k: v
        for k, v in OIDC.items()
        if k not in ("ENTRY_OIDC_CONSOLE_AUDIENCE", "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES")
    }
    with pytest.raises(ConfigError, match="needs ENTRY_OIDC_CONSOLE_AUDIENCE"):
        load_config(env)
