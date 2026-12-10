# ruff: noqa: F811 — pytest fixtures are imported explicitly from test_mint_entrances
"""Contract I9 v3 (amendment 16): a replay the platform runs is its
INITIATOR's. The hub's credential file of a job holds a principal token that names the person
who started it — a user, never ``System::"eval"`` / ``"canary"`` — issued before the job is
dispatched, re-issued while the job runs and the person may still act, ENDED when they may
not, deleted at the job's terminal state and by the startup sweep. Anything that cannot be
issued refuses the job: there is no token-less replay. And the worker's side: every turn
carries the job's credential or is not sent."""

from __future__ import annotations

import base64
import json
import logging
import time
import types
from datetime import UTC, datetime, timedelta

import jsonschema
import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.evaluation import jobs
from app.models.ledger import User, UserWorkspace
from app.models.policy import EvalTokenFile
from app.policy import contracts
from app.policy.contracts import codec
from app.services import eval_tokens, principal_mint, principal_token
from app.services import users as users_service
from app.services.strands_eval import jobs_batch
from app.services.strands_eval import principal_tokens as worker_tokens
from tests import accounts
from tests.conftest import ws_ctx
from tests.evaluation.test_jobs_replay_failures import (  # noqa: F401
    S1,
    S2,
    S3,
    Sink,
    _spec,
    harness,
)
from tests.policy_principal.test_mint_entrances import (  # noqa: F401
    _agent,
    _switches,
    kms,
    on,
)
from tests.policy_principal.test_principal_token import KEY_ID

BUCKET = "launchpad-artifacts-test"
TARGET = {"runtime_arn": "arn:rt", "agent_id": "agt1", "protocol": "http"}


class _S3:
    """A versioned bucket: every put is a version; a plain delete adds a delete marker."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.versions: dict[str, list[str]] = {}
        self.calls: list[tuple[str, str]] = []

    def put_object(self, *, Bucket, Key, Body, **_kw):
        assert Bucket == BUCKET
        self.calls.append(("put", Key))
        self.objects[Key] = bytes(Body)
        self.versions.setdefault(Key, []).append(f"v{len(self.calls)}")

    def get_object(self, *, Bucket, Key, **_kw):
        return {"Body": types.SimpleNamespace(read=lambda: self.objects[Key])}

    def list_object_versions(self, *, Bucket, Prefix, **_kw):
        return {"Versions": [{"Key": k, "VersionId": v} for k, vs in self.versions.items()
                             if k.startswith(Prefix) for v in vs]}

    def list_objects_v2(self, *, Bucket, Prefix="", **_kw):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}

    def delete_object(self, *, Bucket, Key, VersionId=None, **_kw):
        self.calls.append(("delete", Key))
        if VersionId is None:
            self.objects.pop(Key, None)
            return
        self.versions[Key] = [v for v in self.versions.get(Key, []) if v != VersionId]
        if not self.versions[Key]:
            self.objects.pop(Key, None)


@pytest.fixture
def s3(monkeypatch) -> _S3:
    from app.services import aws_clients

    fake = _S3()
    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **kw: fake)
    return fake


@pytest.fixture
def ws():
    return ws_ctx({"artifacts_bucket": BUCKET}, id=DEFAULT_WORKSPACE_ID)


def _job(job_id="run-1", sids=(S1, S2)) -> jobs.JobSpec:
    return jobs.JobSpec(job_id=job_id, job_type="batch_eval", attempt=1, workspace={},
                        sink={"bucket": BUCKET, "prefix": jobs.job_prefix(job_id, 1)},
                        spec={"target": dict(TARGET), "replay": True,
                              "sessions": [{"session_id": s, "prompts": ["hi"]} for s in sids]})


def _file(s3: _S3, job_id="run-1") -> dict:
    return json.loads(s3.objects[eval_tokens.tokens_key(job_id)])


def _claims(token: str, signer, agent_id: str, now: float | None = None) -> dict:
    return codec.verify_token(token, {KEY_ID: signer.public_key},
                              now=time.time() if now is None else now,
                              workspace_id=DEFAULT_WORKSPACE_ID, env="t1",
                              agent_id=agent_id).claims


def _person(username: str = "hr-intern", role: str = "member") -> eval_tokens.Initiator:
    """An approved account with a ``users`` row, as the route would see its session."""
    accounts.first_sign_in(username)
    user_id = accounts.approve(username, role=role)
    return eval_tokens.Initiator(username=username, role=role, user_id=user_id)


BUILTIN_ADMIN = eval_tokens.Initiator(username="local-admin", role="admin")


def _prepare(ws, agent, job, initiator, channel="eval", **kw):
    return eval_tokens.prepare(ws, agent, job, initiator=initiator, channel=channel,
                               owner_kind=eval_tokens.OWNER_EVAL_RUN, owner_id="run-1", **kw)


def _signs(stub) -> int:
    return len([call for call in stub.calls if call[0] == "sign"])


def _failing_sign(stub) -> list[bool]:
    """KMS Sign fails while the returned switch holds True."""
    failing = [True]
    real_sign = stub.sign

    def sign(**kw):
        if failing[0]:
            raise RuntimeError("KMSInternalException")
        return real_sign(**kw)

    stub.sign = sign
    return failing


def _row(job_id="run-1") -> EvalTokenFile | None:
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def _patch_user(user_id: str, **fields) -> None:
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        for name, value in fields.items():
            setattr(user, name, value)
        db.commit()
    finally:
        db.close()


# ── hub: what a job is issued before it is dispatched ──────────────────────


def test_the_principal_is_the_person_who_started_the_replay(ws, s3, on, signer):
    agent = _agent()
    who = _person()
    job = _job(sids=(S1, S2, S3))
    assert _prepare(ws, agent, job, who) == {"principal": True, "coa": False}
    body = _file(s3)
    jsonschema.Draft202012Validator(contracts.load_schema("eval_tokens")).validate(body)
    assert set(body) == {"schema", "job_id", "written_at", "token"}
    claims = _claims(body["token"], signer, agent.id)
    # the same `p` a chat turn of this person carries — never a system principal
    assert claims["p"] == {"kind": "user", "id": "hr-intern", "label": "hr-intern",
                           "role": "member", "user_id": who.user_id}
    assert claims["p"] == principal_token.principal_for_turn(sender=who).claim()
    assert claims["ch"] == "eval" and claims["sid"] == "run-1"
    assert claims["agt"] == agent.id and claims["aud"] == [agent.id]
    assert claims["exp"] - claims["iat"] == contracts.TOKEN_TTL_S
    assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": True, "coa": False}
    assert worker_tokens.RETIRED_SPEC_FLAG not in job.spec
    row = _row()
    assert row.version == eval_tokens.ROW_VERSION and row.owner_kind == "eval_run"
    assert row.principal == claims["p"] and row.claims["jti"] == claims["jti"]
    # the ledger keeps the claim set, never a token or a signature
    assert body["token"] not in json.dumps([row.claims, row.principal])
    assert _signs(on) == 1  # one token per job, whatever the session count


def test_an_administrator_is_the_principal_of_their_own_replay(ws, s3, on, signer):
    agent = _agent()
    job = _job()
    _prepare(ws, agent, job, _person("ops-lead", role="admin"))
    assert _claims(_file(s3)["token"], signer, agent.id)["p"]["role"] == "admin"
    # the built-in administrator has no users row: a user principal without a user_id
    job = _job("run-2")
    eval_tokens.prepare(ws, agent, job, initiator=BUILTIN_ADMIN, channel="eval",
                        owner_kind=eval_tokens.OWNER_EVAL_RUN, owner_id="run-2")
    assert _claims(_file(s3, "run-2")["token"], signer, agent.id)["p"] == {
        "kind": "user", "id": "local-admin", "label": "local-admin", "role": "admin"}


def test_canary_traffic_is_its_initiators_on_the_canary_channel(ws, s3, on, signer):
    agent = _agent()
    who = _person()
    eval_tokens.prepare(ws, agent, _job("trf-1"), initiator=who, channel="canary",
                        owner_kind=eval_tokens.OWNER_CANARY, owner_id="cn1")
    claims = _claims(_file(s3, "trf-1")["token"], signer, agent.id)
    assert claims["p"]["id"] == "hr-intern" and claims["ch"] == "canary"
    assert _row("trf-1").channel == "canary"
    with pytest.raises(ValueError):
        eval_tokens.prepare(ws, agent, _job("trf-2"), initiator=who, channel="system",
                            owner_kind=eval_tokens.OWNER_CANARY, owner_id="cn1")


def test_a_replay_that_names_nobody_is_refused_and_nothing_is_written(ws, s3, on):
    job = _job()
    before = json.dumps(job.spec, sort_keys=True)
    for nobody in (None, eval_tokens.Initiator(username="", role="admin")):
        with pytest.raises(eval_tokens.ReplayRefused) as refusal:
            _prepare(ws, _agent(name=f"g{nobody is None}"), job, nobody)
        assert refusal.value.code == "evaluation.replay_initiator_unknown"
        assert refusal.value.status_code == 409
    assert json.dumps(job.spec, sort_keys=True) == before
    assert s3.calls == [] and _row() is None and _signs(on) == 0


@pytest.mark.parametrize("change", ["disabled", "expired", "role", "ungranted", "gone",
                                    "renamed"])
def test_an_initiator_who_may_not_act_is_refused(ws, s3, on, change):
    who = _person()
    if change == "disabled":
        _patch_user(who.user_id, status=users_service.STATUS_DISABLED)
    elif change == "expired":
        _patch_user(who.user_id, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    elif change == "role":
        _patch_user(who.user_id, role="admin")  # the token would name a role they are not
    elif change == "renamed":
        who = eval_tokens.Initiator(username="somebody-else", role="member",
                                    user_id=who.user_id)
    else:
        db = SessionLocal()
        try:
            db.query(UserWorkspace).filter_by(user_id=who.user_id).delete()
            if change == "gone":
                db.query(User).filter_by(id=who.user_id).delete()
            db.commit()
        finally:
            db.close()
    job = _job()
    with pytest.raises(eval_tokens.ReplayRefused) as refusal:
        _prepare(ws, _agent(), job, who)
    assert refusal.value.code == "evaluation.replay_initiator_inactive"
    assert s3.calls == [] and eval_tokens.SPEC_FLAG not in job.spec and _signs(on) == 0
    with pytest.raises(eval_tokens.ReplayRefused):
        eval_tokens.require_sendable(_agent(name="again"), ws, who)


def test_a_member_cannot_be_issued_as_an_administrator():
    """The role in the token is the account's: an Initiator that claims another is refused
    (the routes build it from the session; this is the belt)."""
    who = _person()
    forged = eval_tokens.Initiator(username=who.username, role="admin", user_id=who.user_id)
    db = SessionLocal()
    try:
        assert not eval_tokens._entitled(db, forged.token_principal().claim(),
                                         DEFAULT_WORKSPACE_ID)
        assert eval_tokens._entitled(db, who.token_principal().claim(), DEFAULT_WORKSPACE_ID)
        # a system principal is nobody
        assert not eval_tokens._entitled(db, {"kind": "system", "id": "eval"},
                                         DEFAULT_WORKSPACE_ID)
    finally:
        db.close()


def test_with_no_engine_governing_the_gateway_the_job_needs_nothing(ws, s3, monkeypatch, kms):
    """The interceptor is off: nobody's turn carries a principal token there, a replay's
    neither. The job still says so, and still names its initiator on the ledger."""
    _switches(global_on=False, workspace_on=False, monkeypatch=monkeypatch)
    job = _job()
    assert _prepare(ws, _agent(), job, _person()) == {"principal": False, "coa": False}
    assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": False, "coa": False}
    assert s3.calls == [] and _signs(kms) == 0
    row = _row()
    assert row.version == eval_tokens.ROW_VERSION and row.claims is None
    assert row.principal["id"] == "hr-intern"
    assert eval_tokens.refresh(ws, "run-1") is False and s3.calls == []


def test_a_job_that_sends_no_turn_is_left_alone(ws, s3, on):
    passive = jobs.JobSpec(job_id="run-1", job_type="batch_eval", attempt=1, workspace={},
                           sink={}, spec={"target": dict(TARGET), "replay": False,
                                          "sessions": [{"session_id": S1, "replay": False}]})
    assert _prepare(ws, _agent(), passive, None) is None
    assert eval_tokens.SPEC_FLAG not in passive.spec and s3.calls == [] and _row() is None


def test_the_audience_is_the_target_and_its_a2a_peers(ws, s3, on, signer):
    peer = _agent(name="peer", arn="arn:rt-peer")
    agent = _agent(tools=[{"type": "a2a", "name": "p", "config": {"runtime_arn": "arn:rt-peer"}}])
    _prepare(ws, agent, _job(), _person())
    token = _file(s3)["token"]
    assert _claims(token, signer, agent.id)["aud"] == [agent.id, peer.id]
    # the credential is this agent's: another agent presenting it is not in the audience
    stranger = _agent(name="stranger", arn="arn:rt-stranger")
    with pytest.raises(codec.PrincipalTokenError) as refused:
        _claims(token, signer, stranger.id)
    assert refused.value.code == "agent_not_in_audience"


def test_no_signature_refuses_the_job_instead_of_running_it_token_less(ws, s3, on,
                                                                       monkeypatch):
    def no_key():
        raise principal_token.PrincipalTokenUnavailable("policy.principal_unavailable", "no key")

    monkeypatch.setattr(principal_token, "hub_signer", no_key)
    principal_mint.reset_signer()
    job = _job()
    with pytest.raises(eval_tokens.ReplayRefused) as refusal:
        _prepare(ws, _agent(), job, _person())
    assert refusal.value.code == "evaluation.replay_credential_unavailable"
    assert refusal.value.permanent is False
    assert s3.calls == [] and eval_tokens.SPEC_FLAG not in job.spec and _row() is None


def test_a_kms_failure_while_signing_opens_only_the_eval_circuit(ws, s3, on):
    who = _person()
    _failing_sign(on)
    with pytest.raises(eval_tokens.ReplayRefused) as refusal:
        _prepare(ws, _agent(), _job(), who)
    assert refusal.value.code == "evaluation.replay_credential_unavailable"
    assert s3.calls == [] and _row() is None
    assert principal_mint.circuit_open(principal_mint.PATH_EVAL, DEFAULT_WORKSPACE_ID)
    assert not principal_mint.circuit_open(principal_mint.PATH_TURN, DEFAULT_WORKSPACE_ID)
    assert not principal_mint.circuit_open(principal_mint.PATH_EVAL, "ws-other")


# ── hub: while the job runs ────────────────────────────────────────────────


def test_a_refresh_keeps_the_person_and_the_policy_session(ws, s3, on, signer):
    agent = _agent()
    _prepare(ws, agent, _job(), _person())
    first = _claims(_file(s3)["token"], signer, agent.id)
    later = datetime.now(UTC) + timedelta(seconds=400)
    assert eval_tokens.refresh(ws, "run-1", now=later) is True
    second = _claims(_file(s3)["token"], signer, agent.id)
    for claim in ("p", "sid", "psid", "tsv", "aud", "agt", "ch"):
        assert second[claim] == first[claim], claim
    assert second["jti"] != first["jti"] and second["exp"] >= first["exp"]
    assert second["sst"] == first["iat"]  # the engine is told when the job's session began
    assert _row().written_at.replace(tzinfo=UTC) == later


@pytest.mark.parametrize("change", ["disabled", "role", "ungranted"])
def test_a_refresh_ends_the_credential_when_the_initiator_may_not_act(ws, s3, on, change):
    who = _person()
    _prepare(ws, _agent(), _job(), who)
    signed = _signs(on)
    if change == "disabled":
        _patch_user(who.user_id, status=users_service.STATUS_DISABLED)
    elif change == "role":
        _patch_user(who.user_id, role="admin")
    else:
        db = SessionLocal()
        try:
            db.query(UserWorkspace).filter_by(user_id=who.user_id).delete()
            db.commit()
        finally:
            db.close()
    assert eval_tokens.refresh(ws, "run-1") is False
    body = _file(s3)
    jsonschema.Draft202012Validator(contracts.load_schema("eval_tokens")).validate(body)
    assert "token" not in body and body["ended"]["code"] == (
        "evaluation.replay_initiator_inactive")
    assert _row().ended == "evaluation.replay_initiator_inactive"
    # ended stays ended: restoring the account issues nothing for this job again
    _patch_user(who.user_id, status=users_service.STATUS_ACTIVE, role="member")
    puts = len(s3.calls)
    assert eval_tokens.refresh(ws, "run-1") is False
    eval_tokens.tick(ws, [("run-1", False)], now=datetime.now(UTC) + timedelta(hours=1))
    assert len(s3.calls) == puts and _signs(on) == signed


def test_a_failed_signature_keeps_the_old_file_and_is_tried_again(ws, s3, on):
    _prepare(ws, _agent(), _job(), _person())
    before = _file(s3)
    failing = _failing_sign(on)
    assert eval_tokens.refresh(ws, "run-1") is False
    assert _file(s3) == before and _row().ended is None
    failing[0] = False
    principal_mint._SIGN_FAILED.clear()  # the 60 s window of the eval circuit is over
    assert eval_tokens.refresh(ws, "run-1") is True
    assert _file(s3)["token"] != before["token"]


def test_tick_refreshes_only_when_due_and_deletes_a_finished_job(ws, s3, on):
    _prepare(ws, _agent(), _job(), _person())
    start = _row().written_at.replace(tzinfo=UTC)
    eval_tokens.tick(ws, [("run-1", False)], now=start + timedelta(seconds=299))
    assert [c for c in s3.calls if c[0] == "put"] == [("put", eval_tokens.tokens_key("run-1"))]
    eval_tokens.tick(ws, [("run-1", False)], now=start + timedelta(seconds=300))
    assert len([c for c in s3.calls if c[0] == "put"]) == 2
    eval_tokens.tick(ws, [("run-1", True)])
    assert eval_tokens.tokens_key("run-1") not in s3.objects and _row() is None
    assert s3.versions[eval_tokens.tokens_key("run-1")] == []  # every version is gone


def test_a_byoc_target_is_refreshed_at_half_its_token_life():
    assert eval_tokens.refresh_s("byoc") == 150 and eval_tokens.refresh_s("harness") == 300


def test_the_startup_sweep_keeps_only_what_this_release_issued_and_will_watch(ws, s3, on):
    who = _person()
    agent = _agent()
    _prepare(ws, agent, _job("run-keep"), who)
    _prepare(ws, agent, _job("run-over"), who)
    _prepare(ws, agent, _job("run-old"), who)
    db = SessionLocal()
    try:  # a row a release before the initiator rule left: a system claim, no version
        row = db.get(EvalTokenFile, "run-old")
        row.version, row.claims = 0, None
        row.principal = {"kind": "system", "id": "eval", "label": "system:eval"}
        db.commit()
    finally:
        db.close()
    cancelled: list[str] = []
    swept = eval_tokens.sweep_on_startup(
        owner_terminal=lambda kind, owner: False,  # every owner would be watched again …
        cancel=lambda ws_, job_id: cancelled.append(job_id))
    assert swept == ["run-old"] and cancelled == ["run-old"]  # … the old one is not resumed
    assert eval_tokens.tokens_key("run-old") not in s3.objects and _row("run-old") is None
    assert eval_tokens.issued_by_this_release(["run-keep", "run-over"])
    assert not eval_tokens.issued_by_this_release(["run-keep", "run-old"])
    assert not eval_tokens.issued_by_this_release([])
    swept = eval_tokens.sweep_on_startup(
        owner_terminal=lambda kind, owner: True,
        cancel=lambda ws_, job_id: cancelled.append(job_id))
    assert sorted(swept) == ["run-keep", "run-over"] and len(cancelled) == 3
    assert not any(key.endswith("tokens.json") for key in s3.objects)


def test_a_system_claim_row_is_never_refreshed(ws, s3, on):
    _prepare(ws, _agent(), _job(), _person())
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, "run-1")
        row.principal = {"kind": "system", "id": "eval", "label": "system:eval"}
        db.commit()
    finally:
        db.close()
    assert eval_tokens.refresh(ws, "run-1") is False
    assert _file(s3)["ended"]["code"] == "evaluation.replay_initiator_inactive"


def test_the_hub_signs_no_eval_or_canary_system_principal():
    for name in ("eval", "canary"):
        with pytest.raises(ValueError):
            principal_token.TokenPrincipal.system(name)
    assert principal_token.TokenPrincipal.system("hub").claim()["id"] == "hub"
    assert not hasattr(eval_tokens, "system_principal")


def test_the_runtime_user_is_the_initiators_on_this_agent():
    who = eval_tokens.Initiator(username="hr-intern", role="member", user_id="u1")
    assert eval_tokens.runtime_user_id("agt1", who) == "agt1__hr-intern"
    # the shape a person's /v1 call sends (`scoped_actor`), and nobody else's
    from app.services.memory_backend import scoped_actor

    assert eval_tokens.runtime_user_id("agt1", who) == scoped_actor("agt1", "hr-intern")
    assert eval_tokens.runtime_user_id("agt1", who) != eval_tokens.runtime_user_id(
        "agt1", eval_tokens.Initiator(username="ada", role="member", user_id="u2"))
    with pytest.raises(eval_tokens.ReplayRefused):
        eval_tokens.runtime_user_id("agt1", None)


# ── worker: every turn carries the job's credential, or is not sent ────────


def _seg(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def _worker_token(exp: float, *, kind: str = "user", tag: str = "job") -> str:
    """A token-shaped string (never a literal): the worker reads `exp` and `p.kind` only."""
    principal = {"kind": kind, "id": "hr-intern" if kind == "user" else "eval"}
    return f"{_seg({'alg': 'ES256'})}.{_seg({'sid': tag, 'exp': exp, 'p': principal})}.c2ln"


def _coa_token(exp: float) -> str:
    return f"{_seg({'alg': 'RS256'})}.{_seg({'sub': 'sub-hr', 'exp': exp})}.c2ln"


class _TokenSink(Sink):
    def __init__(self, files: dict[str, bytes]):
        super().__init__()
        self.job.job_id = "j-batch_eval"  # the job the file names (= _job's id)
        self.files = files
        self.reads: list[str] = []

    def read_object(self, key):
        self.reads.append(key)
        return self.files.get(key)


KEY = "evaluations/j-batch_eval/tokens.json"
BOTH = {"principal": True, "coa": True}
PRINCIPAL_ONLY = {"principal": True, "coa": False}


def _tokens_file(token: str | None = None, *, coa: str | None = None, ended=None,
                 job_id="j-batch_eval", schema=worker_tokens.SCHEMA) -> bytes:
    body: dict = {"schema": schema, "job_id": job_id, "written_at": "2026-12-02T08:00:00Z"}
    if token:
        body["token"] = token
    if coa:
        body["coa"] = {"tools": "coa___", "gateway": "https://gw.test/mcp",
                       "caller": {"agentId": "agt1", "userSub": "sub-hr"}, "token": coa}
    if ended:
        body["ended"] = ended
    return json.dumps(body).encode()


def _needing(needs: dict) -> dict:
    return _spec(**{worker_tokens.SPEC_FLAG: dict(needs)})


def _spy(h) -> dict[str, dict]:
    seen: dict[str, dict] = {}
    inner = h.env.invoke

    def spy(prompt, session_id, session_spec):
        seen[session_id] = dict(session_spec.get("launchpad_meta") or {})
        return inner(prompt, session_id, session_spec)

    h.env.invoke = spy
    return seen


def _run(h, spec: dict, files: dict[str, bytes]) -> _TokenSink:
    from tests.evaluation.test_jobs_replay_failures import _job as replay_job

    sink = _TokenSink(files)
    try:
        jobs_batch.run_job(replay_job(spec), sink, h.env)
    except RuntimeError:
        pass  # "all N scenarios failed": the sink holds what happened
    return sink


def test_every_turn_carries_the_jobs_credential(harness):
    h = harness({})
    seen = _spy(h)
    token = _worker_token(time.time() + 900)
    # a file that ALSO holds a token for the data service in the clear (the shape a hub
    # before the sealed path wrote; nothing writes it any more): the worker does not look
    user_token = _coa_token(time.time() + 900)
    sink = _run(h, _needing(PRINCIPAL_ONLY), {KEY: _tokens_file(token, coa=user_token)})
    assert set(seen) == {S1, S2, S3}
    for meta in seen.values():
        # ONE credential: the principal token (the initiator's COA token is sealed in it)
        assert meta == {"principal": token}
    assert user_token not in json.dumps(seen)
    assert set(sink.reads) == {KEY}  # the key is the job's own, derived from its id
    # bearer material never lands on an invocation line or a status
    blob = json.dumps([sink.invocations, sink.statuses])
    assert token not in blob and user_token not in blob


def _said(caplog) -> str:
    """Every log record of the run, whichever logger wrote it."""
    return "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)


def _credential_parts(token: str) -> list[str]:
    """The token and its claims segment (its made-up signature is too short to search for)."""
    return [token, token.split(".")[1]]


@pytest.mark.parametrize("turns", ["answered", "failing"])
def test_a_replay_leaves_nothing_of_the_credential_in_the_workers_log(harness, caplog, turns):
    """The worker's log is the evaluation runtime's log group. The principal token it reads
    out of the job's file holds the initiator's sealed data token and goes on every turn:
    it is in no log record, invocation line or status — also when the turns fail and the
    worker writes about the failure."""
    caplog.set_level(logging.DEBUG)
    h = harness({})
    seen = _spy(h)
    if turns == "failing":
        sent = h.env.invoke

        def fails(prompt, session_id, session_spec):
            sent(prompt, session_id, session_spec)  # the spy sees what the turn carried
            raise RuntimeError("the runtime answered 500")

        h.env.invoke = fails
    token = _worker_token(time.time() + 900)
    sink = _run(h, _needing(PRINCIPAL_ONLY), {KEY: _tokens_file(token)})
    # the turns did carry it …
    assert set(seen) == {S1, S2, S3} and all(meta == {"principal": token} for meta in seen.values())
    said = _said(caplog)
    if turns == "failing":
        assert "the runtime answered 500" in said  # … and the worker did write about them
    blob = json.dumps([sink.invocations, sink.statuses], default=str)
    for part in _credential_parts(token):
        assert part not in said, "the principal token reached the worker's log"
        assert part not in blob, "the principal token reached an invocation line or a status"


def test_the_workers_own_sender_writes_nothing_of_the_credential(caplog):
    """The path a deployed worker takes (no stand-in runtime): ``jobs_batch._invoke`` hands
    the session to ``runtime_invoke.invoke_text``, which puts the token into the request
    body and nowhere else — not into another field of the request, and not into a log."""
    from app.services.strands_eval import runtime_invoke

    caplog.set_level(logging.DEBUG)
    token, calls = _worker_token(time.time() + 900), []

    class Body:
        def read(self) -> bytes:
            return b'{"result": "ok"}'

    class Client:
        def invoke_agent_runtime(self, **params):
            calls.append(params)
            return {"response": Body(), "contentType": "application/json"}

    env = types.SimpleNamespace(invoke=None, data_client=Client())
    target = {"runtime_arn": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/a",
              "agent_id": "agt1"}
    session = {"session_id": S1, "launchpad_meta": {"principal": token}}
    jobs_batch._invoke(env, target, session, "hi", S1, job_id="j-batch_eval")
    (params,) = calls
    assert json.loads(params["payload"])["launchpad"] == {"principal": token}
    rest = repr({key: value for key, value in params.items() if key != "payload"})
    for part in _credential_parts(token):
        assert part not in rest, "the principal token reached another field of the request"
        assert part not in _said(caplog), "the principal token reached the worker's log"
    assert runtime_invoke.invoke_text  # the sender this test walks


def test_a_job_that_asks_for_a_coa_token_in_the_clear_is_not_sent(harness):
    """Only a hub from before the sealed path writes such a job. Its turns are refused:
    this worker hands no runtime a token for the data service, whatever the file holds."""
    h = harness({})
    seen = _spy(h)
    token, user_token = _worker_token(time.time() + 900), _coa_token(time.time() + 900)
    sink = _run(h, _needing(BOTH), {KEY: _tokens_file(token, coa=user_token)})
    assert seen == {} and h.runtime.calls == []
    assert [r["status"] for r in sink.invocations] == ["failed"] * 3
    for record in sink.invocations:
        assert record["code"] == "evaluation.replay_credential_unavailable"
        assert record["error_kind"] == "identity"
    blob = json.dumps([sink.invocations, sink.statuses])
    assert token not in blob and user_token not in blob


def test_a_part_the_job_does_not_need_is_never_sent(harness):
    h = harness({})
    seen = _spy(h)
    token = _worker_token(time.time() + 900)
    _run(h, _needing(PRINCIPAL_ONLY),
         {KEY: _tokens_file(token, coa=_coa_token(time.time() + 900))})
    assert all(set(meta) == {"principal"} for meta in seen.values())


@pytest.mark.parametrize("files, code", [
    ({}, "evaluation.replay_credential_unavailable"),
    ({KEY: _tokens_file(job_id="another-job")}, "evaluation.replay_credential_unavailable"),
    ({KEY: b"not json"}, "evaluation.replay_credential_unavailable"),
], ids=["no-file", "another-jobs-file", "unreadable"])
def test_without_the_credential_no_turn_is_sent(harness, files, code):
    h = harness({})
    sink = _run(h, _needing(PRINCIPAL_ONLY), files)
    assert h.runtime.calls == []  # not one turn reached the target
    assert [r["status"] for r in sink.invocations] == ["failed"] * 3
    for record in sink.invocations:
        assert record["code"] == code and record["error_kind"] == "identity"
        assert record["attempts"] == 1 and "retried" not in record  # a retry changes nothing
        assert record["error"].startswith(code)
    assert sink.finished is None or sink.finished[0] == "FAILED"


def test_the_file_of_another_job_is_not_this_jobs(harness):
    """A credential cannot be borrowed: the worker reads its own job's key and refuses a
    file that names another job, whatever the token inside."""
    h = harness({})
    token = _worker_token(time.time() + 900)
    other = "evaluations/admins-job/tokens.json"
    files = {KEY: _tokens_file(token, job_id="admins-job"),
             other: _tokens_file(token, job_id="admins-job")}
    spec = _needing(PRINCIPAL_ONLY)
    spec[worker_tokens.RETIRED_SPEC_FLAG] = {"key": other}  # the old flag names a file
    sink = _run(h, spec, files)
    assert h.runtime.calls == [] and other not in sink.reads


@pytest.mark.parametrize("body", [
    _tokens_file(_worker_token(time.time() + 900, kind="system")),
    _tokens_file(_worker_token(time.time() + 900), schema="launchpad.policy.eval-tokens/2"),
    _tokens_file(_worker_token(time.time() + 900, kind="system"),
                 schema="launchpad.policy.eval-tokens/2"),
], ids=["system-principal", "old-schema", "old-schema-system"])
def test_a_system_token_or_an_older_hubs_file_is_refused_like_no_token(harness, body):
    h = harness({})
    sink = _run(h, _needing(PRINCIPAL_ONLY), {KEY: body})
    assert h.runtime.calls == []
    assert {r["code"] for r in sink.invocations} == {
        "evaluation.replay_credential_unavailable"}


def test_the_retired_flag_carries_nothing(harness):
    """A job with only the old flag is a job that states no identity: the worker sends no
    token for it (and the hub's executors refuse to dispatch it at all)."""
    h = harness({})
    seen = _spy(h)
    spec = _spec(**{worker_tokens.RETIRED_SPEC_FLAG: {"key": KEY}})
    _run(h, spec, {KEY: _tokens_file(_worker_token(time.time() + 900, kind="system"),
                                     schema="launchpad.policy.eval-tokens/2")})
    assert seen and all("principal" not in meta for meta in seen.values())


def test_what_a_session_says_about_its_own_identity_is_dropped(harness):
    h = harness({})
    seen = _spy(h)
    forged = _worker_token(time.time() + 900, tag="forged")
    spec = _needing({"principal": False, "coa": False})
    for session in spec["sessions"]:
        session["launchpad_meta"] = {"principal": forged, "coa": {"token": "x"}, "bundle": "b:1"}
    _run(h, spec, {})
    assert all(meta == {"bundle": "b:1"} for meta in seen.values())
    # … and with a credential, the file's replaces the session's
    token = _worker_token(time.time() + 900)
    spec = _needing(PRINCIPAL_ONLY)
    for session in spec["sessions"]:
        session["launchpad_meta"] = {"principal": forged}
    seen.clear()
    _run(h, spec, {KEY: _tokens_file(token)})
    assert all(meta["principal"] == token for meta in seen.values())


def test_an_expired_part_refuses_the_turn_and_a_renewed_file_is_picked_up():
    now = [1_000.0]
    files = {KEY: _tokens_file(_worker_token(1_500.0))}
    reads: list[str] = []

    def read(key):
        reads.append(key)
        return files.get(key)

    asks = worker_tokens.JobTokens(read, "j-batch_eval", dict(BOTH), clock=lambda: now[0])
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        asks.principal()  # a job that wants a COA token beside it: never sent
    assert refused.value.code == "evaluation.replay_credential_unavailable"
    held = worker_tokens.JobTokens(read, "j-batch_eval", dict(PRINCIPAL_ONLY),
                                   clock=lambda: now[0])
    assert held.principal() == _worker_token(1_500.0)
    count = len(reads)
    now[0] = 1_200.0
    held.principal()
    held.principal()
    # the file is read before EVERY turn, however much is left on what is held
    assert len(reads) == count + 2
    now[0] = 1_550.0  # the hub did not renew it: expired
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()
    assert refused.value.code == "evaluation.replay_credential_expired"
    files[KEY] = _tokens_file(_worker_token(2_400.0), coa=_coa_token(2_400.0))
    assert held.principal() == _worker_token(2_400.0)


def test_an_ended_credential_refuses_every_further_turn_with_the_hubs_reason(harness):
    h = harness({})
    ended = {"code": "evaluation.replay_initiator_inactive", "message": "the person may not act"}
    sink = _run(h, _needing(PRINCIPAL_ONLY), {KEY: _tokens_file(ended=ended)})
    assert h.runtime.calls == []
    for record in sink.invocations:
        assert record["code"] == "evaluation.replay_initiator_inactive"
        assert "the person may not act" in record["error"]
    # the reason reaches the run: every scenario failed, and the first error says why
    state, error, _summary = sink.finished or ("FAILED", None, {})
    text = error or jobs_batch._replay_failure_text(sink.invocations[0])
    assert "was not sent: evaluation.replay_initiator_inactive" in text


def test_a_credential_that_ends_mid_job_stops_the_remaining_sessions_only(harness):
    h = harness({})
    files = {KEY: _tokens_file(_worker_token(time.time() + 900))}
    inner = h.env.invoke

    def invoke(prompt, session_id, session_spec):
        if session_id == S1:  # the hub ends the credential while S1 is answering
            files[KEY] = _tokens_file(ended={"code": "evaluation.replay_coa_sign_in",
                                             "message": "signed out"})
        return inner(prompt, session_id, session_spec)

    # nothing here makes the worker read again: it reads before every turn (
    # this test used to force the re-read by hand, and passed for that reason only)
    h.env.invoke = invoke
    sink = _TokenSink(files)
    from tests.evaluation.test_jobs_replay_failures import _job as replay_job

    jobs_batch.run_job(replay_job(_needing(PRINCIPAL_ONLY)), sink, h.env)
    by_session = {r["session_id"]: r for r in sink.invocations}
    assert by_session[S1]["status"] == "ok"
    assert by_session[S2]["code"] == by_session[S3]["code"] == "evaluation.replay_coa_sign_in"
    assert [sid for sid, _ in h.runtime.calls] == [S1]
    # the unsent sessions are errored records of kind `identity`, never judged
    errors = [r for r in sink.result_rows if r.get("error_type")]
    assert {r["session_id"] for r in errors} == {S2, S3}
    assert {r["error_kind"] for r in errors} == {"identity"}


def test_an_optimisers_rollout_carries_the_credential_too():
    """The rollouts of a prompt optimisation are turns as well: before this release they
    carried no token at all. Driven through the binding the optimiser's engine calls."""
    seen: list[dict] = []

    def invoke_seam(prompt, session_id, session):
        seen.append(dict(session.get("launchpad_meta") or {}))
        return {"text": "ok", "session_id": session_id}

    env = jobs_batch.WorkerEnv(logs_client="LOGS", data_client="DATA",
                               judge_factory=lambda m, **kw: None, invoke=invoke_seam)
    spec = {"target": {"runtime_arn": "arn:rt", "agent_id": "agt1"},
            "evaluator_def": {"id": "Builtin.Helpfulness"}, "log_groups": ["/lg"],
            worker_tokens.SPEC_FLAG: dict(PRINCIPAL_ONLY)}
    token = _worker_token(time.time() + 900)
    key = "evaluations/opt-job-1/tokens.json"
    sink = _TokenSink({key: _tokens_file(token, job_id="opt-job-1")})
    sink.job.job_id = "opt-job-1"
    invoke, _score = jobs_batch.optimize_bindings(env, sink, spec, job_id="opt-job-1")
    meta = {"bundle": "opt_ab:1", "principal": "what-a-spec-says"}
    assert invoke("q", session_id="opt-" + "a" * 40, bundle_ref="opt_ab:1",
                  baggage="launchpad.bundle=opt_ab:1", launchpad_meta=meta) == "ok"
    assert seen == [{"bundle": "opt_ab:1", "principal": token}]
    assert meta["principal"] == "what-a-spec-says"  # a copy: the caller's dict is untouched
    # … and without the credential the rollout is not sent: the job fails with the reason
    bare = _TokenSink({})
    bare.job.job_id = "opt-job-2"
    invoke, _score = jobs_batch.optimize_bindings(env, bare, spec, job_id="opt-job-2")
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        invoke("q", session_id="opt-" + "b" * 40, bundle_ref="opt_ab:1", baggage=None,
               launchpad_meta={"bundle": "opt_ab:1"})
    assert refused.value.code == "evaluation.replay_credential_unavailable"
    assert len(seen) == 1
    import inspect

    source = inspect.getsource(jobs_batch)
    # every `_invoke` of the worker is handed a session that went through with_identity
    assert source.count("principal_tokens.with_identity(") == 3
    assert "with_principal" not in source


def test_the_worker_key_and_schema_match_the_contract():
    assert worker_tokens.tokens_key("run-1") == eval_tokens.tokens_key("run-1")
    assert worker_tokens.TOKENS_KEY == contracts.EVAL_TOKENS_KEY
    schema = contracts.load_schema("eval_tokens")
    assert schema["properties"]["schema"]["const"] == worker_tokens.SCHEMA == eval_tokens.SCHEMA
    assert worker_tokens.marker(principal=True, coa=False) == {"principal": True, "coa": False}
    for bad in (None, {}, {"key": "k"}, {"principal": True}, {"principal": 1, "coa": 0},
                {"principal": True, "coa": False, "as": "admin"}):
        assert worker_tokens.stated({worker_tokens.SPEC_FLAG: bad}) is None


def test_the_worker_library_ships_the_reader_and_a_release_that_uses_it():
    from app.templates import eval_worker

    files = eval_worker.library_files()
    shipped = files[f"{eval_worker.LIBRARY_PACKAGE}/principal_tokens.py"]
    assert "from app." not in shipped and "with_identity" in shipped
    assert worker_tokens.worker_carries_initiator(eval_worker.EVAL_WORKER_VERSION)
    assert worker_tokens.worker_carries_initiator("1.2.0-abcdef012345")
    for older in ("1.1.0", "1.1.9-abcdef012345", "1.0.0", None, "", "next"):
        assert not worker_tokens.worker_carries_initiator(older)


# ── the executors: no replay leaves the hub without saying whose it is ─────


def _replay_job(**spec) -> jobs.JobSpec:
    base = {"target": dict(TARGET), "replay": True,
            "sessions": [{"session_id": S1, "prompts": ["hi"], "replay": True}]}
    return jobs.JobSpec(job_id="run-x", job_type="batch_eval", attempt=1, workspace={},
                        sink={}, spec={**base, **spec})


@pytest.mark.parametrize("spec", [
    {},
    {worker_tokens.RETIRED_SPEC_FLAG: {"key": "evaluations/run-x/tokens.json"}},
    {worker_tokens.SPEC_FLAG: {"key": "evaluations/run-x/tokens.json"}},
    {worker_tokens.SPEC_FLAG: {"principal": True, "coa": False},
     worker_tokens.RETIRED_SPEC_FLAG: {"key": "k"}},
], ids=["nothing", "retired-flag", "malformed", "both-flags"])
def test_both_executors_refuse_a_replay_that_does_not_state_its_identity(spec):
    from app.evaluation import executor, runtime_executor

    job = _replay_job(**spec)
    with pytest.raises(AppError) as refused:
        executor.require_replay_identity(job)
    assert refused.value.code == "evaluation.replay_identity_unstated"
    ran: list[str] = []
    inproc = executor.InProcessExecutor(executor.MemoryStore(),
                                        runner=lambda j, s: ran.append(j.job_id))
    with pytest.raises(AppError):
        inproc.submit(None, job)
    remote = runtime_executor.RuntimeExecutor(
        data_client_factory=lambda ws: pytest.fail("the worker must not be invoked"),
        s3_client_factory=lambda ws: object(), worker_resolver=lambda ws: "arn:worker",
        worker_release=lambda ws: "1.2.0-abcdef012345")
    with pytest.raises(AppError):
        remote.submit(ws_ctx({"artifacts_bucket": BUCKET}), job)
    assert ran == []
    # a job that sends no turn states nothing, and one that states it passes
    executor.require_replay_identity(_replay_job(replay=False))
    executor.require_replay_identity(_replay_job(
        **{worker_tokens.SPEC_FLAG: {"principal": False, "coa": False}}))


@pytest.mark.parametrize("release", ["1.1.0-abcdef012345", "1.0.0", None])
def test_a_worker_older_than_the_initiator_rule_is_handed_no_replay(release):
    from app.evaluation import runtime_executor

    remote = runtime_executor.RuntimeExecutor(
        data_client_factory=lambda ws: pytest.fail("the worker must not be invoked"),
        s3_client_factory=lambda ws: object(), worker_resolver=lambda ws: "arn:worker",
        worker_release=lambda ws: release)
    job = _replay_job(**{worker_tokens.SPEC_FLAG: {"principal": True, "coa": False}})
    with pytest.raises(AppError) as refused:
        remote.submit(ws_ctx({"artifacts_bucket": BUCKET}), job)
    assert refused.value.code == "evaluation.worker_outdated"
    assert refused.value.detail["needs"] == "1.2.0"


# ── hub: the eval run's watcher (service.execute_run) ─────────────────────


@pytest.fixture
def run_harness(monkeypatch):
    import app.evaluation.service as svc
    from tests.evaluation.fakes import FakeExecutor

    fake = FakeExecutor()
    seen: list[tuple[dict, bool]] = []
    real_submit = fake.submit

    def submit(ws_, job):
        seen.append((dict(job.spec), eval_tokens.tokens_key(job.job_id) in _S3_REF[0].objects))
        fake.complete(job.job_id, [])  # the worker is done the moment the poller looks
        return real_submit(ws_, job)

    fake.submit = submit
    monkeypatch.setattr(svc, "select_executor", lambda settings, job_type: fake)
    monkeypatch.setattr(svc, "POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(svc, "_sleep", lambda s: None)
    return svc, seen


_S3_REF: list[_S3] = []


def _execute(svc, ws, agent_id: str, initiator) -> str:
    from tests.evaluation.test_resume import make_run

    run_id = make_run(status="queued", mode="evaluators", agent_id=agent_id,
                      created_by=getattr(initiator, "user_id", None),
                      created_by_name=getattr(initiator, "username", None))
    plan = svc.RunPlan(run_id=run_id, job_type="batch_eval", target=dict(TARGET),
                       sessions=[{"session_id": S1, "prompts": ["hi"]}], replay=True, wait={},
                       agent_id=agent_id, initiator=initiator)
    svc.execute_run(run_id, workspace=ws, plan=plan)
    return run_id


def test_a_run_hands_its_job_the_initiators_token_before_dispatch_and_deletes_it_after(
        ws, s3, on, run_harness, signer):
    svc, seen = run_harness
    _S3_REF[:] = [s3]
    agent = _agent()
    who = _person()
    written: list[dict] = []
    real_put = s3.put_object

    def put(**kw):
        real_put(**kw)
        if kw["Key"].endswith("tokens.json"):
            written.append(json.loads(kw["Body"]))

    s3.put_object = put
    run_id = _execute(svc, ws, agent.id, who)
    [(spec, file_existed)] = seen
    assert file_existed and spec[eval_tokens.SPEC_FLAG] == {"principal": True, "coa": False}
    [body] = written
    claims = _claims(body["token"], signer, agent.id)
    assert claims["p"]["id"] == "hr-intern" and claims["p"]["kind"] == "user"
    assert claims["sid"] == run_id and claims["ch"] == "eval"
    assert eval_tokens.tokens_key(run_id) not in s3.objects  # terminal → deleted
    assert _row(run_id) is None


@pytest.mark.parametrize("who, code", [
    (None, "evaluation.replay_initiator_unknown"),
    ("disabled", "evaluation.replay_initiator_inactive"),
])
def test_a_run_that_cannot_be_sent_as_its_initiator_fails_with_the_reason_and_dispatches_nothing(
        ws, s3, on, run_harness, who, code):
    from tests.evaluation.test_resume import get_run

    svc, seen = run_harness
    _S3_REF[:] = [s3]
    if who == "disabled":
        who = _person()
        _patch_user(who.user_id, status=users_service.STATUS_DISABLED)
    run = get_run(_execute(svc, ws, _agent().id, who))
    assert seen == []  # nothing reached the executor
    assert run.status == "failed" and run.error.startswith(f"{code}: ")
    assert not any(key.endswith("tokens.json") for key in s3.objects)


def test_a_run_with_no_engine_on_the_gateway_still_states_its_identity(ws, s3, monkeypatch,
                                                                      kms, run_harness):
    svc, seen = run_harness
    _S3_REF[:] = [s3]
    _switches(global_on=False, workspace_on=False, monkeypatch=monkeypatch)
    _execute(svc, ws, _agent().id, _person())
    [(spec, file_existed)] = seen
    assert spec[eval_tokens.SPEC_FLAG] == {"principal": False, "coa": False}
    assert not file_existed and s3.calls == []  # nothing written, nothing to delete
    assert _row(spec["run_id"]) is None


def test_a_redispatched_attempt_shares_the_jobs_credential(ws, s3, on, run_harness):
    svc, _seen = run_harness
    _S3_REF[:] = [s3]
    agent = _agent()
    plan = svc.RunPlan(run_id="run-r", job_type="batch_eval", target=dict(TARGET),
                       sessions=[{"session_id": S1, "prompts": ["hi"]}], replay=True, wait={},
                       agent_id=agent.id, initiator=_person())
    item = svc._Tracked(job=svc._job_spec(plan, "run-r", plan.sessions, workspace=ws),
                        sessions=plan.sessions)
    svc._prepare_tokens("run-r", ws, plan, [item])
    svc._redispatch("run-r", ws, svc.select_executor(None, job_type="batch_eval"), item, plan)
    assert item.job.attempt == 2
    assert item.job.spec[eval_tokens.SPEC_FLAG] == {"principal": True, "coa": False}
    assert len([c for c in s3.calls if c[0] == "put"]) == 1  # the same file, not a second


@pytest.mark.parametrize("env", ["t1", "v3"])
def test_the_bucket_deny_admits_the_eval_worker_role_the_hub_creates(env):
    """infra/stacks/base_stack.py EvalTokensReadersOnly names the worker role by pattern;
    the role the hub actually creates (agent_iam.role_name_for over the preset's name and a
    uuid4-hex agent id) must match it, or the worker could not read its own tokens."""
    import fnmatch
    import uuid

    from app.core import naming
    from app.services.agent_iam import role_name_for
    from app.system_agents.presets import EVAL_WORKER_BASE_NAME

    preset = naming.suffixed(EVAL_WORKER_BASE_NAME, env)
    role = role_name_for(preset, uuid.uuid4().hex, env_name=env)
    pattern = f"launchpad-agent-launchpad-eval-worker-{env}-????????-{env}"
    assert fnmatch.fnmatchcase(role, pattern), (role, pattern)
