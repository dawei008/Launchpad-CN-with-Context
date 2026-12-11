"""The sealed COA token inside the principal token (contract amendment 18): what
``codec.seal_token`` / ``open_token`` guarantee, and how long the principal token gets.

The token COA receives must be the provider's token byte for byte; a sealed value opens
only under its key and its binding; and the principal token stays under its wire limit for
a person in many groups — which sealing the token's text as it is does NOT (a person in ten
groups already overflows): the lengths are pinned here.
"""

from __future__ import annotations

import base64
import json
import os
import uuid

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from hypothesis import given, settings
from hypothesis import strategies as st

from app.policy.contracts import codec
from app.policy.interceptor import codec as lambda_codec
from app.services import principal_token

KEY = bytes(range(32))
AAD = b"jti\x1fws\x1fagt\x1fsub\x1fs1"
_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def provider_token(groups: int = 2) -> str:
    """A token of the shape the identity provider issues for the console's client (RS256,
    2048 bit; the client's mappers: no roles, groups and group paths) — made here, from a
    key made here."""
    names = [f"team-{i:02d}-" + "x" * 12 for i in range(groups)]
    header = {"alg": "RS256", "typ": "JWT", "kid": _b64(os.urandom(32))}
    claims = {
        "exp": 1_900_000_900, "iat": 1_900_000_000, "auth_time": 1_899_999_400,
        "jti": str(uuid.uuid4()), "iss": "https://idp.example.test:8443/realms/launchpad",
        "aud": "coa-mcp-delegated", "sub": str(uuid.uuid4()), "typ": "Bearer",
        "azp": "launchpad-web", "sid": str(uuid.uuid4()), "acr": "1",
        "scope": "openid profile email", "email_verified": True, "name": "Ada Example",
        "preferred_username": "ada.example", "given_name": "Ada", "family_name": "Example",
        "email": "ada.example@example.test", "groups": names,
        "group_paths": ["/" + n for n in names],
    }
    signing = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode())
                       for part in (header, claims))
    return f"{signing}.{_b64(_RSA.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256()))}"


def test_the_lambda_vendors_the_same_codec():
    assert lambda_codec.seal_token is not codec.seal_token  # two files …
    import inspect
    assert inspect.getsource(lambda_codec) == inspect.getsource(codec)  # … one text


@pytest.mark.parametrize("groups", [0, 2, 10, 40])
def test_what_opens_is_the_token_that_was_sealed(groups):
    token = provider_token(groups)
    sealed = codec.seal_token(token, key=KEY, aad=AAD)
    assert codec.open_token(sealed, key=KEY, aad=AAD) == token
    assert token not in sealed and token.split(".")[2] not in sealed


@given(st.text(min_size=1, max_size=600))
@settings(max_examples=200, deadline=None)
def test_any_text_opens_as_itself(text):
    """Not only a well-formed JWT: a token with padding, a non-canonical last character, two
    segments, any text at all is sealed as the text it is and opens unchanged."""
    assert codec.open_token(codec.seal_token(text, key=KEY, aad=AAD), key=KEY, aad=AAD) == text


@pytest.mark.parametrize("token", [
    "a.b.c", "YQ==.YQ.YQ", "YR.YQ.YQ", "a.b", "a.b.c.d", "é.b.c", "....", "x",
])
def test_a_token_that_is_not_canonical_base64url_is_sealed_as_text(token):
    assert codec.open_token(codec.seal_token(token, key=KEY, aad=AAD), key=KEY, aad=AAD) == token


def test_two_seals_of_one_token_differ():
    token = provider_token()
    assert codec.seal_token(token, key=KEY, aad=AAD) != codec.seal_token(token, key=KEY, aad=AAD)


@pytest.mark.parametrize("change", ["key", "aad", "bit", "truncated", "nonce"])
def test_a_sealed_value_opens_only_as_it_was_made(change):
    sealed = codec.seal_token(provider_token(), key=KEY, aad=AAD)
    key, aad = KEY, AAD
    if change == "key":
        key = bytes(32)
    elif change == "aad":
        aad = b"other-jti\x1fws\x1fagt\x1fsub\x1fs1"
    else:
        raw = bytearray(codec.b64url_decode(sealed))
        if change == "bit":
            raw[len(raw) // 2] ^= 1
        elif change == "nonce":
            raw[0] ^= 1
        else:
            raw = raw[:-1]
        sealed = codec.b64url(bytes(raw))
    with pytest.raises(codec.SealError) as refused:
        codec.open_token(sealed, key=key, aad=aad)
    assert refused.value.code == "seal_unreadable"


@pytest.mark.parametrize("sealed", ["", "AAAA", "not base64 !", "A" * 37, None, 7])
def test_what_is_not_a_sealed_value_is_malformed(sealed):
    with pytest.raises(codec.SealError) as refused:
        codec.open_token(sealed, key=KEY, aad=AAD)
    assert refused.value.code == "seal_malformed"


def test_a_sealed_value_that_inflates_past_the_limit_is_refused():
    """What the hub seals is at most a token; a value that opens to more is not one."""
    import zlib

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    body = zlib.compress(b"\x00\x02{}" + b"A" * 200_000, 9)
    packed = bytes([1]) + len(body).to_bytes(2, "big") + body + b"sig"
    nonce = bytes(12)
    sealed = codec.b64url(nonce + AESGCM(KEY).encrypt(nonce, packed, AAD))
    with pytest.raises(codec.SealError) as refused:
        codec.open_token(sealed, key=KEY, aad=AAD)
    assert refused.value.code == "seal_malformed"


@pytest.mark.parametrize(("token", "key"), [("", KEY), ("x" * 8193, KEY), (None, KEY),
                                            ("a.b.c", b"short")])
def test_what_cannot_be_sealed(token, key):
    with pytest.raises(codec.SealError):
        codec.seal_token(token, key=key, aad=AAD)


# ── how long the principal token gets ─────────────────────────────────────────


def _claims(*, peers: int = 0, engines: int = 1, username: str = "ada.example") -> dict:
    return principal_token.build_claims(
        workspace_id="ws_" + "a" * 12, agent_id="agt" + "b" * 12, session_id="lpp-" + "c" * 60,
        tsv=3, channel="chat", method="zip_runtime",
        principal=principal_token.TokenPrincipal.user(username, role="member",
                                                      user_id=uuid.uuid4().hex),
        audience=["agt" + f"{i:012d}" for i in range(peers)],
        engine_versions={f"pe_{i:012d}": 7 for i in range(engines)} if engines else None)


def _token_chars(claims: dict, provider: str, signer) -> int:
    sub = str(uuid.uuid4())
    kid = "s1764662400-0a1b2c3d"
    sealed = codec.seal_token(provider, key=KEY, aad=codec.seal_aad(claims, sub=sub, kid=kid))
    ref = {"sessionId": "ses_" + "d" * 28, "turn": uuid.uuid4().hex, "entry": "console"}
    full = principal_token.with_coa(claims, {"sub": sub, "k": kid, "v": sealed, "ref": ref})
    return len(codec.encode_token(full, kid=str(uuid.uuid4()), signer=signer.sign_digest))


@pytest.mark.parametrize(("groups", "ceiling"), [(2, 2700), (10, 2800), (20, 2900), (40, 3100)])
def test_the_principal_token_holds_a_person_in_many_groups(signer, groups, ceiling):
    """Measured:
    with the token's text sealed as it is, ten groups already passed the 4096 characters the
    limit was until 1.0.11. Packed, forty groups leave half of today's limit free."""
    chars = _token_chars(_claims(), provider_token(groups), signer)
    assert chars <= ceiling < codec.MAX_TOKEN_CHARS, chars


def test_the_largest_principal_token_with_the_largest_usual_user_token_still_fits(signer):
    """31 declared peers, 4 engines, a 60-character user name — and a person in 40 groups."""
    claims = _claims(peers=31, engines=4, username="u" * 60)
    assert _token_chars(claims, provider_token(40), signer) < codec.MAX_TOKEN_CHARS


def test_sealing_the_text_as_it_is_would_not_fit(signer):
    """Why the token is packed: the same person, sealed without packing. Ten groups passed
    the 4096 characters the limit was until 1.0.11; under today's limit — with the token
    encrypted for the data service first, a ciphertext 214 bytes longer — forty do."""
    rest = len(codec.encode_token(_claims(), kid=str(uuid.uuid4()), signer=signer.sign_digest))

    def unpacked(groups: int, envelope: int = 0) -> int:
        sealed = len(provider_token(groups)) + envelope + 28  # nonce + tag
        # base64 of the sealed bytes, inside claims that are base64-encoded again
        return rest + (sealed * 4 // 3) * 4 // 3

    assert unpacked(10) > 4096
    assert unpacked(40, envelope=214) > codec.MAX_TOKEN_CHARS


# ── the two bounds, each on its own (with one test for both,
#    either bound alone would refuse the one input that exists) ────────────────────────────────


def _sealed_raw(packed: bytes) -> str:
    """``packed`` sealed under the test key as the hub's codec would, without its checks."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = bytes(12)
    return codec.b64url(nonce + AESGCM(KEY).encrypt(nonce, packed, AAD))


@pytest.mark.parametrize("module", [codec, lambda_codec], ids=["hub", "lambda"])
def test_inflating_stops_at_the_limit_before_anything_is_built_from_it(module):
    """The inflater is told how much it may produce: a body that would inflate past the
    longest token is refused where it is inflated — not after 200 kB were produced and
    turned into text (the length check on the opened token would refuse that too, later)."""
    import zlib

    body = zlib.compress(b"\x00\x02{}" + b"A" * 200_000, 9)
    packed = bytes([1]) + len(body).to_bytes(2, "big") + body + b"sig"
    with pytest.raises(module.SealError) as refused:
        module._unpack(packed)
    assert refused.value.code == "seal_malformed"
    # … and exactly at the limit it is not refused for its size
    fits = b"\x00\x02{}" + b"A" * (module.SEALED_TOKEN_MAX_CHARS - 4)
    body = zlib.compress(fits, 9)
    assert module._unpack(bytes([1]) + len(body).to_bytes(2, "big") + body + b"sig")


@pytest.mark.parametrize("module", [codec, lambda_codec], ids=["hub", "lambda"])
@pytest.mark.parametrize("form", ["text", "long-signature"])
def test_an_opened_token_longer_than_the_limit_is_refused_whatever_inflated(module, form):
    """Nothing is inflated past the limit here — the text form is not inflated at all, and
    the packed form's signature rides outside the deflated part — so only the bound on the
    OPENED token refuses these."""
    import zlib

    over = module.SEALED_TOKEN_MAX_CHARS + 1
    if form == "text":
        packed = bytes([0]) + b"x" * over
    else:
        body = zlib.compress(b"\x00\x02{}{}", 9)
        packed = bytes([1]) + len(body).to_bytes(2, "big") + body + bytes(over)
    assert len(module._unpack(packed)) > module.SEALED_TOKEN_MAX_CHARS  # it does unpack
    with pytest.raises(module.SealError) as refused:
        module.open_token(_sealed_raw(packed), key=KEY, aad=AAD)
    assert refused.value.code == "seal_malformed"
    # one character shorter in the text form opens
    assert module.open_token(_sealed_raw(bytes([0]) + b"x" * (over - 1)), key=KEY, aad=AAD)
