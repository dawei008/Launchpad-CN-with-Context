# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Which step a data domain is still missing before a question can be answered from it.

A data domain answers from what was published into its graph: an ontology that
was induced from approved sources and accepted, and the metrics defined on it.
A new data domain has neither. Left to the cascade, a question asked there runs
all of it (the writers find no class, the retrieval waits on indexes that do not
exist yet) and ends, most of a minute later, in "no data was found", which reads
as "the data is not connected".

This module answers one question before any of that runs: is there positive
proof that nothing is published here yet, and if so, how far has the data
domain come? It reads what serve already reads and judges it as serve already
does:

* the data domain's source records (``SourcesRegistry``, the cached read the
  tier gating uses) for the sources and their review status;
* the graphs published under the data domain's prefix
  (``query_utils.named_graphs_sparql``, the resolution every graph reader of
  serve starts with: one ``owl:Ontology`` per accepted ontology), the
  governed-metrics graph, which the metric service writes without that anchor,
  and, when both are absent, any class in a graph under the prefix.

Only a positive finding counts. A read that fails, times out or cannot be
complete, a data domain with a document source (documents are answered without
an ontology) or a graph source, a deployment without a registry or a graph
template: each answers ``None`` and the question runs the cascade. A data
domain found ready is remembered for a while; one found not ready is asked
again with every question, so the first question after the ontology is accepted
is answered.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import quote

import structlog
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, StructuredBackend

from .query_utils import (
    SPARQL_PREFIXES,
    get_graph_uri_template,
    named_graphs_sparql,
    namespace_graph_prefix,
    validate_namespace,
)

if TYPE_CHECKING:
    from .clients.base import GraphClient
    from .clients.sources_registry import SourcesRegistry

logger = structlog.get_logger(__name__)

# The whole lookup of the published graphs. Past it the answer is "unknown".
_GRAPH_LOOKUP_TIMEOUT_S = 2.0
# How long a data domain found ready is not asked about again.
_READY_TTL_S = 600.0
_READY_MAX = 4096

_GOVERNED_GRAPH_SEGMENT = quote(GOVERNED_METRICS_ONTOLOGY_ID, safe="")

# Source statuses, as the sources service writes them (``SourceStatus``). A source
# a steward approved, now or before a re-scan put it back in review:
_APPROVED = frozenset({"APPROVED", "RESCAN_REVIEW"})
# scanned, and waiting for (or in the middle of) its first review:
_IN_REVIEW = frozenset({"PENDING_REVIEW", "APPROVING", "APPROVAL_FAILED"})
# registered, and not scanned to the end yet:
_NOT_SCANNED = frozenset({"REGISTERED", "SCANNING", "ENRICHING", "SCAN_FAILED"})


class MissingStep(StrEnum):
    """How far a data domain with nothing published has come; the value names what is missing."""

    SOURCE = "no_source"
    SCAN = "not_scanned"
    APPROVAL = "not_approved"
    ONTOLOGY = "no_ontology"


class NamespaceReadiness:
    """Tells, before a question is resolved, whether its data domain has anything to answer from."""

    def __init__(
        self,
        sources_registry: SourcesRegistry,
        graph_client: GraphClient,
        *,
        graph_uri_template: str | None = None,
    ) -> None:
        """Read through the registry and graph client the rest of serve uses."""
        self._registry = sources_registry
        self._graph = graph_client
        self._graph_uri_template = get_graph_uri_template(graph_uri_template)
        self._ready: OrderedDict[str, float] = OrderedDict()

    async def missing_step(self, namespace: str) -> MissingStep | None:
        """The step ``namespace`` is still missing, or ``None`` when it is ready or nothing is proven.

        Never raises: a failure of any read is "nothing is proven".
        """
        try:
            return await self._missing_step(namespace)
        except Exception as exc:  # noqa: BLE001 - a check that fails must not fail the question
            logger.warning("namespace_readiness_unknown", namespace=namespace, error_type=type(exc).__name__)
            return None

    async def _missing_step(self, namespace: str) -> MissingStep | None:
        if not self._graph_uri_template or not self._registry.available:
            return None
        remembered = self._ready.get(namespace)
        if remembered is not None and time.monotonic() - remembered < _READY_TTL_S:
            return None

        sql_sources = await self._registry.database_sources(namespace)
        documents = await self._registry.document_sources(namespace)
        if sql_sources is None or documents is None or documents:
            return None
        composition = await self._registry.get_source_composition(namespace)
        if composition.unknown:
            # No source record at all reads as unknown there; with records it is a failed read.
            if sql_sources:
                return None
        elif StructuredBackend.RDF_SPARQL in (composition.structured_backends or frozenset()):
            return None

        published = await self._anything_published(namespace)
        if published is None:
            return None
        if published:
            self._ready[namespace] = time.monotonic()
            self._ready.move_to_end(namespace)
            while len(self._ready) > _READY_MAX:
                self._ready.popitem(last=False)
            return None

        step = self._step_of(sql_sources)
        if step is not None:
            logger.info("namespace_not_ready", namespace=namespace, missing=step.value, sources=len(sql_sources))
        return step

    @staticmethod
    def _step_of(sql_sources: list[dict]) -> MissingStep | None:
        """The furthest any source has come; ``None`` when a status is one this module does not know."""
        if not sql_sources:
            return MissingStep.SOURCE
        statuses = {str(item.get("status") or "") for item in sql_sources}
        if statuses & _APPROVED:
            return MissingStep.ONTOLOGY
        if statuses & _IN_REVIEW:
            return MissingStep.APPROVAL
        if statuses <= _NOT_SCANNED:
            return MissingStep.SCAN
        return None

    async def _anything_published(self, namespace: str) -> bool | None:
        """Whether anything is published under the data domain's prefix; ``None`` when that cannot be read.

        Asked as the graph readers ask first: an ``owl:Ontology`` anchor (one per
        accepted ontology) and the governed-metrics graph. Only when both are
        absent is the graph asked for any class under the prefix: a graph loaded
        without the anchor is still read by the Tier-2 context builder, so it
        counts. That last probe is the prefix-filtered form the readers avoid
        for their large queries; here it returns one row at most and runs only
        for a data domain that looks empty.
        """
        validate_namespace(namespace)
        prefix = namespace_graph_prefix(self._graph_uri_template, namespace)
        governed = f"SELECT ?s WHERE {{ GRAPH <{prefix}{_GOVERNED_GRAPH_SEGMENT}> {{ ?s ?p ?o }} }} LIMIT 1"  # noqa: S608
        any_class = (
            f"{SPARQL_PREFIXES}SELECT ?g WHERE {{ GRAPH ?g {{ ?c a owl:Class }} "  # noqa: S608
            f'FILTER(STRSTARTS(STR(?g), "{prefix}")) }} LIMIT 1'
        )
        try:
            ontologies, metrics = await asyncio.wait_for(
                asyncio.gather(
                    self._graph.query(named_graphs_sparql(prefix, limit=1)),
                    self._graph.query(governed),
                ),
                timeout=_GRAPH_LOOKUP_TIMEOUT_S,
            )
            if ontologies or metrics:
                return True
            classes = await asyncio.wait_for(self._graph.query(any_class), timeout=_GRAPH_LOOKUP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - incl. TimeoutError: unknown, the question runs
            logger.warning("namespace_readiness_graph_unread", namespace=namespace, error_type=type(exc).__name__)
            return None
        return bool(classes)
