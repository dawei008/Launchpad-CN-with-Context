# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Serve's query-embedding dimension comes from configuration (default 1024)."""

from __future__ import annotations

import pytest
from coa_llm_testing import FakeOpenAIServer, use_fake_provider
from coa_serve.clients.openai_compat import OpenAICompatLLMClient

pytestmark = pytest.mark.unit


@pytest.fixture
def provider(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_MODEL_ID="m", BEDROCK_EMBED_MODEL_ID="e")
        yield server


def test_default_dimension_is_unchanged(monkeypatch, provider):
    monkeypatch.delenv("BEDROCK_EMBED_DIMENSIONS", raising=False)
    assert OpenAICompatLLMClient()._embedder.dimensions == 1024


def test_dimension_follows_the_variable(monkeypatch, provider):
    monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
    assert OpenAICompatLLMClient()._embedder.dimensions == 512
