# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Abstract protocols for upstream clients for serve component.

The resolution pipeline depends ONLY on these protocols. Concrete
implementations (Neptune, OpenSearch, Bedrock, asyncpg) live in separate
modules and are wired via the factory.

Error contract:
- Protocol methods (query, search, converse, execute) RAISE on failure.
  Callers handle exceptions and record them in processing traces.
- health_check() is exception-safe — always returns a status dict.
"""

from __future__ import annotations

import functools
import time
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import structlog
from coa_common.constants import StructuredBackend

logger = structlog.get_logger(__name__)


def instrumented(client_name: str):
    """Decorator that logs latency and errors for async client methods."""

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            start = time.perf_counter()
            try:
                result = await fn(*args, **kwargs)
                logger.info(
                    "client_call",
                    client=client_name,
                    method=fn.__name__,
                    status="ok",
                    duration_ms=int((time.perf_counter() - start) * 1000),
                )
                return result
            except Exception as e:
                logger.error(
                    "client_call",
                    client=client_name,
                    method=fn.__name__,
                    status="error",
                    error=type(e).__name__,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                )
                raise

        return wrapper

    return decorator


@runtime_checkable
class GraphClient(Protocol):
    """Read-only graph query interface for SPARQL operations.

    Used by:
    - T-Box context assembly: retrieves ontology classes, properties, and constraints
    - Graph traversal: navigates entity relationships for context enrichment
    - URI existence validation: verifies resource identifiers before downstream queries
    """

    async def query(self, sparql: str) -> list[dict[str, Any]]:
        """Execute a SPARQL SELECT query. Returns list of binding dicts."""
        ...

    async def ask(self, sparql: str) -> bool:
        """Execute a SPARQL ASK query. Returns boolean."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe graph backend reachability; returns a status dict, never raises."""
        ...


@dataclass
class VectorHit:
    """One nearest-neighbour search result from vector similarity search.

    Attributes:
        id: Unique identifier of the matched document chunk.
        text: The content of the matched chunk.
        score: Cosine similarity score (0.0–1.0, higher is more similar).
        metadata: Additional key-value pairs (e.g., source URI, namespace).
    """

    id: str
    text: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def data_source_id(self) -> str:
        """Provenance of this hit's entity, or "" if absent.

        Single source of truth for reading data_source_id off hit metadata. For an
        ontology class this is stamped only when the class is R2RML-mapped to a
        relational source, so a non-empty value == "structured/Tier-2-capable".
        """
        return self.metadata.get("data_source_id", "")


@runtime_checkable
class VectorClient(Protocol):
    """Vector search interface for document chunk retrieval.

    Used by:
    - k-NN retrieval: finds semantically similar document chunks for context augmentation
    - Hybrid search: combines BM25 keyword matching with vector similarity for improved recall
    """

    async def search(
        self,
        query_vector: list[float],
        *,
        namespace: str = "",
        top_k: int = 5,
        index: str | None = None,
        entity_type: str | None = None,
        require_mapped: bool = False,
        ontology_ids: list[str] | None = None,
        query_backend: StructuredBackend | None = None,
    ) -> list[VectorHit]:
        """k-NN search scoped by index, optionally filtered by entity_type / mapped-only / ontology / backend."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe vector backend reachability; returns a status dict, never raises."""
        ...


STOP_REASON_MAX_TOKENS = "max_tokens"
"""``ConverseResult.stop_reason`` of a generation cut short by the output-token cap."""


@dataclass(frozen=True)
class ConverseResult:
    """Result of one model call.

    ``stop_reason`` is carried because ``max_tokens`` truncation is otherwise
    INVISIBLE: the partial text comes back as a normal answer, and a caller that
    only reads ``.text`` cannot tell a finished answer from one cut mid-sentence.
    For NL→SQL that is a query cut mid-statement which still parses as SQL, so it
    fails at execution rather than at generation, where the cause would be obvious.
    """

    text: str
    stop_reason: str = ""

    @property
    def truncated(self) -> bool:
        """True when the model stopped because it hit the output-token cap."""
        return self.stop_reason == STOP_REASON_MAX_TOKENS


class ContentFilteredError(ValueError):
    """The MODEL filtered its own output (``stopReason=content_filtered``).

    Subclasses ``ValueError`` for backward-compatible ``except`` clauses.
    """

    def __init__(self, message: str, *, stop_reason: str = "content_filtered") -> None:
        """Carry the originating ``stopReason`` alongside the message."""
        super().__init__(message)
        self.stop_reason = stop_reason


@runtime_checkable
class LLMClient(Protocol):
    """LLM inference interface: model calls and embeddings.

    Used by:
    - NL-to-SPARQL translation: converts natural language queries into SPARQL via LLM
    - Context synthesis: generates natural language summaries from retrieved data
    - Query embedding: vectorizes user queries for downstream k-NN search
    """

    async def converse(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,
        guard_content: str | None = None,
        model_id: str | None = None,
        effort: str | None = None,
    ) -> ConverseResult:
        """Call the model once. Returns ConverseResult with the text and the stop reason.

        ``guard_content`` is the user-supplied text, sent after the prompt in
        the same user message.

        ``model_id`` overrides the default LLM model for this call. When None,
        the client's configured default is used.

        ``effort`` is the model's effort level (how much it reasons before
        answering); None sends none, so the model's default applies.
        """
        ...

    def converse_stream(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 4096,
        guard_content: str | None = None,
        model_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream the answer's text fragments.

        ``model_id`` overrides the default LLM model for this call.
        """
        ...

    async def embed(self, text: str) -> list[float]:
        """Generate embedding vector for text."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe LLM backend reachability; returns a status dict, never raises."""
        ...


def result_column_names(names: Iterable[Any]) -> list[str]:
    """One distinct name for each column of a result, in the result's order.

    A row is returned as a mapping from column name to value, so two columns of
    one name leave one value and the other is lost without an error. Engines do
    return such results: SQL Server names an expression without an alias ``""``,
    PostgreSQL and Redshift name it ``?column?``, and every engine returns
    ``id`` twice for ``SELECT a.id, b.id``. Every executor names its columns
    through this function before it builds a row:

    * the first column of a name keeps it;
    * a column without a name is called ``_col<n>``;
    * a later column of a name already used is called ``<name>_<n>``.

    ``<n>`` is the column's position counted from 0, as Athena counts in the
    names it gives itself (``_col0``). Where that name is taken as well,
    underscores are appended until it is free.
    """
    given = ["" if name is None else str(name) for name in names]
    named: list[str | None] = [None] * len(given)
    taken: set[str] = set()
    for position, name in enumerate(given):
        if name and name not in taken:
            named[position] = name
            taken.add(name)
    for position, name in enumerate(given):
        if named[position] is not None:
            continue
        candidate = f"{name}_{position}" if name else f"_col{position}"
        while candidate in taken:
            candidate += "_"
        named[position] = candidate
        taken.add(candidate)
    return [name for name in named if name is not None]


def rows_by_column(columns: list[str], records: Iterable[Iterable[Any]]) -> list[dict[str, Any]]:
    """Each record as a mapping from ``columns`` (already distinct, see :func:`result_column_names`) to its values."""
    return [dict(zip(columns, record, strict=True)) for record in records]


@dataclass
class QueryResult:
    """Result of a SQL query execution."""

    rows: list[dict[str, Any]]
    columns: list[str]
    row_count: int
    truncated: bool
    duration_ms: int = 0
    # Which execution engine produced this result: "athena" | "redshift" | "jdbc".
    # Surfaced in the serve trace (t1.execute / t2.sql.execute) so the routing is
    # observable end-to-end. Empty when the executor doesn't tag itself.
    engine: str = ""


@runtime_checkable
class QueryExecutor(Protocol):
    """SQL execution interface against source databases.

    Used by:
    - Tier 1 metric execution: runs pre-defined SQL for KPI/metric retrieval
    - Tier 2 VKG-translated queries: executes SQL generated from virtual knowledge graph resolution

    Implementations route queries based on source type:
    - Single-source → direct JDBC (asyncpg)
    - Cross-source → Athena federation
    """

    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
        judge: Any = None,
    ) -> QueryResult:
        """Execute authorized SQL against the target data source.

        ``judge``: passed for a caller with a table or column restriction only
        (``tier2.judged_statement.judged``). The executor writes the text for its
        engine once (``tier2/engine_text.py``), calls the judge with that text,
        the dialect the engine reads and the source it runs on, and hands the
        engine that very text when the judge allows it.
        """
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe query executor reachability; returns a status dict, never raises."""
        ...


@dataclass
class ClientSet:
    """All upstream clients needed by the resolution pipeline.

    Passed as a unit to the Orchestrator — modules destructure what they need.
    Call close() during application shutdown to release connections.
    """

    graph: GraphClient
    vector: VectorClient
    llm: LLMClient
    query_executor: QueryExecutor

    async def close(self) -> None:
        """Release resources held by clients that support cleanup."""
        for client in (self.graph, self.vector, self.llm, self.query_executor):
            close_fn = getattr(client, "close", None)
            if close_fn and callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    logger.warning("client_close_error", client=type(client).__name__, exc_info=True)
