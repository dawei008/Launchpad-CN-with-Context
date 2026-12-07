# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""A replay the platform ran is read like a conversation of the person who STARTED it — by
that person and by an administrator, in a `shared` workspace as in an `isolated` one
(`services/replay_sessions.py`, users-and-ownership §7.3).

A replay acts as its initiator: the tested agent calls the tools their policies allow and
reads the data COA grants them. What it says is therefore what THEY may see. Were a
replayed session "nobody's conversation", a member could write a dataset, have
somebody with more rights replay it, and read the agent's answers in the run's results, in
the observability pages and through a dataset made from the session.

The matrix here: {shared, isolated} × {the initiator, another member who evaluates, a
builder, a business user, an administrator account, the built-in administrator} × every
route that answers with the words of a session, for a replay of each kind — an evaluation
run's scenario, a round of canary traffic, an optimiser's rollout, and one with no recorded
initiator. The evaluation pages' judge text is `tests/test_evaluation_scope.py`'s.
"""

from typing import Any

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import NotFoundError
from app.models.ledger import Agent, ChatSession, ReplaySession
from app.services import invoke as invoke_service
from app.services import memory_backend as mb
from app.services import observability as obs
from app.services import replay_sessions, session_visibility
from app.services import users as users_service
from app.services.policy_entities import Principal
from app.services.strands_eval import replay_partition
from tests import test_visibility as tv
from tests.test_conversation_privacy import (  # noqa: F401
    ASKED,
    EXTERNAL,
    NOT_FOUND,
    SERVICE,
    SID,
    _ask,
    _content_routes,
    _dataset_items,
    _from_sessions,
    _lists,
    _person,
    _refused_by_permission,
    _says,
    _transcript,
    mode,
    world,
)
from tests.test_visibility import _add

app, admin = tv.app, tv.admin

PAD = "-" + "0" * 30
R_EVA = "replay-eva-run" + PAD          # a scenario of the run eva started
R_CAROL = "replay-carol-run" + PAD      # … of a run an administrator started
R_ROOT = "replay-root-run" + PAD        # … of one with no recorded initiator
R_TRAFFIC = "replay-carol-traffic" + PAD  # a session of canary traffic carol sent
R_ROLLOUT = "opt-0a1b2c3d-" + "e" * 32  # a rollout of an optimisation carol started
OTHERS = (R_CAROL, R_ROOT, R_TRAFFIC, R_ROLLOUT)
TRACES = {"1" * 32: R_EVA, "2" * 32: R_CAROL, "3" * 32: R_ROOT, "4" * 32: R_TRAFFIC,
          "5" * 32: R_ROLLOUT}
TRACE_OF = {sid: trace for trace, sid in TRACES.items()}


def _user_id(username: str) -> str:
    with SessionLocal() as db:
        return users_service.find_by_username(db, username).id


@pytest.fixture
def replays(world, app, monkeypatch):
    """The fixture's world, plus five replayed sessions of its agent, recorded as
    `eval_tokens.prepare` records them before a job is dispatched; fay evaluates too."""
    eva_id, carol_id = _user_id("eva"), _user_id("carol")
    _fay_id, fay = _person(app, "fay", permissions={"eval.run": True})
    with SessionLocal() as db:
        for sid, kind, owner, user_id, name in (
                (R_EVA, "eval_run", "run-eva", eva_id, "eva"),
                (R_CAROL, "eval_run", "run-carol", carol_id, "carol"),
                (R_ROOT, "eval_run", "run-root", None, "local-admin"),
                (R_TRAFFIC, "canary", "cn-1", carol_id, "carol"),
                (R_ROLLOUT, "optimize", "rec-1", carol_id, "carol")):
            assert replay_sessions.record(
                db, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=world.agent, job_id=owner,
                owner_kind=kind, owner_id=owner, created_by=user_id, created_by_name=name,
                session_ids=[sid]) == 1
        db.commit()
    rows = [{"trace_id": trace, "service": SERVICE, "agent": "legacy-agent",
             "session_id": sid, "status": "ok"} for trace, sid in TRACES.items()]
    listed_traces, listed_sessions, one_trace = obs.list_traces, obs.list_sessions, obs.get_trace
    monkeypatch.setattr(obs, "list_traces", lambda *a, **k: {
        "traces": listed_traces(*a, **k)["traces"] + [dict(r) for r in rows]})
    monkeypatch.setattr(obs, "list_sessions", lambda *a, **k: {
        "sessions": listed_sessions(*a, **k)["sessions"] + [dict(r) for r in rows]})

    def trace_of(trace_id, *args, **kwargs):
        if trace_id not in TRACES:
            return one_trace(trace_id, *args, **kwargs)
        sid = TRACES[trace_id]
        world.read.append(("trace", sid))
        return {"meta": {"trace_id": trace_id, "service": SERVICE, "session_id": sid,
                         "session_ids": [sid]},
                "spans": [{"span_id": "s1", "name": "replay", "duration_ms": 12,
                           "attributes": {"session.id": sid, "gen_ai.prompt": ASKED}}],
                "tree": []}

    monkeypatch.setattr(obs, "get_trace", trace_of)
    world.fay, world.eva_id, world.carol_id = fay, eva_id, carol_id
    return world


def _observability(session_id: str) -> dict[str, tuple]:
    routes = _content_routes(session_id, TRACE_OF[session_id], "unused")
    return {name: call for name, call in routes.items() if name.startswith("observability")}


def _reads(client, session_id: str) -> None:
    for name, call in _observability(session_id).items():
        response = _ask(client, call)
        assert response.status_code == 200, (name, session_id, response.text)
        assert _says(response), (name, session_id, response.text)


def _reads_none(world, client, session_id: str, *, scores: bool) -> None:
    """`client` holds the page permission and still gets none of `session_id`: the route's
    own not-found, never a word — and no session-keyed reader was handed the id."""
    before = len(world.read)
    for name, call in _observability(session_id).items():
        response = _ask(client, call)
        assert not _says(response), (name, session_id, response.text)
        if name == "observability: score now" and not scores:
            assert _refused_by_permission(response), (name, response.text)
        elif name == "observability: previews":
            assert response.status_code == 200, response.text
            assert response.json()["previews"] == [obs.transcript_preview(
                session_id, {"available": False, "reason": "not_found"})]
        else:
            assert response.status_code == 404, (name, session_id, response.text)
            assert response.json()["code"] == NOT_FOUND[name], (name, response.text)
    # the one trace is read on the server before it can be refused (an id does not name
    # its session); nothing else was read
    assert world.read[before:] == [("trace", session_id)], world.read[before:]
    rail = client.get(f"/api/traces/{session_id}")
    assert rail.status_code == 404 and rail.json()["code"] == "chat.session_not_found"


# ── the matrix ───────────────────────────────────────────────────────────────────────


def test_the_initiator_reads_their_replay_everywhere(replays, mode):
    w = replays
    _reads(w.eva, R_EVA)
    listed = _lists(w.eva)
    for kind in ("sessions", "traces"):
        assert R_EVA in listed[kind] and not listed[kind] & set(OTHERS), listed
    # the unclaimed session is nobody's, on an agent eva did not make: not hers
    assert EXTERNAL not in listed["sessions"] | listed["traces"]


@pytest.mark.parametrize("session_id", OTHERS)
def test_the_initiator_of_one_replay_reads_no_other_persons(replays, mode, session_id):
    """eva evaluates and started a replay of her own: an administrator's run, a replay with
    no recorded initiator, canary traffic and an optimiser's rollouts are not hers."""
    _reads_none(replays, replays.eva, session_id, scores=True)


def test_another_member_who_evaluates_reads_none_of_a_members_replay(replays, mode):
    w = replays
    _reads_none(w, w.fay, R_EVA, scores=True)
    listed = _lists(w.fay)
    assert not listed["sessions"] & {R_EVA, *OTHERS} and not listed["traces"] & {R_EVA, *OTHERS}


def test_a_builder_reads_none_of_it(replays, mode):
    w = replays
    for session_id in (R_EVA, R_CAROL):
        _reads_none(w, w.dev, session_id, scores=False)
    assert not _lists(w.dev)["sessions"] & {R_EVA, *OTHERS}


def test_a_business_user_is_refused_by_the_routes(replays, mode):
    for name, call in _observability(R_EVA).items():
        response = _ask(replays.bob, call)
        assert _refused_by_permission(response), (name, response.text)
        assert not _says(response)


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_an_administrator_reads_every_replay(replays, mode, who):
    client = getattr(replays, who)
    for session_id in (R_EVA, *OTHERS):
        _reads(client, session_id)
    listed = _lists(client)
    assert {R_EVA, *OTHERS} <= listed["sessions"] and {R_EVA, *OTHERS} <= listed["traces"]


def test_a_replay_without_a_recorded_initiator_is_an_administrators(replays, mode):
    """The built-in administrator's replay, or one without a recorded initiator: not
    "nobody's, so everybody's" — the mistake a NULL creator invites."""
    w = replays
    with SessionLocal() as db:
        assert db.get(ReplaySession, R_ROOT).created_by is None
        for user_id in (w.eva_id, w.carol_id, None):
            assert R_ROOT in replay_sessions.others(db, DEFAULT_WORKSPACE_ID, user_id)
            assert R_ROOT not in replay_sessions.own(db, DEFAULT_WORKSPACE_ID, user_id)
        hidden = session_visibility.others_session_ids(
            db, DEFAULT_WORKSPACE_ID, user_id=w.eva_id, human_actor="eva", is_admin=False)
        assert {R_ROOT, R_CAROL, R_TRAFFIC, R_ROLLOUT} <= hidden and R_EVA not in hidden
        assert session_visibility.others_session_ids(
            db, DEFAULT_WORKSPACE_ID, user_id=w.carol_id, human_actor="carol",
            is_admin=True) == frozenset()


# ── by id, through the doors that are not a read ─────────────────────────────────────


def _principal(username: str, role: str = "member") -> Principal:
    identity = type("I", (), {"username": username, "role": role,
                              "user_id": _user_id(username)})()
    return Principal.from_identity(identity)


def test_nobody_opens_a_conversation_under_another_persons_replay(replays, mode):
    """A run lists its session ids. A member who sends a turn under one would get a ledger
    row for it — and the replay's spans would then read as their conversation."""
    w = replays
    with SessionLocal() as db:
        agent = db.get(Agent, w.agent)
        db.expunge(agent)
    for who in ("fay", "dev", "ada"):
        with pytest.raises(NotFoundError) as refused:
            invoke_service.own_session(agent, R_EVA, _principal(who))
        assert refused.value.code == "chat.session_not_found"
    # the initiator and an administrator are not refused; an id nothing claims stays open
    assert invoke_service.own_session(agent, R_EVA, _principal("eva")) is None
    assert invoke_service.own_session(agent, R_EVA, _principal("carol", "admin")) is None
    assert invoke_service.own_session(agent, "sess-brand-new" + PAD, _principal("fay")) is None
    # … on the Chat entrance: the same 404 as an unknown id, and no row is written
    response = w.ada.post(f"/api/chat/{w.agent}", json={"prompt": "hi", "session_id": R_EVA})
    assert response.status_code == 404 and response.json()["code"] == "chat.session_not_found"
    with SessionLocal() as db:
        assert db.query(ChatSession).filter(ChatSession.session_id == R_EVA).count() == 0


def test_a_ledger_row_under_a_replays_id_does_not_make_it_the_members(replays, mode):
    """Belt: should such a row exist anyway, the replay stays its
    initiator's — the replay row wins over the conversation row."""
    w = replays
    _add(ChatSession(agent_id=w.agent, session_id=R_EVA, actor_id="fay",
                     created_by=_user_id("fay"), created_by_name="fay", turns=1))
    _reads_none(w, w.fay, R_EVA, scores=True)
    with SessionLocal() as db:
        reader = {"user_id": _user_id("fay"), "human_actor": "fay", "admin": False}
        assert session_visibility.evaluable_session_ids(
            db, DEFAULT_WORKSPACE_ID, reader, [R_EVA]) == []
        assert R_EVA not in session_visibility.evaluable_universe(
            db, DEFAULT_WORKSPACE_ID, reader)


def test_a_replays_memory_partition_is_an_administrators_to_read(replays, mode):
    """The partition is the session's own (`<agent>__replay-<job>-<session>`) and is deleted
    with its job; while it exists no member reads it — not even the initiator — and the
    events of the session are refused by its id as well."""
    w = replays
    actor = replay_partition.replay_actor(w.agent, "run-eva", R_EVA)
    url = f"/api/memory/events?actor_id={actor}&session_id={R_EVA}"
    for client in (w.ada, w.dev):  # hold a memory-page permission
        response = client.get(url)
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "memory.actor_not_found" and not _says(response)
    # a member's OWN partition does not open another person's replay session either
    mine = w.ada.get(f"/api/memory/events?actor_id={w.ada_actor}&session_id={R_EVA}")
    assert mine.status_code == 404 and mine.json()["code"] == "memory.actor_not_found"
    for client in (w.carol, w.admin):
        assert client.get(url).status_code == 200
    assert mb.is_replay_actor(actor)


def test_a_replay_is_not_anybody_elses_to_turn_into_a_dataset(replays, mode, monkeypatch):
    w = replays
    read: list[str] = []

    def detail(session_id, *_a):
        read.append(session_id)
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"},
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(pipeline_routers, "_read_session_detail", detail)
    theirs = _from_sessions(w.fay, "from-evas-replay", R_EVA, R_CAROL)
    assert theirs.status_code == 422, theirs.text
    assert theirs.json()["detail"]["skipped"] == [
        {"session_id": R_EVA, "reason": "not_found"},
        {"session_id": R_CAROL, "reason": "not_found"}]
    assert read == [] and not _says(theirs)
    own = _from_sessions(w.eva, "from-my-replay", R_EVA, R_CAROL)
    assert own.status_code == 201 and own.json()["added"] == 1, own.text
    assert own.json()["skipped"] == [{"session_id": R_CAROL, "reason": "not_found"}]
    assert ASKED in _dataset_items(own.json()["dataset"]["id"])
    everything = _from_sessions(w.carol, "from-all-replays", R_EVA, R_CAROL, R_ROOT)
    assert everything.status_code == 201 and everything.json()["added"] == 3


def test_the_session_pickers_offer_only_the_callers_own_replays(replays, mode):
    w = replays
    with SessionLocal() as db:
        eva = {"user_id": w.eva_id, "human_actor": "eva", "admin": False}
        universe = session_visibility.evaluable_universe(db, DEFAULT_WORKSPACE_ID, eva)
        assert R_EVA in universe and not universe & set(OTHERS)
        asked = [R_EVA, *OTHERS, SID, EXTERNAL]
        assert session_visibility.evaluable_session_ids(
            db, DEFAULT_WORKSPACE_ID, eva, asked) == [R_EVA]
        assert session_visibility.evaluable_session_ids(
            db, DEFAULT_WORKSPACE_ID, session_visibility.ADMIN_READER, asked) == asked


# ── the ledger behind the rule ───────────────────────────────────────────────────────


def test_a_recorded_session_is_never_reassigned(replays):
    w = replays
    with SessionLocal() as db:
        again = replay_sessions.record(
            db, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=w.agent, job_id="run-fay",
            owner_kind="eval_run", owner_id="run-fay", created_by=_user_id("fay"),
            created_by_name="fay", session_ids=[R_EVA, R_CAROL, "replay-fay-new" + PAD])
        db.commit()
        assert again == 1  # only the new one
        assert db.get(ReplaySession, R_EVA).created_by == w.eva_id
        assert db.get(ReplaySession, R_CAROL).created_by == w.carol_id
        assert replay_sessions.others_owners(db, DEFAULT_WORKSPACE_ID, w.eva_id) == frozenset({
            ("eval_run", "run-carol"), ("eval_run", "run-root"), ("canary", "cn-1"),
            ("optimize", "rec-1"), ("eval_run", "run-fay")})
        # another workspace's ledger is another matter
        assert replay_sessions.others(db, "ws-elsewhere", w.eva_id) == set()
        assert replay_sessions.row_of(db, "ws-elsewhere", R_EVA) is None


@pytest.mark.parametrize("job_type, spec, expected", [
    ("batch_eval", {"replay": True, "sessions": [
        {"session_id": "a", "replay": True}, {"session_id": "b", "replay": False},
        {"session_id": "c"}, {"session_id": "a"}]}, ["a", "c"]),
    ("batch_eval", {"replay": False, "sessions": [{"session_id": "a"}]}, []),
    ("insights", {"sessions": [{"session_id": "a"}]}, ["a"]),
    ("optimize", {"rollout_sessions": ["r1", "r2", "r1"]}, ["r1", "r2"]),
])
def test_the_sessions_a_job_will_send_turns_in(job_type, spec, expected):
    assert replay_sessions.planned_sessions(job_type, spec) == expected


def test_an_optimise_job_that_would_make_its_session_ids_up_is_not_planned():
    with pytest.raises(replay_sessions.UnplannedReplay):
        replay_sessions.planned_sessions("optimize", {"dataset_prompts": [{"prompt": "x"}]})


def test_a_backfill_that_fails_at_startup_is_logged_and_does_not_stop_the_start(
        monkeypatch, caplog):
    """The start goes on; the line says what the replays are read as until a start
    records them."""
    import app.main as main

    def boom(_db):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(replay_sessions, "backfill", boom)
    with caplog.at_level("ERROR", logger="launchpad"):
        main._backfill_replay_sessions()
    assert [r.getMessage() for r in caplog.records] == [
        "replays without a recorded initiator could not be recorded — until a start "
        "succeeds they are read under the rules for a session that is not a replay"]


def test_the_backfill_records_runs_and_canary_traffic_without_an_initiator_once(world, caplog):
    """What the console does at startup for the replays without a recorded initiator:
    a run's scenarios for the run's creator; a canary's traffic sessions — its assignments
    that are no conversation — for the canary's creator; nothing twice, and one line that
    says how many."""
    from app.evaluation.models import EvalRun
    from app.optimization.models import ExperimentAssignment, RuntimeCanary

    ada_id = world.ada_id
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="legacy-agent", status="completed",
                          evaluators=[], session_ids=["old-replay-1", "old-replay-2"],
                          scenario_map={"old-replay-1": {"scenario_id": "s1"},
                                        "old-replay-2": {"scenario_id": "s2"}},
                          created_by=ada_id, created_by_name="ada"))
    _add(EvalRun(agent_id=world.agent, agent_name="legacy-agent", status="completed",
                 evaluators=[], session_ids=["scored-only"]))  # a passive run replays nothing
    canary_id = _add(RuntimeCanary(
        name="CANARY-old", champion_agent_id=world.agent, champion_agent_name="legacy-agent",
        challenger_agent_id=world.agent, challenger_agent_name="legacy-agent",
        status="running", stage="traffic", artifacts={}, created_by=ada_id,
        created_by_name="ada"))
    for sid in ("old-traffic-1", SID):  # SID is ada's live conversation, routed by the canary
        _add(ExperimentAssignment(owner_kind="canary", owner_id=canary_id, session_id=sid,
                                  arm="C"))
    with SessionLocal() as db, caplog.at_level("INFO", logger=replay_sessions.logger.name):
        assert replay_sessions.backfill(db) == {"eval_run": 2, "canary": 1}
        assert replay_sessions.backfill(db) == {"eval_run": 0, "canary": 0}
        assert [r.getMessage() for r in caplog.records] == [
            "replay sessions: recorded the initiator of 2 evaluation and 1 canary session(s) "
            "that had none"]
        rows = {r.session_id: r for r in db.query(ReplaySession)}
        assert set(rows) == {"old-replay-1", "old-replay-2", "old-traffic-1"}
        assert {r.created_by for r in rows.values()} == {ada_id}
        assert (rows["old-replay-1"].owner_kind, rows["old-replay-1"].owner_id) == (
            "eval_run", run_id)
        assert (rows["old-traffic-1"].owner_kind, rows["old-traffic-1"].owner_id) == (
            "canary", canary_id)
        # bea is no initiator of any of it
        hidden: Any = session_visibility.others_session_ids(
            db, DEFAULT_WORKSPACE_ID, user_id=world.bea_id, human_actor="bea", is_admin=False)
        assert {"old-replay-1", "old-replay-2", "old-traffic-1"} <= hidden
        assert "scored-only" not in hidden


def test_the_sessions_of_the_tested_agents_peers_are_the_initiators_too():
    """The agent's own code derives the session it calls an A2A peer in; the hub derives
    the same one, so what the agent asked the peer during a replay is recorded with it."""
    import hashlib
    from pathlib import Path

    import app.templates as templates

    spec = {"tools": [
        {"type": "a2a", "name": "p1", "config": {"runtime_arn": "arn:rt-peer-1"}},
        {"type": "a2a", "name": "p1-again", "config": {"runtime_arn": "arn:rt-peer-1"}},
        {"type": "a2a", "name": "p2", "config": {"runtime_arn": "arn:rt-peer-2"}},
        {"type": "a2a", "name": "by-id", "config": {"agent_id": "agt-9"}},
        {"type": "gateway", "name": "coa", "config": {}}]}
    derived = replay_sessions.peer_session_ids(spec, ["sess-a", "sess-b"])
    assert derived == [hashlib.sha256(f"{sid}|{arn}".encode()).hexdigest()
                       for sid in ("sess-a", "sess-b")
                       for arn in ("arn:rt-peer-1", "arn:rt-peer-2")]
    assert replay_sessions.peer_session_ids({"tools": []}, ["sess-a"]) == []
    assert replay_sessions.peer_session_ids(None, ["sess-a"]) == []
    # the rule the generated code uses, word for word
    source = (Path(templates.__file__).parent / "a2a_tools.py.tmpl").read_text(encoding="utf-8")
    assert 'seed = f"{_a2a_consumer_session()}|{runtime_arn}".encode()' in source
    assert "return hashlib.sha256(seed).hexdigest()" in source


def test_the_telemetry_rules_know_a_replay_by_its_initiator_on_their_own(replays):
    """The second layer under the routes: `TelemetryAccess` decides a replayed session by
    who started it even when it is handed no denylist — own readable, anybody else's and
    one without an initiator not; an administrator all."""
    from app.services.observability_access import TelemetryAccess
    from app.services.visibility import Viewer
    from app.services.workspace import context_for_workspace

    w = replays
    ws = context_for_workspace(DEFAULT_WORKSPACE_ID)
    with SessionLocal() as db:
        eva = TelemetryAccess(db, ws, Viewer(user_id=w.eva_id, filters=False), admin=False)
        assert eva.replayed_sessions == {R_EVA: True, R_CAROL: False, R_ROOT: False,
                                         R_TRAFFIC: False, R_ROLLOUT: False}
        assert eva.known_session(R_EVA) and not eva.known_session(R_CAROL)
        for sid in OTHERS:
            assert eva.row({"session_id": sid, "service": SERVICE}) is False
            assert eva.trace({"meta": {"service": SERVICE, "session_ids": [sid]}}) is False
            with pytest.raises(NotFoundError):
                eva.require_remote_session(sid, 24)
        assert eva.row({"session_id": R_EVA, "service": SERVICE}) is True
        boss = TelemetryAccess(db, ws, Viewer(user_id=w.carol_id, filters=False), admin=True)
        assert set(boss.replayed_sessions.values()) == {True}

