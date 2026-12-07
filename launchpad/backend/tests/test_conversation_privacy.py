"""A member's conversation is read by the member who opened it and by an administrator —
in a `shared` workspace as in an `isolated` one.

The observability routes answer with a conversation as well — the session with its
transcript, the transcript alone, one trace with its spans — and the Chat page's trace rail
hands out its trace ids. A predicate asked under `isolated` only would let member B (no
permission, no group) of a `shared` workspace read member A's conversation there while the
chat routes themselves answer 404.

The rule (one predicate, `session_visibility.hidden_session_ids`, asked in both modes):

* what was said, answered, given to a tool and returned by it — anything a session id or a
  trace id resolves to — is its opener's and an administrator's. By id: the route's 404
  (never 403: an id is not probeable). Lists: the row is absent.
* the routes that read other people's activity ask for the permission their sidebar entry
  asks for (`route_policy.OBSERVABILITY_READ` / `MEMORY_READ` / `EVALUATION_READ`): a
  business user is refused by the route. Holding the permission opens the route, not
  another member's conversation.
* turning a conversation into evaluation data is reading it: a member's dataset-from-
  sessions and pipeline runs skip the conversations they did not open.
* callers that are not a person at a console page are not filtered here: the evaluation
  worker and the background readers call the services (`Viewer.ALL`, no guard), `/v1` has
  no read route, the built-in administrator is an administrator.

The matrix: {shared, isolated} × {the opener (a builder), the opener when a business user,
another business user, a member with `agents.deploy`, a member with `eval.run`, an
administrator account, the built-in administrator} × every route that answers with the words
of a conversation.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.evaluation.pipeline_routers as pipeline_routers
import app.routers.observability as obs_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation.models import EvalDataset, EvalPipeline
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.models.policy import PolicyRuntimeSession
from app.services import aws_clients, session_visibility
from app.services import memory_backend as mb
from app.services import observability as obs
from app.services import users as users_service
from app.services.workspace import context_for_workspace
from tests import accounts
from tests import test_visibility as tv
from tests.test_agent_visibility import _agent
from tests.test_visibility import PEER, _add, _isolate

app, admin = tv.app, tv.admin

# what the conversation says
ASKED = "my favourite colour is teal"
ANSWERED = "noted: teal it is"
TOOL_IO = "lookup(colour='teal') -> swatch #008080"
WORDS = (ASKED, ANSWERED, TOOL_IO, "teal")

SID = "sess-ada-conv-0001"          # ada's console conversation
DERIVED = "lpp-ada-conv-derived-01"  # its per-principal runtime session
BEA_SID = "sess-bea-own-0001"       # a business user's own conversation
V1_SID = "sess-ada-v1-0001"         # a conversation ada's /v1 key opened
EXTERNAL = "sess-external-0001"     # no ledger row: an external caller of the runtime
ROOT_SID = "sess-root-conv-0001"    # the built-in administrator's: its row has no creator
BLANK_SID = "sess-blank-zed-0001"      # a row with no creator, somebody else's
BLANK_DEV_SID = "sess-blank-dev-0001"  # … and one whose first actor is dev
ELSEWHERE = "sess-zed-elsewhere-01"  # a conversation in ANOTHER workspace
TRACE = "a" * 32                    # one trace of SID
BEA_TRACE = "b" * 32
SERVICE = "legacy_agent.DEFAULT"


def _person(app, username: str, *, role: str = "member",
            permissions: dict[str, bool] | None = accounts.BUSINESS) -> tuple[str, TestClient]:
    """An approved account with exactly `permissions` (None = the product's default: a
    business user) and a signed-in client."""
    client = TestClient(app, client=PEER)
    accounts.first_sign_in(username)
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        user.status = users_service.STATUS_ACTIVE
        user.role = role
        user.expires_at = datetime.now(UTC) + timedelta(days=7)
        user.permissions = dict(permissions) if permissions is not None else None
        users_service.set_workspace_grants(db, user, [DEFAULT_WORKSPACE_ID])
        db.commit()
        user_id = user.id
    finally:
        db.close()
    accounts.sign_in(client, username)
    return user_id, client


def _transcript(session_id: str) -> dict[str, Any]:
    # each conversation says it in its own words, so a dataset keeps one item per session
    return {"available": True, "session_id": session_id, "turns": [
        {"role": "user", "text": f"{ASKED} ({session_id})"},
        {"role": "assistant", "text": ANSWERED}]}


def made_by(world, user_id: str | None) -> None:
    """The world's agent has no creator (everybody sees it, nobody owns it); a test about
    what an agent's OWNER reads gives it one."""
    db = SessionLocal()
    try:
        db.get(Agent, world.agent).created_by = user_id
        db.commit()
    finally:
        db.close()


def _session_of(trace_id: str) -> str:
    return {TRACE: SID, BEA_TRACE: BEA_SID}[trace_id]


@pytest.fixture
def world(monkeypatch, app, admin):
    """One agent everybody may see; ada (a builder) talked to it, so did bea (a business
    user) and ada's /v1 key; an external caller left a session no ledger row claims."""
    ada_id, ada = _person(app, "ada", permissions=accounts.BUILDER)
    bea_id, bea = _person(app, "bea")
    _bob_id, bob = _person(app, "bob")
    _dev_id, dev = _person(app, "dev", permissions={"agents.deploy": True})
    _eva_id, eva = _person(app, "eva", permissions={"eval.run": True})
    _carol_id, carol = _person(app, "carol", role="admin")
    agent = _agent("legacy-agent", None)

    def conversation(session_id: str, actor: str, created_by: str) -> None:
        _add(ChatSession(agent_id=agent, session_id=session_id, actor_id=actor,
                         created_by=created_by, created_by_name=actor, turns=1))
        _add(ChatMessage(agent_id=agent, session_id=session_id, role="user", text=ASKED))

    conversation(SID, "ada", ada_id)
    conversation(BEA_SID, "bea", bea_id)
    conversation(V1_SID, "ada", ada_id)  # what `/v1` writes: the credential's account owns it
    db = SessionLocal()
    try:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=SID, principal="user:ada",
                                    runtime_session_id=DERIVED))
        db.commit()
    finally:
        db.close()

    rows = [
        {"trace_id": TRACE, "service": SERVICE, "agent": "legacy-agent", "session_id": SID,
         "status": "ok"},
        {"trace_id": BEA_TRACE, "service": SERVICE, "agent": "legacy-agent",
         "session_id": BEA_SID, "status": "ok"},
        {"trace_id": "c" * 32, "service": SERVICE, "agent": "legacy-agent",
         "session_id": V1_SID, "status": "ok"},
        {"trace_id": "d" * 32, "service": SERVICE, "agent": "legacy-agent",
         "session_id": DERIVED, "status": "ok"},
        {"trace_id": "e" * 32, "service": SERVICE, "agent": "legacy-agent",
         "session_id": EXTERNAL, "status": "ok"},
    ]
    remote: list[Any] = []  # every question put to the telemetry store, in order
    read: list[tuple[str, str]] = []  # every conversation a content reader was asked for

    def insights(queries, *args, **kwargs):
        remote.append(queries)
        return {key: [{"service": SERVICE, "record_count": "1", "attributed_count": "1",
                       "service_count": "1"}] for key in queries}

    def trace_of(trace_id, *args, **kwargs):
        sid = _session_of(trace_id)
        read.append(("trace", sid))
        return {"meta": {"trace_id": trace_id, "service": SERVICE, "session_id": sid,
                         "session_ids": [sid]},
                "spans": [{"span_id": "s1", "name": "chat legacy-agent", "duration_ms": 12,
                           "attributes": {"session.id": sid, "gen_ai.prompt": ASKED,
                                          "gen_ai.completion": ANSWERED, "tool.io": TOOL_IO}}],
                "tree": []}

    def session_of(session_id, *args, **kwargs):
        read.append(("session", session_id))
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"}, "traces": [],
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    monkeypatch.setattr(obs, "list_traces", lambda *a, **k: {"traces": [dict(r) for r in rows]})
    monkeypatch.setattr(obs, "list_sessions",
                        lambda *a, **k: {"sessions": [dict(r) for r in rows]})
    monkeypatch.setattr(obs, "get_session", session_of)
    monkeypatch.setattr(obs, "get_trace", trace_of)
    def transcript_of(session_id, *args, **kwargs):
        read.append(("transcript", session_id))
        return {"session_id": session_id, "transcript": _transcript(session_id)}

    def transcripts_of(sessions, *args, **kwargs):
        read.extend(("preview", s) for s in sessions)
        return {s: _transcript(s) for s in sessions}

    def scored(session_id, *args, **kwargs):
        read.append(("score", session_id))
        return {"session_id": session_id, "scores": [
            {"evaluator": "Builtin.Helpfulness", "value": 1.0,
             "explanation": f"the user said: {ASKED}"}]}

    monkeypatch.setattr(obs, "get_session_transcript", transcript_of)
    monkeypatch.setattr(obs, "session_transcripts", transcripts_of)
    monkeypatch.setattr(obs, "evaluate_session", scored)
    monkeypatch.setattr(obs_router.trace_service, "session_trace", lambda s, ws, **k: {
        "session_id": s, "span_count": 1,
        "spans": [{"trace_id": TRACE if s == SID else BEA_TRACE, "name": "chat",
                   "duration_ms": 12}]})
    monkeypatch.setattr(mb, "get_backend", lambda: SimpleNamespace(
        list_events=lambda *a, **k: {"items": [{"role": "USER", "text": ASKED}],
                                     "next_token": None},
        list_sessions=lambda *a, **k: {"items": [{"session_id": SID}], "next_token": None},
        list_actors=lambda *a, **k: {"items": [
            mb.decode_actor(mb.scoped_actor(agent, human)) for human in ("ada", "bea", "dev")],
            "next_token": None},
        list_records=lambda *a, **k: {"items": [{"text": ASKED}], "next_token": None},
        resolve_namespaces=lambda _ws, actor, *a, **k: [
            {"namespace": f"/facts/{actor}", "strategy_id": "s1", "resolvable": True}],
        search_records=lambda *a, **k: {"items": [{"text": ASKED}]},
    ))
    return SimpleNamespace(
        agent=agent, ada_id=ada_id, bea_id=bea_id, remote=remote, read=read,
        admin=admin, ada=ada, bea=bea, bob=bob, dev=dev, eva=eva, carol=carol,
        ada_actor=mb.scoped_actor(agent, "ada"), bea_actor=mb.scoped_actor(agent, "bea"),
    )


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


# ── the routes that answer with the words of a conversation ──────────────────────────


def _content_routes(session_id: str, trace_id: str, actor: str) -> dict[str, tuple]:
    """name → (method, url[, json]). Each of them, answered 200 to the opener, carries what
    was said (the fixture's stand-ins put the words where the real readers put them)."""
    return {
        "observability: the session": ("GET", f"/api/observability/sessions/{session_id}"),
        "observability: the transcript": (
            "GET", f"/api/observability/sessions/{session_id}/transcript"),
        "observability: one trace": ("GET", f"/api/observability/traces/{trace_id}"),
        "observability: previews": ("POST", "/api/observability/session-previews",
                                    {"sessions": [{"session_id": session_id}]}),
        "observability: score now": (
            "POST", f"/api/observability/sessions/{session_id}/evaluate",
            {"evaluator_ids": ["Builtin.Helpfulness"]}),
        "memory: the events": (
            "GET", f"/api/memory/events?actor_id={actor}&session_id={session_id}"),
        "memory: the records": ("GET", f"/api/memory/records?actor_id={actor}"),
        "memory: a search": ("POST", "/api/memory/records/search",
                             {"query": "colour", "actor_id": actor}),
    }


def _ask(client: TestClient, call: tuple):
    method, url, *body = call
    return client.request(method, url, json=body[0] if body else None)


def _says(response) -> list[str]:
    """The words of the conversation an answer carries."""
    return [word for word in WORDS if word in response.text]


NOT_FOUND = {
    "observability: the session": "observability.session_not_found",
    "observability: the transcript": "observability.session_not_found",
    "observability: one trace": "observability.trace_not_found",
    "observability: score now": "observability.session_not_found",
    "memory: the events": "memory.actor_not_found",
    "memory: the records": "memory.actor_not_found",
    "memory: a search": "memory.actor_not_found",
}


def _refused_by_permission(response) -> bool:
    return response.status_code == 403 and response.json()["code"] == "auth.permission_required"


def _reads_nothing(world, client, *, holds: set[str]) -> None:
    """`client` asks for ada's conversation on every content route and gets none of it: the
    route's permission refusal where it lacks the permission, the route's own not-found
    where it holds one. Never a word; and the telemetry store is asked nothing about a
    session-keyed route (a trace id does not name its conversation, so that one route asks
    where the trace comes from — a provenance aggregate — and reads the trace on the server
    before it can refuse; the answer carries none of it)."""
    routes = _content_routes(SID, TRACE, world.ada_actor)
    asked_before, read_before = len(world.remote), len(world.read)
    for name, call in routes.items():
        response = _ask(client, call)
        assert not _says(response), (name, response.text)
        if name.startswith("memory"):
            permitted = bool(holds & {"memory.manage", "agents.deploy"})
        elif name == "observability: score now":
            permitted = "eval.run" in holds
        else:
            permitted = bool(holds & {"agents.deploy", "eval.run"})
        if not permitted:
            assert _refused_by_permission(response), (name, response.status_code, response.text)
        elif name == "observability: previews":
            assert response.status_code == 200, response.text
            assert response.json()["previews"] == [
                obs.transcript_preview(SID, {"available": False, "reason": "not_found"})]
        else:
            assert response.status_code == 404, (name, response.status_code, response.text)
            assert response.json()["code"] == NOT_FOUND[name], (name, response.text)
    # refused BEFORE the conversation is read, not after: no session-keyed reader was
    # handed its id. A trace id does not name its conversation, so that one document is
    # read on the server and refused for what it turns out to belong to — unanswered.
    by_trace = [("trace", SID)] if holds & {"agents.deploy", "eval.run"} else []
    assert world.read[read_before:] == by_trace, world.read[read_before:]
    asked = world.remote[asked_before:]
    if holds & {"agents.deploy", "eval.run"}:
        assert len(asked) == 1 and list(asked[0]) == ["ownership"], asked
        assert TRACE in asked[0]["ownership"] and SID not in asked[0]["ownership"]
    else:
        assert asked == [], "a caller without the permission reaches no reader"
    # the Chat page's trace rail: every member's route, the caller's own conversations only
    rail = client.get(f"/api/traces/{SID}")
    assert rail.status_code == 404 and rail.json()["code"] == "chat.session_not_found"
    # … and the per-principal runtime session of that conversation is hidden with it
    if holds & {"agents.deploy", "eval.run"}:
        derived = client.get(f"/api/observability/sessions/{DERIVED}")
        assert derived.status_code == 404, derived.text


def _lists(client) -> dict[str, set[str]]:
    out = {}
    for path, key in (("sessions", "sessions"), ("traces", "traces")):
        response = client.get(f"/api/observability/{path}")
        assert response.status_code == 200, response.text
        out[path] = {row["session_id"] for row in response.json()[key]}
    return out


# ── the matrix ───────────────────────────────────────────────────────────────────────


def test_the_opener_reads_their_conversation_everywhere(world, mode):
    """ada opened it and holds the page permissions: every route answers with her words."""
    for name, call in _content_routes(SID, TRACE, world.ada_actor).items():
        response = _ask(world.ada, call)
        assert response.status_code == 200, (name, response.text)
        assert _says(response), (name, response.text)
    rail = world.ada.get(f"/api/traces/{SID}")
    assert rail.status_code == 200 and rail.json()["spans"][0]["trace_id"] == TRACE
    # her lists: her console conversation and the one her /v1 key opened — not bea's, and
    # not the external caller's (nobody's, on an agent she did not make: an
    # administrator's, `tests/test_unowned_calls.py`); the derived runtime session rides
    # with the conversation it belongs to
    assert _lists(world.ada) == {
        "sessions": {SID, V1_SID, DERIVED}, "traces": {SID, V1_SID, DERIVED}}
    by_session = world.ada.get(f"/api/observability/traces?session={SID}").json()
    assert [row["trace_id"] for row in by_session["traces"]] == [TRACE]


def test_a_business_user_reads_their_own_conversation_on_the_chat_page_only(world, mode):
    """bea opened hers and holds no permission: the trace rail of the Chat page answers her;
    the observability and memory pages are not hers to call, even about herself."""
    rail = world.bea.get(f"/api/traces/{BEA_SID}")
    assert rail.status_code == 200 and rail.json()["spans"][0]["trace_id"] == BEA_TRACE
    for name, call in _content_routes(BEA_SID, BEA_TRACE, world.bea_actor).items():
        assert _refused_by_permission(_ask(world.bea, call)), name
    for path in ("sessions", "traces", "dashboard"):
        assert _refused_by_permission(world.bea.get(f"/api/observability/{path}")), path


def test_another_business_user_reads_none_of_it(world, mode):
    """Member B: no permission, no group."""
    _reads_nothing(world, world.bob, holds=set())
    for path in ("sessions", "traces", f"traces?session={SID}"):
        assert _refused_by_permission(world.bob.get(f"/api/observability/{path}")), path


def test_a_member_who_builds_agents_reads_none_of_it(world, mode):
    """`agents.deploy` opens the observability and memory pages — their own activity — not
    what another member said, and not the calls nobody opened on an agent somebody else
    made."""
    _reads_nothing(world, world.dev, holds={"agents.deploy"})
    assert _lists(world.dev) == {"sessions": set(), "traces": set()}
    by_session = world.dev.get(f"/api/observability/traces?session={SID}").json()
    assert by_session["traces"] == [] and by_session["count"] == 0
    # the memory page lists the builder's own actor, not the people who talk to the agents
    actors = world.dev.get("/api/memory/actors")
    assert actors.status_code == 200, actors.text
    assert [a["actor_id"] for a in actors.json()["items"]] == [mb.scoped_actor(world.agent, "dev")]


def test_a_member_who_evaluates_reads_none_of_it(world, mode):
    """`eval.run` opens the observability page and scoring — not another member's words,
    and not through scoring them."""
    _reads_nothing(world, world.eva, holds={"eval.run"})
    assert _lists(world.eva) == {"sessions": set(), "traces": set()}


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_an_administrator_reads_every_conversation(world, mode, who):
    """An administrator account, and the built-in administrator (no `users` row)."""
    client = getattr(world, who)
    for session_id, trace_id, actor in ((SID, TRACE, world.ada_actor),
                                        (BEA_SID, BEA_TRACE, world.bea_actor)):
        for name, call in _content_routes(session_id, trace_id, actor).items():
            response = _ask(client, call)
            assert response.status_code == 200, (who, name, response.text)
            assert _says(response), (who, name)
        assert client.get(f"/api/traces/{session_id}").status_code == 200
    everything = {SID, BEA_SID, V1_SID, DERIVED, EXTERNAL}
    assert _lists(client) == {"sessions": everything, "traces": everything}


def test_a_conversation_opened_through_v1_is_its_key_creators(world, mode):
    """`/v1` has no read route; what it leaves is a ledger conversation owned by the key's
    creator, read like any other: by ada and an administrator, not by another member."""
    assert world.ada.get(f"/api/observability/sessions/{V1_SID}").status_code == 200
    assert world.carol.get(f"/api/observability/sessions/{V1_SID}").status_code == 200
    for client in (world.dev, world.eva):
        response = client.get(f"/api/observability/sessions/{V1_SID}")
        assert response.status_code == 404 and not _says(response), response.text
    for path in ("/v1/agents", f"/v1/agents/{world.agent}/invoke"):
        # the console's session does not open /v1, and /v1 offers nothing to read by id
        assert world.dev.get(path).status_code in {401, 405}, path


def test_a_session_nobody_opened_at_the_console_is_its_agents_owners(world, mode):
    """An external caller's runtime session has no ledger row and no opener: it is the
    agent's creator's and an administrator's (`observability_access.CallRule`) — not every
    member's who holds the page's permission and may see the agent. This agent has no
    creator, so its unowned calls are an administrator's; once it is ada's, hers too."""
    for client in (world.ada, world.dev, world.eva):
        assert EXTERNAL not in _lists(client)["sessions"] | _lists(client)["traces"]
    for client in (world.carol, world.admin):
        assert EXTERNAL in _lists(client)["sessions"]
    made_by(world, world.ada_id)
    assert EXTERNAL in _lists(world.ada)["sessions"]
    for client in (world.dev, world.eva):
        assert EXTERNAL not in _lists(client)["sessions"] | _lists(client)["traces"]
    assert _refused_by_permission(world.bob.get("/api/observability/sessions"))


# ── turning a conversation into evaluation data is reading it ────────────────────────


def _dataset_items(dataset_id: str) -> str:
    db = SessionLocal()
    try:
        return str(db.get(EvalDataset, dataset_id).items)
    finally:
        db.close()


def _from_sessions(client, name: str, *session_ids: str):
    return client.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": list(session_ids), "name": name})


def test_a_member_cannot_turn_another_members_conversation_into_a_dataset(
    world, mode, monkeypatch
):
    read: list[str] = []

    def detail(session_id, *_a):
        read.append(session_id)
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"},
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(pipeline_routers, "_read_session_detail", detail)
    # eva may build datasets; ada's and bea's conversations are skipped and never read
    response = _from_sessions(world.eva, "from-others", SID, BEA_SID)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "dataset.nothing_extracted" and read == []
    assert response.json()["detail"]["skipped"] == [
        {"session_id": SID, "reason": "not_found"},
        {"session_id": BEA_SID, "reason": "not_found"}]
    assert not _says(response)
    db = SessionLocal()
    try:
        assert db.query(EvalDataset).filter(EvalDataset.name == "from-others").count() == 0
    finally:
        db.close()
    # a business user and a builder without `eval.run` do not reach the route
    for client in (world.bob, world.dev):
        assert _refused_by_permission(_from_sessions(client, "nope", SID))
    # the opener builds one from her own; an administrator from anybody's
    own = _from_sessions(world.ada, "from-mine", SID, BEA_SID)
    assert own.status_code == 201 and own.json()["added"] == 1, own.text
    assert own.json()["skipped"] == [{"session_id": BEA_SID, "reason": "not_found"}]
    assert ASKED in _dataset_items(own.json()["dataset"]["id"])
    theirs = _from_sessions(world.carol, "from-everyone", SID, BEA_SID)
    assert theirs.status_code == 201 and theirs.json()["added"] == 2, theirs.text


def test_the_dataset_job_reads_with_the_eyes_of_whoever_started_it(world, mode, monkeypatch):
    """Above the synchronous cap the same request is a job on a worker thread: the caller
    is snapshotted (`session_visibility.reader_of`) and the job re-reads the ledger with it."""
    monkeypatch.setattr(pipeline_routers, "_read_session_detail", lambda s, *_a: {
        "session_id": s, "summary": {"agent": "legacy-agent"}, "transcript": _transcript(s)})
    started: list[str] = []
    monkeypatch.setattr(pipeline_routers, "start_from_sessions_job", started.append)

    def run(client, name: str) -> dict[str, Any]:
        response = client.post("/api/eval/datasets/from-sessions?sync=false", json={
            "session_ids": [SID, BEA_SID], "name": name})
        assert response.status_code == 202, response.text
        pipeline_routers._run_from_sessions_job(started[-1])
        return client.get(f"/api/jobs/{started[-1]}").json()

    # eva's job reads neither conversation: nothing to write, and no word in the job row
    mine = run(world.eva, "job-eva")
    assert mine["status"] == "failed" and "dataset.nothing_extracted" in str(mine), mine
    assert not any(word in str(mine) for word in WORDS)
    for client, name, added in ((world.ada, "job-ada", 1), (world.carol, "job-carol", 2),
                                (world.admin, "job-builtin-admin", 2)):
        job = run(client, name)
        assert job["status"] == "succeeded", job
        assert job["payload"]["result"]["added"] == added, (name, job)


def test_a_job_whose_payload_names_no_reader_reads_no_ledger_conversation(world):
    """A payload with no reader is nobody:
    every conversation somebody opened is another person's."""
    db = SessionLocal()
    try:
        hidden = session_visibility.others_of_reader(db, DEFAULT_WORKSPACE_ID, None)
        assert {SID, BEA_SID, V1_SID, DERIVED} <= hidden and EXTERNAL not in hidden
        assert session_visibility.others_of_reader(
            db, DEFAULT_WORKSPACE_ID, {"admin": True}) == frozenset()
        assert session_visibility.others_of_reader(db, DEFAULT_WORKSPACE_ID, {
            "user_id": world.ada_id, "human_actor": "ada", "admin": False,
        }) == frozenset({BEA_SID})
    finally:
        db.close()


def test_a_members_pipeline_run_skips_the_conversations_they_did_not_open(
    world, mode, monkeypatch
):
    monkeypatch.setattr(pipeline_routers, "_read_session_detail", lambda s, *_a: {
        "session_id": s, "summary": {"agent": "legacy-agent"}, "transcript": _transcript(s)})
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())  # run inline

    def run(client, name: str) -> dict[str, Any]:
        created = client.post("/api/eval/pipelines", json={
            "name": name, "source": {"range": "24h", "max_sessions": 20},
            "output": {"dataset_name": f"{name}-out"}})
        assert created.status_code == 201, created.text
        started = client.post(f"/api/eval/pipelines/{created.json()['id']}/run")
        assert started.status_code == 202, started.text
        db = SessionLocal()
        try:
            return dict(db.get(EvalPipeline, created.json()["id"]).last_run)
        finally:
            db.close()

    # eva's run sees nothing (the external session is nobody's, on an agent she did not
    # make); ada's her own three
    eva = run(world.eva, "pipe-eva")
    assert (eva["error"], eva["scanned"], eva["added"]) == (None, 0, 0), eva
    ada = run(world.ada, "pipe-ada")
    assert (ada["error"], ada["scanned"]) == (None, 3), ada
    everyone = run(world.carol, "pipe-carol")
    assert (everyone["error"], everyone["scanned"]) == (None, 5), everyone


# ── callers that are not a person at a console page ──────────────────────────────────


def test_the_background_readers_are_not_filtered(world, mode, monkeypatch):
    """The evaluation worker, online evaluation and the job threads call the SERVICES with
    `Viewer.ALL` and no guard: the rule lives in the routes (and in the two dataset entry
    points above), so a system task still reads the conversation it was asked to score."""
    monkeypatch.setattr(pipeline_routers, "_read_session_detail", lambda s, *_a: {
        "session_id": s, "summary": {"agent": "legacy-agent"}, "transcript": _transcript(s)})
    db = SessionLocal()
    try:
        scope = pipeline_routers._JobScope(
            id=DEFAULT_WORKSPACE_ID, context=context_for_workspace(DEFAULT_WORKSPACE_ID))
        # the default — no `others` — is what a worker passes
        items, skipped, _timing = pipeline_routers._read_items(
            db, scope, [SID, BEA_SID], "24h", kind="predefined", first_turn_only=False,
            min_input_chars=0)
        assert len(items) == 2 and skipped == []
        # the service readers themselves know no caller: they answer whoever calls them
        assert ASKED in str(obs.get_session(SID, "24h", db, scope.context))
        assert ASKED in str(obs.get_session_transcript(SID, db, scope.context))
        assert obs.evaluate_session(SID, "24h", ["Builtin.Helpfulness"], scope.context)["scores"]
    finally:
        db.close()


def test_the_open_console_keeps_reading_everything(monkeypatch):
    """Authentication off (local development): the operator is the administrator."""
    from app.routers import auth

    identity = auth.Identity(username="river", role=auth.ROLE_ADMIN)
    db = SessionLocal()
    try:
        assert session_visibility.hidden_session_ids(
            db, DEFAULT_WORKSPACE_ID, identity, "river") == frozenset()
    finally:
        db.close()


# ── a conversation whose row names no creator ────────────────────────────────────────


def test_a_conversation_without_a_creator_is_not_everybodys(world, mode):
    """A row can carry no creator: the built-in administrator has no account, so a
    conversation it opened has none. `created_by = :me` is NULL for such a row and
    `NOT NULL` selects nothing, so a denylist built on that alone would miss those
    conversations — read by every member the observability routes let in. Such a row is
    its first actor's, nobody else's."""
    for sid, actor in ((ROOT_SID, "operator"), (BLANK_SID, "zed"), (BLANK_DEV_SID, "dev")):
        _add(ChatSession(agent_id=world.agent, session_id=sid, actor_id=actor,
                         created_by=None, turns=1))
    for client, own in ((world.dev, {BLANK_DEV_SID}), (world.eva, set())):
        for sid in (ROOT_SID, BLANK_SID, BLANK_DEV_SID):
            for url in (f"/api/observability/sessions/{sid}",
                        f"/api/observability/sessions/{sid}/transcript"):
                response = client.get(url)
                if sid in own:
                    assert response.status_code == 200 and _says(response), (url, response.text)
                else:
                    assert response.status_code == 404, (url, response.text)
                    assert response.json()["code"] == "observability.session_not_found"
                    assert not _says(response)
    for client in (world.carol, world.admin):
        for sid in (ROOT_SID, BLANK_SID, BLANK_DEV_SID):
            response = client.get(f"/api/observability/sessions/{sid}/transcript")
            assert response.status_code == 200 and _says(response), (sid, response.text)
    db = SessionLocal()
    try:
        for user_id in ("no-such-account", None):  # with and without an account of its own
            hidden = session_visibility.others_session_ids(
                db, DEFAULT_WORKSPACE_ID, user_id=user_id, human_actor="dev", is_admin=False)
            assert {ROOT_SID, BLANK_SID, SID, BEA_SID, V1_SID, DERIVED} <= hidden
            assert BLANK_DEV_SID not in hidden
    finally:
        db.close()


# ── the evaluation pages' session pickers ────────────────────────────────────────────


def _stream(session_id: str) -> str:
    return f"2026/12/01/[runtime-logs-{session_id}]0a1b2c3d"


class _Logs:
    """CloudWatch Logs as the agent's log-stream picker reads it: one stream per runtime
    session, and a keyword search that finds the words in every one of them."""

    def __init__(self, sessions: list[str]) -> None:
        self.sessions = sessions

    def describe_log_streams(self, **_kw):
        return {"logStreams": [{"logStreamName": _stream(s), "firstEventTimestamp": 1,
                                "lastEventTimestamp": 2_000_000_000_000}
                               for s in self.sessions]}

    def filter_log_events(self, **_kw):
        return {"events": [{"logStreamName": _stream(s), "timestamp": 2_000_000_000_000,
                            "message": f"{ASKED} ({s})"} for s in self.sessions]}


def test_the_session_pickers_of_the_evaluation_pages_offer_no_other_members_conversation(
    world, mode, monkeypatch
):
    """`GET /api/eval/agents/{id}/log-streams` and `GET /api/eval/log-sessions` list the
    sessions a run can score and, with a keyword, quote the log line that matched. Unfiltered
    they would be a search over everybody's conversations for whoever holds `eval.run` or
    `agents.deploy` — in the second one over any log group of the account. They offer what
    an evaluation the caller starts may cover (`tests/test_evaluation_scope.py`): a member's
    own conversations of this workspace, everything for an administrator — so a session no
    ledger row gives the caller (another member's, another workspace's, an external
    caller's) is neither listed nor quoted."""
    _add(ChatSession(agent_id=world.agent, workspace_id="ws-elsewhere", session_id=ELSEWHERE,
                     actor_id="zed", created_by="u-zed", turns=1))
    everything = [SID, DERIVED, BEA_SID, V1_SID, EXTERNAL, ELSEWHERE]
    logs = _Logs(everything)
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: logs)
    monkeypatch.setattr(pipeline_routers, "resolve_telemetry",
                        lambda agent, ws, logs=None: (SERVICE, "/aws/runtimes/rt-1-DEFAULT"))
    monkeypatch.setattr(obs, "run_insights_queries", lambda queries, *a, **k: {
        "sessions": [{"session_id": s, "traces": "1", "last": "2026-12-01 06:37:11.263",
                      "log": "1:aws/spans", "stream": "default"} for s in everything],
        "hits": [{"session_id": s, "hits": "1", "sample": f"{ASKED} ({s})"}
                 for s in everything]})
    pickers = (
        f"/api/eval/agents/{world.agent}/log-streams?q=teal&hours=336",
        f"/api/eval/log-sessions?service_name={SERVICE}&log_group=aws/spans&q=teal",
    )
    offered = {
        "ada": {SID, DERIVED, V1_SID},  # the conversations she opened, and their runtime session
        "dev": set(), "eva": set(),      # they opened none
        "carol": set(everything), "admin": set(everything),
    }
    for url in pickers:
        for who, expected in offered.items():
            response = getattr(world, who).get(url)
            assert response.status_code == 200, (who, url, response.text)
            rows = response.json()["streams"]
            assert {row["session_id"] for row in rows} == expected, (who, url)
            assert all(row["snippet"] and "teal" in row["snippet"] for row in rows), (who, url)
            for hidden in set(everything) - expected:  # not a row, not a quoted line
                assert hidden not in response.text, (who, url, hidden)
        for who in ("bob", "bea"):  # a business user is not let into the evaluation pages
            assert _refused_by_permission(getattr(world, who).get(url)), (who, url)


# ── a session of another environment is not a member's to turn into a dataset ────────

FOREIGN_SID = "sess-another-environment-01"
FOREIGN_SERVICE = "another_environment_agent.DEFAULT"


def _foreign_provenance(monkeypatch, world) -> None:
    """The account's spans log also holds another environment's session: asked where it
    comes from, the log names a service that is no agent of this workspace."""
    answer = obs.run_insights_queries

    def insights(queries, *args, **kwargs):
        out = answer(queries, *args, **kwargs)
        for key, query in queries.items():
            if FOREIGN_SID in query:
                out[key] = [{"service": FOREIGN_SERVICE, "record_count": "1",
                             "attributed_count": "1", "service_count": "1"}]
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)


def test_a_member_cannot_turn_another_environments_session_into_a_dataset(
    world, mode, monkeypatch
):
    """The spans log is the account's, so a session id no ledger row of this workspace
    claims can be another environment's: the dataset entrance does not read it. Whoever
    signs in gathers what the observability page would show them."""
    read: list[str] = []

    def detail(session_id, *_a):
        read.append(session_id)
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"},
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(pipeline_routers, "_read_session_detail", detail)
    _foreign_provenance(monkeypatch, world)
    response = _from_sessions(world.eva, "from-elsewhere", FOREIGN_SID)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["skipped"] == [
        {"session_id": FOREIGN_SID, "reason": "not_found"}] and read == []
    # the same through the job (the caller's answer is fixed on the request thread)
    monkeypatch.setattr(pipeline_routers, "start_from_sessions_job",
                        pipeline_routers._from_sessions_job_body)
    queued = world.carol.post("/api/eval/datasets/from-sessions?sync=false", json={
        "session_ids": [FOREIGN_SID, EXTERNAL], "name": "from-elsewhere-job"})
    assert queued.status_code == 202, queued.text
    assert read == [EXTERNAL], "the job read the session of this environment's agent only"
    # an external caller's session of THIS environment's agent is nobody's: an
    # administrator gathers it, a member who did not make the agent does not; another
    # environment's is not an administrator's either
    read.clear()
    own = _from_sessions(world.carol, "from-here", EXTERNAL)
    assert own.status_code == 201 and own.json()["added"] == 1, own.text
    read.clear()
    not_hers = _from_sessions(world.eva, "from-here-eva", EXTERNAL)
    assert not_hers.status_code == 422 and read == [], not_hers.text
    refused = _from_sessions(world.carol, "from-anywhere", FOREIGN_SID)
    assert refused.status_code == 422 and read == [], refused.text


def test_a_members_pipeline_run_scans_no_other_environments_session(world, mode, monkeypatch):
    listed = obs.list_sessions()["sessions"]
    monkeypatch.setattr(obs, "list_sessions", lambda *a, **k: {"sessions": [
        *listed,
        {"trace_id": "f" * 32, "service": FOREIGN_SERVICE, "agent": FOREIGN_SERVICE,
         "session_id": FOREIGN_SID, "status": "ok"},
        # a session two services wrote into cannot be proven this environment's
        {"trace_id": "9" * 32, "service": SERVICE, "service_count": 2, "agent": "legacy-agent",
         "session_id": "sess-two-services-0001", "status": "ok"}]})
    read: list[str] = []

    def detail(session_id, *_a):
        read.append(session_id)
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"},
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(pipeline_routers, "_read_session_detail", detail)
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())

    def run(client, name: str) -> dict[str, Any]:
        created = client.post("/api/eval/pipelines", json={
            "name": name, "source": {"range": "24h", "max_sessions": 20},
            "output": {"dataset_name": f"{name}-out"}})
        assert created.status_code == 201, created.text
        assert client.post(f"/api/eval/pipelines/{created.json()['id']}/run").status_code == 202
        db = SessionLocal()
        try:
            return dict(db.get(EvalPipeline, created.json()["id"]).last_run)
        finally:
            db.close()

    eva = run(world.eva, "pipe-eva-2")
    assert (eva["error"], eva["scanned"], eva["added"]) == (None, 0, 0), eva
    assert read == []
    # an administrator's run scans every conversation of the environment — and neither
    # the other environment's session nor the one two services wrote into
    everyone = run(world.carol, "pipe-carol-2")
    assert (everyone["error"], everyone["scanned"]) == (None, 5), everyone
