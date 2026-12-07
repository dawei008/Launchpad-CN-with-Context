# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Storage abstractions for the Ontology Workbench.

One backend: OpenSearch for vectors, Neptune DB for the graph. See
``coa_ontology.stores.factory`` for construction.

The public surface is two Protocols — :class:`GraphStore` and
:class:`VectorStore` — plus :func:`build_stores` that returns a
``(GraphStore, VectorStore)`` pair.
"""

from coa_ontology.stores.base import EmbeddingHit, GraphStore, VectorStore
from coa_ontology.stores.factory import build_stores

__all__ = [
    "GraphStore",
    "VectorStore",
    "EmbeddingHit",
    "build_stores",
]
