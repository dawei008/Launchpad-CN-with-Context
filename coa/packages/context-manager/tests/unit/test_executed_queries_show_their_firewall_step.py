# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Deep Reasoning runs its queries through the firewall, and a trace that ran a query says so.

Two things are pinned here.

1. Deep Reasoning (``options.mode = "deep-reasoning"``) has two tools that run a
   query, ``nl_to_sql`` and ``nl_to_sparql``, called from three places: the
   prefetch on the whole question, a step of the reasoning loop, and the revision
   after a result check. Each is driven on the real orchestrator, retriever,
   controller, tools, Tier 2 strategies and firewall (seed policies); only the
   model, the VKG service and the engine are stand-ins. A caller whose grant names
   some tables and denies some columns is refused a statement outside it before
   anything reaches the engine, and what does reach the engine is the text the
   firewall authorized under that grant.

2. The trace the caller receives. Every way to an engine - the Tier 1 metric, the
   two Tier 2 routes, the vote, the SQL agent, and the three Deep Reasoning calls -
   leaves an authorization step and a firewall step with the outcome of the
   judgment whenever a statement ran. The console reads "not applicable" from the
   absence of those steps, so a trace that ran a query and has none says the
   firewall did not apply when it did.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import VectorHit
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from coa_serve.tier2.strategy import StructuredQueryTier
from coa_serve.tier3.agentic import AgenticBudgetConfig
from coa_serve.tier3.agentic.controller import ReasoningController
from coa_serve.tier3.agentic.models import PlannerDecision, SubQuestion
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.agentic.tools import ToolRegistry
from coa_serve.tier3.agentic.tools.structured_tool import (
    NL_TO_SPARQL_TOOL,
    NL_TO_SQL_TOOL,
    build_structured_tools,
)
from coa_serve.tier3.synthesizer import SynthesisResult
from coa_serve.trace import TraceCollector

from .strands_fake import install_fake_strands
from .test_not_a_data_query import NS, _context, _nl_result, _nl_to_sql, _ontop, _profile, _vkg_client
from .test_restricted_statements_pass_the_allowlist import (
    LISTED,
    REPAIRED,
    RESTRICTIONS,
    _grant,
    _Recorder,
    _through_tier1,
)
from .test_tier3_agentic_e2e_properties import FakeDecomposer, ScriptedPlanner

pytestmark = pytest.mark.unit

QUESTION = "monthly totals"
# What the SQL writer answers first on the way that ends in a revision: inside every grant used here.
FIRST = "SELECT count(*) AS n FROM orders"

# Outside each grant of RESTRICTIONS: a table the allowlist does not name, a column the denylist names.
OUTSIDE = {
    "tables": "SELECT id FROM customers",
    "columns": "SELECT ssn FROM customers",
}
EACH_RESTRICTION = pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))

AUTHORIZE_STEPS = frozenset({"t1.authorize", "t2.sql.authorize", "t2.vkg.authorize"})
FIREWALL_STEPS = frozenset({"t1.firewall", "t2.sql.firewall", "t2.vkg.firewall"})
# The statuses the console reads as "allowed" and as "passed" (the VKG route writes "success" on both steps).
ALLOWED = frozenset({"allow", "success"})
PASSED = frozenset({"ok", "success"})


# ── Deep Reasoning, assembled from the real parts ───────────────────────────


class _Synthesizer:
    """Writes the same answer from whatever the session gathered."""

    async def synthesize(self, query, chunks, entities, **_):
        return SynthesisResult(answer="final answer", confidence=0.8, duration_ms=1)


class _CheckingPlanner(ScriptedPlanner):
    """A planner that also flags the first SQL result, as ``options.sqlResultCheck`` lets it."""

    async def check_sql_result(self, *, question, sql, rows, row_count):
        return "the result counts orders, the question asks for totals"


def _deep_reasoning(
    recorder: _Recorder, sql: str, *, tool: str | None, planner=None, first_sql: str | None = None
) -> Orchestrator:
    """The orchestrator with a Deep Reasoning retriever whose two query tools sit on the real Tier 2 strategies.

    ``tool``: the tool the planner calls in the loop, or None for a loop that calls none.
    ``first_sql``: what the SQL writer answers the first time it is asked, when that is not ``sql``.
    """
    nl_to_sql = _nl_to_sql(sql, recorder.executor, recorder.firewall)
    if first_sql is not None:
        nl_to_sql._sql_generator.generate.side_effect = [_nl_result(first_sql), _nl_result(sql)]
    ontop = _ontop(_vkg_client(sql, sql), recorder.executor, recorder.firewall)
    tier = StructuredQueryTier(strategies=[nl_to_sql, ontop])
    registry = ToolRegistry()
    build_structured_tools(registry, tier)
    script = [[PlannerDecision(tool, {"query": QUESTION})]] if tool else []
    retriever = AgenticRetriever(
        registry=registry,
        controller=ReasoningController(planner or ScriptedPlanner(script, default_sufficiency=True)),
        decomposer=FakeDecomposer([SubQuestion(text=QUESTION)]),
        synthesizer=_Synthesizer(),
        budget=AgenticBudgetConfig(),
        final_semantic_search=False,
    )
    bedrock = AsyncMock()
    bedrock.model_id = "model-x"
    bedrock.embed.return_value = [0.1] * 16
    metric_resolver = MagicMock()
    metric_resolver.match = AsyncMock(return_value=MetricMatch(found=False))
    return Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=MagicMock(),
        structured_query_tier=tier,
        query_executor=recorder.executor,
        bedrock_client=bedrock,
        firewall=recorder.firewall,
        agentic_retriever=retriever,
    )


def _request(profile: dict, **options) -> InvokeRequest:
    return InvokeRequest(query=QUESTION, namespace=NS, options={"mode": "deep-reasoning", **options}, profile=profile)


async def _ask(orchestrator: Orchestrator, profile: dict, trace: TraceCollector | None = None, **options):
    return await orchestrator.resolve(_request(profile, **options), trace=trace)


async def _in_the_prefetch(recorder, sql, profile, trace=None):
    """The SQL writer on the whole question before the loop (the recommended default)."""
    return await _ask(_deep_reasoning(recorder, sql, tool=None), profile, trace)


async def _in_the_loop_sql(recorder, sql, profile, trace=None):
    return await _ask(_deep_reasoning(recorder, sql, tool=NL_TO_SQL_TOOL), profile, trace, prefetchMode="off")


async def _in_the_loop_sparql(recorder, sql, profile, trace=None):
    return await _ask(_deep_reasoning(recorder, sql, tool=NL_TO_SPARQL_TOOL), profile, trace, prefetchMode="off")


async def _in_the_revision(recorder, sql, profile, trace=None):
    """The prefetch statement is inside every grant; the result check flags it and the writer answers ``sql``."""
    planner = _CheckingPlanner([], default_sufficiency=True)
    orchestrator = _deep_reasoning(recorder, sql, tool=None, planner=planner, first_sql=FIRST)
    return await _ask(orchestrator, profile, trace)


DEEP_REASONING_CALLS = {
    "prefetch": _in_the_prefetch,
    "loop_nl_to_sql": _in_the_loop_sql,
    "loop_nl_to_sparql": _in_the_loop_sparql,
    "revision": _in_the_revision,
}
EACH_CALL = pytest.mark.parametrize("call", sorted(DEEP_REASONING_CALLS))


# ── 1. The grant holds on every Deep Reasoning call ─────────────────────────


class TestDeepReasoningIsBehindTheFirewall:
    @EACH_CALL
    @EACH_RESTRICTION
    async def test_a_statement_outside_the_grant_never_reaches_the_engine(self, call, restriction):
        recorder = _Recorder()

        with pytest.raises(AccessDeniedError):
            await DEEP_REASONING_CALLS[call](recorder, OUTSIDE[restriction], _grant(restriction))

        assert not any("customers" in sql for sql in recorder.executed())
        # The judgment was made under the caller's restriction, it was a denial, and nothing ran after it.
        assert recorder.events[-1][:3] == ("evaluated", True, True)

    @EACH_CALL
    async def test_the_same_statement_runs_for_a_caller_without_the_restriction(self, call):
        """The contrast: what stops it above is the grant."""
        recorder = _Recorder()

        await DEEP_REASONING_CALLS[call](recorder, OUTSIDE["tables"], _profile("namespace-owner"))

        assert any("customers" in sql for sql in recorder.executed())

    @EACH_CALL
    @EACH_RESTRICTION
    @pytest.mark.parametrize("sql", [LISTED, REPAIRED], ids=["as-written", "repaired"])
    async def test_what_runs_is_the_text_the_firewall_authorized_under_the_grant(self, call, restriction, sql):
        recorder = _Recorder()

        await DEEP_REASONING_CALLS[call](recorder, sql, _grant(restriction))

        recorder.assert_every_execution_was_authorized_under_the_restriction()
        if sql is REPAIRED:
            assert REPAIRED not in recorder.executed()

    @EACH_CALL
    @pytest.mark.parametrize("profile", [{}, {"userId": "u"}], ids=["no-profile", "no-role"])
    async def test_a_caller_without_a_role_is_refused(self, call, profile):
        """Fails closed: the tools hand the strategy the request's profile, and an empty one is nobody."""
        recorder = _Recorder()

        with pytest.raises(AccessDeniedError):
            await DEEP_REASONING_CALLS[call](recorder, LISTED, profile)

        assert recorder.executed() == []

    async def test_the_revision_is_judged_again(self):
        """Two statements were written, two were judged, two ran."""
        recorder = _Recorder()

        await _in_the_revision(recorder, LISTED, _grant("tables"))

        assert len(recorder.executed()) == 2
        assert len([event for event in recorder.events if event[0] == "evaluated"]) == 2


# ── 2. A trace that ran a query shows the judgment ──────────────────────────


def _judgments(steps: list) -> tuple[list[str], list[str]]:
    """The statuses of the authorization steps and of the firewall steps, in order."""
    return (
        [s.status for s in steps if s.step in AUTHORIZE_STEPS],
        [s.status for s in steps if s.step in FIREWALL_STEPS],
    )


def assert_the_trace_shows_what_ran(steps: list, recorder: _Recorder) -> None:
    """A statement ran: the trace holds an allowed authorization step and a passed firewall step."""
    assert recorder.executed(), "nothing ran: the test proves nothing"
    authorized, passed = _judgments(steps)
    assert ALLOWED & set(authorized), "a query ran and the trace has no authorization step that allowed it"
    assert PASSED & set(passed), "a query ran and the trace has no firewall step that passed it"


async def _tier1_steps(recorder, sql, profile):
    return (await _through_tier1(recorder, sql, profile)).result.trace


async def _nl_to_sql_steps(recorder, sql, profile, **options):
    context = _context(profile)
    context.options.update(options)
    await _nl_to_sql(sql, recorder.executor, recorder.firewall).resolve(QUESTION, NS, context)
    return context.trace.steps


async def _voting_steps(recorder, sql, profile):
    return await _nl_to_sql_steps(recorder, sql, profile, flatSqlVoteK=3)


async def _vkg_steps(recorder, sql, profile):
    context = _context(profile)
    await _ontop(_vkg_client(sql), recorder.executor, recorder.firewall).resolve(QUESTION, NS, context)
    return context.trace.steps


def _sql_agent(recorder: _Recorder, sql: str) -> AgenticStrategy:
    """The SQL agent (``options.strategy = "deep-reasoning"``) over the recorder's firewall and engine."""
    generator = MagicMock()
    generator.llm = MagicMock()
    generator.llm.embed = AsyncMock(return_value=[0.1] * 8)
    generator.generate_from_context = AsyncMock(return_value=(sql, 0.9))
    vector = MagicMock()
    vector.search = AsyncMock(
        return_value=[
            VectorHit(
                id="orders",
                text="Table: orders | Columns: id:int (pk), amount:int (n)",
                score=0.9,
                metadata={"entity_type": "class", "data_source_id": "ds-1"},
            )
        ]
    )
    return AgenticStrategy(
        sql_generator=generator,
        firewall=recorder.firewall,
        query_executor=recorder.executor,
        vector_client=vector,
        oss_ontology_index="idx",
        prefetch_schemas=0,
    )


async def _one_turn(tools) -> None:
    """The turns of an agent that finds the table, writes a statement and runs it."""
    await tools["search_tables"]("orders", 5)
    await tools["get_table_schema"]("orders")
    generated = json.loads(await tools["generate_sql"](["orders"]))
    await tools["execute_sql"](generated["handle"])


async def _sql_agent_steps(recorder, sql, profile):
    install_fake_strands(_one_turn)
    context = _context(profile)
    await _sql_agent(recorder, sql).resolve(QUESTION, NS, context)
    return context.trace.steps


def _deep_reasoning_steps(call: str):
    async def steps(recorder, sql, profile):
        return (await DEEP_REASONING_CALLS[call](recorder, sql, profile)).result.trace

    return steps


WAYS_TO_AN_ENGINE = {
    "tier1": _tier1_steps,
    "nl_to_sql": _nl_to_sql_steps,
    "nl_to_sql_voting": _voting_steps,
    "vkg": _vkg_steps,
    "sql_agent": _sql_agent_steps,
    **{f"deep_reasoning_{call}": _deep_reasoning_steps(call) for call in DEEP_REASONING_CALLS},
}
EACH_WAY = pytest.mark.parametrize("way", sorted(WAYS_TO_AN_ENGINE))


class TestATraceThatRanAQueryShowsTheJudgment:
    @EACH_WAY
    @pytest.mark.parametrize("grant", ["unrestricted", "tables", "columns"])
    async def test_the_firewall_step_is_there_and_passed(self, way, grant):
        recorder = _Recorder()
        profile = _profile("namespace-owner") if grant == "unrestricted" else _grant(grant)

        steps = await WAYS_TO_AN_ENGINE[way](recorder, LISTED, profile)

        assert_the_trace_shows_what_ran(steps, recorder)

    @EACH_CALL
    async def test_deep_reasoning_records_one_judgment_for_each_statement_it_ran(self, call):
        recorder = _Recorder()

        response = await DEEP_REASONING_CALLS[call](recorder, LISTED, _grant("tables"))

        authorized, passed = _judgments(response.result.trace)
        ran = len(recorder.executed())
        assert len(authorized) == ran and set(authorized) <= ALLOWED
        assert len(passed) == ran and set(passed) <= PASSED

    @EACH_CALL
    async def test_the_judgment_comes_before_the_step_of_the_tool_that_asked_for_it(self, call):
        """The order a reader follows: authorized, passed, executed, then the tool's own summary."""
        recorder = _Recorder()

        response = await DEEP_REASONING_CALLS[call](recorder, LISTED, _grant("tables"))

        names = [s.step for s in response.result.trace]
        family = "t2.vkg" if call == "loop_nl_to_sparql" else "t2.sql"
        tool_step = {
            "prefetch": "prefetch_sql",
            "revision": "sql_result_revise",
            "loop_nl_to_sql": NL_TO_SQL_TOOL,
            "loop_nl_to_sparql": NL_TO_SPARQL_TOOL,
        }[call]
        last_tool_step = len(names) - 1 - names[::-1].index(tool_step)
        last_execute = len(names) - 1 - names[::-1].index(f"{family}.execute")
        assert names.index(f"{family}.authorize") < names.index(f"{family}.firewall") < names.index(f"{family}.execute")
        assert last_execute < last_tool_step

    @EACH_CALL
    @EACH_RESTRICTION
    async def test_a_denial_is_in_the_trace_that_is_kept_and_not_in_the_steps_sent_while_it_ran(
        self, call, restriction
    ):
        """The stored trace says the firewall blocked the statement; the live stream never carried that step.

        A denied step's detail names what was refused. The entrypoint drops the
        steps not yet sent when a request ends in a denial, which only works for a
        step that has not been handed to the stream by then.
        """
        sent: list = []

        async def on_record(step) -> None:
            sent.append(step)

        trace = TraceCollector(on_record=on_record)
        recorder = _Recorder()

        with pytest.raises(AccessDeniedError):
            await DEEP_REASONING_CALLS[call](recorder, OUTSIDE[restriction], _grant(restriction), trace)
        trace.discard()
        for _ in range(5):
            await asyncio.sleep(0)

        authorized, passed = _judgments(trace.steps)
        assert authorized[-1] == "denied" and passed[-1] == "denied"
        assert all(s.status != "denied" for s in sent)
        assert "customers" not in json.dumps([s.model_dump(mode="json") for s in sent])

    @pytest.mark.parametrize("call", ["prefetch", "loop_nl_to_sql"])
    async def test_a_vote_that_refused_one_candidate_shows_the_refusal_without_what_was_refused(self, call):
        """One candidate reads a table outside the grant, the other answers: the request succeeds.

        The trace says a statement was denied and a statement passed. The denied
        step's detail (the firewall's reason, which names the table) is not handed
        to the request's trace, live or in the response.
        """
        sent: list = []

        async def on_record(step) -> None:
            sent.append(step)

        recorder = _Recorder()
        orchestrator = _deep_reasoning(recorder, LISTED, tool=None)
        # The second candidate of the vote, from the writer's second call.
        writer = orchestrator._structured_query_tier._strategies[0]._sql_generator
        writer.generate_from_context.return_value = (OUTSIDE["tables"], 0.9)
        if call == "loop_nl_to_sql":
            orchestrator._agentic_retriever._controller._planner = ScriptedPlanner(
                [[PlannerDecision(NL_TO_SQL_TOOL, {"query": QUESTION})]], default_sufficiency=True
            )
        options = {"flatSqlVoteK": 2, **({"prefetchMode": "off"} if call == "loop_nl_to_sql" else {})}
        trace = TraceCollector(on_record=on_record)

        response = await _ask(orchestrator, _grant("tables"), trace, **options)
        await trace.flush()

        assert recorder.executed() and not any("customers" in sql for sql in recorder.executed())
        authorized, passed = _judgments(response.result.trace)
        assert sorted(authorized) == ["allow", "denied"] and sorted(passed) == ["denied", "success"]
        for steps in (response.result.trace, sent):
            assert "customers" not in json.dumps([s.model_dump(mode="json") for s in steps])
            assert all(s.detail is None for s in steps if s.status == "denied")

    async def test_the_sql_agent_says_how_many_statements_it_was_allowed(self):
        """The agent may run several statements; one pair of steps carries the count."""

        async def two_turns(tools) -> None:
            await _one_turn(tools)
            await _one_turn(tools)

        install_fake_strands(two_turns)
        recorder = _Recorder()
        context = _context(_grant("tables"))

        await _sql_agent(recorder, LISTED).resolve(QUESTION, NS, context)

        assert len(recorder.executed()) == 2
        firewall = [s for s in context.trace.steps if s.step == "t2.sql.firewall"]
        assert [(s.status, s.detail) for s in firewall] == [("success", {"decision": "authorized", "statements": 2})]
        assert [s.status for s in context.trace.steps if s.step == "t2.sql.authorize"] == ["allow"]

    @EACH_RESTRICTION
    async def test_the_sql_agent_shows_a_denial_on_both_steps(self, restriction):
        install_fake_strands(_one_turn)
        recorder = _Recorder()
        context = _context(_grant(restriction))

        with pytest.raises(AccessDeniedError):
            await _sql_agent(recorder, OUTSIDE[restriction]).resolve(QUESTION, NS, context)

        assert recorder.executed() == []
        assert _judgments(context.trace.steps) == (["denied"], ["denied"])
