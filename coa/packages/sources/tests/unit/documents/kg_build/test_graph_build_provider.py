# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""kg-build with the deployment switches: model provider, batch inference, guardrails.

A separate module from test_graph_build.py, like test_extraction_llm_pickling.py:
these tests need the real LlamaIndex classes (the extraction LLM is a real
``LLM`` instance that must survive pickling).
"""

from __future__ import annotations

import pickle
import sys

import pytest
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_llm_module = pytest.importorskip("llama_index.core.llms.llm", reason="only the kg-build image installs llama_index")
pytest.importorskip("graphrag_toolkit.lexical_graph", reason="only the kg-build image installs graphrag-toolkit")

from coa_llm_testing import FakeChat, FakeOpenAIServer, fake_vector, use_fake_provider  # noqa: E402

from . import test_graph_build as base  # noqa: E402  (shared env and mock helpers)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key, value in base._BASE_ENV.items():
        monkeypatch.setenv(key, value)
    yield
    _forget_module()


def _forget_module() -> None:
    sys.modules.pop("coa_sources.documents.kg_build.graph_build", None)
    pkg = sys.modules.get("coa_sources.documents.kg_build")
    if pkg and hasattr(pkg, "graph_build"):
        delattr(pkg, "graph_build")


def _import():
    """Import graph_build under the current environment (its switches are read at import)."""
    _forget_module()
    from coa_sources.documents.kg_build import graph_build

    return graph_build


@pytest.fixture
def graphrag_config():
    from graphrag_toolkit.lexical_graph import GraphRAGConfig

    names = ("_extraction_llm", "_embed_model", "_embed_dimensions", "_aws_region")
    saved = {name: getattr(GraphRAGConfig, name, None) for name in names}
    yield GraphRAGConfig
    for name, value in saved.items():
        setattr(GraphRAGConfig, name, value)


# ── extraction LLM and embedder ──────────────────────────────────────


def test_openai_compatible_extraction_llm_and_embedder(monkeypatch, graphrag_config):
    from coa_common.llm.embeddings import OpenAICompatEmbedder
    from coa_common.llm.llama_index_llm import OpenAICompatLlamaLLM

    with FakeOpenAIServer() as server:
        use_fake_provider(
            monkeypatch,
            server,
            BEDROCK_CHAT_MODEL_ID="gpt-oss-120b",
            BEDROCK_EMBED_MODEL_ID="amazon.titan-embed-text-v2:0",
            BEDROCK_EMBED_DIMENSIONS="1024",
            # A Bedrock ARN left in the environment has no reader.
            BEDROCK_MODEL_ARN="arn:aws:bedrock:us-east-1:1:inference-profile/us.anthropic.claude-sonnet-5",
        )
        mod = _import()
        with capture_logs() as logs:
            mod._setup_graphrag("tenant-x")

        llm = graphrag_config.extraction_llm
        assert isinstance(llm, OpenAICompatLlamaLLM)
        assert isinstance(llm, _llm_module.LLM)  # GraphRAGConfig.to_llm keeps an LLM instance as it is
        assert llm.model == "gpt-oss-120b"
        assert llm.max_tokens == mod.EXTRACTION_MAX_TOKENS == 16384
        assert llm.timeout == mod.EXTRACTION_TIMEOUT_SECONDS == 300
        assert llm.temperature is None
        assert [log["model"] for log in logs if log["event"] == "extraction_llm_openai_compatible"] == ["gpt-oss-120b"]

        # It reaches the worker processes by pickle and still works there.
        clone = pickle.loads(pickle.dumps(llm))  # noqa: S301 - our own object, test only
        server.enqueue(FakeChat(content="Order|Entity"))
        assert clone.complete("extract").text == "Order|Entity"
        body = server.chat_requests()[0].body
        assert body["model"] == "gpt-oss-120b"
        assert body["stream"] is True
        assert "temperature" not in body

        embed_model = graphrag_config.embed_model
        assert isinstance(embed_model._get_embedder(), OpenAICompatEmbedder)
        assert embed_model.get_text_embedding("chunk") == fake_vector("chunk", 1024)
        assert graphrag_config.embed_dimensions == 1024


def test_openai_compatible_provider_requires_the_chat_model(monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        monkeypatch.delenv("BEDROCK_CHAT_MODEL_ID", raising=False)
        mod = _import()
        with pytest.raises(SystemExit) as excinfo:
            mod._openai_compatible_extraction_llm()
    assert excinfo.value.code == 1
