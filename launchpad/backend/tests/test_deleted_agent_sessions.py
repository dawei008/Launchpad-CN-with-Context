"""Deleting an agent does not open its conversations to everybody.

With the principal carrier on, a conversation's turns run in a derived runtime session
(`lpp-…`, `principal_mint.runtime_session_id`) and the spans carry THAT id. The ledger row
that says which conversation a derived id belongs to is in `policy_runtime_sessions`. Were
it deleted with the agent, the one conversation predicate
(`session_visibility.others_session_ids`) could not name those ids while the agent's
(soft-deleted) row goes on vouching for the telemetry: every member holding the
observability permission would see the deleted agent's sessions in 运行监控 → 会话 —
session id, agent name, token counts, and by id the tool names of each trace.

The rule:

* the records stay: a deleted agent's sessions are read by exactly the people who read them
  before — the opener and an administrator;
* a derived runtime session the ledger does not give the caller is somebody else's: such an
  id only exists because the hub ran a person's turn, so "no record" is never "nobody's".
  This is what a ledger without the records gets.
"""

from types import SimpleNamespace
from typing import Any

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
import app.routers.agents as agents_router
import app.routers.observability as obs_router
from app.core.db import SessionLocal
from app.evaluation import privacy
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.models.policy import PolicyRuntimeSession
from app.services import observability as obs
from app.services import session_visibility
from tests import accounts
from tests import test_visibility as tv
from tests.test_agent_visibility import _agent
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin = tv.app, tv.admin

ADA_SID = "sess-ada-conv-0001"
ADA_RUNTIME = "lpp-" + "a" * 60       # what ada's turns ran in: the id her spans carry
BEA_SID = "sess-bea-conv-0001"
BEA_RUNTIME = "lpp-" + "b" * 60
EXTERNAL = "sess-external-0001"       # no ledger row: an external caller of the runtime
ADA_TRACE, BEA_TRACE = "a" * 32, "b" * 32
SERVICE = "ada_agent.DEFAULT"
TOOL = "kb_search___lookup"           # a tool name: what a trace shows of a conversation


def _record(agent: str, session_id: str, principal: str, runtime: str) -> None:
    db = SessionLocal()
    try:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=session_id, principal=principal,
                                    runtime_session_id=runtime))
        db.commit()
    finally:
        db.close()


@pytest.fixture
def world(monkeypatch, app, admin):
    """ada (a builder) made an agent; she and bea talked to it under the principal carrier,
    so the telemetry knows their conversations by the derived runtime sessions only."""
    ada_id, ada = _person(app, "ada", permissions=accounts.BUILDER)
    bea_id, bea = _person(app, "bea", permissions=accounts.BUILDER)
    _dev_id, dev = _person(app, "dev", permissions={"agents.deploy": True})
    _eva_id, eva = _person(app, "eva", permissions={"eval.run": True})
    _carol_id, carol = _person(app, "carol", role="admin")
    agent = _agent("ada-agent", ada_id)

    for sid, runtime, actor, user_id in ((ADA_SID, ADA_RUNTIME, "ada", ada_id),
                                         (BEA_SID, BEA_RUNTIME, "bea", bea_id)):
        _add(ChatSession(agent_id=agent, session_id=sid, actor_id=actor, created_by=user_id,
                         created_by_name=actor, turns=1))
        _add(ChatMessage(agent_id=agent, session_id=sid, role="user", text="hello"))
        _record(agent, sid, f"user:{user_id}", runtime)

    spans = [  # what the telemetry store holds: one row per runtime session
        {"session_id": ADA_RUNTIME, "service": SERVICE, "traces": "1", "trace_id": ADA_TRACE},
        {"session_id": BEA_RUNTIME, "service": SERVICE, "traces": "1", "trace_id": BEA_TRACE},
        {"session_id": EXTERNAL, "service": SERVICE, "traces": "1", "trace_id": "e" * 32},
    ]
    by_trace = {ADA_TRACE: ADA_RUNTIME, BEA_TRACE: BEA_RUNTIME}

    def insights(queries, *args, **kwargs):
        out = {}
        for key in queries:
            if key == "sessions":  # the session list's aggregate, as Logs Insights answers
                out[key] = [{"session_id": r["session_id"], "service": SERVICE,
                             "service_count": "1", "traces": "1", "runtime_spans": "1"}
                            for r in spans]
            else:  # a provenance question: every record is this agent's
                out[key] = [{"service": SERVICE, "record_count": "1", "attributed_count": "1",
                             "service_count": "1"}]
        return out

    def trace_of(trace_id, *args, **kwargs):
        sid = by_trace[trace_id]
        return {"meta": {"trace_id": trace_id, "service": SERVICE, "session_id": sid,
                         "session_ids": [sid]},
                "spans": [{"span_id": "s1", "name": f"execute_tool {TOOL}",
                           "attributes": {"session.id": sid, "gen_ai.tool.name": TOOL}}],
                "tree": []}

    def session_of(session_id, *args, **kwargs):
        return {"session_id": session_id, "summary": {"agent": "ada-agent"}, "traces": [],
                "tools": [TOOL],
                "transcript": {"available": True, "session_id": session_id, "turns": [
                    {"role": "user", "text": f"hello ({session_id})"},
                    {"role": "assistant", "text": "hi"}]}}

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    monkeypatch.setattr(obs, "_CACHE", {})  # the real session list, never another test's
    monkeypatch.setattr(obs, "list_traces", lambda *a, **k: {"traces": [
        {**r, "agent": "ada-agent", "status": "ok"} for r in spans]})
    monkeypatch.setattr(obs, "get_trace", trace_of)
    monkeypatch.setattr(obs, "get_session", session_of)
    monkeypatch.setattr(pipeline_routers, "_read_session_detail",
                        lambda session_id, *_a: session_of(session_id))
    # the delete itself: the real route and the real ledger half; AWS answers "all removed"
    monkeypatch.setattr(agents_router, "_delete_agent_resources",
                        lambda *a, **k: True)
    return SimpleNamespace(agent=agent, ada_id=ada_id, bea_id=bea_id, admin=admin, ada=ada,
                           bea=bea, dev=dev, eva=eva, carol=carol)


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


def _listed(client) -> dict[str, set[str]]:
    out = {}
    for path, key in (("sessions?force=true", "sessions"), ("traces", "traces")):
        response = client.get(f"/api/observability/{path}")
        assert response.status_code == 200, response.text
        out[key] = {row["session_id"] for row in response.json()[key]}
    return out


def _by_id(client, runtime: str, trace: str) -> dict[str, Any]:
    """Every by-id read of the observability page for one runtime session."""
    return {
        "session": client.get(f"/api/observability/sessions/{runtime}"),
        "transcript": client.get(f"/api/observability/sessions/{runtime}/transcript"),
        "trace": client.get(f"/api/observability/traces/{trace}"),
    }


def _refused(client, runtime: str, trace: str) -> None:
    for name, response in _by_id(client, runtime, trace).items():
        assert response.status_code == 404, (name, response.status_code, response.text)
        assert TOOL not in response.text and runtime not in response.text, (name, response.text)
    previews = client.post("/api/observability/session-previews",
                           json={"sessions": [{"session_id": runtime}]})
    assert previews.status_code == 200, previews.text
    assert previews.json()["previews"] == [
        obs.transcript_preview(runtime, {"available": False, "reason": "not_found"})]


def _delete_agent(world) -> None:
    response = world.ada.delete(f"/api/agents/{world.agent}")
    assert response.status_code == 200, response.text
    db = SessionLocal()
    try:
        assert db.get(Agent, world.agent).status == "deleted"
    finally:
        db.close()


def _lose_the_records() -> None:
    """A ledger whose session records are gone, as after a delete that removed them."""
    db = SessionLocal()
    try:
        db.query(PolicyRuntimeSession).delete()
        db.commit()
    finally:
        db.close()


# ── while the agent lives: the baseline the delete must not change ───────────────────


def test_while_the_agent_lives_a_member_lists_their_own_conversation_only(world, mode):
    # the derived session is shown under the conversation it belongs to
    assert _listed(world.ada) == {"sessions": {ADA_SID, EXTERNAL},
                                  "traces": {ADA_RUNTIME, EXTERNAL}}
    if mode == "isolated":  # ada's agent is then nobody else's to see at all
        for client in (world.bea, world.dev, world.eva):
            assert _listed(client) == {"sessions": set(), "traces": set()}
        return
    # the external caller's session is nobody's: the agent's creator's (ada's), no other
    # member's (`tests/test_unowned_calls.py`)
    assert _listed(world.bea) == {"sessions": {BEA_SID}, "traces": {BEA_RUNTIME}}
    for client in (world.dev, world.eva):
        assert _listed(client) == {"sessions": set(), "traces": set()}


# ── the case: the agent is deleted ───────────────────────────────────────────────────


def test_a_deleted_agents_sessions_are_not_listed_for_other_members(world, mode):
    _delete_agent(world)
    for name in ("dev", "eva", "bea"):
        listed = _listed(getattr(world, name))
        for kind, ids in listed.items():
            assert not ids & {ADA_SID, ADA_RUNTIME}, (name, kind, ids)
        if name != "bea":
            assert not listed["sessions"] & {BEA_SID, BEA_RUNTIME}, (name, listed)


def test_a_deleted_agents_sessions_answer_not_found_by_id_to_other_members(world, mode):
    _delete_agent(world)
    for client in (world.dev, world.eva, world.bea):
        _refused(client, ADA_RUNTIME, ADA_TRACE)
    for client in (world.dev, world.eva, world.ada):
        _refused(client, BEA_RUNTIME, BEA_TRACE)


def test_the_delete_changes_nothing_for_the_opener_and_an_administrator(world, mode):
    before = {name: _listed(getattr(world, name)) for name in ("ada", "bea", "carol", "admin")}
    _delete_agent(world)
    after = {name: _listed(getattr(world, name)) for name in ("ada", "bea", "carol", "admin")}
    # … about the conversations: the session nobody opened was ada's to read as the
    # agent's creator, and a deleted agent's are an administrator's
    assert before["ada"] == {"sessions": {ADA_SID, EXTERNAL}, "traces": {ADA_RUNTIME, EXTERNAL}}
    assert after == {**before, "ada": {"sessions": {ADA_SID}, "traces": {ADA_RUNTIME}}}
    assert after["carol"]["sessions"] == {ADA_SID, BEA_SID, EXTERNAL}
    # the opener still opens her conversation, by the id the list shows and by its trace
    own = world.ada.get(f"/api/observability/sessions/{ADA_SID}")
    assert own.status_code == 200 and TOOL in own.text, own.text
    assert world.ada.get(f"/api/observability/traces/{ADA_TRACE}").status_code == 200
    for client in (world.carol, world.admin):
        for name, response in _by_id(client, BEA_RUNTIME, BEA_TRACE).items():
            assert response.status_code == 200, (name, response.text)


def test_a_member_cannot_turn_a_deleted_agents_session_into_a_dataset(world, mode):
    _delete_agent(world)
    response = world.eva.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": [ADA_RUNTIME, BEA_RUNTIME], "name": "from-a-deleted-agent"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["skipped"] == [
        {"session_id": ADA_RUNTIME, "reason": "not_found"},
        {"session_id": BEA_RUNTIME, "reason": "not_found"}]


# ── a ledger without the records ─────────────────────────────────────────────────────


def test_a_runtime_session_nobody_recorded_is_an_administrators(world, mode):
    """No record says whose it is, so it is nobody's a member can claim — not the other
    members', and not even its opener's: the rule never guesses."""
    _delete_agent(world)
    _lose_the_records()
    for name in ("ada", "bea", "dev", "eva"):
        listed = _listed(getattr(world, name))
        for kind, ids in listed.items():
            assert not ids & {ADA_RUNTIME, BEA_RUNTIME}, (name, kind, ids)
        _refused(getattr(world, name), ADA_RUNTIME, ADA_TRACE)
        _refused(getattr(world, name), BEA_RUNTIME, BEA_TRACE)
    for client in (world.carol, world.admin):
        assert _listed(client)["sessions"] == {ADA_RUNTIME, BEA_RUNTIME, EXTERNAL}
        for name, response in _by_id(client, ADA_RUNTIME, ADA_TRACE).items():
            assert response.status_code == 200, (name, response.text)
    gathered = world.eva.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": [ADA_RUNTIME], "name": "from-an-unrecorded-session"})
    assert gathered.status_code == 422, gathered.text


def test_the_one_predicate_carries_the_rule_to_every_reader(world):
    """`others_session_ids` is what the observability pages, the memory page, the dataset
    entrances and the evaluation pages' judge text all ask — the rule lives there."""
    db = SessionLocal()
    try:
        others = session_visibility.others_session_ids(
            db, None, user_id=world.ada_id, human_actor="ada", is_admin=False)
        assert BEA_RUNTIME in others and ADA_RUNTIME not in others
        unrecorded = "lpp-" + "f" * 60
        assert unrecorded in others and bool(others)
        assert session_visibility.mentions({"meta": {"session_ids": [unrecorded]}}, others)
        assert privacy.Reader(others=others).hides(unrecorded)
        assert unrecorded in (others | frozenset({"x"})) and unrecorded in (frozenset() | others)
        assert EXTERNAL not in others and "lpp" not in others
        # an administrator's is the plain empty set: no rule, no query
        everything = session_visibility.others_session_ids(
            db, None, user_id=None, human_actor="", is_admin=True)
        assert everything == frozenset() and unrecorded not in everything
    finally:
        db.close()


def test_the_external_callers_session_is_its_agents_creators_until_the_delete(world, mode):
    """A session no ledger row claims and no person's turn made is the agent's creator's
    and an administrator's — never whoever may see the agent — and an administrator's
    alone once the agent is deleted (`tests/test_unowned_calls.py`)."""
    before = {name: EXTERNAL in _listed(getattr(world, name))["sessions"]
              for name in ("ada", "bea", "dev", "carol")}
    assert before == {"ada": True, "bea": False, "dev": False, "carol": True}
    _delete_agent(world)
    after = {name: EXTERNAL in _listed(getattr(world, name))["sessions"]
             for name in ("ada", "bea", "dev", "carol")}
    assert after == {"ada": False, "bea": False, "dev": False, "carol": True}


assert obs_router  # the routes under test
