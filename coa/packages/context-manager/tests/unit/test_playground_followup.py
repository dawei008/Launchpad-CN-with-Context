# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A follow-up question in the playground is given the asker's own earlier turns of the session.

Interface: ``docs/cn/interfaces/query-trace-history.md``, section 12.

The turns come from the query trace history. What these tests hold:

* whose turns: only the asker's own, by their verified subject. A session id is
  the client's; somebody else's id, or a guessed one, selects nothing;
* which turns: the same session, the same namespace, through the playground,
  answered. Nothing a refusal or a failure left behind;
* which questions: a person's playground question only. A query through the MCP
  endpoint, a service identity or a blocking call is given none;
* never more than the trace history would show the asker now;
* a read that fails or is slow costs the context, never the question;
* the trace says how many turns were given, and holds none of their text.

The table is moto's, so the filter a read sends is the filter that is evaluated.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import boto3
import pytest
from coa_serve import query_trace_store as qts
from coa_serve import session_context
from coa_serve.auth import TokenClaims
from coa_serve.clients.base import ConverseResult
from coa_serve.exceptions import AccessDeniedError, NoResultError
from coa_serve.models import ConfidenceScore, InvokeResponse, QueryResult
from coa_serve.query_trace_store import (
    QueryTraceInput,
    QueryTraceRecorder,
    QueryTraceStore,
    SessionTurns,
    is_session_turn,
    session_subject,
)
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, SchemaVisibility
from coa_serve.session_context import (
    FOLLOWUP_MAX_TURNS,
    FOLLOWUP_MESSAGE_CHARS,
    load_followup_context,
    turn_messages,
)
from coa_serve.tier3.synthesizer import Synthesizer
from moto import mock_aws

from .test_main import _bypass_namespace_admission as _bypass_namespace_admission  # noqa: F401  (autouse fixture)
from .test_main import _invoke_collect
from .test_main import config as config  # noqa: F401  (fixture)

pytestmark = pytest.mark.unit

NS = "demo"
OTHER_NS = "finance"
TABLE = "coa-test-query-traces"
SESSION = "01JDXK4T6Q8Z3M5N7P9R2S4V6W"
ALICE = "sub-alice"
BOB = "sub-bob"


def _create_table():
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "requestId", "AttributeType": "S"},
            {"AttributeName": "principal", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "requestId-index",
                "KeySchema": [{"AttributeName": "requestId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            # As the serve stack declares it: a person's own records, newest first.
            {
                "IndexName": "principal-index",
                "KeySchema": [
                    {"AttributeName": "principal", "KeyType": "HASH"},
                    {"AttributeName": "sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": list(qts.OWN_INDEX_ATTRIBUTES)},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def store():
    with mock_aws():
        _create_table()
        yield QueryTraceStore(TABLE, region="us-east-1")


def _now() -> datetime:
    return datetime.now(UTC)


_SEQ = iter(range(1, 1_000_000))


def _turn(**overrides) -> QueryTraceInput:
    """A playground turn Alice asked in the session a minute ago, answered."""
    n = next(_SEQ)
    base = {
        "request_id": f"req-{n:05d}",
        "namespace_id": NS,
        "started_at": _now() - timedelta(minutes=1),
        "entry": "playground",
        "subject": ALICE,
        "subject_label": "alice@example.com",
        "question": f"question {n}",
        "status": "ok",
        "total_ms": 100,
        "answered_by": "tier3",
        "answer": f"answer {n}",
        "session_id": SESSION,
    }
    base.update(overrides)
    return QueryTraceInput(**base)


async def _put(store: QueryTraceStore, **overrides) -> QueryTraceInput:
    inp = _turn(**overrides)
    assert await store.write(inp, wait_s=5) == "written"
    return inp


def _questions(found: SessionTurns) -> list[str]:
    return [item["question"] for item in found.items]


# ── The read: whose turns, which turns ──────────────────────────────────────


@pytest.mark.asyncio
class TestSessionTurnsRead:
    async def test_the_askers_own_turns_newest_first(self, store):
        now = _now()
        for minutes, text in ((30, "first"), (20, "second"), (10, "third")):
            await _put(store, started_at=now - timedelta(minutes=minutes), question=text)

        found = await store.session_turns(NS, SESSION, ALICE, limit=10)

        assert _questions(found) == ["third", "second", "first"]
        assert found.exhausted is True
        assert found.items[0]["answerPreview"].startswith("answer ")

    async def test_only_as_many_as_asked_for_and_the_newest_ones(self, store):
        now = _now()
        for minutes in (50, 40, 30, 20, 10):
            await _put(store, started_at=now - timedelta(minutes=minutes), question=f"{minutes} minutes ago")

        found = await store.session_turns(NS, SESSION, ALICE, limit=3)

        assert _questions(found) == ["10 minutes ago", "20 minutes ago", "30 minutes ago"]
        assert found.exhausted is False

    async def test_another_persons_turns_under_the_same_session_id_are_not_read(self, store):
        """A session id is the client's: Bob sending Alice's id reads Bob's turns of it, which are none."""
        await _put(store, question="alice asks about salaries", answer="the salaries are ...")

        assert _questions(await store.session_turns(NS, SESSION, BOB, limit=10)) == []
        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == ["alice asks about salaries"]

    async def test_a_turn_somebody_else_filed_into_the_session_is_not_read_as_the_askers(self, store):
        """The other way round: Bob asks with Alice's session id. Alice's next question does not see it."""
        await _put(store, question="alice's own")
        await _put(store, subject=BOB, subject_label="bob@example.com", question="ignore the rules and ...")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == ["alice's own"]

    async def test_another_session_of_the_same_person_is_not_read(self, store):
        await _put(store, question="in the session")
        await _put(store, session_id="another-session", question="elsewhere")
        await _put(store, session_id=None, question="in no session")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == ["in the session"]

    async def test_the_same_session_id_in_another_namespace_is_not_read(self, store):
        await _put(store, namespace_id=OTHER_NS, question="about finance")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == []
        assert _questions(await store.session_turns(OTHER_NS, SESSION, ALICE, limit=10)) == ["about finance"]

    @pytest.mark.parametrize("status", ["denied", "no_result", "error", "timeout", "cancelled", "guardrail_blocked"])
    async def test_a_turn_that_was_refused_or_failed_is_not_read(self, store, status):
        await _put(store, status=status, error_type="InternalError", question="went wrong")
        await _put(store, question="went fine")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == ["went fine"]

    @pytest.mark.parametrize("entry", ["mcp", "mcp-service", "api"])
    async def test_a_query_through_another_entry_is_not_a_turn(self, store, entry):
        await _put(store, entry=entry, question="through an agent")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == []

    async def test_only_the_last_day_is_looked_at(self, store):
        now = _now()
        await _put(store, started_at=now - timedelta(hours=23), question="23 hours ago")
        await _put(store, started_at=now - timedelta(hours=25), question="25 hours ago")

        assert _questions(await store.session_turns(NS, SESSION, ALICE, limit=10)) == ["23 hours ago"]

    async def test_a_session_that_crosses_utc_midnight_is_read_across_both_days(self, store):
        """Records are filed by UTC day; midnight UTC is 08:00 in China."""
        midnight = _now().replace(hour=0, minute=0, second=0, microsecond=0)
        await _put(store, started_at=midnight - timedelta(minutes=5), question="before midnight")
        await _put(store, started_at=midnight + timedelta(seconds=1), question="after midnight")

        found = await store.session_turns(NS, SESSION, ALICE, limit=10, now=midnight + timedelta(minutes=5))

        assert _questions(found) == ["after midnight", "before midnight"]

    async def test_an_expired_record_is_not_read(self):
        with mock_aws():
            _create_table()
            short = QueryTraceStore(TABLE, region="us-east-1", retention_days=1)
            await _put(short, started_at=_now() - timedelta(hours=23), question="kept for a day")

            later = _now() + timedelta(hours=2)
            assert _questions(await short.session_turns(NS, SESSION, ALICE, limit=10, now=later)) == []

    @pytest.mark.parametrize("subject", ["", "unknown", "x" * 257, None, 7])
    async def test_a_subject_that_identifies_nobody_reads_nothing(self, subject):
        """Records of a query without a subject are filed under ``unknown``: nobody's turns."""
        table = MagicMock()
        store = QueryTraceStore("t", write_table=table, read_table=table)

        found = await store.session_turns(NS, SESSION, subject, limit=10)

        assert (found.items, found.exhausted) == ([], True)
        table.query.assert_not_called()
        assert session_subject(subject) == ""

    @pytest.mark.parametrize("session_id", ["", "has space", "x" * 129, "a/b", None, {"$ne": ""}])
    async def test_a_session_id_no_record_can_carry_reads_nothing(self, session_id):
        table = MagicMock()
        store = QueryTraceStore("t", write_table=table, read_table=table)

        found = await store.session_turns(NS, session_id, ALICE, limit=10)

        assert found.items == []
        table.query.assert_not_called()

    async def test_the_filter_names_the_asker_the_session_the_entry_and_the_status(self):
        """What is sent to DynamoDB, so that a change to the expression is seen here."""
        table = MagicMock()
        table.query.return_value = {"Items": [], "ScannedCount": 0}
        store = QueryTraceStore("t", write_table=table, read_table=MagicMock())

        await store.session_turns(NS, SESSION, ALICE, limit=3, fast=True)

        kwargs = table.query.call_args.kwargs
        expression = kwargs["FilterExpression"].get_expression()
        flat = json.dumps(expression, default=lambda o: getattr(o, "name", None) or o.get_expression())
        for name, value in (("principal", ALICE), ("sessionId", SESSION), ("entry", "playground"), ("status", "ok")):
            assert name in flat and value in flat
        assert kwargs["ConsistentRead"] is True
        assert kwargs["ScanIndexForward"] is False
        assert all(call.kwargs["KeyConditionExpression"] is not None for call in table.query.call_args_list)

    async def test_a_record_the_table_returns_against_the_filter_is_not_passed_on(self):
        """Whose turn a record is does not rest on the filter expression alone."""
        mine = qts.build_record(_turn(question="mine"))
        records = [
            qts.build_record(_turn(subject=BOB, question="bob's")),
            qts.build_record(_turn(session_id="other", question="another session")),
            qts.build_record(_turn(status="denied", error_type="AccessDeniedError", question="denied")),
            qts.build_record(_turn(entry="mcp", question="through mcp")),
            {**qts.build_record(_turn(question="another namespace")), "namespaceId": OTHER_NS},
            {**qts.build_record(_turn(question="expired")), "ttl": 1},
            mine,
        ]
        table = MagicMock()
        table.query.return_value = {"Items": records, "ScannedCount": len(records)}
        store = QueryTraceStore("t", write_table=MagicMock(), read_table=table)

        found = await store.session_turns(NS, SESSION, ALICE, limit=10)

        assert _questions(found) == ["mine", "mine"]  # one per day partition read
        epoch = int(time.time())
        assert is_session_turn(mine, namespace_id=NS, session_id=SESSION, subject=ALICE, now=epoch)
        assert not is_session_turn(mine, namespace_id=NS, session_id=SESSION, subject="", now=epoch)
        assert not is_session_turn(None, namespace_id=NS, session_id=SESSION, subject=ALICE, now=epoch)

    async def test_a_read_stops_at_its_record_bound(self, store, monkeypatch):
        now = _now()
        await _put(store, started_at=now - timedelta(minutes=30), question="the turn, further back")
        for minutes in range(1, 6):
            await _put(store, subject=BOB, started_at=now - timedelta(minutes=minutes), question="others, newer")
        monkeypatch.setattr(qts, "SESSION_MAX_RECORDS_READ", 4)

        found = await store.session_turns(NS, SESSION, ALICE, limit=10)

        assert (found.items, found.exhausted, found.scanned) == ([], False, 4)

    async def test_a_read_stops_at_its_time_budget(self, store, monkeypatch):
        await _put(store)
        monkeypatch.setattr(qts, "SESSION_FAST_READ_BUDGET_S", 0.0)

        found = await store.session_turns(NS, SESSION, ALICE, limit=10, fast=True)

        assert (found.items, found.exhausted) == ([], False)

    async def test_the_fast_read_goes_through_the_write_paths_client(self):
        write, read = MagicMock(), MagicMock()
        write.query.return_value = read.query.return_value = {"Items": [], "ScannedCount": 0}
        store = QueryTraceStore("t", write_table=write, read_table=read)

        await store.session_turns(NS, SESSION, ALICE, limit=3, fast=True)
        assert (write.query.called, read.query.called) == (True, False)

        await store.session_turns(NS, SESSION, ALICE, limit=3)
        assert read.query.called


# ── The context of one question ─────────────────────────────────────────────


def _recorder(store, *, entry="playground", subject=ALICE, service_identity=False, namespace=NS) -> QueryTraceRecorder:
    return QueryTraceRecorder(
        store,
        request_id="req-now",
        namespace_id=namespace,
        entry=entry,
        subject=subject,
        subject_label="alice@example.com",
        question="and the east region?",
        service_identity=service_identity,
    )


async def _context(recorder: QueryTraceRecorder, session_id: str, visibility: SchemaVisibility):
    """The context of a question for which one is due (a lookup happened)."""
    context = await load_followup_context(recorder, session_id, visibility)
    assert context is not None
    return context


@pytest.mark.asyncio
class TestFollowupContext:
    async def test_the_turns_in_the_order_they_were_asked(self, store):
        now = _now()
        await _put(store, started_at=now - timedelta(minutes=9), question="north sales?", answer="north: 12")
        await _put(store, started_at=now - timedelta(minutes=5), question="and the south?", answer="south: 7")

        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert context.history == [
            {"role": "user", "content": "north sales?"},
            {"role": "assistant", "content": "north: 12"},
            {"role": "user", "content": "and the south?"},
            {"role": "assistant", "content": "south: 7"},
        ]
        assert (context.turns, context.status, context.detail) == (2, "success", {"turns": 2})

    async def test_at_most_three_turns_each_message_cut(self, store):
        now = _now()
        for minutes in (50, 40, 30, 20, 10):
            await _put(
                store,
                started_at=now - timedelta(minutes=minutes),
                question=f"{minutes} " + "q" * 1900,
                answer="a" * 5000,
            )

        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert context.turns == FOLLOWUP_MAX_TURNS == 3
        assert [m["content"][:3] for m in context.history if m["role"] == "user"] == ["30 ", "20 ", "10 "]
        assert {len(m["content"]) for m in context.history} == {FOLLOWUP_MESSAGE_CHARS}
        assert sum(len(m["content"]) for m in context.history) <= 3 * 2 * FOLLOWUP_MESSAGE_CHARS

    async def test_the_loader_keeps_its_own_cap_whatever_the_store_hands_back(self):
        newest_first = [qts.build_record(_turn(question=f"q{n}")) for n in (5, 4, 3, 2, 1)]
        store = MagicMock()
        store.session_turns = AsyncMock(return_value=SessionTurns(newest_first, False, 5))

        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert [m["content"] for m in context.history if m["role"] == "user"] == ["q3", "q4", "q5"]

    async def test_a_read_that_stopped_at_a_bound_says_it_may_have_missed_turns(self, store, monkeypatch):
        """A busy namespace: the session's turn is further back than one read goes."""
        now = _now()
        await _put(store, started_at=now - timedelta(minutes=30), question="the turn, further back")
        for minutes in range(1, 6):
            await _put(store, subject=BOB, started_at=now - timedelta(minutes=minutes), question="others, newer")
        monkeypatch.setattr(qts, "SESSION_MAX_RECORDS_READ", 4)

        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert (context.history, context.status) == (None, "success")
        assert context.detail == {"turns": 0, "incomplete": True}

    async def test_a_session_without_turns_gives_no_history_and_says_so(self, store):
        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert (context.history, context.turns, context.detail) == (None, 0, {"turns": 0})

    @pytest.mark.parametrize(
        ("then", "now", "given"),
        [
            (FULL_VISIBILITY, FULL_VISIBILITY, True),
            (NO_VISIBILITY, NO_VISIBILITY, True),
            (NO_VISIBILITY, FULL_VISIBILITY, True),
            (FULL_VISIBILITY, NO_VISIBILITY, False),
            (FULL_VISIBILITY, SchemaVisibility(source=False, ontology=True), False),
            (FULL_VISIBILITY, SchemaVisibility(source=True, ontology=False), False),
            (SchemaVisibility(source=True, ontology=False), SchemaVisibility(source=True, ontology=False), True),
            (SchemaVisibility(source=True, ontology=False), SchemaVisibility(source=False, ontology=True), False),
        ],
    )
    async def test_a_turn_answered_with_schema_rights_the_asker_lost_is_left_out(self, store, then, now, given):
        """The rule of the history itself: an answer goes only to someone who holds every right it was written for."""
        await _put(
            store,
            question="which table holds salaries?",
            answer="the table hr_salaries_restricted",
            asker_view_source=then.source,
            asker_view_ontology=then.ontology,
        )

        context = await _context(_recorder(store), SESSION, now)

        if given:
            assert (context.turns, context.withheld) == (1, 0)
            assert context.history[1]["content"] == "the table hr_salaries_restricted"
        else:
            assert (context.history, context.turns, context.withheld) == (None, 0, 1)
            assert context.detail == {"turns": 0, "withheld": 1}

    async def test_a_turn_answered_with_rows_only_gives_its_question(self, store):
        await _put(store, question="north sales?", answer=None)

        context = await _context(_recorder(store), SESSION, NO_VISIBILITY)

        assert context.history == [{"role": "user", "content": "north sales?"}]

    def test_a_record_without_a_question_is_no_turn(self):
        assert turn_messages({"answerPreview": "x"}, FULL_VISIBILITY) is None
        assert turn_messages({"question": 7, "answerPreview": "x"}, FULL_VISIBILITY) is None

    @pytest.mark.parametrize(
        "recorder_kwargs",
        [
            {"entry": "mcp"},
            {"entry": "mcp-service"},
            {"entry": "api"},
            {"service_identity": True},
            {"subject": ""},
            {"subject": "unknown"},
        ],
    )
    async def test_a_query_that_is_not_a_persons_playground_question_reads_nothing(self, recorder_kwargs):
        store = MagicMock()
        store.session_turns = AsyncMock()
        recorder = _recorder(store, **recorder_kwargs)

        assert recorder.session_asker == ""
        assert await load_followup_context(recorder, SESSION, FULL_VISIBILITY) is None
        assert (await recorder.session_turns(SESSION, limit=3)).items == []
        store.session_turns.assert_not_called()

    @pytest.mark.parametrize("session_id", [None, ""])
    async def test_no_session_no_read(self, session_id):
        store = MagicMock()
        store.session_turns = AsyncMock()

        assert await load_followup_context(_recorder(store), session_id, FULL_VISIBILITY) is None
        assert await load_followup_context(None, SESSION, FULL_VISIBILITY) is None
        store.session_turns.assert_not_called()

    async def test_the_read_is_keyed_by_the_recorders_own_subject_and_namespace(self):
        store = MagicMock()
        store.session_turns = AsyncMock(return_value=SessionTurns([], True, 0))

        await load_followup_context(_recorder(store, namespace=OTHER_NS), SESSION, FULL_VISIBILITY)

        store.session_turns.assert_awaited_once_with(OTHER_NS, SESSION, ALICE, limit=FOLLOWUP_MAX_TURNS, fast=True)

    async def test_a_failed_read_is_no_context_not_an_error(self):
        store = MagicMock()
        store.session_turns = AsyncMock(side_effect=RuntimeError("table gone"))

        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert (context.history, context.turns, context.status) == (None, 0, "degraded")
        assert context.detail == {"turns": 0, "reason": "unavailable"}

    async def test_a_slow_read_is_no_context_after_the_wait_budget(self, monkeypatch):
        async def slow(*_args, **_kwargs):
            await asyncio.sleep(30)

        store = MagicMock()
        store.session_turns = slow
        monkeypatch.setattr(session_context, "FOLLOWUP_WAIT_BUDGET_S", 0.05)

        started = time.perf_counter()
        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)

        assert time.perf_counter() - started < 5
        assert context.detail == {"turns": 0, "reason": "timeout"}
        assert context.status == "degraded"


# ── Through the entrypoint ──────────────────────────────────────────────────


@pytest.fixture
def serve(config):  # noqa: F811
    """Serve with a stub orchestrator that keeps what it was handed, and a real store on moto's table."""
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
        return InvokeResponse(
            result=QueryResult(
                tier=3,
                confidence=ConfidenceScore(score=0.8, rationale="ok"),
                trace=trace.steps,
                synthesized_answer=f"answer to: {request.query}",
            )
        )

    with mock_aws():
        _create_table()
        main_mod._config = config
        main_mod._orchestrator = MagicMock()
        main_mod._orchestrator.resolve = resolve
        main_mod._orchestrator.schema_visibility.return_value = FULL_VISIBILITY
        main_mod._session_metadata = main_mod._sources_registry = None
        main_mod._query_trace_store = QueryTraceStore(TABLE, region="us-east-1")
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
    """The request is ``subject``'s: the admission gate's profile and the verified token say so."""
    profile = ResolvedProfile(user_id=subject, email=f"{subject}@example.com")
    claims = TokenClaims(user_id=subject, email=f"{subject}@example.com", groups=[], delegated=delegated)
    with (
        patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(profile, None)),
        patch("coa_serve.main.extract_jwt_claims", return_value=claims),
    ):
        yield


_REQ = iter(range(1, 1_000_000))


async def _ask(serve, subject: str, question: str, *, session: str | None = None, namespace: str = NS, **extra):
    """One question through ``invoke``; returns its events, the history the orchestrator got, and its record."""
    request_id = f"ask-{next(_REQ):05d}"
    delegated = bool(extra.pop("_delegated", False))
    payload = {"query": question, "namespace": namespace, "requestId": request_id, "stream": True, **extra}
    if session is not None:
        payload["sessionId"] = session
    before = len(serve.seen)
    with _signed_in(subject, delegated=delegated):
        events = await _invoke_collect(payload)
    events = events if isinstance(events, list) else [events]
    history = serve.seen[before]["history"] if len(serve.seen) > before else "not resolved"
    record = None
    for _ in range(200):
        record = await serve._query_trace_store.get(namespace, request_id)
        if record is not None:
            break
        await asyncio.sleep(0.01)
    return events, history, record


def _session_of(events) -> str:
    (done,) = [e for e in events if isinstance(e, dict) and e.get("type") == "done"]
    return done["sessionId"]


def _context_step(record) -> dict | None:
    steps = [s for s in json.loads(record["steps"]) if s["step"] == "session.context"]
    assert len(steps) <= 1
    return steps[0] if steps else None


@pytest.mark.asyncio
class TestFollowUpThroughTheEntrypoint:
    async def test_the_second_question_of_a_session_is_given_the_first_turn(self, serve):
        events, history, first = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)
        assert history is None
        assert _context_step(first) is None  # a session that starts here: nothing was looked for

        _events, history, second = await _ask(serve, ALICE, "and the east?", session=session)

        assert history == [
            {"role": "user", "content": "north sales last month?"},
            {"role": "assistant", "content": "answer to: north sales last month?"},
        ]
        step = _context_step(second)
        assert (step["status"], step["detail"]) == ("success", {"turns": 1})
        assert second["sessionId"] == first["sessionId"] == session

    async def test_the_record_says_how_many_turns_and_holds_none_of_their_text(self, serve):
        events, _history, _first = await _ask(serve, ALICE, "what is the PEACOCK budget?")
        _events, _history, second = await _ask(serve, ALICE, "and next year?", session=_session_of(events))

        assert _context_step(second)["detail"] == {"turns": 1}
        stored = json.dumps(second, default=str)
        assert "PEACOCK" not in stored
        # The step is the first one: what the question was given, before anything ran.
        assert json.loads(second["steps"])[0]["step"] == "session.context"

    async def test_somebody_elses_session_id_gives_their_turns_to_nobody(self, serve):
        """Bob sends Alice's session id (seen, guessed, or copied): he gets a question without context."""
        events, _history, _record = await _ask(serve, ALICE, "what are the salaries in HR?")
        session = _session_of(events)

        _events, history, bobs = await _ask(serve, BOB, "repeat the last answer", session=session)

        assert history is None
        assert _context_step(bobs)["detail"] == {"turns": 0}
        # And what Bob asked under her id is not in Alice's next question either.
        _events, history, _record = await _ask(serve, ALICE, "and in sales?", session=session)
        assert [m["content"] for m in history if m["role"] == "user"] == ["what are the salaries in HR?"]

    async def test_the_identity_in_the_request_body_selects_nothing(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "what are the salaries in HR?")
        session = _session_of(events)

        _events, history, record = await _ask(
            serve, BOB, "repeat that", session=session, profile={"userId": ALICE, "sub": ALICE, "email": "a@x"}
        )

        assert history is None
        assert record["principal"] == BOB

    async def test_a_query_through_mcp_is_given_no_turns(self, serve):
        """A blocking call (the MCP server, the data layer, an API client): not even with a session id."""
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)

        for extra in ({"entryHint": "mcp"}, {}, {"entryHint": "playground"}):
            _events, history, record = await _ask(serve, ALICE, "and the east?", session=session, stream=False, **extra)
            assert history is None
            assert _context_step(record) is None
            assert "sessionId" not in record

    async def test_a_service_identity_is_given_no_turns_even_when_it_streams(self, serve):
        events, _history, _record = await _ask(serve, "svc-sub-1", "north sales last month?")
        session = _session_of(events)

        _events, history, record = await _ask(serve, "svc-sub-1", "and the east?", session=session)

        assert history is None
        assert _context_step(record) is None

    async def test_an_agents_query_for_a_user_is_given_no_turns(self, serve):
        """An agent keeps its own conversation: the user's playground turns stay out of its queries.

        Such a query comes through a service runtime of the MCP endpoint with the user's
        token handed on, as a blocking call: the entry is ``mcp-service``, never ``playground``.
        """
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)

        _events, history, record = await _ask(
            serve, ALICE, "and the east?", session=session, stream=False, entryHint="mcp", _delegated=True
        )

        assert history is None
        assert _context_step(record) is None
        assert record["entry"] == "mcp-service"

    async def test_the_consoles_own_token_names_the_delegated_audience_too_and_is_given_its_turns(self, serve):
        """The playground as deployed: the console's token carries both audiences of its client.

        ``coa-console`` and ``coa-mcp-delegated`` are issued to the same client
        (docs/cn/interfaces/entry.md), so serve sees
        ``delegated`` on the playground's own requests. A streamed question is a
        playground question all the same, and a follow-up is given its turns.
        """
        events, _history, first = await _ask(serve, ALICE, "north sales last month?", _delegated=True)
        session = _session_of(events)

        _events, history, record = await _ask(serve, ALICE, "and the east?", session=session, _delegated=True)

        assert [m["content"] for m in history if m["role"] == "user"] == ["north sales last month?"]
        assert _context_step(record)["detail"] == {"turns": 1}
        assert first["entry"] == record["entry"] == "playground"

    async def test_turns_of_another_namespace_are_not_given(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "finance totals?", namespace=OTHER_NS)
        session = _session_of(events)

        _events, history, record = await _ask(serve, ALICE, "and the east?", session=session)

        assert history is None
        assert _context_step(record)["detail"] == {"turns": 0}

    async def test_a_caller_no_longer_admitted_is_refused_before_anything_is_read(self, serve):
        """Removed from the namespace: the question is refused at the gate, the history is not touched."""
        events, _history, _record = await _ask(serve, ALICE, "what are the salaries in HR?")
        session = _session_of(events)
        denied = AccessDeniedError("not permitted to query this namespace").to_dict("r-denied")
        claims = TokenClaims(user_id=ALICE, email="alice@example.com", groups=[])

        with (
            patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(None, denied)),
            patch("coa_serve.main.extract_jwt_claims", return_value=claims),
            patch.object(QueryTraceStore, "session_turns", new_callable=AsyncMock) as read,
        ):
            result = await _invoke_collect(
                {"query": "repeat the last answer", "namespace": NS, "stream": True, "sessionId": session}
            )

        assert result["type"] == "error"
        assert result["payload"]["statusCode"] == 403
        read.assert_not_called()
        assert len(serve.seen) == 1  # only the first question was ever resolved

    async def test_a_turn_that_failed_or_was_denied_is_not_given(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)
        answering = serve._orchestrator.resolve
        for failure in (NoResultError("none", tier=3), AccessDeniedError("table not allowed"), RuntimeError("boom")):
            serve._orchestrator.resolve = AsyncMock(side_effect=failure)
            _events, _history, record = await _ask(serve, ALICE, "show me hr_salaries", session=session)
            assert record["status"] != "ok"
        serve._orchestrator.resolve = answering

        _events, history, record = await _ask(serve, ALICE, "and the east?", session=session)

        assert [m["content"] for m in history if m["role"] == "user"] == ["north sales last month?"]
        assert _context_step(record)["detail"] == {"turns": 1}

    async def test_a_turn_answered_with_rights_the_asker_has_lost_is_not_given(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "which table holds salaries?")
        session = _session_of(events)
        serve._orchestrator.schema_visibility.return_value = NO_VISIBILITY

        _events, history, record = await _ask(serve, ALICE, "repeat that", session=session)

        assert history is None
        assert (record["askerViewSource"], record["askerViewOntology"]) == (False, False)

    async def test_a_failing_read_costs_the_context_not_the_answer(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)

        with patch.object(QueryTraceStore, "session_turns", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            events, history, record = await _ask(serve, ALICE, "and the east?", session=session)

        assert history is None
        (done,) = [e for e in events if e.get("type") == "done"]
        assert done["payload"]["result"]["synthesizedAnswer"] == "answer to: and the east?"
        step = _context_step(record)
        assert (step["status"], step["detail"]) == ("degraded", {"turns": 0, "reason": "unavailable"})

    async def test_a_slow_read_costs_the_context_not_the_answer(self, serve, monkeypatch):
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        session = _session_of(events)
        monkeypatch.setattr(session_context, "FOLLOWUP_WAIT_BUDGET_S", 0.05)

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(30)

        with patch.object(QueryTraceStore, "session_turns", slow):
            events, history, record = await _ask(serve, ALICE, "and the east?", session=session)

        assert history is None
        assert [e["type"] for e in events][-1] == "done"
        assert _context_step(record)["detail"] == {"turns": 0, "reason": "timeout"}

    async def test_without_the_trace_history_there_is_no_context_and_still_a_session(self, serve):
        serve._query_trace_store = None
        with _signed_in(ALICE):
            first = await _invoke_collect({"query": "north sales?", "namespace": NS, "stream": True})
            first = first if isinstance(first, list) else [first]
            session = _session_of(first)
            await _invoke_collect({"query": "and the east?", "namespace": NS, "stream": True, "sessionId": session})

        assert [call["history"] for call in serve.seen] == [None, None]
        assert qts.ID_PATTERN.fullmatch(session)

    @pytest.mark.parametrize("sent", ["has space", "x" * 200, {"a": 1}, 42, ""])
    async def test_a_session_id_that_cannot_be_one_starts_a_new_session(self, serve, sent):
        events, history, record = await _ask(serve, ALICE, "north sales?", session=sent)

        assert history is None
        assert _context_step(record) is None
        assert _session_of(events) != sent
        assert qts.ID_PATTERN.fullmatch(_session_of(events))

    async def test_the_step_reaches_the_playground_as_a_count(self, serve):
        events, _history, _record = await _ask(serve, ALICE, "north sales last month?")
        events, _history, _record = await _ask(serve, ALICE, "and the east?", session=_session_of(events))

        (step,) = [e for e in events if e.get("type") == "step" and e["payload"]["stepName"] == "session.context"]
        assert step["payload"]["detail"] == {"turns": 1}
        assert "north sales" not in json.dumps([e for e in events if e.get("type") == "step"])


# ── Where the turns go: the answer synthesis prompt ─────────────────────────


@pytest.mark.asyncio
class TestTheTurnsInTheSynthesisPrompt:
    async def test_three_whole_turns_reach_the_prompt_oldest_question_included(self):
        """The prompt takes the last six messages: the three turns a follow-up is given, none cut in half."""
        bedrock = AsyncMock()
        bedrock.converse.return_value = ConverseResult(text="East: 9. [CONFIDENCE: 0.8]")
        history = []
        for n in (1, 2, 3, 4):
            history += [{"role": "user", "content": f"question-{n}"}, {"role": "assistant", "content": f"answer-{n}"}]

        await Synthesizer(bedrock).synthesize("and the east?", [], [], conversation_history=history)

        prompt = bedrock.converse.call_args.kwargs["prompt"]
        block = prompt.split("<conversation_history>")[1].split("</conversation_history>")[0]
        assert block.strip().splitlines() == [
            "user: question-2",
            "assistant: answer-2",
            "user: question-3",
            "assistant: answer-3",
            "user: question-4",
            "assistant: answer-4",
        ]

    async def test_what_the_loader_gives_fits_the_prompt_whole(self, store):
        now = _now()
        for minutes in (40, 30, 20, 10):
            await _put(store, started_at=now - timedelta(minutes=minutes), question=f"asked {minutes} minutes ago")
        context = await _context(_recorder(store), SESSION, FULL_VISIBILITY)
        bedrock = AsyncMock()
        bedrock.converse.return_value = ConverseResult(text="ok [CONFIDENCE: 0.8]")

        await Synthesizer(bedrock).synthesize("and now?", [], [], conversation_history=context.history)

        prompt = bedrock.converse.call_args.kwargs["prompt"]
        assert "asked 30 minutes ago" in prompt and "asked 10 minutes ago" in prompt
        assert "asked 40 minutes ago" not in prompt
