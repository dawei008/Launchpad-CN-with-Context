# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The shared text embedder, on the model gateway's OpenAI-compatible ``/embeddings`` endpoint.

Every producer and consumer of vectors (ontology induction, kg-build, metric
matching, serve retrieval) embeds through this class.

What the indexes rely on is enforced here, not assumed of the endpoint:

* **Dimension.** ``dimensions`` is sent with every request and every returned
  vector is checked against it; a mismatch raises instead of writing vectors an
  index cannot hold.
* **Unit length.** The indexes use L2 distance and other code converts L2 to
  cosine, both of which need unit vectors. A vector that is not unit length is
  normalised here.
* **Order.** One vector per input, in input order.
"""

from __future__ import annotations

import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import structlog

from coa_common.bedrock_metrics import CostTracker
from coa_common.constants import DEFAULT_EMBED_DIMENSIONS
from coa_common.llm.errors import LLMConfigurationError, LLMIdleTimeoutError, LLMProviderError
from coa_common.llm.openai_client import OpenAICompatClient, default_client
from coa_common.metrics import emit_metric, metric_namespace

logger = structlog.get_logger(__name__)

# Statuses that can mean "this input is not acceptable"; for 400/422 the message decides.
_INPUT_REJECTED = frozenset({400, 413, 422})
_SIZE_COMPLAINT = re.compile(
    r"(?i)too (long|large|many)|exceed|maximum|max(imum)? (input|context|token)|token limit|length"
)
# How many times a single rejected text is retried at half its length.
_MAX_SHRINKS = 2
# The component part of the metric namespace: ``<prefix>-<env>/Embeddings`` (coa_common.metrics).
_METRIC_COMPONENT = "Embeddings"
_UNIT_TOLERANCE = 1e-3


def _input_rejected(exc: LLMProviderError) -> bool:
    """Whether the endpoint refused the *input* (too long, too many), going by status and error text.

    A 413 always is. A 400 or 422 is only when its message talks about size:
    the same statuses also report a wrong model name or an unsupported
    ``dimensions`` value, which no smaller input would cure.
    """
    if exc.status == 413:
        return True
    return exc.status in _INPUT_REJECTED and bool(_SIZE_COMPLAINT.search(exc.detail))


def _normalise(vector: list[float]) -> list[float]:
    """Return ``vector`` scaled to unit length (unchanged when it already is, or is all zeros)."""
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0.0 or abs(norm - 1.0) <= _UNIT_TOLERANCE:
        return vector
    return [v / norm for v in vector]


class OpenAICompatEmbedder:
    """Text embedder backed by an OpenAI-compatible ``/embeddings`` endpoint.

    The model is symmetric as far as this class knows: documents and queries are
    embedded the same way.

    Args:
        model_id: Embedding model name on the endpoint. Defaults to ``BEDROCK_EMBED_MODEL_ID``.
        dimensions: Vector length to request and to enforce.
        region: Unused for the embedding call: the model gateway has no region.
        max_workers: Thread-pool size for :meth:`embed_documents`.
        read_timeout: Ignored; the request timeout is ``COA_LLM_EMBED_TIMEOUT_S``.
        batch_size: Texts per request. Defaults to ``COA_LLM_EMBED_BATCH_SIZE`` (16).
        cost_tracker: Optional per-job usage accumulator ("embed" stage).
        client: The HTTP client; defaults to the process-wide one.
    """

    def __init__(  # noqa: PLR0913 - the arguments the embedding producers and consumers pass
        self,
        model_id: str | None = None,
        dimensions: int = DEFAULT_EMBED_DIMENSIONS,
        region: str | None = None,
        max_workers: int = 10,
        read_timeout: int | None = None,
        batch_size: int | None = None,
        cost_tracker: CostTracker | None = None,
        *,
        client: OpenAICompatClient | None = None,
    ) -> None:
        """Resolve the model name; no network call is made here (see class Args)."""
        resolved = model_id or os.environ.get("BEDROCK_EMBED_MODEL_ID", "")
        if not resolved:
            raise LLMConfigurationError(
                "no embedding model configured: set BEDROCK_EMBED_MODEL_ID to the endpoint's model"
            )
        self.model_id = resolved
        self.dimensions = dimensions
        self._region = region or ""
        self._max_workers = max(1, max_workers)
        self._read_timeout = read_timeout or 0
        self._requested_batch_size = batch_size
        self._cost_tracker = cost_tracker
        self._openai = client

    @property
    def client(self) -> Any:
        """The HTTP client."""
        return self._openai or default_client()

    def set_cost_tracker(self, cost_tracker: CostTracker | None) -> None:
        """Attach (or clear) a per-job usage tracker after construction.

        The embedder is often built once (app startup / pipeline factory) while
        the tracker is created per induction job, so it must be settable late.
        """
        self._cost_tracker = cost_tracker

    def _emit(self, name: str, value: float = 1.0) -> None:
        # Stdout EMF: no PutMetricData, no IAM grant, never raises.
        emit_metric(metric_namespace(_METRIC_COMPONENT), name, value, unit="Count", model_id=self.model_id)

    @property
    def _batch_size(self) -> int:
        if self._requested_batch_size is not None:
            return max(1, self._requested_batch_size)
        return self.client.settings.embed_batch_size

    def _prep_text(self, text: str) -> str:
        """Apply the per-text character cap; an empty text becomes a single space."""
        limit = self.client.settings.embed_max_input_chars
        if len(text) > limit:
            logger.warning("embedding_input_truncated", chars=len(text), limit=limit, head=text[:80])
        truncated = text[:limit]
        return truncated if truncated.strip() else " "

    def _checked(self, vectors: list[list[float]]) -> list[list[float]]:
        for vector in vectors:
            if len(vector) != self.dimensions:
                raise ValueError(
                    f"embedding endpoint returned {len(vector)} dimensions, expected {self.dimensions} "
                    f"(model={self.model_id}); the index dimension and the model must agree"
                )
        return [_normalise(v) for v in vectors]

    def _request(self, chunk: list[str]) -> list[list[float]]:
        result = self.client.embeddings(model=self.model_id, texts=chunk, dimensions=self.dimensions)
        vectors = self._checked(result.vectors)
        if self._cost_tracker is not None:
            tokens = result.input_tokens
            if tokens is None:
                # No usage block: estimate at 4 characters per token.
                tokens = sum(max(1, math.ceil(len(t) / 4)) for t in chunk)
            self._cost_tracker.record("embed", self.model_id, tokens, 0)
        return vectors

    def _embed_prepared(
        self, chunk: list[str], *, shrinks: int = 0, split_on_timeout: bool = True
    ) -> list[list[float]]:
        """Embed one chunk, with bounded fallbacks for an input the endpoint will not take.

        The HTTP client has already retried what is transient (429, 5xx, transport
        errors), so those are not retried again here. Only two cases get another request:

        * the endpoint says the *input* is unacceptable (see :func:`_input_rejected`):
          a batch is re-sent one text per request, to isolate the offender, and a
          single text is retried at half its length, twice at most;
        * a batch timed out: it is split in two once.

        Anything else (a wrong model name, an unsupported dimension, an
        authentication failure, an outage) is raised as it is. For a batch of
        ``n`` texts this makes at most ``1 + n + 2n`` requests, and only when every
        text is too long.
        """
        self._emit("EmbedBatchSizeUsed", value=len(chunk))
        try:
            return self._request(chunk)
        except LLMProviderError as exc:
            if len(chunk) > 1:
                if _input_rejected(exc):
                    self._emit("EmbedChunkSubdivisions")
                    return [self._embed_prepared([text])[0] for text in chunk]
                if isinstance(exc, LLMIdleTimeoutError) and split_on_timeout:
                    self._emit("EmbedChunkSubdivisions")
                    mid = len(chunk) // 2
                    return self._embed_prepared(chunk[:mid], split_on_timeout=False) + self._embed_prepared(
                        chunk[mid:], split_on_timeout=False
                    )
                raise
            if _input_rejected(exc) and shrinks < _MAX_SHRINKS and len(chunk[0]) > 1:
                # Over the model's token limit (dense scripts reach it well before the
                # character cap). Half a text embeds; none does not.
                shorter = chunk[0][: len(chunk[0]) // 2]
                logger.warning("embedding_input_shrunk", chars=len(chunk[0]), new_chars=len(shorter), status=exc.status)
                return self._embed_prepared([shorter], shrinks=shrinks + 1)
            raise

    def _embed(self, text: str, input_type: Any = "document") -> list[float]:
        return self._embed_prepared([self._prep_text(text)])[0]

    def embed_document(self, text: str) -> list[float]:
        """Embed indexable content."""
        return self._embed(text)

    def embed_query(self, text: str) -> list[float]:
        """Embed a search query (same request as a document: the model is symmetric)."""
        return self._embed(text)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed many documents, order preserved, one vector per input (duplicates included)."""
        if not texts:
            return []
        prepared = [self._prep_text(t) for t in texts]
        size = self._batch_size
        chunks = [prepared[i : i + size] for i in range(0, len(prepared), size)]
        if len(chunks) == 1:
            return self._embed_prepared(chunks[0])
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            per_chunk = pool.map(self._embed_prepared, chunks)
            return [vector for vectors in per_chunk for vector in vectors]
