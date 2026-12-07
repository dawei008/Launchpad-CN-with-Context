import time

import jwt
import pytest
from coa_entry.tokens import KeysUnavailableError, TokenError, TokenVerifier, bearer_token
from cryptography.hazmat.primitives import serialization

from .fakes import CLIENT_ID, ISSUER, SigningKey, make_mcp_token


class Jwks:
    def __init__(self, *keys: SigningKey) -> None:
        self.keys = list(keys)
        self.fetches = 0
        self.fail = False

    async def __call__(self) -> dict:
        self.fetches += 1
        if self.fail:
            raise ConnectionError("identity provider unreachable")
        return {"keys": [key.jwk() for key in self.keys]}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def verifier_for(jwks: Jwks, clock: Clock | None = None, audiences: tuple[str, ...] = (CLIENT_ID,)) -> TokenVerifier:
    return TokenVerifier(issuer=ISSUER, audiences=audiences, fetch_jwks=jwks, clock=clock or Clock())


async def test_valid_token_returns_claims(signing_key: SigningKey) -> None:
    claims = await verifier_for(Jwks(signing_key)).verify(make_mcp_token(signing_key))
    assert claims["sub"] == "5f0c0f6e-user"
    assert claims["groups"] == ["Admin"]


async def test_audience_may_be_a_list_and_any_allowed_client_matches(signing_key: SigningKey) -> None:
    verifier = verifier_for(Jwks(signing_key), audiences=("other-client", CLIENT_ID))
    assert await verifier.verify(make_mcp_token(signing_key, aud=["account", CLIENT_ID]))


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"exp": int(time.time()) - 120}, "token expired"),
        ({"iss": ISSUER + "/"}, "wrong issuer"),
        ({"iss": "https://evil.example/idp/realms/platform"}, "wrong issuer"),
        ({"aud": "another-client"}, "wrong audience"),
        ({"aud": None}, "invalid token"),
        ({"sub": None}, "invalid token"),
        ({"exp": None}, "invalid token"),
        ({"nbf": int(time.time()) + 600}, "invalid token"),
        ({"_kid": None}, "token header has no kid"),
        ({"_kid": "unknown-key"}, "unknown signing key"),
    ],
)
async def test_rejections(signing_key: SigningKey, overrides: dict, reason: str) -> None:
    with pytest.raises(TokenError) as caught:
        await verifier_for(Jwks(signing_key)).verify(make_mcp_token(signing_key, **overrides))
    assert caught.value.reason.startswith(reason)


async def test_expiry_leeway_is_thirty_seconds(signing_key: SigningKey) -> None:
    verifier = verifier_for(Jwks(signing_key))
    assert await verifier.verify(make_mcp_token(signing_key, exp=int(time.time()) - 20))
    with pytest.raises(TokenError):
        await verifier.verify(make_mcp_token(signing_key, exp=int(time.time()) - 45))


async def test_token_signed_by_another_key_with_the_same_kid_is_rejected(
    signing_key: SigningKey, other_key: SigningKey
) -> None:
    with pytest.raises(TokenError) as caught:
        await verifier_for(Jwks(signing_key)).verify(make_mcp_token(other_key))
    assert caught.value.reason == "bad signature"


async def test_unsigned_token_is_rejected(signing_key: SigningKey) -> None:
    forged = make_mcp_token(signing_key, _alg="none", _key=None)
    with pytest.raises(TokenError) as caught:
        await verifier_for(Jwks(signing_key)).verify(forged)
    assert caught.value.reason == "signing algorithm not allowed"


async def test_hmac_token_keyed_with_the_public_key_is_rejected(signing_key: SigningKey) -> None:
    # The classic algorithm-confusion forgery: HS256 with the published RSA public key as the secret.
    public_pem = signing_key.private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "typ": "JWT", "kid": signing_key.kid}
    claims = jwt.decode(make_mcp_token(signing_key), options={"verify_signature": False})
    forged = jwt.api_jws.PyJWS().encode(
        jwt.api_jwt.json.dumps(claims).encode(), b"x" * 32, algorithm="HS256", headers=header
    )
    assert public_pem  # the attacker has it; PyJWT refuses to sign with a PEM, so any HMAC secret makes the point
    with pytest.raises(TokenError) as caught:
        await verifier_for(Jwks(signing_key)).verify(forged)
    assert caught.value.reason == "signing algorithm not allowed"


async def test_tampered_payload_is_rejected(signing_key: SigningKey) -> None:
    header, payload, signature = make_mcp_token(signing_key).split(".")
    other_payload = make_mcp_token(signing_key, email="admin@example.com", groups=["Admin", "root"]).split(".")[1]
    assert other_payload != payload
    with pytest.raises(TokenError):
        await verifier_for(Jwks(signing_key)).verify(f"{header}.{other_payload}.{signature}")


@pytest.mark.parametrize("garbage", ["", "abc", "a.b", "a.b.c", "....", "x" * 50])
async def test_garbage_is_rejected(signing_key: SigningKey, garbage: str) -> None:
    with pytest.raises(TokenError):
        await verifier_for(Jwks(signing_key)).verify(garbage)


async def test_keys_are_cached_and_refetched_after_the_ttl(signing_key: SigningKey) -> None:
    jwks, clock = Jwks(signing_key), Clock()
    verifier = verifier_for(jwks, clock)
    for _ in range(5):
        await verifier.verify(make_mcp_token(signing_key))
    assert jwks.fetches == 1
    clock.now += 301
    await verifier.verify(make_mcp_token(signing_key))
    assert jwks.fetches == 2


async def test_rotated_key_is_picked_up_on_an_unknown_kid(signing_key: SigningKey) -> None:
    jwks, clock = Jwks(signing_key), Clock()
    verifier = verifier_for(jwks, clock)
    await verifier.verify(make_mcp_token(signing_key))
    rotated = SigningKey("key-2")
    jwks.keys.append(rotated)
    clock.now += 11
    assert await verifier.verify(make_mcp_token(rotated))
    assert jwks.fetches == 2


async def test_invented_kids_do_not_cause_a_fetch_per_request(signing_key: SigningKey) -> None:
    jwks, clock = Jwks(signing_key), Clock()
    verifier = verifier_for(jwks, clock)
    await verifier.verify(make_mcp_token(signing_key))
    for index in range(20):
        with pytest.raises(TokenError):
            await verifier.verify(make_mcp_token(signing_key, _kid=f"invented-{index}"))
    assert jwks.fetches <= 2


async def test_stale_keys_are_used_while_the_provider_is_down_then_dropped(signing_key: SigningKey) -> None:
    jwks, clock = Jwks(signing_key), Clock()
    verifier = verifier_for(jwks, clock)
    await verifier.verify(make_mcp_token(signing_key))
    jwks.fail = True
    clock.now += 600
    assert await verifier.verify(make_mcp_token(signing_key))
    clock.now += 3600
    with pytest.raises(KeysUnavailableError):
        await verifier.verify(make_mcp_token(signing_key))


async def test_no_keys_at_all_is_not_reported_as_a_bad_token(signing_key: SigningKey) -> None:
    jwks = Jwks(signing_key)
    jwks.fail = True
    with pytest.raises(KeysUnavailableError):
        await verifier_for(jwks).verify(make_mcp_token(signing_key))


@pytest.mark.parametrize("jwk_change", [{"kty": "EC"}, {"use": "enc"}, {"kid": ""}])
async def test_unusable_jwks_entries_are_ignored(signing_key: SigningKey, jwk_change: dict) -> None:
    async def fetch() -> dict:
        return {"keys": [{**signing_key.jwk(), **jwk_change}]}

    verifier = TokenVerifier(issuer=ISSUER, audiences=[CLIENT_ID], fetch_jwks=fetch)
    with pytest.raises(KeysUnavailableError):
        await verifier.verify(make_mcp_token(signing_key))


@pytest.mark.parametrize(
    "header",
    [None, "", "Basic abc", "Bearer", "Bearer ", "Bearer a b", "token abc", "Bearer " + "a" * 9000],
)
def test_bearer_token_refuses(header: str | None) -> None:
    with pytest.raises(TokenError):
        bearer_token(header)


def test_bearer_token_accepts_any_scheme_case() -> None:
    assert bearer_token("bearer abc.def.ghi") == "abc.def.ghi"
    assert bearer_token("Bearer   abc.def.ghi ") == "abc.def.ghi"


async def test_the_jwks_fetch_does_not_follow_redirects(make_world, signing_key: SigningKey, other_key: SigningKey):
    """A redirect from the key endpoint must not lead the entry to keys served somewhere else."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    attacker_hits: list[str] = []

    async def attacker_keys(request: web.Request) -> web.Response:
        attacker_hits.append(request.path)
        return web.json_response({"keys": [other_key.jwk()]})

    attacker_app = web.Application()
    attacker_app.router.add_get("/keys", attacker_keys)
    attacker = TestServer(attacker_app)
    await attacker.start_server()

    async def redirecting(request: web.Request) -> web.Response:
        raise web.HTTPFound(str(attacker.make_url("/keys")))

    redirector_app = web.Application()
    redirector_app.router.add_get("/certs", redirecting)
    redirector = TestServer(redirector_app)
    await redirector.start_server()
    try:
        world = await make_world(env={"ENTRY_OIDC_JWKS_URI": str(redirector.make_url("/certs"))})
        for key in (other_key, signing_key):
            response = await world.client.post(
                "/agentcore/serve/", json={}, headers={"Authorization": f"Bearer {make_mcp_token(key)}"}
            )
            assert response.status == 503  # no keys, rather than the redirect target's keys
        assert attacker_hits == [] and world.agentcore.requests == []
    finally:
        await redirector.close()
        await attacker.close()
