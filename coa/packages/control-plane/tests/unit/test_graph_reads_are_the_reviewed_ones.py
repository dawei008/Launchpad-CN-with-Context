# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Which reads of the namespace's graph the gateway lets through, and which of them return a vertex.

The graph holds what a restricted caller is not shown: sampled values, and the
statements of governed metrics. The ontology function cuts them out of the three
vertex lookups, by the flag this authorizer says on a ``GET`` of an ontology. The
other reads of the graph return names, labels and descriptions. The engine has
more routes than the gateway maps (stored embeddings with their text, validation
over a stored graph): unmapped, they are refused for everybody. A route added here
is a new read of the graph: decide what a restricted caller gets from it.
"""

from __future__ import annotations

import pytest
from coa_control_plane.authorization import handler as authorizer

pytestmark = pytest.mark.unit

NS = "/namespaces/{namespaceId}"
VERTEX_READS = {f"{NS}/graph/class", f"{NS}/graph/object-property", f"{NS}/graph/datatype-property"}
NAME_READS = {f"{NS}/graph/search", f"{NS}/graph/ontology-overview", f"{NS}/graph/traverse", f"{NS}/schema"}


def test_the_reads_of_the_graph_are_these():
    mapped = {route for route in authorizer._PATH_MAPPING if "/graph/" in route or route.endswith("/schema")}

    assert mapped == VERTEX_READS | NAME_READS


@pytest.mark.parametrize("route", sorted(VERTEX_READS))
def test_a_vertex_lookup_is_a_read_the_restriction_flag_is_said_on(route):
    action, resource_type, _ = authorizer._map_request_to_cedar("GET", route, {"namespaceId": "ns"})

    assert (action, resource_type) == ("viewOntology", "Ontology")
    assert resource_type in authorizer._RESTRICTED_READ_RESOURCE_TYPES


@pytest.mark.parametrize(
    "method, route",
    [
        ("GET", f"{NS}/embeddings/by-ontology/{{ontologyId}}"),
        ("GET", f"{NS}/embeddings/by-entity/{{entityUri}}"),
        ("POST", f"{NS}/embeddings/search"),
        ("POST", f"{NS}/validate"),
        ("GET", f"{NS}/validate/jobs/{{jobId}}"),
        ("GET", f"{NS}/graph/schema"),
        ("GET", f"{NS}/graph/vertex"),
    ],
)
def test_the_engine_s_other_reads_are_refused_for_everybody(method, route):
    assert authorizer._map_request_to_cedar(method, route, {"namespaceId": "ns"})[0] == "denyAll"
