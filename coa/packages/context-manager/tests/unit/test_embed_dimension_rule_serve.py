# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Serve's embedders follow the one vector-dimension rule, case by case."""

from __future__ import annotations

import pytest
from coa_common.vector_store import index_dimensions
from coa_llm_testing import (
    DIMENSION_CASE_IDS,
    DIMENSION_CASES,
    DIMENSION_INVALID,
    FakeOpenAIServer,
    check_dimension,
    set_dimension_env,
    use_fake_provider,
)
from coa_serve.clients.openai_compat import OpenAICompatLLMClient
from coa_serve.lexical import baseline_retriever

pytestmark = pytest.mark.unit

_CASES = pytest.mark.parametrize(("env", "expected"), DIMENSION_CASES, ids=DIMENSION_CASE_IDS)


@_CASES
def test_openai_compatible_client_query_embedder(monkeypatch, env, expected):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server, BEDROCK_MODEL_ID="m", BEDROCK_EMBED_MODEL_ID="e")
        set_dimension_env(monkeypatch, env)
        check_dimension(lambda: OpenAICompatLLMClient()._embedder.dimensions, expected)


@_CASES
def test_graphrag_configuration(monkeypatch, env, expected):
    from graphrag_toolkit.lexical_graph import GraphRAGConfig

    saved = {name: getattr(GraphRAGConfig, name) for name in ("_embed_model", "_embed_dimensions")}
    monkeypatch.setattr(baseline_retriever, "_graphrag_configured", False)
    set_dimension_env(monkeypatch, env)

    def configured() -> int:
        baseline_retriever.ensure_graphrag_configured()
        assert GraphRAGConfig.embed_model.embed_dimensions == GraphRAGConfig.embed_dimensions
        return GraphRAGConfig.embed_dimensions

    try:
        check_dimension(configured, expected)
        if expected != DIMENSION_INVALID:
            assert GraphRAGConfig.embed_dimensions == index_dimensions()  # what ingestion's index was built with
    finally:
        for name, value in saved.items():
            setattr(GraphRAGConfig, name, value)
