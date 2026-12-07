"""One conversation, one id on every page. Otherwise
the Chat page and the session list call a conversation `2d2b…`, the trace detail and the
Memory page `lpp-0123…` — its per-principal runtime session, `services/runtime_sessions.py`.

The trace detail names the conversation the trace belongs to (`meta.conversation_session_id`,
additive, like the trace list's row) and keeps the runtime session id beside it.
"""

from __future__ import annotations

import pytest

from app.core.db import SessionLocal
from app.models.ledger import ChatSession
from app.models.policy import PolicyRuntimeSession
from app.services import observability as obs
from tests import test_visibility as tv
from tests.test_agent_visibility import _agent

# the administrator of these tests is the unrestricted reader of the spans log
pytestmark = pytest.mark.usefixtures("administrator_reads_the_account")

app, admin = tv.app, tv.admin

SID = "sess-conversation-0001"
DERIVED = "lpp-0123456789abcdef01234567"
TRACE = "a" * 32


def _trace(session_id: str) -> dict:
    return {"trace_id": TRACE, "range": "24h",
            "meta": {"trace_id": TRACE, "service": "legacy_agent.DEFAULT",
                     "session_id": session_id, "session_ids": [session_id]},
            "spans": [], "tree": []}


def test_the_trace_detail_names_the_conversation_and_keeps_the_runtime_session(
    admin, monkeypatch
):
    agent = _agent("legacy-agent", None)
    tv._add(ChatSession(agent_id=agent, session_id=SID, actor_id="ada", turns=1))
    db = SessionLocal()
    try:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=SID, principal="user:ada",
                                    runtime_session_id=DERIVED))
        db.commit()
    finally:
        db.close()
    cached = _trace(DERIVED)
    monkeypatch.setattr(obs, "get_trace", lambda *a, **k: cached)
    res = admin.get(f"/api/observability/traces/{TRACE}")
    assert res.status_code == 200, res.text
    meta = res.json()["meta"]
    assert meta["conversation_session_id"] == SID
    assert meta["session_id"] == DERIVED  # the runtime session the spans carry
    # the cached payload is another caller's too: it is not written into
    assert "conversation_session_id" not in cached["meta"]


def test_a_trace_of_a_plain_session_names_no_other_id(admin, monkeypatch):
    monkeypatch.setattr(obs, "get_trace", lambda *a, **k: _trace(SID))
    meta = admin.get(f"/api/observability/traces/{TRACE}").json()["meta"]
    assert meta["session_id"] == SID
    assert meta.get("conversation_session_id") is None
