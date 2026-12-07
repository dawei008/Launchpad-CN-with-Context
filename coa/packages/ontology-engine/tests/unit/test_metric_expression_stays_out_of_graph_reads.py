# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""No ontology read hands a metric's expression to a caller whose grant restricts tables or columns.

A governed metric is a vertex of the namespace's graph: the metric service writes it
as an ``owl:Class`` in the governed-metrics graph, with its expression as the literal
of ``expressionDialects``. The expression is text a person wrote and can hold a value
of a column the caller's grant denies. The metric reads withhold it from a restricted
caller; the ontology reads see the same vertex.

Each read below is the real one, end to end: the API Gateway event, the proxy
function, the engine's route, the store's own SPARQL. Only Neptune is a stand-in: an
in-memory dataset that holds the triples as the metric service writes them and
answers the store's queries.
"""

from __future__ import annotations

import io
import json
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
import rdflib
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, URN_PREFIX, VOCAB_URI

pytestmark = pytest.mark.unit

NS = "11111111-1111-4111-8111-111111111111"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
OWL = "http://www.w3.org/2002/07/owl#"
COA_VOCAB = f"urn:{URN_PREFIX}:vocab#"

# A value of a denied column, written into an expression by the metric's author.
DENIED_VALUE = "FAKE-SSN-1001"
EXPRESSION = (
    f"SELECT SUM(amount) FROM sales.orders o JOIN sales.customers c ON c.id = o.cid WHERE c.ssn LIKE '{DENIED_VALUE}%'"
)
METRIC = f"urn:{URN_PREFIX}:{NS}:metric:paid_revenue"
ORDERS = "http://example.org/ontology#Orders"
STATUS = "http://example.org/ontology#Orders_status"
# A sampled value of a column, as an induced ontology carries it.
SAMPLED_VALUE = "refunded-in-dispute"

RESTRICTED = [{"columnRestricted": "true"}, {}, None, {"columnRestricted": ""}]
UNRESTRICTED = {"columnRestricted": "false"}
EVERYBODY = [*RESTRICTED, UNRESTRICTED]


def _literal(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _stored_graphs() -> rdflib.Dataset:
    """The namespace's graphs: the governed-metrics graph as the metric service writes it, and an induced one."""
    from coa_ontology.stores import neptune_db_graph as ndb

    dialects = json.dumps([{"dialect": "POSTGRESQL", "expression": EXPRESSION}])
    ai_context = json.dumps({"synonyms": ["paid sales"], "instructions": "Count paid orders only.", "examples": []})
    metric = [
        f"<{METRIC}> <{RDF}type> <{OWL}Class> .",
        f"<{METRIC}> <{RDFS}subClassOf> <{COA_VOCAB}GovernedMetric> .",
        f'<{METRIC}> <{RDFS}label> "paid_revenue" .',
        f'<{METRIC}> <{RDFS}comment> "Revenue of paid orders" .',
        f'<{METRIC}> <{COA_VOCAB}dataSourceId> "src-1" .',
        f'<{METRIC}> <{COA_VOCAB}sourceTable> "sales.orders" .',
        f"<{METRIC}> <{COA_VOCAB}expressionDialects> {_literal(dialects)} .",
        f"<{METRIC}> <{COA_VOCAB}aiContext> {_literal(ai_context)} .",
        f"<{METRIC}> <{COA_VOCAB}governedMetricFor> <{ORDERS}> .",
    ]
    induced = [
        f"<{ORDERS}> <{RDF}type> <{OWL}Class> .",
        f'<{ORDERS}> <{RDFS}label> "orders" .',
        f"<{STATUS}> <{RDF}type> <{OWL}DatatypeProperty> .",
        f"<{STATUS}> <{RDFS}domain> <{ORDERS}> .",
        f'<{STATUS}> <{RDFS}label> "status" .',
        f"<{STATUS}> <{VOCAB_URI}distinctValues> {_literal(SAMPLED_VALUE)} .",
    ]
    dataset = rdflib.Dataset()
    for ontology_id, triples in ((GOVERNED_METRICS_ONTOLOGY_ID, metric), ("http://example.org/ontology", induced)):
        dataset.graph(rdflib.URIRef(ndb._ontology_graph_uri(ontology_id, NS))).parse(
            data="\n".join(triples), format="nt"
        )
    return dataset


@pytest.fixture
def ask(monkeypatch):
    """Send one API Gateway event through the proxy function to the engine; returns the proxy's response."""
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")
    from coa_ontology import api_proxy_handler
    from coa_ontology.main import app
    from coa_ontology.stores import neptune_db_graph as ndb
    from fastapi.testclient import TestClient

    dataset = _stored_graphs()
    store = ndb.NeptuneDBGraphStore(namespace=NS)
    engine = TestClient(app)

    def neptune(query: str) -> dict:
        return json.loads(dataset.query(query).serialize(format="json"))

    def engine_call(request, timeout=None):
        url = urlsplit(request.full_url)
        answer = engine.request(request.get_method(), f"{url.path}?{url.query}")
        if answer.status_code >= 400:
            raise HTTPError(request.full_url, answer.status_code, "error", {}, io.BytesIO(answer.content))
        reply = io.BytesIO(answer.content)
        reply.status = answer.status_code
        return reply

    def _ask(read: str, authorizer: dict | None, **query: str) -> dict:
        event = {
            "httpMethod": "GET",
            "resource": "/namespaces/{namespaceId}/" + read,
            "pathParameters": {
                "namespaceId": NS,
                **({"ontologyId": query.pop("ontologyId")} if "ontologyId" in query else {}),
            },
            "queryStringParameters": query,
            "body": "",
        }
        if authorizer is not None:
            event["requestContext"] = {"authorizer": authorizer}
        return api_proxy_handler.handler(event, None)

    with (
        patch.object(ndb, "_sparql_query", neptune),
        patch("coa_ontology.catalog.routers.graph.label_preference_for", return_value=None),
        patch("coa_ontology.catalog.routers.graph.build_stores", return_value=(store, None)),
        patch("urllib.request.urlopen", engine_call),
    ):
        yield _ask


def _matches(q: str) -> list[str]:
    """The vertices the store's own search condition selects for ``q``."""
    from coa_ontology.stores import neptune_db_graph as ndb

    where = ndb.NeptuneDBGraphStore(namespace=NS)._search_where_clause(q, NS, None, None, None)
    rows = ndb._sparql_query(f"PREFIX rdfs: <{RDFS}>\nSELECT DISTINCT ?s WHERE {{ {where} }}")
    return sorted(row["s"]["value"] for row in rows["results"]["bindings"])


def test_the_search_condition_matches_a_name(ask):
    """So an empty answer to a guess at an expression, below, is a real one."""
    assert _matches("paid") == [METRIC] and _matches("stat") == [STATUS]


def _edges(response: dict) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {}
    for edge in json.loads(response["body"])["edges"]:
        edges.setdefault(edge["predicate_label"], []).append(edge["neighbor"]["label"])
    return edges


@pytest.mark.parametrize("authorizer", RESTRICTED, ids=str)
class TestARestrictedCallerLooksAtTheMetricVertex:
    def test_the_class_lookup_returns_the_metric_without_its_expression(self, ask, authorizer):
        """The read a restricted data steward makes from the console."""
        response = ask("graph/class", authorizer, uri=METRIC)

        assert response["statusCode"] == 200
        assert DENIED_VALUE not in response["body"]
        assert "SELECT" not in response["body"]
        edges = _edges(response)
        assert "expressionDialects" not in edges
        # The metric is still described: its name, what it means, what it is a metric of.
        body = json.loads(response["body"])
        assert body["labels"] == ["paid_revenue"] and body["comments"] == ["Revenue of paid orders"]
        assert edges["sourceTable"] == ["sales.orders"] and edges["governedMetricFor"] == ["orders"]

    @pytest.mark.parametrize("read", ["graph/object-property", "graph/datatype-property"])
    def test_the_other_two_lookups_do_not_answer_with_it_either(self, ask, authorizer, read):
        response = ask(read, authorizer, uri=METRIC)

        assert response["statusCode"] == 404
        assert DENIED_VALUE not in response["body"] and "SELECT" not in response["body"]

    def test_a_property_is_returned_without_its_sampled_values(self, ask, authorizer):
        response = ask("graph/datatype-property", authorizer, uri=STATUS)

        assert response["statusCode"] == 200
        assert SAMPLED_VALUE not in response["body"]
        assert _edges(response) == {"domain": ["orders"]}

    def test_the_class_a_metric_is_about_names_the_metric_and_nothing_more(self, ask, authorizer):
        response = ask("graph/class", authorizer, uri=ORDERS)

        assert response["statusCode"] == 200
        assert DENIED_VALUE not in response["body"] and SAMPLED_VALUE not in response["body"]
        assert _edges(response)["governedMetricFor"] == ["paid_revenue"]

    def test_the_governed_metrics_graph_cannot_be_downloaded(self, ask, authorizer):
        graph = GOVERNED_METRICS_ONTOLOGY_ID
        response = ask("ontologies/{ontologyId}/download", authorizer, ontologyId=graph)

        assert response["statusCode"] == 403


def test_a_caller_without_a_restriction_reads_the_expression(ask):
    response = ask("graph/class", UNRESTRICTED, uri=METRIC)

    assert response["statusCode"] == 200
    assert json.loads(_edges(response)["expressionDialects"][0]) == [
        {"dialect": "POSTGRESQL", "expression": EXPRESSION}
    ]


@pytest.mark.parametrize("authorizer", EVERYBODY, ids=str)
class TestTheReadsThatListWhatTheGraphHolds:
    """Search, the overview and the schema return names and descriptions: no literal of another predicate."""

    @pytest.mark.parametrize("q", ["*", "paid", "revenue"])
    def test_search_finds_the_metric_by_its_name_and_returns_no_expression(self, ask, authorizer, q):
        response = ask("graph/search", authorizer, q=q)

        assert response["statusCode"] == 200
        assert METRIC in [hit["uri"] for hit in json.loads(response["body"])["hits"]]
        assert DENIED_VALUE not in response["body"] and "SELECT" not in response["body"]
        assert SAMPLED_VALUE not in response["body"]

    @pytest.mark.parametrize("q", [DENIED_VALUE, "fake-ssn", "sum(amount)", "ssn like", SAMPLED_VALUE, "refunded"])
    def test_search_does_not_match_on_what_an_expression_or_a_sample_holds(self, ask, authorizer, q):
        """A match would tell the caller that some vertex holds the text it guessed."""
        response = ask("graph/search", authorizer, q=q)

        assert response["statusCode"] == 200
        assert json.loads(response["body"])["total_count"] == 0
        # The page itself is not compared: for a search without a match the stand-in
        # answers the page query with every vertex (it makes one group of no rows).
        # What the page and the count are both built on is asked instead.
        assert _matches(q) == []

    def test_the_overview_of_the_governed_metrics_graph_returns_no_expression(self, ask, authorizer):
        response = ask("graph/ontology-overview", authorizer, ontology_id=GOVERNED_METRICS_ONTOLOGY_ID)

        assert response["statusCode"] == 200
        assert METRIC in [cls["uri"] for cls in json.loads(response["body"])["classes"]]
        assert DENIED_VALUE not in response["body"] and "SELECT" not in response["body"]

    @pytest.mark.parametrize("read", ["schema", "graph/schema"])
    def test_the_schema_returns_no_expression_and_no_sampled_value(self, ask, authorizer, read):
        response = ask(read, authorizer, maxResults="500", includeProperties="true")

        assert response["statusCode"] == 200
        assert METRIC in [cls["uri"] for cls in json.loads(response["body"])["classes"]]
        assert DENIED_VALUE not in response["body"] and "SELECT" not in response["body"]
        assert SAMPLED_VALUE not in response["body"]
