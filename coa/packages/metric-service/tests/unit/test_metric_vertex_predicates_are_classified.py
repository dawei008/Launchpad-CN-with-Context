# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What this service writes on a metric's vertex, and which of it a restricted caller may be shown.

A governed metric is stored as a vertex of the namespace's graph, and the ontology
reads return a vertex's literals to anybody with ``viewOntology``. The metric reads
here withhold the expression from a caller whose grant restricts tables or columns;
the reads of the graph withhold the predicates of one shared list
(``coa_authorization.schema_visibility.RESTRICTED_GRAPH_PREDICATES``). A predicate
this service starts to write is in neither list below until somebody decides, and
this test fails until then.
"""

from __future__ import annotations

import re

import pytest
from coa_authorization.schema_visibility import RESTRICTED_GRAPH_PREDICATES, is_restricted_graph_predicate
from coa_metrics.neptune_client import (
    COA_VOCAB,
    MetricAiContext,
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
)

pytestmark = pytest.mark.unit

SECRET = "078-05-1120"

# Names, descriptions and settings: shown to whoever may see the vertex. ``aiContext`` is free text
# (synonyms, instructions, example questions) and is listed by the metric reads for a restricted caller too.
SHOWN = {
    "type",
    "subClassOf",
    "label",
    "comment",
    "dataSourceId",
    "sourceTable",
    "displayLabel",
    "defaultTimeGrain",
    "unit",
    "returnType",
    "definedBy",
    "effectiveFrom",
    "aiContext",
    "governedMetricFor",
}
# The statements a person wrote: they can quote a value of a denied column.
WITHHELD = {"expressionDialects"}


def _triples() -> list[tuple[str, str]]:
    metric = MetricDefinition(
        name="vip_orders",
        description="Orders of the VIP customer",
        expression_dialects=[MetricDialect(dialect="trino", expression=f"COUNT(*) FILTER (WHERE ssn = '{SECRET}')")],
        data_source_id="ds-1",
        source_table="orders",
        default_time_grain="day",
        unit="orders",
        return_type="integer",
        ai_context=MetricAiContext(synonyms=["vip"], instructions="Count once.", examples=["How many VIP orders?"]),
        ontology_concepts=["https://example.com/ontology#Order"],
        defined_by="finance",
        effective_from="2026-01-01",
        label="VIP orders",
    )
    triples = MetricNeptuneClient()._build_triples("ns", metric)
    return [(re.match(r"<[^>]+> <([^>]+)> ", triple).group(1), triple) for triple in triples]


def test_every_predicate_of_a_metric_vertex_is_shown_or_withheld_on_purpose():
    written = {predicate.rsplit("#", 1)[-1] for predicate, _ in _triples()}

    assert written == SHOWN | WITHHELD
    assert WITHHELD <= RESTRICTED_GRAPH_PREDICATES and not SHOWN & RESTRICTED_GRAPH_PREDICATES


def test_the_expression_is_written_under_the_withheld_predicate_only():
    holding = [predicate for predicate, triple in _triples() if SECRET in triple]

    assert holding == [COA_VOCAB + "expressionDialects"]
    assert all(is_restricted_graph_predicate(predicate) for predicate in holding)
