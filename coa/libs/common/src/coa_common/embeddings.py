# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""The vector dimension rule and the LlamaIndex adapter of the shared text embedder.

Every service that produces or consumes embeddings (ontology induction,
doc-kg-build ingestion, metric onboarding, serve retrieval) embeds through
:class:`coa_common.llm.embeddings.OpenAICompatEmbedder` so the model, dimensions,
and request/response handling stay identical across the stack. Mixing models
silently breaks retrieval: vectors from different models are not comparable, so
k-NN similarity collapses to noise with no error raised.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from coa_common.constants import DEFAULT_EMBED_DIMENSIONS
from coa_common.llm.errors import LLMConfigurationError

if TYPE_CHECKING:
    from coa_common.llm.embeddings import OpenAICompatEmbedder

# The two variables that carry the vector dimension. The first is the key; the second is
# a per-module name the ontology stack sets next to the first.
EMBED_DIMENSIONS_ENV = "BEDROCK_EMBED_DIMENSIONS"
EMBED_DIMENSIONS_ALIAS_ENV = "OSS_DIMENSIONS"


def resolve_embed_dimensions(alias_env: str = EMBED_DIMENSIONS_ALIAS_ENV) -> int:
    """The vector dimension of this deployment: the one rule for every embedder and every index.

    ``BEDROCK_EMBED_DIMENSIONS`` when it is set; otherwise ``OSS_DIMENSIONS``
    when it is set; otherwise 1024 (:data:`DEFAULT_EMBED_DIMENSIONS`).

    A variable that is set must hold a positive integer (surrounding blanks are
    ignored). Anything else — an empty or blank value, text, a decimal, zero, a
    negative number — raises: it is never replaced by the next source or by the
    default, because a quietly substituted dimension is how an index and the
    embedder that writes to it come apart. The first variable that is set
    decides; the next one is not looked at.

    Every production read of either variable goes through this function
    (``coa_common.vector_store.index_dimensions`` is a call to it), so an
    embedder and its index cannot resolve different numbers from one environment.

    Args:
        alias_env: Name of the variable consulted second.

    Raises:
        ValueError: A set variable does not hold a positive integer.
    """
    for name in (EMBED_DIMENSIONS_ENV, alias_env):
        raw = os.environ.get(name)
        if raw is None:
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            value = 0
        if value <= 0:
            raise ValueError(f"{name}={raw!r} is not a vector dimension; it must be a positive integer")
        return value
    return DEFAULT_EMBED_DIMENSIONS


def make_llama_index_embedding(
    model_id: str | None = None,
    dimensions: int = DEFAULT_EMBED_DIMENSIONS,
    region: str | None = None,
) -> Any:
    """A LlamaIndex ``BaseEmbedding`` backed by the shared embedder.

    Passing an instance (not a model-id string) to ``GraphRAGConfig.embed_model``
    sends the embedding calls to the model gateway with the configured
    ``dimensions``. Imported lazily because only the
    graphrag paths depend on ``llama_index``. The adapter must be picklable
    (graphrag pickles ``embed_model`` to worker processes), so it is a
    module-level class reconstructed from plain fields.
    """
    cls = _bedrock_embedder_llama_index_cls()
    resolved_id = model_id or os.environ.get("BEDROCK_EMBED_MODEL_ID", "")
    if not resolved_id:
        raise LLMConfigurationError("no embedding model configured: set BEDROCK_EMBED_MODEL_ID to the endpoint's model")
    return cls(
        model_name=resolved_id,
        embed_batch_size=10,
        embed_model_id=resolved_id,
        embed_dimensions=dimensions,
        embed_region=region,
    )


# Cache the dynamically-built adapter class at module scope so instances pickle
# by qualified name (coa_common.embeddings.<cls>) across processes.
_LLAMA_ADAPTER_CLS: Any = None


def _bedrock_embedder_llama_index_cls() -> Any:
    global _LLAMA_ADAPTER_CLS
    if _LLAMA_ADAPTER_CLS is not None:
        return _LLAMA_ADAPTER_CLS

    from llama_index.core.base.embeddings.base import BaseEmbedding
    from pydantic import PrivateAttr

    class BedrockEmbedderLlamaIndex(BaseEmbedding):
        """Picklable LlamaIndex adapter over the shared embedder.

        The embedder is rebuilt lazily from the model-id/dimensions/region
        fields, so instances carry no unpicklable client across process
        boundaries.
        """

        embed_model_id: str
        embed_dimensions: int = DEFAULT_EMBED_DIMENSIONS
        embed_region: str | None = None
        _embedder: OpenAICompatEmbedder | None = PrivateAttr(default=None)

        def _get_embedder(self) -> OpenAICompatEmbedder:
            if self._embedder is None:
                from coa_common.llm.embeddings import OpenAICompatEmbedder

                self._embedder = OpenAICompatEmbedder(
                    model_id=self.embed_model_id,
                    dimensions=self.embed_dimensions,
                    region=self.embed_region,
                )
            return self._embedder

        def _get_query_embedding(self, query: str) -> list[float]:
            return self._get_embedder().embed_query(query)

        async def _aget_query_embedding(self, query: str) -> list[float]:
            return self._get_embedder().embed_query(query)

        def _get_text_embedding(self, text: str) -> list[float]:
            return self._get_embedder().embed_document(text)

        async def _aget_text_embedding(self, text: str) -> list[float]:
            return self._get_embedder().embed_document(text)

    # Expose at module scope so pickle can resolve it by qualified name.
    BedrockEmbedderLlamaIndex.__module__ = __name__
    BedrockEmbedderLlamaIndex.__qualname__ = "BedrockEmbedderLlamaIndex"
    globals()["BedrockEmbedderLlamaIndex"] = BedrockEmbedderLlamaIndex
    _LLAMA_ADAPTER_CLS = BedrockEmbedderLlamaIndex
    return _LLAMA_ADAPTER_CLS


# Names this module builds on first access instead of at import time.
_LAZY_ATTRS = frozenset({"BedrockEmbedderLlamaIndex"})

if not TYPE_CHECKING:
    # Hidden from type checkers so a typo in an import is still reported as a
    # missing attribute instead of silently typing as ``Any``.

    def __getattr__(name: str) -> Any:
        """Build the lazy LlamaIndex adapter class when it is looked up by name.

        Pickle stores an adapter instance as ``coa_common.embeddings.BedrockEmbedderLlamaIndex``.
        A worker started with the ``spawn`` or ``forkserver`` method imports this
        module fresh and never calls :func:`make_llama_index_embedding`, so the
        name would not exist there and unpickling would fail, killing the
        worker pool. This hook (PEP 562; only consulted when normal lookup fails)
        builds and caches the class on first access, which also keeps
        ``llama_index`` out of the import path of services that never use it.
        """
        if name in _LAZY_ATTRS:
            return _bedrock_embedder_llama_index_cls()
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
