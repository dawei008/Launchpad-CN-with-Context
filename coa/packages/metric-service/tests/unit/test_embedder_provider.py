# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The metric index embedder embeds on the model gateway, with the configured dimension."""

from __future__ import annotations

import pytest
from coa_common.llm.embeddings import OpenAICompatEmbedder
from coa_llm_testing import FakeOpenAIServer, fake_vector, use_fake_provider
from coa_metrics import opensearch_client

pytestmark = pytest.mark.unit


def test_the_embedder_is_the_gateway_embedder(monkeypatch):
    monkeypatch.setattr(opensearch_client, "BEDROCK_MODEL_ID", "amazon.titan-embed-text-v2:0")
    monkeypatch.setattr(opensearch_client, "OSS_DIMENSIONS", 1024)
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        embedder = opensearch_client._make_embedder()
        assert isinstance(embedder, OpenAICompatEmbedder)
        vector = opensearch_client._generate_embedding("monthly revenue", embedder)
    assert vector == fake_vector("monthly revenue", 1024)
    assert server.embedding_requests()[0].body["model"] == "amazon.titan-embed-text-v2:0"
    assert server.embedding_requests()[0].body["dimensions"] == 1024


def test_dimension_comes_from_configuration(monkeypatch):
    # OSS_DIMENSIONS is read from the environment at import; the embedder and the index use that one value.
    monkeypatch.setattr(opensearch_client, "OSS_DIMENSIONS", 512)
    assert opensearch_client._make_embedder().dimensions == 512


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, 1024),
        ({"OSS_DIMENSIONS": "768"}, 768),
        ({"BEDROCK_EMBED_DIMENSIONS": "512"}, 512),
        # The shared key wins over the module's older variable.
        ({"BEDROCK_EMBED_DIMENSIONS": "512", "OSS_DIMENSIONS": "768"}, 512),
    ],
)
def test_dimension_is_read_from_the_shared_key_first(monkeypatch, env, expected):
    import importlib

    for name in ("BEDROCK_EMBED_DIMENSIONS", "OSS_DIMENSIONS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    try:
        reloaded = importlib.reload(opensearch_client)
        assert expected == reloaded.OSS_DIMENSIONS
    finally:
        monkeypatch.undo()
        importlib.reload(opensearch_client)
