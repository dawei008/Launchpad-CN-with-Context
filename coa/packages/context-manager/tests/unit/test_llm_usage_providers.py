# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for usage recording at the lexical retriever's worker boundary and the Strands agent.

The serve LLM client's own recording is tested in ``test_openai_compat_client.py``,
GraphRAG's response LLM in ``test_lexical_openai_llm.py``.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from coa_common.llm import llama_index_llm
from coa_llm_testing import FAKE_API_KEY, FakeChat, FakeOpenAIServer, use_fake_provider
from coa_serve.llm_usage import (
    LlmUsageTracker,
    start_tracked_task,
)

from . import strands_fake
from .strands_fake import install_fake_strands, uninstall_fake_strands
from .test_sql_agent import _build, _generate_and_execute, _run

pytestmark = pytest.mark.unit

SONNET = "global.anthropic.claude-sonnet-5"


@pytest.fixture
def graphrag_llm(monkeypatch):
    """GraphRAG's response LLM with its usage accounting, on a fake model endpoint, for one test."""
    from coa_serve.lexical.openai_llm import build_response_llm

    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        server.enqueue(FakeChat(content="k", usage=(640, 12, 0)))
        yield SimpleNamespace(llm=build_response_llm(SONNET), server=server)
    llama_index_llm.set_call_wrapper(None)


def _keyword_call(llm) -> str:
    """GraphRAG's keyword-provider call path: LLMCache.predict -> LLM.predict -> chat."""
    from graphrag_toolkit.lexical_graph.utils import LLMCache
    from llama_index.core.prompts import PromptTemplate

    return LLMCache(llm=llm, enable_cache=False).predict(PromptTemplate("keywords for: {q}"), q="ntsb")


class TestLexicalRetrieverBinding:
    async def test_retriever_hands_the_request_tracker_to_its_worker(self, graphrag_llm) -> None:
        from coa_serve.lexical.baseline_retriever import BaselineLexicalRetriever

        retriever = BaselineLexicalRetriever("neptune-db://x", "aoss://y")
        seen: list = []

        def fake_retrieve(query: str):
            from coa_serve.llm_usage import current_tracker

            seen.append(current_tracker())
            return []

        engine = MagicMock()
        engine.retrieve.side_effect = fake_retrieve
        retriever._engines[(None, "x")] = engine
        retriever._get_engine = lambda namespace, strategy: engine
        tracker = LlmUsageTracker()

        await start_tracked_task(retriever.retrieve("q", "ns"), tracker)

        assert seen == [tracker]
        assert tracker.snapshot().complete is True

    async def test_timed_out_retrieval_still_running_at_snapshot_is_incomplete(self, graphrag_llm) -> None:
        # The retriever gives up at its timeout but the worker keeps going; its keyword
        # LLM call has not even started when the response is assembled.
        from coa_serve.lexical.baseline_retriever import BaselineLexicalRetriever

        retriever = BaselineLexicalRetriever("neptune-db://x", "aoss://y", timeout_s=0.05)
        reach_llm, worker_done = threading.Event(), threading.Event()

        def slow_retrieve(query: str):
            reach_llm.wait(5)  # e.g. still in a Neptune query
            _keyword_call(graphrag_llm.llm)  # the LLM call happens after the snapshot
            worker_done.set()
            return []

        engine = MagicMock()
        engine.retrieve.side_effect = slow_retrieve
        retriever._get_engine = lambda namespace, strategy: engine
        tracker = LlmUsageTracker()

        result = await start_tracked_task(retriever.retrieve("q", "ns"), tracker)
        snapshot = tracker.snapshot()  # the response is assembled now
        reach_llm.set()
        await asyncio.to_thread(worker_done.wait, 5)

        assert result.chunks == ()  # the retriever degraded on timeout
        assert snapshot.complete is False
        assert tracker.snapshot() == snapshot  # the late LLM call cannot change it

    async def test_retrieval_queued_behind_a_busy_executor_is_incomplete(self, graphrag_llm) -> None:
        # The worker never started before the snapshot: nothing inside it could register.

        from coa_serve.lexical.baseline_retriever import BaselineLexicalRetriever

        retriever = BaselineLexicalRetriever("neptune-db://x", "aoss://y", timeout_s=0.05)
        retriever._executor = ThreadPoolExecutor(max_workers=1)
        release = threading.Event()
        retriever._executor.submit(release.wait, 5)  # another request holds the only worker
        engine = MagicMock()
        engine.retrieve.return_value = []
        retriever._get_engine = lambda namespace, strategy: engine
        tracker = LlmUsageTracker()

        await start_tracked_task(retriever.retrieve("q", "ns"), tracker)
        snapshot = tracker.snapshot()
        release.set()
        retriever._executor.shutdown(wait=True)

        assert snapshot.complete is False


# ── Strands ───────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_strands():
    yield
    uninstall_fake_strands()


def _driver_with_usage(usage: dict | None, *, raise_exc: BaseException | None = None):
    async def driver(tools):
        await _generate_and_execute(tools)
        if usage is not None:
            strands_fake.last_agent.event_loop_metrics = SimpleNamespace(accumulated_usage=usage)
        if raise_exc is not None:
            raise raise_exc

    return driver


_STRANDS_USAGE = {"inputTokens": 5000, "outputTokens": 400}


class TestStrandsUsage:
    async def test_strands_turns_are_recorded_after_a_normal_return(self, fake_strands) -> None:
        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage({"inputTokens": 5000, "outputTokens": 400, "totalTokens": 5400}))
        tracker = LlmUsageTracker()

        await start_tracked_task(_run(agent), tracker)

        snapshot = tracker.snapshot()
        assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.complete) == (5000, 400, True)

    async def test_strands_error_keeps_turns_but_is_incomplete(self, fake_strands) -> None:
        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage(_STRANDS_USAGE, raise_exc=RuntimeError("x")))
        tracker = LlmUsageTracker()

        await start_tracked_task(_run(agent), tracker)

        snapshot = tracker.snapshot()
        assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.complete) == (5000, 400, False)

    async def test_strands_cancellation_is_incomplete(self, fake_strands) -> None:
        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage(_STRANDS_USAGE, raise_exc=asyncio.CancelledError()))
        tracker = LlmUsageTracker()

        with pytest.raises(asyncio.CancelledError):
            await start_tracked_task(_run(agent), tracker)

        snapshot = tracker.snapshot()
        assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.complete) == (5000, 400, False)

    async def test_strands_access_denial_is_incomplete_and_still_raises(self, fake_strands) -> None:
        from coa_serve.exceptions import AccessDeniedError

        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage(_STRANDS_USAGE, raise_exc=AccessDeniedError("no")))
        tracker = LlmUsageTracker()

        with pytest.raises(AccessDeniedError):
            await start_tracked_task(_run(agent), tracker)

        snapshot = tracker.snapshot()
        assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.complete) == (5000, 400, False)

    async def test_strands_without_exposed_usage_is_incomplete(self, fake_strands) -> None:
        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage(None))
        tracker = LlmUsageTracker()

        await start_tracked_task(_run(agent), tracker)

        assert tracker.snapshot().complete is False

    async def test_strands_untracked_run_is_unchanged(self, fake_strands) -> None:
        agent, _ = _build(model_id=SONNET)
        install_fake_strands(_driver_with_usage({"inputTokens": 1, "outputTokens": 1}))

        outcome = await _run(agent)

        assert outcome.executed_sql

    def test_strands_model_id_reads_the_model_the_agent_runs(self, fake_strands) -> None:
        # The usage is recorded under the model the agent's own model object names, not a guess.
        from coa_common.llm.strands_model import build_strands_openai_model
        from coa_serve.agents.sql_agent import _strands_model_id

        uninstall_fake_strands()
        pytest.importorskip("strands.models")
        with FakeOpenAIServer() as server:
            model = build_strands_openai_model("gpt-oss-120b", settings=server.settings(), api_key=FAKE_API_KEY)
        agent = SimpleNamespace(model=model)

        assert _strands_model_id(agent, "fallback") == "gpt-oss-120b"
        assert _strands_model_id(SimpleNamespace(model=None), "fallback") == "fallback"
