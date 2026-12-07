# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""graphrag-toolkit patches for the OpenSearch Service domain, in a thin leaf module.

The vector store is a domain, so two things in the toolkit must change in
EVERY process that opens a vector index:

1. its OpenSearch clients must sign for ``es`` (the toolkit hard-codes ``aoss``);
2. ``index_exists`` must create a missing index with COA's body. The toolkit's
   own body names the NMSLIB engine, which OpenSearch 3.x rejects; the toolkit
   then logs the rejection, reports the index as absent and silently swaps in a
   client that drops every vector. Here a rejected creation raises instead.

"Every process" is the point of this module. The toolkit runs its build stage
in spawn-started workers, which re-import the toolkit fresh, so a patch applied
in the parent does not exist there. ``worker_patches._worker_init`` calls
:func:`apply_vector_store_patches` in each worker; the parent calls it from
``graph_build`` and ``graph_cleanup``. Like ``worker_patches``, this module has
only light imports, so a worker does not pull in all of ``graph_build``.
"""

from __future__ import annotations

from typing import Any

import structlog
from coa_common.vector_store import graphrag_index_body, index_dimensions

logger = structlog.get_logger(__name__)

_TOOLKIT_VECTOR_MODULE = "graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes"


def _make_domain_index_exists(ovi: Any, request_error: type[Exception], allow_create: bool):
    """``index_exists`` for a domain: COA's index body, and no silent failure."""

    def _domain_index_exists(endpoint: str, index_name: str, dimensions: int, writeable: bool) -> bool:
        client = ovi.create_os_client(endpoint, pool_maxsize=1)
        try:
            if client.indices.exists(index=index_name):
                return True
            if not (writeable and allow_create):
                return False
            # The toolkit passes the dimension its embedder was built with; the
            # index must not be created with any other (one rule: index_dimensions).
            if dimensions != index_dimensions():
                raise RuntimeError(
                    f"refusing to create the vector index {index_name!r} with dimension {dimensions}: "
                    f"the configured vector dimension is {index_dimensions()}"
                )
            try:
                client.indices.create(index=index_name, body=graphrag_index_body(dimensions))
            except request_error as exc:
                # Two workers can race to create the same index; the loser is fine.
                if getattr(exc, "error", None) == "resource_already_exists_exception":
                    return True
                # Returning False here would make the toolkit use its dummy
                # vector client and drop the embeddings without an error.
                raise RuntimeError(
                    f"OpenSearch refused to create the vector index {index_name!r} "
                    f"({getattr(exc, 'error', exc)}); refusing to continue without it"
                ) from exc
            logger.info("graphrag_vector_index_created", index=index_name, dimensions=dimensions)
            return True
        finally:
            client.close()

    _domain_index_exists.__coa_vector_backend__ = "opensearch"  # type: ignore[attr-defined]
    return _domain_index_exists


def apply_vector_store_patches(*, allow_create: bool = True) -> bool:
    """Make the toolkit in THIS process work against the deployment's vector store.

    Args:
        allow_create: False on the deletion path, which must never create an index.

    Returns:
        True if the toolkit was patched. False when the toolkit is not
        importable in this process.

    Raises:
        RuntimeError: An unsupported toolkit version or shape.
    """
    import importlib

    from coa_common.opensearch.graphrag_signing import patch_graphrag_vector_signing

    if not patch_graphrag_vector_signing():
        return False
    ovi = importlib.import_module(_TOOLKIT_VECTOR_MODULE)
    from opensearchpy.exceptions import RequestError

    # Replacing the toolkit's function is the point of the patch ([attr-defined]).
    ovi.index_exists = _make_domain_index_exists(ovi, RequestError, allow_create)  # type: ignore[attr-defined]
    return True
