"""What feeds the rule of `tests/test_unowned_calls.py`, and the readers outside 运行监控.

Every way a member could see, open or count a call that is not theirs although `CallRule`
holds on every reading of 运行监控: in what FEEDS the rule (the ledger
made to say a call is the caller's, or forgetting a person's call) and in readers
outside 运行监控 that must ask it too. Each is a test here:

1. a call nobody owns is not made one's own by opening a conversation under its id;
2. a conversation's id opened again on another agent does not pass for the caller's own;
3. a first turn that failed leaves its sender a call the ledger gives them;
4. the judge's text about an unowned call of a deleted agent is not its creator's to read;
5. the trace badge names no conversation that is not the caller's;
6. an administrator's pipeline row does not tell a member how many sessions it scanned;
7. the log-stream picker lists no row per runtime session of other people's calls;
8. a from-sessions job does not tell a conversation of somebody else's from a missing id;
9. the dashboard's `truncated` flag does not move with other people's calls;
10. a member named like the open console's operator does not own its conversations.
"""

import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
import app.routers.agents as agents_router
import app.services.chat as chat_service
import app.services.traces as trace_reader
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.evaluation.models import EvalResult, EvalRun
from app.models.ledger import ChatMessage, ChatSession
from app.services import aws_clients, principal_mint, trace_status
from app.services import observability as obs
from app.services import session_visibility as sv
from app.services import users as users_service
from tests import accounts
from tests import test_evaluation_scope as scope
from tests import test_unowned_calls as calls
from tests.test_agent_visibility import _agent
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin, world = calls.app, calls.admin, calls.world
scope_world = scope.world              # eva, ada and the built-in administrator talked to
#                                        `scope-agent`; ada holds eval.run and agents.deploy

EXTERNAL, EXTERNAL_TRACE = calls.EXTERNAL, calls.CALLS["external"][1]
SAID, SERVICE, BEA_SID = calls.SAID, calls.SERVICE, calls.BEA_SID
SECRET = "the external caller's account number is 6222-0000"


def _user_id(username: str) -> str:
    with SessionLocal() as db:
        return users_service.find_by_username(db, username).id


def _rows(session_id: str) -> int:
    with SessionLocal() as db:
        return db.query(ChatSession).filter(ChatSession.session_id == session_id).count()


def _answers(monkeypatch) -> None:
    """The agent answers a Chat turn at once."""
    monkeypatch.setattr(
        chat_service, "invoke_agent_events",
        lambda a, p, session_id=None, actor_id="river", **_kw: iter(
            [{"event": "delta", "data": {"text": "ok"}}]))


def _chat(monkeypatch, client, agent_id: str, session_id: str) -> None:
    """One ordinary turn of the Chat page under a session id the member chose."""
    _answers(monkeypatch)
    response = client.post(f"/api/chat/{agent_id}",
                           json={"prompt": "hi", "session_id": session_id})
    assert response.status_code == 200, response.text
    deadline = time.time() + 10
    while time.time() < deadline:
        with SessionLocal() as db:
            row = db.query(ChatSession).filter(
                ChatSession.agent_id == agent_id, ChatSession.session_id == session_id).first()
            if row is not None and row.active_turn is None:
                return
        time.sleep(0.05)
    raise AssertionError("the turn did not record its session")


# ── 1. a call nobody owns is not made one's own by chatting under its id ─────────────


def _sees(client) -> dict[str, Any]:
    sessions = client.get("/api/observability/sessions?range=7d&force=true").json()["sessions"]
    traces = client.get("/api/observability/traces?range=7d&force=true").json()["traces"]
    return {
        "session listed": EXTERNAL in {row["session_id"] for row in sessions},
        "trace listed": EXTERNAL_TRACE in {row["trace_id"] for row in traces},
        "trace by id": client.get(
            f"/api/observability/traces/{EXTERNAL_TRACE}?range=7d").status_code,
        "session by id": client.get(
            f"/api/observability/sessions/{EXTERNAL}?range=7d").status_code,
        "dashboard traces": client.get(
            "/api/observability/dashboard?range=7d&force=true").json()["tiles"]["traces"]["total"],
    }


NOTHING = {"session listed": False, "trace listed": False, "trace by id": 404,
           "session by id": 404, "dashboard traces": 0}


def _long_ago(monkeypatch) -> None:
    """The external caller's request was made an hour before anybody chatted under its id
    (the world's store stamps every call "now")."""
    inner = obs.run_insights_queries
    then = str(int((time.time() - 3600) * 1e9))

    def insights(queries, *args, **kwargs):
        out = inner(queries, *args, **kwargs)
        for key in ("sessions", "aggregates"):
            for row in out.get(key) or []:
                if EXTERNAL in (row.get("session_id"), ):
                    row.update({name: then for name in ("first_ns", "last_ns", "start_ns",
                                                        "end_ns") if name in row})
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    trace_of = obs.get_trace

    def get_trace(trace_id, *args, **kwargs):
        payload = trace_of(trace_id, *args, **kwargs)
        if trace_id == EXTERNAL_TRACE:
            payload["meta"]["start"] = datetime.fromtimestamp(
                time.time() - 3600, UTC).isoformat()
        return payload

    monkeypatch.setattr(obs, "get_trace", get_trace)
    session_of = obs.get_session

    def get_session(session_id, *args, **kwargs):
        payload = session_of(session_id, *args, **kwargs)
        for row in payload["traces"]:
            row["time"] = datetime.fromtimestamp(time.time() - 3600, UTC).isoformat()
        return payload

    monkeypatch.setattr(obs, "get_session", get_session)


def test_a_bystander_does_not_claim_an_external_call_by_chatting_under_its_id(
        world, monkeypatch):
    """A conversation's ledger row gives its opener the calls made under that id FROM the
    conversation on. What the id recorded before is not theirs because they hold the id."""
    _long_ago(monkeypatch)
    assert _sees(world.dev) == NOTHING
    _chat(monkeypatch, world.dev, world.agent, EXTERNAL)
    after = _sees(world.dev)
    said = world.dev.get(f"/api/observability/traces/{EXTERNAL_TRACE}?range=7d").text
    assert after == NOTHING, after
    assert SAID not in said


def test_a_bystander_does_not_claim_a_deleted_agents_call_through_an_agent_of_their_own(
        world, monkeypatch):
    """The agent is deleted — its unowned calls are an administrator's. dev opens a
    conversation under the external id on an agent of THEIR OWN."""
    _long_ago(monkeypatch)
    assert world.ada.delete(f"/api/agents/{world.agent}").status_code == 200
    assert _sees(world.dev) == NOTHING
    mine = _agent("dev-agent", _user_id("dev"))
    _chat(monkeypatch, world.dev, mine, EXTERNAL)
    after = _sees(world.dev)
    said = world.dev.get(f"/api/observability/traces/{EXTERNAL_TRACE}?range=7d").text
    assert after == NOTHING, after
    assert SAID not in said


def test_a_claim_on_another_agent_does_not_open_the_batch_entrances(world, monkeypatch):
    """The evaluation entrances ask whose a session is ON THE AGENT they evaluate: a
    conversation the caller opened under the id on another agent says nothing about it."""
    mine = _agent("dev-agent", _user_id("dev"))
    _chat(monkeypatch, world.dev, mine, EXTERNAL)
    reader = {"user_id": _user_id("dev"), "human_actor": "dev", "admin": False}
    with SessionLocal() as db:
        assert sv.evaluable_session_ids(
            db, "default", reader, [EXTERNAL], agent_id=world.agent) == []
        assert sv.evaluable_session_ids(db, "default", reader, [EXTERNAL], agent_id=mine) == [
            EXTERNAL]


def test_a_business_user_does_not_read_an_external_calls_spans_on_the_chat_page(
        world, app, monkeypatch):
    """No observability permission at all (the product's default member). The Chat page's
    trace rail reads the spans of "a chat session of this workspace" — which the external
    id is, once somebody chatted under it."""
    _zed_id, zed = _person(app, "zed")
    span = {"name": "chat ada-agent", "traceId": EXTERNAL_TRACE,
            "startTimeUnixNano": str(int((time.time() - 3600) * 1e9)),
            "endTimeUnixNano": str(int((time.time() - 3599) * 1e9)),
            "resource": {"attributes": {"service.name": SERVICE}},
            "attributes": {"session.id": EXTERNAL}}
    monkeypatch.setattr(trace_reader, "run_insights_queries", lambda queries, *a, **k: {
        "spans": [{"@message": json.dumps(span), "@log": "111122223333:aws/spans"}]})
    assert zed.get(f"/api/traces/{EXTERNAL}").status_code == 404
    _chat(monkeypatch, zed, world.agent, EXTERNAL)
    rail = zed.get(f"/api/traces/{EXTERNAL}")
    assert rail.status_code == 404, rail.json()
    assert rail.json()["code"] == "chat.session_not_found"


def test_the_opener_still_reads_what_their_conversation_recorded(world, monkeypatch):
    """The other side: bea's own conversation is listed and opens — its calls came after
    she opened it (the world's store stamps them now; her row is older)."""
    with SessionLocal() as db:
        row = db.query(ChatSession).filter(ChatSession.session_id == BEA_SID).one()
        assert row.created_at is not None
    listed = world.bea.get("/api/observability/sessions?range=7d&force=true").json()
    assert BEA_SID in {r["session_id"] for r in listed["sessions"]}
    assert world.bea.get(f"/api/observability/sessions/{BEA_SID}?range=7d").status_code == 200


# ── 2. somebody else's conversation id, opened again on another agent ────────────────


def test_a_conversation_is_not_opened_under_another_persons_id_on_another_agent(
        scope_world, monkeypatch):
    """`chat_sessions` is per (agent, session id): an id that names eva's conversation on
    one agent is "an id without a row" on another. Whoever holds it does not open a
    conversation of their own under it, on any entrance: it gets the answer another
    person's conversation gets: 404, nothing written, nothing sent."""
    w = scope_world
    _answers(monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(agents_router, "invoke_agent_text",
                        lambda *a, **k: sent.append("sent") or {"text": "ok"})
    for victim in (scope.EVA_2, scope.ROOT_1):
        for response in (
            w.ada.post(f"/api/chat/{w.other_agent}", json={"prompt": "hi", "session_id": victim}),
            w.ada.post(f"/api/agents/{w.other_agent}/invoke",
                       json={"prompt": "hi", "session_id": victim}),
        ):
            assert response.status_code == 404, response.text
            assert response.json()["code"] == "chat.session_not_found"
        with SessionLocal() as db:
            assert db.query(ChatSession).filter(
                ChatSession.agent_id == w.other_agent,
                ChatSession.session_id == victim).count() == 0
    assert sent == []
    # … so eva's conversation stays hers: nobody made it "somebody else's" to her
    with SessionLocal() as db:
        hidden_from_eva = sv.others_session_ids(
            db, "default", user_id=w.eva_id, human_actor="eva", is_admin=False)
    assert scope.EVA_2 not in hidden_from_eva
    # a person's own id on a second agent stays theirs to use
    _chat(monkeypatch, w.ada, w.other_agent, scope.ADA_1)


def _a_namesake_from_before(w) -> str:
    """A ledger in which ada already has a conversation under the built-in
    administrator's id, on another agent."""
    victim = scope.ROOT_1
    _add(ChatMessage(agent_id=w.agent, session_id=victim, role="user", text=scope.SECRET))
    _add(ChatSession(agent_id=w.other_agent, session_id=victim, actor_id="ada",
                     created_by=w.ada_id, created_by_name="ada", turns=1))
    return victim


def test_an_evaluation_does_not_judge_a_conversation_that_has_a_namesake(scope_world):
    w = scope_world
    victim = _a_namesake_from_before(w)
    started = w.ada.post("/api/eval/runs", json={
        "agent_id": w.agent, "evaluators": scope.EVALS, "wait_seconds": 0,
        "session_ids": [victim]})
    assert (started.status_code, started.json().get("code")) == (409, "run.no_own_sessions"), (
        started.status_code, started.json().get("session_scope"),
        scope._handed_to_the_worker(w))


class _Streams:
    """The agent's runtime log group: one stream per runtime session, and a keyword search
    that finds the words in it."""

    def __init__(self, session_id: str) -> None:
        self.name = f"2026/12/04/[runtime-logs-{session_id}]0a1b2c3d"

    def describe_log_streams(self, **_kw: Any) -> dict[str, Any]:
        return {"logStreams": [{"logStreamName": self.name, "firstEventTimestamp": 1,
                                "lastEventTimestamp": 2_000_000_000_000}]}

    def filter_log_events(self, **_kw: Any) -> dict[str, Any]:
        return {"events": [{"logStreamName": self.name, "timestamp": 2_000_000_000_000,
                            "message": f"user: {scope.SECRET}"}]}


def test_the_picker_does_not_quote_a_conversation_that_has_a_namesake(
        scope_world, monkeypatch):
    w = scope_world
    victim = _a_namesake_from_before(w)
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: _Streams(victim))
    monkeypatch.setattr(pipeline_routers, "resolve_telemetry",
                        lambda agent, ws, logs=None: ("svc", "/aws/runtimes/rt-1-DEFAULT"))
    found = w.ada.get(f"/api/eval/agents/{w.agent}/log-streams?q=account&hours=336")
    assert found.status_code == 200, found.text
    assert scope.SECRET not in found.text, found.json()["streams"]


def test_a_plan_is_not_seeded_with_a_conversation_that_has_a_namesake(
        scope_world, monkeypatch):
    from app.evaluation.plan import generation

    w = scope_world
    victim = _a_namesake_from_before(w)
    monkeypatch.setattr(generation, "start_async", lambda source_id: None)
    asked = w.ada.post("/api/eval/plan-sources", json={
        "agent_id": w.agent, "should_do": "answer", "session_ids": [victim]})
    assert (asked.status_code, asked.json().get("code")) == (
        404, "eval_plan.seed_session_not_found"), asked.text


# ── 3. a first turn that failed is still its sender's ────────────────────────────────


def _failing(monkeypatch, derived: list[str] | None = None) -> None:
    def failing(agent, prompt, session_id=None, *, principal=None, **_kw):
        if derived is not None:  # what the real chain does before it sends
            derived.append(principal_mint.runtime_session_id(agent, principal, session_id))
        raise AppError("agent.runtime_error", "the runtime failed the turn", status_code=502)

    monkeypatch.setattr(agents_router, "invoke_agent_text", failing)


def test_a_failed_first_turn_is_its_senders_not_the_agent_creators(world, monkeypatch):
    """The buffered entrances record the conversation as its sender's before the turn is
    sent and keep the row when the turn fails — it may have reached the
    runtime and left its spans. bea's client chose the id; the store holds what her turn
    left under it."""
    _failing(monkeypatch)
    turn = world.bea.post(f"/api/agents/{world.agent}/invoke",
                          json={"prompt": "my salary is …", "session_id": EXTERNAL})
    assert turn.status_code == 502, turn.text
    assert _rows(EXTERNAL) == 1                       # the conversation stays hers
    sender = world.bea.get(f"/api/observability/sessions/{EXTERNAL}/transcript")
    creator = world.ada.get(f"/api/observability/sessions/{EXTERNAL}/transcript")
    assert (sender.status_code, creator.status_code, SAID in creator.text) == (
        200, 404, False), (sender.status_code, creator.status_code, creator.text[:200])
    # … and a conversation without a turn is not offered on the Chat page
    listed = world.bea.get(f"/api/chat/{world.agent}/sessions").json()["sessions"]
    assert EXTERNAL not in {row["session_id"] for row in listed}


def test_a_failed_first_turn_under_the_carrier_is_listed_for_nobody_else(world, monkeypatch):
    conversation = "bea-first-turn-that-failed-0000000001"
    derived: list[str] = []
    monkeypatch.setattr(principal_mint, "_carrier_on", lambda agent: True)
    _failing(monkeypatch, derived)
    turn = world.bea.post(f"/api/agents/{world.agent}/invoke",
                          json={"prompt": "my salary is …", "session_id": conversation})
    assert turn.status_code == 502, turn.text
    assert derived[0].startswith("lpp-")
    now_ns = str(int(time.time() * 1e9))
    inner = obs.run_insights_queries

    def insights(queries, *args, **kwargs):
        """… and the store holds the spans the failed turn left under the derived id."""
        out = inner(queries, *args, **kwargs)
        if "sessions" in out:
            out["sessions"].append({
                "session_id": derived[0], "service": SERVICE, "service_count": "1",
                "traces": "1", "runtime_spans": "1", "first_ns": now_ns, "last_ns": now_ns})
        if "aggregates" in out:
            out["aggregates"].append({
                "traceId": "9" * 32, "service": SERVICE, "service_count": "1",
                "span_count": "2", "start_ns": now_ns, "end_ns": now_ns,
                "session_id": derived[0]})
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)

    def listed(client) -> dict[str, bool]:
        sessions = client.get("/api/observability/sessions?range=7d&force=true").json()
        traces = client.get("/api/observability/traces?range=7d&force=true").json()
        return {"session": conversation in {row["session_id"] for row in sessions["sessions"]},
                "trace": "9" * 32 in {row["trace_id"] for row in traces["traces"]}}

    for who in ("dev", "ada"):
        assert listed(getattr(world, who)) == {"session": False, "trace": False}, who
        assert getattr(world, who).get(
            f"/api/observability/sessions/{conversation}?range=7d").status_code == 404
    assert listed(world.bea) == {"session": True, "trace": True}
    assert listed(world.carol) == {"session": True, "trace": True}
    # … and nobody else opens a conversation under her id to be given her derived session
    _answers(monkeypatch)
    taken = world.dev.post(f"/api/chat/{world.agent}",
                           json={"prompt": "hi", "session_id": conversation})
    assert taken.status_code == 404, taken.text


def test_a_derived_session_whose_conversation_has_no_row_is_listed_for_no_member(
        world, monkeypatch):
    """A ledger in which the derived session's record stays and the
    conversation's row is gone. The record names the conversation id — that does not make
    the id "known" for EVERY member, with the folded row listed for whoever sees the agent."""
    from app.models.policy import PolicyRuntimeSession

    conversation, runtime = "a-conversation-whose-row-is-gone-0001", "lpp-" + "9" * 60
    with SessionLocal() as db:
        db.add(PolicyRuntimeSession(agent_id=world.agent, session_id=conversation,
                                    principal="user:gone", runtime_session_id=runtime))
        db.commit()
    now_ns = str(int(time.time() * 1e9))
    inner = obs.run_insights_queries

    def insights(queries, *args, **kwargs):
        out = inner(queries, *args, **kwargs)
        if "sessions" in out:
            out["sessions"].append({
                "session_id": runtime, "service": SERVICE, "service_count": "1",
                "traces": "1", "runtime_spans": "1", "first_ns": now_ns, "last_ns": now_ns})
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    for who in ("ada", "bea", "dev"):
        listed = getattr(world, who).get(
            "/api/observability/sessions?range=7d&force=true").json()["sessions"]
        assert conversation not in {row["session_id"] for row in listed}, who
    listed = world.carol.get("/api/observability/sessions?range=7d&force=true").json()
    assert conversation in {row["session_id"] for row in listed["sessions"]}


# ── 4. the judge's text about an unowned call of a deleted agent ─────────────────────


def _run_over_external(world) -> str:
    """An evaluation the built-in administrator ran over the unowned call (an
    administrator's window run covers every session of the agent)."""
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="ada-agent", status="completed",
                          mode="evaluators", evaluators=["Builtin.Helpfulness"],
                          session_ids=[EXTERNAL], batch_eval_id="batch-1",
                          dataset_name="window:24h"))
    _add(EvalResult(id=f"{run_id}-0", source="run", run_id=run_id, session_id=EXTERNAL,
                    evaluator_id="Builtin.Helpfulness", level="SESSION", score=0.5,
                    label="Somewhat helpful", explanation=f"the caller said: {SECRET}"))
    return run_id


@pytest.mark.parametrize("mode", ["shared", "isolated"])
def test_the_judges_text_about_an_unowned_call_follows_the_call(world, mode):
    """An evaluation on an agent is its starter's, the agent's creator's and an
    administrator's (§7.6); the text a judge wrote about a call is read by whoever may read
    the call. An unowned call is the creator's while the agent lives — and an
    administrator's alone once it is deleted."""
    if mode == "isolated":
        _isolate()
    run_id = _run_over_external(world)
    for who in ("dev", "bea"):
        response = getattr(world, who).get(f"/api/eval/runs/{run_id}/results")
        assert response.status_code == 404 and SECRET not in response.text, (who, response.text)
    alive = world.ada.get(f"/api/eval/runs/{run_id}/results")
    assert alive.status_code == 200 and SECRET in alive.text, alive.text
    assert world.ada.delete(f"/api/agents/{world.agent}").status_code == 200
    deleted = world.ada.get(f"/api/eval/runs/{run_id}/results")
    assert deleted.status_code != 200 or SECRET not in deleted.text, deleted.text[:400]
    assert SECRET in world.carol.get(f"/api/eval/runs/{run_id}/results").text


def _online(world) -> None:
    """An online configuration an administrator made on ada's agent judged the unowned
    call and ada's conversation."""
    from app.models.ledger import Agent
    from tests.evaluation.test_online_configs import ledger_row

    with SessionLocal() as db:
        ledger_row(db, db.get(Agent, world.agent), "oe_admin", name="oe_admin",
                   sampling_percentage=100.0, session_timeout_minutes=15,
                   evaluators=["Builtin.Helpfulness"], execution_status="ENABLED",
                   status="ACTIVE")
    for index, sid in enumerate((EXTERNAL, calls.ADA_SID)):
        _add(EvalResult(id=f"online-{index}", source="online", config_id="oe_admin",
                        session_id=sid, trace_id=EXTERNAL_TRACE,
                        evaluator_id="Builtin.Helpfulness", level="SESSION", score=1.0,
                        label="Very helpful", explanation=f"{SECRET} ({sid})",
                        created_at=datetime.now(UTC)))


@pytest.mark.parametrize("who", ["dev", "bea"])
def test_online_evaluation_tells_a_bystander_nothing_of_other_peoples_calls(world, who):
    """The rule of §7.6 (an evaluation is its starter's, the agent's creator's and
    an administrator's) holds here too:
    neither the configuration's results nor the workbench's
    quality tile (`sessions`, `scores`) move for somebody who may read none of it."""
    client = getattr(world, who)
    before = client.get("/api/overview/online-quality?force=true").json()
    _online(world)
    after = client.get("/api/overview/online-quality?force=true").json()
    assert (after["sessions"], after["scores"]) == (before["sessions"], before["scores"]), after
    results = client.get("/api/eval/online/oe_admin/results?range=24h")
    assert results.status_code == 404 and SECRET not in results.text, results.text


def test_online_results_withhold_an_unowned_calls_text_once_the_agent_is_deleted(world):
    _online(world)
    alive = world.ada.get("/api/eval/online/oe_admin/results?range=24h")
    assert alive.status_code == 200, alive.text
    assert f"{SECRET} ({EXTERNAL})" in alive.text and f"{SECRET} ({calls.ADA_SID})" in alive.text
    assert world.ada.delete(f"/api/agents/{world.agent}").status_code == 200
    deleted = world.ada.get("/api/eval/online/oe_admin/results?range=24h")
    assert deleted.status_code != 200 or f"{SECRET} ({EXTERNAL})" not in deleted.text, (
        deleted.text[:400])


# ── 5. the trace badge names no conversation that is not the caller's ────────────────


class _NoHits:
    def filter_log_events(self, **_kw: Any) -> dict[str, Any]:
        return {"events": []}


@pytest.mark.parametrize("who", ["dev", "bea", "ada", "carol"])
def test_trace_status_names_no_conversation_that_is_not_the_callers(world, monkeypatch, who):
    """`GET /api/agents/{id}/trace-status` says whether the agent's NEWEST conversation left
    spans. That stays a fact about the agent; whose conversation it was, and its id, is the
    opener's and an administrator's."""
    monkeypatch.setattr(trace_status, "logs_client", lambda _ws: _NoHits())
    with SessionLocal() as db:   # ada's conversation is the newest
        row = db.query(ChatSession).filter(ChatSession.session_id == calls.ADA_SID).one()
        row.last_at = datetime.now(UTC)
        db.commit()
    response = getattr(world, who).get(f"/api/agents/{world.agent}/trace-status")
    assert response.status_code == 200, response.text
    traces = response.json()["traces"]
    assert traces["arriving"] is False
    assert traces["session_id"] == (calls.ADA_SID if who in ("ada", "carol") else None)


# ── 6. an administrator's pipeline row counts nothing for a member ───────────────────


@pytest.mark.parametrize("mode", ["shared", "isolated"])
def test_another_persons_pipeline_run_tells_a_member_no_count_and_no_session(world, mode):
    """A pipeline is the workspace's to see; what its last run scanned, matched and skipped
    is about the sessions ITS STARTER may read."""
    if mode == "isolated":
        _isolate()
    created = world.admin.post("/api/eval/pipelines", json={
        "name": "nightly", "source": {"range": "7d", "max_sessions": 20},
        "output": {"dataset_name": "nightly-out"}})
    assert created.status_code == 201, created.text
    assert world.admin.post(f"/api/eval/pipelines/{created.json()['id']}/run").status_code == 202
    own = world.admin.get("/api/eval/pipelines").json()["pipelines"][0]["last_run"]
    assert own["scanned"] == 4 and own["error"] is None, own
    for who in ("dev", "bea", "ada"):
        row = getattr(world, who).get("/api/eval/pipelines").json()["pipelines"][0]
        assert row["id"] == created.json()["id"]
        assert row["last_run"] == {"at": own["at"], "error": None,
                                   "dataset_id": own["dataset_id"], "hidden": True}, (who, row)
        one = getattr(world, who).get(f"/api/eval/pipelines/{row['id']}")
        assert one.status_code == 200 and one.json()["last_run"] == row["last_run"]


# ── 7. the log-stream picker lists no row of other people's calls ────────────────────


class _HarnessLogs:
    """A managed Harness runtime's log group: one stream per microVM — per runtime
    session — named without the session id, plus the shared content stream."""

    STREAMS = [f"2026/12/04/[runtime-logs]{index:08x}" for index in range(3)] + ["otel-rt-logs"]

    def describe_log_streams(self, **_kw: Any) -> dict[str, Any]:
        return {"logStreams": [
            {"logStreamName": name, "firstEventTimestamp": 1_900_000_000_000 + index,
             "lastEventTimestamp": 2_000_000_000_000 + index}
            for index, name in enumerate(self.STREAMS)]}

    def filter_log_events(self, **_kw: Any) -> dict[str, Any]:
        return {"events": []}


def test_the_stream_picker_shows_a_member_no_row_of_other_peoples_calls(world, monkeypatch):
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: _HarnessLogs())
    monkeypatch.setattr(pipeline_routers, "resolve_telemetry",
                        lambda agent, ws, logs=None: (SERVICE, "/aws/runtimes/rt-1-DEFAULT"))
    for who in ("dev", "bea"):
        response = getattr(world, who).get(
            f"/api/eval/agents/{world.agent}/log-streams?hours=336")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["streams"] == [] and not body.get("truncated"), (who, body)
    everything = world.carol.get(f"/api/eval/agents/{world.agent}/log-streams?hours=336")
    assert len(everything.json()["streams"]) == 4


# ── 8. a from-sessions job does not say which refused id is somebody's ───────────────


def test_a_from_sessions_job_does_not_tell_a_conversation_from_a_missing_id(
        world, monkeypatch):
    monkeypatch.setattr(pipeline_routers, "start_from_sessions_job", lambda job_id: None)
    missing = "0f0f0f0f-7a50-4e0b-9a51-00000000dead"

    def denied(session_id: str) -> list[str]:
        queued = world.dev.post("/api/eval/datasets/from-sessions?sync=false", json={
            "session_ids": [session_id], "name": f"probe-{session_id[-4:]}"})
        assert queued.status_code == 202, queued.text
        job = world.dev.get(f"/api/jobs/{queued.json()['job_id']}")
        assert job.status_code == 200, job.text
        return job.json()["payload"]["denied"]

    # bea's conversation, the unowned call and an id that does not exist: all refused,
    # and what the member reads back of the job says the same of the three
    for session_id in (BEA_SID, EXTERNAL, missing):
        assert denied(session_id) == [session_id]


# ── 9. the dashboard's scope does not move with other people's calls ─────────────────


def test_the_dashboard_scope_does_not_move_with_other_peoples_calls(world, monkeypatch):
    """`scope.truncated` is computed on the rows the caller's rules leave: it does not flip
    when the store holds a full window of somebody else's traces."""
    quiet = world.dev.get("/api/observability/dashboard?range=7d&force=true").json()
    now_ns = str(int(time.time() * 1e9))
    inner = obs.run_insights_queries

    def busy(queries, *args, **kwargs):
        out = inner(queries, *args, **kwargs)
        if "aggregates" in out:   # bea talked to the agent a lot
            out["aggregates"] = [
                {"traceId": f"{index:032x}", "service": SERVICE, "service_count": "1",
                 "span_count": "2", "start_ns": now_ns, "end_ns": now_ns,
                 "session_id": BEA_SID} for index in range(obs.TRACE_LIMIT)]
        return out

    monkeypatch.setattr(obs, "run_insights_queries", busy)
    after = world.dev.get("/api/observability/dashboard?range=7d&force=true").json()
    assert after["tiles"] == quiet["tiles"]
    assert after["scope"] == quiet["scope"], (quiet["scope"], after["scope"])
    # the person whose rows fill the window, and an administrator, are told
    assert world.bea.get(
        "/api/observability/dashboard?range=7d&force=true").json()["scope"]["truncated"] is True
    assert world.carol.get(
        "/api/observability/dashboard?range=7d&force=true").json()["scope"]["truncated"] is True


# ── 10. nobody is named like the open console's operator ─────────────────────────────


def test_the_open_consoles_conversations_are_not_a_member_named_like_its_operator(world):
    """A row without a creator is its first actor's (`session_visibility._own`), and every
    conversation recorded while sign-in was off has the fixed actor `river`."""
    _add(ChatSession(agent_id=world.agent, session_id=EXTERNAL, actor_id="river",
                     created_by=None, turns=1))
    # the name is not handed out: whoever signs in as `river` at the provider is somebody
    # else here …
    accounts.first_sign_in("river")
    with SessionLocal() as db:
        assert users_service.find_by_username(db, "river") is None
        account = users_service.find_by_username(db, "river-2")
        assert account is not None
        # … and the open console's conversation is not theirs
        hidden = sv.others_session_ids(db, "default", user_id=account.id,
                                       human_actor=account.username, is_admin=False)
    assert EXTERNAL in hidden
