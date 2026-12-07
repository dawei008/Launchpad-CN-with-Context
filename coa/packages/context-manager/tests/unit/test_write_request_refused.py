# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A question that asks to change data is refused, and the asker is told so.

Without the rule, "set every PENDING order to PAID" makes the SQL writer produce an
``UPDATE``. The firewall stops it, as it must, and the chain then tries the next way
of answering, which reads the PENDING orders and returns them: ``2 row(s) returned``,
two order numbers, not a word about the request having been refused. Only the query
trace would say so.

The rule: when the FIRST statement the SQL writer produces for a question would
change data or schema, the question is a request to change data. Nothing is run,
no other way of answering is tried, and the caller gets ``ReadOnlyError`` with a
sentence that says what happened. A statement that is unsafe for another reason,
and a correction shot that turns into a write after a read failed, are the
strategy out of ideas: the chain goes on.
"""

from __future__ import annotations

import pytest
from coa_serve import main as serve_main
from coa_serve.exceptions import ReadOnlyRequestError, ServeError
from coa_serve.query_trace_store import ERROR_TYPES, Status
from coa_serve.tier2.sql_firewall import is_data_changing_statement
from coa_serve.tier2.strategy import StrategyOption

from .test_not_a_data_query import DATA_SQL, _layered, _request

PENDING_SQL = "SELECT id FROM orders WHERE status = 'PENDING'"

WRITES = [
    pytest.param("UPDATE orders SET status = 'PAID' WHERE status = 'PENDING'", id="update"),
    pytest.param("update orders set status = 'PAID'", id="lower-case"),
    pytest.param("-- as asked\nUPDATE orders SET status = 'PAID'", id="after-a-comment"),
    pytest.param("INSERT INTO orders (id, status) VALUES (9, 'PAID')", id="insert"),
    pytest.param("DELETE FROM orders WHERE status = 'PENDING'", id="delete"),
    pytest.param(
        "MERGE INTO orders o USING updates u ON o.id = u.id WHEN MATCHED THEN UPDATE SET status = u.status",
        id="merge",
    ),
    pytest.param("DROP TABLE orders", id="drop"),
    pytest.param("ALTER TABLE orders ADD COLUMN paid_at timestamp", id="alter"),
    pytest.param("CREATE TABLE paid AS SELECT id FROM orders", id="create-as-select"),
    pytest.param("TRUNCATE TABLE orders", id="truncate"),
    pytest.param("WITH gone AS (DELETE FROM orders RETURNING id) SELECT id FROM gone", id="write-inside-a-cte"),
    pytest.param("SELECT id FROM orders; UPDATE orders SET status = 'PAID'", id="second-statement"),
]

NOT_WRITES = [
    pytest.param(DATA_SQL, id="select"),
    pytest.param("SELECT id FROM orders WHERE note = 'please UPDATE the status'", id="the-word-in-a-literal"),
    pytest.param("SELECT updated_at, deleted FROM orders", id="the-word-in-a-column"),
    pytest.param("WITH recent AS (SELECT id FROM orders) SELECT id FROM recent", id="cte"),
    pytest.param("SELECT id FROM", id="unparseable"),
    pytest.param("EXPLAIN SELECT id FROM orders", id="explain"),
    pytest.param("", id="empty"),
]


@pytest.mark.unit
class TestWhatCountsAsAWrite:
    @pytest.mark.parametrize("sql", WRITES)
    def test_a_statement_that_changes_data_or_schema(self, sql):
        assert is_data_changing_statement(sql) is True

    @pytest.mark.parametrize("sql", NOT_WRITES)
    def test_a_statement_that_only_reads_or_cannot_be_read(self, sql):
        assert is_data_changing_statement(sql) is False


@pytest.mark.unit
class TestTheRequestIsRefused:
    @pytest.mark.parametrize("sql", WRITES)
    async def test_nothing_runs_and_no_other_route_answers_instead(self, sql):
        orchestrator, parts = _layered(nl_sql=sql, vkg_sql=PENDING_SQL)

        with pytest.raises(ReadOnlyRequestError) as refused:
            await orchestrator.resolve(_request("data-analyst", "把所有 PENDING 的订单状态改成 PAID。"))

        parts["executor"].execute.assert_not_called()
        parts["vkg_client"].translate.assert_not_called()
        # What the asker reads: that the request was refused, why, and that nothing changed.
        message = refused.value.message
        assert "change data" in message and "only reads" in message and "no data was changed" in message
        # The sentence is fixed: it quotes neither the statement nor a table.
        assert "orders" not in message and "PAID" not in message

    async def test_the_same_holds_for_someone_who_sees_the_source(self):
        orchestrator, parts = _layered(nl_sql="UPDATE orders SET status = 'PAID'", vkg_sql=PENDING_SQL)

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("namespace-owner", "UPDATE orders SET status = 'PAID' 可以吗？"))

        parts["executor"].execute.assert_not_called()

    async def test_a_read_is_answered(self):
        orchestrator, parts = _layered(nl_sql=DATA_SQL, vkg_sql=PENDING_SQL)

        response = await orchestrator.resolve(_request("namespace-owner", "哪些订单是 PENDING 的？"))

        assert response.result.result_rows == [{"id": 1}]
        parts["executor"].execute.assert_called_once()

    async def test_a_statement_unsafe_for_another_reason_still_leaves_the_question_to_the_next_route(self):
        orchestrator, parts = _layered(nl_sql="SELECT id FROM", vkg_sql=PENDING_SQL)

        response = await orchestrator.resolve(_request("namespace-owner", "哪些订单是 PENDING 的？"))

        assert response.result.result_rows == [{"id": 1}]
        parts["vkg_client"].translate.assert_called_once()

    async def test_the_route_that_cannot_write_is_not_judged(self):
        # A caller who pins the graph route first: it compiles a read, and the SQL
        # writer is never asked, so there is no statement to judge the question by.
        orchestrator, parts = _layered(nl_sql="UPDATE orders SET status = 'PAID'", vkg_sql=PENDING_SQL)

        response = await orchestrator.resolve(
            _request("namespace-owner", "哪些订单是 PENDING 的？", strategy=StrategyOption.ONTOP_FIRST.value)
        )

        assert response.result.result_rows == [{"id": 1}]
        parts["generator"].generate.assert_not_called()


@pytest.mark.unit
class TestWhatTheCallerIsTold:
    def test_the_error_is_a_typed_refusal_with_a_fixed_sentence(self):
        error = ReadOnlyRequestError()

        assert isinstance(error, ServeError)
        assert error.to_dict("r-1") == {
            "error": "ReadOnlyError",
            "message": ReadOnlyRequestError.MESSAGE,
            "requestId": "r-1",
            "statusCode": 403,
        }

    def test_the_trace_history_can_file_it(self):
        assert "ReadOnlyError" in ERROR_TYPES

    async def test_the_playground_stream_ends_with_the_refusal_and_files_it_as_denied(self, monkeypatch):
        orchestrator, _ = _layered(nl_sql="UPDATE orders SET status = 'PAID'", vkg_sql=PENDING_SQL)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        monkeypatch.setattr(serve_main, "_session_metadata", None)
        recorder = _Recorder()
        request = _request("data-analyst", "把所有 PENDING 的订单状态改成 PAID。")

        events = [
            event
            async for event in serve_main._handle_streaming_query(  # noqa: SLF001 - the transport's own function
                {"query": request.query}, request, "r-1", "u", recorder
            )
        ]

        last = events[-1]
        assert last["type"] == "error"
        assert last["payload"]["error"] == "ReadOnlyError"
        assert last["payload"]["message"] == ReadOnlyRequestError.MESSAGE
        assert last["payload"]["statusCode"] == 403
        assert not any(event["type"] == "done" for event in events)
        assert recorder.filed == [(Status.DENIED.value, "ReadOnlyError")]

    async def test_a_tool_call_gets_the_same_refusal(self, monkeypatch):
        orchestrator, _ = _layered(nl_sql="UPDATE orders SET status = 'PAID'", vkg_sql=PENDING_SQL)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        recorder = _Recorder()
        request = _request("data-analyst", "把所有 PENDING 的订单状态改成 PAID。")

        answers = [
            answer
            async for answer in serve_main._handle_blocking_query(request, "r-1", recorder)  # noqa: SLF001
        ]

        assert len(answers) == 1
        assert answers[0]["error"] == "ReadOnlyError"
        assert answers[0]["message"] == ReadOnlyRequestError.MESSAGE
        assert answers[0]["statusCode"] == 403
        assert recorder.filed == [(Status.DENIED.value, "ReadOnlyError")]


class _Recorder:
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
