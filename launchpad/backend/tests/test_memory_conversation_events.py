"""`GET /api/memory/events` answers for the id the console knows a conversation by.

The Chat page links a conversation into the Memory page
(`?tab=short-term&actor=…&session=<the conversation's id>`). With the principal carrier on,
a conversation's turns run in derived per-principal runtime sessions (`lpp-…`), so its
events are stored under THOSE ids: a read of the conversation's own id alone would answer
"this session has no events" for a conversation that has some.

The read takes the conversation's id and reads the conversation's own id and then its
derived sessions, in order. Whose conversation it is stays the one rule of
`services/session_visibility.py`: another member's — by its own id or a derived one — is
`404 memory.actor_not_found` before the store is asked.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.core.db import SessionLocal
from app.models.ledger import ChatSession
from app.models.policy import PolicyRuntimeSession
from app.services import memory_backend as mb
from tests import test_visibility as tv
from tests.test_agent_visibility import _agent
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin = tv.app, tv.admin

CONV = "sess-ada-conversation-0001"      # ada's conversation, as the Chat page knows it
LPP_ADA = "lpp-ada-0000000000000000000001"   # … her turns ran here
LPP_ROOT = "lpp-root-000000000000000000001"  # … and a turn an administrator added, here
PLAIN = "sess-ada-without-the-carrier"    # a conversation whose turns ran without the carrier
ROOT_CONV = "sess-root-conversation-0001"    # the built-in administrator's own conversation
LPP_ROOT_OWN = "lpp-root-own-00000000000000001"
OTHER_AGENT_LPP = "lpp-ada-other-agent-0000000001"  # the same conversation id under another agent
SAID = "my favourite colour is teal"


def _derived(agent: str, conversation: str, principal: str, runtime: str) -> None:
    with SessionLocal() as db:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=conversation,
                                    principal=principal, runtime_session_id=runtime))
        db.commit()


@pytest.fixture
def world(monkeypatch, app, admin):
    ada_id, ada = _person(app, "ada", permissions={"memory.manage": True})
    _bob_id, bob = _person(app, "bob", permissions={"memory.manage": True})
    _carol_id, carol = _person(app, "carol", role="admin")
    agent, other_agent = _agent("memory-agent", None), _agent("another-agent", None)
    for sid, actor, creator in ((CONV, "ada", ada_id), (PLAIN, "ada", ada_id),
                                (ROOT_CONV, "local-admin", None)):
        _add(ChatSession(agent_id=agent, session_id=sid, actor_id=actor, created_by=creator,
                         created_by_name=actor, turns=1))
    _derived(agent, CONV, "user:ada", LPP_ADA)
    _derived(agent, CONV, "admin:local-admin", LPP_ROOT)
    _derived(agent, ROOT_CONV, "admin:local-admin", LPP_ROOT_OWN)
    _derived(other_agent, CONV, "user:ada", OTHER_AGENT_LPP)
    ada_actor, root_actor = mb.scoped_actor(agent, "ada"), mb.scoped_actor(agent, "local-admin")
    # what the store holds: (actor, session) → event texts, two to a page
    stored: dict[tuple[str, str], list[str]] = {
        (ada_actor, LPP_ADA): [f"{SAID} (1)", f"{SAID} (2)", f"{SAID} (3)"],
        (ada_actor, LPP_ROOT): ["an administrator's turn in ada's conversation"],
        (ada_actor, PLAIN): ["said without the carrier"],
        (root_actor, LPP_ROOT_OWN): ["the administrator said one sentence"],
        (ada_actor, OTHER_AGENT_LPP): ["must never be read: another agent's session"],
    }
    asked: list[tuple[str, str, str | None]] = []

    def list_events(_ws, actor, session, include_payloads=True, next_token=None,
                    max_results=None):
        asked.append((actor, session, next_token))
        texts = stored.get((actor, session), [])
        start = int(next_token or 0)
        size = max_results or 2
        return {"items": [{"event_id": f"{session}:{i}", "text": text}
                          for i, text in enumerate(texts[start:start + size], start)],
                "next_token": str(start + size) if start + size < len(texts) else None}

    monkeypatch.setattr(mb, "get_backend", lambda: SimpleNamespace(list_events=list_events))
    return SimpleNamespace(agent=agent, ada=ada, bob=bob, carol=carol, admin=admin, asked=asked,
                           ada_actor=ada_actor, root_actor=root_actor,
                           bob_actor=mb.scoped_actor(agent, "bob"))


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


def _read(client, actor: str, session: str, **params: Any):
    return client.get("/api/memory/events", params={"actor_id": actor, "session_id": session,
                                                    **params})


def _all_pages(client, actor: str, session: str) -> tuple[list[str], list[str | None]]:
    """Every event text of the read, following `next_token`, and the tokens it was given."""
    texts: list[str] = []
    tokens: list[str | None] = []
    token: str | None = None
    for _ in range(10):
        res = _read(client, actor, session, **({"next_token": token} if token else {}))
        assert res.status_code == 200, res.text
        body = res.json()
        texts += [item["text"] for item in body["items"]]
        token = body["next_token"]
        tokens.append(token)
        if token is None:
            return texts, tokens
    raise AssertionError("the read never ended")


def test_the_built_in_administrators_conversation_has_its_events_under_its_own_id(world, mode):
    """The case as the Chat page links it."""
    res = _read(world.admin, world.root_actor, ROOT_CONV)
    assert res.status_code == 200, res.text
    assert [item["text"] for item in res.json()["items"]] == [
        "the administrator said one sentence"]
    assert res.json()["next_token"] is None
    # the conversation's own id was asked first (turns that ran without the carrier live there)
    assert [(a, s) for a, s, _t in world.asked] == [
        (world.root_actor, ROOT_CONV), (world.root_actor, LPP_ROOT_OWN)]


def test_a_members_conversation_reads_through_every_runtime_session_it_ran_in(world, mode):
    texts, tokens = _all_pages(world.ada, world.ada_actor, CONV)
    assert texts == [f"{SAID} (1)", f"{SAID} (2)", f"{SAID} (3)",
                     "an administrator's turn in ada's conversation"]
    # a page never mixes two sessions; the token says where the next one continues
    assert tokens == ["src:1:2", "src:2:", None]
    # only this agent's derived sessions: the same conversation id under another agent is
    # another conversation
    assert OTHER_AGENT_LPP not in {s for _a, s, _t in world.asked}
    # an administrator reads the same, with the member's actor
    for client in (world.carol, world.admin):
        assert _all_pages(client, world.ada_actor, CONV)[0] == texts


def test_a_derived_session_asked_for_by_itself_reads_that_one_session(world, mode):
    """What the Memory page's own session list links to: that one session, on the store's
    own tokens."""
    world.asked.clear()
    texts, tokens = _all_pages(world.ada, world.ada_actor, LPP_ADA)
    assert texts == [f"{SAID} (1)", f"{SAID} (2)", f"{SAID} (3)"]
    assert tokens == ["2", None]  # the store's own token, untouched
    assert world.asked == [(world.ada_actor, LPP_ADA, None), (world.ada_actor, LPP_ADA, "2")]


def test_a_conversation_without_derived_sessions_is_read_from_its_one_session(world, mode):
    world.asked.clear()
    res = _read(world.ada, world.ada_actor, PLAIN, next_token="0", max_results=1)
    assert res.status_code == 200, res.text
    assert res.json() == {"items": [{"event_id": f"{PLAIN}:0", "text": "said without the carrier"}],
                          "next_token": None}
    assert world.asked == [(world.ada_actor, PLAIN, "0")]


def test_a_token_from_before_the_conversation_gained_a_derived_session_still_reads(world):
    """A plain store token belongs to the first session — the conversation's own id."""
    res = _read(world.ada, world.ada_actor, CONV, next_token="0")
    assert res.status_code == 200, res.text
    # nothing under the conversation's own id from position 0: the read moves on
    assert [item["text"] for item in res.json()["items"]] == [f"{SAID} (1)", f"{SAID} (2)"]
    # a chained token that names no session of this read is refused, and never reaches
    # the store
    world.asked.clear()
    for token in ("src:9:x", "src:x:2", "src:"):
        res = _read(world.ada, world.ada_actor, CONV, next_token=token)
        assert res.status_code == 400 and res.json()["code"] == "memory.invalid_page_token"
    assert world.asked == []


def test_another_members_conversation_stays_closed_by_either_id(world, mode):
    """The privacy rule is the same one: bob reads none of ada's conversation — not with
    her actor, not with his own, not by the conversation's id, not by a derived one — and
    the store is never asked."""
    world.asked.clear()
    for actor in (world.ada_actor, world.bob_actor):
        for session in (CONV, LPP_ADA, LPP_ROOT, ROOT_CONV, LPP_ROOT_OWN):
            res = _read(world.bob, actor, session)
            assert res.status_code == 404, (actor, session, res.text)
            assert res.json()["code"] == "memory.actor_not_found"
            assert SAID not in res.text
    assert world.asked == []
    # a member does not read the administrator's turn through the administrator's actor
    res = _read(world.ada, world.root_actor, CONV)
    assert res.status_code == 404 and world.asked == []
    # … and their own conversation with their own actor is theirs
    assert _read(world.ada, world.ada_actor, CONV).status_code == 200
