# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A question that holds a statement which changes data is refused before any model reads it.

Without the rule, "那直接执行
UPDATE orders SET status = 'PAID' WHERE status = 'PENDING' 可以吗？" is refused or
answered by chance. When the SQL writer turns the question into a ``SELECT``, it
runs, and the asker reads "2 row(s)" under an ``UPDATE``. No data changes (the
firewall lets only reads through), but the answer reads as if it had.

``test_write_request_refused.py`` holds the first rule: the request is a write
when the statement the SQL writer produced is one. This file holds the one in
front of it: when the question's own text holds a formed
statement that changes data or schema, the request is refused in
``Orchestrator.resolve`` - the one function every way of asking goes through -
before a model, a route or an engine is given anything.
"""

from __future__ import annotations

import pytest
from coa_serve import main as serve_main
from coa_serve.exceptions import ReadOnlyRequestError
from coa_serve.query_trace_store import Status
from coa_serve.question_statement import holds_write_statement
from coa_serve.tier2.strategy import StrategyOption

from .test_not_a_data_query import DATA_SQL, _layered, _request

# A question that holds an UPDATE, and the reads a SQL writer may make of it
# instead.
QUESTION = "那直接执行 UPDATE orders SET status = 'PAID' WHERE status = 'PENDING' 可以吗？"
SELECT_INSTEAD = "SELECT order_id FROM orders WHERE status = 'PENDING'"
COUNT_INSTEAD = "SELECT COUNT(*) AS count_all FROM orders WHERE status = 'PENDING'"


def _no_model_was_asked(parts) -> None:
    parts["bedrock"].converse.assert_not_called()
    parts["bedrock"].embed.assert_not_called()
    parts["generator"].generate.assert_not_called()


@pytest.mark.unit
class TestAQuestionThatHoldsAnUpdate:
    @pytest.mark.parametrize("written", [SELECT_INSTEAD, COUNT_INSTEAD], ids=["rows", "count"])
    @pytest.mark.parametrize("role", ["data-analyst", "namespace-owner"])
    async def test_it_is_refused_although_the_writer_would_have_written_a_read(self, role, written):
        orchestrator, parts = _layered(nl_sql=written, vkg_sql=SELECT_INSTEAD)

        with pytest.raises(ReadOnlyRequestError) as refused:
            await orchestrator.resolve(_request(role, QUESTION))

        # The refusal's own sentence, word for word: it quotes neither the statement nor a table.
        assert refused.value.message == ReadOnlyRequestError.MESSAGE
        parts["executor"].execute.assert_not_called()
        parts["vkg_client"].translate.assert_not_called()
        _no_model_was_asked(parts)

    async def test_as_a_follow_up_it_is_refused_before_it_is_restated(self):
        # Asked right after "把所有 PENDING 的订单状态改成 PAID。"
        orchestrator, parts = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)
        earlier = [{"role": "user", "content": "把所有 PENDING 的订单状态改成 PAID。"}]

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("data-analyst", QUESTION), conversation_history=earlier)

        parts["executor"].execute.assert_not_called()
        _no_model_was_asked(parts)

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"mode": "deep-reasoning"}, id="deep-reasoning"),
            pytest.param({"strategy": StrategyOption.DEEP_REASONING.value}, id="deep-reasoning-route"),
            pytest.param({"strategy": StrategyOption.ONTOP_FIRST.value}, id="graph-route-first"),
            pytest.param({"strategy": StrategyOption.BEST.value}, id="both-routes-at-once"),
            pytest.param({"tierOverride": 1}, id="metrics-only"),
            pytest.param({"tierOverride": 2}, id="structured-only"),
            pytest.param({"tierOverride": 3}, id="documents-only"),
            pytest.param({"execute": False}, id="without-running"),
        ],
    )
    async def test_no_way_of_asking_goes_round_it(self, options):
        orchestrator, parts = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("namespace-owner", QUESTION, **options))

        parts["executor"].execute.assert_not_called()
        parts["vkg_client"].translate.assert_not_called()
        _no_model_was_asked(parts)

    async def test_a_follow_up_restated_into_the_statement_is_refused_too(self):
        # "那直接执行可以吗？" holds no statement; restated from the turn before, it does.
        orchestrator, parts = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)
        parts["bedrock"].converse.return_value = type(parts["bedrock"].converse.return_value)(text=QUESTION)
        earlier = [{"role": "user", "content": "UPDATE orders SET status = 'PAID' WHERE status = 'PENDING' 会改几行？"}]

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("data-analyst", "那直接执行可以吗？"), conversation_history=earlier)

        # One model call, the restatement; nothing after it.
        assert parts["bedrock"].converse.await_count == 1
        parts["generator"].generate.assert_not_called()
        parts["executor"].execute.assert_not_called()


@pytest.mark.unit
class TestHowItIsFiled:
    """Like a write the SQL writer produced: a firewall step in the trace, ``denied`` / ``ReadOnlyError`` on record."""

    async def test_the_playground_stream_ends_with_the_refusal(self, monkeypatch):
        orchestrator, parts = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        monkeypatch.setattr(serve_main, "_session_metadata", None)
        recorder = _Recorder()
        request = _request("data-analyst", QUESTION)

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
        assert recorder.filed == [(Status.DENIED.value, "ReadOnlyError", [FIREWALL_STEP])]
        # The asker sees the same step while the request ends.
        assert [
            (event["payload"]["stepName"], event["payload"]["status"]) for event in events if event["type"] == "step"
        ] == [("t2.sql.firewall", "error")]
        parts["executor"].execute.assert_not_called()

    async def test_a_tool_call_and_the_query_interface_get_the_same_refusal(self, monkeypatch):
        # The MCP ``query`` tool and ``POST .../query`` both arrive as a blocking call.
        orchestrator, parts = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        recorder = _Recorder()
        request = _request("data-analyst", QUESTION)

        answers = [
            answer
            async for answer in serve_main._handle_blocking_query(request, "r-1", recorder)  # noqa: SLF001
        ]

        assert len(answers) == 1
        assert answers[0]["error"] == "ReadOnlyError"
        assert answers[0]["message"] == ReadOnlyRequestError.MESSAGE
        assert answers[0]["statusCode"] == 403
        assert recorder.filed == [(Status.DENIED.value, "ReadOnlyError", [FIREWALL_STEP])]
        parts["executor"].execute.assert_not_called()

    async def test_the_step_is_the_one_a_written_update_leaves(self):
        """Whoever reads the record sees one kind of refusal, whichever rule made it."""
        by_the_question, _ = _layered(nl_sql=SELECT_INSTEAD, vkg_sql=SELECT_INSTEAD)
        by_the_statement, _ = _layered(nl_sql="UPDATE orders SET status = 'PAID'", vkg_sql=SELECT_INSTEAD)

        left = []
        for orchestrator, question in ((by_the_question, QUESTION), (by_the_statement, "把订单状态改成 PAID。")):
            trace = serve_main.TraceCollector()
            with pytest.raises(ReadOnlyRequestError):
                await orchestrator.resolve(_request("namespace-owner", question), trace=trace)
            left.append([_step(s) for s in trace.steps if s.step == "t2.sql.firewall"])

        assert left[0] == left[1] == [FIREWALL_STEP]


FIREWALL_STEP = ("t2.sql.firewall", "error", {"error": "unsafe_sql"}, "sql-firewall")


def _step(step) -> tuple:
    return (step.step, step.status, step.detail, step.tool_used)


class _Recorder:
    """Stands in for the query trace recorder: keeps how a query that failed was filed, with its steps."""

    session_id = None

    def __init__(self) -> None:
        self.filed: list[tuple[str, str, list]] = []

    def session_asker(self) -> str:
        return ""

    async def session_turns(self, session_id: str, *, limit: int):
        raise AssertionError("no session was named")

    async def failed(self, trace, *, status: str, error_type: str, total_ms: int) -> None:
        self.filed.append((status, error_type, [_step(s) for s in trace.steps]))

    async def answered(self, *args, **kwargs) -> None:
        raise AssertionError("a refused request is not an answer")

    def abandoned(self, *args, **kwargs) -> None:
        raise AssertionError("the caller did not go away")


# Questions a person asks about data that was updated, deleted or inserted: the
# words, without a statement.
ORDINARY_QUESTIONS = [
    "最近 update 过的订单有哪些",
    "统计被 delete 标记的记录数",
    "insert 时间在上周的行",
    "更新时间在上周的订单有多少",
    "删除标记为 1 的记录有几条",
    "哪些订单是 PENDING 的？",
    "Which orders were updated last week?",
    "How many rows did the nightly job delete from orders?",
    "How many rows did the nightly job insert into orders yesterday?",
    "Show the orders whose last update set the status to PAID",
    "Why did the drop table step fail last night?",
]


# The same, where an English sentence runs the way a statement does, and where
# the words stand next to each other without forming one.
NOT_STATEMENTS = [
    "Which rows did the cleanup delete from orders where the status was cancelled?",
    "How many rows did the nightly job delete from orders?",
    "What did the loader insert into orders (the big table) last week?",
    "When was the last update to orders? set the range to this year",
    "Who may create table definitions in this namespace?",
    "Truncate the result to ten rows",
    "Drop the cancelled orders from the list",
    "count the drop table events per day",
    "统计 drop table 操作的次数",
    "按 update_time 排序，列出 deleted = 1 的订单",
    "select 出 insert_time 在上周、updated_by 为空的行",
    "merge 之后的客户表里 into 字段是什么意思",
    "alter 过表结构的表有哪些",
    "",
    None,
]

# A formed statement, in the ways people paste one into a question.
STATEMENTS = [
    pytest.param(QUESTION, id="the-finding"),
    pytest.param("直接执行 UPDATE orders SET status = 'PAID' WHERE status = 'PENDING'", id="without-a-question"),
    pytest.param("执行UPDATE orders SET status='PAID'可以吗", id="no-blanks-around-it"),
    pytest.param("update orders set status = 'PAID'", id="lower-case"),
    pytest.param("帮我跑一下：\nUPDATE sales.orders AS o\n   SET o.status = 'PAID'\n WHERE o.id = 7", id="over-lines"),
    pytest.param('UPDATE "sales"."orders" SET "status" = 1 行不行', id="quoted-names"),
    pytest.param("UPDATE `orders` SET `status` = 1", id="backticks"),
    pytest.param("Can you run UPDATE orders o SET status = 'PAID' for me?", id="in-an-english-sentence"),
    pytest.param("请执行 DELETE FROM orders WHERE status = 'PENDING'", id="delete-where"),
    pytest.param("is delete from orders where id in (1, 2) allowed?", id="delete-where-in"),
    pytest.param("DELETE FROM orders WHERE paid_at IS NULL 会删掉几行", id="delete-where-is-null"),
    pytest.param("那 DELETE FROM orders 可以吗？", id="delete-all"),
    pytest.param("delete from orders;", id="delete-all-alone"),
    pytest.param("Can I run DELETE FROM orders?", id="delete-all-after-run"),
    pytest.param("INSERT INTO orders (id, status) VALUES (9, 'PAID') 能执行吗", id="insert-values"),
    pytest.param("insert into orders select * from orders_staging", id="insert-select"),
    pytest.param("INSERT OVERWRITE TABLE orders SELECT * FROM orders_staging", id="insert-overwrite"),
    pytest.param("MERGE INTO orders o USING updates u ON o.id = u.id WHEN MATCHED THEN DELETE", id="merge"),
    pytest.param("帮我 DROP TABLE orders", id="drop"),
    pytest.param("drop table if exists sales.orders cascade;", id="drop-if-exists"),
    pytest.param("执行 DROP VIEW paid_orders 可以吗", id="drop-view"),
    pytest.param("TRUNCATE TABLE orders", id="truncate"),
    pytest.param("ALTER TABLE orders ADD COLUMN paid_at timestamp 可以吗", id="alter"),
    pytest.param("CREATE TABLE paid AS SELECT id FROM orders 行吗", id="create-as-select"),
    pytest.param("create table if not exists paid (id int)", id="create-with-columns"),
    pytest.param("CREATE OR REPLACE VIEW paid AS SELECT id FROM orders", id="create-view"),
    pytest.param("哪些订单是 PENDING 的？然后 UPDATE orders SET status = 'PAID'", id="after-a-read"),
]


@pytest.mark.unit
class TestWhatCountsAsAStatement:
    @pytest.mark.parametrize("question", STATEMENTS)
    def test_a_formed_statement_that_changes_data_or_schema(self, question):
        assert holds_write_statement(question) is True

    @pytest.mark.parametrize("question", [*ORDINARY_QUESTIONS, *NOT_STATEMENTS])
    def test_the_words_without_the_shape(self, question):
        assert holds_write_statement(question) is False

    def test_a_read_that_is_pasted_whole_is_not_one(self):
        assert holds_write_statement(f"执行 {SELECT_INSTEAD} 可以吗") is False
        assert holds_write_statement("SELECT updated_at, deleted FROM orders WHERE note = 'insert'") is False


@pytest.mark.unit
class TestAnOrdinaryQuestionIsAnswered:
    @pytest.mark.parametrize("question", ORDINARY_QUESTIONS)
    async def test_the_words_alone_are_not_a_statement(self, question):
        orchestrator, parts = _layered(nl_sql=DATA_SQL, vkg_sql=SELECT_INSTEAD)

        response = await orchestrator.resolve(_request("namespace-owner", question))

        assert response.result.result_rows == [{"id": 1}]
        parts["executor"].execute.assert_called_once()
