# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ontology reads return no sampled column value to a caller whose grant denies a column.

An induced ontology carries the values a scan sampled (``distinctValues`` of a
property). ``viewOntology`` is a right to see names. Three places could hand a
caller with a ``columnDenylist`` on the data domain the sampled values of a denied
column: a property's lookup, the downloaded Turtle, and the Turtle of a proposal.
The authorizer says whether the caller is restricted (``columnRestricted``: a
denied column, or a table list); not said counts as restricted.

A fourth place holds them at one remove. Constraint inference hands the Turtle,
sampled values included, to a model that is asked for "enum" constraints, and
what the model writes is kept with the proposal: its constraints, and the result
of the inference job.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

NS = "11111111-1111-4111-8111-111111111111"
VALUES_PREDICATE = "https://vocab.example/coa#distinctValues"

PROPERTY = {
    "uri": "http://example.org/ontology#Customers_tier",
    "kind": "datatype-property",
    "namespace": NS,
    "labels": ["tier"],
    "edges": [
        {"predicate": "http://www.w3.org/2000/01/rdf-schema#domain", "predicate_label": "domain", "neighbor": {}},
        {"predicate": VALUES_PREDICATE, "predicate_label": "distinctValues", "neighbor": {"label": "gold"}},
        {"predicate": VALUES_PREDICATE, "predicate_label": "distinctValues", "neighbor": {"label": "vip"}},
    ],
}
# What constraint inference keeps: an "enum" constraint whose values the model read in the Turtle.
CONSTRAINTS = {
    "classes": [
        {
            "class_uri": "http://example.org/ontology#Customers",
            "class_name": "Customers",
            "constraints": [
                {
                    "property_path": "http://example.org/ontology#Customers_tier",
                    "property_name": "tier",
                    "constraint_type": "enum",
                    "params": {"values": ["gold", "vip"]},
                    "source": "llm_inferred",
                    "description": "tier must be one of gold, vip",
                }
            ],
        }
    ]
}
PROPOSAL = {
    "proposal_id": "p-1",
    "status": "pending",
    "ontology_url": "https://bucket.example/proposal.ttl?signed",
    "r2rml_url": "https://bucket.example/proposal.r2rml?signed",
    "matches_url": None,
    "constraints_url": "https://bucket.example/proposal.constraints.json?signed",
    # A proposal whose constraints are not kept beside it carries them here.
    "metadata": {"constraint_config": CONSTRAINTS, "source_type": "structured"},
}
DOWNLOAD = {"download_url": "https://bucket.example/ontology.ttl?signed"}
INFER_JOB = {
    "job_id": "j-1",
    "proposal_id": "p-1",
    "status": "completed",
    "result": {"inferred_constraints": CONSTRAINTS},
    "error": None,
}
INFER_JOB_READ = "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}"
# The list holds the stored items: a proposal with its constraints inline, and one without metadata.
PROPOSAL_LIST = {
    "proposals": [
        {"proposal_id": "p-1", "status": "pending", "metadata": {"constraint_config": CONSTRAINTS, "tables": 3}},
        {"proposal_id": "p-2", "status": "accepted"},
    ],
    "nextToken": "t-2",
}
PROPOSAL_LIST_READ = "/namespaces/{namespaceId}/proposals"
# An induction that failed on what the model answered: the exception quotes the answer.
INDUCE_JOB = {
    "job_id": "j-1",
    "status": "failed",
    "proposal_id": None,
    "report": {"classes": 3},
    "error": "ValidationError: enum values ['gold', 'vip'] are not a list of constraints",
}
INDUCE_JOB_READ = "/namespaces/{namespaceId}/induce/jobs/{jobId}"

READS = {
    "/namespaces/{namespaceId}/graph/datatype-property": PROPERTY,
    "/namespaces/{namespaceId}/graph/object-property": PROPERTY,
    "/namespaces/{namespaceId}/graph/class": PROPERTY,
    "/namespaces/{namespaceId}/proposals/{proposalId}": PROPOSAL,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download": DOWNLOAD,
    INFER_JOB_READ: INFER_JOB,
    PROPOSAL_LIST_READ: PROPOSAL_LIST,
    INDUCE_JOB_READ: INDUCE_JOB,
}
# What the authorizer may have said. Only an explicit "false" is "not restricted".
RESTRICTED = [{"columnRestricted": "true"}, {}, None, {"columnRestricted": ""}, {"columnRestricted": "no"}]
UNRESTRICTED = [{"columnRestricted": "false"}, {"columnRestricted": "False"}]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")


def _ask(resource: str, authorizer: dict | None, *, backend: object = None, method: str = "GET"):
    from coa_ontology import api_proxy_handler

    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS, "proposalId": "p-1", "ontologyId": "o-1", "jobId": "j-1"},
        "queryStringParameters": {"uri": PROPERTY["uri"]},
        "body": "",
    }
    if authorizer is not None:
        event["requestContext"] = {"authorizer": authorizer}
    answer = MagicMock()
    answer.status = 200
    answer.read.return_value = json.dumps(READS[resource] if backend is None else backend).encode()
    answer.__enter__ = MagicMock(return_value=answer)
    answer.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=answer) as backend_call:
        response = api_proxy_handler.handler(event, None)
    return response, backend_call


@pytest.mark.parametrize("authorizer", RESTRICTED, ids=str)
class TestACallerWithAColumnRestriction:
    @pytest.mark.parametrize("resource", [r for r in READS if "/graph/" in r])
    def test_a_property_is_returned_without_its_value_literals(self, resource, authorizer):
        response, _ = _ask(resource, authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert [edge["predicate_label"] for edge in body["edges"]] == ["domain"]
        assert "gold" not in response["body"] and "vip" not in response["body"]
        assert body["labels"] == ["tier"]  # the property itself is still described

    def test_the_turtle_cannot_be_downloaded(self, authorizer):
        response, backend_call = _ask("/namespaces/{namespaceId}/ontologies/{ontologyId}/download", authorizer)

        assert response["statusCode"] == 403
        assert "signed" not in response["body"]
        backend_call.assert_not_called()  # no file is written, no address signed

    def test_a_proposal_is_returned_without_the_address_of_its_turtle(self, authorizer):
        response, _ = _ask("/namespaces/{namespaceId}/proposals/{proposalId}", authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert body["ontology_url"] is None
        assert "proposal.ttl" not in response["body"]
        assert body["r2rml_url"] == PROPOSAL["r2rml_url"]  # the mapping holds no value

    def test_a_proposal_is_returned_without_its_constraints(self, authorizer):
        """The address of the constraints kept beside it, and the copy a proposal carries inline."""
        response, _ = _ask("/namespaces/{namespaceId}/proposals/{proposalId}", authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert body["constraints_url"] is None
        assert "constraint_config" not in body["metadata"]
        assert "gold" not in response["body"] and "vip" not in response["body"]
        assert "proposal.constraints" not in response["body"]
        assert body["status"] == "pending" and body["metadata"]["source_type"] == "structured"

    def test_the_list_of_proposals_is_returned_without_their_constraints(self, authorizer):
        """The same stored item as the single read: a proposal that carries its constraints inline."""
        response, _ = _ask(PROPOSAL_LIST_READ, authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert "gold" not in response["body"] and "vip" not in response["body"]
        assert [item["proposal_id"] for item in body["proposals"]] == ["p-1", "p-2"]
        assert body["proposals"][0]["metadata"] == {"tables": 3} and body["nextToken"] == "t-2"

    def test_a_list_that_is_not_one_is_not_passed_on(self, authorizer):
        response, _ = _ask(PROPOSAL_LIST_READ, authorizer, backend={"proposals": {"p-1": CONSTRAINTS}})

        assert response["statusCode"] == 502
        assert "gold" not in response["body"]

    def test_an_inference_job_is_returned_without_what_it_inferred(self, authorizer):
        response, _ = _ask(INFER_JOB_READ, authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert body["result"] is None
        assert "gold" not in response["body"] and "vip" not in response["body"]
        assert body["status"] == "completed" and body["job_id"] == "j-1"  # the poll still ends

    def test_an_induction_job_is_returned_without_the_text_of_its_failure(self, authorizer):
        response, _ = _ask(INDUCE_JOB_READ, authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert "gold" not in response["body"] and "vip" not in response["body"]
        assert body["error"] and body["status"] == "failed" and body["report"] == {"classes": 3}  # the poll still ends

    @pytest.mark.parametrize("resource", [r for r in READS if not r.endswith("/download")])
    def test_an_answer_that_cannot_be_cut_is_not_passed_on(self, resource, authorizer):
        response, _ = _ask(resource, authorizer, backend=["gold", "vip"])

        assert response["statusCode"] == 502
        assert "gold" not in response["body"]


@pytest.mark.parametrize("authorizer", UNRESTRICTED, ids=str)
@pytest.mark.parametrize("resource", sorted(READS))
def test_a_caller_without_one_gets_the_answer_as_it_is(resource, authorizer):
    response, _ = _ask(resource, authorizer)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == READS[resource]


def test_other_reads_and_every_write_are_not_touched():
    from coa_ontology import api_proxy_handler

    response, _ = _ask("/namespaces/{namespaceId}/proposals/{proposalId}", {"columnRestricted": "true"}, method="PUT")
    assert json.loads(response["body"]) == PROPOSAL
    # The reads that carry sampled values are these eight; a new one must be added on purpose.
    assert set(READS) == api_proxy_handler._SAMPLED_VALUE_READS


class TestWhyTheConstraintsAreWithheld:
    """Constraint inference is the real function; only the model is a stand-in, one that copies what it was shown."""

    TURTLE = """
    @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    @prefix coa: <https://vocab.example/coa#> .
    @prefix ex: <http://example.org/ontology#> .
    ex:Customers a owl:Class ; rdfs:label "customers" .
    ex:Customers_tier a owl:DatatypeProperty ; rdfs:domain ex:Customers ; rdfs:label "tier" ;
        coa:distinctValues "gold", "vip" .
    """

    def test_the_model_is_given_the_sampled_values_and_what_it_writes_is_kept(self):
        import re

        from coa_ontology.validation.shapes.nl_generator import infer_constraints_from_ontology

        shown: list[str] = []

        def invoke(system_prompt: str, user_prompt: str, max_tokens: int = 4096):
            shown.append(user_prompt)
            values = re.findall(r'"(gold|vip)"', user_prompt)
            answer = MagicMock()
            answer.result = [
                {
                    "class_name": "Customers",
                    "class_uri": "http://example.org/ontology#Customers",
                    "constraints": [
                        {
                            "property_path": "http://example.org/ontology#Customers_tier",
                            "property_name": "tier",
                            "constraint_type": "enum",
                            "params": {"values": values},
                            "description": "tier must be one of " + ", ".join(values),
                        }
                    ],
                }
            ]
            return answer

        client = MagicMock()
        client.invoke.side_effect = invoke

        config = infer_constraints_from_ontology(self.TURTLE, client=client)

        assert "gold" in shown[0] and "vip" in shown[0]
        assert sorted(config.classes[0].constraints[0].params["values"]) == ["gold", "vip"]
