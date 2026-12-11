# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The graphrag-toolkit ``GraphStore`` the graph and chunk-window tools run openCypher on.

The store is built lazily from the tool's ``neptune-db://<host>:8182`` URI on first use and cached; both the build and
every query run on the tool module's own bounded worker pool, so the event loop never blocks.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import structlog


class ToolkitStoreTool:
    """Lazy toolkit ``GraphStore`` access. A subclass sets ``_pool`` and ``_store_built_event``."""

    _pool: ThreadPoolExecutor
    _store_built_event: str
    _graph_store_uri: str
    _query_timeout_s: float
    _store: Any
    _store_lock: threading.Lock

    def _get_store(self) -> Any:
        """Build (once) and return the toolkit ``GraphStore``; lazy toolkit import.

        Blocking: the first call in a process imports graphrag-toolkit and builds the
        embedding model (seconds). Async code reaches it through :meth:`_ensure_store`.
        """
        if self._store is not None:
            return self._store
        with self._store_lock:
            if self._store is None:
                from ....lexical.baseline_retriever import ensure_graphrag_configured  # lazy

                # Same process-wide toolkit config (region, models) the lexical retriever
                # applies; this store may be the first toolkit object the process builds.
                ensure_graphrag_configured()

                from graphrag_toolkit.lexical_graph.storage import GraphStoreFactory  # lazy

                self._store = GraphStoreFactory.for_graph_store(self._graph_store_uri)
                # Logged under the tool's own module (chunk_tool / graph_tool).
                structlog.get_logger(type(self).__module__).info(self._store_built_event, uri=self._graph_store_uri)
        return self._store

    async def _ensure_store(self) -> Any:
        """Return the store, building it on the worker pool so the event loop never blocks.

        The build imports the toolkit, which also makes the lazy ``TenantId`` import in
        ``_format_label`` a cheap ``sys.modules`` lookup afterwards.
        """
        if self._store is not None:
            return self._store
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._get_store)

    @staticmethod
    def _format_label(namespace: str, label: str) -> str:
        """Format ``label`` for the namespace's graphrag tenant (authoritative).

        Derives the tenant exactly as kg-build/`BaselineLexicalRetriever` do
        (``to_graphrag_tenant_id``) and uses the toolkit ``TenantId.format_label``
        so the label string matches what is stored in the graph. Both imports are
        lazy (the toolkit one keeps module load toolkit-free; ``to_graphrag_tenant_id`` is toolkit-free
        but kept local for symmetry).
        """
        from coa_common.constants import to_graphrag_tenant_id
        from graphrag_toolkit.lexical_graph import TenantId  # lazy

        return TenantId(to_graphrag_tenant_id(namespace)).format_label(label)

    async def _run_cypher(self, cypher: str, params: dict) -> list[dict]:
        """Execute openCypher on the toolkit store under the query timeout.

        The toolkit call is synchronous; it runs on a bounded worker pool and is
        awaited under :attr:`_query_timeout_s`. ``asyncio.shield`` ensures a
        timeout abandons (rather than cancels) the in-flight worker, so the pool
        is never left with a dangling cancellation.
        """
        store = await self._ensure_store()
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._pool, lambda: store.execute_query_with_retry(cypher, params))
        rows = await asyncio.wait_for(asyncio.shield(fut), timeout=self._query_timeout_s)
        return list(rows or [])
