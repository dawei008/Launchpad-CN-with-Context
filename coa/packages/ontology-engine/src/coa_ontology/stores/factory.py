# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Store factory.

Construct the ``(GraphStore, VectorStore)`` pair of the service: the Neptune
Database graph store and the OpenSearch vector store. There is one backend and
no setting that selects another.
"""

from __future__ import annotations

from coa_ontology.stores.base import GraphStore, VectorStore

# The name this store pair is recorded under (namespace registry rows, the readiness answer).
BACKEND_NAME = "opensearch_neptune"

_store_cache: dict[str | None, tuple[GraphStore, VectorStore]] = {}


def build_stores(namespace: str | None = None) -> tuple[GraphStore, VectorStore]:
    """Construct the store pair. Cached per namespace."""
    if namespace in _store_cache:
        return _store_cache[namespace]

    from coa_ontology.stores.neptune_db_graph import NeptuneDBGraphStore
    from coa_ontology.stores.opensearch_vector import OpenSearchVectorStore

    pair: tuple[GraphStore, VectorStore] = (
        NeptuneDBGraphStore(namespace=namespace),
        OpenSearchVectorStore(namespace=namespace),
    )
    _store_cache[namespace] = pair
    return pair
