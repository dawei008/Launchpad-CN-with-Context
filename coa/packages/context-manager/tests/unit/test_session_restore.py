# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``getRecentSession`` and ``getSessionHistory``: the playground restores a conversation after a reload.

Interface: ``docs/cn/interfaces/query-trace-history.md``, section 12.

The messages are the caller's own turns in the query trace history. What these
tests hold:

* a reload gets the session back, with its turns, and the next question is a
  follow-up again;
* whose turns: the caller's own, by the subject the admission gate resolved.
  Another person's session id answers "Session not found"; a session id two
  people both used gives each their own turns;
* both actions are answered past the namespace admission gate: a caller who may
  no longer query the namespace is refused and nothing is read;
* nothing is shown that ``getQueryTrace`` would not show the caller now;
* neither action falls through to the query path.

Both tables are moto's.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import boto3
import pytest
from coa_serve import query_trace_store as qts
from coa_serve.auth import TokenClaims
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import ConfidenceScore, InvokeResponse, QueryResult
from coa_serve.query_trace_store import QueryTraceStore
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, SchemaVisibility
from coa_serve.session_context import RESTORE_FIRST_PAGE_TURNS, restored_messages
from coa_serve.session_metadata import SessionMetadataStore
from moto import mock_aws

from .test_main import _bypass_namespace_admission as _bypass_namespace_admission  # noqa: F401  (autouse fixture)
from .test_main import _invoke_collect
from .test_main import config as config  # noqa: F401  (fixture)
from .test_playground_followup import _create_table as _create_trace_table

pytestmark = pytest.mark.unit

NS = "demo"
OTHER_NS = "finance"
TRACES = "coa-test-query-traces"
SESSIONS = "coa-test-session-metadata"
ALICE = "sub-alice"
BOB = "sub-bob"
SQL = "SELECT region, total FROM sales_restricted"
SPARQL = "SELECT ?r WHERE { ?r a :RestrictedRegion }"


def _create_session_table():
    key = [{"AttributeName": "userId", "KeyType": "HASH"}]
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=SESSIONS,
        KeySchema=[*key, {"AttributeName": "sessionId", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": name, "AttributeType": "S"}
            for name in ("userId", "sessionId", "lastActiveAt", "nsLastActiveAt")
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": f"userId-{name}-index",
                "KeySchema": [*key, {"AttributeName": name, "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"},
            }
            for name in ("lastActiveAt", "nsLastActiveAt")
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def serve(config):  # noqa: F811
    """Serve with both tables on moto and an orchestrator that answers at the tier the question names."""
    import coa_serve.main as main_mod

    saved = (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    )
    seen: list[dict] = []

    async def resolve(request, trace=None, on_token=None, conversation_history=None, deadline=None):
        seen.append({"query": request.query, "history": conversation_history})
        trace.record("t3.synthesize", "success", 5, detail={"chunks": 2})
        confidence = ConfidenceScore(score=0.8, rationale="ok")
        if request.query.startswith("sql:"):
            result = QueryResult(
                tier=2, confidence=confidence, trace=trace.steps, result_rows=[{"region": "east", "total": 9}]
            ).with_raw_artifacts(query_used=SQL, sparql=SPARQL)
        else:
            result = QueryResult(
                tier=3, confidence=confidence, trace=trace.steps, synthesized_answer=f"answer to: {request.query}"
            )
        return InvokeResponse(result=result)

    with mock_aws():
        _create_trace_table()
        _create_session_table()
        main_mod._config = config
        main_mod._orchestrator = MagicMock()
        main_mod._orchestrator.resolve = resolve
        main_mod._orchestrator.schema_visibility.return_value = FULL_VISIBILITY
        main_mod._sources_registry = None
        main_mod._session_metadata = SessionMetadataStore(SESSIONS, region="us-east-1")
        main_mod._query_trace_store = QueryTraceStore(TRACES, region="us-east-1")
        main_mod._query_trace_store.service_subjects = frozenset({"svc-sub-1"})
        main_mod.seen = seen
        with patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock):
            yield main_mod
    del main_mod.seen
    (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    ) = saved


@contextlib.contextmanager
def _signed_in(subject: str, *, delegated: bool = False):
    profile = ResolvedProfile(user_id=subject, email=f"{subject}@example.com")
    claims = TokenClaims(user_id=subject, email=f"{subject}@example.com", groups=[], delegated=delegated)
    with (
        patch(
            "coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(profile, None)
        ) as gate,
        patch("coa_serve.main.extract_jwt_claims", return_value=claims),
    ):
        yield gate


_REQ = iter(range(1, 1_000_000))


async def _ask(serve, subject: str, question: str, *, session: str | None = None, namespace: str = NS) -> str:
    """One streamed question; returns the session id of its done event once its record is stored."""
    request_id = f"ask-{next(_REQ):05d}"
    payload = {"query": question, "namespace": namespace, "requestId": request_id, "stream": True}
    if session is not None:
        payload["sessionId"] = session
    with _signed_in(subject):
        events = await _invoke_collect(payload)
    events = events if isinstance(events, list) else [events]
    for _ in range(200):
        if await serve._query_trace_store.get(namespace, request_id) is not None:
            break
        await asyncio.sleep(0.01)
    (done,) = [e for e in events if e.get("type") == "done"]
    return done["sessionId"]


async def _act(subject: str, action: str, *, delegated: bool = False, **fields) -> dict:
    with _signed_in(subject, delegated=delegated):
        return await _invoke_collect({"action": action, "requestId": "r-act", **fields})


def _texts(messages: list[dict]) -> list[tuple[str, str]]:
    return [(m["role"], m["content"]) for m in messages]


@pytest.mark.asyncio
class TestRestoreAfterAReload:
    async def test_the_session_comes_back_with_its_turns_and_the_next_question_follows_up(self, serve):
        session = await _ask(serve, ALICE, "north sales last month?")
        assert await _ask(serve, ALICE, "and the east?", session=session) == session

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert (recent["sessionId"], recent["namespace"], recent["statusCode"]) == (session, NS, 200)
        assert _texts(recent["messages"]) == [
            ("user", "north sales last month?"),
            ("assistant", "answer to: north sales last month?"),
            ("user", "and the east?"),
            ("assistant", "answer to: and the east?"),
        ]
        assert (recent["hasMore"], recent["cursor"]) == (False, None)
        metadata = recent["messages"][1]["metadata"]
        assert metadata["requestId"].startswith("ask-")
        assert (metadata["query"], metadata["tier"]) == ("north sales last month?", 3)

        # The reloaded page sends the session id it got back: a follow-up again.
        await _ask(serve, ALICE, "and year on year?", session=recent["sessionId"])
        assert [m["content"] for m in serve.seen[-1]["history"] if m["role"] == "user"] == [
            "north sales last month?",
            "and the east?",
        ]

    async def test_an_answer_of_rows_comes_back_saying_how_many_rows_it_was(self, serve):
        """After a reload a table answer is not an empty bubble.

        The history keeps no result row. It keeps how many rows the asker received,
        so the restored turn can say what the answer was instead of showing nothing.
        """
        session = await _ask(serve, ALICE, "sql: totals by region")

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        (question, answer) = recent["messages"]
        assert (question["content"], answer["content"]) == ("sql: totals by region", "")
        assert answer["metadata"]["rowCount"] == 1
        assert answer["metadata"]["tier"] == 2
        # The record says the same, and neither holds a row.
        record = await _act(ALICE, "getQueryTrace", namespace=NS, traceRequestId=answer["metadata"]["requestId"])
        assert record["trace"]["rowCount"] == 1
        assert "answerPreview" not in record["trace"]
        stored = await serve._query_trace_store.get(NS, answer["metadata"]["requestId"])
        assert "east" not in str(stored)
        assert session == recent["sessionId"]

    async def test_an_answer_in_words_has_no_row_count(self, serve):
        await _ask(serve, ALICE, "north sales last month?")

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert "rowCount" not in recent["messages"][1]["metadata"]

    async def test_nobody_has_asked_yet(self, serve):
        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert recent == {"sessionId": None, "namespace": NS, "messages": [], "requestId": "r-act", "statusCode": 200}

    async def test_the_most_recent_session_of_this_namespace_is_the_one_restored(self, serve):
        first = await _ask(serve, ALICE, "an older conversation")
        await _ask(serve, ALICE, "in another namespace", namespace=OTHER_NS)
        second = await _ask(serve, ALICE, "the newer conversation")
        assert first != second

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert recent["sessionId"] == second
        assert _texts(recent["messages"])[0] == ("user", "the newer conversation")

    async def test_older_turns_come_in_pages_of_whole_turns(self, serve):
        session = await _ask(serve, ALICE, "question 1")
        for n in range(2, 9):
            await _ask(serve, ALICE, f"question {n}", session=session)

        recent = await _act(ALICE, "getRecentSession", namespace=NS)
        assert [c for r, c in _texts(recent["messages"]) if r == "user"] == [f"question {n}" for n in (4, 5, 6, 7, 8)]
        assert (recent["hasMore"], recent["cursor"]) == (True, RESTORE_FIRST_PAGE_TURNS)

        # As the playground asks for more: no namespace, the cursor it was given, five messages.
        older = await _act(ALICE, "getSessionHistory", sessionId=session, cursor=recent["cursor"], limit=5)
        assert [c for r, c in _texts(older["messages"]) if r == "user"] == ["question 2", "question 3"]
        assert (older["sessionId"], older["hasMore"], older["cursor"]) == (session, True, 7)

        oldest = await _act(ALICE, "getSessionHistory", sessionId=session, cursor=older["cursor"], limit=5)
        assert [c for r, c in _texts(oldest["messages"]) if r == "user"] == ["question 1"]
        assert (oldest["hasMore"], oldest["cursor"]) == (False, None)

    async def test_a_turn_that_failed_is_not_restored(self, serve):
        session = await _ask(serve, ALICE, "north sales last month?")
        answering = serve._orchestrator.resolve
        serve._orchestrator.resolve = AsyncMock(side_effect=AccessDeniedError("table not allowed"))
        with _signed_in(ALICE):
            await _invoke_collect({"query": "show hr_salaries", "namespace": NS, "stream": True, "sessionId": session})
        serve._orchestrator.resolve = answering

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert [c for r, c in _texts(recent["messages"]) if r == "user"] == ["north sales last month?"]

    async def test_an_answer_the_history_holds_only_the_start_of_says_so(self):
        record = qts.build_record(
            qts.QueryTraceInput(
                request_id="r-1",
                namespace_id=NS,
                started_at=qts.datetime.now(qts.UTC),
                entry="playground",
                subject=ALICE,
                subject_label="alice",
                question="long one?",
                status="ok",
                total_ms=5,
                answered_by="deep-reasoning",
                answer="x" * 3000,
            )
        )

        _question, answer = restored_messages(record, FULL_VISIBILITY)

        assert len(record["answerPreview"]) == qts.ANSWER_PREVIEW_CHARS
        assert answer["content"] == "x" * qts.ANSWER_PREVIEW_CHARS + " …"
        assert (answer["metadata"]["tier"], answer["metadata"]["executionMode"]) == (3, "deep-reasoning")


@pytest.mark.asyncio
class TestWhoseTurns:
    async def test_another_persons_session_is_not_found(self, serve):
        session = await _ask(serve, ALICE, "what are the salaries in HR?")

        history = await _act(BOB, "getSessionHistory", sessionId=session, namespace=NS)
        recent = await _act(BOB, "getRecentSession", namespace=NS)

        assert (history["error"], history["message"], history["statusCode"]) == (
            "AccessDeniedError",
            "Session not found",
            403,
        )
        assert "messages" not in history
        assert (recent["sessionId"], recent["messages"]) == (None, [])

    async def test_a_session_id_two_people_used_gives_each_their_own_turns(self, serve):
        """Bob asked with Alice's session id, so the id is registered for him too: he reads what he asked."""
        session = await _ask(serve, ALICE, "what are the salaries in HR?")
        assert await _ask(serve, BOB, "bob's own question", session=session) == session

        bobs = await _act(BOB, "getSessionHistory", sessionId=session)
        bobs_recent = await _act(BOB, "getRecentSession", namespace=NS)
        alices = await _act(ALICE, "getSessionHistory", sessionId=session)

        mine = [("user", "bob's own question"), ("assistant", "answer to: bob's own question")]
        assert _texts(bobs["messages"]) == mine
        assert _texts(bobs_recent["messages"]) == _texts(bobs["messages"])
        assert [c for r, c in _texts(alices["messages"]) if r == "user"] == ["what are the salaries in HR?"]

    async def test_the_identity_in_the_request_body_selects_nothing(self, serve):
        session = await _ask(serve, ALICE, "what are the salaries in HR?")

        spoofed = {"userId": ALICE, "sub": ALICE, "email": "alice@example.com"}
        history = await _act(BOB, "getSessionHistory", sessionId=session, namespace=NS, profile=spoofed)
        recent = await _act(BOB, "getRecentSession", namespace=NS, profile=spoofed)

        assert history["statusCode"] == 403
        assert recent["sessionId"] is None

        # Nor once the id is registered for Bob too (he asked with it): the turns are read by
        # the subject of his verified token, whatever his request says about who he is.
        await _ask(serve, BOB, "bob's own question", session=session)
        history = await _act(BOB, "getSessionHistory", sessionId=session, namespace=NS, profile=spoofed)
        recent = await _act(BOB, "getRecentSession", namespace=NS, profile=spoofed)

        assert [c for r, c in _texts(history["messages"]) if r == "user"] == ["bob's own question"]
        assert [c for r, c in _texts(recent["messages"]) if r == "user"] == ["bob's own question"]
        assert "salaries" not in str(history) + str(recent)

    async def test_a_service_identity_is_given_no_turns(self, serve):
        """Even with a session registered under its own subject and a streamed record of its own."""
        session = await _ask(serve, ALICE, "north sales last month?")
        await _ask(serve, "svc-sub-1", "a streamed question", session=session)

        recent = await _act("svc-sub-1", "getRecentSession", namespace=NS)
        history = await _act("svc-sub-1", "getSessionHistory", sessionId=session)

        assert recent["messages"] == history["messages"] == []

    async def test_the_consoles_own_token_names_the_delegated_audience_too_and_restores(self, serve):
        """The playground as deployed: the console's token carries both audiences of its client
        (docs/cn/interfaces/entry.md), so serve sees ``delegated`` on it."""
        session = await _ask(serve, ALICE, "north sales last month?")

        recent = await _act(ALICE, "getRecentSession", namespace=NS, delegated=True)
        history = await _act(ALICE, "getSessionHistory", sessionId=session, delegated=True)

        assert recent["sessionId"] == session
        assert _texts(recent["messages"]) == _texts(history["messages"])
        assert _texts(recent["messages"])[0] == ("user", "north sales last month?")


@pytest.mark.asyncio
class TestBehindTheAdmissionGate:
    async def test_a_caller_no_longer_admitted_is_refused_and_nothing_is_read(self, serve):
        session = await _ask(serve, ALICE, "what are the salaries in HR?")
        denied = AccessDeniedError("not permitted to query this namespace").to_dict("r-act")
        claims = TokenClaims(user_id=ALICE, email="alice@example.com", groups=[])

        with (
            patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(None, denied)),
            patch("coa_serve.main.extract_jwt_claims", return_value=claims),
            patch.object(QueryTraceStore, "session_turns", new_callable=AsyncMock) as read,
        ):
            recent = await _invoke_collect({"action": "getRecentSession", "namespace": NS, "requestId": "r-act"})
            history = await _invoke_collect({"action": "getSessionHistory", "sessionId": session, "requestId": "r-act"})

        assert recent == history == denied
        assert recent["statusCode"] == 403
        read.assert_not_called()

    async def test_the_gate_is_asked_about_the_sessions_own_namespace(self, serve):
        """The playground sends no namespace with getSessionHistory: it is the one the session is registered in."""
        session = await _ask(serve, ALICE, "finance totals?", namespace=OTHER_NS)

        with _signed_in(ALICE) as gate:
            history = await _invoke_collect({"action": "getSessionHistory", "sessionId": session})

        assert gate.await_args.args[0] == OTHER_NS
        assert _texts(history["messages"])[0] == ("user", "finance totals?")

    async def test_a_namespace_in_the_request_reads_that_namespaces_turns_only(self, serve):
        session = await _ask(serve, ALICE, "finance totals?", namespace=OTHER_NS)

        history = await _act(ALICE, "getSessionHistory", sessionId=session, namespace=NS)

        assert history["messages"] == []

    async def test_a_deleted_namespace_answers_not_found(self, serve):
        session = await _ask(serve, ALICE, "north sales?")
        serve._sources_registry = MagicMock()
        serve._sources_registry.namespace_exists = AsyncMock(return_value=False)

        recent = await _act(ALICE, "getRecentSession", namespace=NS)
        history = await _act(ALICE, "getSessionHistory", sessionId=session)

        assert recent["statusCode"] == history["statusCode"] == 404
        assert "messages" not in recent and "messages" not in history

    @pytest.mark.parametrize(
        ("now", "shown"),
        [
            (FULL_VISIBILITY, {"answer": True, "sql": True, "sparql": True}),
            (SchemaVisibility(source=True, ontology=False), {"answer": False}),
            (SchemaVisibility(source=False, ontology=True), {"answer": False}),
            (NO_VISIBILITY, {"answer": False}),
        ],
    )
    async def test_a_turn_answered_with_rights_the_caller_has_lost_is_not_restored(self, serve, now, shown):
        """As in ``getQueryTrace``: an answer goes only to someone who holds every right it was written for."""
        session = await _ask(serve, ALICE, "which table holds salaries?")
        serve._orchestrator.schema_visibility.return_value = now

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert recent["sessionId"] == session
        assert bool(recent["messages"]) is shown["answer"]

    @pytest.mark.parametrize(
        ("now", "sql", "sparql"),
        [
            (FULL_VISIBILITY, True, True),
            (SchemaVisibility(source=True, ontology=False), True, False),
            (SchemaVisibility(source=False, ontology=True), False, True),
            (NO_VISIBILITY, False, False),
        ],
    )
    async def test_the_statements_of_a_turn_follow_the_callers_current_rights(self, serve, now, sql, sparql):
        """A turn answered with rows has no answer text to withhold; its SQL and SPARQL still need their rights."""
        await _ask(serve, ALICE, "sql: totals by region")
        serve._orchestrator.schema_visibility.return_value = now

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        question, answer = recent["messages"]
        assert (question["content"], answer["content"], answer["metadata"]["tier"]) == ("sql: totals by region", "", 2)
        assert (answer["metadata"].get("queryUsed") == SQL) is sql
        assert (answer["metadata"].get("sparqlGenerated") == SPARQL) is sparql
        assert ("sales_restricted" in str(recent)) is sql
        assert ("RestrictedRegion" in str(recent)) is sparql

    async def test_a_rows_turn_comes_back_without_its_count_for_a_caller_with_fewer_rights(self, serve):
        """The count goes where an answer goes; the turn itself holds no word to withhold."""
        await _ask(serve, ALICE, "sql: totals by region")
        serve._orchestrator.schema_visibility.return_value = NO_VISIBILITY

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        (question, answer) = recent["messages"]
        assert (question["content"], answer["content"]) == ("sql: totals by region", "")
        assert "rowCount" not in answer["metadata"]

    async def test_rights_that_cannot_be_resolved_are_no_rights(self, serve):
        session = await _ask(serve, ALICE, "sql: totals by region")
        await _ask(serve, ALICE, "which table holds salaries?", session=session)
        serve._orchestrator.schema_visibility.side_effect = RuntimeError("policy store down")

        recent = await _act(ALICE, "getRecentSession", namespace=NS)

        assert "sales_restricted" not in str(recent)
        assert [c for r, c in _texts(recent["messages"]) if r == "assistant"] == [""]


@pytest.mark.asyncio
class TestNeverTheQueryPath:
    async def test_a_history_that_cannot_be_read(self, serve):
        session = await _ask(serve, ALICE, "north sales?")

        with patch.object(QueryTraceStore, "session_turns", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            recent = await _act(ALICE, "getRecentSession", namespace=NS)
            history = await _act(ALICE, "getSessionHistory", sessionId=session)

        # The session is still restored (the next question continues it), without messages.
        assert (recent["sessionId"], recent["messages"], recent["statusCode"]) == (session, [], 200)
        assert (history["error"], history["statusCode"]) == ("DataSourceUnavailableError", 502)

    async def test_without_the_trace_history_a_session_has_no_messages(self, serve):
        session = await _ask(serve, ALICE, "north sales?")
        serve._query_trace_store = None

        recent = await _act(ALICE, "getRecentSession", namespace=NS)
        history = await _act(ALICE, "getSessionHistory", sessionId=session)

        assert (recent["sessionId"], recent["messages"]) == (session, [])
        assert (history["messages"], history["hasMore"], history["cursor"]) == ([], False, None)

    async def test_without_the_session_table(self, serve):
        serve._session_metadata = None

        recent = await _act(ALICE, "getRecentSession", namespace=NS)
        history = await _act(ALICE, "getSessionHistory", sessionId="s-1")

        assert recent == {"sessionId": None, "requestId": "r-act", "statusCode": 204}
        assert history == {
            "sessionId": "s-1",
            "messages": [],
            "hasMore": False,
            "cursor": None,
            "requestId": "r-act",
            "statusCode": 200,
        }

    async def test_without_a_namespace_the_most_recent_session_is_metadata_only(self, serve):
        session = await _ask(serve, ALICE, "north sales?")

        recent = await _act(ALICE, "getRecentSession")

        assert (recent["sessionId"], recent["statusCode"]) == (session, 200)
        assert "messages" not in recent

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"sessionId": ""}, "userId (in profile) and sessionId required"),
            ({}, "userId (in profile) and sessionId required"),
            ({"sessionId": "has space"}, "sessionId is not a session id"),
            ({"sessionId": {"$gt": ""}}, "sessionId is not a session id"),
            ({"sessionId": "s-1", "cursor": "abc"}, "cursor and limit must be whole numbers"),
            ({"sessionId": "s-1", "limit": [5]}, "cursor and limit must be whole numbers"),
            ({"sessionId": "s-1", "cursor": True}, "cursor and limit must be whole numbers"),
        ],
    )
    async def test_an_invalid_history_request_is_a_400(self, serve, fields, message):
        history = await _act(ALICE, "getSessionHistory", **fields)

        assert (history["error"], history["message"], history["statusCode"]) == ("ValidationError", message, 400)

    async def test_a_caller_nobody_identified_is_a_400(self, serve):
        claims = TokenClaims(user_id="", email="", groups=[])
        with patch("coa_serve.main.extract_jwt_claims", return_value=claims):
            recent = await _invoke_collect({"action": "getRecentSession", "namespace": NS})
            history = await _invoke_collect({"action": "getSessionHistory", "sessionId": "s-1"})

        assert (recent["statusCode"], history["statusCode"]) == (400, 400)

    async def test_neither_action_is_ever_resolved_as_a_question(self, serve):
        session = await _ask(serve, ALICE, "north sales?")
        asked = len(serve.seen)

        await _act(ALICE, "getRecentSession", namespace=NS)
        await _act(ALICE, "getSessionHistory", sessionId=session, cursor=99, limit=1000)
        await _act(ALICE, "getSessionHistory", sessionId="never-registered")

        assert len(serve.seen) == asked
