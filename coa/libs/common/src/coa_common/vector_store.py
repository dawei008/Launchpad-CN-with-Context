# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The deployment's vector store: an OpenSearch Service domain inside the VPC.

Everything a client has to know about it is answered here, so the vector
client, the search-proxy Lambda and the graphrag patches cannot disagree:

===========================  ===============================
SigV4 service                ``es``
Endpoint host                ``vpc-<name>-<id>.<region>.es.…``
Primary shards per index     1 (the service default is 5)
Replicas per index           0 on one data node, else 1
GraphRAG index mapping       explicit Faiss/HNSW
===========================  ===============================

There is no other backend and nothing that selects one.

It lives outside ``coa_common.opensearch`` on purpose. Importing anything from
that package runs its ``__init__``, which imports opensearch-py; the ontology
API-proxy Lambda bundles ``coa_common`` without opensearch-py and still has to
ask the store for its health (:func:`vector_store_status`). This module needs
only the standard library at import time, and boto3 when the health probe runs.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

# The service name in the SigV4 credential scope. A request signed for another
# one is rejected with a 403 that does not say why.
_SIGNING_SERVICE = "es"

# The one key for the vector dimension (docs/cn/interfaces/model-provider.md).
EMBED_DIMENSIONS_ENV = "BEDROCK_EMBED_DIMENSIONS"
DEFAULT_INDEX_DIMENSIONS = 1024

# DNS label of an OpenSearch Serverless collection endpoint, in any partition:
# ``<id>.<region>.aoss.<suffix>`` / ``<id>.aoss.<region>.on.aws``.
_SERVERLESS_LABEL = "aoss"

# Explicit Faiss/HNSW method block. Faiss serves filtered k-NN; NMSLIB does not,
# and cannot be used for a new index from OpenSearch 3.0 on.
FAISS_HNSW_METHOD = {"name": "hnsw", "engine": "faiss", "space_type": "l2"}

# The domain health probe must answer well inside the caller's own budget (the
# system-health Lambda runs four probes in sequence), also when the security
# group does not admit the caller and the connection just hangs.
_DOMAIN_HEALTH_TIMEOUT_S = 10
_DOMAIN_HEALTHY_STATUS = frozenset({"green", "yellow"})

# Every new index would otherwise get the OpenSearch Service default of 5
# primary shards and 1 replica. COA creates one small index per namespace (plus
# two per namespace with documents), so 5 primaries each would spend the node's
# shard budget on empty shards. ``auto_expand_replicas`` keeps a one-node
# domain green (a replica cannot be placed on the node that holds its primary)
# and gives one replica as soon as a second data node exists.
_DOMAIN_NUMBER_OF_SHARDS = 1
_DOMAIN_AUTO_EXPAND_REPLICAS = "0-1"


def signing_service() -> str:
    """The SigV4 service name requests to the vector store are signed for."""
    return _SIGNING_SERVICE


def endpoint_host(endpoint: str) -> str:
    """The host of the vector-store endpoint, without scheme or trailing slash.

    The domain is reached at ``https://<host>:443``; the endpoint value may
    carry the scheme or not.

    An OpenSearch Serverless host is refused: requests are signed for ``es``
    and a collection would reject them with a 403 that explains nothing. A host
    that is not recognisably one (a custom name, a test endpoint) passes.

    Raises:
        ValueError: The host is an OpenSearch Serverless collection.
    """
    host = endpoint.replace("https://", "").replace("http://", "").rstrip("/")
    labels = host.lower().split(":")[0].split(".")
    if _SERVERLESS_LABEL in labels:
        raise ValueError(
            f"the vector-store endpoint {host!r} is an OpenSearch Serverless collection; requests are signed "
            f"for 'es' and would be rejected. Point the endpoint at the OpenSearch Service domain."
        )
    return host


def index_settings() -> dict[str, Any]:
    """The ``settings`` block for a new vector index."""
    return {
        "index": {
            "knn": True,
            "number_of_shards": _DOMAIN_NUMBER_OF_SHARDS,
            "auto_expand_replicas": _DOMAIN_AUTO_EXPAND_REPLICAS,
        }
    }


def index_dimensions(alias_env: str = "OSS_DIMENSIONS") -> int:
    """The dimension of the ``knn_vector`` field of a new index.

    One rule for every embedder and every index, so a producer and its index
    cannot disagree: ``BEDROCK_EMBED_DIMENSIONS``; when that is not set,
    ``OSS_DIMENSIONS`` (a per-module variable); when neither is set, 1024.

    A variable that IS set must hold a positive integer. Blank, non-numeric,
    zero or negative raises: it never falls through to the next source or to
    the default, because a quietly substituted dimension is how an index and
    its embedder come apart.

    The rule lives in ``coa_common.embeddings.resolve_embed_dimensions``; this
    function is a call to it, kept under its own name for the index code.

    Raises:
        ValueError: A set variable does not hold a positive integer.
    """
    # Function scope: this module stays importable with the standard library alone.
    from coa_common.embeddings import resolve_embed_dimensions

    return resolve_embed_dimensions(alias_env=alias_env)


def graphrag_index_body(dimensions: int) -> dict[str, Any]:
    """The create-index body for a GraphRAG embedding index (``chunk_*``, ``topic_*``).

    The engine is named, so the index does not depend on the default of the
    domain's OpenSearch version.
    """
    embedding: dict[str, Any] = {"type": "knn_vector", "dimension": dimensions, "method": dict(FAISS_HNSW_METHOD)}
    return {
        "settings": index_settings(),
        "mappings": {"properties": {"embedding": embedding}},
    }


def vector_store_status(endpoint: str, region: str) -> str:
    """Probe the vector store for the system-health endpoint.

    Returns ``"ok"`` or a short reason (``cluster_status: <status>``) that is
    safe to show a caller. Failures of the probe itself (no route, access
    denied, throttling) raise; the caller logs them and reports an opaque
    ``"error"``.

    The probe is a signed ``GET /_cluster/health`` on the domain itself:
    ``green`` and ``yellow`` are healthy (a one-node domain with a
    default-replica system index stays yellow), anything else is reported. It
    needs ``es:ESHttpGet`` on ``domain/<name>/_cluster/health`` and a route to
    the domain; it does not need opensearch-py.
    """
    import boto3

    status = _domain_cluster_status(endpoint_host(endpoint), region, boto3.Session().get_credentials())
    return "ok" if status in _DOMAIN_HEALTHY_STATUS else f"cluster_status: {status}"


def _domain_cluster_status(host: str, region: str, credentials: Any) -> str:
    """``status`` of ``GET https://<host>/_cluster/health``, signed for ``es``."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    if credentials is None:
        raise RuntimeError("AWS credentials not available")
    url = f"https://{host}/_cluster/health"
    signed = AWSRequest(method="GET", url=url)
    SigV4Auth(credentials.get_frozen_credentials(), _SIGNING_SERVICE, region).add_auth(signed)
    request = urllib.request.Request(url, headers=dict(signed.headers.items()), method="GET")
    with urllib.request.urlopen(request, timeout=_DOMAIN_HEALTH_TIMEOUT_S) as response:
        body = json.loads(response.read())
    return str(body.get("status", "unknown"))
