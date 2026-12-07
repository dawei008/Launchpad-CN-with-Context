# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The induction embedding client follows the model provider."""

from __future__ import annotations

import pytest
from coa_common.llm.embeddings import OpenAICompatEmbedder
from coa_llm_testing import FakeOpenAIServer, fake_vector, use_fake_provider
from coa_ontology.bedrock_embeddings import BedrockEmbeddingClient

pytestmark = pytest.mark.unit


def test_openai_compatible_provider_embeds_class_labels(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        client = BedrockEmbeddingClient(
            region="cn-northwest-1", model_id="amazon.titan-embed-text-v2:0", dimensions=1024
        )
        assert isinstance(client._embedder, OpenAICompatEmbedder)
        results, model_id = client.generate_lexical(
            "onto", [{"class_uri": "ex:Order", "labels": ["SalesOrder"], "comments": ["an order"]}]
        )
    assert model_id == "amazon.titan-embed-text-v2:0"
    assert results[0]["dimensions"] == 1024
    assert results[0]["vector"] == fake_vector("Sales Order an order", 1024)
    assert server.embedding_requests()[0].body["dimensions"] == 1024
