"""when the runtime itself says the turn failed, every entrance answers
502 `agent.runtime_error`.

Four shapes of the same thing: the AgentCore SDK's terminal frame, the Harness
template's own `{"event": "error", "message"}`
frame, a Converse `runtimeClientError` / `internalServerException` event, and an A2A
JSON-RPC `error` answer. None of them is a stream's `agent.turn_failed` — "a failure no
sentence names" — or a bare 500 from the sync entrances (`/v1 …/invoke`, the console's
test invoke).
"""

from __future__ import annotations

import json

import pytest

import app.services.invoke as invoke_service
from app.core.db import SessionLocal
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.services.agentcore import runtime as rt
from tests import accounts
from tests.test_chat_api import make_active_agent
from tests.test_turn_errors_carry_no_upstream_text import (
    FRAME_TEXT,
    RUNTIME,
    _clean,
    _error_event,
    _Stream,
)

HARNESS_EVENT = {"event": "error", "message": f"ReadTimeout: model call for {RUNTIME} timed out"}
CONVERSE_EVENT = {"internalServerException": {"message": FRAME_TEXT}}
A2A_ANSWER = {"jsonrpc": "2.0", "id": "1",
              "error": {"code": -32603, "message": f"Internal error: {FRAME_TEXT}"}}

#: shape → (the runtime's answer, `detail` of the envelope)
SHAPES = {
    "harness_event": (HARNESS_EVENT,
                      {"error_type": rt.RUNTIME_EVENT_ERROR_TYPE, "transient": True}),
    "converse_event": (CONVERSE_EVENT,
                       {"error_type": "internalServerException", "transient": True}),
    "a2a_error": (A2A_ANSWER, {"error_type": rt.A2A_ERROR_TYPE, "transient": True}),
}


class Plane:
    def __init__(self, shape: str) -> None:
        self.shape = shape

    def invoke_agent_runtime(self, **_kw):
        answer, _detail = SHAPES[self.shape]
        if self.shape == "a2a_error":
            return {"response": _Stream([json.dumps(answer).encode()])}
        return {
            "response": _Stream([b'data: {"event": "delta", "text": "hel"}',
                                 b"data: " + json.dumps(answer).encode()]),
            "contentType": "text/event-stream; charset=utf-8",
        }


def _agent(shape: str) -> str:
    agent_id = make_active_agent(method="zip_runtime", name=f"said-{shape.replace('_', '-')}")
    if shape == "a2a_error":
        db = SessionLocal()
        try:
            row = db.get(Agent, agent_id)
            row.spec = {**(row.spec or {}), "protocol": "a2a"}
            db.commit()
        finally:
            db.close()
    return agent_id


@pytest.fixture
def seam(monkeypatch):
    def arm(shape: str) -> None:
        monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: Plane(shape))

    return arm


def _assert_runtime_error(body: dict, shape: str, where: str) -> None:
    detail = SHAPES[shape][1]
    assert body["code"] == "agent.runtime_error", (where, body)
    assert body["detail"] == detail, (where, body)
    assert body["message"] == f"the agent's runtime reported an error ({detail['error_type']})"


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("route", ["/v1/agents/{id}/invoke", "/api/agents/{id}/invoke"])
def test_a_sync_entrance_answers_502_and_ledgers_no_turn(client, seam, shape, route):
    """The envelope, never a `RuntimeError` escaping as a bare 500. The conversation's row
    stays its sender's — the turn reached the runtime, and deleting the row would leave its
    spans to somebody else (`tests/test_unowned_calls_feeds_and_readers.py`) — with no turn
    counted and no message, so no conversation list shows it."""
    seam(shape)
    agent_id = _agent(shape)
    headers = accounts.v1_headers() if route.startswith("/v1") else {}
    res = client.post(route.format(id=agent_id), json={"prompt": "hi"}, headers=headers)
    where = f"{route} @ {shape}"
    assert res.status_code == 502, (where, res.text)
    _clean(res.text, where)
    _assert_runtime_error(res.json(), shape, where)
    db = SessionLocal()
    try:
        (row,) = db.query(ChatSession).filter(ChatSession.agent_id == agent_id).all()
        assert row.turns == 0, where
        assert db.query(ChatMessage).filter(ChatMessage.agent_id == agent_id).count() == 0
    finally:
        db.close()


@pytest.mark.parametrize("shape", sorted(SHAPES))
@pytest.mark.parametrize("route", ["/v1/agents/{id}/invoke-stream", "/api/chat/{id}"])
def test_a_stream_ends_on_the_same_envelope(client, seam, shape, route):
    """The stream's `error` event is the envelope, not `agent.turn_failed` with
    `error_type: RuntimeError`."""
    seam(shape)
    agent_id = _agent(shape)
    headers = accounts.v1_headers() if route.startswith("/v1") else {}
    res = client.post(route.format(id=agent_id), json={"prompt": "hi"}, headers=headers)
    where = f"{route} @ {shape}"
    assert res.status_code == 200, (where, res.text)
    _clean(res.text, where)
    _assert_runtime_error(_error_event(res.text, where), shape, where)


def test_the_error_is_a_runtime_error_and_its_text_is_the_runtimes_own():
    """`SdkStreamError` is a `RuntimeError` and `str(exc)` is the runtime's own text, so
    whatever catches or scans a `RuntimeError` works on it — the upstream-transient predicate
    included."""
    harness = rt.runtime_event_error("runtime returned error: boom")
    assert isinstance(harness, RuntimeError) and str(harness) == "runtime returned error: boom"
    assert harness.error_type == rt.RUNTIME_EVENT_ERROR_TYPE
    assert not rt.is_upstream_transient(harness)
    assert rt.is_upstream_transient(rt.runtime_event_error(
        "runtime returned error: An error occurred (internalServerException) when calling"))
    assert str(rt.runtime_event_error(None)) == "runtime stream failed"
