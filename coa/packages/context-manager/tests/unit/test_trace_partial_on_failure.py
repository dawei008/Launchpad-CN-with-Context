# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What is left of a query's trace when the query fails or runs out of time.

Three facts the trace-history writer depends on
(``docs/cn/interfaces/query-trace-history.md``):

1. ``Orchestrator.resolve`` takes a caller-owned ``TraceCollector``. When the caller
   passes one, every step recorded before an exception or a cancellation is still in
   it afterwards.
2. The non-streaming path of ``main`` owns the collector (``_resolve_blocking``) and
   passes it, so the steps are at hand once ``resolve`` raises or is cancelled. The
   body of the 504 carries none of them.
3. The Deep Reasoning time budget is not a failure: the loop stops, the answer is
   flagged partial and the whole trace comes back in the response.

Two limits of a partial trace are pinned as well: the step that was running when the
query stopped is absent (a step is recorded when it ends), and steps a parallel Tier 2
strategy recorded on its private collector are dropped.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.tier2.strategy import StrategyOption, StructuredQueryTier
from coa_serve.tier3.agentic import AgenticBudgetConfig
from coa_serve.tier3.agentic.models import StopReason, SubQuestion
from coa_serve.tier3.synthesizer import SynthesisResult
from coa_serve.trace import TraceCollector

from .test_main import _bypass_namespace_admission as _bypass_namespace_admission  # noqa: F401  (autouse fixture)
from .test_main import _invoke_collect
from .test_main import config as config  # noqa: F401  (fixture)
from .test_orchestrator import _make_orchestrator
from .test_tier3_agentic_retriever import (
    FakeClockSource,
    FakeController,
    FakeDecomposer,
    FakeSynthesizer,
    make_chunk,
    make_retriever,
)

_STEPS_BEFORE_FAILURE = 3


def _strategy(name: StrategyOption, resolve) -> MagicMock:
    strategy = MagicMock()
    strategy.name = name
    strategy.supported_backends = frozenset({StructuredBackend.SQL})
    strategy.resolve = resolve
    return strategy


def _orchestrator_whose_tier2(resolve, *, names=(StrategyOption.ONTOP,)):
    """An orchestrator whose Tier 2 strategies run ``resolve`` (Tier 1 misses first)."""
    orch = _make_orchestrator()
    orch._structured_query_tier = StructuredQueryTier(strategies=[_strategy(name, resolve) for name in names])
    return orch


def _records_then(effect):
    """A strategy that records ``_STEPS_BEFORE_FAILURE`` steps on the request's collector, then runs ``effect``."""

    async def resolve(query, namespace, context):
        resolve.calls += 1
        for index in range(_STEPS_BEFORE_FAILURE):
            context.trace.record(f"t2.probe.step{index}", "success", 10 + index, detail={"n": index})
        return await effect()

    resolve.calls = 0
    return resolve


async def _raise_denied():
    raise AccessDeniedError("restricted table")


async def _never_returns():
    await asyncio.sleep(3600)


def _probe_steps(trace: TraceCollector) -> list[str]:
    return [s.step for s in trace.steps if s.step.startswith("t2.probe.")]


@pytest.mark.unit
class TestOrchestratorRaisesAfterSteps:
    async def test_caller_owned_collector_keeps_every_step_recorded_before_the_exception(self):
        orch = _orchestrator_whose_tier2(_records_then(_raise_denied))
        trace = TraceCollector()

        with pytest.raises(AccessDeniedError):
            await orch.resolve(InvokeRequest(query="Show all claims", namespace="demo"), trace=trace)

        assert _probe_steps(trace) == [f"t2.probe.step{i}" for i in range(_STEPS_BEFORE_FAILURE)]
        # The step the orchestrator itself recorded before Tier 2 is there too, in order.
        assert [s.step for s in trace.steps][:2] == ["t1.metric_match", "t2.probe.step0"]
        # And they serialize: the stored trace is these entries, each with ``atMs``
        # (``steps_with_offsets``).
        stored = trace.steps_serializable
        assert [s["detail"] for s in stored if s["step"].startswith("t2.probe.")] == [{"n": 0}, {"n": 1}, {"n": 2}]
        assert trace.total_ms >= 0

    async def test_without_a_caller_owned_collector_the_exception_carries_no_steps(self):
        orch = _orchestrator_whose_tier2(_records_then(_raise_denied))

        with pytest.raises(AccessDeniedError) as raised:
            await orch.resolve(InvokeRequest(query="Show all claims", namespace="demo"))

        # The collector was local to resolve() and is gone.
        assert not hasattr(raised.value, "trace")
        assert "trace" not in raised.value.to_dict("req-1")


@pytest.mark.unit
class TestTransportTimeout:
    async def test_cancelled_resolve_leaves_finished_steps_in_the_callers_collector(self):
        orch = _orchestrator_whose_tier2(_records_then(_never_returns))
        trace = TraceCollector()

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                orch.resolve(InvokeRequest(query="Show all claims", namespace="demo"), trace=trace), timeout=0.05
            )

        assert _probe_steps(trace) == [f"t2.probe.step{i}" for i in range(_STEPS_BEFORE_FAILURE)]
        # Limit: the step that was running at the timeout is not in the trace. A step is
        # recorded when it ends, so the last entry is the last step that FINISHED.
        assert trace.steps[-1].step == f"t2.probe.step{_STEPS_BEFORE_FAILURE - 1}"
        assert all(s.status != "timeout" for s in trace.steps)

    async def test_parallel_tier2_steps_are_lost_on_timeout(self):
        """Limit: a parallel strategy records on a private collector that is merged only for the winner."""
        resolve = _records_then(_never_returns)
        orch = _orchestrator_whose_tier2(resolve, names=(StrategyOption.ONTOP, StrategyOption.NL_TO_SQL))
        trace = TraceCollector()
        request = InvokeRequest(query="Show all claims", namespace="demo", options={"strategy": "best"})

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(orch.resolve(request, trace=trace), timeout=0.05)

        assert resolve.calls == 2  # both strategies ran and recorded their steps
        assert _probe_steps(trace) == []
        assert [s.step for s in trace.steps] == ["t1.metric_match"]

    @pytest.fixture
    def main_state(self):
        """Module-level state of ``coa_serve.main``, cleared before and after the test."""
        import coa_serve.main as main_mod

        saved = (main_mod._config, main_mod._orchestrator, main_mod._sources_registry)
        main_mod._config = main_mod._orchestrator = main_mod._sources_registry = None
        yield main_mod
        main_mod._config, main_mod._orchestrator, main_mod._sources_registry = saved

    @patch("coa_serve.main.load_config")
    async def test_blocking_path_owns_the_collector_and_the_504_is_unchanged(
        self,
        _load_config,
        config,
        main_state,
        monkeypatch,  # noqa: F811
    ):
        """The non-streaming path (MCP, service MCP, REST).

        ``_resolve_blocking`` creates the collector and hands it to the orchestrator,
        so the finished steps are at hand when the query fails. The caller receives
        a 504 without steps.
        """
        main_mod = main_state
        main_mod._config = config
        monkeypatch.setattr(main_mod, "RESOLVE_TIMEOUT_S", 0.05)
        seen: dict[str, object] = {}

        async def resolve(request, **kwargs):
            seen.update(kwargs)
            kwargs["trace"].record("t1.metric_match", "miss", 3)
            await asyncio.sleep(3600)

        orchestrator = MagicMock()
        orchestrator.resolve = resolve
        main_mod._orchestrator = orchestrator

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result["statusCode"] == 504
        assert "deadline" in seen  # resolve() was reached
        collector = seen["trace"]
        assert isinstance(collector, TraceCollector)
        # The step finished before the timeout is still in the entrypoint's collector.
        assert [s.step for s in collector.steps] == ["t1.metric_match"]
        # The 504 body has no steps in it.
        assert set(result) == {"error", "message", "requestId", "statusCode", "metadata"}
        assert result["metadata"] == {"totalMs": result["metadata"]["totalMs"]}


def _deep_orchestrator(*, on_loop, stops, clock_source, sub_questions=("q1", "q2", "q3")):
    """An orchestrator whose Deep Reasoning retriever is the real one, driven by scripted fakes."""
    orch = _make_orchestrator()
    orch._agentic_retriever = make_retriever(
        decomposer=FakeDecomposer([SubQuestion(text=text) for text in sub_questions]),
        controller=FakeController(on_loop=on_loop, stops=stops),
        synthesizer=FakeSynthesizer(result=SynthesisResult(answer="partial answer", confidence=0.5, duration_ms=4)),
        clock_source=clock_source,
        budget=AgenticBudgetConfig(time_budget_s=30),
    )
    return orch


_DEEP = {"mode": "deep-reasoning"}


@pytest.mark.unit
class TestDeepReasoningTimeBudget:
    @pytest.fixture(autouse=True)
    def _no_recommended_options(self, monkeypatch):
        """The recommended options switch on tools that need a real registry; the fakes have none."""
        monkeypatch.setenv("DEEP_REASONING_DEFAULT_OPTIONS", "off")

    async def test_time_budget_expiry_is_not_a_failure_and_the_trace_is_returned_whole(self):
        clock_source = FakeClockSource()

        def spend_the_budget(ctx, clock, queue):
            ctx.chunks.append(make_chunk("c1"))
            clock_source.advance(99)  # past the 30 s budget, during the first sub-question

        orch = _deep_orchestrator(
            on_loop=spend_the_budget, stops=[StopReason.sufficiency_satisfied], clock_source=clock_source
        )
        trace = TraceCollector()

        response = await orch.resolve(InvokeRequest(query="q", namespace="demo", options=_DEEP), trace=trace)

        stop = [s for s in trace.steps if s.step == "agentic_retrieval_stop"]
        assert len(stop) == 1
        assert str(StopReason.time_budget_expired) in str(stop[0].detail)
        assert response.result.partial is True
        # No caller-owned collector is needed for this case: the response carries the same steps.
        assert [s.step for s in response.result.trace] == [s.step for s in trace.steps]
        assert "agentic_session_start" in [s.step for s in trace.steps]

    async def test_transport_timeout_during_the_loop_leaves_the_steps_so_far(self):
        """At the 120 s transport ceiling the steps so far are in the caller's collector, in Deep Reasoning too."""
        orch = _deep_orchestrator(on_loop=None, stops=[], clock_source=FakeClockSource())

        async def stuck_loop(sub_question, ctx, registry, clock, queue, trace, **_):
            trace.record("subquestion_start", "success", clock.elapsed_ms(), detail=sub_question.text[:80])
            await asyncio.sleep(3600)

        orch._agentic_retriever._controller.run_one_loop = stuck_loop
        trace = TraceCollector()

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                orch.resolve(InvokeRequest(query="q", namespace="demo", options=_DEEP), trace=trace), timeout=0.05
            )

        names = [s.step for s in trace.steps]
        assert "agentic_session_start" in names
        assert names[-1] == "subquestion_start"
        assert "agentic_retrieval_stop" not in names  # the stop step is recorded at the end, which never came


@pytest.mark.unit
class TestDeniedStepsStayInTheCollector:
    def test_discard_cancels_delivery_but_keeps_the_steps(self):
        """``discard()`` (used on a denial in the streaming path) only cancels pending emits.

        The steps, including the firewall step that names restricted tables, are still in
        the collector. A writer that stores a denied query's steps stores them too, so the
        read side has to withhold them.
        """
        delivered = AsyncMock()
        trace = TraceCollector(on_record=delivered)
        trace.record("t1.firewall", "denied", 1, detail={"reason": "table payroll is restricted"})

        trace.discard()

        assert [s.step for s in trace.steps] == ["t1.firewall"]
        assert trace.steps[0].detail == {"reason": "table payroll is restricted"}
