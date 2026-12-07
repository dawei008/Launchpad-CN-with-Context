"""An evaluation covers the conversations of whoever starts it.

A member holding `eval.run` has the evaluators judge the conversations THEY opened; judging
everybody's is an administrator's to start. Three entrances — explicit session ids, a time
window, online evaluation — plus the recommendation evidence, and one layer under all of
them: where the hub decides which sessions a worker is handed
(`evaluation.service.plan_run`, the online scheduler's scan and dispatch), by the identity of
whoever started it. No screen is involved in any assertion below.

And what a member READS of an evaluation that covered other members' conversations (one an
administrator started, a canary's arm, a stored run that names them): the scores, never
the judge's text about those conversations (`evaluation/privacy.py`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.evaluation import online, privacy, recommendations
from app.evaluation import online_scheduler as sched
from app.evaluation import service as svc
from app.evaluation.models import EvalRecommendation, EvalResult, EvalRun, OnlineSample
from app.models.ledger import Agent, ChatSession, ReplaySession, User
from app.models.policy import PolicyRuntimeSession
from app.services import replay_sessions
from app.services import session_visibility as sv
from tests import test_visibility as tv
from tests.conftest import ws_ctx
from tests.evaluation.fakes import FakeExecutor
from tests.evaluation.replay_as import OPERATOR
from tests.evaluation.test_online_configs import ledger_row
from tests.evaluation.test_online_scheduler import harness, scan_row
from tests.evaluation.test_runs_flow import stub_environment, wait_terminal
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin = tv.app, tv.admin

PAD = "-" + "0" * 24  # session ids as long as real ones
EVA_1, EVA_2 = "sess-eva-one" + PAD, "sess-eva-two" + PAD      # eva's conversations
EVA_DERIVED = "lpp-eva-derived" + PAD                           # … one's runtime session
ADA_1 = "sess-ada-one" + PAD                                    # another member's
ROOT_1 = "sess-root-one" + PAD                                  # the built-in administrator's
EXTERNAL = "sess-external" + PAD                                # no ledger row
REPLAYED = "sess-replayed" + PAD                                # a replay EVA started
ADA_REPLAYED = "sess-ada-replayed" + PAD                        # a replay ada started
OTHER_AGENT = "sess-eva-other-agent" + PAD                      # eva's, with another agent
EVERYTHING = [EVA_1, EVA_2, ADA_1, ROOT_1, EXTERNAL, REPLAYED]
SECRET = "the account number is 6222-0000"
EVALS = ["Builtin.Helpfulness"]


def _agent(name: str) -> str:
    return _add(Agent(name=name, method="zip_runtime", status="active", resource_id="rt-1",
                      arn="arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/rt-1",
                      spec={"name": name}))


def _conversation(agent: str, session_id: str, actor: str, created_by: str | None, *,
                  last_at: datetime | None = None) -> None:
    row = ChatSession(agent_id=agent, session_id=session_id, actor_id=actor,
                      created_by=created_by, created_by_name=actor, turns=1)
    if last_at is not None:
        row.created_at = row.last_at = last_at.replace(tzinfo=None)
    _add(row)


@pytest.fixture
def world(monkeypatch, app, admin):
    """One agent; eva (`eval.run` only) and ada (a builder) talked to it, so did the
    built-in administrator; an external caller left a session no ledger row claims, and an
    earlier evaluation replayed one from a dataset."""
    eva_id, eva = _person(app, "eva", permissions={"eval.run": True})
    ada_id, ada = _person(app, "ada", permissions={"eval.run": True, "agents.deploy": True})
    _bob_id, bob = _person(app, "bob")
    dev_id, dev = _person(app, "dev", permissions={"agents.deploy": True})
    carol_id, carol = _person(app, "carol", role="admin")
    agent, other_agent = _agent("scope-agent"), _agent("another-agent")
    _conversation(agent, EVA_1, "eva", eva_id)
    _conversation(agent, EVA_2, "eva", eva_id)
    _conversation(agent, ADA_1, "ada", ada_id)
    _conversation(agent, ROOT_1, "local-admin", None)
    _conversation(other_agent, OTHER_AGENT, "eva", eva_id)
    with SessionLocal() as db:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=EVA_1, principal="user:eva",
                                    runtime_session_id=EVA_DERIVED))
        db.commit()
    for sid, user_id, name in ((REPLAYED, eva_id, "eva"), (ADA_REPLAYED, ada_id, "ada")):
        run_id = _add(EvalRun(agent_id=agent, agent_name="scope-agent", status="completed",
                              evaluators=EVALS, dataset_name="ds", session_ids=[sid],
                              scenario_map={sid: {"scenario_id": "s1", "input": "q"}},
                              created_by=user_id, created_by_name=name))
        with SessionLocal() as db:
            # what `eval_tokens.prepare` records before a replay is dispatched: the session
            # is its initiator's, like a conversation they opened
            replay_sessions.record(
                db, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent, job_id=run_id,
                owner_kind="eval_run", owner_id=run_id, created_by=user_id,
                created_by_name=name, session_ids=[sid])
            db.commit()
    env, _calls = stub_environment(monkeypatch)
    # the telemetry would name everything in the window; only an administrator's run asks it
    monkeypatch.setattr(svc, "discover_sessions",
                        lambda ws, **kw: env.discovered.append(kw) or list(EVERYTHING))
    return SimpleNamespace(agent=agent, other_agent=other_agent, env=env, admin=admin,
                           eva=eva, ada=ada, bob=bob, dev=dev, carol=carol,
                           eva_id=eva_id, ada_id=ada_id, dev_id=dev_id, carol_id=carol_id)


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


def _built_by(world, user_id: str) -> None:
    """Record `user_id` as the creator of the world's agent. An evaluation is read by its
    starter, the evaluated agent's creator and an administrator (users-and-ownership §7.6,
    `tests/test_evaluation_is_per_person.py`); what such a reader is shown of the TEXT is
    this file's subject, so a test names who the reader is."""
    with SessionLocal() as db:
        db.get(Agent, world.agent).created_by = user_id
        db.commit()


def _reader(user_id: str | None, name: str, *, is_admin: bool = False) -> dict[str, Any]:
    return {"user_id": user_id, "human_actor": name, "admin": is_admin}


def _handed_to_the_worker(world) -> list[str]:
    """The sessions of every job the hub dispatched — what a worker actually read."""
    return [s["session_id"] for job in world.env.submitted for s in job.spec["sessions"]]


def _start(client, world, **scope) -> Any:
    return client.post("/api/eval/runs", json={
        "agent_id": world.agent, "evaluators": EVALS, "wait_seconds": 0, **scope})


# ── the predicate ────────────────────────────────────────────────────────────────────


def test_what_a_reader_may_have_judged(world):
    db = SessionLocal()
    try:
        asked = [EVA_1, ADA_1, EVA_DERIVED, ROOT_1, EXTERNAL, REPLAYED, ADA_REPLAYED,
                 "no-such-session", EVA_1]
        eva = _reader(world.eva_id, "eva")
        # her conversations, the runtime session derived from one, the replay SHE started —
        # in the order asked, once each; another member's conversation or replay, the
        # administrator's, a session nobody's row claims and an id that does not exist are
        # dropped alike
        assert sv.evaluable_session_ids(db, DEFAULT_WORKSPACE_ID, eva, asked) == [
            EVA_1, EVA_DERIVED, REPLAYED]
        assert sv.evaluable_session_ids(db, DEFAULT_WORKSPACE_ID, sv.ADMIN_READER, asked) == [
            EVA_1, ADA_1, EVA_DERIVED, ROOT_1, EXTERNAL, REPLAYED, ADA_REPLAYED,
            "no-such-session"]
        ada = _reader(world.ada_id, "ada")
        assert sv.evaluable_session_ids(db, DEFAULT_WORKSPACE_ID, ada, asked) == [
            ADA_1, ADA_REPLAYED]
        # a caller that names nobody is a member nobody is — not an administrator — and
        # started no replay
        for nobody in (None, {}, {"admin": "true"}, {"admin": 1}, "admin"):
            assert sv.evaluable_session_ids(db, DEFAULT_WORKSPACE_ID, nobody, asked) == []
            assert not sv.reader_is_admin(nobody)
        # not hers in ANOTHER workspace's ledger
        assert sv.evaluable_session_ids(db, "ws-elsewhere", eva, [EVA_1]) == []
        # the row-at-a-time form the pickers use agrees
        universe = sv.evaluable_universe(db, DEFAULT_WORKSPACE_ID, eva)
        assert universe == {EVA_1, EVA_2, EVA_DERIVED, OTHER_AGENT, REPLAYED}
    finally:
        db.close()


def test_a_window_is_the_readers_own_conversations_with_that_agent_in_it(world):
    now = datetime.now(UTC)
    _conversation(world.agent, "sess-eva-old" + PAD, "eva", world.eva_id,
                  last_at=now - timedelta(hours=30))
    db = SessionLocal()
    try:
        def window(reader, **kw):
            return sv.own_window_session_ids(
                db, DEFAULT_WORKSPACE_ID, reader, agent_id=kw.pop("agent", world.agent),
                start=now - timedelta(hours=kw.pop("hours", 24)), end=now,
                limit=kw.pop("limit", 50))

        eva = _reader(world.eva_id, "eva")
        assert set(window(eva)) == {EVA_1, EVA_2}  # not the 30 h old one, not ada's
        assert set(window(eva, hours=48)) == {EVA_1, EVA_2, "sess-eva-old" + PAD}
        assert window(eva, agent=world.other_agent) == [OTHER_AGENT]
        assert len(window(eva, limit=1)) == 1
        assert window(eva, agent=None) == []  # a log source has no ledger conversation
        assert window(_reader(world.ada_id, "ada")) == [ADA_1]
        assert window(None) == []
    finally:
        db.close()


def test_a_standing_configuration_reads_with_its_creators_identity_now(world):
    db = SessionLocal()
    try:
        assert sv.reader_of_creator(db, None) == sv.ADMIN_READER  # no creator: an administrator's
        assert sv.reader_is_admin(sv.reader_of_creator(db, world.carol_id))
        eva = sv.reader_of_creator(db, world.eva_id)
        assert eva == {**_reader(world.eva_id, "eva"), "active": True}
        assert sv.evaluable_session_ids(db, DEFAULT_WORKSPACE_ID, eva, [EVA_1, ADA_1]) == [EVA_1]
        db.get(User, world.carol_id).role = "member"  # demoted: her configurations narrow
        db.commit()
        assert not sv.reader_is_admin(sv.reader_of_creator(db, world.carol_id))
        # an account that is gone, disabled or expired reads NOTHING — not even what it
        # opened, and not everything although its row still says administrator
        gone = sv.reader_of_creator(db, "gone-account")
        assert gone == {**_reader("gone-account", ""), "active": False}
        db.get(User, world.eva_id).status = "disabled"
        admin_row = db.get(User, world.carol_id)
        admin_row.role, admin_row.expires_at = "admin", datetime.now(UTC) - timedelta(days=1)
        db.commit()
        now = datetime.now(UTC)
        for lapsed in (gone, sv.reader_of_creator(db, world.eva_id),
                       sv.reader_of_creator(db, world.carol_id)):
            assert not sv.reader_is_active(lapsed) and not sv.reader_is_admin(lapsed)
            assert sv.evaluable_session_ids(
                db, DEFAULT_WORKSPACE_ID, lapsed, [EVA_1, REPLAYED]) == []
            assert sv.evaluable_universe(db, DEFAULT_WORKSPACE_ID, lapsed) == frozenset()
            assert sv.own_window_session_ids(
                db, DEFAULT_WORKSPACE_ID, lapsed, agent_id=world.agent,
                start=now - timedelta(hours=24), end=now, limit=10) == []
    finally:
        db.close()


# ── entrance 1: the sessions somebody names ──────────────────────────────────────────


def test_a_members_run_over_named_sessions_reads_their_own(world, mode):
    res = _start(world.eva, world, session_ids=[EVA_1, ADA_1, EXTERNAL, ROOT_1, REPLAYED])
    assert res.status_code == 201, res.text
    run = res.json()
    assert run["session_ids"] == [EVA_1, REPLAYED]
    assert run["session_scope"] == {"mode": "own", "requested": 5, "evaluated": 2}
    assert wait_terminal(world.eva, run["id"])["status"] == "completed"
    # the worker was handed her conversation (through its derived runtime session) and the
    # replay — nothing of ada's, the administrator's or the external caller's
    handed = _handed_to_the_worker(world)
    assert set(handed) == {EVA_DERIVED, REPLAYED}
    with SessionLocal() as db:
        judged = {r.session_id for r in db.query(EvalResult).filter(EvalResult.run_id == run["id"])}
    assert judged and judged <= {EVA_1, EVA_DERIVED, REPLAYED}


def test_a_member_naming_only_other_peoples_sessions_is_told_so_and_nothing_is_read(world, mode):
    with SessionLocal() as db:
        before = db.query(EvalRun).filter(EvalRun.created_by == world.eva_id).count()
    # another member's conversation, the administrator's, an unclaimed session, an unknown
    # id — and the replay ANOTHER member started: read like that member's conversation
    res = _start(world.eva, world,
                 session_ids=[ADA_1, ROOT_1, EXTERNAL, "no-such" + PAD, ADA_REPLAYED])
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "run.no_own_sessions"
    assert body["detail"] == {"scope": "own", "requested": 5}
    assert "your own conversations" in body["message"]
    with SessionLocal() as db:
        assert db.query(EvalRun).filter(EvalRun.created_by == world.eva_id).count() == before
    assert world.env.submitted == []


@pytest.mark.parametrize("who", ["carol", "admin"])
@pytest.mark.usefixtures("administrator_reads_the_account")  # names an unledgered session
def test_an_administrators_run_over_named_sessions_reads_them_all(world, mode, who):
    client = getattr(world, who)
    res = _start(client, world, session_ids=[EVA_2, ADA_1, EXTERNAL, ROOT_1])
    assert res.status_code == 201, res.text
    run = res.json()
    assert run["session_ids"] == [EVA_2, ADA_1, EXTERNAL, ROOT_1]
    assert run["session_scope"] == {"mode": "all", "requested": 4, "evaluated": 4}
    assert wait_terminal(client, run["id"])["status"] == "completed"
    assert set(_handed_to_the_worker(world)) == {EVA_2, ADA_1, EXTERNAL, ROOT_1}


# ── entrance 2: a time window ────────────────────────────────────────────────────────


@pytest.mark.parametrize("run_mode", ["evaluators", "insights"])
def test_a_members_window_is_their_own_conversations(world, mode, run_mode):
    res = _start(world.eva, world, lookback_hours=24, mode=run_mode)
    assert res.status_code == 201, res.text
    run = res.json()
    assert set(run["session_ids"]) == {EVA_1, EVA_2} and run["dataset_name"] == "window:24h"
    assert run["session_scope"] == {"mode": "own", "requested": None, "evaluated": 2}
    wait_terminal(world.eva, run["id"])
    assert set(_handed_to_the_worker(world)) == {EVA_DERIVED, EVA_2}
    # the ledger answered whose they are: the telemetry — everybody's window — was not asked
    assert world.env.discovered == []


def test_a_member_with_no_conversation_in_the_window_is_told_so(world, mode):
    res = world.ada.post("/api/eval/runs", json={
        "agent_id": world.other_agent, "evaluators": EVALS, "lookback_hours": 24,
        "wait_seconds": 0})
    assert res.status_code == 409 and res.json()["code"] == "run.no_own_sessions", res.text
    assert res.json()["detail"] == {"scope": "own", "requested": None}
    assert world.env.submitted == [] and world.env.discovered == []


@pytest.mark.parametrize("run_mode", ["evaluators", "insights"])
def test_an_administrators_window_is_everybodys(world, mode, run_mode):
    res = _start(world.carol, world, lookback_hours=24, mode=run_mode)
    assert res.status_code == 201, res.text
    run = wait_terminal(world.carol, res.json()["id"])
    assert run["session_scope"]["mode"] == "all"
    handed = set(_handed_to_the_worker(world))
    # everything the telemetry named in the window (an insights window is pinned at the
    # request and read through the derived runtime session, like a named one)
    assert handed in (set(EVERYTHING), set(EVERYTHING) - {EVA_1} | {EVA_DERIVED})
    assert {ADA_1, ROOT_1, EXTERNAL} <= handed
    assert len(world.env.discovered) == 1


@pytest.mark.usefixtures("administrator_reads_the_account")  # names an unledgered session
def test_a_log_source_is_an_administrators_to_evaluate(world, mode, monkeypatch):
    from app.evaluation import routers as eval_routers

    monkeypatch.setattr(eval_routers, "_assert_log_groups_exist", lambda ws, groups: None)
    # a log source of THIS environment: the service of one of its agents, the spans log
    body = {"log_source": {"service_name": "rt.DEFAULT", "log_group_names": ["aws/spans"]},
            "evaluators": EVALS, "session_ids": [EXTERNAL], "wait_seconds": 0}
    res = world.eva.post("/api/eval/runs", json=body)
    assert res.status_code == 403 and res.json()["code"] == "run.log_source_admin_only", res.text
    assert world.env.submitted == []
    res = world.carol.post("/api/eval/runs", json=body)
    assert res.status_code == 201, res.text
    assert res.json()["session_scope"]["mode"] == "all"
    # … and not another environment's or another tool's, whoever asks
    foreign = {**body, "log_source": {"service_name": "ext.DEFAULT",
                                      "log_group_names": ["/ext/logs"]}}
    res = world.carol.post("/api/eval/runs", json=foreign)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "run.log_source_not_in_environment"


def test_a_rerun_is_the_callers_own_scope_not_the_sources(world, mode):
    _built_by(world, world.eva_id)  # the agent is eva's: she opens the runs on it
    source = _start(world.carol, world, session_ids=[EVA_1, ADA_1]).json()
    wait_terminal(world.carol, source["id"])
    world.env.submitted.clear()
    # a session-scope run cannot be re-run at all (its sessions are in the past); a window can
    window = _start(world.carol, world, lookback_hours=24).json()
    wait_terminal(world.carol, window["id"])
    world.env.submitted.clear()
    res = world.eva.post(f"/api/eval/runs/{window['id']}/rerun")
    assert res.status_code == 201, res.text
    rerun = res.json()
    assert set(rerun["session_ids"]) == {EVA_1, EVA_2}
    assert rerun["session_scope"]["mode"] == "own"
    wait_terminal(world.eva, rerun["id"])
    assert set(_handed_to_the_worker(world)) == {EVA_DERIVED, EVA_2}


# ── the layer under the entrances ────────────────────────────────────────────────────


def _plan(world, run_id: str, **kw: Any):
    return svc.plan_run(
        run_id, workspace=ws_ctx(id=DEFAULT_WORKSPACE_ID), agent_arn="arn", agent_id=world.agent,
        protocol="http", service_name="svc.DEFAULT", log_group="/lg",
        log_groups=["aws/spans", "/lg"], items=[], evaluators=EVALS, mode="evaluators",
        wait_seconds=0, insights=None, actor_model_id=None, initiator=OPERATOR, **kw)


def test_the_plan_itself_narrows_a_passive_scope_to_whoever_started_the_run(world):
    """`plan_run` is where the worker's sessions are resolved: it applies the scope on its
    own, whatever the route in front of it did — and a caller that names nobody gets
    nothing passive at all."""
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="scope-agent", status="queued",
                          evaluators=EVALS))
    named = [EVA_1, ADA_1, EXTERNAL, ROOT_1]
    eva = _reader(world.eva_id, "eva")
    plan = _plan(world, run_id, existing_session_ids=named, time_range=None, reader=eva)
    assert plan.session_ids == [EVA_DERIVED]
    plan = _plan(world, run_id, existing_session_ids=named, time_range=None,
                 reader=sv.ADMIN_READER)
    assert plan.session_ids == [EVA_DERIVED, ADA_1, EXTERNAL, ROOT_1]
    now = datetime.now(UTC)
    window = {"startTime": now - timedelta(hours=24), "endTime": now}
    plan = _plan(world, run_id, existing_session_ids=None, time_range=window, reader=eva)
    assert set(plan.session_ids) == {EVA_DERIVED, EVA_2}
    plan = _plan(world, run_id, existing_session_ids=None, time_range=window,
                 reader=sv.ADMIN_READER)
    assert plan.session_ids == EVERYTHING
    # no reader (the default), and a member with nothing of their own in scope
    for kw in ({"existing_session_ids": named, "time_range": None},
               {"existing_session_ids": None, "time_range": window},
               {"existing_session_ids": [ADA_1], "time_range": None, "reader": eva}):
        with pytest.raises(AppError) as refused:
            _plan(world, run_id, **kw)
        assert refused.value.code == "run.no_own_sessions"
    assert len(world.env.discovered) == 1  # only the administrator's window asked the telemetry


@pytest.mark.parametrize("who, is_admin", [("eva", False), ("carol", True)])
def test_the_run_hands_its_starter_to_the_plan(world, monkeypatch, who, is_admin):
    """The request narrows the scope so that it can answer; the plan narrows it again from
    the SAME reader — handed on by `submit_run`, not replaced by an unfiltered one."""
    seen: list[Any] = []
    real = svc.plan_run

    def plan(run_id, **kwargs):
        seen.append(kwargs.get("reader"))
        return real(run_id, **kwargs)

    monkeypatch.setattr(svc, "plan_run", plan)
    client = getattr(world, who)
    run = _start(client, world, session_ids=[EVA_1, EVA_2]).json()
    wait_terminal(client, run["id"])
    (reader,) = seen
    assert sv.reader_is_admin(reader) is is_admin
    assert reader["human_actor"] == who
    assert reader["user_id"] == getattr(world, f"{who}_id")


def test_submit_run_without_a_reader_reads_nothing_passive(world):
    db = SessionLocal()
    try:
        agent = db.get(Agent, world.agent)
        for scope in ({"session_ids": [EVA_1, ADA_1]},
                      {"time_range": {"startTime": datetime.now(UTC) - timedelta(hours=1),
                                      "endTime": datetime.now(UTC)}, "lookback_hours": 1}):
            with pytest.raises(AppError) as refused:
                svc.submit_run(agent=agent, workspace=ws_ctx(id=DEFAULT_WORKSPACE_ID),
                               dataset_items=[], dataset_id=None, dataset_name=None,
                               evaluators=EVALS, **scope)
            assert refused.value.code == "run.no_own_sessions"
        with pytest.raises(AppError) as refused:
            svc.submit_run(agent=None, workspace=ws_ctx(id=DEFAULT_WORKSPACE_ID),
                           dataset_items=[], dataset_id=None, dataset_name=None,
                           evaluators=EVALS, session_ids=[EXTERNAL],
                           log_source={"service_name": "x.DEFAULT", "log_group_names": ["/x"]},
                           reader=_reader(world.eva_id, "eva"))
        assert refused.value.code == "run.log_source_admin_only"
    finally:
        db.close()
    assert world.env.submitted == []


def test_a_dataset_replay_reads_no_conversation_and_is_not_narrowed(world, mode):
    dataset = world.eva.post("/api/eval/datasets", json={
        "name": "ds-eva", "items": [{"prompt": "what is 6 x 7?"}]})
    assert dataset.status_code == 201, dataset.text
    res = _start(world.eva, world, dataset_id=dataset.json()["id"])
    assert res.status_code == 201, res.text
    run = wait_terminal(world.eva, res.json()["id"])
    assert run["status"] == "completed" and run["session_scope"] is None
    assert len(run["session_ids"]) == 1


# ── entrance 3: online evaluation ────────────────────────────────────────────────────


ONLINE = {"evaluators": EVALS, "sampling_percentage": 100.0, "session_timeout_minutes": 15,
          "filters": [], "enable_on_create": False}


def test_starting_online_evaluation_is_an_administrators(world, mode, monkeypatch):
    monkeypatch.setattr(online, "_log_group_exists", lambda *a, **k: True)
    body = {"agent_id": world.agent, **ONLINE}
    for member in (world.eva, world.ada, world.bob):
        res = member.post("/api/eval/online", json=body)
        assert res.status_code == 403 and res.json()["code"] == "auth.forbidden", res.text
    res = world.carol.post("/api/eval/online", json=body)
    assert res.status_code == 201, res.text
    config_id = res.json()["config_id"]
    # it is the administrator's who created it (and the agent's creator's) to read; editing,
    # resuming and running a report are not a member's — answered before any lookup
    assert world.eva.get(f"/api/eval/online/{config_id}").status_code == 404
    for method, path in (("PATCH", ""), ("POST", "/resume"), ("POST", "/reports")):
        res = world.eva.request(method, f"/api/eval/online/{config_id}{path}", json={})
        assert res.status_code == 403 and res.json()["code"] == "auth.forbidden", (path, res.text)


NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)


def _scan_rows() -> list[dict[str, Any]]:
    return [scan_row(sid, NOW - timedelta(minutes=30)) for sid in EVERYTHING]


def _config(world, config_id: str, **cols: Any) -> None:
    db = SessionLocal()
    try:
        ledger_row(db, db.get(Agent, world.agent), config_id, name=cols.pop("name", config_id),
                   sampling_percentage=100.0, session_timeout_minutes=15, evaluators=EVALS,
                   execution_status="ENABLED", status="ACTIVE", **cols)
    finally:
        db.close()


def _sampled(config_id: str) -> dict[str, str]:
    with SessionLocal() as db:
        return {s.session_id: s.status for s in db.query(OnlineSample).filter(
            OnlineSample.config_id == config_id)}


def _tick(rows, **over):
    executor, _queries, kwargs = harness(rows=rows)
    with SessionLocal() as db:
        report = sched.tick(db, NOW, **{**kwargs, **over})
    return executor, report


def test_the_scheduler_samples_by_the_configurations_creator(world):
    """The scan and the dispatch ask whose conversations the configuration may read, of its
    creator as they are at that tick: a member's (a stored one: starting online evaluation
    is an administrator's) samples the member's own; an administrator's, and one with no
    recorded creator, everybody's."""
    _config(world, "oe_eva", created_by=world.eva_id, created_by_name="eva")
    _config(world, "oe_carol", created_by=world.carol_id, created_by_name="carol")
    _config(world, "oe_root")  # no creator: the built-in administrator's
    executor, _report = _tick(_scan_rows())
    assert set(_sampled("oe_eva")) == {EVA_1, EVA_2, REPLAYED}
    assert set(_sampled("oe_carol")) == set(EVERYTHING)
    assert set(_sampled("oe_root")) == set(EVERYTHING)
    handed = {job.spec["config_id"]: {s["session_id"] for s in job.spec["sessions"]}
              for job in executor.submitted}
    assert handed == {"oe_eva": {EVA_1, EVA_2, REPLAYED}, "oe_carol": set(EVERYTHING),
                      "oe_root": set(EVERYTHING)}


def test_a_creator_who_is_no_longer_an_administrator_narrows_the_configuration(world):
    _config(world, "oe_carol", created_by=world.carol_id, created_by_name="carol")
    with SessionLocal() as db:
        db.get(User, world.carol_id).role = "member"
        db.commit()
    _tick(_scan_rows())
    # carol opened no conversation and started no replay: eva's replay is not hers to judge
    assert _sampled("oe_carol") == {}


def test_a_creator_whose_account_lapsed_stops_the_configuration_reading(world):
    _config(world, "oe_eva", created_by=world.eva_id, created_by_name="eva")
    _config(world, "oe_carol", created_by=world.carol_id, created_by_name="carol")
    with SessionLocal() as db:
        db.get(User, world.eva_id).status = "disabled"
        db.get(User, world.carol_id).expires_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()
    executor, _report = _tick(_scan_rows())
    assert _sampled("oe_eva") == {} and _sampled("oe_carol") == {}
    assert executor.submitted == []


def test_samples_queued_before_the_rule_are_settled_unread_at_dispatch(world):
    _config(world, "oe_eva", created_by=world.eva_id, created_by_name="eva")
    with SessionLocal() as db:
        for sid in (EVA_1, ADA_1, EXTERNAL):
            db.add(OnlineSample(workspace_id=DEFAULT_WORKSPACE_ID, config_id="oe_eva",
                                session_id=sid, status=sched.SAMPLE_QUEUED,
                                sampled_at=NOW - timedelta(minutes=5)))
        db.commit()
    executor, _report = _tick([])
    (job,) = executor.submitted
    assert [s["session_id"] for s in job.spec["sessions"]] == [EVA_1]
    assert _sampled("oe_eva") == {EVA_1: "dispatched", ADA_1: "failed", EXTERNAL: "failed"}
    with SessionLocal() as db:
        dropped = db.query(OnlineSample).filter(OnlineSample.session_id == ADA_1).one()
        assert dropped.error == sched.OUT_OF_SCOPE_ERROR and dropped.retry_at is None


def test_a_canarys_arm_scores_the_traffic_the_canary_routes(world):
    """Not an evaluation somebody asked for: an arm of a runtime canary keeps sampling the
    canary's traffic whoever created the canary — what a member reads of it is decided
    where it is read."""
    # an arm records no creator today; were one stamped, the arm would still not follow it
    _config(world, "oe_arm", name="can_abcdef12_T1", created_by=world.eva_id,
            created_by_name="eva")
    with SessionLocal() as db:
        row = db.query(online.OnlineEvalConfig).filter_by(config_id="oe_arm").one()
        assert online.owner_of(row.name) == "experiment"
        assert online.sampling_reader(db, row) == sv.ADMIN_READER
    _tick(_scan_rows())
    assert set(_sampled("oe_arm")) == set(EVERYTHING)


# ── recommendations ──────────────────────────────────────────────────────────────────


def _scored_run(world, sessions: list[str], **cols: Any) -> str:
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="scope-agent", status="completed",
                          evaluators=EVALS, session_ids=sessions, batch_eval_id="batch-1",
                          dataset_name=f"logs:{len(sessions)}", **cols))
    for index, sid in enumerate(sessions):
        _add(EvalResult(id=f"{run_id}-{index}", source="run", run_id=run_id, session_id=sid,
                        evaluator_id="Builtin.Helpfulness", level="SESSION", score=0.5,
                        label="Somewhat helpful", explanation=f"the user said: {SECRET} ({sid})"))
    return run_id


def _recommend(client, run_id: str):
    return client.post(f"/api/eval/runs/{run_id}/recommendations", json={
        "kinds": ["system_prompt"], "input_source": "manual", "system_prompt": "Help users."})


@pytest.fixture
def provider_jobs(monkeypatch):
    """The provider job is not run: what would have been its evidence is recorded."""
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(recommendations, "select_executor",
                        lambda settings, job_type: FakeExecutor())
    monkeypatch.setattr(recommendations, "assert_executor_ready", lambda *a, **k: None)
    monkeypatch.setattr(recommendations, "_model_for", lambda *a, **k: "global.zai.glm-5.3")
    monkeypatch.setattr(recommendations, "_check_evaluator", lambda *a, **k: "")

    def job(row_id, run_id, workspace, provider_id, model, kind, prompt, tools, exclude,
            executor, evaluator_id, private=None, initiator=None):
        started.append({"exclude": set(exclude), "private": set(private or ())})

    monkeypatch.setattr(recommendations, "_run_provider_job", job)
    monkeypatch.setattr(recommendations, "_spawn", lambda fn: fn())
    monkeypatch.setattr(recommendations, "refresh", lambda *a, **k: None)
    return started


def test_a_members_recommendation_reflects_on_their_own_conversations(world, mode, provider_jobs):
    run_id = _scored_run(world, [EVA_1, ADA_1, EXTERNAL], created_by=world.eva_id)
    res = _recommend(world.eva, run_id)
    assert res.status_code == 201, res.text
    (row,) = res.json()["recommendations"]
    assert row["result"]["scope"] == {"mode": "own", "left_out": [ADA_1, EXTERNAL]}
    assert provider_jobs == [{"exclude": set(), "private": {ADA_1, EXTERNAL}}]
    # an administrator's reflects on all of them
    res = _recommend(world.carol, run_id)
    assert res.json()["recommendations"][0]["result"]["scope"] == {"mode": "all", "left_out": []}
    assert provider_jobs[-1] == {"exclude": set(), "private": set()}


def test_a_member_cannot_start_a_recommendation_from_other_peoples_conversations_only(
    world, mode, provider_jobs
):
    run_id = _scored_run(world, [ADA_1, ROOT_1], created_by=world.eva_id)
    res = _recommend(world.eva, run_id)
    assert res.status_code == 409 and res.json()["code"] == "recommendation.no_own_sessions"
    assert provider_jobs == []
    with SessionLocal() as db:
        assert db.query(EvalRecommendation).count() == 0


def test_the_evidence_leaves_out_what_was_left_out_for_privacy(world):
    """`collect_run_evidence` is what reads the judge records and the transcripts: the
    sessions left out for privacy reach neither, and an insights run's feedback loses the
    clusters that include one."""
    run_id = _scored_run(world, [EVA_1, ADA_1], mode="evaluators")
    read: list[str] = []
    db = SessionLocal()
    try:
        run = db.get(EvalRun, run_id)
        evidence, _stats, _extra = recommendations.collect_run_evidence(
            db, run, ws_ctx(id=DEFAULT_WORKSPACE_ID), db.get(Agent, world.agent),
            want_tools=False, private={ADA_1},
            transcript=lambda sid: read.append(sid) or [{"role": "user", "text": "hello"}])
    finally:
        db.close()
    assert read == [EVA_1] and [e.session_id for e in evidence] == [EVA_1]


# ── reading what an evaluation wrote ─────────────────────────────────────────────────


def _results(client, run_id: str) -> dict[str, dict[str, Any]]:
    res = client.get(f"/api/eval/runs/{run_id}/results")
    assert res.status_code == 200, res.text
    return {s["session_id"]: s for s in res.json()["sessions"]}


def test_a_member_reads_the_scores_not_the_judges_text_about_other_peoples_conversations(
    world, mode
):
    # a run eva started that covers more than her own conversations (a stored run
    # §7.2 would not plan), on an agent dev built: both open it, each reads their own text
    _built_by(world, world.dev_id)
    run_id = _scored_run(world, [EVA_1, ADA_1, ROOT_1, EXTERNAL, REPLAYED],
                         created_by=world.eva_id)
    eva = _results(world.eva, run_id)
    for sid in (ADA_1, ROOT_1):  # another member's, the administrator's
        (row,) = eva[sid]["results"]
        assert row["explanation"] is None and row["withheld"] == privacy.WITHHELD
        assert (row["score"], row["label"]) == (0.5, "Somewhat helpful")
        assert eva[sid]["withheld"] == privacy.WITHHELD
    for sid in (EVA_1, REPLAYED):  # hers (her replay too)
        (row,) = eva[sid]["results"]
        assert SECRET in row["explanation"] and "withheld" not in row
    # the unclaimed one is nobody's: its text is the agent's creator's (dev) and an
    # administrator's, not eva's for having started the run (users-and-ownership §7.5)
    assert eva[EXTERNAL]["results"][0]["explanation"] is None
    res = world.eva.get(f"/api/eval/runs/{run_id}/results")
    assert res.text.count(SECRET) == 2
    # the agent's creator opens the run — holding `agents.deploy` instead of `eval.run`
    # opens the page — and reads the scores, not the text
    dev = _results(world.dev, run_id)
    assert all(dev[sid]["results"][0]["explanation"] is None
               for sid in (EVA_1, ADA_1, ROOT_1, REPLAYED))
    assert SECRET in dev[EXTERNAL]["results"][0]["explanation"]  # nobody's, on HIS agent
    assert world.dev.get(f"/api/eval/runs/{run_id}/results").text.count(SECRET) == 1
    # the replay eva started ran with eva's rights: its text is not the agent's creator's
    assert dev[REPLAYED]["withheld"] == privacy.WITHHELD
    assert (dev[REPLAYED]["results"][0]["score"], dev[REPLAYED]["results"][0]["label"]) == (
        0.5, "Somewhat helpful")
    # ada neither started the run nor built the agent: her conversation is in it, the run
    # is not hers to open (§7.6) — exactly like a run that does not exist
    for path in ("", "/results"):
        refused = world.ada.get(f"/api/eval/runs/{run_id}{path}")
        assert refused.status_code == 404 and refused.json()["code"] == "run.not_found"
    for client in (world.carol, world.admin):
        rows = _results(client, run_id)
        assert all(SECRET in s["results"][0]["explanation"] for s in rows.values())
    # the aggregate is its readers'
    assert world.eva.get(f"/api/eval/runs/{run_id}").status_code == 200


INSIGHTS = {
    "userIntents": [
        {"name": "Account question", "description": f"asks about: {SECRET}", "clusterId": 1,
         "affectedSessionCount": 2, "percentage": 66.7, "affectedSessions": [
             {"sessionId": EVA_1, "userMessages": ["mine: how do I reset it?"]},
             {"sessionId": ADA_1, "userMessages": [SECRET]}]},
        {"name": "Greeting", "description": "says hello", "clusterId": 2,
         "affectedSessionCount": 1, "percentage": 33.3, "affectedSessions": [
             {"sessionId": EVA_2, "userMessages": ["hello there"]}]},
    ],
    "executionSummaries": [
        {"name": "Looked it up", "description": f"looked up {SECRET}", "clusterId": 1,
         "affectedSessionCount": 1, "percentage": 33.3, "affectedSessions": [
             {"sessionId": ADA_1, "approachTaken": f"read {SECRET}", "finalOutcome": SECRET}]},
    ],
    "failures": [
        {"name": "Hallucination", "category": "Hallucination", "description": SECRET,
         "affectedSessionCount": 1, "percentage": 33.3, "fix_recommendation": f"mind {SECRET}",
         "affectedSessions": [{"sessionId": ADA_1}],
         "subCategories": [{"name": "PROMPT", "rootCauses": [
             {"name": SECRET, "recommendation": SECRET}]}]},
    ],
    "failureDetection": [{"sessions": 3, "incomplete": 0, "lowConfidenceDropped": 0}],
}


def test_an_insights_report_keeps_its_counts_and_loses_the_text_about_other_people(world, mode):
    _built_by(world, world.dev_id)
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="scope-agent", status="completed",
                          mode="insights", evaluators=[], session_ids=[EVA_1, EVA_2, ADA_1],
                          dataset_name="window:24h", insights=INSIGHTS,
                          created_by=world.eva_id))
    res = world.eva.get(f"/api/eval/runs/{run_id}")
    assert res.status_code == 200 and SECRET not in res.text, res.text
    # the agent's creator (`agents.deploy` only) opens it and reads none of the text
    built = world.dev.get(f"/api/eval/runs/{run_id}")
    assert built.status_code == 200 and SECRET not in built.text
    seen = res.json()["insights"]
    mixed, own = seen["userIntents"]
    assert (mixed["name"], mixed["affectedSessionCount"], mixed["percentage"]) == (
        "Account question", 2, 66.7)
    assert mixed["description"] is None and mixed["withheld"] == privacy.WITHHELD
    assert mixed["affectedSessions"] == [
        {"sessionId": EVA_1, "userMessages": ["mine: how do I reset it?"]},
        {"sessionId": ADA_1, "withheld": privacy.WITHHELD}]
    assert own == INSIGHTS["userIntents"][1]  # a cluster of her own sessions is untouched
    (failure,) = seen["failures"]
    assert failure["subCategories"] == [] and failure["fix_recommendation"] is None
    assert failure["affectedSessionCount"] == 1 and failure["name"] == "Hallucination"
    assert seen["failureDetection"] == INSIGHTS["failureDetection"]
    # the list, and the comparison's run payloads, go through the same serializer
    assert SECRET not in world.eva.get("/api/eval/runs").text
    for client in (world.carol, world.admin):
        assert client.get(f"/api/eval/runs/{run_id}").json()["insights"] == INSIGHTS
    with SessionLocal() as db:
        assert db.get(EvalRun, run_id).insights == INSIGHTS  # a copy was redacted, not the row


def test_online_results_keep_the_scores_and_lose_the_text_about_other_people(world, mode):
    _built_by(world, world.eva_id)  # the configuration samples eva's agent: hers to open
    _config(world, "oe_carol", created_by=world.carol_id, created_by_name="carol")
    for index, sid in enumerate((EVA_1, ADA_1)):
        _add(EvalResult(id=f"online-{index}", source="online", config_id="oe_carol",
                        session_id=sid, evaluator_id="Builtin.Helpfulness", level="SESSION",
                        score=1.0, label="Very helpful", explanation=f"{SECRET} ({sid})",
                        created_at=datetime.now(UTC)))
    res = world.eva.get("/api/eval/online/oe_carol/results?range=24h")
    assert res.status_code == 200, res.text
    body = res.json()
    recent = {row["session_id"]: row for row in body["recent"]}
    assert SECRET in recent[EVA_1]["explanation"]
    assert recent[ADA_1]["explanation"] is None and recent[ADA_1]["score"] == 1.0
    assert recent[ADA_1]["withheld"] == privacy.WITHHELD
    assert body["evaluators"][0]["count"] == 2 and body["evaluators"][0]["mean"] == 1.0
    full = world.carol.get("/api/eval/online/oe_carol/results?range=24h").json()
    assert all(SECRET in row["explanation"] for row in full["recent"])


def test_a_recommendation_written_from_other_peoples_conversations_is_withheld(
    world, mode, provider_jobs
):
    # eva's run on the agent ada built: both open it (§7.6)
    _built_by(world, world.ada_id)
    run_id = _scored_run(world, [EVA_1, ADA_1], created_by=world.eva_id)
    _recommend(world.carol, run_id)  # an administrator's: written from both conversations
    with SessionLocal() as db:
        row = db.query(EvalRecommendation).one()
        row.status = "COMPLETED"
        row.result = {**row.result, "recommended_prompt": f"Never repeat {SECRET}.",
                      "explanation": f"a user said {SECRET}"}
        db.commit()
        rec_id = row.id
    res = world.eva.get(f"/api/eval/runs/{run_id}/recommendations")
    assert res.status_code == 200 and SECRET not in res.text, res.text
    (seen,) = res.json()["recommendations"]
    assert seen["withheld"] == privacy.WITHHELD and seen["status"] == "COMPLETED"
    assert seen["result"] == {"provider": "gepa_lite", "provider_model_id": "global.zai.glm-5.3",
                              "scope": {"mode": "all", "left_out": []}}
    assert seen["final_prompt"] is None
    # accepting it would publish the text into the agent
    res = world.ada.post(f"/api/eval/runs/{run_id}/recommendations/{rec_id}/accept")
    assert res.status_code == 403 and res.json()["code"] == "recommendation.withheld", res.text
    for client in (world.carol, world.admin):
        (full,) = client.get(f"/api/eval/runs/{run_id}/recommendations").json()["recommendations"]
        assert SECRET in full["result"]["explanation"] and "withheld" not in full


def test_a_recommendation_an_optimisation_somebody_else_started_wrote_is_withheld(
    world, mode, provider_jobs
):
    """An optimiser rolls the dataset out against the real agent AS whoever started it, and
    reflects the recommended prompt from what came back. Started by an administrator on a
    run whose sessions are all eva's own, its text is still not eva's to read: the rollouts
    ran with the administrator's rights. (The evidence sessions alone do not decide —
    those are hers.)"""
    _built_by(world, world.ada_id)
    run_id = _scored_run(world, [EVA_1, REPLAYED], created_by=world.eva_id)
    _recommend(world.carol, run_id)
    with SessionLocal() as db:
        row = db.query(EvalRecommendation).one()
        row.status = "COMPLETED"
        row.result = {**row.result, "recommended_prompt": f"Always mention {SECRET}.",
                      "explanation": f"a rollout returned {SECRET}"}
        # what `eval_tokens.prepare` records for the optimiser's job: its rollout sessions,
        # as the initiator's (carol), under the recommendation row
        replay_sessions.record(
            db, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=world.agent,
            job_id=row.recommendation_id, owner_kind=replay_sessions.OWNER_OPTIMIZE,
            owner_id=row.id, created_by=world.carol_id, created_by_name="carol",
            session_ids=["opt-0a1b2c3d-" + "f" * 32])
        db.commit()
        rec_id = row.id
    res = world.eva.get(f"/api/eval/runs/{run_id}/recommendations")
    assert res.status_code == 200 and SECRET not in res.text, res.text
    (seen,) = res.json()["recommendations"]
    assert seen["withheld"] == privacy.WITHHELD and seen["final_prompt"] is None
    res = world.ada.post(f"/api/eval/runs/{run_id}/recommendations/{rec_id}/accept")
    assert res.status_code == 403 and res.json()["code"] == "recommendation.withheld", res.text
    for client in (world.carol, world.admin):
        (full,) = client.get(f"/api/eval/runs/{run_id}/recommendations").json()["recommendations"]
        assert SECRET in full["result"]["explanation"] and "withheld" not in full
    # the same row without rollouts of somebody else is hers to read (the control)
    with SessionLocal() as db:
        db.query(ReplaySession).filter(ReplaySession.owner_id == rec_id).delete()
        db.commit()
    (hers,) = world.eva.get(f"/api/eval/runs/{run_id}/recommendations").json()["recommendations"]
    assert SECRET in hers["result"]["explanation"] and "withheld" not in hers


def test_a_members_own_recommendation_is_theirs_to_read_and_not_another_members(
    world, mode, provider_jobs
):
    _built_by(world, world.ada_id)
    run_id = _scored_run(world, [EVA_1, ADA_1], created_by=world.eva_id)
    _recommend(world.eva, run_id)  # left ada's out: written from eva's conversation only
    with SessionLocal() as db:
        row = db.query(EvalRecommendation).one()
        row.status = "COMPLETED"
        row.result = {**row.result, "explanation": f"eva said {SECRET}"}
        db.commit()
    (mine,) = world.eva.get(f"/api/eval/runs/{run_id}/recommendations").json()["recommendations"]
    assert SECRET in mine["result"]["explanation"] and "withheld" not in mine
    res = world.ada.get(f"/api/eval/runs/{run_id}/recommendations")
    assert SECRET not in res.text and res.json()["recommendations"][0]["withheld"]


def test_the_redaction_functions_leave_an_unfiltered_reader_and_plain_data_alone():
    everything = privacy.Reader.ALL
    payload = {"sessions": [{"session_id": ADA_1, "results": [{"explanation": "x"}]}]}
    assert privacy.run_results(payload, everything) is payload
    assert privacy.run_insights(INSIGHTS, everything) is INSIGHTS
    assert privacy.online_results({"recent": [{"session_id": ADA_1}]}, everything) == {
        "recent": [{"session_id": ADA_1}]}
    reader = privacy.Reader(others=frozenset({ADA_1}))
    assert privacy.run_insights(None, reader) is None
    assert privacy.run_insights({"errors": [{"session_id": ADA_1, "error": "boom"}]}, reader) == {
        "errors": [{"session_id": ADA_1, "error": "boom"}]}
    check = {"status": "mismatch", "mismatches": [
        {"turn": 1, "expected_head": SECRET, "extracted_head": SECRET}]}
    out = privacy.run_results({"sessions": [
        {"session_id": ADA_1, "results": [], "extraction_check": check}]}, reader)
    assert out["sessions"][0]["extraction_check"]["mismatches"] == [
        {"turn": 1, "expected_head": None, "extracted_head": None}]
