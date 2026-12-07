"""A call the ledger gives nobody is its agent's owner's and an administrator's.

A request to the runtime that no conversation of the console made (an ordinary
36-character session id, no ledger row) leaves a session and a trace the ledger gives
nobody. Read by "whoever may see the agent", they would be listed in 运行监控 for every
member — also after the agent is deleted, if a deleted agent's row went on counting as one
a member sees. The sessions the hub derives for a person's turn (`lpp-…`) are that
person's.

The rule (`TelemetryAccess.reads`, users-and-ownership §7.5):

* a call the ledger gives somebody — a conversation, its derived runtime sessions, a replay —
  is read by that person and an administrator;
* a call the ledger gives nobody is read by the creator of the agent that served it and an
  administrator; once that agent is deleted, by an administrator only;
* every reading asks it: the session and trace lists, the dashboard computed from them, a
  session / transcript / trace by id, the previews, on-demand scoring, both entrances that
  turn sessions into a dataset. What a list does not carry, an id does not open, and no
  figure counts.

The matrix: five readers (the agent's owner, a member with a conversation of their own on
it, a bystander, an administrator by role, the built-in one) × the agent alive and deleted
× both visibility modes × five calls (an owned derived id, an owned plain id, an unowned
plain id, an unowned derived id, a trace without any session).
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
import app.routers.agents as agents_router
from app.core.db import SessionLocal
from app.core.errors import NotFoundError
from app.evaluation.models import EvalPipeline
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.models.policy import PolicyRuntimeSession
from app.services import observability as obs
from tests import accounts
from tests import test_visibility as tv
from tests.test_agent_visibility import _agent
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add, _isolate

app, admin = tv.app, tv.admin

SERVICE = "ada_agent.DEFAULT"
ADA_SID = "sess-ada-conv-0001"            # ada's conversation; its turns ran in ADA_RUNTIME
ADA_RUNTIME = "lpp-" + "a" * 60           # owned, a derived id
BEA_SID = "sess-bea-conv-0001"            # owned, a plain id: bea's conversation, no carrier
EXTERNAL = "3f6c1c1e-7a50-4e0b-9a51-0000000e0001"   # unowned, a plain id
ORPHAN = "lpp-" + "f" * 60                # unowned, a derived id (its record is gone)
# call → (the session its spans carry, its trace)
CALLS: dict[str, tuple[str | None, str]] = {
    "ada": (ADA_RUNTIME, "a" * 32),
    "bea": (BEA_SID, "b" * 32),
    "external": (EXTERNAL, "e" * 32),
    "orphan": (ORPHAN, "f" * 32),
    "sessionless": (None, "c" * 32),      # e.g. a read of the agent's card
}
# the id the session list shows a call under (a derived id is folded into its conversation)
SHOWN = {"ada": ADA_SID, "bea": BEA_SID, "external": EXTERNAL, "orphan": ORPHAN}
SAID = "what-was-said-in"                  # the content of a call: `SAID <its session>`
READERS = ("ada", "bea", "dev", "carol", "admin")
ADMINS = ("carol", "admin")


def _reads(who: str, call: str, *, deleted: bool, mode: str) -> bool:
    """THE RULE, as the matrix states it."""
    if who in ADMINS:
        return True
    if mode == "isolated" and who != "ada":
        return False                       # ada's agent is not theirs to see at all
    if call in ("ada", "bea"):             # the ledger gives it to somebody
        return who == call
    if call == "orphan":
        # a derived id exists only because the hub ran a PERSON's turn under it: its owner
        # is unknown, not absent — an administrator's (`OthersSessions`)
        return False
    return who == "ada" and not deleted    # the ledger gives it nobody: the agent's owner


def _record(session_id: str | None) -> dict[str, Any]:
    """One telemetry document as the readers hand it to the records guard."""
    attributes = {"session.id": session_id} if session_id else {}
    return {"resource": {"attributes": {"service.name": SERVICE}}, "attributes": attributes}


@pytest.fixture
def world(monkeypatch, app, admin):
    ada_id, ada = _person(app, "ada", permissions=accounts.BUILDER)
    bea_id, bea = _person(app, "bea", permissions=accounts.BUILDER)
    _dev_id, dev = _person(app, "dev", permissions=accounts.BUILDER)
    _carol_id, carol = _person(app, "carol", role="admin")
    agent = _agent("ada-agent", ada_id)
    for sid, actor, user_id in ((ADA_SID, "ada", ada_id), (BEA_SID, "bea", bea_id)):
        _add(ChatSession(agent_id=agent, session_id=sid, actor_id=actor, created_by=user_id,
                         created_by_name=actor, turns=1))
        _add(ChatMessage(agent_id=agent, session_id=sid, role="user", text="hello"))
    db = SessionLocal()
    try:
        db.add(PolicyRuntimeSession(agent_id=agent, session_id=ADA_SID,
                                    principal=f"user:{ada_id}", runtime_session_id=ADA_RUNTIME))
        db.commit()
    finally:
        db.close()

    now_ns = int(time.time() * 1e9)
    by_session = {sid: name for name, (sid, _trace) in CALLS.items() if sid}
    by_trace = {trace: name for name, (_sid, trace) in CALLS.items()}

    def insights(queries, *args, **kwargs):
        """The spans log, as Logs Insights answers each of the readers' questions."""
        out: dict[str, list[dict[str, Any]]] = {}
        for key, query in queries.items():
            if key == "sessions":
                out[key] = [{"session_id": sid, "service": SERVICE, "service_count": "1",
                             "traces": "1", "runtime_spans": "1", "first_ns": str(now_ns),
                             "last_ns": str(now_ns)} for sid in by_session]
            elif key == "aggregates":
                out[key] = [{"traceId": trace, "service": SERVICE, "service_count": "1",
                             "span_count": "2", "start_ns": str(now_ns), "end_ns": str(now_ns),
                             **({"session_id": sid} if sid else {})}
                            for sid, trace in CALLS.values()]
            elif key in ("roots", "tools"):
                out[key] = []
            else:  # a provenance question about one session or one trace
                asked = [name for name, (sid, trace) in CALLS.items()
                         if f'"{trace}"' in query or (sid and f'"{sid}"' in query)]
                out[key] = [{"service": SERVICE, "record_count": "1", "attributed_count": "1",
                             "service_count": "1"}] if asked else []
        return out

    def transcript(session_id: str, guard: Any) -> dict[str, Any]:
        if guard is not None:  # the content readers show the guard every document they read
            guard(session_id, [_record(session_id)])
        return {"available": True, "session_id": session_id, "turns": [
            {"role": "user", "text": f"{SAID} {session_id}"},
            {"role": "assistant", "text": "an answer"}]}

    def session_of(session_id, _range, _db, _ws, *, records_guard=None,
                   source_session_ids=None, **_kw):
        sources = source_session_ids or [session_id]
        rows = [{"trace_id": CALLS[by_session[sid]][1], "service": SERVICE, "service_count": 1,
                 "session_id": sid, "agent": "ada-agent", "status": "ok"}
                for sid in sources if sid in by_session]
        for sid in sources:
            if sid in by_session:
                transcript(sid, records_guard)
        return {"session_id": session_id, "summary": {"agent": "ada-agent"}, "traces": rows,
                "transcript": transcript(session_id, None)}

    def trace_of(trace_id, *args, **kwargs):
        sid = CALLS[by_trace[trace_id]][0]
        return {"meta": {"trace_id": trace_id, "service": SERVICE, "services": [SERVICE],
                         "session_id": sid, "session_ids": [sid] if sid else []},
                "spans": [{"span_id": "s1", "name": f"{SAID} {sid or trace_id}"}], "tree": []}

    def transcripts(sessions, _ws, _agent_id=None, *, records_guard=None, **_kw):
        out = {}
        for sid in sessions:
            try:
                out[sid] = transcript(sid, records_guard)
            except NotFoundError:
                out[sid] = {"available": False, "reason": "not_found"}
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    monkeypatch.setattr(obs, "_CACHE", {})
    monkeypatch.setattr(obs, "get_session", session_of)
    monkeypatch.setattr(obs, "get_trace", trace_of)
    monkeypatch.setattr(
        obs, "get_session_transcript",
        lambda session_id, _db, _ws, _agent=None, *, records_guard=None, **_kw:
        transcript(session_id, records_guard))
    monkeypatch.setattr(obs, "session_transcripts", transcripts)
    monkeypatch.setattr(
        obs, "evaluate_session",
        lambda session_id, _range, _ids, _ws, *, records_guard=None, **_kw:
        {"session_id": session_id, "results": [], "said": transcript(
            session_id, records_guard)["turns"][0]["text"]})
    monkeypatch.setattr(pipeline_routers, "_read_session_detail",
                        lambda session_id, *_a: {
                            "session_id": session_id, "summary": {"agent": "ada-agent"},
                            "transcript": transcript(session_id, None)})
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())  # a pipeline run, inline
    monkeypatch.setattr(agents_router, "_delete_agent_resources", lambda *a, **k: True)
    return SimpleNamespace(agent=agent, ada_id=ada_id, admin=admin, ada=ada, bea=bea, dev=dev,
                           carol=carol)


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


@pytest.fixture(params=[False, True], ids=["alive", "deleted"])
def deleted(request, world, mode) -> bool:
    if request.param:
        response = world.ada.delete(f"/api/agents/{world.agent}")
        assert response.status_code == 200, response.text
        db = SessionLocal()
        try:
            assert db.get(Agent, world.agent).status == "deleted"
        finally:
            db.close()
    return request.param


def _get(client, path: str) -> Any:
    response = client.get(path)
    assert response.status_code == 200, (path, response.text)
    return response.json()


def _listed(client) -> dict[str, set[str]]:
    """The calls the two lists show, by name."""
    sessions = {row["session_id"] for row in
                _get(client, "/api/observability/sessions?range=7d&force=true")["sessions"]}
    traces = {row["trace_id"] for row in
              _get(client, "/api/observability/traces?range=7d&force=true")["traces"]}
    assert sessions <= set(SHOWN.values()), sessions
    return {"sessions": {name for name, shown in SHOWN.items() if shown in sessions},
            "traces": {name for name, (_sid, trace) in CALLS.items() if trace in traces}}


# ── the lists ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", READERS)
def test_the_lists_carry_exactly_the_calls_the_reader_may_read(world, mode, deleted, who):
    listed = _listed(getattr(world, who))
    may = {call for call in CALLS if _reads(who, call, deleted=deleted, mode=mode)}
    assert listed == {"sessions": may - {"sessionless"}, "traces": may}, (who, listed)


# ── the figures ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", READERS)
def test_the_dashboard_counts_exactly_the_listed_calls(world, mode, deleted, who):
    client = getattr(world, who)
    may = {call for call in CALLS if _reads(who, call, deleted=deleted, mode=mode)}
    tiles = _get(client, "/api/observability/dashboard?range=7d&force=true")["tiles"]
    assert tiles["traces"]["total"] == len(may), (who, tiles)
    assert tiles["sessions"]["total"] == len(may - {"sessionless"}), (who, tiles)
    assert tiles["sessions"]["agents"] == (1 if may - {"sessionless"} else 0), (who, tiles)


def test_a_bystanders_figures_do_not_move_with_other_peoples_calls(world, mode, monkeypatch):
    """Nobody learns from a count that somebody else called an agent."""
    with_calls = _get(world.dev, "/api/observability/dashboard?range=7d&force=true")
    monkeypatch.setattr(obs, "run_insights_queries",
                        lambda queries, *a, **k: {key: [] for key in queries})
    without = _get(world.dev, "/api/observability/dashboard?range=7d&force=true")
    for key in ("tiles", "series", "tokens_by_model", "top_tools"):
        assert with_calls[key] == without[key], (key, with_calls[key])
    assert with_calls["scope"]["system_traces"] == without["scope"]["system_traces"] == 0


# ── by id ────────────────────────────────────────────────────────────────────────────


def _by_id(client, call: str) -> dict[str, Any]:
    """Every by-id read of the call: the answers by name."""
    session_id, trace = CALLS[call]
    out = {"trace": client.get(f"/api/observability/traces/{trace}?range=7d")}
    if session_id is None:
        return out
    shown = SHOWN[call]
    out["session"] = client.get(f"/api/observability/sessions/{shown}?range=7d")
    out["transcript"] = client.get(f"/api/observability/sessions/{shown}/transcript")
    out["evaluate"] = client.post(
        f"/api/observability/sessions/{shown}/evaluate",
        json={"evaluator_ids": ["Builtin.Helpfulness"], "range": "7d"})
    if shown != session_id:  # … and by the runtime id itself
        out["runtime session"] = client.get(
            f"/api/observability/sessions/{session_id}?range=7d")
        out["runtime transcript"] = client.get(
            f"/api/observability/sessions/{session_id}/transcript")
    return out


@pytest.mark.parametrize("call", list(CALLS))
@pytest.mark.parametrize("who", READERS)
def test_an_id_opens_what_the_lists_carry_and_nothing_else(world, mode, deleted, who, call):
    client = getattr(world, who)
    may = _reads(who, call, deleted=deleted, mode=mode)
    for name, response in _by_id(client, call).items():
        if may:
            assert response.status_code == 200, (who, call, name, response.text)
        else:
            assert response.status_code == 404, (who, call, name, response.status_code)
            assert SAID not in response.text, (who, call, name, response.text)
    session_id = CALLS[call][0]
    if session_id is None:
        return
    previews = client.post("/api/observability/session-previews",
                           json={"sessions": [{"session_id": SHOWN[call]}]})
    assert previews.status_code == 200, previews.text
    assert (SAID in previews.text) == may, (who, call, previews.text)
    if not may:
        assert previews.json()["previews"] == [obs.transcript_preview(
            SHOWN[call], {"available": False, "reason": "not_found"})]


def test_a_refusal_reads_like_an_id_that_does_not_exist(world, mode, deleted):
    missing = "0f0f0f0f-7a50-4e0b-9a51-00000000dead"
    for path in ("/api/observability/sessions/{}?range=7d",
                 "/api/observability/sessions/{}/transcript"):
        refused = world.dev.get(path.format(EXTERNAL))
        unknown = world.dev.get(path.format(missing))
        assert refused.status_code == unknown.status_code == 404
        assert refused.json() == unknown.json()
    refused = world.dev.get(f"/api/observability/traces/{CALLS['external'][1]}?range=7d")
    unknown = world.dev.get(f"/api/observability/traces/{'0' * 32}?range=7d")
    assert refused.status_code == unknown.status_code == 404
    assert refused.json() == unknown.json()


# ── turned into a dataset ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("call", [name for name in CALLS if name != "sessionless"])
@pytest.mark.parametrize("who", READERS)
def test_a_dataset_is_gathered_from_what_the_reader_may_read(world, mode, deleted, who, call):
    client = getattr(world, who)
    response = client.post("/api/eval/datasets/from-sessions?sync=true", json={
        "session_ids": [SHOWN[call]], "name": f"gathered-{who}-{call}"})
    if _reads(who, call, deleted=deleted, mode=mode):
        assert response.status_code == 201 and response.json()["added"] == 1, response.text
    else:
        assert response.status_code == 422, (who, call, response.text)
        assert response.json()["detail"]["skipped"] == [
            {"session_id": SHOWN[call], "reason": "not_found"}]
        assert SAID not in response.text


@pytest.mark.parametrize("who", READERS)
def test_a_pipeline_run_scans_what_the_reader_may_read(world, mode, deleted, who):
    client = getattr(world, who)
    created = client.post("/api/eval/pipelines", json={
        "name": f"pipe-{who}", "source": {"range": "7d", "max_sessions": 20},
        "output": {"dataset_name": f"pipe-{who}-out"}})
    assert created.status_code == 201, created.text
    assert client.post(f"/api/eval/pipelines/{created.json()['id']}/run").status_code == 202
    db = SessionLocal()
    try:
        run = dict(db.get(EvalPipeline, created.json()["id"]).last_run)
    finally:
        db.close()
    may = {call for call in SHOWN if _reads(who, call, deleted=deleted, mode=mode)}
    assert (run["error"], run["scanned"], run["added"]) == (None, len(may), len(may)), run


# ── the owner is the creator, not whoever sees the agent ─────────────────────────────


def test_an_agent_without_a_creator_is_an_administrators(world, mode):
    """A preset, a discovered runtime, the built-in administrator's agent: `created_by` is
    NULL, every member sees the agent — and none of them owns its unowned calls."""
    db = SessionLocal()
    try:
        db.get(Agent, world.agent).created_by = None
        db.commit()
    finally:
        db.close()
    for who in ("ada", "bea", "dev"):
        listed = _listed(getattr(world, who))
        assert not (listed["sessions"] | listed["traces"]) & {
            "external", "orphan", "sessionless"}, (who, listed)
    assert {"external", "sessionless"} <= _listed(world.carol)["traces"]


def test_a_namesake_of_a_deleted_agent_does_not_vouch_for_its_calls(world, mode):
    """The spans carry a service name, and a deleted agent's name can be taken again: an
    unowned call under a name two agent rows answer to is read by a member only when every
    one of them is alive and theirs."""
    assert world.ada.delete(f"/api/agents/{world.agent}").status_code == 200
    _agent("ada-agent", world.ada_id)      # the same name, hence the same service
    for who in ("ada", "bea", "dev"):
        listed = _listed(getattr(world, who))
        assert not (listed["sessions"] | listed["traces"]) & {
            "external", "sessionless"}, (who, listed)
    assert "ada" in _listed(world.ada)["sessions"]    # her own conversation stays hers
    assert {"external", "sessionless"} <= _listed(world.admin)["traces"]


# ── what the page says about it ──────────────────────────────────────────────────────

_LOCALES = Path(__file__).resolve().parents[2] / "frontend" / "src" / "locales"
_ALIVE = {"deleted": False, "mode": "shared"}
# a fact of the rule (a cell of the matrix above) → the words of 运行监控's scope sentences
# that state it. A cell that changes takes its words along.
CLAUSES: list[tuple[str, bool, dict[str, str]]] = [
    ("member", _reads("ada", "ada", **_ALIVE) and not _reads("bea", "ada", **_ALIVE),
     {"zh-CN": "你自己的对话", "en": "your own conversations"}),
    ("member", not _reads("dev", "bea", **_ALIVE),
     {"zh-CN": "其他成员的对话", "en": "Other members' conversations"}),
    ("member", _reads("ada", "external", **_ALIVE),
     {"zh-CN": "你创建的", "en": "an agent you created"}),
    ("member", _reads("ada", "sessionless", **_ALIVE),
     {"zh-CN": "没有登记到任何人名下的调用", "en": "calls recorded under nobody's name"}),
    ("member", not _reads("dev", "external", **_ALIVE),
     {"zh-CN": "别人创建的 Agent 上的这类调用",
      "en": "such calls on an agent somebody else created"}),
    ("member", not _reads("ada", "external", deleted=True, mode="shared"),
     {"zh-CN": "已删除的 Agent 上的这类调用", "en": "such calls on a deleted agent"}),
    ("admin", _reads("carol", "external", deleted=True, mode="shared"),
     {"zh-CN": "已删除的 Agent 也在内", "en": "deleted agents included"}),
    ("admin", _reads("admin", "bea", **_ALIVE) and _reads("admin", "orphan", **_ALIVE),
     {"zh-CN": "这套环境的 Agent 上的全部调用", "en": "very call on this workspace's agents"}),
    # `tests/test_administrator_scope.py`: another environment's telemetry is nobody's here
    ("admin", True, {"zh-CN": "别的环境的运行时", "en": "other workspaces"}),
]
# what the sentences would say if an administrator read the account's spans log
# and a member every unowned call of an agent they could see
NEVER_SAID = {
    "zh-CN": ("本账户", "账户和区域级", "包含外部运行时", "包含不属于", "你看得到的 Agent"),
    "en": ("ccount and region", "including external runtimes", "including runtimes",
           "agents you can see"),
}


@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_the_scope_sentences_of_the_page_state_the_rule(language):
    catalogue = json.loads((_LOCALES / language / "common.json").read_text("utf-8"))
    page = catalogue["v2"]["observability"]
    sentences = {"member": (page["scopeMember"], page["dash"]["scopeMember"]),
                 "admin": (page["scopeAdmin"], page["dash"]["scopeAdmin"])}
    for reader, fact, words in CLAUSES:
        assert fact, (reader, words)
        for sentence in sentences[reader]:
            assert words[language] in sentence, (reader, words[language], sentence)
    for sentence in (*sentences["member"], *sentences["admin"]):
        for words in NEVER_SAID[language]:
            assert words not in sentence, (words, sentence)
