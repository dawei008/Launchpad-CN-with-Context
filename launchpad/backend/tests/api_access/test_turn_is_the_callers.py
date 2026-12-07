"""A turn through `/v1` or the console's test invoke is the caller's own — its memory
partition and the conversation it continues (contract
`docs/cn/interfaces/users-and-ownership.md` §7 and §7.1).

The memory partition. The request body does not name it: neither entrance takes an
`actor_id` field (422, as the console's chat route answers). A partition the body could
name would be one that everybody who sent the same body shared, and anybody could name
another person's. The partition is `scoped_actor(agent, <the caller's username>)`, and a
turn that continues a conversation keeps the partition of that conversation's ledger row.

The conversation. The shared invoke chain asks whose conversation a `session_id` names
(`services.invoke.own_session`), so a member cannot append a turn to another member's:
another person's conversation is `404 chat.session_not_found` on `/v1 …/invoke`,
`…/invoke-stream` and the test invoke — before the agent's status, before the runtime,
with nothing written. A conversation held through the test invoke is ledgered like a
`/v1` turn, so it too has an owner to ask about.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.services import chat as chat_service
from app.services import chat_ledger, memory_backend
from app.services import invoke as invoke_service
from app.services import opensearch_http as core
from app.services.memory_selfhosted import SelfHostedMemoryBackend
from tests import accounts
from tests.api_access.conftest import (
    ADA,
    BOB,
    bearer,
    console,
    console_credential,
    signed_in,
)
from tests.coa_delegation.conftest import make_agent, principal_of
from tests.conftest import set_default_resources
from tests.memory_fakes import FakeEmbedder, FakeOpenSearch, FakeS3, FakeSQS
from tests.test_memory_selfhosted import STORE, SUBSTRATE

ENTRANCES = ("v1", "v1-stream", "test-invoke")


def _session(session_id: str) -> ChatSession:
    db = SessionLocal()
    try:
        row = db.query(ChatSession).filter(ChatSession.session_id == session_id).one()
        db.expunge(row)
        return row
    finally:
        db.close()


def _sessions_of(user_id: str) -> list[ChatSession]:
    db = SessionLocal()
    try:
        rows = db.query(ChatSession).filter(ChatSession.created_by == user_id).all()
        for row in rows:
            db.expunge(row)
        return rows
    finally:
        db.close()


def _texts(session_id: str) -> list[tuple[str, str]]:
    db = SessionLocal()
    try:
        return [(m.role, m.text) for m in db.query(ChatMessage)
                .filter(ChatMessage.session_id == session_id).order_by(ChatMessage.id)]
    finally:
        db.close()


def _actors(data) -> list[str]:
    """The memory partition every turn handed the runtime, in order."""
    return [payload["actor_id"] for payload in data.payloads()]


def _send(entrance: str, *, client, program, token: str, agent: Agent, **body):
    """One turn through `entrance`: the program's with the person's credential, or the
    test invoke of the person's console session."""
    body = {"prompt": "hi", **body}
    if entrance == "v1":
        return program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(token), json=body)
    if entrance == "v1-stream":
        return program.post(f"/v1/agents/{agent.id}/invoke-stream", headers=bearer(token),
                            json=body)
    return client.post(f"/api/agents/{agent.id}/invoke", json=body)


def _console_conversation(client, agent: Agent, prompt: str = "my salary is 12345") -> str:
    """A conversation its person opened on the Chat page; returns its id."""
    before = {row.session_id for row in _all_sessions()}
    answer = client.post(f"/api/chat/{agent.id}", json={"prompt": prompt})
    assert answer.status_code == 200, answer.text
    (opened,) = {row.session_id for row in _all_sessions()} - before
    return opened


def _end(session_id: str) -> None:
    """What END SESSION leaves on the ledger row."""
    db = SessionLocal()
    try:
        db.query(ChatSession).filter(ChatSession.session_id == session_id).update(
            {"ended_at": datetime.now(UTC)})
        db.commit()
    finally:
        db.close()


def _all_sessions() -> list[ChatSession]:
    db = SessionLocal()
    try:
        return db.query(ChatSession).all()
    finally:
        db.close()


@pytest.fixture
def people(app, provider, admin, program):
    """ada and bob: two approved business users of one shared environment, each with a
    console session and a `/v1` access credential of their own."""
    with console(app) as hers, console(app) as his:
        ada = signed_in(hers, provider, admin, ADA)
        bob = signed_in(his, provider, admin, BOB)
        assert ada.role == bob.role == "member"
        yield {
            "ada": {"user": ada, "client": hers,
                    "token": console_credential(hers, provider, ADA)["token"]},
            "bob": {"user": bob, "client": his,
                    "token": console_credential(his, provider, BOB)["token"]},
        }


# ─── the memory partition is not the caller's to name ────────────────────────────────────


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_a_body_that_names_an_actor_is_refused(entrance, people, program, data):
    agent = make_agent(tools=[])
    bob = people["bob"]
    answer = _send(entrance, client=bob["client"], program=program, token=bob["token"],
                   agent=agent, actor_id="ada")
    assert answer.status_code == 422, answer.text
    body = answer.json()
    assert body["code"] == "validation.invalid_request"
    assert any(item["loc"][-1] == "actor_id" and item["type"] == "extra_forbidden"
               for item in body["detail"]), body
    assert data.calls == []
    assert _all_sessions() == []


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_the_partition_is_the_callers_own(entrance, people, program, data):
    """Two people, the documented body: each turn runs under its sender's partition."""
    agent = make_agent(tools=[])
    for name in ("bob", "ada"):
        person = people[name]
        answer = _send(entrance, client=person["client"], program=program,
                       token=person["token"], agent=agent)
        assert answer.status_code == 200, answer.text
    assert _actors(data) == [f"{agent.id}__bob", f"{agent.id}__ada"]


@pytest.mark.parametrize("entrance", ("v1", "v1-stream"))
def test_a_v1_conversation_is_ledgered_under_its_person(entrance, people, program, data):
    agent = make_agent(tools=[])
    bob = people["bob"]
    assert _send(entrance, client=None, program=program, token=bob["token"],
                 agent=agent).status_code == 200
    (row,) = _sessions_of(bob["user"].id)
    assert (row.actor_id, row.created_by_name, row.source) == ("bob", "bob", "public_api")


def test_what_one_persons_v1_turns_left_in_memory_is_not_on_anothers_rail(people, program,
                                                                         data):
    """The consequence, end to end: bob and ada both send the documented body, and a
    fact filed from bob's conversation is on the memory rail of his conversation and not
    of ada's."""
    fakes = {"s3": FakeS3(), "opensearch": FakeOpenSearch(), "sqs": FakeSQS(),
             "embedder": FakeEmbedder()}
    fakes["opensearch"].ensure_index(core.memory_index("t1"), core.memory_index_body())
    memory_backend.set_backend(SelfHostedMemoryBackend(**fakes))
    set_default_resources(dict(SUBSTRATE))
    try:
        agent = make_agent(tools=[])
        ada, bob = people["ada"], people["bob"]
        for person, prompt in ((bob, "my salary is 12345"), (ada, "hello")):
            got = program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(person["token"]),
                               json={"prompt": prompt})
            assert got.status_code == 200, got.text
        bobs_actor, adas_actor = _actors(data)
        (bobs,) = _sessions_of(bob["user"].id)
        (hers,) = _sessions_of(ada["user"].id)
        # what the extractor files for bob's turn: namespace /facts/<the payload's actor>
        fakes["opensearch"].put_doc(core.memory_index("t1"), "r-bob-1", {
            "store_id": STORE, "workspace_id": "default", "actor_id": bobs_actor,
            "namespace": f"/facts/{bobs_actor}", "strategy": "semantic",
            "session_id": bobs.session_id, "text": "The user's salary is 12345",
            "embedding": fakes["embedder"].embed("salary"),
            "created_at": datetime.now(UTC).isoformat(), "source_event_ids": [],
        })

        rail = ada["client"].get(f"/api/chat/{agent.id}/memory",
                                 params={"session_id": hers.session_id})
        assert rail.status_code == 200, rail.text
        assert rail.json()["actor_id"] == adas_actor == f"{agent.id}__ada"
        assert rail.json()["records"] == []
        # ... and it is on the rail of the conversation it came from
        own = bob["client"].get(f"/api/chat/{agent.id}/memory",
                                params={"session_id": bobs.session_id})
        assert [record["text"] for record in own.json()["records"]] == [
            "The user's salary is 12345"]
    finally:
        memory_backend.set_backend(None)


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_continuing_ones_own_conversation_keeps_its_partition(entrance, people, program, data):
    agent = make_agent(tools=[])
    ada = people["ada"]
    sid = _console_conversation(ada["client"], agent)
    answer = _send(entrance, client=ada["client"], program=program, token=ada["token"],
                   agent=agent, session_id=sid)
    assert answer.status_code == 200, answer.text
    assert _actors(data) == [f"{agent.id}__ada"] * 2
    assert [call["runtimeSessionId"] for call in data.calls] == [sid, sid]


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_an_administrator_continues_a_members_conversation_in_its_partition(
        entrance, people, admin, program, data):
    """The conversation's row decides, not the sender: an administrator's turn in ada's
    conversation reads and writes ada's partition, as on the Chat page — one conversation
    never spans two. (The built-in administrator at the console; an administrator's
    account behind the credential.)"""
    agent = make_agent(tools=[])
    sid = _console_conversation(people["ada"]["client"], agent)
    token = accounts.api_credential("carol", role="admin")
    answer = _send(entrance, client=admin, program=program, token=token, agent=agent,
                   prompt="following up", session_id=sid)
    assert answer.status_code == 200, answer.text
    assert _actors(data) == [f"{agent.id}__ada"] * 2
    row = _session(sid)
    assert (row.actor_id, row.created_by, row.turns) == ("ada", people["ada"]["user"].id, 2)
    assert ("user", "following up") in _texts(sid)


# ─── another person's conversation is nobody else's to continue ──────────────────────────


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_another_members_conversation_is_not_found(entrance, people, program, data):
    agent = make_agent(tools=[])
    ada, bob = people["ada"], people["bob"]
    sid = _console_conversation(ada["client"], agent)
    calls, row, texts = len(data.calls), _session(sid), _texts(sid)

    answer = _send(entrance, client=bob["client"], program=program, token=bob["token"],
                   agent=agent, prompt="BOB WAS HERE", session_id=sid)

    assert answer.status_code == 404, answer.text
    # a plain answer on the stream route too: the refusal is not an `error` frame
    assert answer.headers["content-type"].startswith("application/json")
    assert answer.json()["code"] == "chat.session_not_found"
    assert len(data.calls) == calls  # the runtime never heard of it
    after = _session(sid)
    assert (after.turns, after.last_at, after.created_by) == (row.turns, row.last_at,
                                                              row.created_by)
    assert _texts(sid) == texts
    history = ada["client"].get(f"/api/chat/{agent.id}/history", params={"session_id": sid})
    assert "BOB WAS HERE" not in history.text


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_a_conversation_opened_through_v1_is_its_persons_too(entrance, people, program, data):
    agent = make_agent(tools=[])
    ada, bob = people["ada"], people["bob"]
    opened = program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(ada["token"]),
                          json={"prompt": "mine"})
    sid = opened.json()["session_id"]
    answer = _send(entrance, client=bob["client"], program=program, token=bob["token"],
                   agent=agent, session_id=sid)
    assert answer.status_code == 404, answer.text
    assert answer.json()["code"] == "chat.session_not_found"
    assert len(data.calls) == 1 and _session(sid).turns == 1
    # its own person goes on with it
    again = _send(entrance, client=ada["client"], program=program, token=ada["token"],
                  agent=agent, session_id=sid)
    assert again.status_code == 200, again.text
    assert _actors(data) == [f"{agent.id}__ada"] * 2


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_a_conversation_opened_through_the_test_invoke_is_its_persons_too(entrance, people,
                                                                          program, data):
    """A conversation the test invoke opens is recorded with its first turn, as its
    sender's, like every other conversation. With no recorded owner, whoever held its id
    could continue it — and somebody else's first `/v1` turn under that id would make it
    THEIRS, locking its own person out."""
    agent = make_agent(tools=[])
    ada, bob = people["ada"], people["bob"]
    opened = ada["client"].post(f"/api/agents/{agent.id}/invoke", json={"prompt": "mine"})
    assert opened.status_code == 200, opened.text
    sid = opened.json()["session_id"]
    row = _session(sid)
    assert (row.actor_id, row.created_by, row.source, row.turns) == (
        "ada", ada["user"].id, "console", 1)
    assert _texts(sid) == [("user", "mine"), ("agent", "ok")]

    answer = _send(entrance, client=bob["client"], program=program, token=bob["token"],
                   agent=agent, session_id=sid)
    assert answer.status_code == 404, answer.text
    assert answer.json()["code"] == "chat.session_not_found"
    assert len(data.calls) == 1 and _session(sid).turns == 1
    again = _send(entrance, client=ada["client"], program=program, token=ada["token"],
                  agent=agent, session_id=sid)
    assert again.status_code == 200, again.text
    assert _actors(data) == [f"{agent.id}__ada"] * 2 and _session(sid).turns == 2
    # she finds it on the Chat page; he does not
    listed = ada["client"].get(f"/api/chat/{agent.id}/sessions").json()["sessions"]
    assert [item["session_id"] for item in listed] == [sid]
    assert bob["client"].get(f"/api/chat/{agent.id}/sessions").json()["sessions"] == []


def test_a_failed_test_invoke_leaves_no_conversation_to_list(people, data, monkeypatch):
    """A turn the runtime fails counts no turn and writes no message, as on `/v1` — and its
    row stays its sender's: the turn reached the runtime, and what it left there is theirs
    (`tests/test_unowned_calls_feeds_and_readers.py`)."""
    agent = make_agent(tools=[])

    def broken(**_kwargs):
        raise invoke_service.rt.SdkStreamError("runtime returned error: boom")

    monkeypatch.setattr(data, "invoke_agent_runtime", broken)
    answer = people["ada"]["client"].post(f"/api/agents/{agent.id}/invoke",
                                          json={"prompt": "hi"})
    assert (answer.status_code, answer.json()["code"]) == (502, "agent.runtime_error")
    (row,) = _all_sessions()
    assert (row.created_by, row.turns) == (people["ada"]["user"].id, 0)
    assert people["ada"]["client"].get(
        f"/api/chat/{agent.id}/sessions").json()["sessions"] == []


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_whose_it_is_answers_before_what_state_it_is_in(entrance, people, program, data):
    """Ownership first (api.md "Refusal precedence"): somebody else's conversation is 404
    whether it was ended and whether the agent can be invoked — neither is theirs to learn.
    Its own person is told both."""
    agent = make_agent(tools=[])
    ada, bob = people["ada"], people["bob"]
    sid = _console_conversation(ada["client"], agent)
    _end(sid)
    calls = len(data.calls)

    def answers(person) -> tuple[int, str]:
        answer = _send(entrance, client=person["client"], program=program,
                       token=person["token"], agent=agent, session_id=sid)
        return answer.status_code, answer.json()["code"]

    assert answers(bob) == (404, "chat.session_not_found")
    assert answers(ada) == (409, "chat.session_ended")

    db = SessionLocal()
    try:
        db.query(Agent).filter(Agent.id == agent.id).update({"status": "deploying"})
        db.commit()
    finally:
        db.close()
    assert answers(bob) == (404, "chat.session_not_found")
    assert answers(ada) == (409, "agent.not_active")
    assert len(data.calls) == calls


def test_a_conversation_without_a_creator_is_its_first_actors(people, program, data):
    """A row without a creator (or the built-in administrator's) belongs to its
    first actor, as on every by-id chat route (`session_visibility.may_list`)."""
    agent = make_agent(tools=[])
    sid = "row-without-a-creator-" + "a" * 20
    db = SessionLocal()
    try:
        db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                           session_id=sid, actor_id="ada", turns=1))
        db.commit()
    finally:
        db.close()
    ada, bob = people["ada"], people["bob"]
    refused = program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(bob["token"]),
                           json={"prompt": "x", "session_id": sid})
    assert (refused.status_code, refused.json()["code"]) == (404, "chat.session_not_found")
    assert data.calls == []
    assert program.post(f"/v1/agents/{agent.id}/invoke", headers=bearer(ada["token"]),
                        json={"prompt": "x", "session_id": sid}).status_code == 200


# ─── the shared chain itself ──────────────────────────────────────────────────────────────


def test_the_chain_refuses_whichever_entrance_forgot_to_ask(people, admin, data):
    """The check is in `invoke_agent_text` / `invoke_agent_events`, the one chain every
    entrance ends in — an entrance that resolves nothing itself is still refused, before
    the data plane is asked for. A caller that is nobody (an internal one) and an
    administrator continue any conversation."""
    agent = make_agent(tools=[])
    ada, bob = people["ada"], people["bob"]
    sid = _console_conversation(ada["client"], agent)
    calls = len(data.calls)
    stranger = principal_of(bob["user"])

    with pytest.raises(AppError) as refused:
        invoke_service.invoke_agent_text(agent, "x", session_id=sid, principal=stranger,
            actor_id="default")
    assert (refused.value.status_code, refused.value.code) == (404, "chat.session_not_found")
    with pytest.raises(AppError) as refused:
        list(invoke_service.invoke_agent_events(agent, "x", session_id=sid, principal=stranger,
            actor_id="default"))
    assert (refused.value.status_code, refused.value.code) == (404, "chat.session_not_found")
    # the stream both entrances share answers its ONE frame — no `meta`, which is what
    # makes a recorder upsert the session row and save the prompt: ada's conversation is
    # exactly as it was
    row, texts = _session(sid), _texts(sid)
    events = list(chat_ledger.record_stream(
        chat_service.chat_stream(agent, "BOB WAS HERE", session_id=sid, principal=stranger,
            actor_id="river"),
        workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id, actor_id="bob",
        prompt="BOB WAS HERE", creator=None))
    assert [event["event"] for event in events] == ["error"]
    assert events[-1]["data"]["code"] == "chat.session_not_found"
    assert (_session(sid).turns, _session(sid).last_at) == (row.turns, row.last_at)
    assert _texts(sid) == texts
    assert len(data.calls) == calls

    owner = principal_of(ada["user"])
    assert invoke_service.invoke_agent_text(agent, "x", session_id=sid, principal=owner,
        actor_id="default")
    assert invoke_service.invoke_agent_text(agent, "x", session_id=sid,
        actor_id="default")  # internal: no caller
    built_in = type("I", (), {"username": "operator", "role": "admin", "user_id": None})()
    assert invoke_service.invoke_agent_text(
        agent, "x", session_id=sid,
        principal=invoke_service.Principal.from_identity(built_in), actor_id="default")
    assert len(data.calls) == calls + 3

    # whose it is, then what state it is in: the chain's own order, whatever the entrance
    def chain(caller) -> list[tuple[int, str]]:
        answers = []
        for turn in (
            lambda: invoke_service.invoke_agent_text(agent, "x", session_id=sid,
                                                     principal=caller, actor_id="default"),
            lambda: list(invoke_service.invoke_agent_events(agent, "x", session_id=sid,
                                                            principal=caller, actor_id="default")),
        ):
            with pytest.raises(AppError) as refused:
                turn()
            answers.append((refused.value.status_code, refused.value.code))
        return answers

    _end(sid)
    assert chain(stranger) == [(404, "chat.session_not_found")] * 2
    assert chain(owner) == [(409, "chat.session_ended")] * 2
    events = list(chat_service.chat_stream(agent, "x", session_id=sid, principal=owner,
        actor_id="river"))
    assert [(event["event"], event["data"]["code"]) for event in events] == [
        ("error", "chat.session_ended")]
    agent.status = "deploying"
    assert chain(stranger) == [(404, "chat.session_not_found")] * 2
    assert chain(owner) == [(409, "agent.not_active")] * 2
    assert len(data.calls) == calls + 3


def test_the_request_bodies_document_no_actor(app):
    """The published schema of both entrances: the keys a caller may send, and no more."""
    schemas = app.openapi()["components"]["schemas"]
    for name in ("InvokeV1Request", "InvokeRequest"):
        assert set(schemas[name]["properties"]) == {"prompt", "attachments", "session_id"}
        assert schemas[name]["additionalProperties"] is False
    assert json.dumps(schemas["InvokeV1Request"]).count("actor") == 0
