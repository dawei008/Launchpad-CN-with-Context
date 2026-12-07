# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""OpenAICompatLLMClient: LLMClient conformance against the local fake server."""

from __future__ import annotations

import contextlib

import boto3
import pytest
from coa_common.llm import LLMConfigurationError, LLMEmptyResponseError, LLMProviderError
from coa_llm_testing import FakeChat, FakeEmbeddings, FakeOpenAIServer, fake_vector, use_fake_provider
from coa_serve.clients.base import ContentFilteredError, ConverseResult, LLMClient
from coa_serve.clients.openai_compat import OpenAICompatLLMClient
from coa_serve.llm_usage import LlmUsageTracker, bind_tracker

pytestmark = pytest.mark.unit

_MODEL = "global.openai.gpt-6-sol"
_EMBED = "amazon.titan-embed-text-v2:0"


@pytest.fixture
def server(monkeypatch):
    with FakeOpenAIServer() as fake:
        use_fake_provider(monkeypatch, fake, BEDROCK_MODEL_ID=_MODEL, BEDROCK_EMBED_MODEL_ID=_EMBED)
        monkeypatch.delenv("BEDROCK_EMBED_DIMENSIONS", raising=False)

        def _no_bedrock(service, *args, **kwargs):
            raise AssertionError(f"boto3.client({service!r}) must not be called on the OpenAI-compatible path")

        monkeypatch.setattr(boto3, "client", _no_bedrock)
        yield fake


def test_satisfies_the_protocol_and_the_attributes_serve_reads(server):
    client = OpenAICompatLLMClient()
    assert isinstance(client, LLMClient)
    assert client.model_id == _MODEL  # orchestrator
    assert client._embed_model_id == _EMBED  # main.py
    client.prime()  # main.py calls it on whatever client it built


def test_model_must_be_configured(server, monkeypatch):
    monkeypatch.delenv("BEDROCK_MODEL_ID")
    with pytest.raises(LLMConfigurationError, match="BEDROCK_MODEL_ID"):
        OpenAICompatLLMClient()


async def test_converse_request_and_result(server):
    server.enqueue(FakeChat(content="SELECT 1", usage=(100, 20, 5)))
    result = await OpenAICompatLLMClient().converse(
        "Schema: orders(id)", system="You write SQL.", guard_content="how many orders?", temperature=0.0
    )
    assert result == ConverseResult(text="SELECT 1", stop_reason="end_turn")
    assert not result.truncated
    body = server.chat_requests()[0].body
    assert body["model"] == _MODEL
    assert body["messages"] == [
        {"role": "system", "content": "You write SQL."},
        {"role": "user", "content": "Schema: orders(id)\n\nhow many orders?"},
    ]
    assert body["temperature"] == 0.0
    assert body["stream"] is True
    assert "reasoning_effort" not in body


async def test_guard_content_alone_reaches_the_model(server):
    await OpenAICompatLLMClient().converse("", guard_content="the user's question")
    assert server.chat_requests()[0].body["messages"] == [{"role": "user", "content": "the user's question"}]


async def test_model_override_and_effort(server):
    await OpenAICompatLLMClient().converse("p", model_id="gpt-oss-120b", effort="low")
    body = server.chat_requests()[0].body
    assert body["model"] == "gpt-oss-120b"
    assert body["reasoning_effort"] == "low"


async def test_effort_rejected_by_the_model_degrades_to_none(server):
    server.enqueue(FakeChat(status=400, error_message="reasoning_effort is not supported"), FakeChat(content="ok"))
    result = await OpenAICompatLLMClient().converse("p", effort="high")
    assert result.text == "ok"
    assert "reasoning_effort" not in server.chat_requests()[1].body


async def test_truncation_is_reported_as_max_tokens(server):
    server.enqueue(FakeChat(content="SELECT a, b FROM", finish_reason="length"))
    result = await OpenAICompatLLMClient().converse("p", max_tokens=64)
    assert result.truncated
    assert result.stop_reason == "max_tokens"
    assert result.text == "SELECT a, b FROM"


async def test_reasoning_never_reaches_the_answer(server):
    server.enqueue(FakeChat(reasoning="first I will consider...", content="42"))
    assert (await OpenAICompatLLMClient().converse("p")).text == "42"


async def test_empty_answer_is_an_error(server):
    server.enqueue(FakeChat(content="", finish_reason="length"), FakeChat(content="", finish_reason="length"))
    with pytest.raises(LLMEmptyResponseError):
        await OpenAICompatLLMClient().converse("p")


async def test_model_side_filtering_is_typed(server):
    server.enqueue(FakeChat(content="", finish_reason="content_filter"))
    with pytest.raises(ContentFilteredError) as excinfo:
        await OpenAICompatLLMClient().converse("p")
    assert excinfo.value.stop_reason == "content_filtered"


async def test_converse_stream_yields_text_fragments(server):
    server.enqueue(FakeChat(reasoning="hidden", content="streamed synthesis", chunk_chars=5))
    chunks = [c async for c in OpenAICompatLLMClient().converse_stream("p", system="s")]
    assert len(chunks) > 1
    assert all(type(c) is str for c in chunks)
    assert "".join(chunks) == "streamed synthesis"


async def test_converse_stream_error_reaches_the_consumer(server):
    server.enqueue(FakeChat(status=400, error_message="bad"))
    with pytest.raises(LLMProviderError):
        async for _ in OpenAICompatLLMClient().converse_stream("p"):
            pass


async def test_usage_accounting_converse(server):
    server.enqueue(FakeChat(content="a", usage=(30, 9, 2)))
    tracker = LlmUsageTracker()
    with bind_tracker(tracker):
        await OpenAICompatLLMClient().converse("p")
    snapshot = tracker.snapshot()
    assert snapshot.complete
    assert (snapshot.input_tokens, snapshot.output_tokens) == (30, 9)
    assert snapshot.per_model[0].model_id == _MODEL


async def test_usage_accounting_stream(server):
    server.enqueue(FakeChat(content="abc def", usage=(12, 4, 0)))
    tracker = LlmUsageTracker()
    with bind_tracker(tracker):
        async for _ in OpenAICompatLLMClient().converse_stream("p"):
            pass
    snapshot = tracker.snapshot()
    assert snapshot.complete
    assert (snapshot.input_tokens, snapshot.output_tokens) == (12, 4)


@pytest.mark.parametrize("reply", [FakeChat(content="a", usage=None), FakeChat(status=400)])
async def test_usage_is_incomplete_without_a_usage_block_or_on_failure(server, reply):
    server.enqueue(reply)
    tracker = LlmUsageTracker()
    with bind_tracker(tracker), contextlib.suppress(LLMProviderError):
        await OpenAICompatLLMClient().converse("p")
    assert tracker.snapshot().complete is False


async def test_embed_uses_the_configured_dimension(server, monkeypatch):
    assert await OpenAICompatLLMClient().embed("revenue by region") == fake_vector("revenue by region", 1024)
    assert server.embedding_requests()[0].body == {
        "model": _EMBED,
        "input": ["revenue by region"],
        "dimensions": 1024,
        "encoding_format": "float",
    }
    monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "256")
    assert len(await OpenAICompatLLMClient().embed("x")) == 256


async def test_health_check(server):
    client = OpenAICompatLLMClient()
    assert await client.health_check() == {"status": "ok", "model": _MODEL}
    server.enqueue_embeddings(FakeEmbeddings(status=400), FakeEmbeddings(status=400), FakeEmbeddings(status=400))
    assert (await client.health_check())["status"] == "error"


async def test_abandoning_the_stream_stops_the_worker_from_consuming_it(server):
    import asyncio

    # 100 chunks, 50 ms apart: 5 s if read to the end.
    server.enqueue(FakeChat(content="x" * 100, chunk_chars=1, chunk_delay_s=0.05))
    tracker = LlmUsageTracker()
    with bind_tracker(tracker):
        stream = OpenAICompatLLMClient().converse_stream("p")
        assert await stream.__anext__() == "x"
        await stream.aclose()  # the consumer went away after the first fragment
    for _ in range(40):  # the worker notices on its next read and hangs up
        if server.aborted:
            break
        await asyncio.sleep(0.05)
    assert server.aborted == 1, "the worker kept reading a stream nobody consumes"
    assert tracker.snapshot().complete is False  # an abandoned call is never reported as fully accounted
