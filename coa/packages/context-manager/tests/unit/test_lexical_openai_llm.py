# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""GraphRAG's response LLM and its usage accounting on the OpenAI-compatible provider."""

from __future__ import annotations

import pytest
from coa_common.llm import LLMProviderError, llama_index_llm
from coa_llm_testing import FakeChat, FakeOpenAIServer, use_fake_provider
from coa_serve.lexical.openai_llm import build_response_llm
from coa_serve.llm_usage import LlmUsageTracker, graphrag_retrieval
from llama_index.core.llms.llm import LLM
from llama_index.core.prompts import PromptTemplate

pytestmark = pytest.mark.unit

_MODEL = "global.openai.gpt-6-sol"
_PROMPT = PromptTemplate("Extract keywords from: {question}")


@pytest.fixture
def server(monkeypatch):
    with FakeOpenAIServer() as fake:
        use_fake_provider(monkeypatch, fake)
        yield fake
    llama_index_llm.set_call_wrapper(None)


def test_response_llm_is_a_llama_index_llm_for_the_model(server):
    llm = build_response_llm(_MODEL)
    assert isinstance(llm, LLM)
    assert llm.model == _MODEL
    server.enqueue(FakeChat(content="orders^revenue"))
    # LLMCache.predict -> LLM.predict is how the keyword provider calls it.
    assert llm.predict(_PROMPT, question="revenue by order") == "orders^revenue"
    assert server.chat_requests()[0].body["model"] == _MODEL


def test_tracked_retrieval_records_the_tokens(server):
    llm = build_response_llm(_MODEL)
    server.enqueue(FakeChat(content="k", usage=(70, 8, 3)))
    tracker = LlmUsageTracker()
    with graphrag_retrieval(tracker):
        llm.predict(_PROMPT, question="q")
    snapshot = tracker.snapshot()
    assert snapshot.complete
    assert (snapshot.input_tokens, snapshot.output_tokens) == (70, 8)
    assert snapshot.per_model[0].model_id == _MODEL


def test_provider_failure_marks_the_request_incomplete(server):
    llm = build_response_llm(_MODEL)
    server.enqueue(FakeChat(status=400, error_message="bad"))
    tracker = LlmUsageTracker()
    with graphrag_retrieval(tracker), pytest.raises(LLMProviderError):
        llm.predict(_PROMPT, question="q")
    assert tracker.snapshot().complete is False


def test_missing_usage_marks_the_request_incomplete(server):
    llm = build_response_llm(_MODEL)
    server.enqueue(FakeChat(content="k", usage=None))
    tracker = LlmUsageTracker()
    with graphrag_retrieval(tracker):
        llm.predict(_PROMPT, question="q")
    assert tracker.snapshot().complete is False


def test_unattributed_call_marks_requests_in_flight_incomplete(server):
    import threading

    llm = build_response_llm(_MODEL)
    server.enqueue(FakeChat(content="k"))
    tracker = LlmUsageTracker()
    with graphrag_retrieval(tracker):
        # A toolkit thread pool: no tracker is bound there.
        worker = threading.Thread(target=lambda: llm.predict(_PROMPT, question="q"))
        worker.start()
        worker.join()
    assert tracker.snapshot().complete is False


def test_deliberately_untracked_retrieval_is_not_reported(server):
    llm = build_response_llm(_MODEL)
    server.enqueue(FakeChat(content="k"))
    with graphrag_retrieval(None):
        assert llm.predict(_PROMPT, question="q") == "k"
