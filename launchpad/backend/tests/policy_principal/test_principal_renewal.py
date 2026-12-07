"""A turn that outlives its 15-minute principal token is handed a renewed one (the mechanism
of ``services/turn_credentials.py``, shared with the user's COA token). A renewed token is
the SAME token again with a later window: the same turn, principal and policy session — so
everything the Gateway interceptor and the engine decide on (``psid``, ``tsv``, the
session's start) is what it would have been with the first token, and nothing the principal
became since is picked up. ``sst`` carries the first token's ``iat`` for that."""

from __future__ import annotations

import copy
import json

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, User
from app.policy import contracts
from app.policy.contracts import codec
from app.policy.interceptor import core
from app.schemas.agent import AgentSpec
from app.services import policy_enforcement, principal_mint, principal_token
from tests.policy_principal.conftest import load_fixture
from tests.policy_principal.test_interceptor import (
    NOW,
    ROLE_ARN,
    World,
    _claims,
    call_event,
    error_of,
    forwarded,
)
from tests.policy_principal.test_principal_token import KEY_ID, StubKms

BASE = _claims("user_member_chat")
UNCHANGED = sorted(set(BASE) - {"jti", "iat", "exp"})


@pytest.fixture
def kms(signer, monkeypatch) -> StubKms:
    stub = StubKms(signer)
    principal_mint.reset_signer()
    monkeypatch.setattr(principal_token, "hub_signer",
                        lambda: principal_token.KmsSigner(stub, "alias/launchpad-principal"))
    yield stub
    principal_mint.reset_signer()


# ─── the claims ────────────────────────────────────────────────────────────────


def test_a_renewed_token_is_the_same_token_with_a_later_window():
    renewed = principal_token.renewed_claims(BASE, now=BASE["iat"] + 720)
    for name in UNCHANGED:  # the turn, the principal, the policy session
        assert renewed[name] == BASE[name], name
    assert renewed["iat"] == BASE["iat"] + 720
    assert renewed["exp"] - renewed["iat"] == BASE["exp"] - BASE["iat"] == 900
    assert renewed["jti"] != BASE["jti"]
    assert renewed["sst"] == BASE["iat"]  # when the turn's FIRST token was issued
    assert set(renewed) == set(BASE) | {"sst"}


def test_every_further_renewal_keeps_the_first_tokens_start():
    claims = BASE
    for step in (720, 1440, 2160, 2880):
        claims = principal_token.renewed_claims(claims, now=BASE["iat"] + step)
        assert claims["sst"] == BASE["iat"] and claims["iat"] == BASE["iat"] + step
        assert claims["psid"] == BASE["psid"] and claims["tsv"] == BASE["tsv"]


@pytest.mark.parametrize("case", [c["name"] for c in load_fixture("claims_valid.json")["cases"]])
def test_every_valid_claim_set_renews_to_a_valid_one(case):
    """Engine-session claims, peers in the audience, every principal kind and channel."""
    import jsonschema

    claims = _claims(case)
    renewed = principal_token.renewed_claims(claims, now=claims["iat"] + 600)
    jsonschema.Draft202012Validator(contracts.load_schema("principal_token_claims")).validate(
        renewed)
    for name in set(claims) - {"jti", "iat", "exp"}:
        assert renewed[name] == claims[name], name


def test_claims_that_cannot_be_a_token_are_not_signed_again():
    broken = {**BASE, "ch": "carrier-pigeon"}
    with pytest.raises(principal_token.PrincipalTokenUnavailable) as refused:
        principal_token.renewed_claims(broken, now=BASE["iat"] + 10)
    assert "ch" in str(refused.value) and "carrier-pigeon" not in str(refused.value)


# ─── the verifier ──────────────────────────────────────────────────────────────


def verify(signer, claims: dict, now: float) -> dict:
    return codec.verify_token(
        signer.token(claims), {signer.kid: signer.public_key}, now=now,
        workspace_id=claims["ws"], env=claims["env"], agent_id=claims["agt"]).claims


def test_the_renewed_token_verifies_after_the_first_has_expired(signer):
    late = BASE["exp"] + 200  # past the first token's expiry and the 60-second skew
    with pytest.raises(codec.PrincipalTokenError) as expired:
        verify(signer, BASE, late)
    assert expired.value.code == "expired"
    renewed = principal_token.renewed_claims(BASE, now=BASE["iat"] + 720)
    assert verify(signer, renewed, late)["sst"] == BASE["iat"]


@pytest.mark.parametrize("sst", [BASE["iat"] + 1, BASE["exp"], -1, "1793022000", 1.5, True, None])
def test_a_start_after_the_tokens_own_issue_or_of_another_type_is_refused(signer, sst):
    with pytest.raises(codec.PrincipalTokenError) as refused:
        verify(signer, {**BASE, "sst": sst}, BASE["iat"] + 10)
    assert refused.value.code == "bad_claims"


@pytest.mark.parametrize("sst", [0, BASE["iat"] - 3000, BASE["iat"]])
def test_a_start_at_or_before_the_tokens_issue_is_accepted(signer, sst):
    assert verify(signer, {**BASE, "sst": sst}, BASE["iat"] + 10)["sst"] == sst


def test_a_renewed_token_cannot_be_given_a_longer_life(signer):
    renewed = principal_token.renewed_claims(BASE, now=BASE["iat"] + 720)
    with pytest.raises(codec.PrincipalTokenError) as refused:
        verify(signer, {**renewed, "exp": renewed["iat"] + 3600}, renewed["iat"] + 10)
    assert refused.value.code == "ttl_too_long"


# ─── the interceptor and the engine ────────────────────────────────────────────


def decide_request(world: World) -> dict:
    return next(payload for path, _e, payload, _t in reversed(world.requests)
                if path == "/v1/decide")


def test_the_engine_is_told_the_turns_start_not_the_renewals(signer, hmac_key):
    """`session_started_at` decides `history_lost` (a store epoch that began after the
    session): a renewal must not make a turn that started before the loss look younger."""
    world = World(signer, hmac_key)
    world.run(call_event(world.token(BASE)))
    first = decide_request(world)
    assert first["session_started_at"] == BASE["iat"]

    renewed = principal_token.renewed_claims(BASE, now=BASE["iat"] + 720)
    late = World(signer, hmac_key)
    late.deps.clock = lambda: float(BASE["exp"] + 200)
    out = late.run(call_event(late.token(renewed)))
    assert error_of(out) is None and forwarded(out)["params"]["name"]
    second = decide_request(late)
    assert second["session_started_at"] == BASE["iat"] != renewed["iat"]
    # the same policy session, the same temporal-set version, the same principal
    for name in ("session", "tsv", "principal", "agent", "ws"):
        assert second[name] == first[name], name
    (line,) = late.decisions()
    assert line["decision"] == "allow" and line["session_psid"] == BASE["psid"]


def test_at_that_moment_the_first_token_is_refused(signer, hmac_key):
    world = World(signer, hmac_key)
    world.deps.clock = lambda: float(BASE["exp"] + 200)
    error = error_of(world.run(call_event(world.token(BASE))))
    assert error and error["data"]["reason_code"] == "principal_invalid"
    assert "expired" in json.dumps(world.audit)


def test_a_session_a_temporal_publish_invalidated_stays_invalidated(signer, hmac_key):
    """The renewed token carries the turn's `tsv`, never the one current at renewal — a
    session the engine has superseded is refused with the renewed token as with the first."""
    world = World(signer, hmac_key)
    renewed = principal_token.renewed_claims(BASE, now=NOW)
    assert renewed["tsv"] == BASE["tsv"]

    for engine in world.engines:  # the engine's answer to a superseded temporal set
        engine.force_error = {"status": 409, "code": "session_invalidated",
                              "message": "temporal set superseded"}
    for token in (world.token(BASE), world.token(renewed)):
        error = error_of(world.run(call_event(token)))
        assert error is not None and error["data"]["reason_code"] == "session_invalidated", error
        assert decide_request(world)["tsv"] == BASE["tsv"]


def test_a_token_without_the_claim_starts_its_session_at_iat(signer, hmac_key):
    world = World(signer, hmac_key)
    world.run(call_event(world.token(BASE)))
    assert decide_request(world)["session_started_at"] == BASE["iat"]
    principal = core.Principal.of_claims(copy.deepcopy(BASE))
    assert principal.iat == BASE["iat"]
    assert core.Principal.of_claims({**BASE, "sst": BASE["iat"] - 500}).iat == BASE["iat"] - 500


# ─── the hub: signing it again, and for whom not ───────────────────────────────


def user_row() -> User:
    """An approved member account, as a sign-in and an administrator's approval leave it."""
    from tests import accounts

    accounts.first_sign_in("hr-intern")
    user_id = accounts.approve("hr-intern")
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        db.expunge(user)
        return user
    finally:
        db.close()


def minted(signer, **principal) -> str:
    claims = {**BASE, "p": {**BASE["p"], **principal}}
    claims["p"] = {k: v for k, v in claims["p"].items() if v is not None}
    return signer.token(claims)


def test_the_hub_signs_the_renewal_with_its_key_and_the_tokens_own_lifetime(signer, kms):
    user = user_row()
    token = minted(signer, user_id=user.id)
    renewed, lifetime = principal_mint.renew_for_turn(token)
    assert lifetime == 900 and renewed != token
    claims = codec.verify_token(
        renewed, {KEY_ID: signer.public_key}, now=__import__("time").time(),
        workspace_id=BASE["ws"], env=BASE["env"], agent_id=BASE["agt"]).claims
    assert claims["sst"] == BASE["iat"] and claims["p"]["user_id"] == user.id
    assert [name for name, _ in kms.calls].count("sign") == 1


@pytest.mark.parametrize("change", [
    {"status": "disabled"}, {"status": "pending"}, {"role": "admin"},
    {"expires_at": "past"}, "deleted",
])
def test_a_user_who_may_not_act_any_more_gets_no_renewal(signer, kms, change):
    from datetime import UTC, datetime, timedelta

    user = user_row()
    token = minted(signer, user_id=user.id)
    db = SessionLocal()
    try:
        row = db.get(User, user.id)
        if change == "deleted":
            db.delete(row)
        elif "expires_at" in change:
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        else:
            for name, value in change.items():
                setattr(row, name, value)
        db.commit()
    finally:
        db.close()
    with pytest.raises(principal_mint.RenewalRefused):
        principal_mint.renew_for_turn(token)
    assert [name for name, _ in kms.calls].count("sign") == 0  # nothing was signed


def test_the_builtin_administrator_and_the_hub_itself_are_renewed(signer, kms):
    for token in (minted(signer, user_id=None, id="operator", role="admin"),
                  signer.token(_claims("system_hub") if any(
                      c["name"] == "system_hub" for c in load_fixture(
                          "claims_valid.json")["cases"]) else {
                      **BASE, "ch": "system", "p": {"kind": "system", "id": "hub",
                                                    "label": "system:hub"}})):
        assert principal_mint.renew_for_turn(token)[1] == 900


def test_a_token_of_a_principal_kind_the_hub_does_not_issue_is_not_renewed(signer, kms):
    """A token whose principal is neither a user nor a system principal (an `api_key`):
    the hub has no such principal, so the turn gets nothing more."""
    token = signer.token({**BASE, "ch": "v1", "p": {"kind": "api_key", "id": "key_demo0001",
                                                    "label": "demo"}})
    with pytest.raises(principal_mint.RenewalRefused):
        principal_mint.renew_for_turn(token)
    assert [name for name, _ in kms.calls].count("sign") == 0


def test_a_signature_that_cannot_be_had_is_not_a_refusal(signer, kms, monkeypatch):
    user = user_row()
    token = minted(signer, user_id=user.id)

    def down(**_kw):
        raise ConnectionError("kms unreachable")

    monkeypatch.setattr(kms, "sign", down)
    with pytest.raises(principal_token.PrincipalTokenUnavailable):
        principal_mint.renew_for_turn(token)


# ─── which runtimes can take a renewal ─────────────────────────────────────────

GATEWAY = {"type": "gateway", "name": "hr-database", "config": {}}


@pytest.mark.parametrize("method, spec, takes", [
    ("harness", {"tools": [GATEWAY]}, True),
    ("harness", {"tools": [GATEWAY], "harness_template": "deepseek"}, True),
    ("zip_runtime", {"tools": [GATEWAY]}, True),
    ("zip_runtime", {"tools": [GATEWAY], "protocol": "a2a"}, False),
    ("zip_runtime", {"tools": [GATEWAY], "code_bundle": {"s3_uri": "s3://b/k.zip"}}, False),
    ("byoc", {"tools": [GATEWAY]}, False),
    ("harness", {"tools": []}, False),
    ("harness", {"tools": [{"type": "builtin", "name": "calculator"}]}, False),
])
def test_only_a_runtime_with_the_platforms_own_entrypoint_is_renewed(method, spec, takes):
    agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="a", method=method, status="active",
                  spec=spec)
    assert principal_mint.turn_renewable(agent) is takes


@pytest.mark.parametrize("method, extra", [
    ("harness", {}), ("zip_runtime", {}), ("zip_runtime", {"protocol": "a2a"}),
    ("zip_runtime", {"tools": []}), ("harness", {"tools": []}),
])
def test_that_is_the_rule_the_deploy_renders_the_carrier_by(method, extra, monkeypatch):
    """`turn_renewable` reads off the stored spec what `principal_carrier_for` decided at
    deploy time: where the two disagree a renewal would be sent to code that cannot take it."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", True)
    fields = {"name": "renewal-agent", "method": method, "system_prompt": "x",
              "tools": [GATEWAY], **extra}
    spec = AgentSpec(**fields)
    agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="renewal-agent", method=method,
                  status="active", spec=spec.model_dump())
    db = SessionLocal()
    try:
        assert principal_mint.turn_renewable(agent) is policy_enforcement.principal_carrier_for(
            db, agent, spec)
    finally:
        db.close()


def test_the_caller_arn_of_these_fixtures_is_the_governed_agents():
    assert ROLE_ARN.endswith("hr-helpdesk-ab12cd34")
