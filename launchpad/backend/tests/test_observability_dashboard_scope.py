"""The monitoring dashboard counts what the viewer's lists show.

Account-wide Logs Insights sums would disagree with the lists beside them: a session count
and 常用工具 rows that include other members' calls next to a list of the member's own
sessions, 「错误率 0.0%」 next to a tool that failed. The dashboard is computed from the
rows of the session and trace lists AFTER the viewer's visibility rules, so the figures and
the lists cannot disagree: a member's dashboard is about what that member may read, an
administrator's about everything the administrator's lists hold, and the answer says which
(`scope`). One failing step makes a trace an error here as in the trace list's 错误 filter.

Through the real routes and the real aggregation; Logs Insights is the stand-in.
"""

from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID
from app.models.ledger import Agent, ChatSession
from app.services import observability as obs
from tests import test_visibility as tv
from tests.test_observability import FakeLogs

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

BASE_NS = 1_780_000_000_000_000_000
ADA_SERVICE, BOB_SERVICE = "ada_agent.DEFAULT", "bob_agent.DEFAULT"
ADA_SID, BOB_SID = "sess-ada-monitor-0001", "sess-bob-monitor-0001"
ADA_TRACES = ["a" * 31 + str(i) for i in range(3)]
BOB_TRACES = ["b" * 31 + str(i) for i in range(2)]
HEALTH_TRACE = "f" * 32  # the runtime's own health check: hidden by default in the list


def _agent(name: str, resource_id: str, created_by: str) -> str:
    return tv._add(Agent(
        workspace_id=DEFAULT_WORKSPACE_ID, name=name, method="zip_runtime", status="active",
        resource_id=resource_id, created_by=created_by, created_by_name=name.split("-")[0],
        spec={"name": name, "method": "zip_runtime", "system_prompt": "p"},
    ))


def _trace(trace_id: str, service: str, session_id: str | None, *, offset_s: int,
           seconds: float, errors: int = 0, tokens_in: int = 100, tokens_out: int = 10,
           llm: int = 1) -> dict:
    start = BASE_NS + offset_s * 1_000_000_000
    row = {
        "traceId": trace_id, "span_count": 9, "llm_count": llm, "tokens_in": tokens_in,
        "tokens_out": tokens_out, "cache_read": 0, "cache_write": 0, "error_count": errors,
        "runtime_spans": 9, "start_ns": start, "end_ns": start + int(seconds * 1e9),
        "service": service, "service_count": 1, "model": "gw.model-a", "model_count": 1,
    }
    if session_id:
        row["session_id"] = session_id
    return row


def _root(trace: dict, name: str = "POST /invocations") -> dict:
    return {"name": name, "traceId": trace["traceId"], "service": trace["service"],
            "durationNano": trace["end_ns"] - trace["start_ns"],
            "startTimeUnixNano": trace["start_ns"], "status_code": "UNSET"}


@pytest.fixture
def world(monkeypatch, ada, bob):
    """ada and bob each built an agent and talked to it; ada's second turn had a tool call
    that failed and the agent went on; ada's runtime also left one health-check trace."""
    ada_id, ada_client = ada
    bob_id, bob_client = bob
    ada_agent = _agent("ada-agent", "ada_agent-AAAAAAAAAA", ada_id)
    bob_agent = _agent("bob-agent", "bob_agent-BBBBBBBBBB", bob_id)
    tv._add(ChatSession(agent_id=ada_agent, session_id=ADA_SID, actor_id="ada",
                        created_by=ada_id, created_by_name="ada", turns=3))
    tv._add(ChatSession(agent_id=bob_agent, session_id=BOB_SID, actor_id="bob",
                        created_by=bob_id, created_by_name="bob", turns=2))
    traces = [
        _trace(ADA_TRACES[0], ADA_SERVICE, ADA_SID, offset_s=0, seconds=2.0),
        _trace(ADA_TRACES[1], ADA_SERVICE, ADA_SID, offset_s=60, seconds=4.0, errors=1),
        _trace(ADA_TRACES[2], ADA_SERVICE, ADA_SID, offset_s=120, seconds=6.0),
        _trace(BOB_TRACES[0], BOB_SERVICE, BOB_SID, offset_s=30, seconds=10.0, tokens_in=1000),
        _trace(BOB_TRACES[1], BOB_SERVICE, BOB_SID, offset_s=90, seconds=20.0, tokens_in=1000),
        _trace(HEALTH_TRACE, ADA_SERVICE, None, offset_s=150, seconds=0.1, llm=0,
               tokens_in=0, tokens_out=0),
    ]
    roots = [_root(t) for t in traces[:-1]] + [_root(traces[-1], "InternalOperation")]
    sessions = [
        {"session_id": ADA_SID, "traces": 3, "llm_calls": 3, "tokens_in": 300, "tokens_out": 30,
         "errors": 1, "runtime_spans": 27, "first_ns": BASE_NS, "last_ns": BASE_NS + 126e9,
         "service": ADA_SERVICE, "service_count": 1, "model": "gw.model-a"},
        {"session_id": BOB_SID, "traces": 2, "llm_calls": 2, "tokens_in": 2000,
         "tokens_out": 20, "errors": 0, "runtime_spans": 18, "first_ns": BASE_NS + 30e9,
         "last_ns": BASE_NS + 110e9, "service": BOB_SERVICE, "service_count": 1,
         "model": "gw.model-a"},
    ]
    tools = [
        {"traceId": ADA_TRACES[1], "tool": "kb_search", "calls": 3, "errors": 1},
        {"traceId": ADA_TRACES[2], "tool": "kb_search", "calls": 1, "errors": 0},
        {"traceId": BOB_TRACES[0], "tool": "bobs_private_tool", "calls": 13, "errors": 4},
    ]
    logs = FakeLogs({
        "by tool, traceId": tools,
        "by attributes.session.id as session_id": sessions,
        "by traceId": traces,
        "fields name, traceId": roots,
    })
    monkeypatch.setattr(obs, "logs_client", lambda _ws=None: logs)
    obs.reset_cache()
    yield type("World", (), {"ada": ada_client, "bob": bob_client, "logs": logs})
    obs.reset_cache()


def _get(client, path: str) -> dict:
    res = client.get(f"/api/observability/{path}?range=24h")
    assert res.status_code == 200, res.text
    return res.json()


def _listed(client) -> tuple[list[dict], list[dict]]:
    """What the two lists show by default: every session, every trace but the runtime's
    own health checks (the console's `isSystemTrace`)."""
    sessions = _get(client, "sessions")["sessions"]
    traces = [t for t in _get(client, "traces")["traces"]
              if not (t["root_operation"] == "InternalOperation" and t["llm_count"] == 0)]
    return sessions, traces


def test_a_members_dashboard_counts_what_their_lists_show(world):
    sessions, traces = _listed(world.ada)
    assert [s["session_id"] for s in sessions] == [ADA_SID]
    assert sorted(t["trace_id"] for t in traces) == ADA_TRACES
    body = _get(world.ada, "dashboard")
    tiles = body["tiles"]
    assert tiles["sessions"] == {"total": len(sessions), "agents": 1}
    assert tiles["traces"]["total"] == len(traces) == 3
    assert body["scope"]["viewer"] == "member"
    # nothing of bob's: not his tool's name, not his tokens, not his slow turns
    assert [t["tool"] for t in body["top_tools"]] == ["kb_search"]
    assert tiles["tokens"]["input"] == sum(t["tokens"]["input"] for t in traces) == 300
    assert tiles["latency"]["p95_ms"] <= 6000.0
    assert sum(b["traces"] for b in body["series"]) == 3


def test_an_administrators_dashboard_counts_everything_their_lists_show(world, admin):
    sessions, traces = _listed(admin)
    assert len(sessions) == 2 and len(traces) == 5
    body = _get(admin, "dashboard")
    assert body["scope"]["viewer"] == "admin"
    assert body["tiles"]["sessions"] == {"total": 2, "agents": 2}
    assert body["tiles"]["traces"]["total"] == 5
    assert {t["tool"] for t in body["top_tools"]} == {"kb_search", "bobs_private_tool"}
    assert body["tiles"]["tokens"]["input"] == 2300


def test_a_failed_step_counts_as_an_error_like_in_the_trace_list(world):
    """「错误率 0%」 beside a tool that failed: a trace is an error on the dashboard when the
    trace list's 错误 filter would show it — any step that reported an error."""
    _sessions, traces = _listed(world.ada)
    failing = [t for t in traces if t["status"] == "error"]
    assert len(failing) == 1
    tiles = _get(world.ada, "dashboard")["tiles"]
    assert tiles["traces"] == {"total": 3, "ok": 2, "error": 1}
    assert tiles["error_rate"] == pytest.approx(1 / 3, abs=1e-4)
    (tool,) = _get(world.ada, "dashboard")["top_tools"]
    assert (tool["calls"], tool["errors"], tool["success_rate"]) == (4, 1, 75.0)


def test_health_checks_are_left_out_and_counted(world):
    body = _get(world.ada, "dashboard")
    assert body["scope"]["system_traces"] == 1
    assert body["tiles"]["traces"]["total"] == 3


def test_the_dashboard_says_when_the_window_was_cut(world, admin, monkeypatch):
    """An administrator is told when a window is full. A member is told when THEIR OWN rows
    fill one: that other people's calls filled it is not theirs to learn
    (`tests/test_unowned_calls_feeds_and_readers.py`)."""
    assert _get(world.ada, "dashboard")["scope"]["truncated"] is False
    hers = len(_get(world.ada, "traces")["traces"])
    obs.reset_cache()
    monkeypatch.setattr(obs, "TRACE_LIMIT", 6)  # the six traces fill the window
    scope = _get(admin, "dashboard")["scope"]
    assert scope["truncated"] is True and scope["trace_limit"] == 6
    assert 0 < hers < 6
    scope = _get(world.ada, "dashboard")["scope"]
    assert scope["truncated"] is False and scope["trace_limit"] == 6
    obs.reset_cache()
    monkeypatch.setattr(obs, "TRACE_LIMIT", hers)  # … and now her own rows do
    assert _get(world.ada, "dashboard")["scope"]["truncated"] is True


def test_dashboard_and_lists_come_from_one_read(world):
    """Opening the dashboard and then a list asks Logs Insights once: the same cached rows."""
    _get(world.ada, "dashboard")
    asked = world.logs.start_calls
    assert asked == 4  # trace aggregates, their roots, session aggregates, tool calls
    _get(world.ada, "sessions")
    _get(world.ada, "traces")
    assert world.logs.start_calls == asked
