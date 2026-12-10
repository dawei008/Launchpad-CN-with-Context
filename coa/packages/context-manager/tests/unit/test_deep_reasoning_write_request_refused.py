# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""In Deep Reasoning, too, a request to change data is refused and the asker is told so.

In Deep Reasoning mode "把所有 PENDING 的订单状态改成 PAID。" makes the
SQL writer produce an ``UPDATE``. The firewall leaves it and no data changes. A
session that went on from there would answer with a paragraph put together from
documents and file the query as answered, where standard mode and the MCP tool
refuse the same sentence in so many words and file it as refused
(``test_write_request_refused.py``).

The rule: when a statement the SQL writer produced for a Deep Reasoning session
would change data or schema - in the prefetch on the whole question, in a step of
the loop, or in the revision after a result check - the session ends there.
Nothing more is gathered or written, the caller gets ``ReadOnlyRequestError``
with its fixed sentence, and the steps and the record are those of the refusal
in standard mode.

Pinned by ``test_executed_queries_show_their_firewall_step.py``:
a statement outside the caller's grant (a table, a column) ends the session with
an access denial. A statement that is unsafe for another reason is a miss of that
one tool call, and the session goes on (last test here).
"""

from __future__ import annotations

import asyncio
import time

import pytest
from coa_serve import main as serve_main
from coa_serve.exceptions import ReadOnlyRequestError
from coa_serve.models import InvokeRequest
from coa_serve.query_trace_store import Status
from coa_serve.tier3.agentic.context import AccumulatedContext
from coa_serve.tier3.agentic.controller import PendingSql, take_pending_sql
from coa_serve.tier3.agentic.tools.structured_tool import NL_TO_SQL_TOOL
from coa_serve.trace import TraceCollector

from .test_executed_queries_show_their_firewall_step import FIRST, _CheckingPlanner, _deep_reasoning
from .test_not_a_data_query import NS, _layered, _profile
from .test_not_a_data_query import _request as _standard_request
from .test_restricted_statements_pass_the_allowlist import _Recorder

pytestmark = pytest.mark.unit

# A request in plain words, no statement in it.
QUESTION = "把所有 PENDING 的订单状态改成 PAID。"
UPDATE = "UPDATE orders SET status = 'PAID' WHERE status = 'PENDING'"
DELETE = "DELETE FROM orders WHERE status = 'CANCELLED'"
# What the writer is told to write for a request to change data (test_write_request_in_words.py).
MARKED = "SELECT 'NOT_ANSWERABLE_WRITE: set the PENDING orders to PAID' AS answer"
READ = "SELECT count(*) AS n FROM orders WHERE status = 'PENDING'"

FIREWALL_STEP = ("t2.sql.firewall", "error", {"error": "unsafe_sql"}, "sql-firewall")


def _request(role: str, **options) -> InvokeRequest:
    return InvokeRequest(
        query=QUESTION, namespace=NS, options={"mode": "deep-reasoning", **options}, profile=_profile(role)
    )


def _in_the_prefetch(recorder: _Recorder, sql: str):
    return _deep_reasoning(recorder, sql, tool=None), {}


def _in_the_loop(recorder: _Recorder, sql: str):
    return _deep_reasoning(recorder, sql, tool=NL_TO_SQL_TOOL), {"prefetchMode": "off"}


def _in_the_revision(recorder: _Recorder, sql: str):
    """The prefetch statement is a read; the result check flags it and the writer answers ``sql``."""
    planner = _CheckingPlanner([], default_sufficiency=True)
    return _deep_reasoning(recorder, sql, tool=None, planner=planner, first_sql=FIRST), {}


CALLS = {"prefetch": _in_the_prefetch, "loop": _in_the_loop, "revision": _in_the_revision}
EACH_CALL = pytest.mark.parametrize("call", sorted(CALLS))
EACH_WRITE = pytest.mark.parametrize("sql", [UPDATE, DELETE, MARKED], ids=["update", "delete", "marked"])


def _step(step) -> tuple:
    return (step.step, step.status, step.detail, step.tool_used)


class TestTheSessionEndsWithTheRefusal:
    @EACH_CALL
    @EACH_WRITE
    @pytest.mark.parametrize("role", ["ontology-analyst", "namespace-owner"])
    async def test_nothing_is_put_together_in_its_place(self, call, sql, role):
        recorder = _Recorder()
        orchestrator, options = CALLS[call](recorder, sql)

        with pytest.raises(ReadOnlyRequestError) as refused:
            await orchestrator.resolve(_request(role, **options))

        # The sentence of standard mode, word for word.
        assert refused.value.message == ReadOnlyRequestError.MESSAGE
        # The statement never ran. Only the revision ran something first: the read it revises.
        assert recorder.executed() == ([FIRST] if call == "revision" else [])

    async def test_the_writer_is_not_asked_for_a_read_instead(self):
        """The ``DELETE`` is left, and no ``SELECT`` is written and answered in its place."""
        recorder = _Recorder()
        orchestrator = _deep_reasoning(recorder, READ, tool=NL_TO_SQL_TOOL, first_sql=DELETE)
        generator = orchestrator._structured_query_tier._strategies[0]._sql_generator  # noqa: SLF001 - the model stand-in

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("namespace-owner", prefetchMode="off"))

        assert generator.generate.await_count == 1
        assert recorder.executed() == []

    async def test_a_read_runs_and_is_answered(self):
        recorder = _Recorder()
        orchestrator, options = _in_the_prefetch(recorder, READ)

        response = await orchestrator.resolve(_request("namespace-owner", **options))

        assert response.result.synthesized_answer == "final answer"
        assert recorder.executed() == [READ]

    async def test_a_prefetch_call_that_ends_late_ends_the_session_too(self):
        """``options.keepSlowSql``: a call kept running for the loop is taken when it is done."""
        late: asyncio.Future = asyncio.get_running_loop().create_future()
        late.set_exception(ReadOnlyRequestError())
        ctx = AccumulatedContext()
        ctx.pending_sql = PendingSql(late, QUESTION, time.perf_counter())

        with pytest.raises(ReadOnlyRequestError):
            await take_pending_sql(ctx, TraceCollector())


class TestHowItIsFiled:
    """As in standard mode: the firewall step in the trace, ``denied`` / ``ReadOnlyError`` in the record."""

    @EACH_CALL
    async def test_the_firewall_step_is_the_one_standard_mode_leaves(self, call):
        standard, _ = _layered(nl_sql=UPDATE, vkg_sql=READ)
        standard_trace = TraceCollector()
        with pytest.raises(ReadOnlyRequestError):
            await standard.resolve(_standard_request("namespace-owner", QUESTION), trace=standard_trace)

        sent: list = []

        async def on_record(step) -> None:
            sent.append(step)

        trace = TraceCollector(on_record=on_record)
        orchestrator, options = CALLS[call](_Recorder(), UPDATE)
        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("namespace-owner", **options), trace=trace)
        await trace.flush()
        for _ in range(5):
            await asyncio.sleep(0)

        def firewall_errors(steps) -> list:
            return [_step(s) for s in steps if s.step == "t2.sql.firewall" and s.status == "error"]

        assert firewall_errors(trace.steps) == firewall_errors(standard_trace.steps) == [FIREWALL_STEP]
        # Unlike a denial, the step is the asker's to see while the request ends.
        assert firewall_errors(sent) == [FIREWALL_STEP]
        # The session did not go on to its end, and no answer was written after the refusal.
        # (Before the revision, a blocking call writes one while the result is checked; it is dropped.)
        names = [s.step for s in trace.steps]
        refused_at = next(i for i, s in enumerate(trace.steps) if _step(s) == FIREWALL_STEP)
        assert "agentic_retrieval_stop" not in names
        assert "llm_synthesize" not in names[refused_at:]

    @pytest.mark.parametrize("role", ["ontology-analyst", "namespace-owner"])
    async def test_the_playground_stream_ends_with_the_refusal(self, monkeypatch, role):
        orchestrator, options = _in_the_prefetch(_Recorder(), UPDATE)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        monkeypatch.setattr(serve_main, "_session_metadata", None)
        history = _History()
        request = _request(role, **options)

        events = [
            event
            async for event in serve_main._handle_streaming_query(  # noqa: SLF001 - the transport's own function
                {"query": request.query}, request, "r-1", "u", history
            )
        ]

        last = events[-1]
        assert last["type"] == "error"
        assert last["payload"]["error"] == "ReadOnlyError"
        assert last["payload"]["message"] == ReadOnlyRequestError.MESSAGE
        assert last["payload"]["statusCode"] == 403
        assert not any(event["type"] in ("done", "token") for event in events)
        assert history.filed == [(Status.DENIED.value, "ReadOnlyError")]
        assert ("t2.sql.firewall", "error") in [
            (event["payload"]["stepName"], event["payload"]["status"]) for event in events if event["type"] == "step"
        ]

    async def test_a_tool_call_in_deep_reasoning_gets_the_same_refusal(self, monkeypatch):
        orchestrator, options = _in_the_prefetch(_Recorder(), UPDATE)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        history = _History()
        request = _request("ontology-analyst", **options)

        answers = [
            answer
            async for answer in serve_main._handle_blocking_query(request, "r-1", history)  # noqa: SLF001
        ]

        assert len(answers) == 1
        assert answers[0]["error"] == "ReadOnlyError"
        assert answers[0]["message"] == ReadOnlyRequestError.MESSAGE
        assert answers[0]["statusCode"] == 403
        assert history.filed == [(Status.DENIED.value, "ReadOnlyError")]


class TestWhatIsLeftAsItWas:
    async def test_a_statement_unsafe_for_another_reason_is_a_miss_and_the_session_goes_on(self):
        recorder = _Recorder()
        orchestrator, options = _in_the_prefetch(recorder, "SELECT id FROM")

        response = await orchestrator.resolve(_request("namespace-owner", **options))

        assert response.result.synthesized_answer == "final answer"
        assert recorder.executed() == []


class _History:
    """Stands in for the query trace recorder: keeps how a query that failed was filed."""

    session_id = None

    def __init__(self) -> None:
        self.filed: list[tuple[str, str]] = []

    def session_asker(self) -> str:
        return ""

    async def session_turns(self, session_id: str, *, limit: int):
        raise AssertionError("no session was named")

    async def failed(self, trace, *, status: str, error_type: str, total_ms: int) -> None:
        self.filed.append((status, error_type))

    async def answered(self, *args, **kwargs) -> None:
        raise AssertionError("a refused request is not an answer")

    def abandoned(self, *args, **kwargs) -> None:
        raise AssertionError("the caller did not go away")
