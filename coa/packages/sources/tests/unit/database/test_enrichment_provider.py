# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Enrichment's chat client: its calls go to the model gateway."""

from __future__ import annotations

import importlib

import pytest
from coa_llm_testing import FakeChat, FakeOpenAIServer, use_fake_provider
from coa_sources.database.enrichment import cross_source_orchestrator, table_enricher

pytestmark = pytest.mark.unit

_CHAT_CLIENT = "coa_common.llm.chat.OpenAICompatChatClient"


def _name(cls: type) -> str:
    """Qualified name: other tests re-import coa_common, so class identity is not stable across the suite."""
    return f"{cls.__module__}.{cls.__qualname__}"


def _current(module: str, name: str) -> type:
    """The class of the coa_common now loaded.

    A class imported when this file was collected can belong to an earlier copy
    of coa_common, whose secret loader the fake provider does not replace.
    """
    return getattr(importlib.import_module(module), name)


def test_the_enrichment_modules_build_the_gateway_chat_client():
    assert _name(table_enricher.OpenAICompatChatClient) == _CHAT_CLIENT
    assert _name(cross_source_orchestrator.OpenAICompatChatClient) == _CHAT_CLIENT


def test_the_gateway_serves_enrichment_calls(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_CHAT_MODEL_ID="gpt-oss-120b")

        # Constructed exactly as table_enricher / cross_source_orchestrator do.
        client = _current("coa_common.llm.chat", "OpenAICompatChatClient")(read_timeout=180)
        server.enqueue(FakeChat(content='{"tables": [{"name": "orders", "description": "Customer orders"}]}'))
        result = client.invoke("system prompt", "table orders(id int)", max_tokens=16384)

    assert result.result["tables"][0]["description"] == "Customer orders"
    body = server.chat_requests()[0].body
    assert body["model"] == "gpt-oss-120b"
    assert body["stream"] is True  # 180 s budget: streamed, not limited by the gateway's read timeout


def test_truncation_reaches_the_enricher_as_the_error_it_already_handles(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_CHAT_MODEL_ID="gpt-oss-120b")
        server.enqueue(FakeChat(content='{"tables": [', finish_reason="length"))
        with pytest.raises(_current("coa_common.bedrock", "BedrockTruncationError")):
            _current("coa_common.llm.chat", "OpenAICompatChatClient")(read_timeout=180).invoke(
                "s", "u", max_tokens=16384
            )
