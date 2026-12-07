"""More entrances of the isolation rule.

Each is the same question as `test_deleted_agent_sessions.py` — a session, a run or a log
line that no record gives the caller must not read as nobody's, and so as everybody's:

1. the session an agent's A2A PEER runs in while serving somebody's conversation
   (`sha256("<runtime session>|<peer ARN>")`, the generated agent code) has no ledger
   row of its own: it is read like the conversation, not like an external caller's — its
   transcript is what was asked and answered;
2. an evaluation run or an online configuration over a CloudWatch LOG SOURCE (an
   administrator's to start) is not a member's to open — it holds the account's
   log-group names, and judge text about sessions that are no conversation of this ledger;
3. the trajectory picker quotes, for a keyword, no log line that no session claims;
4. the two synchronous invoke entrances ledger a conversation BEFORE its turn runs: a
   running turn is never a session without an opener. (A turn that FAILS keeps its
   row — it may have reached the runtime, and a row deleted again would leave its spans
   to the agent's owner: `tests/test_unowned_calls_feeds_and_readers.py`.)
"""

import hashlib
from typing import Any

import app.routers.agents as agents_router
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.evaluation import log_streams
from app.evaluation.models import EvalRun, OnlineEvalConfig
from app.models.ledger import Agent, ChatSession
from app.services import observability as obs
from tests import test_conversation_privacy as cp
from tests.test_agent_visibility import _agent
from tests.test_conversation_privacy import DERIVED, EXTERNAL, SID, _lists
from tests.test_visibility import _add

app, admin, world, mode = cp.app, cp.admin, cp.world, cp.mode

PEER_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/peer_agent-abcdefghij"
PEER_SERVICE = "peer_agent.DEFAULT"


def _peer(runtime_session: str) -> str:
    return hashlib.sha256(f"{runtime_session}|{PEER_ARN}".encode()).hexdigest()


def _with_a_peer(monkeypatch, world) -> tuple[str, str]:
    """ada's agent declares an A2A peer; her conversation's turns called it, under the
    conversation's own id (carrier off) and under its derived runtime session."""
    _agent("peer-agent", None, spec={"name": "peer-agent", "method": "zip_runtime",
                                     "system_prompt": "p", "protocol": "a2a"})
    db = SessionLocal()
    try:
        row = db.get(Agent, world.agent)
        row.spec = {**row.spec, "tools": [
            {"type": "a2a", "name": "peer", "config": {"runtime_arn": PEER_ARN}}]}
        db.commit()
    finally:
        db.close()
    peers = (_peer(SID), _peer(DERIVED))
    listed = obs.list_sessions()["sessions"]
    rows = [*listed, *({"trace_id": "9" * 32, "service": PEER_SERVICE, "agent": "peer-agent",
                        "session_id": sid, "status": "ok"} for sid in peers)]
    monkeypatch.setattr(obs, "list_sessions", lambda *a, **k: {"sessions": [dict(r) for r in rows]})
    monkeypatch.setattr(obs, "list_traces", lambda *a, **k: {"traces": [dict(r) for r in rows]})
    answer = obs.run_insights_queries

    def insights(queries, *args, **kwargs):
        out = answer(queries, *args, **kwargs)
        for key, query in queries.items():
            if any(sid in query for sid in peers):
                out[key] = [{"service": PEER_SERVICE, "record_count": "1",
                             "attributed_count": "1", "service_count": "1"}]
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    return peers


def test_the_peer_session_of_a_conversation_is_read_like_the_conversation(
    world, mode, monkeypatch
):
    peers = _with_a_peer(monkeypatch, world)
    for client in (world.dev, world.eva):
        listed = _lists(client)
        assert not set(peers) & (listed["sessions"] | listed["traces"]), listed
        for sid in peers:
            for path in (f"/api/observability/sessions/{sid}",
                         f"/api/observability/sessions/{sid}/transcript"):
                response = client.get(path)
                assert response.status_code == 404, (path, response.text)
    gathered = world.eva.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": list(peers), "name": "from-a-peer-session"})
    assert gathered.status_code == 422, gathered.text
    # the opener still reads them — they are part of her conversation, on a peer agent
    # she did not make — and so does an administrator; the external caller's session is
    # nobody's, and no member made its agent
    assert set(peers) <= _lists(world.ada)["sessions"]
    assert set(peers) <= _lists(world.carol)["sessions"]
    assert EXTERNAL not in _lists(world.dev)["sessions"]
    assert EXTERNAL in _lists(world.carol)["sessions"]


def test_what_an_administrator_evaluated_from_a_log_source_is_not_a_members(world, mode):
    run = _add(EvalRun(agent_id="", agent_name="", status="completed", mode="evaluators",
                       created_by=None, session_ids=["sess-from-another-tool"],
                       log_source={"service_name": "their-service",
                                   "log_groups": ["/aws/another-environment/app"]}))
    _add(OnlineEvalConfig(agent_id="", agent_name="", config_id="oc-logs", config_arn="arn:oc",
                          name="over-a-log-source", service_name="their-service",
                          log_group="/aws/another-environment/app",
                          log_groups=["/aws/another-environment/app"], created_by=None))
    for client in (world.eva, world.dev, world.ada):
        listed = client.get("/api/eval/runs?scope=all")
        assert listed.status_code == 200 and run not in listed.text, listed.text
        assert "another-environment" not in listed.text
        for path in (f"/api/eval/runs/{run}", f"/api/eval/runs/{run}/results"):
            response = client.get(path)
            assert response.status_code == 404, (path, response.text)
            assert response.json()["code"] == "run.not_found"
        online = client.get("/api/eval/online?scope=all")
        assert online.status_code == 200 and "over-a-log-source" not in online.text
        assert client.get("/api/eval/online/oc-logs").status_code == 404
    for client in (world.carol, world.admin):
        assert client.get(f"/api/eval/runs/{run}").status_code == 200
        assert run in client.get("/api/eval/runs").text
        assert "over-a-log-source" in client.get("/api/eval/online").text


class _Logs:
    """A runtime log group: one stream per session, and one shared stream whose lines no
    session claims."""

    def describe_log_streams(self, **_kw: Any) -> dict[str, Any]:
        return {"logStreams": [{"logStreamName": "runtime-logs-shared", "firstEventTimestamp": 1,
                                "lastEventTimestamp": 2}]}

    def filter_log_events(self, **_kw: Any) -> dict[str, Any]:
        return {"events": [{"logStreamName": "runtime-logs-shared", "timestamp": 2,
                            "message": "somebody asked about the teal budget"}]}


def test_the_trajectory_picker_quotes_no_line_a_session_does_not_claim():
    rows = log_streams.list_streams(_Logs(), "/group", since_ms=0, keyword="teal",
                                    visible=lambda _sid: False)["streams"]
    assert "teal" not in str(rows), rows
    # an administrator's picker (no filter) still quotes it
    quoted = log_streams.list_streams(_Logs(), "/group", since_ms=0, keyword="teal")["streams"]
    assert "teal" in str(quoted), quoted


def test_a_synchronous_turn_is_its_senders_before_it_is_sent(world, mode, monkeypatch):
    """The console's test invoke: the conversation is ledgered as the sender's BEFORE the
    turn runs — one that fails, or is still running, is never a session without an opener."""
    seen: dict[str, Any] = {}

    def failing(agent, prompt, *, session_id, **_kw):
        db = SessionLocal()
        try:
            row = db.query(ChatSession).filter(ChatSession.session_id == session_id).first()
            seen.update(session_id=session_id, opener=row.created_by if row else "no row")
        finally:
            db.close()
        raise AppError("agent.turn_failed", "the turn failed", status_code=502)

    monkeypatch.setattr(agents_router, "invoke_agent_text", failing)
    monkeypatch.setattr(agents_router, "require_invoke_capability", lambda _agent: None)
    response = world.ada.post(f"/api/agents/{world.agent}/invoke", json={"prompt": "hello"})
    assert response.status_code == 502, response.text
    assert seen["opener"] == world.ada_id, seen  # hers while the turn was running
    db = SessionLocal()
    try:  # … and stays hers when the turn has failed: no turn counted, no message
        row = db.query(ChatSession).filter(
            ChatSession.session_id == seen["session_id"]).one()
        assert (row.created_by, row.turns) == (world.ada_id, 0)
    finally:
        db.close()
