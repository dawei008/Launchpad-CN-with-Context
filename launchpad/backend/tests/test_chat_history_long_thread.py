"""the history of a long conversation is its NEWEST rows, and says what it left out.

Past 500 transcript rows a history route that answers the OLDEST 500 (`ORDER BY id ASC LIMIT
500`) with nothing to say so reopens a conversation in the console without its latest turns,
although every row is in the ledger (the soak twins of the chat state machine check the same:
`tests/property/test_chat_concurrency.py`, "§8.5 history == replayed log"). The route
answers the newest `HISTORY_ROWS_MAX` rows in replay order plus `omitted`, the number of
earlier rows before them.
"""

from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import ChatMessage, ChatSession
from app.routers.chat import HISTORY_ROWS_MAX
from tests.test_chat_api import make_active_agent

SID = "h" * 40


def _thread(agent_id: str, rows: int, *, sid: str = SID) -> list[tuple[str, str]]:
    """A conversation of ``rows`` transcript rows (user / agent alternating), written the way
    the ledger holds them."""
    wanted = [("user" if i % 2 == 0 else "agent", f"row-{i:04d}") for i in range(rows)]
    db = SessionLocal()
    try:
        db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                           session_id=sid, actor_id="river", turns=(rows + 1) // 2))
        db.add_all(ChatMessage(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                               session_id=sid, role=role, text=text)
                   for role, text in wanted)
        db.commit()
    finally:
        db.close()
    return wanted


def _history(client, agent_id: str, sid: str = SID) -> dict:
    res = client.get(f"/api/chat/{agent_id}/history", params={"session_id": sid})
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.parametrize("rows", [0, 1, HISTORY_ROWS_MAX - 1, HISTORY_ROWS_MAX])
def test_a_thread_that_fits_is_answered_whole(client, rows):
    agent_id = make_active_agent(name=f"hist-fits-{rows}")
    wanted = _thread(agent_id, rows)
    body = _history(client, agent_id)
    assert [(m["role"], m["text"]) for m in body["messages"]] == wanted
    assert body["omitted"] == 0


@pytest.mark.parametrize("extra", [1, 2, 96, HISTORY_ROWS_MAX + 7])
def test_a_longer_thread_is_answered_with_its_newest_rows_and_the_count_left_out(client, extra):
    agent_id = make_active_agent(name=f"hist-long-{extra}")
    wanted = _thread(agent_id, HISTORY_ROWS_MAX + extra)
    body = _history(client, agent_id)
    got = [(m["role"], m["text"]) for m in body["messages"]]
    assert len(got) == HISTORY_ROWS_MAX
    assert got[-1] == wanted[-1], "the latest row of the conversation must be in its history"
    assert got == wanted[-HISTORY_ROWS_MAX:]  # the newest rows, in replay order
    assert body["omitted"] == extra


def test_the_count_is_of_this_conversation_only(client):
    """Rows of another conversation of the same agent are neither returned nor counted."""
    agent_id = make_active_agent(name="hist-two")
    _thread(agent_id, HISTORY_ROWS_MAX + 40, sid="o" * 40)
    wanted = _thread(agent_id, 6)
    body = _history(client, agent_id)
    assert [(m["role"], m["text"]) for m in body["messages"]] == wanted
    assert body["omitted"] == 0
