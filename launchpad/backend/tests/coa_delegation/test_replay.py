# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""A replay the platform runs reads data through COA as the person who STARTED it
(docs/cn/interfaces/coa-delegation.md §4.1, contract I9 v3):
the job's credential carries that person's own access token — traded from one of their live
sign-ins, again at every re-issue — and where no token of that person can be had the replay
is refused. It is never sent without one: a replay is nobody's but its initiator's, and COA
refuses a call that names no user."""

from __future__ import annotations

import json
import logging

import jwt
import pytest

from app.core.db import DEFAULT_WORKSPACE_ID
from app.evaluation import jobs
from app.services import coa_delegation, eval_tokens, idp_directory
from app.services import invoke as invoke_service
from app.services.strands_eval import principal_tokens as worker_tokens
from app.services.strands_eval import runtime_invoke
from tests import oidc_fakes
from tests.coa_delegation.conftest import (
    ADA,
    BOB,
    GATEWAY_URL,
    HR_REF,
    console,
    make_agent,
    oidc_rows,
    principal_of,
    signed_in,
)
from tests.conftest import ws_ctx
from tests.oidc_fakes import CLIENT_ID, ISSUER
from tests.policy_fakes import publish_seal_keys
from tests.policy_principal.test_eval_tokens import _S3, BUCKET, _row, s3  # noqa: F401

WS = ws_ctx({"gateway_url": GATEWAY_URL, "gateway_id": "gw-t1", "artifacts_bucket": BUCKET},
            region="cn-northwest-1", id=DEFAULT_WORKSPACE_ID)
SID = "r" * 40
BUILTIN_ADMIN = eval_tokens.Initiator(username="operator", role="admin")


@pytest.fixture
def sealed_gateway(s3, app):  # noqa: F811
    """The gateway's interceptor is verified attached and the gateway has a seal key: where
    a replay's COA token is sealed into the job's principal token (contract amendment 18).
    Without it a data agent is not replayed at all."""
    from app.core.db import SessionLocal
    from app.services import coa_seal, policy_gateway_state

    coa_seal.reset_cache()
    with SessionLocal() as db:
        policy_gateway_state.record_attach(db, "gw-t1", "arn:aws-cn:lambda:::function:x")
        db.commit()
    coa_seal.ensure(WS, BUCKET, "gw-t1")
    publish_seal_keys(WS, BUCKET, "gw-t1")  # the hub seals only with a key a live bundle names
    yield s3
    coa_seal.reset_cache()


def sealed_in(s3: _S3, principal_token: str) -> tuple[str, dict]:
    """``(the COA token sealed in a principal token, its coa claim)`` — opened the way the
    interceptor opens it, with the gateway's key."""
    from app.policy.contracts import codec
    from app.policy.interceptor.bundle import seal_key_key

    claims = codec.decode_unverified(principal_token)[1]
    coa = claims["coa"]
    key = s3.objects[seal_key_key("gw-t1", coa["k"])]
    return codec.open_token(coa["v"], key=key, aad=codec.seal_aad(
        claims, sub=coa["sub"], kid=coa["k"])), coa


def writes(s3: _S3) -> list[tuple[str, str]]:
    """What was written to the bucket for a JOB — the gateway's seal key and bundle, which
    the ``sealed_gateway`` fixture created, are not."""
    from app.policy.interceptor.bundle import gateway_prefix

    return [call for call in s3.calls if not call[1].startswith(gateway_prefix("gw-t1"))]


def initiator_of(user) -> eval_tokens.Initiator:
    return eval_tokens.Initiator(username=user.username, role=user.role, user_id=user.id)


def _job(agent, job_id: str = "run-coa") -> jobs.JobSpec:
    return jobs.JobSpec(
        job_id=job_id, job_type="batch_eval", attempt=1, workspace={}, sink={},
        spec={"target": {"runtime_arn": agent.arn, "agent_id": agent.id}, "replay": True,
              "sessions": [{"session_id": SID, "prompts": ["revenue by region"]}]})


def _prepare(agent, who, job_id: str = "run-coa", channel: str = "eval"):
    job = _job(agent, job_id)
    marker = eval_tokens.prepare(WS, agent, job, initiator=who, channel=channel,
                                 owner_kind=eval_tokens.OWNER_EVAL_RUN, owner_id=job_id)
    return job, marker


def _file(s3: _S3, job_id: str = "run-coa") -> dict:
    return json.loads(s3.objects[eval_tokens.tokens_key(job_id)])


def claims_of(provider, token: str) -> dict:
    """The access token as COA verifies it (contract §3): signature, issuer, audience."""
    return jwt.decode(token, provider.key.public_key(), algorithms=["RS256"],
                      audience=oidc_fakes.DELEGATED_AUDIENCE, issuer=ISSUER)


def _refused(agent, who) -> eval_tokens.ReplayRefused:
    with pytest.raises(eval_tokens.ReplayRefused) as error:
        _prepare(agent, who)
    return error.value


# ─── the token is the initiator's own ──────────────────────────────────────────


def test_a_replay_of_a_data_agent_carries_its_initiators_own_token(
        browser, provider, admin, carrier_on, sealed_gateway, s3, caplog):
    caplog.set_level(logging.DEBUG)
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    job, marker = _prepare(agent, initiator_of(user))
    # the worker is told of the principal token only: nothing for it to carry to COA
    assert marker == {"principal": True, "coa": False} == job.spec[eval_tokens.SPEC_FLAG]
    body = _file(s3)
    assert set(body) == {"schema", "job_id", "written_at", "token"}
    token, coa = sealed_in(s3, body["token"])
    # whose token, under which key, and what COA is shown of the call: the replay and its job
    assert set(coa) == {"sub", "k", "v", "ref"} and coa["sub"] == ADA["sub"]
    assert coa["ref"] == {"turn": "replay:run-coa", "entry": "replay"}
    claims = claims_of(provider, token)
    assert claims["sub"] == ADA["sub"] and claims["email"] == ADA["email"]
    assert claims["azp"] == CLIENT_ID and claims["exp"] - claims["iat"] == 900
    assert claims["aud"] == oidc_fakes.DELEGATED_AUDIENCE  # that audience and no other
    # the same grant a chat turn of this person makes: one refresh, the sign-in's own scopes
    [form] = provider.refreshes
    assert form["grant_type"] == "refresh_token" and form["scope"] == "openid email profile"
    # the person's token is in no state of the file in the clear, and neither it nor its
    # sealed form is in the ledger, in a log line or in the spec
    row = _row("run-coa")
    assert row.needs_coa is True and row.version == eval_tokens.ROW_VERSION
    assert "coa" not in row.claims
    assert token not in s3.objects[eval_tokens.tokens_key("run-coa")].decode()
    for secret in (token, coa["v"], body["token"]):
        assert secret not in json.dumps([row.claims, row.principal, job.spec])
        assert secret not in caplog.text


def test_the_replayed_turn_reaches_the_runtime_shaped_like_the_persons_own(
        browser, provider, admin, carrier_on, sealed_gateway, s3, data):
    """What the worker puts into ``payload.launchpad`` is what the hub's invoke chain puts
    there for the same person's chat turn — a principal token and nothing for COA: the
    runtime is handed the person's token in neither."""
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    invoke_service.invoke_agent_text(agent, "hi", session_id=SID, actor_id="default",
                                     principal=principal_of(user), workspace=WS)
    chat = data.payloads()[0]["launchpad"]
    job, _marker = _prepare(agent, initiator_of(user))

    class Sink:
        job = type("J", (), {"job_id": "run-coa"})()

        @staticmethod
        def read_object(key):
            return s3.objects.get(key)

    held = worker_tokens.for_sink(job.spec, Sink())
    session = worker_tokens.with_identity(job.spec["sessions"][0], held, job_id="run-coa")
    runtime_invoke.invoke_text(data, agent.arn, "revenue by region", session_id=SID,
                               actor_id=f"{agent.id}__replay-0123456789abcdef-{SID}",
                               launchpad_meta=session["launchpad_meta"])
    replay = data.payloads()[1]["launchpad"]
    # neither carries anything for COA beside the principal token: the person's token is
    # sealed inside it, and only the gateway's interceptor opens it
    assert "coa" not in replay and "coa" not in chat
    assert set(replay) == set(chat) - {"turn"} == {"principal"}
    assert replay["principal"].count(".") == 2 and chat["principal"].count(".") == 2
    (replayed, replay_coa), (chatted, chat_coa) = (
        sealed_in(s3, replay["principal"]), sealed_in(s3, chat["principal"]))
    assert replay_coa["sub"] == chat_coa["sub"] == ADA["sub"]
    assert claims_of(provider, replayed)["sub"] == claims_of(provider, chatted)["sub"] == ADA["sub"]
    assert (replay_coa["ref"]["entry"], chat_coa["ref"]["entry"]) == ("replay", "console")
    assert replay_coa["ref"]["turn"] == "replay:run-coa"


def test_each_initiators_replay_carries_their_token_and_nobody_elses(
        app, provider, admin, carrier_on, sealed_gateway, s3):
    with console(app) as one, console(app) as two:
        ada = signed_in(one, provider, admin, ADA)
        bob = signed_in(two, provider, admin, BOB)
        agent = make_agent()
        _prepare(agent, initiator_of(ada), "run-ada")
        _prepare(agent, initiator_of(bob), "run-bob")
        for job_id, who in (("run-ada", ADA), ("run-bob", BOB)):
            token, coa = sealed_in(s3, _file(s3, job_id)["token"])
            assert claims_of(provider, token)["sub"] == who["sub"]
            assert coa["sub"] == who["sub"] and coa["ref"]["turn"] == f"replay:{job_id}"
        # one job's sealed token does not open under the other job's principal token: the
        # seal is bound to the token's own claims
        from app.policy.contracts import codec
        from app.policy.interceptor.bundle import seal_key_key

        ada_coa = codec.decode_unverified(_file(s3, "run-ada")["token"])[1]["coa"]
        bob_claims = codec.decode_unverified(_file(s3, "run-bob")["token"])[1]
        with pytest.raises(codec.SealError, match="seal_unreadable"):
            codec.open_token(ada_coa["v"], key=s3.objects[seal_key_key("gw-t1", ada_coa["k"])],
                             aad=codec.seal_aad(bob_claims, sub=ada_coa["sub"], kid=ada_coa["k"]))


def test_an_agent_that_cannot_reach_coa_asks_the_provider_nothing(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    user = signed_in(browser, provider, admin)
    _job_, marker = _prepare(make_agent(tools=[HR_REF]), initiator_of(user))
    assert marker == {"principal": True, "coa": False}
    assert "coa" not in _file(s3) and provider.refreshes == []
    assert _row("run-coa").needs_coa is False


# ─── no token of the initiator: the replay is refused ─────────────────────────


def test_the_builtin_administrator_cannot_replay_a_data_agent(
        app, provider, carrier_on, sealed_gateway, s3):
    """The built-in administrator has no identity at the provider, so no token of theirs
    can be had: a replay they start is not sent without one."""
    error = _refused(make_agent(), BUILTIN_ADMIN)
    assert (error.code, error.status_code) == ("evaluation.replay_coa_no_identity", 409)
    assert error.permanent and writes(s3) == [] and provider.refreshes == []
    with pytest.raises(eval_tokens.ReplayRefused) as early:
        eval_tokens.require_sendable(make_agent(name="b"), WS, BUILTIN_ADMIN)
    assert early.value.code == "evaluation.replay_coa_no_identity"
    # an agent without COA tools is the built-in administrator's to replay
    _job_, marker = _prepare(make_agent(tools=[HR_REF], name="hr"), BUILTIN_ADMIN, "run-hr")
    assert marker == {"principal": True, "coa": False}


def _agent_with(method: str, extra: dict, name: str = "analyst"):
    """``make_agent`` with more in the stored spec (a code bundle, another protocol)."""
    from app.core.db import SessionLocal

    agent = make_agent(method, name=name)
    with SessionLocal() as db:
        row = db.get(type(agent), agent.id)
        row.spec = {**row.spec, **extra}
        db.commit()
        db.refresh(row)
        db.expunge(row)
        return row


def test_the_platforms_plain_template_is_replayed_where_the_gateway_seals(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    """On a gateway with the interceptor all a ``zip_runtime`` agent of the platform's own
    template is handed is the principal token, so it is replayed like a Harness."""
    user = signed_in(browser, provider, admin)
    _job_, marker = _prepare(make_agent("zip_runtime"), initiator_of(user))
    assert marker == {"principal": True, "coa": False}
    token, coa = sealed_in(s3, _file(s3)["token"])
    assert claims_of(provider, token)["sub"] == ADA["sub"] == coa["sub"]
    assert set(_file(s3)) == {"schema", "job_id", "written_at", "token"}


@pytest.mark.parametrize(("method", "extra"), [
    ("zip_runtime", {"code_bundle": {"s3_uri": "s3://b/k.zip"}}),  # a converted bundle
    ("zip_runtime", {"protocol": "a2a"}),
    ("byoc", {}),
], ids=["converted_bundle", "a2a", "byoc"])
def test_a_runtime_that_cannot_carry_a_persons_identity_is_not_replayed(
        browser, provider, admin, carrier_on, sealed_gateway, s3, method, extra):
    """Code the platform did not render — a converted bundle, an A2A agent — is sealed
    nothing, so a replay of it is refused rather than sent without a user.
    The ``byoc`` row is a spec built by hand: a BYOC agent cannot declare a
    tool at all — the method renders no tool type, asserted below — so ``declares_coa_tools``
    is never true for one and this refusal is not what keeps a BYOC agent away from COA.
    What does is that its role is given no Gateway permission (``agent_iam``), and
    that COA refuses a call that names no user. The row stays: should the method ever
    render Gateway tools, a replay of such an agent is refused here rather than sent
    without a user."""
    from app.deployer.pipeline import method_capabilities

    assert method_capabilities("byoc").tool_types == frozenset()
    user = signed_in(browser, provider, admin)
    error = _refused(_agent_with(method, extra), initiator_of(user))
    assert error.code == "evaluation.replay_coa_unsupported"
    assert "unsupported_runtime" in error.message and "service identity" in error.message
    assert writes(s3) == [] and provider.refreshes == []
    with pytest.raises(eval_tokens.ReplayRefused):
        eval_tokens.require_sendable(_agent_with(method, extra, name="again"), WS,
                                     initiator_of(user))


@pytest.mark.parametrize("method", ["harness", "zip_runtime"])
def test_a_gateway_without_the_interceptor_replays_no_data_agent(
        browser, provider, admin, carrier_on, s3, method):
    """Nothing would open a sealed token there, and the worker is never handed the token
    in the clear: the replay is refused before the provider is asked or a file is written
    — for the Harness too. An agent without COA tools is replayed all the same."""
    user = signed_in(browser, provider, admin)
    error = _refused(make_agent(method), initiator_of(user))
    assert (error.code, error.status_code) == ("evaluation.replay_coa_interceptor_missing", 409)
    assert error.permanent and "attach_policy_interceptor" in error.message
    assert s3.calls == [] and provider.refreshes == []
    with pytest.raises(eval_tokens.ReplayRefused) as early:
        eval_tokens.require_sendable(make_agent(method, name="again"), WS, initiator_of(user))
    assert early.value.code == "evaluation.replay_coa_interceptor_missing"
    _job_, marker = _prepare(make_agent(tools=[HR_REF], name="hr"), initiator_of(user), "run-hr")
    assert marker == {"principal": True, "coa": False}
    assert provider.refreshes == []


def test_a_harness_without_the_principal_carrier_is_not_replayed(
        browser, provider, admin, sealed_gateway, s3):
    user = signed_in(browser, provider, admin)  # the carrier is off: nothing holds a token
    assert _refused(make_agent(), initiator_of(user)).code == (
        "evaluation.replay_coa_unsupported")
    assert writes(s3) == [] and provider.refreshes == []


def test_a_provider_whose_adapter_issues_no_such_token_is_not_replayed(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    user = signed_in(browser, provider, admin)
    monkeypatch.setattr(coa_delegation, "supported", lambda purpose, settings=None: False)
    error = _refused(make_agent(), initiator_of(user))
    assert error.code == "evaluation.replay_coa_unsupported"
    assert "provider_unsupported" in error.message and provider.refreshes == []


def test_an_initiator_without_a_live_sign_in_is_asked_to_sign_in_and_start_again(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    monkeypatch.setattr(idp_directory, "reconcile_in_background",
                        lambda user_id, settings=None: True)
    user = signed_in(browser, provider, admin)
    assert browser.post("/api/auth/logout").status_code == 200
    assert oidc_rows(user.id) == []
    # the account is still active and still the same person: the principal token could be
    # signed — the COA token cannot be had, so the whole replay is refused
    error = _refused(make_agent(), initiator_of(user))
    assert error.code == "evaluation.replay_coa_sign_in" and error.permanent
    assert not any(key.endswith("tokens.json") for key in s3.objects)
    assert _row("run-coa") is None


def test_a_provider_that_turned_the_initiator_away_refuses_the_replay(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    checked: list[str] = []
    monkeypatch.setattr(idp_directory, "reconcile_in_background",
                        lambda user_id, settings=None: checked.append(user_id) or True)
    user = signed_in(browser, provider, admin)
    provider.disabled.add(ADA["sub"])
    assert _refused(make_agent(), initiator_of(user)).code == "evaluation.replay_coa_sign_in"
    # as at the start of a chat turn: the person's console sessions are over and the
    # directory is asked about them at once
    assert oidc_rows(user.id) == [] and checked == [user.id]
    assert not any(key.endswith("tokens.json") for key in s3.objects)


def test_an_unreachable_provider_refuses_the_replay_instead_of_sending_it_without_a_user(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    """A chat turn is sent on without a token when the provider cannot be reached (the
    reason ``token_unavailable`` goes with it and the COA call is refused). A replay is
    not started at all."""
    user = signed_in(browser, provider, admin)
    provider.down = True
    error = _refused(make_agent(), initiator_of(user))
    assert error.code == "evaluation.replay_coa_unavailable" and error.permanent is False
    assert not any(key.endswith("tokens.json") for key in s3.objects)
    provider.down = False
    assert oidc_rows(user.id)[0].refresh_token  # the sign-in is untouched
    _job_, marker = _prepare(make_agent(name="later"), initiator_of(user), "run-later")
    assert marker == {"principal": True, "coa": False}
    assert sealed_in(s3, _file(s3, "run-later")["token"])[1]["sub"] == ADA["sub"]


# ─── while the job runs ────────────────────────────────────────────────────────


def test_every_reissue_trades_a_fresh_token_of_the_same_person(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    user = signed_in(browser, provider, admin)
    _prepare(make_agent(), initiator_of(user))
    held = _file(s3)["token"]
    first, _coa = sealed_in(s3, held)
    assert eval_tokens.refresh(WS, "run-coa") is True
    renewed = _file(s3)["token"]
    second, coa = sealed_in(s3, renewed)
    # a new principal token (the hub signed again) with a token traded then, sealed for it
    assert renewed != held and second != first and len(provider.refreshes) == 2
    assert claims_of(provider, second)["sub"] == ADA["sub"] == coa["sub"]
    assert coa["ref"] == {"turn": "replay:run-coa", "entry": "replay"}
    assert set(_file(s3)) == {"schema", "job_id", "written_at", "token"}
    assert "coa" not in _row("run-coa").claims


def _without_seal_keys(s3: _S3) -> dict[str, bytes]:
    """Takes the gateway's seal keys out of the bucket; returns them to put back."""
    from app.policy.interceptor.bundle import seal_keys_prefix
    from app.services import coa_seal

    taken = {key: body for key, body in s3.objects.items()
             if key.startswith(seal_keys_prefix("gw-t1"))}
    for key in taken:
        del s3.objects[key]
    coa_seal.reset_cache()
    return taken


def test_a_token_that_cannot_be_sealed_refuses_the_replay(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    """A person's own turn goes on with the reason in its token and has its COA calls
    refused at the gateway. A replay is not started: one whose every data call is refused
    would be scored as if the agent had answered. Nothing is written in either case."""
    from app.policy.contracts import codec
    from app.services import coa_seal

    user = signed_in(browser, provider, admin)
    taken = _without_seal_keys(s3)
    assert taken
    error = _refused(make_agent(), initiator_of(user))
    assert error.code == "evaluation.replay_coa_unavailable" and error.permanent is False
    assert "seal_unavailable" in error.message
    assert writes(s3) == [] and _row("run-coa") is None
    s3.objects.update(taken)
    coa_seal.reset_cache()
    monkeypatch.setattr(codec, "MAX_TOKEN_CHARS", 1500)  # the sealed token alone is longer
    error = _refused(make_agent(name="big"), initiator_of(user))
    assert error.code == "evaluation.replay_coa_unavailable" and error.permanent is True
    assert "token_too_large" in error.message
    assert writes(s3) == [] and _row("run-coa") is None


def test_a_reissue_that_cannot_seal_keeps_the_old_file_and_is_tried_again(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    from app.policy.contracts import codec
    from app.services import coa_seal

    user = signed_in(browser, provider, admin)
    _prepare(make_agent(), initiator_of(user))
    before = _file(s3)
    taken = _without_seal_keys(s3)
    assert eval_tokens.refresh(WS, "run-coa") is False
    assert _file(s3) == before and _row("run-coa").ended is None
    s3.objects.update(taken)
    coa_seal.reset_cache()
    assert eval_tokens.refresh(WS, "run-coa") is True
    assert sealed_in(s3, _file(s3)["token"])[1]["sub"] == ADA["sub"]
    # a token that can never fit ends the job: the file says so and holds no token
    monkeypatch.setattr(codec, "MAX_TOKEN_CHARS", 1500)
    assert eval_tokens.refresh(WS, "run-coa") is False
    assert _row("run-coa").ended is not None
    body = _file(s3)
    assert set(body) == {"schema", "job_id", "written_at", "ended"}
    assert body["ended"]["code"] == "evaluation.replay_coa_unavailable"


def test_signing_out_ends_the_running_replays_credential(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    monkeypatch.setattr(idp_directory, "reconcile_in_background",
                        lambda user_id, settings=None: True)
    user = signed_in(browser, provider, admin)
    _prepare(make_agent(), initiator_of(user))
    assert browser.post("/api/auth/logout").status_code == 200
    assert eval_tokens.refresh(WS, "run-coa") is False
    body = _file(s3)
    assert "coa" not in body and "token" not in body
    assert body["ended"]["code"] == "evaluation.replay_coa_sign_in"
    assert _row("run-coa").ended == "evaluation.replay_coa_sign_in"
    # signing in again does not revive it: the person starts the replay again
    signed_in(browser, provider, admin)
    asked = len(provider.refreshes)
    assert eval_tokens.refresh(WS, "run-coa") is False and len(provider.refreshes) == asked


def test_an_outage_while_the_job_runs_keeps_the_old_file_and_is_tried_again(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    user = signed_in(browser, provider, admin)
    _prepare(make_agent(), initiator_of(user))
    before = _file(s3)
    provider.down = True
    assert eval_tokens.refresh(WS, "run-coa") is False
    assert _file(s3) == before and _row("run-coa").ended is None
    provider.down = False
    assert eval_tokens.refresh(WS, "run-coa") is True
    assert sealed_in(s3, _file(s3)["token"])[0] != sealed_in(s3, before["token"])[0]


def test_an_agent_that_stops_reaching_coa_under_a_job_ends_its_credential(
        browser, provider, admin, carrier_on, sealed_gateway, s3, monkeypatch):
    from app.core.config import get_settings

    user = signed_in(browser, provider, admin)
    _prepare(make_agent(), initiator_of(user))
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "")
    assert eval_tokens.refresh(WS, "run-coa") is False
    assert _file(s3)["ended"]["code"] == "evaluation.replay_coa_unsupported"
