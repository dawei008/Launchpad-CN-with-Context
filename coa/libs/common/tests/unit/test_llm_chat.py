# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""OpenAICompatChatClient: the JSON-returning chat client, on the model gateway."""

from __future__ import annotations

import pytest
from coa_common.bedrock import (
    BedrockInvocationResult,
    BedrockTruncationError,
    InputTooLargeError,
)
from coa_common.llm import LLMConfigurationError, LLMEmptyResponseError, LLMProviderError, OpenAICompatClient
from coa_common.llm.chat import OpenAICompatChatClient
from coa_llm_testing import FAKE_API_KEY, FakeChat, FakeOpenAIServer

pytestmark = pytest.mark.unit


@pytest.fixture
def server():
    with FakeOpenAIServer() as fake:
        yield fake


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("BEDROCK_CHAT_MODEL_ID", raising=False)


def _client(server, **kwargs) -> OpenAICompatChatClient:
    http = OpenAICompatClient(server.settings(), api_key_provider=lambda: FAKE_API_KEY)
    http._sleep = lambda _s: None
    kwargs.setdefault("model_id", "gpt-oss-120b")
    return OpenAICompatChatClient(client=http, **kwargs)


def test_invoke_parses_json_and_reports_usage(server):
    server.enqueue(FakeChat(content='{"description": "orders table"}', usage=(120, 30, 10)))
    result = _client(server, read_timeout=180).invoke("You are a data steward.", "Describe table orders", 16384)
    assert isinstance(result, BedrockInvocationResult)
    assert result.result == {"description": "orders table"}
    assert (result.input_tokens, result.output_tokens) == (120, 30)
    assert result.latency_ms > 0
    body = server.chat_requests()[0].body
    assert body["model"] == "gpt-oss-120b"
    assert body["messages"] == [
        {"role": "system", "content": "You are a data steward."},
        {"role": "user", "content": "Describe table orders"},
    ]
    assert body["max_tokens"] == 16384 + 4096
    assert body["stream"] is True


def test_invoke_strips_a_code_fence(server):
    server.enqueue(FakeChat(content='```json\n[{"a": 1}]\n```'))
    assert _client(server).invoke("s", "u").result == [{"a": 1}]


def test_input_cap(server):
    with pytest.raises(InputTooLargeError):
        _client(server, max_input_chars=10).invoke("system", "a long user prompt")
    assert server.chat_requests() == []


def test_truncation_maps_to_the_bedrock_truncation_error(server):
    server.enqueue(FakeChat(content='{"partial": ', finish_reason="length", usage=(10, 4096, 0)))
    with pytest.raises(BedrockTruncationError) as excinfo:
        _client(server).invoke("s", "u", max_tokens=4096)
    assert excinfo.value.max_tokens == 4096
    assert excinfo.value.output_tokens == 4096
    assert excinfo.value.stop_reason == "max_tokens"


def test_budget_spent_on_reasoning_is_truncation_not_an_empty_success(server):
    server.enqueue(
        FakeChat(content="", reasoning="r" * 20, finish_reason="length", usage=(10, 64, 64)),
        FakeChat(content="", reasoning="r" * 20, finish_reason="length", usage=(10, 128, 128)),
    )
    with pytest.raises(BedrockTruncationError):
        _client(server).invoke("s", "u", max_tokens=64)


def test_empty_answer_without_length_is_a_value_error(server):
    server.enqueue(FakeChat(content=""), FakeChat(content=""))
    with pytest.raises(LLMEmptyResponseError):
        _client(server).invoke("s", "u")


def test_invalid_json_is_a_value_error(server):
    server.enqueue(FakeChat(content="not json"))
    with pytest.raises(ValueError, match="Invalid LLM response format"):
        _client(server).invoke("s", "u")


def test_content_filter_is_a_value_error(server):
    server.enqueue(FakeChat(content="", finish_reason="content_filter"))
    with pytest.raises(ValueError, match="content_filter"):
        _client(server).invoke("s", "u")


def test_provider_failure_propagates(server):
    server.enqueue(FakeChat(status=400, error_message="bad request"))
    with pytest.raises(LLMProviderError):
        _client(server).invoke("s", "u")


def test_the_request_carries_the_two_prompts_and_nothing_else(server):
    server.enqueue(FakeChat(content="{}"))
    _client(server).invoke("system text", "user text")
    messages = server.chat_requests()[0].body["messages"]
    assert messages == [{"role": "system", "content": "system text"}, {"role": "user", "content": "user text"}]


def test_model_defaults_to_the_chat_model_variable(server, monkeypatch):
    monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "global.openai.gpt-6-sol")
    client = _client(server, model_id=None)
    server.enqueue(FakeChat(content="{}"))
    client.invoke("s", "u")
    assert server.chat_requests()[0].body["model"] == "global.openai.gpt-6-sol"


def test_missing_model_is_a_configuration_error(server):
    with pytest.raises(LLMConfigurationError, match="BEDROCK_CHAT_MODEL_ID"):
        _client(server, model_id=None)


def test_construction_creates_no_boto3_client(server, monkeypatch):
    import boto3

    def _boom(*args, **kwargs):
        raise AssertionError("no AWS client may be created on the OpenAI-compatible path")

    monkeypatch.setattr(boto3, "client", _boom)
    server.enqueue(FakeChat(content="{}"))
    _client(server).invoke("s", "u")
