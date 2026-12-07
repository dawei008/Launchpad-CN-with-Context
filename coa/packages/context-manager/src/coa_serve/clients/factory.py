# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Builds the lexical baseline retriever (graphrag-toolkit adapter) from the service configuration."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from ..config import ServiceConfig
    from ..lexical.baseline_retriever import BaselineLexicalRetriever

logger = structlog.get_logger(__name__)


def _graph_store_uri(neptune_endpoint: str) -> str:
    """Derive the graphrag-toolkit graph-store URI (``neptune-db://host:8182``) from the deployment endpoint."""
    # strip protocol prefixes, extract host, append port
    host = neptune_endpoint.replace("wss://", "").replace("https://", "").rstrip("/")
    host = host.split(":")[0]
    return f"neptune-db://{host}:8182"


def build_lexical_retriever(
    config: ServiceConfig, *, timeout_s: float | None = None
) -> BaselineLexicalRetriever | None:
    """Build the lexical baseline retriever (graphrag-toolkit adapter).

    Built on every deployment so a per-request ``options.retrieverStrategy`` can
    trigger graphrag retrieval on-demand, regardless of ``TIER3_STRATEGY``.
    Construction is cheap and keeps the graphrag import lazy.

    ``timeout_s`` overrides the per-retrieval timeout (the deep-reasoning path
    passes its per-tool budget). When None, it falls back to the
    ``LEXICAL_RETRIEVER_TIMEOUT_S`` env var, default 45s: the retriever's own 15s
    default is too low for graph-traversal strategies.

    Returns None only when the required store endpoints are unset.
    """
    if not config.neptune_endpoint or not config.opensearch_endpoint:
        return None

    if timeout_s is None:
        timeout_s = 45.0  # standard-mode default (see docstring); env var overrides below
        if env_timeout := os.environ.get("LEXICAL_RETRIEVER_TIMEOUT_S", "").strip():
            try:
                timeout_s = float(env_timeout)
            except ValueError:
                # Keep the 45s default rather than falling through to the
                # retriever's own 15s (the value this fallback exists to avoid).
                logger.warning(
                    "invalid_lexical_retriever_timeout",
                    value=env_timeout,
                    fallback_timeout_s=timeout_s,
                )

    from ..lexical import BaselineLexicalRetriever
    from ..lexical.strategies import DEFAULT_SPEC

    graph_uri = _graph_store_uri(config.neptune_endpoint)
    vector_store_uri = f"aoss://{config.opensearch_endpoint}"

    logger.info(
        "building_lexical_retriever",
        tier3_strategy=config.tier3_strategy,
        graph_store_uri=graph_uri,
        vector_store_uri=vector_store_uri,
    )

    # The instance-default StrategySpec is only a fallback; the orchestrator
    # passes the resolved per-request strategy into ``retrieve()`` whenever the
    # lexical path is engaged.
    return BaselineLexicalRetriever(
        graph_store_uri=graph_uri,
        vector_store_uri=vector_store_uri,
        strategy=DEFAULT_SPEC,
        timeout_s=timeout_s,
    )
