"""An unbounded integer parameter of the chat reattach route (`?from=<seq>`, the `turn`
path segment) would reach the driver as a Python int above SQLite's range, and
`chat_turns.turn_events` would raise
`OverflowError: Python int too large to convert to SQLite INTEGER`: the class bounded with
`core/db.SQLITE_MAX_INT` on `offset` / `expected_revision` / `before`. The chat reattach route
bounds `turn` (path, `ge=0, le=SQLITE_MAX_INT` → 422 `validation.invalid_request`) and `from`
(`live_turns.parse_from`: `0..SQLITE_MAX_INT` → 422 `chat.invalid_seq`); `from` is a
declared query parameter, so the OpenAPI document — and
the Schemathesis contract run — carry it. One test per parameter with 2**63 (refused) and
2**63 - 1 (accepted: never a 500).
"""

from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SQLITE_MAX_INT, SessionLocal
from app.core.errors import AppError
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.services import live_turns

SID = "bounds-" + "b" * 40
TOO_BIG = 2**63
MAX_OK = 2**63 - 1


def _seed_session() -> str:
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="bounds-agent",
                      method="zip_runtime", status="active",
                      arn="arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/b",
                      spec={"name": "b"})
        db.add(agent)
        db.flush()
        db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id, session_id=SID,
                           actor_id="river", turns=1))
        db.add(ChatMessage(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id, session_id=SID,
                           role="user", text="hi"))
        db.commit()
        return agent.id
    finally:
        db.close()


def test_sqlite_max_int_is_the_bound():
    assert SQLITE_MAX_INT == MAX_OK


def test_chat_reattach_from_is_bounded(client):
    agent_id = _seed_session()
    base = f"/api/chat/{agent_id}/sessions/{SID}/turns/1/stream"
    res = client.get(base, params={"from": TOO_BIG})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "chat.invalid_seq"
    assert res.json()["detail"] == {"from": str(TOO_BIG), "min": 0, "max": MAX_OK}
    res = client.get(base, params={"from": -1})
    assert res.status_code == 422 and res.json()["code"] == "chat.invalid_seq"
    # the largest representable seq is past every event: a bare `done`, never a 500
    res = client.get(base, params={"from": MAX_OK})
    assert res.status_code == 200, res.text
    assert "event: done" in res.text
    # the other shapes: not an integer → 422 chat.invalid_seq; default 0
    assert client.get(base, params={"from": "x"}).json()["code"] == "chat.invalid_seq"
    assert client.get(base).status_code == 200


def test_chat_reattach_turn_is_bounded(client):
    agent_id = _seed_session()
    base = f"/api/chat/{agent_id}/sessions/{SID}/turns"
    res = client.get(f"{base}/{TOO_BIG}/stream")
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "validation.invalid_request"
    assert any(e["loc"][-1] == "turn" for e in res.json()["detail"])
    # a turn the session never reached, however large within range, is the route's 404
    res = client.get(f"{base}/{MAX_OK}/stream")
    assert res.status_code == 404 and res.json()["code"] == "chat.turn_not_found"
    res = client.get(f"{base}/-1/stream")
    assert res.status_code == 422 and res.json()["code"] == "validation.invalid_request"
    assert client.get(f"{base}/0/stream").json()["code"] == "chat.turn_not_found"


@pytest.mark.parametrize(("raw", "value"), [(None, 0), ("", 0), ("0", 0), ("7", 7),
                                            (str(MAX_OK), MAX_OK)])
def test_parse_from_accepts_the_range(raw, value):
    assert live_turns.parse_from(raw, "x.invalid_seq") == value


@pytest.mark.parametrize("raw", [str(TOO_BIG), "-1", "x", "1.5", str(10**30)])
def test_parse_from_refuses_outside_the_range(raw):
    with pytest.raises(AppError) as exc:
        live_turns.parse_from(raw, "x.invalid_seq")
    assert exc.value.code == "x.invalid_seq" and exc.value.status_code == 422


def test_the_reattach_from_parameter_is_in_the_openapi_document(client):
    """Declared (not read raw from the query string) so the Schemathesis contract run
    generates it; the `turn` path parameter carries the bound."""
    spec = client.get("/api/openapi.json").json()
    for path in ("/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream",):
        params = {p["name"]: p for p in spec["paths"][path]["get"]["parameters"]}
        assert params["from"]["in"] == "query", path
        turn = params["turn"]["schema"]
        assert (turn["minimum"], turn["maximum"]) == (0, MAX_OK), path
