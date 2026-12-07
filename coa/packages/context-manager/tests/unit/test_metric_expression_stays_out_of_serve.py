# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A writer is handed a metric's statement only for a caller Tier 1 would run the metric for.

And its text reaches no caller whose grant restricts tables or columns.

A governed metric's statement is text a person wrote and can quote a value of a
column the caller's grant denies. Serve reads it from the namespace's graph in one
place, the metric resolver, and it leaves the resolver three ways:

1. Tier 1 runs it and answers with its rows (``query_used`` and the trace history
   withhold the text: ``test_metric_expression_withheld_from_restricted_callers``).
2. A question a metric matches with words left over is declined by Tier 1 and the
   statement is handed to the SQL writer, which is told to extend it.
3. The T-Box of a SPARQL writer's prompt lists the metrics near the question, with
   their statement as a formula.

One rule for 2 and 3, so that a metric is one number whoever asks: the statement is
judged for the asker exactly as Tier 1 judges it before running it (the firewall,
the registered relations). It passes: the writer is handed it, and a restricted
caller gets the rows and neither the statement the writer wrote nor the metric's
text, in the answer or in the trace history. It does not pass: a question that is
the metric plus a condition ends as the metric alone would, refused, and no writer
is asked; a prompt names the metric without its formula.

The graph traversal reads the same graph and returns vertices by IRI and label.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
import rdflib
from coa_authorization.schema_visibility import FULL_VISIBILITY
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, URN_PREFIX
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.exceptions import AccessDeniedError
from coa_serve.query_trace_store import QueryTraceInput, QueryTraceRecorder
from coa_serve.query_utils import namespace_graph_prefix
from coa_serve.tier1.metric_resolver import MetricDefinition, statement_to_judge
from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL
from coa_serve.tier2.ontop.strategy import _formula_shown
from coa_serve.tier2.ontop.tbox_context import MetricContext, TBoxContext, TBoxContextBuilder
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.sampled_values import SampledValues
from coa_serve.tier2.strategy import StrategyResult
from coa_serve.tier3.graph_traverser import GraphTraverser
from coa_serve.trace import TraceCollector

from .test_deep_reasoning_asks_a_defined_metric import (
    BARE,
    EACH_MODE,
    QUALIFIED,
    REFUSED,
    TAXED,
    _Asked,
    _matched,
    _metric,
)
from .test_deep_reasoning_asks_a_defined_metric import EXPRESSION as METRIC_SQL
from .test_denied_column_values_stay_out import _graph_client, _sparql_writer
from .test_not_a_data_query import NS
from .test_restricted_callers_read_registered_relations import DENYLIST, _Domain

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

DENIED_VALUE = "VAL-7Q2-DENIED"
# The statement reads no denied column, so the firewall passes it for the restricted caller.
EXPRESSION = f"SELECT count(*) AS m FROM orders WHERE note = '{DENIED_VALUE}' /* risk_grade {DENIED_VALUE} */"
RESTRICTIONS = [
    pytest.param({"columnDenylist": {"customers": ["ssn", "income", "risk_grade"]}}, id="denied-columns"),
    pytest.param({"tableAllowlist": ["orders"]}, id="table-list"),
    pytest.param({"columnDenylist": {"orders_v": []}}, id="entry-without-a-column"),
]


@pytest.fixture
def domain(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield _Domain()


# ── A question that is a metric plus a condition (standard and deep-reasoning mode) ────────


async def _kept_in_the_history(response) -> QueryTraceInput:
    """What the trace history writes for an answer: the real recorder, a store that keeps its input."""
    store = AsyncMock()
    recorder = QueryTraceRecorder(
        store, request_id="r-1", namespace_id=NS, entry="playground", subject="u", subject_label="u", question="q"
    )
    await recorder.answered(TraceCollector(), response.result, total_ms=5, asker_visibility=FULL_VISIBILITY)
    return store.write.await_args.args[0]


def _expression_text(shown: str) -> list[str]:
    return [part for part in ("NOTE-9K4-WRITTEN", "* 1.1", "SUM(amount)") if part in shown]


@pytest.mark.asyncio
@EACH_MODE
class TestAMetricIsOneNumberWhoeverAsks:
    """The metric of ``test_deep_reasoning_asks_a_defined_metric``: the engine answers the taxed figure only
    for a statement that holds the metric's factor, and the writer keeps to a definition it is given."""

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_a_restricted_caller_who_may_read_the_metric_gets_the_number_everybody_gets(
        self, domain, options, grant
    ):
        asked = _Asked(domain, _metric())

        response = await asked.ask(QUALIFIED, {**options, "includeDebugInfo": True}, "data-steward", **grant)

        assert "Definition SQL: " + METRIC_SQL in asked.definitions_given[-1], "the writer extends the metric"
        assert _matched(response)["governedDefinitionForwarded"] is True
        asked.recorder.assert_every_execution_was_authorized_under_the_restriction()
        everybody = await asked.ask(QUALIFIED, options)
        assert response.result.result_rows == everybody.result.result_rows == [{"v": TAXED}]

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_and_is_handed_neither_the_statement_nor_the_metric_s_text(self, domain, options, grant):
        asked = _Asked(domain, _metric())

        response = await asked.ask(QUALIFIED, {**options, "includeDebugInfo": True}, "data-steward", **grant)

        assert response.result.query_used is None and response.result.sparql_generated is None
        assert _expression_text(repr(response.result.model_dump())) == []
        kept = await _kept_in_the_history(response)
        assert kept.sql is None and kept.sparql is None
        assert _expression_text(repr(kept)) == []
        assert kept.answered_by == "tier2-sql" and kept.row_count == 1  # the record itself is written

    async def test_a_caller_without_a_restriction_reads_the_statement(self, domain, options):
        asked = _Asked(domain, _metric())

        response = await asked.ask(QUALIFIED, {**options, "includeDebugInfo": True})

        assert response.result.result_rows == [{"v": TAXED}]
        assert response.result.query_used == METRIC_SQL
        assert (await _kept_in_the_history(response)).sql == METRIC_SQL

    @pytest.mark.parametrize("reads", sorted(REFUSED))
    async def test_a_metric_that_reads_what_the_caller_may_not_is_refused_and_no_writer_is_asked(
        self, domain, options, reads
    ):
        """A writer asked with the definition has its statement refused afterwards; asked without it,
        it answers with a definition of its own, another number. So no writer is asked."""
        asked = _Asked(domain, _metric(sql=REFUSED[reads]))
        writer = asked.orchestrator._structured_query_tier._strategies[0]._sql_generator

        with pytest.raises(AccessDeniedError):
            await asked.ask(QUALIFIED, options, "data-steward", columnDenylist=DENYLIST)

        writer.generate.assert_not_awaited()
        assert asked.definitions_given == [], "no prompt holds the metric's statement"
        assert asked.executed() == [], "nothing was handed to the engine"
        asked.loop.resolve.assert_not_awaited()

    async def test_a_metric_on_a_table_the_caller_s_list_leaves_out_is_refused_the_same_way(self, domain, options):
        asked = _Asked(domain, _metric())
        writer = asked.orchestrator._structured_query_tier._strategies[0]._sql_generator

        with pytest.raises(AccessDeniedError):
            await asked.ask(QUALIFIED, options, tableAllowlist=["customers"])

        writer.generate.assert_not_awaited()
        assert asked.executed() == []

    @pytest.mark.parametrize("reads", sorted(REFUSED))
    async def test_the_condition_changes_nothing_about_who_is_refused(self, domain, options, reads):
        """The metric alone and the metric plus a condition end the same way for the same caller."""
        asked = _Asked(domain, _metric(sql=REFUSED[reads]))

        for question in (BARE, QUALIFIED):
            with pytest.raises(AccessDeniedError) as refused:
                await asked.ask(question, options, "data-steward", columnDenylist=DENYLIST)
            assert str(refused.value)

        assert asked.executed() == []


@pytest.mark.asyncio
class TestTheJudgementIsTierOnes:
    """``_metric_statement_refusal`` is what decides, with the firewall and the registry Tier 1 uses."""

    async def _refusal(self, domain, sql: str, dimensions: list[str], **grant) -> str | None:
        asked = self._asked = getattr(self, "_asked", None) or _Asked(domain)
        profile = {"userId": "u", "resourceRoles": [{"role": "data-steward", "resourceUID": NS}], **grant}
        return await asked.orchestrator._metric_statement_refusal(sql, dimensions, asked.source_id, profile, NS)

    async def test_a_statement_the_caller_may_run_passes(self, domain):
        assert await self._refusal(domain, METRIC_SQL, [], columnDenylist=DENYLIST) is None

    @pytest.mark.parametrize("reads", sorted(REFUSED))
    async def test_a_statement_the_caller_may_not_run_gives_the_firewall_s_reason(self, domain, reads):
        reason = await self._refusal(domain, REFUSED[reads], [], columnDenylist=DENYLIST)

        assert reason and reason.startswith("Access denied")

    async def test_a_template_is_judged_with_its_placeholders_bound(self, domain):
        """Which tables and columns a statement reads does not depend on the values a caller binds."""
        readable = "SELECT SUM(amount) AS v FROM orders WHERE status = {status}"
        denied = "SELECT count(*) AS v FROM customers WHERE ssn = {ssn}"

        assert statement_to_judge(readable, ["status"]) == "SELECT SUM(amount) AS v FROM orders WHERE status = 'x'"
        assert await self._refusal(domain, readable, ["status"], columnDenylist=DENYLIST) is None
        assert await self._refusal(domain, denied, ["ssn"], columnDenylist=DENYLIST)

    async def test_a_template_that_cannot_be_bound_is_not_one_the_caller_is_known_to_read(self, domain):
        undeclared = "SELECT SUM(amount) AS v FROM orders WHERE status = {status}"

        assert await self._refusal(domain, undeclared, [], columnDenylist=DENYLIST)

    async def test_a_judgement_that_fails_refuses(self, domain):
        asked = _Asked(domain)
        asked.orchestrator._judge_metric_statement = AsyncMock(side_effect=RuntimeError("registry down"))
        profile = {"userId": "u", "resourceRoles": [{"role": "data-steward", "resourceUID": NS}]}

        assert await asked.orchestrator._metric_statement_refusal(METRIC_SQL, [], asked.source_id, profile, NS)
        assert await asked.orchestrator._formula_readable(METRIC_SQL, [], asked.source_id, profile, NS) is False

    async def test_tier_1_asks_the_same_function_before_it_runs_a_metric(self, domain):
        asked = _Asked(domain, _metric())
        judged = AsyncMock(wraps=asked.orchestrator._judge_metric_statement)
        asked.orchestrator._judge_metric_statement = judged

        await asked.ask(BARE, {}, "data-steward", columnDenylist=DENYLIST)
        await asked.ask(QUALIFIED, {}, "data-steward", columnDenylist=DENYLIST)

        assert [call.args[0] for call in judged.await_args_list] == [METRIC_SQL, METRIC_SQL]


class TestTheMetricsOfASparqlWritersPrompt:
    """``format_for_prompt``: a restricted caller's prompt names the formula of a metric marked readable only."""

    @staticmethod
    def _prompt(sampled_values: SampledValues | None, *, readable: bool = False) -> str:
        metric = MetricContext(
            name="paid orders", description="Orders that were paid", formula=EXPRESSION, readable=readable
        )
        tbox = TBoxContext(
            classes=[{"uri": "http://example.org/ontology#Orders", "label": "orders"}], properties=[], metrics=[metric]
        )
        return TBoxContextBuilder(AsyncMock()).format_for_prompt(tbox, NS, sampled_values)

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    def test_a_restricted_caller_s_prompt_names_a_metric_not_judged_readable_without_its_formula(self, grant):
        prompt = self._prompt(SampledValues.for_grant({"userId": "u", **grant}))

        assert "Metric: paid orders — Orders that were paid" in prompt
        assert DENIED_VALUE not in prompt and "formula" not in prompt

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    def test_and_one_judged_readable_with_it(self, grant):
        prompt = self._prompt(SampledValues.for_grant({"userId": "u", **grant}), readable=True)

        assert f"[formula: {EXPRESSION}]" in prompt

    def test_a_prompt_written_without_the_grant_holds_no_formula(self):
        assert DENIED_VALUE not in self._prompt(None)

    def test_a_caller_without_a_restriction_gets_the_formula(self):
        assert f"[formula: {EXPRESSION}]" in self._prompt(SampledValues.for_grant({"userId": "u"}))


@pytest.mark.asyncio
class TestTheSparqlWriterIsAskedWithAMetricNearTheQuestion:
    """The real translator: the T-Box is built from the graph and the hits, and the model is a stand-in
    that keeps what it is shown. The hit is a metric, as the vector index returns one."""

    async def _asked(self, grant: dict | None, readable=None):
        llm, prompts = _sparql_writer()
        resolver = MagicMock()
        resolver.lookup.return_value = MetricDefinition(
            metric_id="m1",
            name="paid orders",
            description="Orders that were paid",
            sql_template=EXPRESSION,
            data_source_id="ds-1",
        )
        translator = NLtoSPARQL(
            graph_client=_graph_client(),
            llm_client=llm,
            graph_uri_template="https://test.local/{namespace}",
            metric_resolver=resolver,
        )
        hits = [
            VectorHit(type="ontology_class", score=0.9, entity_id="c", uri="http://example.org/ontology#Orders"),
            VectorHit(type="metric", score=0.9, entity_id="m1", metadata={"name": "paid orders"}),
        ]
        sampled = None if grant is None else SampledValues.for_grant({"userId": "u", **grant})
        result = await translator.translate(
            "paid orders by state", NS, vector_hits=hits, sampled_values=sampled, formula_readable=readable
        )
        assert prompts and "Metric: paid orders" in "\n".join(prompts), "the metric did not reach the prompt"
        return "\n".join(prompts), result

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_a_restricted_caller_s_writer_is_shown_the_formula_of_a_metric_that_caller_may_read(self, grant):
        judge = AsyncMock(return_value=True)

        prompt, result = await self._asked(grant, judge)

        assert f"[formula: {EXPRESSION}]" in prompt
        judge.assert_awaited_once_with(EXPRESSION, [], "ds-1")  # the statement, its dimensions, its source
        assert _formula_shown(result), "what the writer wrote is marked as written from a metric's formula"

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_and_not_of_one_that_caller_may_not_read(self, grant):
        prompt, result = await self._asked(grant, AsyncMock(return_value=False))

        assert DENIED_VALUE not in prompt and not _formula_shown(result)

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_not_told_how_to_judge_the_writer_is_shown_no_formula(self, grant):
        """The translate action: what it returns is the statement itself, which cannot be withheld."""
        prompt, result = await self._asked(grant)

        assert DENIED_VALUE not in prompt and not _formula_shown(result)

    async def test_a_second_attempt_of_the_request_keeps_the_first_judgement(self):
        """The VKG path asks the writer again with the T-Box of its first attempt and no judge."""
        _, first = await self._asked(RESTRICTIONS[0].values[0], AsyncMock(return_value=True))
        llm, prompts = _sparql_writer()
        translator = NLtoSPARQL(
            graph_client=_graph_client(), llm_client=llm, graph_uri_template="https://test.local/{namespace}"
        )

        again = await translator.translate(
            "paid orders by state",
            NS,
            tbox_context=first.tbox_context,
            sampled_values=SampledValues.for_grant({"userId": "u", **RESTRICTIONS[0].values[0]}),
        )

        assert f"[formula: {EXPRESSION}]" in "\n".join(prompts) and _formula_shown(again)

    async def test_not_told_the_grant_the_writer_is_shown_no_formula(self):
        prompt, _ = await self._asked(None)

        assert DENIED_VALUE not in prompt

    async def test_a_caller_without_a_restriction_s_writer_is_shown_it_and_nothing_is_marked(self):
        prompt, result = await self._asked({})

        assert f"[formula: {EXPRESSION}]" in prompt and not _formula_shown(result)


@pytest.mark.asyncio
class TestAStatementWrittenWithAFormulaInItsPrompt:
    """The VKG path's answer: SPARQL the writer wrote and the SQL compiled from it."""

    WRITTEN = StrategyResult(
        sql=f"SELECT count(*) AS m FROM orders WHERE note = '{DENIED_VALUE}'",
        rows=[{"m": 3}],
        columns=["m"],
        confidence=0.9,
        strategy_name="ontop",
        trace_steps=[],
        ontop_assembly=True,
        sparql=f'SELECT (COUNT(?o) AS ?m) WHERE {{ ?o :note "{DENIED_VALUE}" }}',
        row_count=1,
        metric_formula_shown=True,
    )

    async def _answer(self, domain, **grant):
        asked = _Asked(domain)
        asked.orchestrator._structured_query_tier.resolve = AsyncMock(return_value=self.WRITTEN)
        return await asked.ask("how many paid orders by state", {"includeDebugInfo": True}, "data-steward", **grant)

    @pytest.mark.parametrize("grant", RESTRICTIONS)
    async def test_a_restricted_caller_gets_the_rows_and_neither_statement(self, domain, grant):
        response = await self._answer(domain, **grant)

        assert response.result.result_rows == [{"m": 3}]
        assert response.result.query_used is None and response.result.sparql_generated is None
        assert DENIED_VALUE not in repr(response.result.model_dump())
        kept = await _kept_in_the_history(response)
        assert kept.sql is None and kept.sparql is None and DENIED_VALUE not in repr(kept)

    async def test_the_judgement_handed_to_the_strategies_is_tier_one_s(self, domain):
        """What a strategy asks before a restricted caller's prompt names a formula."""
        asked = _Asked(domain)
        await self._answer_with(asked, columnDenylist=DENYLIST)
        context = asked.orchestrator._structured_query_tier.resolve.await_args.args[2]

        assert await context.formula_readable(METRIC_SQL, [], asked.source_id) is True
        assert await context.formula_readable(REFUSED["a denied column"], [], asked.source_id) is False

    async def _answer_with(self, asked, **grant):
        asked.orchestrator._structured_query_tier.resolve = AsyncMock(return_value=self.WRITTEN)
        return await asked.ask("how many paid orders by state", {}, "data-steward", **grant)


# ── The graph traversal (REST ``graph/traverse``, MCP ``graph_traversal``, Tier 3) ──────────────

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
OWL = "http://www.w3.org/2002/07/owl#"
COA_VOCAB = f"urn:{URN_PREFIX}:vocab#"
TRAVERSED = "11111111-1111-4111-8111-111111111111"
METRIC = f"urn:{URN_PREFIX}:{TRAVERSED}:metric:paid_revenue"
ORDERS = "http://example.org/ontology#Orders"
STATUS = "http://example.org/ontology#Orders_status"
SAMPLED_VALUE = "refunded-in-dispute"
TEMPLATE = "https://graphs.example/{namespace}"


class _Graph:
    """The namespace's graphs in memory, answering the traverser's own SPARQL (the governed-metrics graph as
    the metric service writes it, and an induced ontology with a sampled value)."""

    def __init__(self) -> None:
        prefix = namespace_graph_prefix(TEMPLATE, TRAVERSED)
        dialects = json.dumps([{"dialect": "TRINO", "expression": EXPRESSION}]).replace('"', '\\"')
        metric = [
            f"<{METRIC}> <{RDF}type> <{OWL}Class> .",
            f"<{METRIC}> <{RDFS}subClassOf> <{COA_VOCAB}GovernedMetric> .",
            f'<{METRIC}> <{RDFS}label> "paid_revenue" .',
            f'<{METRIC}> <{RDFS}comment> "Revenue of paid orders" .',
            f'<{METRIC}> <{COA_VOCAB}sourceTable> "orders" .',
            f'<{METRIC}> <{COA_VOCAB}expressionDialects> "{dialects}" .',
            f"<{METRIC}> <{COA_VOCAB}governedMetricFor> <{ORDERS}> .",
        ]
        induced = [
            f"<http://example.org/ontology> <{RDF}type> <{OWL}Ontology> .",
            f"<{ORDERS}> <{RDF}type> <{OWL}Class> .",
            f'<{ORDERS}> <{RDFS}label> "orders" .',
            f"<{STATUS}> <{RDF}type> <{OWL}DatatypeProperty> .",
            f"<{STATUS}> <{RDFS}domain> <{ORDERS}> .",
            f'<{STATUS}> <{RDFS}label> "status" .',
            f'<{STATUS}> <{COA_VOCAB}distinctValues> "{SAMPLED_VALUE}" .',
        ]
        self.dataset = rdflib.Dataset()
        self.asked: list[str] = []
        for segment, triples in ((quote(GOVERNED_METRICS_ONTOLOGY_ID, safe=""), metric), ("induced", induced)):
            self.dataset.graph(rdflib.URIRef(f"{prefix}{segment}")).parse(data="\n".join(triples), format="nt")

    async def query(self, sparql: str) -> list[dict]:
        self.asked.append(sparql)
        return [{str(name): str(value) for name, value in row.asdict().items()} for row in self.dataset.query(sparql)]


@pytest.mark.asyncio
class TestTheGraphTraversal:
    async def test_a_traversal_from_the_metric_returns_names_and_no_statement(self):
        graph = _Graph()

        entities = await GraphTraverser(graph, TEMPLATE).traverse_graph(METRIC, TRAVERSED, max_hops=2, direction="both")

        assert graph.asked, "the traverser asked the graph nothing"
        assert METRIC in {entity.uri for entity in entities} | {
            rel.get("source_uri") for entity in entities for rel in entity.relationships
        }
        assert DENIED_VALUE not in repr(entities) and "SELECT" not in repr(entities)
        assert SAMPLED_VALUE not in repr(entities)

    async def test_a_traversal_from_a_class_reaches_the_metric_and_no_statement(self):
        graph = _Graph()

        entities = await GraphTraverser(graph, TEMPLATE).traverse_graph(ORDERS, TRAVERSED, max_hops=2, direction="both")

        assert METRIC in repr(entities)
        assert DENIED_VALUE not in repr(entities) and SAMPLED_VALUE not in repr(entities)

    @pytest.mark.parametrize("question", ["paid_revenue", "orders status", DENIED_VALUE, SAMPLED_VALUE])
    async def test_a_traversal_by_words_returns_no_statement_and_no_sampled_value(self, question):
        graph = _Graph()
        traverser = GraphTraverser(graph, TEMPLATE)

        found = await traverser.traverse(question, TRAVERSED, entities=question.split())
        hopped = await traverser.traverse_from_uris([METRIC, ORDERS, STATUS], TRAVERSED, max_hops=2)

        assert graph.asked
        assert DENIED_VALUE not in repr(found) + repr(hopped)
        assert SAMPLED_VALUE not in repr(found) + repr(hopped)


# ── Who reads a metric's statement ──────────────────────────────────────────────────────────

SRC = Path(__file__).resolve().parents[2] / "src" / "coa_serve"
# Every place outside the resolver that reads the statement of a metric (``sql_template``) or the formula
# the T-Box carries (``formula``), with what a restricted caller gets there. A new reader is a new way out
# of the resolver: say here what it does for a restricted caller, and test it.
REVIEWED_READERS = {
    # Tier 1: whether there is a statement to run (twice), the statement it runs, and the one it records for
    # the latency split; and the statement judged for the asker before a writer is handed the definition.
    # The answer and the trace history withhold the text from a restricted caller (restricts_data(profile)).
    ("orchestrator.py", "sql_template"): 5,
    # Carries it into the T-Box context; format_for_prompt writes it for an unrestricted caller, and for a
    # restricted one when it passed Tier 1's judgement (MetricContext.readable).
    ("tier2/ontop/tbox_context.py", "sql_template"): 1,
    ("tier2/ontop/tbox_context.py", "formula"): 2,
    # The formula handed to that judgement, and whether there is one to judge.
    ("tier2/ontop/nl_to_sparql.py", "formula"): 2,
}


def test_the_places_that_read_a_metric_s_statement_are_the_reviewed_ones():
    found: dict[tuple[str, str], int] = {}
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if relative == "tier1/metric_resolver.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            read = isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
            if read and node.attr in ("sql_template", "formula"):
                found[(relative, node.attr)] = found.get((relative, node.attr), 0) + 1

    assert found == REVIEWED_READERS
