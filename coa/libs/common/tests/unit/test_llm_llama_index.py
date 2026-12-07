# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""OpenAICompatLlamaLLM: the LlamaIndex LLM graphrag-toolkit is handed on the OpenAI-compatible provider."""

from __future__ import annotations

import multiprocessing
import pickle

import pytest

pytest.importorskip("llama_index.core")

from coa_common.llm import (
    LLMEmptyResponseError,  # noqa: E402
    llama_index_llm,  # noqa: E402
)
from coa_common.llm.llama_index_llm import OpenAICompatLlamaLLM, make_llama_index_llm  # noqa: E402
from coa_llm_testing import FakeChat, FakeOpenAIServer, use_fake_provider  # noqa: E402
from llama_index.core.base.llms.types import ChatMessage, MessageRole  # noqa: E402
from llama_index.core.llms.llm import LLM  # noqa: E402
from llama_index.core.prompts import ChatPromptTemplate, PromptTemplate  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def server(monkeypatch):
    with FakeOpenAIServer() as fake:
        use_fake_provider(monkeypatch, fake)
        yield fake
    llama_index_llm.set_call_wrapper(None)


def test_is_a_llama_index_llm_instance(server):
    llm = make_llama_index_llm("gpt-oss-120b", max_tokens=16384, timeout=300)
    # GraphRAGConfig.to_llm returns an LLM instance unchanged; anything else it turns into BedrockConverse.
    assert isinstance(llm, LLM)
    assert llm.metadata.is_chat_model
    assert llm.metadata.model_name == "gpt-oss-120b"
    assert llm.metadata.num_output == 16384
    assert "gpt-oss-120b" in llm.to_json()  # LLMCache builds its error text and cache key from this


def test_predict_with_a_chat_template_keeps_roles(server):
    server.enqueue(FakeChat(content="entity: Order", usage=(40, 6, 0)))
    template = ChatPromptTemplate(
        message_templates=[
            ChatMessage(role=MessageRole.SYSTEM, content="Extract entities."),
            ChatMessage(role=MessageRole.USER, content="Text: {text}"),
        ]
    )
    llm = make_llama_index_llm("gpt-oss-120b", max_tokens=16384, timeout=300)
    assert llm.predict(template, text="An order was placed.") == "entity: Order"
    body = server.chat_requests()[0].body
    assert body["messages"] == [
        {"role": "system", "content": "Extract entities."},
        {"role": "user", "content": "Text: An order was placed."},
    ]
    assert body["model"] == "gpt-oss-120b"
    assert body["stream"] is True  # a 300 s extraction budget cannot be a non-streaming call
    assert body["max_tokens"] == 16384 + 4096


def test_predict_with_a_plain_template(server):
    server.enqueue(FakeChat(content="keyword1^keyword2"))
    llm = make_llama_index_llm("global.openai.gpt-6-sol")
    assert llm.predict(PromptTemplate("Keywords for: {q}"), q="revenue") == "keyword1^keyword2"
    assert server.chat_requests()[0].body["messages"] == [{"role": "user", "content": "Keywords for: revenue"}]


def test_chat_and_complete_expose_usage_in_raw(server):
    server.enqueue(FakeChat(content="a", usage=(9, 3, 1)), FakeChat(content="b", finish_reason="length"))
    llm = make_llama_index_llm("m")
    chat = llm.chat([ChatMessage(role=MessageRole.USER, content="hi")])
    assert chat.message.content == "a"
    assert chat.raw == {"usage": {"inputTokens": 9, "outputTokens": 3}, "stopReason": "stop"}
    completion = llm.complete("hi")
    assert completion.text == "b"
    assert completion.raw["stopReason"] == "max_tokens"


def test_stream_complete_yields_the_accumulated_answer(server):
    server.enqueue(FakeChat(content="streamed text", chunk_chars=2))
    items = list(make_llama_index_llm("m").stream_complete("p"))
    assert [i.text for i in items] == ["streamed text"]


def test_reasoning_is_not_part_of_the_answer_and_empty_is_an_error(server):
    server.enqueue(FakeChat(reasoning="thinking", content="answer"))
    llm = make_llama_index_llm("m")
    assert llm.complete("p").text == "answer"
    server.enqueue(FakeChat(content="", finish_reason="length"), FakeChat(content="", finish_reason="length"))
    with pytest.raises(LLMEmptyResponseError):
        llm.complete("p")


def test_call_wrapper_sees_every_call(server):
    seen: list[tuple[str, int]] = []

    def wrapper(model, call):
        result = call()
        seen.append((model, result.output_tokens))
        return result

    llama_index_llm.set_call_wrapper(wrapper)
    server.enqueue(FakeChat(content="x", usage=(5, 2, 0)))
    make_llama_index_llm("gpt-oss-120b").predict(PromptTemplate("{q}"), q="hello")
    assert seen == [("gpt-oss-120b", 2)]


def test_pickle_round_trip_in_this_process(server):
    llm = make_llama_index_llm("gpt-oss-120b", max_tokens=16384, timeout=300, temperature=0.0)
    clone = pickle.loads(pickle.dumps(llm))  # noqa: S301 - our own object, test only
    assert isinstance(clone, OpenAICompatLlamaLLM)
    assert (clone.model, clone.max_tokens, clone.timeout, clone.temperature) == ("gpt-oss-120b", 16384, 300, 0.0)
    server.enqueue(FakeChat(content="still works"))
    assert clone.complete("p").text == "still works"
    assert server.chat_requests()[0].body["temperature"] == 0.0


def _describe(payload: bytes) -> tuple[str, str, int]:
    llm = pickle.loads(payload)  # noqa: S301 - our own object, test only
    return type(llm).__name__, llm.model, llm.max_tokens


def test_pickle_survives_a_spawn_started_worker():
    # graphrag hands the extraction LLM to spawn-started workers: the class must be
    # importable by name in a fresh interpreter and the instance must carry no client.
    payload = pickle.dumps(OpenAICompatLlamaLLM(model="gpt-oss-120b", max_tokens=16384))
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        assert pool.apply(_describe, (payload,)) == ("OpenAICompatLlamaLLM", "gpt-oss-120b", 16384)
