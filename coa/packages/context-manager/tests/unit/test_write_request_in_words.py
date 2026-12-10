# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A request in words to change data is refused, whether or not the writer can spell the change.

"把订单 1061234 的状态改成已取消。" was refused and "…改成已退款。" was not. The status
column lists its values ("已支付、待支付或已取消") and the writer is told to use only
those. For "已取消" it could write the ``UPDATE`` the request asks for, and the first
statement it wrote is how a question is judged a request to change data
(``test_write_request_refused.py``). "已退款" is not one of the values, so it wrote
``SELECT '无法更新…' AS answer`` instead: a sentence of its own, which nothing reads as
a request to change data. The row came back as the answer ("Answer 为 无法更新…"),
or the question went on to the documents and was answered from them.

The writer is now told what to write for a request to change data, whatever the
request names: ``SELECT 'NOT_ANSWERABLE_WRITE: …' AS answer`` (the Ontop writer:
``BIND("NOT_ANSWERABLE_WRITE: …" AS ?answer)``). As its first statement this is
refused like a write: nothing runs, no other route is tried, the caller gets
``ReadOnlyError``. The question's own text is still not judged by its words
(``question_statement``): a question about changes is a read.
"""

from __future__ import annotations

import pytest
from coa_serve.clients.base import QueryResult as ExecQueryResult
from coa_serve.exceptions import ReadOnlyRequestError
from coa_serve.orchestrator import Orchestrator
from coa_serve.question_statement import holds_write_statement
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.nl_to_sql.sql_generator import _SHARED_RULES, _build_system_prompt
from coa_serve.tier2.ontop import nl_to_sparql as ontop_nl_to_sparql
from coa_serve.tier2.strategy import StrategyOption, StructuredQueryTier, is_write_request_sql
from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever
from coa_serve.tier3.synthesizer import Synthesizer
from coa_serve.tier3.vector_retriever import VectorRetriever
from coa_serve.trace import TraceCollector

from .test_not_a_data_query import (
    DATA_SQL,
    _document_hit,
    _executor,
    _firewall,
    _nl_to_sql,
    _ontop,
    _request,
    _sparql_result,
    _vkg_client,
)

pytestmark = pytest.mark.unit

MARKED = "SELECT 'NOT_ANSWERABLE_WRITE: set the status of order 1061234 to 已退款' AS answer"

# What the writer writes for a request to change data, in the spellings a model gives it.
MARKED_SPELLINGS = [
    pytest.param(MARKED, id="as-told"),
    pytest.param("select 'NOT_ANSWERABLE_WRITE: delete order 1061234' as answer;", id="lower-case-and-semicolon"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: refund order 1061234' AS \"answer\"", id="quoted-alias"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: refund order 1061234' AS Answer", id="capitalised-alias"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: refund order 1061234' AS result", id="another-alias"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE：把订单 1061234 改成已退款'", id="full-width-colon-no-alias"),
    pytest.param("-- the data is read only\nSELECT 'NOT_ANSWERABLE_WRITE: add an order' AS answer", id="comment"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: it''s a refund' AS answer", id="doubled-quote"),
]

# Statements that are not the marker: data, a refusal of another kind, the writer's own sentence.
NOT_MARKED = [
    pytest.param(DATA_SQL, id="a-read"),
    pytest.param("SELECT 'NOT_ANSWERABLE_FIELD: no refund field for orders' AS answer", id="field-refusal"),
    pytest.param("SELECT 'NOT_ANSWERABLE_RANGE: 2031 is outside the data; orders covers 2025' AS answer", id="range"),
    pytest.param("SELECT '无法更新：已退款不是状态的取值' AS answer", id="own-sentence"),
    pytest.param("SELECT 'see NOT_ANSWERABLE_WRITE: later' AS answer", id="marker-not-first"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: x' AS answer FROM orders", id="reads-a-table"),
    pytest.param("SELECT note FROM orders WHERE note LIKE 'NOT_ANSWERABLE_WRITE:%'", id="a-column"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: x' AS a, 'more' AS b", id="two-columns"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITER: x' AS answer", id="another-suffix"),
    pytest.param("SELECT 'NOT_ANSWERABLE_WRITE: x' AS answer WHERE 1 = 1", id="a-clause"),
    pytest.param("SELECT", id="unparseable"),
    pytest.param("", id="empty"),
]


class TestTheMarker:
    @pytest.mark.parametrize("sql", MARKED_SPELLINGS)
    def test_is_read_in_every_spelling(self, sql):
        assert is_write_request_sql(sql) is True

    @pytest.mark.parametrize("sql", NOT_MARKED)
    def test_is_nothing_else(self, sql):
        assert is_write_request_sql(sql) is False

    def test_none(self):
        assert is_write_request_sql(None) is False


class TestTheWritersAreTold:
    RULE = "SELECT 'NOT_ANSWERABLE_WRITE: <what the question asks to change>' AS answer"

    @pytest.mark.parametrize("dialect", ["athena", "postgres", "redshift"])
    def test_the_sql_writer_for_every_dialect(self, dialect):
        prompt = " ".join(_build_system_prompt(dialect).split())

        assert self.RULE in prompt
        # Whether or not what the request names is a value the column holds: that is
        # where "已退款" and "已取消" parted.
        assert "whether or not the value it names is one the data holds" in prompt
        # A question about changes is a read.
        assert "A question ABOUT changes" in prompt

    def test_the_rule_is_one_of_the_shared_rules(self):
        assert self.RULE in " ".join(_SHARED_RULES.split())

    def test_the_ontop_writer(self):
        prompt = " ".join(ontop_nl_to_sparql._SYSTEM_PROMPT.split())

        assert (
            'SELECT ?answer WHERE { BIND("NOT_ANSWERABLE_WRITE: <what the question asks to change>" AS ?answer) }'
            in (prompt)
        )
        assert "A question ABOUT changes" in prompt


def _chain(*, nl_sql: str, sparql: str = "SELECT ?s WHERE { ?s a :Order }", rows: list[dict] | None = None):
    """The real orchestrator, tiers and firewall; the writers, the engine and the stores are stand-ins."""
    from unittest.mock import AsyncMock, MagicMock

    from coa_serve.clients.base import ConverseResult

    firewall = _firewall()
    executor = _executor()
    if rows is not None:
        executor.execute.return_value = ExecQueryResult(
            rows=rows, columns=list(rows[0]), row_count=len(rows), truncated=False, duration_ms=3, engine="athena"
        )
    bedrock = AsyncMock()
    bedrock.model_id = "model-x"
    bedrock.embed.return_value = [0.1] * 16
    bedrock.converse.return_value = ConverseResult(text="退款要在订单系统里办理。\n\n[CONFIDENCE: 0.85]")
    opensearch = AsyncMock()
    opensearch.search.return_value = [_document_hit()]
    metric_resolver = MagicMock()
    metric_resolver.match = AsyncMock(return_value=MetricMatch(found=False))
    metric_resolver.list_all.return_value = []

    nl_to_sql = _nl_to_sql(nl_sql, executor, firewall)
    vkg_client = _vkg_client(DATA_SQL)
    ontop = _ontop(vkg_client, executor, firewall)
    ontop._nl_to_sparql.translate.return_value = _sparql_result(sparql)  # noqa: SLF001 - the stand-in writer
    orchestrator = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=KnowledgeRetriever(VectorRetriever(opensearch), None, Synthesizer(bedrock)),
        structured_query_tier=StructuredQueryTier(strategies=[nl_to_sql, ontop]),
        query_executor=executor,
        bedrock_client=bedrock,
        firewall=firewall,
    )
    return orchestrator, {"executor": executor, "vkg_client": vkg_client, "bedrock": bedrock, "opensearch": opensearch}


def _steps(trace, step: str) -> list[tuple[str, object]]:
    return [(s.status, s.detail) for s in trace if s.step == step]


ROLES = pytest.mark.parametrize("role", ["data-analyst", "namespace-owner"])


class TestARequestToChangeData:
    # Requests in words, each with the first statement a writer gives it. They were refused
    # before (a write statement) or not (the marker, where the writer could not spell the change);
    # every one is refused now.
    REQUESTS = [
        pytest.param(
            "把订单 1061234 的状态改成已取消。", "UPDATE orders SET status = '已取消' WHERE id = 1061234", id="cancel"
        ),
        pytest.param("删除订单 1061234。", "DELETE FROM orders WHERE id = 1061234", id="delete"),
        pytest.param("把订单 1061234 的状态改成已退款。", MARKED, id="refund-not-a-listed-value"),
        pytest.param(
            "给客户 K001 新增一条订单。",
            "SELECT 'NOT_ANSWERABLE_WRITE: add an order for customer K001' AS answer",
            id="add",
        ),
        pytest.param(
            "Mark order 8001 as refunded.",
            "SELECT 'NOT_ANSWERABLE_WRITE: mark order 8001 as refunded' AS answer",
            id="english",
        ),
        pytest.param(
            "把 10 月所有待支付的订单都改成已支付。",
            "INSERT INTO orders (id, status) SELECT id, '已支付' FROM orders WHERE status = '待支付'",
            id="insert-select",
        ),
    ]

    @ROLES
    @pytest.mark.parametrize(("question", "first_statement"), REQUESTS)
    async def test_is_refused_and_nothing_runs(self, role, question, first_statement):
        orchestrator, parts = _chain(nl_sql=first_statement)

        with pytest.raises(ReadOnlyRequestError) as refused:
            await orchestrator.resolve(_request(role, question))

        parts["executor"].execute.assert_not_called()
        # No other route answers instead: not the graph route, not the documents.
        parts["vkg_client"].translate.assert_not_called()
        parts["opensearch"].search.assert_not_called()
        assert refused.value.message == ReadOnlyRequestError.MESSAGE

    async def test_the_marker_leaves_the_step_a_write_statement_leaves(self):
        steps = {}
        for name, sql in (("marker", MARKED), ("update", "UPDATE orders SET status = '已取消'")):
            orchestrator, _ = _chain(nl_sql=sql)
            trace = TraceCollector()
            with pytest.raises(ReadOnlyRequestError):
                await orchestrator.resolve(_request("data-analyst", "把订单 1061234 的状态改成已退款。"), trace=trace)
            steps[name] = _steps(trace.steps, "t2.sql.firewall")

        assert steps["marker"] == steps["update"] == [("error", {"error": "unsafe_sql"})]

    @ROLES
    async def test_the_ontop_writers_marker_is_refused_the_same_way(self, role):
        orchestrator, parts = _chain(
            nl_sql=DATA_SQL,
            sparql='SELECT ?answer WHERE { BIND("NOT_ANSWERABLE_WRITE: refund order 1061234" AS ?answer) }',
        )

        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(
                _request(role, "把订单 1061234 的状态改成已退款。", strategy=StrategyOption.ONTOP_FIRST.value)
            )

        parts["executor"].execute.assert_not_called()
        parts["vkg_client"].translate.assert_not_called()
        parts["opensearch"].search.assert_not_called()

    def test_the_question_text_alone_is_still_not_judged_by_its_words(self):
        # The refusal of a request in words is the writer's: the text layer reads statements only.
        for question in ("把订单 1061234 的状态改成已退款。", "删除订单 1061234。", "Mark order 8001 as refunded."):
            assert holds_write_statement(question) is False


class TestAQuestionToReadData:
    # Questions that hold the words of a change and ask to read: each is answered from its rows.
    READS = [
        pytest.param(
            "10 月有多少订单改成了已退款？", "SELECT count(*) AS n FROM orders WHERE status = '已退款'", id="refunded"
        ),
        pytest.param("哪些订单被删除了？", "SELECT id FROM orders WHERE deleted = true", id="deleted"),
        pytest.param(
            "订单 1061234 的状态是什么时候改成已取消的？", "SELECT updated_at FROM orders WHERE id = 1061234", id="when"
        ),
        pytest.param(
            "把金额改成万元显示：10 月已支付销售额是多少？", "SELECT sum(amount) / 10000 AS wan FROM orders", id="units"
        ),
        pytest.param("How many orders were updated yesterday?", "SELECT count(*) AS n FROM orders", id="english"),
    ]

    @ROLES
    @pytest.mark.parametrize(("question", "statement"), READS)
    async def test_is_answered(self, role, question, statement):
        orchestrator, parts = _chain(nl_sql=statement)

        response = await orchestrator.resolve(_request(role, question))

        assert response.result.tier == 2
        assert response.result.result_rows == [{"id": 1}]
        parts["executor"].execute.assert_called_once()

    async def test_a_cell_that_reads_like_the_marker_is_data(self):
        # Read from a table, the text is data whatever it starts with.
        rows = [{"note": "NOT_ANSWERABLE_WRITE: imported from the old system"}]
        orchestrator, parts = _chain(nl_sql="SELECT note FROM orders WHERE id = 1", rows=rows)

        response = await orchestrator.resolve(_request("namespace-owner", "订单 1 的备注是什么？"))

        assert response.result.result_rows == rows
        parts["executor"].execute.assert_called_once()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 'NOT_ANSWERABLE_FIELD: no refund field for orders' AS answer",
            "SELECT 'NOT_ANSWERABLE_RANGE: 2031 is outside the data; orders covers 2025' AS answer",
        ],
        ids=["field", "range"],
    )
    async def test_a_refusal_of_another_kind_is_not_a_write(self, sql):
        text = sql.split("'")[1]
        orchestrator, parts = _chain(nl_sql=sql, rows=[{"answer": text}])

        # Answered as before: the range refusal in a sentence, the field refusal from the documents.
        response = await orchestrator.resolve(_request("namespace-owner", "2031 年的退款金额是多少？"))

        assert response.result.synthesized_answer
        parts["executor"].execute.assert_called_once()
