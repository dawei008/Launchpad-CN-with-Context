# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Deep reasoning answers a question about a defined metric with the metric.

A data domain defines the metric
"含税已支付销售额" (``SUM(amount) * 1.1 …``). Standard mode answers "含税已支付销售额是多少？"
with the metric's number. The reasoning loop, handed the whole request, has no tool that
reads a metric and is given no definition, and a factor of 1.1 is not in any table: on its
own it answers that the data cannot tell.

A metric is where a number's definition lives, whichever mode asks. So a question
that Tier 1 matches to one defined metric is answered in deep reasoning the way
standard mode answers it: by the metric's own statement when the question is the
metric and nothing more, by Tier 2 writing from the definition when it carries a
qualifier (the sentence of these tests does: "具体" is not question scaffolding
to the matcher).
The same match, the same judgement of the statement for whoever asks, the same
answer. Every other question goes to the loop.

On the second way, in either mode: the statement Tier 2 writes from a definition
holds what the metric's author wrote, so a restricted caller is not handed it back
(``query_used``, the trace history).

The metric resolver, the firewall (seed policies) and the registry of a data domain
are the real ones; the SQL writer, the engine and the reasoning loop are stand-ins.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.base import QueryResult
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import TierGating
from coa_serve.tier1.metric_resolver import MetricResolver
from coa_serve.tier3.knowledge_retriever import Tier3Result

from .test_not_a_data_query import NO_TABLE_SQL, NS, _layered, _nl_result, _profile
from .test_restricted_callers_read_registered_relations import DENYLIST, _Domain, _lab, _recorder

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

METRIC = "含税已支付销售额"
# The two ways a question is one metric. BARE is the metric and nothing more: Tier 1
# runs its statement. ASKED is a sentence with words left over: Tier 1 matches the metric,
# declines for the words left over and hands the definition to Tier 2.
BARE = "含税已支付销售额"
ASKED = "含税已支付销售额具体是多少？"
QUALIFIED = "上个月华东地区的含税已支付销售额是多少？"
EACH_WAY = pytest.mark.parametrize("question", [BARE, ASKED, QUALIFIED], ids=["bare", "asked", "qualified"])
# What a person wrote into the metric. The comment stands for anything in an
# expression that is not the caller's to read (a literal, a note, a table's name).
EXPRESSION = "SELECT SUM(amount) * 1.1 AS v FROM orders WHERE status = '已支付' /* NOTE-9K4-WRITTEN */"
# What the SQL writer makes of the tables alone: no factor, it is in no table.
FROM_THE_TABLES = "SELECT SUM(amount) AS v FROM orders WHERE status = '已支付'"
TAXED = 20508.95
UNTAXED = 18644.5
CANNOT_TELL = "现有数据无法确定含税已支付销售额。"

DEEP = {"mode": "deep-reasoning"}
EACH_MODE = pytest.mark.parametrize("options", [{}, DEEP], ids=["standard", "deep-reasoning"])


@pytest.fixture
def domain(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield _Domain()


def _metric(*, name: str = METRIC, sql: str = EXPRESSION, metric_id: str = "m-taxed") -> dict:
    return {"metric_id": metric_id, "name": name, "sql_template": sql, "namespace": NS, "columns": ["v"]}


class _Asked:
    """One data domain (``customers`` and ``orders`` registered), its metrics, a writer, an engine and a loop."""

    def __init__(self, domain: _Domain, *metrics: dict) -> None:
        self.source_id = source_id = _lab(domain, "athena")
        self.recorder = _recorder(domain)
        events = self.recorder.events

        async def execute(sql, **_kwargs):
            # The engine: the taxed figure only for a statement that holds the metric's factor.
            events.append(("executed", sql))
            value = TAXED if "1.1" in sql else UNTAXED
            return QueryResult(rows=[{"v": value}], columns=["v"], row_count=1, truncated=False, duration_ms=1)

        self.recorder.executor.execute.side_effect = execute
        self.orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=self.recorder.executor)
        self.orchestrator._firewall = self.recorder.firewall
        self.metrics(*metrics)

        async def write(_question, **prompt):
            # The SQL writer: keeps to a definition it is given, else writes from the tables.
            definition = prompt.get("governed_metric") or ""
            self.definitions_given.append(definition)
            sql = definition.split("Definition SQL: ", 1)[1].splitlines()[0] if definition else self.from_the_tables
            written = _nl_result(sql)
            written.data_source_id = source_id
            return written

        self.definitions_given: list[str] = []
        self.from_the_tables = FROM_THE_TABLES
        writer = self.orchestrator._structured_query_tier._strategies[0]
        writer._firewall = self.recorder.firewall
        writer._sql_generator.generate.side_effect = write
        # The loop on its own: it cannot tell.
        self.loop = AsyncMock()
        self.loop.resolve.return_value = Tier3Result(
            synthesized_answer=CANNOT_TELL, supporting_content=(), graph_context=(), confidence=0.3
        )
        self.orchestrator._agentic_retriever = self.loop

    def metrics(self, *metrics: dict) -> None:
        self.orchestrator._metric_resolver = MetricResolver(
            seed=[{**metric, "data_source_id": self.source_id} for metric in metrics]
        )

    async def ask(self, question: str, options: dict, role: str = "namespace-owner", **grant):
        request = InvokeRequest(query=question, namespace=NS, options=dict(options), profile=_profile(role, **grant))
        return await self.orchestrator.resolve(request)

    def executed(self) -> list[str]:
        return self.recorder.executed()


def _matched(response) -> dict:
    (step,) = [s for s in response.result.trace if s.step == "t1.metric_match"]
    return {"status": step.status, **step.detail}


# ── 1. The metric answers in deep reasoning as in standard mode ───────────────


class TestADefinedMetricAnswers:
    @pytest.mark.asyncio
    @EACH_WAY
    async def test_the_number_is_the_metric_s(self, domain, question):
        asked = _Asked(domain, _metric())

        response = await asked.ask(question, DEEP)

        assert response.result.result_rows == [{"v": TAXED}], response.result.synthesized_answer
        assert all("1.1" in sql for sql in asked.executed()) and asked.executed()
        asked.loop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    @EACH_WAY
    async def test_the_answer_is_standard_mode_s_and_names_the_metric_as_it_does(self, domain, question):
        asked = _Asked(domain, _metric())

        standard = await asked.ask(question, {"includeDebugInfo": True})
        deep = await asked.ask(question, {**DEEP, "includeDebugInfo": True})

        for field in ("tier", "result_rows", "confidence", "query_used", "synthesized_answer", "execution_mode"):
            assert getattr(deep.result, field) == getattr(standard.result, field), field
        assert deep.result.query_used and "1.1" in deep.result.query_used  # shown to who may see statements
        assert _matched(deep) == _matched(standard)
        assert _matched(deep)["metricName"] == METRIC

    @pytest.mark.asyncio
    async def test_which_way_answered_is_the_matcher_s_reading_of_the_question(self, domain):
        """Control for the two ways above: what each sentence is to Tier 1."""
        asked = _Asked(domain, _metric())

        bare = await asked.ask(BARE, DEEP)
        full = await asked.ask(ASKED, DEEP)

        assert bare.result.tier == 1 and bare.result.confidence.rationale == f"Deterministic metric: {METRIC}"
        assert _matched(bare)["status"] == "success"
        assert full.result.tier == 2
        assert _matched(full)["status"] == "residual_qualifier_bypass"
        assert _matched(full)["unhandledQualifier"] == "具体是多少" and _matched(full)["governedDefinitionForwarded"]
        # 是多少 is question scaffolding: the plain Chinese question is the metric and nothing more.
        plain = await asked.ask("含税已支付销售额是多少？", DEEP)
        assert plain.result.tier == 1 and _matched(plain)["status"] == "success"

    @pytest.mark.asyncio
    @EACH_WAY
    async def test_deep_reasoning_as_the_deployment_s_default_answers_with_the_metric_too(self, domain, question):
        asked = _Asked(domain, _metric())
        asked.orchestrator._tier3_deep_reasoning_default = True

        response = await asked.ask(question, {})

        assert response.result.result_rows == [{"v": TAXED}]
        asked.loop.resolve.assert_not_awaited()


# ── 2. Every other question reaches the loop ────────────────────────────────


def _loop_call(asked: _Asked) -> dict:
    asked.loop.resolve.assert_awaited_once()
    call = asked.loop.resolve.call_args
    return {"question": call.args[0], **{k: v for k, v in call.kwargs.items() if k != "trace"}}


class TestTheLoopIsAsItWas:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "question",
        [
            # Its definition is in the tables, the loop answers it.
            "已支付销售额是多少？",
            "上个季度哪个地区的订单最多？",
            # Two metrics: Tier 1 answers neither and forwards no definition.
            "含税已支付销售额和退款总额各是多少？",
        ],
    )
    async def test_a_question_that_is_not_one_metric_goes_to_the_loop(self, domain, question):
        refunds = _metric(name="退款总额", sql=FROM_THE_TABLES.replace("已支付", "已退款"), metric_id="m-refunds")
        asked = _Asked(domain, _metric(), refunds)

        response = await asked.ask(question, DEEP)

        assert _loop_call(asked)["question"] == question
        assert asked.executed() == [] and asked.definitions_given == [], "Tier 2 was not asked, nothing ran"
        assert response.result.tier == 3 and response.result.execution_mode == "deep-reasoning"
        assert response.result.synthesized_answer == CANNOT_TELL

    @pytest.mark.asyncio
    @pytest.mark.parametrize("question", ["已支付销售额是多少？", ASKED], ids=["no-metric", "tier-2-had-no-answer"])
    async def test_the_loop_is_handed_what_it_was_handed_in_a_domain_without_metrics(self, domain, question):
        """The loop is handed no definition, no expression and no other argument."""
        asked = _Asked(domain, _metric())
        asked.from_the_tables = NO_TABLE_SQL  # Tier 2 has no answer of its own in either domain
        writer = asked.orchestrator._structured_query_tier._strategies[0]._sql_generator.generate
        writer.side_effect = None
        writer.return_value = _nl_result(NO_TABLE_SQL)

        await asked.ask(question, DEEP)
        with_a_metric = _loop_call(asked)
        asked.loop.resolve.reset_mock()
        asked.metrics()
        await asked.ask(question, DEEP)

        assert with_a_metric == _loop_call(asked)
        assert with_a_metric["catalog_summary"] is None and with_a_metric["tier2_sparql_hint"] is None
        assert not [sql for sql in asked.executed() if "orders" in sql], "no statement of the metric ran"

    @pytest.mark.asyncio
    async def test_a_domain_without_a_sql_source_asks_no_metric(self, domain):
        asked = _Asked(domain, _metric())
        asked.orchestrator._resolve_source_gating = AsyncMock(return_value=TierGating(skip_tier1=True))
        asked.orchestrator._metric_resolver.match = AsyncMock()

        await asked.ask(ASKED, DEEP)

        asked.orchestrator._metric_resolver.match.assert_not_awaited()
        asked.loop.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_request_pinned_to_tier_3_goes_to_the_loop(self, domain):
        asked = _Asked(domain, _metric())

        await asked.ask(ASKED, {**DEEP, "tierOverride": 3})

        asked.loop.resolve.assert_awaited_once()
        assert asked.executed() == []


# ── 3. A caller with a restriction: judged as in standard mode ──────────────

RESTRICTED = {"columnDenylist": DENYLIST}
# Metrics a caller with the column restriction above must not get a number from.
REFUSED = {
    "a denied column": "SELECT count(DISTINCT ssn) * 1.1 AS v FROM customers",
    "a view nobody registered": "SELECT sum(tax_code) * 1.1 AS v FROM customers_v",
    "every column of a table with a denied one": "SELECT * FROM customers LIMIT 3",
}
EACH_ROLE = pytest.mark.parametrize("role", ["data-steward", "namespace-owner"])


class TestARestrictedCaller:
    @pytest.mark.asyncio
    @EACH_MODE
    @EACH_WAY
    @pytest.mark.parametrize("reads", sorted(REFUSED))
    async def test_a_metric_that_reads_what_the_caller_may_not_is_refused(self, domain, options, question, reads):
        asked = _Asked(domain, _metric(sql=REFUSED[reads]))

        with pytest.raises(AccessDeniedError):
            await asked.ask(question, options, "data-steward", **RESTRICTED)

        assert asked.executed() == [], "nothing was handed to the engine"
        asked.loop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    @EACH_MODE
    @EACH_WAY
    async def test_a_metric_on_a_table_the_caller_s_list_leaves_out_is_refused(self, domain, options, question):
        asked = _Asked(domain, _metric())

        with pytest.raises(AccessDeniedError):
            await asked.ask(question, options, tableAllowlist=["customers"])

        assert asked.executed() == []
        asked.loop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    @EACH_MODE
    @EACH_WAY
    async def test_a_metric_the_caller_s_grant_does_not_name_is_refused(self, domain, options, question):
        asked = _Asked(domain, _metric())

        with pytest.raises(AccessDeniedError):
            await asked.ask(question, options, allowedMetrics=["退款总额"])

        assert asked.executed() == [] and asked.definitions_given == [], "no writer was given its definition"
        asked.loop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    @EACH_MODE
    @EACH_WAY
    @EACH_ROLE
    async def test_a_metric_the_caller_may_read_answers_and_its_expression_is_not_shown(
        self, domain, options, question, role
    ):
        asked = _Asked(domain, _metric())

        response = await asked.ask(question, {**options, "includeDebugInfo": True}, role, **RESTRICTED)

        assert response.result.result_rows == [{"v": TAXED}]
        asked.recorder.assert_every_execution_was_authorized_under_the_restriction()
        assert response.result.query_used is None
        assert response.result.kept_query_used is None, "the trace history keeps the statement for the asker to read"
        shown = repr(response.result.model_dump())
        assert "NOTE-9K4-WRITTEN" not in shown and "* 1.1" not in shown, "expression text reached a restricted caller"
        asked.loop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_statement_written_from_the_tables_alone_is_still_shown_to_a_restricted_caller(self, domain):
        """Standard mode: what is held back is what a metric's author wrote, not every statement of such a caller."""
        asked = _Asked(domain)

        response = await asked.ask("已支付销售额是多少？", {"includeDebugInfo": True}, "namespace-owner", **RESTRICTED)

        assert response.result.result_rows == [{"v": UNTAXED}]
        assert response.result.query_used and response.result.kept_query_used
