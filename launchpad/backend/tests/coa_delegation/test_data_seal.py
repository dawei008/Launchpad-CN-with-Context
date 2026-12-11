"""The person's COA token encrypted for the DATA SERVICE before it is sealed for the gateway
(contract amendment 20; ``services/coa_data_seal.py``, ``coa_seal.sealed_claim``,
``policy_gateway_state.data_key``).

Every sealed turn here is opened twice with the other sides' own rules: by the
interceptor's code (unchanged — it finds an envelope where it used to find the token) and
then the way the data service does it — KMS decrypts the envelope's ciphertext under the
envelope's context, and the plaintext unpacks to the person's token. ``Kms`` stands for the
key service: it encrypts and decrypts under a context, and its ciphertext is 214 bytes
longer than its plaintext, as the real one's was measured to be.

The rules the review of the design (2026-12-10, §10) asks a test for, by number:
10 — a recorded key and KMS failing, refusing or timing out: nothing is sealed;
11 — KMS answering for another key: nothing is sealed;
12 — a key once recorded stays; without it the token is not sealed in the clear by accident;
14 — how many groups a person may be in before the principal token is too large.
(13, the leak walks, is ``test_guard.py`` / ``test_data_seal_leaks.py``.)
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from app.core.db import SessionLocal
from app.policy.contracts import codec
from app.policy.interceptor import codec as interceptor_codec
from app.services import coa_data_seal, coa_delegation, coa_seal, policy_gateway_state
from tests.coa_delegation.conftest import (
    ADA,
    BUCKET,
    FUNCTION,
    GW,
    WS,
    Interceptor,
    at_gateway,
    make_agent,
    principal_of,
    principal_token_of,
    signed_in,
    synthetic_jwt,
    turn,
    why_of,
)
from tests.coa_delegation.conftest import DATA_KEY as KEY

OTHER_KEY = "arn:aws-cn:kms:cn-northwest-1:111122223333:key/99999999-2222-4333-8444-555555555555"
MARK = "do-not-log-this-text"


def error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": MARK}}, "Encrypt")


@pytest.fixture(autouse=True)
def _data_target(coa_target):
    """Every test here runs the interceptor configured for the data target."""


def envelope_of(data, agent, attached, carrier_on) -> str:
    """What the interceptor writes under ``coa/user-token`` for the last turn."""
    return at_gateway(data, agent, attached, carrier_on)["coa/user-token"]


# ── a sealed turn with the key recorded ────────────────────────────────────────


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_the_interceptor_finds_an_envelope_and_the_data_service_opens_it_to_the_persons_token(
        browser, provider, admin, data, carrier_on, attached, data_key, method):
    user = signed_in(browser, provider, admin)
    agent = make_agent(method)
    turn(agent, principal_of(user))
    token = principal_token_of(data)
    _header, claims = codec.decode_unverified(token)
    envelope = envelope_of(data, agent, attached, carrier_on)
    assert envelope.startswith("lpe1.") and envelope.count(".") == 2
    opened, context = data_key.opened(envelope)
    assert opened == provider.access_tokens[-1]
    # bound to this agent, this person (a digest: CloudTrail shows the context), this
    # principal token and its expiry
    assert context == {"lp:use": "coa-user-token/1", "lp:agt": agent.id,
                       "lp:sub": coa_data_seal.subject_digest(ADA["sub"]),
                       "lp:jti": claims["jti"], "lp:exp": str(claims["exp"])}
    assert ADA["sub"] not in json.dumps(context)
    # one request per trade, naming the recorded key by its ARN and the algorithm
    (request,) = data_key.requests
    assert (request["KeyId"], request["EncryptionAlgorithm"]) == (KEY, "SYMMETRIC_DEFAULT")
    assert request["EncryptionContext"] == context
    assert request["Plaintext"] == codec.packed_token(provider.access_tokens[-1])
    # nothing of the token is in what the runtime received, and nothing of it is what the
    # interceptor wrote
    sent = json.dumps(data.payloads()[-1])
    for part in provider.access_tokens[-1].split(".")[1:]:
        assert part not in sent and part not in envelope
    assert len(token) <= codec.MAX_TOKEN_CHARS


def test_the_caller_reference_and_the_claim_are_as_before(
        browser, provider, admin, data, carrier_on, attached, data_key):
    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    turn(agent, principal_of(user))
    coa = codec.decode_unverified(principal_token_of(data))[1]["coa"]
    assert set(coa) == {"sub", "k", "v", "ref"} and coa["sub"] == ADA["sub"]
    meta = at_gateway(data, agent, attached, carrier_on)
    assert meta["coa/caller-ref"] == {"agentId": agent.id, "userSub": ADA["sub"], **coa["ref"]}


def test_without_a_recorded_key_the_token_is_sealed_as_every_release_before_did(
        browser, provider, admin, data, carrier_on, attached, data_kms):
    """An environment the attach step has not given a key yet (the minutes of an upgrade
    between the host's update and its attach step): the gateway layer alone."""
    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    turn(agent, principal_of(user))
    assert envelope_of(data, agent, attached, carrier_on) == provider.access_tokens[-1]
    assert data_kms.requests == []


def test_the_gateway_layer_stores_the_ciphertext_as_bytes_not_as_base64_of_base64(
        data_kms):
    """The envelope is three canonical base64url segments, which the packer of the gateway
    layer stores as bytes: what the principal token pays for the envelope is the
    ciphertext's length, not four thirds of it."""
    token = synthetic_jwt("sub-ada")
    claims = {"jti": "j" * 22, "ws": "default", "agt": "a" * 32, "exp": 1795947330}
    envelope = coa_data_seal.seal(token, claims=claims, sub="sub-ada", key_arn=KEY, kms=data_kms)
    packed = codec._pack(envelope)
    assert packed[0] == codec._PACKED and codec._unpack(packed) == envelope
    assert len(packed) < len(envelope) * 0.8


# ── 10, 11: the key service does not do it ─────────────────────────────────────

FAILURES = [
    error("AccessDeniedException"), error("DisabledException"), error("NotFoundException"),
    error("KMSInvalidStateException"), error("ThrottlingException"),
    error("KMSInternalException"), error("DependencyTimeoutException"),
    EndpointConnectionError(endpoint_url=f"https://kms.example/{MARK}"),
    ReadTimeoutError(endpoint_url=f"https://kms.example/{MARK}"),
    RuntimeError(MARK),
]


def _named(failure: Exception) -> str:
    response = getattr(failure, "response", None) or {}
    return str(response.get("Error", {}).get("Code") or type(failure).__name__)


@pytest.mark.parametrize("failure", FAILURES, ids=_named)
def test_a_recorded_key_that_does_not_answer_seals_nothing(
        browser, provider, admin, data, carrier_on, attached, data_key, failure, caplog):
    """Refused, timed out, throttled, the key disabled or gone: the turn's principal token
    carries the reason and NO sealed value — never the clear token sealed instead — and
    the interceptor refuses the data call with that reason."""
    data_key.fail = failure
    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    with caplog.at_level(logging.DEBUG):
        turn(agent, principal_of(user))
    claims = codec.decode_unverified(principal_token_of(data))[1]
    assert claims["coa"] == {"why": "seal_unavailable"} and why_of(data) == "seal_unavailable"
    out = Interceptor(attached, carrier_on, agent).call(principal_token_of(data))
    assert "transformedGatewayRequest" not in out
    denied = json.dumps(out)
    assert "coa_identity_required" in denied and "seal_unavailable" in denied
    # the line names the key's tail and the code; nothing of KMS's text, nothing of the token
    logged = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    assert MARK not in logged and "…555555555555" in logged
    for part in provider.access_tokens[-1].split(".")[1:]:
        assert part not in logged
    plaintext = codec.packed_token(provider.access_tokens[-1])
    for form in (base64.b64encode(plaintext).decode(), codec.b64url(plaintext), plaintext.hex()):
        assert form not in logged


def test_an_answer_for_another_key_seals_nothing(
        browser, provider, admin, data, carrier_on, attached, data_key):
    """KMS encrypted — under another key than the one recorded for this gateway (an alias
    that was pointed elsewhere would do this, which is why the hub names an ARN and reads
    the answer): the ciphertext is thrown away."""
    data_key.answers_as = OTHER_KEY
    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    turn(agent, principal_of(user))
    assert why_of(data) == "seal_unavailable"
    assert "v" not in codec.decode_unverified(principal_token_of(data))[1]["coa"]


@pytest.mark.parametrize("answer", [{}, {"KeyId": KEY}, {"KeyId": KEY, "CiphertextBlob": b""},
                                    {"KeyId": KEY, "CiphertextBlob": "text"}])
def test_an_answer_without_a_ciphertext_is_not_an_envelope(data_kms, answer):
    data_kms.encrypt = lambda **_request: answer
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.seal(synthetic_jwt("sub-ada"), claims={
            "jti": "j", "ws": "default", "agt": "a", "exp": 1}, sub="s", key_arn=KEY, kms=data_kms)
    assert failed.value.code in ("data_key_unavailable", "data_key_mismatch")


def test_a_token_too_long_for_the_key_service_is_too_large_not_sealed_in_the_clear(data_kms):
    """KMS takes 4096 bytes. A token that packs to more is not sealed at all — and the
    reason the turn states is the one for a token that does not fit."""
    long_token = ".".join((codec.b64url(b'{"alg":"RS256"}'), codec.b64url(os.urandom(6000)),
                           codec.b64url(os.urandom(256))))
    assert len(codec.packed_token(long_token)) > coa_data_seal.MAX_PLAINTEXT_BYTES
    claims = {"jti": "j", "ws": "default", "agt": "a", "exp": 1, "p": {"kind": "user"}}
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.seal(long_token, claims=claims, sub="s", key_arn=KEY, kms=data_kms)
    assert failed.value.code == "token_too_large" and data_kms.requests == []
    seal = coa_seal.GatewaySeal(ctx=WS, bucket=BUCKET, gateway_id=GW, data_key=KEY)
    object.__setattr__(seal, "key", lambda: ("s1700000000-abcdef12", bytes(32)))
    delegation = coa_delegation.Delegation(
        caller={"userSub": "s"}, tools="coa___", gateway="https://gw", token=long_token,
        seal=seal)
    assert delegation.claim(claims) == {"why": "token_too_large"}


@pytest.mark.parametrize("key", ["", "alias/launchpad-coa-user-token-t1",
                                 "11111111-2222-4333-8444-555555555555", KEY + "0",
                                 KEY.replace(":key/", ":alias/")])
def test_what_is_not_a_key_arn_is_never_sent_to_the_key_service(data_kms, key):
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.probe(key, kms=data_kms)
    assert failed.value.code == "data_key_invalid" and data_kms.requests == []


# ── 12: a key once recorded stays ──────────────────────────────────────────────


def test_attaching_again_and_detaching_leave_the_recorded_key(app):
    with SessionLocal() as db:
        assert policy_gateway_state.data_key(db, GW) is None
        assert policy_gateway_state.record_data_key(db, GW, KEY) is True
        # the key is in place before the gateway reads "attached"
        assert not policy_gateway_state.gateway_interceptor_attached(db, GW)
        assert policy_gateway_state.record_data_key(db, GW, KEY) is False
        policy_gateway_state.record_attach(db, GW, FUNCTION)
        assert policy_gateway_state.data_key(db, GW) == KEY
        policy_gateway_state.record_detach(db, GW)
        policy_gateway_state.record_attach(db, GW, FUNCTION)
        assert policy_gateway_state.data_key(db, GW) == KEY
        assert policy_gateway_state.attachment(db, GW)["data_key_arn"] == KEY
        assert policy_gateway_state.forget_data_key(db, GW) == KEY
        assert policy_gateway_state.data_key(db, GW) is None
        assert policy_gateway_state.forget_data_key(db, GW) is None
        assert policy_gateway_state.gateway_interceptor_attached(db, GW)


def test_the_seal_of_a_workspace_carries_the_recorded_key_only_while_attached(attached, app):
    assert coa_seal.for_workspace(WS).data_key is None
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, GW, KEY)
    assert coa_seal.for_workspace(WS).data_key == KEY
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW)
    assert coa_seal.for_workspace(WS) is None  # no interceptor: nothing is sealed at all


def test_a_recorded_key_whose_service_is_gone_is_not_a_reason_to_seal_the_clear_token(
        browser, provider, admin, data, carrier_on, attached, data_key, monkeypatch):
    """The whole of the hub's KMS client failing to be built (no region, no credentials)
    is the same refusal as KMS saying no."""
    def broken():
        raise RuntimeError(MARK)

    monkeypatch.setattr(coa_data_seal, "_kms", broken)
    user = signed_in(browser, provider, admin)
    agent = make_agent("harness")
    turn(agent, principal_of(user))
    assert why_of(data) == "seal_unavailable"


# ── the probe ──────────────────────────────────────────────────────────────────


def test_the_probe_encrypts_random_bytes_for_the_real_use_under_an_expired_context(data_kms):
    coa_data_seal.probe(KEY, kms=data_kms)
    coa_data_seal.probe(KEY, kms=data_kms)
    one, two = data_kms.requests
    assert one["KeyId"] == KEY and one["EncryptionContext"] == {
        "lp:use": "coa-user-token/1", "lp:agt": "probe",
        "lp:sub": coa_data_seal.subject_digest("probe"), "lp:jti": "probe", "lp:exp": "0"}
    assert len(one["Plaintext"]) == 64 and one["Plaintext"] != two["Plaintext"]


@pytest.mark.parametrize("failure", FAILURES[:4], ids=_named)
def test_the_probe_fails_when_the_key_service_does(data_kms, failure):
    data_kms.fail = failure
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.probe(KEY, kms=data_kms)
    assert failed.value.code == "data_key_unavailable" and MARK not in str(failed.value)
    assert failed.value.__cause__ is None  # the request the error belongs to is not kept


@pytest.mark.parametrize("named", ["absent", None, "", 0])
def test_an_answer_that_names_no_key_seals_nothing(data_kms, named):
    """A real ciphertext and no word of which key made it (the real service always says):
    the hub cannot tell that it was the key recorded for the gateway, so the ciphertext is
    thrown away like one that names another key — by the seal and by the attach step's
    probe alike."""
    encrypt = data_kms.encrypt

    def unnamed(**request):
        answer = encrypt(**request)
        if named == "absent":
            del answer["KeyId"]
        else:
            answer["KeyId"] = named
        return answer

    data_kms.encrypt = unnamed
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.seal(synthetic_jwt("sub-ada"), claims={
            "jti": "j", "ws": "default", "agt": "a", "exp": 1}, sub="s", key_arn=KEY, kms=data_kms)
    assert failed.value.code == "data_key_mismatch"
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.probe(KEY, kms=data_kms)
    assert failed.value.code == "data_key_mismatch"
    assert len(data_kms.blobs) == 2  # KMS encrypted both times; neither ciphertext was used


def test_the_probe_reads_the_answers_key(data_kms):
    data_kms.answers_as = OTHER_KEY
    with pytest.raises(coa_data_seal.SealFailed) as failed:
        coa_data_seal.probe(KEY, kms=data_kms)
    assert failed.value.code == "data_key_mismatch"


@pytest.mark.parametrize(("arn", "why"), [
    (KEY, None),
    ("alias/launchpad-coa-user-token-t1", "not the ARN of a KMS key"),
    (KEY.replace("cn-northwest-1", "cn-north-1"), "another region"),
    (KEY.replace("111122223333", "444455556666"), "another account"),
    (KEY.replace("aws-cn", "aws"), "another partition"),
    (KEY.upper(), "not the ARN of a KMS key"),
])
def test_which_keys_may_be_recorded(arn, why):
    problem = coa_data_seal.key_problem(arn, WS)
    assert (problem is None) if why is None else (why in problem)


# ── the principal token's size (amendment 20; review §6 a, rule 14) ────────────


def test_the_limit_is_the_same_in_both_copies_of_the_codec_and_in_the_job_credential():
    from app.policy import contracts

    assert codec.MAX_TOKEN_CHARS == interceptor_codec.MAX_TOKEN_CHARS == 6144
    schema = json.loads((contracts_dir() / "eval_tokens.schema.json").read_text())
    assert schema["properties"]["token"]["maxLength"] == codec.MAX_TOKEN_CHARS
    assert contracts  # the package the schema lives in


def contracts_dir():
    from pathlib import Path

    return Path(codec.__file__).resolve().parent


def _token_with_groups(count: int, rng: random.Random) -> str:
    """A data token shaped like the bundled identity provider's (the claims a real one
    carries, measured on a deployed environment: 16 of them and ``groups``), in ``count``
    groups of 15 characters that do not compress into each other."""
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    text = lambda n: "".join(rng.choice(alphabet) for _ in range(n))  # noqa: E731
    header = {"alg": "RS256", "typ": "JWT", "kid": text(43)}
    claims = {
        "exp": 1795948230, "iat": 1795947330, "auth_time": 1795940000, "jti": text(36),
        "iss": "https://203.0.113.10/idp/realms/platform", "aud": "coa-mcp-delegated",
        "sub": f"{text(8)}-{text(4)}-{text(4)}-{text(4)}-{text(12)}", "typ": "Bearer",
        "azp": "launchpad-web", "sid": text(36), "acr": "1",
        "scope": "openid email profile", "email_verified": True, "locale": "zh-CN",
        "preferred_username": text(10), "email": f"{text(10)}@example.com",
        **({"groups": [text(15) for _ in range(count)]} if count else {}),
    }
    return ".".join((codec.b64url(json.dumps(header, separators=(",", ":")).encode()),
                     codec.b64url(json.dumps(claims, separators=(",", ":")).encode()),
                     codec.b64url(bytes(rng.randrange(256) for _ in range(256)))))


def _principal_token_chars(count: int, *, data_key: str | None) -> int:
    """The size of a console turn's principal token for a person in ``count`` groups."""
    from app.services import principal_token

    rng = random.Random(count)
    claims = principal_token.build_claims(
        principal=principal_token.TokenPrincipal.user("u" * 10, role="member", user_id="7" * 32),
        workspace_id="default", agent_id="a" * 32, channel="chat", session_id="s" * 40,
        tsv=1, method="harness")
    coa = coa_seal.sealed_claim(
        claims, token=_token_with_groups(count, rng), sub="f" * 36,
        ref={"sessionId": "s" * 40, "turn": "t" * 32, "entry": "console"},
        key=("s1795947330-abcdef12", bytes(32)), data_key=data_key)
    return codec.token_chars({**claims, "coa": coa}, kid="k" * 36)


def _most_groups(limit: int, *, data_key: str | None) -> int:
    count = 0
    while _principal_token_chars(count + 1, data_key=data_key) <= limit:
        count += 1
    return count


def test_how_many_groups_a_person_may_be_in(data_kms):
    """Encrypted for the data service the sealed value is longer — KMS's ciphertext is 214
    bytes more than its plaintext — so the principal token's limit went from 4096 to 6144
    characters with it. A person in more groups than fit is refused (``token_too_large``);
    that number must not be smaller than it was before the envelope, and it is pinned so
    that whoever moves the limit or the envelope reads what it does to people."""
    before = _most_groups(4096, data_key=None)     # 1.0.10: no envelope, 4096
    now = _most_groups(codec.MAX_TOKEN_CHARS, data_key=KEY)
    held_back = _most_groups(4096, data_key=KEY)   # the envelope under the old limit
    assert (before, held_back, now) == (BEFORE, HELD_BACK, NOW)
    assert now >= before > held_back


# Groups of 15 characters, for a console turn whose other claims are the smallest a turn has
# (no declared peer, no policy engine). A real turn's other claims are longer, so the three
# numbers are smaller there by the same amount each — on the deployed environment the first
# was estimated at about 50 —; what holds everywhere is their order.
BEFORE, HELD_BACK, NOW = 85, 55, 155
