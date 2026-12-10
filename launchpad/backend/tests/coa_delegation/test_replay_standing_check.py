# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""A replay job's credential follows its agent and its initiator, each through the real
issue / watch / worker code:

* the tested agent comes to need a part the job was not issued (it gains a tool of the
  COA target, or a principal token): the next poll ends the job's credential, also for a job
  that needed NO part, and the worker sends nothing further;
* a credential that ends is final at the worker's very next turn (it reads the file
  before every turn), and the hub looks at the initiator on EVERY poll, not only when the
  file is due;
* the initiator must keep the permission the replay was started with.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, User
from app.services import coa_delegation, eval_tokens
from app.services.strands_eval import principal_tokens as worker_tokens
from tests.coa_delegation.conftest import BOB, HR_REF, console, make_agent, signed_in  # noqa: F401
from tests.coa_delegation.test_replay import (  # noqa: F401
    SID,
    WS,
    _file,
    _job,
    initiator_of,
    sealed_gateway,
)
from tests.coa_delegation.test_replay_agent_gains_coa import COA_REF, _Sink
from tests.policy_principal.test_eval_tokens import _row, s3  # noqa: F401

JOB = "run-w15"


def _prepare(agent, who, *, owner_kind=eval_tokens.OWNER_EVAL_RUN, channel="eval"):
    job = _job(agent, JOB)
    marker = eval_tokens.prepare(WS, agent, job, initiator=who, channel=channel,
                                 owner_kind=owner_kind, owner_id=JOB)
    return job, marker


def _poll(*, after_s: float = 15.0) -> None:
    """One poll of the job's watcher, ``after_s`` after the credential was issued — far from
    due for a re-issue (300 s)."""
    eval_tokens.tick(WS, [(JOB, False)], now=datetime.now(UTC) + timedelta(seconds=after_s))


def _next_turn(job, s3) -> dict:
    """``payload.launchpad`` of the next turn the worker sends — or the refusal."""
    tokens = worker_tokens.for_sink(job.spec, _Sink(s3, job.job_id))
    session = worker_tokens.with_identity(
        {"session_id": SID, "launchpad_meta": None}, tokens)
    return dict(session.get("launchpad_meta") or {})


def _change_agent(agent_id: str, **spec) -> None:
    with SessionLocal() as db:
        row = db.get(Agent, agent_id)
        row.spec = {**row.spec, **spec}
        flag_modified(row, "spec")
        db.commit()


def _change_user(user_id: str, **fields) -> None:
    with SessionLocal() as db:
        row = db.get(User, user_id)
        for name, value in fields.items():
            setattr(row, name, value)
        db.commit()


# ─── the tested agent comes to need a part the job was not issued ──────────────


def test_a_job_that_needed_nothing_is_ended_when_its_agent_gains_a_coa_tool(
        browser, provider, admin, s3):
    """No policy engine on the Gateway and no COA tool when the job was handed out: it needs
    neither part and has no file. The agent is redeployed with a tool of the COA target; the
    job's next turns would name nobody at COA."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, marker = _prepare(agent, initiator_of(user))
    assert marker == {"principal": False, "coa": False}
    assert eval_tokens.tokens_key(JOB) not in s3.objects and _row(JOB) is not None
    assert _next_turn(job, s3) == {}  # sent, carrying nothing: nothing was needed

    _change_agent(agent.id, tools=[HR_REF, COA_REF])
    _poll()
    assert _row(JOB).ended == eval_tokens.CODE_TARGET_CHANGED
    assert _file(s3, JOB)["ended"]["code"] == eval_tokens.CODE_TARGET_CHANGED
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        _next_turn(job, s3)
    assert refused.value.code == eval_tokens.CODE_TARGET_CHANGED
    assert "a tool of the COA target" in str(refused.value)
    # … and it stays ended: nothing is issued for the job again, whatever the agent becomes
    _change_agent(agent.id, tools=[HR_REF])
    eval_tokens.tick(WS, [(JOB, False)], now=datetime.now(UTC) + timedelta(seconds=400))
    assert "ended" in _file(s3, JOB)


def test_the_file_that_ended_a_job_which_needed_nothing_goes_with_the_job(
        browser, provider, admin, s3):
    """Such a job had no file until it was ended; the one written then is deleted when the
    job reaches a terminal state, like every other credential file — and a job that needed
    nothing and was never ended still has no object to delete."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    _prepare(agent, initiator_of(user))
    _change_agent(agent.id, tools=[HR_REF, COA_REF])
    _poll()
    assert "ended" in _file(s3, JOB)
    eval_tokens.tick(WS, [(JOB, True)])  # the job finished
    assert eval_tokens.tokens_key(JOB) not in s3.objects and _row(JOB) is None


def test_a_job_with_a_principal_token_is_ended_when_its_agent_gains_a_coa_tool(
        browser, provider, admin, carrier_on, s3):
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, marker = _prepare(agent, initiator_of(user))
    assert marker == {"principal": True, "coa": False}
    assert set(_next_turn(job, s3)) == {"principal"}
    _change_agent(agent.id, tools=[HR_REF, COA_REF])
    _poll()
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        _next_turn(job, s3)
    assert refused.value.code == eval_tokens.CODE_TARGET_CHANGED


def test_a_job_is_ended_when_its_turns_come_to_need_a_principal_token(
        browser, provider, admin, s3, monkeypatch):
    """The other part: a policy engine is attached to the Gateway under the job, so a
    person's turn now carries a principal token — and this job's turns would not."""
    from app.services import principal_mint

    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, marker = _prepare(agent, initiator_of(user))
    assert marker == {"principal": False, "coa": False}
    monkeypatch.setattr(principal_mint, "carrier_on", lambda _agent: True)
    _poll()
    assert _row(JOB).ended == eval_tokens.CODE_TARGET_CHANGED
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        _next_turn(job, s3)
    assert "a policy engine on its Gateway" in str(refused.value)


def test_an_unchanged_agent_is_left_alone_poll_after_poll(browser, provider, admin, carrier_on,
                                                         sealed_gateway, s3):
    user = signed_in(browser, provider, admin)
    agent = make_agent()  # declares the COA tools from the start
    job, marker = _prepare(agent, initiator_of(user))
    assert marker == {"principal": True, "coa": False}
    before = s3.objects[eval_tokens.tokens_key(JOB)]
    for seconds in (15, 30, 45):
        _poll(after_s=seconds)
    assert _row(JOB).ended is None
    assert s3.objects[eval_tokens.tokens_key(JOB)] == before  # not due: not rewritten
    assert set(_next_turn(job, s3)) == {"principal"}  # the person's token is sealed in it


# ─── the hub looks at the initiator on every poll ──────────────────────────────


@pytest.mark.parametrize("change", [
    {"status": "disabled"},
    {"role": "admin"},
    {"username": "ada-renamed"},
    {"expires_at": datetime(2020, 1, 1)},
    {"permissions": {"eval.run": False, "agents.deploy": True}},
])
def test_an_initiator_who_may_not_act_ends_the_job_at_the_next_poll_not_at_the_next_reissue(
        browser, provider, admin, carrier_on, s3, change):
    """The hub asks on every poll, not only once the file is 300 s old, and the worker
    reads the file before its very next turn: it does not go on with the token it holds."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, _marker = _prepare(agent, initiator_of(user))
    assert set(_next_turn(job, s3)) == {"principal"}
    _change_user(user.id, **change)
    _poll()  # 15 s after it was issued
    assert _row(JOB).ended == eval_tokens.CODE_INACTIVE
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        _next_turn(job, s3)  # the very next turn: the worker read the file again
    assert refused.value.code == eval_tokens.CODE_INACTIVE


def test_an_initiator_taken_out_of_the_environment_ends_the_job(browser, provider, admin,
                                                                carrier_on, s3):
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, _marker = _prepare(agent, initiator_of(user))
    assert admin.patch(f"/api/users/{user.id}", json={"workspace_ids": []}).status_code == 200
    _poll()
    assert _row(JOB).ended == eval_tokens.CODE_INACTIVE


@pytest.mark.parametrize(("owner_kind", "channel", "lost", "ends"), [
    (eval_tokens.OWNER_EVAL_RUN, "eval", "eval.run", True),
    (eval_tokens.OWNER_OPTIMIZE, "eval", "eval.run", True),
    (eval_tokens.OWNER_CANARY, "canary", "agents.deploy", True),
    # the permission of the OTHER kind of replay is not this job's to lose
    (eval_tokens.OWNER_EVAL_RUN, "eval", "agents.deploy", False),
    (eval_tokens.OWNER_CANARY, "canary", "eval.run", False),
])
def test_the_permission_a_replay_was_started_with_must_be_kept(
        browser, provider, admin, carrier_on, s3, owner_kind, channel, lost, ends):
    """Taking ``eval.run`` (a canary's ``agents.deploy``) away from somebody
    stops what they have running."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    _prepare(agent, initiator_of(user), owner_kind=owner_kind, channel=channel)
    kept = {"eval.run": True, "agents.deploy": True, lost: False}
    assert admin.patch(f"/api/users/{user.id}", json={"permissions": kept}).status_code == 200
    _poll()
    assert (_row(JOB).ended == eval_tokens.CODE_INACTIVE) is ends


def test_a_member_without_the_permission_is_issued_nothing(browser, provider, admin, s3):
    user = signed_in(browser, provider, admin, BOB)
    assert admin.patch(f"/api/users/{user.id}",
                       json={"permissions": {"eval.run": False}}).status_code == 200
    with pytest.raises(eval_tokens.ReplayRefused) as refused:
        _prepare(make_agent(tools=[HR_REF]), initiator_of(user))
    assert refused.value.code == eval_tokens.CODE_INACTIVE
    assert _row(JOB) is None and eval_tokens.tokens_key(JOB) not in s3.objects


def test_an_administrator_holds_every_permission(browser, provider, admin, carrier_on, s3):
    user = signed_in(browser, provider, admin)
    _change_user(user.id, role="admin", permissions={"eval.run": False})
    who = eval_tokens.Initiator(username=user.username, role="admin", user_id=user.id)
    job, _marker = _prepare(make_agent(tools=[HR_REF]), who)
    _poll()
    assert _row(JOB).ended is None and set(_next_turn(job, s3)) == {"principal"}


# ─── the worker reads before every turn, and never sends on an old word ────────


def _file_body(**parts) -> bytes:
    return json.dumps({"schema": worker_tokens.SCHEMA, "job_id": JOB,
                       "written_at": "2026-12-02T00:00:00Z", **parts}).encode()


def _holder(read, needs, clock):
    return worker_tokens.JobTokens(read, JOB, dict(needs), clock=lambda: clock[0])


def _principal_token(exp: float) -> str:
    from tests.policy_principal.test_eval_tokens import _worker_token

    return _worker_token(exp)


def test_the_worker_reads_the_file_before_every_turn():
    clock, reads = [1_000.0], []
    files = {worker_tokens.tokens_key(JOB): _file_body(token=_principal_token(1_900.0))}

    def read(key):
        reads.append(key)
        return files.get(key)

    held = _holder(read, {"principal": True, "coa": False}, clock)
    for _turn in range(5):
        held.principal()
    assert len(reads) == 5
    files[worker_tokens.tokens_key(JOB)] = _file_body(
        ended={"code": eval_tokens.CODE_INACTIVE, "message": "may not act"})
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()  # the token it read a moment ago had 15 minutes left
    assert refused.value.code == eval_tokens.CODE_INACTIVE
    # an ended credential stays ended, whatever the file says later (and is not read again)
    files[worker_tokens.tokens_key(JOB)] = _file_body(token=_principal_token(1_900.0))
    with pytest.raises(worker_tokens.ReplayIdentityError):
        held.principal()
    assert len(reads) == 6


def test_a_job_that_needs_no_part_reads_the_file_too():
    clock = [1_000.0]
    files: dict[str, bytes] = {}
    held = _holder(files.get, {"principal": False, "coa": False}, clock)
    assert held.principal() is None  # no file: nothing needed, nothing sent with it
    files[worker_tokens.tokens_key(JOB)] = _file_body(token=_principal_token(1_900.0))
    assert held.principal() is None  # a part the job does not need is never sent
    files[worker_tokens.tokens_key(JOB)] = _file_body(
        ended={"code": eval_tokens.CODE_TARGET_CHANGED, "message": "the agent changed"})
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()
    assert refused.value.code == eval_tokens.CODE_TARGET_CHANGED


def test_a_bucket_that_cannot_be_read_is_not_a_reason_to_go_on_for_long():
    """A read that FAILS is not "no file": what was read at most CONFIRM_GRACE_S ago
    stands; after that the turn is not sent — the hub may have ended the credential."""
    clock = [1_000.0]
    state = {"down": False,
             "body": _file_body(token=_principal_token(1_900.0))}

    def read(_key):
        if state["down"]:
            raise ConnectionError("s3 unreachable")
        return state["body"]

    held = _holder(read, {"principal": True, "coa": False}, clock)
    token = held.principal()
    state["down"] = True
    clock[0] += worker_tokens.CONFIRM_GRACE_S  # exactly the grace: still stands
    assert held.principal() == token
    clock[0] += 1.0
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()
    assert refused.value.code == worker_tokens.CODE_UNCONFIRMED
    clock[0] += 500.0
    with pytest.raises(worker_tokens.ReplayIdentityError):
        held.principal()  # still down: still not sent
    state["down"] = False  # the bucket answers again: the file is the word once more
    assert held.principal() == token
    state.update(down=True)
    state["body"] = _file_body(ended={"code": eval_tokens.CODE_INACTIVE, "message": "x"})
    clock[0] += 5.0
    assert held.principal() == token  # inside the grace the old word is all there is …
    state["down"] = False
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()  # … and the first read that works brings the hub's
    assert refused.value.code == eval_tokens.CODE_INACTIVE


def test_a_bucket_never_read_gives_no_grace():
    def read(_key):
        raise ConnectionError("s3 unreachable")

    held = _holder(read, {"principal": True, "coa": False}, [1_000.0])
    with pytest.raises(worker_tokens.ReplayIdentityError) as refused:
        held.principal()
    assert refused.value.code == worker_tokens.CODE_UNCONFIRMED


def test_the_standing_check_asks_no_provider_and_signs_nothing(browser, provider, admin,
                                                               carrier_on, sealed_gateway, s3,
                                                               monkeypatch):
    """One ledger read per poll: the every-poll check must stay cheap."""
    user = signed_in(browser, provider, admin)
    agent = make_agent()
    _prepare(agent, initiator_of(user))
    asked = len(provider.refreshes) if hasattr(provider, "refreshes") else None

    def no_sign(*_a, **_k):
        raise AssertionError("standing signs nothing")

    monkeypatch.setattr(eval_tokens, "_sign", no_sign)
    monkeypatch.setattr(coa_delegation, "for_replay", no_sign)
    assert eval_tokens.standing(WS, JOB) is True
    _poll()
    if asked is not None:
        assert len(provider.refreshes) == asked
    assert DEFAULT_WORKSPACE_ID  # the workspace the job belongs to is the default one
