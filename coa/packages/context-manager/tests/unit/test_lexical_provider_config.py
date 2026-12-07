# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""ensure_graphrag_configured: embedding dimension from configuration, response LLM on the model gateway."""

from __future__ import annotations

import pytest
from coa_common.llm import llama_index_llm
from coa_common.llm.embeddings import OpenAICompatEmbedder
from coa_common.llm.llama_index_llm import OpenAICompatLlamaLLM
from coa_llm_testing import FakeChat, FakeOpenAIServer, fake_vector, use_fake_provider
from coa_serve.lexical import baseline_retriever

pytestmark = pytest.mark.unit

_MODEL = "global.openai.gpt-6-sol"
_EMBED = "amazon.titan-embed-text-v2:0"


@pytest.fixture
def graphrag_config(monkeypatch):
    """Run ensure_graphrag_configured afresh and restore the toolkit singleton afterwards."""
    from graphrag_toolkit.lexical_graph import GraphRAGConfig

    saved = {name: getattr(GraphRAGConfig, name) for name in ("_response_llm", "_embed_model", "_embed_dimensions")}
    monkeypatch.setattr(baseline_retriever, "_graphrag_configured", False)
    yield GraphRAGConfig
    for name, value in saved.items():
        setattr(GraphRAGConfig, name, value)
    llama_index_llm.set_call_wrapper(None)


def test_default_dimension_is_unchanged(graphrag_config, monkeypatch):
    monkeypatch.delenv("BEDROCK_EMBED_DIMENSIONS", raising=False)
    baseline_retriever.ensure_graphrag_configured()
    assert graphrag_config.embed_dimensions == 1024
    assert graphrag_config.embed_model.embed_dimensions == 1024


def test_dimension_follows_the_variable(graphrag_config, monkeypatch):
    monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
    baseline_retriever.ensure_graphrag_configured()
    assert graphrag_config.embed_dimensions == 512
    assert graphrag_config.embed_model.embed_dimensions == 512


def test_the_response_llm_and_the_embedder_are_the_gateway_ones(graphrag_config, monkeypatch):
    monkeypatch.setattr(baseline_retriever, "_ACTIVE_MODEL", _MODEL)
    monkeypatch.delenv("BEDROCK_EMBED_DIMENSIONS", raising=False)
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_EMBED_MODEL_ID=_EMBED)
        baseline_retriever.ensure_graphrag_configured()
        llm = graphrag_config.response_llm
        assert isinstance(llm, OpenAICompatLlamaLLM)
        assert llm.model == _MODEL
        server.enqueue(FakeChat(content="kw"))
        assert llm.complete("extract keywords").text == "kw"
        embed_model = graphrag_config.embed_model
        assert isinstance(embed_model._get_embedder(), OpenAICompatEmbedder)
        assert embed_model.get_query_embedding("q") == fake_vector("q", 1024)
    assert server.embedding_requests()[0].body["model"] == _EMBED
