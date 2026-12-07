# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A question asked of a data domain that has nothing published yet is answered at once, with the reason.

Run through the whole cascade, a question asked of a new data domain before its
ontology is induced takes most of a minute and answers "no order data was
found". Nothing in that says the data domain has no ontology yet, and a
first-time user reads it as "the data is not connected".

The rule: when there is positive proof that nothing is published in the data
domain (no accepted ontology graph, no governed metric, no document source), no
model, retrieval or engine is asked. A manager of the data domain reads which
step is missing and what to do next; anybody else reads that it is not ready
and whom to ask. Everything else, including every read that fails, runs the
cascade.
"""

from __future__ import annotations

import asyncio
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve import main as serve_main
from coa_serve import namespace_readiness, plain_answers
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.namespace_readiness import MissingStep, NamespaceReadiness
from coa_serve.query_trace_store import Status
from coa_serve.trace import TraceCollector

from .test_not_a_data_query import DATA_SQL, NS, _layered, _request

pytestmark = pytest.mark.unit

TEMPLATE = "https://graphs.example/{namespace}/"
_HAN = re.compile(r"[一-鿿]")


def _source(status: str, *, kind: str = "DATABASE", sub_type: str = "GLUE_DATABASE") -> dict:
    return {"sourceType": kind, "sourceSubType": sub_type, "status": status, "sourceId": f"ds-{status.lower()}"}


class _Registry:
    """Stands in for the sources registry: the data domain's source records, or a read that failed."""

    available = True

    def __init__(self, sources: list[dict] | None, *, graph_source: bool = False) -> None:
        self._sources = sources
        self._graph_source = graph_source

    async def database_sources(self, namespace: str):
        if self._sources is None:
            return None
        return [s for s in self._sources if s["sourceType"] == "DATABASE"]

    async def document_sources(self, namespace: str):
        if self._sources is None:
            return None
        return [s for s in self._sources if s["sourceType"] == "DOCUMENTS"]

    async def get_source_composition(self, namespace: str) -> SourceComposition:
        if not self._sources:
            return SourceComposition.unknown_composition()
        backends = {StructuredBackend.SQL}
        if self._graph_source:
            backends.add(StructuredBackend.RDF_SPARQL)
        return SourceComposition(
            has_structured_source=True, has_unstructured_source=False, structured_backends=frozenset(backends)
        )


class _Graph:
    """Stands in for the graph store: which ontology graphs and governed metrics a data domain has."""

    def __init__(
        self, *, ontologies: int = 0, metrics: int = 0, classes: int = 0, fails: BaseException | None = None
    ) -> None:
        self.ontologies = ontologies
        self.metrics = metrics
        self.classes = classes
        self.fails = fails
        self.queries: list[str] = []

    async def query(self, sparql: str) -> list[dict]:
        self.queries.append(sparql)
        if self.fails is not None:
            raise self.fails
        if "owl:Class" in sparql:
            return [{"g": f"https://graphs.example/{NS}/legacy"}] * self.classes
        if "owl:Ontology" in sparql:
            return [{"g": f"https://graphs.example/{NS}/o{i}"} for i in range(self.ontologies)]
        return [{"s": "urn:metric"}] * self.metrics


def _readiness(sources, graph: _Graph | None = None, **registry) -> NamespaceReadiness:
    return NamespaceReadiness(_Registry(sources, **registry), graph or _Graph(), graph_uri_template=TEMPLATE)


class TestWhichStepIsMissing:
    @pytest.mark.parametrize(
        "sources, expected",
        [
            ([], MissingStep.SOURCE),
            ([_source("REGISTERED")], MissingStep.SCAN),
            ([_source("SCANNING")], MissingStep.SCAN),
            ([_source("ENRICHING")], MissingStep.SCAN),
            ([_source("SCAN_FAILED")], MissingStep.SCAN),
            ([_source("PENDING_REVIEW")], MissingStep.APPROVAL),
            ([_source("APPROVING")], MissingStep.APPROVAL),
            ([_source("APPROVAL_FAILED")], MissingStep.APPROVAL),
            ([_source("APPROVED")], MissingStep.ONTOLOGY),
            ([_source("RESCAN_REVIEW")], MissingStep.ONTOLOGY),
            # The furthest any source has come is where the data domain stands.
            ([_source("SCANNING"), _source("PENDING_REVIEW")], MissingStep.APPROVAL),
            ([_source("PENDING_REVIEW"), _source("APPROVED")], MissingStep.ONTOLOGY),
        ],
    )
    async def test_the_step_follows_how_far_the_sources_have_come(self, sources, expected):
        assert await _readiness(sources).missing_step(NS) is expected

    async def test_the_graph_is_asked_for_ontologies_and_for_governed_metrics_of_this_data_domain_only(self):
        graph = _Graph()
        await _readiness([_source("APPROVED")], graph).missing_step(NS)

        # The anchor and the governed-metrics graph, then any class under the prefix.
        assert len(graph.queries) == 3
        assert all(f"https://graphs.example/{NS}/" in sparql for sparql in graph.queries)

    async def test_a_ready_data_domain_costs_the_two_cheap_lookups_only(self):
        graph = _Graph(ontologies=1)
        assert await _readiness([_source("APPROVED")], graph).missing_step(NS) is None

        assert len(graph.queries) == 2
        assert not any("owl:Class" in sparql for sparql in graph.queries)


class TestOnlyPositiveProofCounts:
    """Each of these runs the question: ``None``."""

    @pytest.mark.parametrize(
        "readiness",
        [
            pytest.param(lambda: _readiness([_source("APPROVED")], _Graph(ontologies=1)), id="an-accepted-ontology"),
            pytest.param(lambda: _readiness([_source("APPROVED")], _Graph(metrics=1)), id="a-governed-metric"),
            pytest.param(
                lambda: _readiness([_source("APPROVED")], _Graph(classes=1)), id="a-graph-loaded-without-its-anchor"
            ),
            pytest.param(lambda: _readiness(None), id="sources-unread"),
            pytest.param(
                lambda: _readiness([_source("APPROVED"), _source("COMPLETED", kind="DOCUMENTS", sub_type="S3")]),
                id="a-document-source",
            ),
            pytest.param(lambda: _readiness([_source("APPROVED")], graph_source=True), id="a-graph-source"),
            pytest.param(
                lambda: _readiness([_source("APPROVED")], _Graph(fails=RuntimeError("down"))), id="graph-unread"
            ),
            pytest.param(lambda: _readiness([_source("SOMETHING_NEW")]), id="a-status-nobody-knows"),
            pytest.param(lambda: _readiness([_source("DELETING")]), id="a-source-being-deleted"),
            pytest.param(
                lambda: NamespaceReadiness(_Registry([_source("APPROVED")]), _Graph(), graph_uri_template=""),
                id="no-graph-template",
            ),
        ],
    )
    async def test_nothing_is_proven(self, readiness, monkeypatch):
        monkeypatch.delenv("GRAPH_URI_TEMPLATE", raising=False)
        assert await readiness().missing_step(NS) is None

    async def test_a_graph_that_does_not_answer_in_time_is_unknown(self, monkeypatch):
        monkeypatch.setattr(namespace_readiness, "_GRAPH_LOOKUP_TIMEOUT_S", 0.01)
        graph = _Graph()

        async def _never(sparql: str) -> list[dict]:
            await asyncio.sleep(5)
            return []

        graph.query = _never
        assert await _readiness([_source("APPROVED")], graph).missing_step(NS) is None

    async def test_a_registry_that_raises_is_unknown(self):
        registry = _Registry([_source("APPROVED")])
        registry.database_sources = AsyncMock(side_effect=RuntimeError("down"))
        readiness = NamespaceReadiness(registry, _Graph(), graph_uri_template=TEMPLATE)

        assert await readiness.missing_step(NS) is None

    async def test_a_registry_that_is_not_configured_is_unknown(self):
        registry = _Registry([_source("APPROVED")])
        registry.available = False

        assert await NamespaceReadiness(registry, _Graph(), graph_uri_template=TEMPLATE).missing_step(NS) is None


class TestWhatIsRemembered:
    async def test_not_ready_is_asked_again_so_the_first_question_after_acceptance_is_answered(self):
        graph = _Graph()
        readiness = _readiness([_source("APPROVED")], graph)
        assert await readiness.missing_step(NS) is MissingStep.ONTOLOGY

        graph.ontologies = 1  # the proposal was accepted
        assert await readiness.missing_step(NS) is None

    async def test_a_ready_data_domain_is_not_asked_about_again_for_a_while(self):
        graph = _Graph(ontologies=1)
        readiness = _readiness([_source("APPROVED")], graph)
        assert await readiness.missing_step(NS) is None
        asked = len(graph.queries)

        assert await readiness.missing_step(NS) is None
        assert len(graph.queries) == asked


def _orchestrator(step: MissingStep | None):
    orchestrator, parts = _layered(nl_sql=DATA_SQL, vkg_sql=DATA_SQL)
    readiness = MagicMock()
    readiness.missing_step = AsyncMock(return_value=step)
    orchestrator._namespace_readiness = readiness  # noqa: SLF001 - what main wires in
    return orchestrator, parts


def _nothing_was_asked(parts) -> bool:
    return not (
        parts["bedrock"].converse.await_count
        or parts["bedrock"].embed.await_count
        or parts["executor"].execute.await_count
        or parts["generator"].generate.await_count
    )


class TestTheAnswer:
    QUESTION_ZH = "一共有多少订单？"
    QUESTION_EN = "How many orders are there?"

    @pytest.mark.parametrize("step", list(MissingStep))
    @pytest.mark.parametrize("options", [{}, {"mode": "deep-reasoning"}, {"tierOverride": 2}, {"tierOverride": 3}])
    async def test_a_manager_is_told_the_step_and_nothing_is_run(self, step, options):
        orchestrator, parts = _orchestrator(step)
        response = await orchestrator.resolve(_request("namespace-owner", self.QUESTION_ZH, **options))

        result = response.result
        assert result.synthesized_answer == plain_answers.not_ready(step.value, self.QUESTION_ZH, manager=True)
        assert _HAN.search(result.synthesized_answer)
        assert result.tier == 0
        assert not result.result_rows
        assert result.metadata["notReady"] == step.value
        assert _nothing_was_asked(parts)
        gate = [s for s in result.trace if s.step == "routing.select"]
        assert [s.detail for s in gate] == [{"gating": "namespace_not_ready", "missing": step.value}]

    @pytest.mark.parametrize("step", list(MissingStep))
    @pytest.mark.parametrize("role", ["data-analyst", "mcp-service-reader", "data-steward"])
    async def test_anybody_else_is_told_it_is_not_ready_and_whom_to_ask(self, step, role):
        orchestrator, parts = _orchestrator(step)
        response = await orchestrator.resolve(_request(role, self.QUESTION_ZH))

        result = response.result
        assert result.synthesized_answer == "这个数据域还没有准备好，请联系数据域的管理者。"
        # Nothing the answer carries says how far the data domain has come.
        assert step.value not in repr(result.model_dump())
        assert result.metadata["notReady"] == "not_ready"
        assert _nothing_was_asked(parts)

    async def test_an_english_question_is_answered_in_english(self):
        orchestrator, _ = _orchestrator(MissingStep.ONTOLOGY)
        owner = await orchestrator.resolve(_request("namespace-owner", self.QUESTION_EN))
        analyst = await orchestrator.resolve(_request("data-analyst", self.QUESTION_EN))

        for response in (owner, analyst):
            assert not _HAN.search(response.result.synthesized_answer)
        assert "no ontology" in owner.result.synthesized_answer
        assert analyst.result.synthesized_answer == (
            "This data domain is not ready for questions yet. Please contact the people who manage it."
        )

    def test_every_step_says_where_the_data_domain_stands_and_what_to_do_next(self):
        for step in MissingStep:
            chinese = plain_answers.not_ready(step.value, self.QUESTION_ZH, manager=True)
            english = plain_answers.not_ready(step.value, self.QUESTION_EN, manager=True)
            assert "下一步：" in chinese and "Next: " in english
            assert _HAN.search(chinese) and not _HAN.search(english)
        told = {plain_answers.not_ready(step.value, self.QUESTION_ZH, manager=True) for step in MissingStep}
        assert len(told) == len(MissingStep)

    async def test_a_ready_data_domain_is_answered(self):
        orchestrator, parts = _orchestrator(None)
        response = await orchestrator.resolve(_request("namespace-owner", self.QUESTION_EN))

        assert response.result.tier == 2
        assert "notReady" not in (response.result.metadata or {})
        assert parts["executor"].execute.await_count == 1

    async def test_a_request_to_change_data_is_still_refused_first(self):
        from coa_serve.exceptions import ReadOnlyRequestError

        orchestrator, _ = _orchestrator(MissingStep.ONTOLOGY)
        with pytest.raises(ReadOnlyRequestError):
            await orchestrator.resolve(_request("namespace-owner", "UPDATE orders SET status = 'PAID'"))


class _Recorder:
    """Stands in for the query trace recorder: keeps what was filed as answered."""

    session_id = None

    def __init__(self) -> None:
        self.answers: list[str] = []

    def session_asker(self) -> str:
        return ""

    async def session_turns(self, session_id: str, *, limit: int):
        raise AssertionError("no session was named")

    async def failed(self, trace, *, status: str, error_type: str, total_ms: int) -> None:
        raise AssertionError(f"filed as {status} / {error_type}: {Status.ERROR.value} is not what happened")

    async def answered(self, trace, result, **kwargs) -> None:
        self.answers.append(result.synthesized_answer)

    def abandoned(self, *args, **kwargs) -> None:
        raise AssertionError("the caller did not go away")


class TestEveryWayOfAsking:
    QUESTION = "一共有多少订单？"

    async def test_the_playground_stream_ends_with_the_sentence(self, monkeypatch):
        orchestrator, parts = _orchestrator(MissingStep.APPROVAL)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        monkeypatch.setattr(serve_main, "_session_metadata", None)
        recorder = _Recorder()
        request = _request("namespace-owner", self.QUESTION)

        events = [
            event
            async for event in serve_main._handle_streaming_query(  # noqa: SLF001 - the transport's own function
                {"query": request.query}, request, "r-1", "u", recorder
            )
        ]

        expected = plain_answers.not_ready("not_approved", self.QUESTION, manager=True)
        assert not any(event["type"] == "error" for event in events)
        assert expected in repr(events)
        assert recorder.answers == [expected]
        assert _nothing_was_asked(parts)

    async def test_a_tool_call_over_mcp_gets_the_same_sentence(self, monkeypatch):
        orchestrator, parts = _orchestrator(MissingStep.APPROVAL)
        monkeypatch.setattr(serve_main, "_orchestrator", orchestrator)
        recorder = _Recorder()
        request = _request("data-analyst", self.QUESTION)

        answers = [
            answer
            async for answer in serve_main._handle_blocking_query(request, "r-1", recorder)  # noqa: SLF001
        ]

        assert len(answers) == 1
        assert answers[0]["result"]["synthesizedAnswer"] == "这个数据域还没有准备好，请联系数据域的管理者。"
        assert "error" not in answers[0]
        assert _nothing_was_asked(parts)


def test_serve_always_wires_the_check_in():
    # ``main`` builds it for every deployment. There is no switch: a read that fails
    # already runs the question, so nothing is left for a switch to guard.
    import inspect

    source = inspect.getsource(serve_main)
    assert "namespace_readiness = NamespaceReadiness(sources_registry, neptune_client)" in source
    assert "namespace_readiness=namespace_readiness" in source
    assert "NAMESPACE_READINESS" not in source


class TestTheCheckItself:
    """``Orchestrator._not_ready_answer``, asked directly: what it returns decides whether the cascade runs."""

    QUESTION = "一共有多少订单？"

    async def _ask(self, orchestrator, role: str = "namespace-owner"):
        request = _request(role, self.QUESTION)
        return await orchestrator._not_ready_answer(  # noqa: SLF001 - the function under test
            request.query, request.namespace, request.profile, TraceCollector(), None
        )

    @pytest.mark.parametrize("step", list(MissingStep))
    async def test_a_missing_step_is_an_answer(self, step):
        orchestrator, _ = _orchestrator(step)
        response = await self._ask(orchestrator)

        assert response.result.synthesized_answer == plain_answers.not_ready(step.value, self.QUESTION, manager=True)
        assert response.result.metadata["notReady"] == step.value

    async def test_nothing_proven_is_no_answer_and_the_cascade_runs(self):
        orchestrator, _ = _orchestrator(None)
        assert await self._ask(orchestrator) is None

    async def test_without_the_check_there_is_no_answer(self):
        orchestrator, _ = _layered(nl_sql=DATA_SQL, vkg_sql=DATA_SQL)
        assert await self._ask(orchestrator) is None

    async def test_a_check_whose_reads_fail_is_no_answer(self):
        # The real check over a registry that raises: it answers "nothing proven", not an error.
        registry = _Registry([_source("APPROVED")])
        registry.database_sources = AsyncMock(side_effect=RuntimeError("down"))
        orchestrator, _ = _layered(nl_sql=DATA_SQL, vkg_sql=DATA_SQL)
        orchestrator._namespace_readiness = NamespaceReadiness(  # noqa: SLF001
            registry, _Graph(), graph_uri_template=TEMPLATE
        )

        assert await self._ask(orchestrator) is None


async def test_an_orchestrator_built_without_the_check_runs_every_question():
    orchestrator, parts = _layered(nl_sql=DATA_SQL, vkg_sql=DATA_SQL)
    response = await orchestrator.resolve(_request("namespace-owner", "How many orders are there?"))

    assert response.result.tier == 2
    assert parts["executor"].execute.await_count == 1
    assert "notReady" not in (response.result.metadata or {})
