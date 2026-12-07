# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A proposal's validation and inference jobs hand no sampled column value to a restricted caller.

Two jobs read a proposal's Turtle, which holds the values a scan sampled
(``distinctValues`` of a property):

* validation runs SHACL shapes over it, and the caller may send its own shapes.
  A shape that targets ``distinctValues`` would make the report quote every value. The
  values are data, not ontology: they are taken out before any validator runs,
  for every caller;
* constraint inference gives it to a model. When the model's answer has the wrong
  shape the job fails with an error that quotes the answer. A restricted caller
  is given the job without that text.

The routes' workers, pyshacl, the inference function and the proxy are the real
ones; the store, the model and the hop from the proxy to the engine are stand-ins.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import VOCAB_URI

pytestmark = pytest.mark.unit

NS = "11111111-1111-4111-8111-111111111111"
VALUES = ("gold-7731", "vip-9942")
TURTLE = f"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix coa: <{VOCAB_URI}> .
@prefix ex: <http://example.org/ontology#> .
ex:Customers a owl:Class ; rdfs:label "customers" .
ex:Customers_tier a owl:DatatypeProperty ; rdfs:domain ex:Customers ; rdfs:label "tier" ;
    coa:distinctValues "{VALUES[0]}", "{VALUES[1]}" .
"""
# The caller's own shapes: every sampled value violates the first, every label the second.
SHAPES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix coa: <{VOCAB_URI}> .
[] a sh:NodeShape ; sh:targetSubjectsOf coa:distinctValues ;
   sh:property [ sh:path coa:distinctValues ; sh:maxLength 0 ] .
[] a sh:NodeShape ; sh:targetSubjectsOf rdfs:label ;
   sh:property [ sh:path rdfs:label ; sh:maxLength 0 ] .
"""
VALIDATE_JOB_READ = "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}"
INFER_JOB_READ = "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")


def _through_the_proxy(resource: str, engine_answer: dict, authorizer: dict | None) -> dict:
    """What the caller is answered: the real proxy handler over the engine's answer."""
    from coa_ontology import api_proxy_handler

    event = {
        "httpMethod": "GET",
        "resource": resource,
        "pathParameters": {"namespaceId": NS, "proposalId": "p-1", "jobId": "j-1"},
        "queryStringParameters": None,
        "body": "",
        "requestContext": {"authorizer": authorizer or {}},
    }
    answer = MagicMock()
    answer.status = 200
    answer.read.return_value = json.dumps(engine_answer, default=str).encode()
    answer.__enter__ = MagicMock(return_value=answer)
    answer.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=answer):
        return api_proxy_handler.handler(event, None)


def _validated(monkeypatch) -> dict:
    """The validation job of a proposal whose Turtle holds sampled values, run with the caller's shapes."""
    from coa_ontology import proposals

    monkeypatch.setattr(proposals, "_persist_async_job", lambda *args, **kwargs: None)
    body = proposals.ValidateProposalRequest(tiers=["tier1_blocking"], shacl_shapes_turtle=SHAPES)
    job = {"job_id": "j-1", "proposal_id": "p-1", "status": "pending", "created_at": "t", "report": None}
    monkeypatch.setitem(proposals._validation_jobs, "j-1", job)
    proposals._run_proposal_validation("j-1", TURTLE, body, "p-1", NS)
    return proposals.get_proposal_validation_job("p-1", "j-1", namespace=NS)


class TestTheValidationJob:
    @pytest.mark.parametrize("authorizer", [{"columnRestricted": "true"}, {"columnRestricted": "false"}, {}], ids=str)
    def test_the_report_quotes_no_sampled_value_whatever_the_shapes(self, monkeypatch, authorizer):
        job = _validated(monkeypatch)
        assert job["status"] == "completed", job

        response = _through_the_proxy(VALIDATE_JOB_READ, job, authorizer)

        assert response["statusCode"] == 200
        assert not [value for value in VALUES if value in response["body"]]

    def test_the_callers_shapes_still_run_over_the_ontology_itself(self, monkeypatch):
        """The contrast: the second shape is violated by the labels, and the report says so."""
        job = _validated(monkeypatch)

        text = json.dumps(job["report"], default=str)
        assert job["report"]["passed"] is False
        assert "customers" in text and "tier" in text


def _inferred(monkeypatch, answer: list) -> dict:
    """The inference job of the same proposal, the model answering ``answer``."""
    from coa_ontology import proposals
    from coa_ontology.validation.shapes import nl_generator

    model = MagicMock()
    model.invoke.return_value = MagicMock(result=answer)
    monkeypatch.setattr(nl_generator, "OpenAICompatChatClient", lambda **_kwargs: model)
    monkeypatch.setattr(proposals, "_persist_async_job", lambda *args, **kwargs: None)
    job = {"job_id": "j-1", "proposal_id": "p-1", "status": "pending", "result": None, "error": None}
    monkeypatch.setitem(proposals._infer_jobs, "j-1", job)
    proposals._run_infer_constraints("j-1", TURTLE, None, "p-1", NS)
    return proposals.get_infer_constraints_job("p-1", "j-1", namespace=NS)


# The model copied the values it read into ``params``, as a list where a mapping is expected.
MISSHAPEN = [
    {
        "class_name": "Customers",
        "class_uri": "http://example.org/ontology#Customers",
        "constraints": [
            {
                "property_path": "http://example.org/ontology#Customers_tier",
                "property_name": "tier",
                "constraint_type": "enum",
                "params": list(VALUES),
                "description": "one of the known tiers",
            }
        ],
    }
]


class TestAFailedInferenceJob:
    @pytest.mark.parametrize("authorizer", [{"columnRestricted": "true"}, {}, {"columnRestricted": ""}], ids=str)
    def test_a_restricted_caller_is_told_it_failed_and_not_what_the_model_wrote(self, monkeypatch, authorizer):
        job = _inferred(monkeypatch, MISSHAPEN)
        assert job["status"] == "failed" and VALUES[0] in job["error"], "the fixture no longer shows the case"

        response = _through_the_proxy(INFER_JOB_READ, job, authorizer)

        body = json.loads(response["body"])
        assert response["statusCode"] == 200
        assert not [value for value in VALUES if value in response["body"]]
        assert body["status"] == "failed" and body["error"]  # the poll ends, and says it failed

    def test_a_caller_without_a_restriction_gets_the_error_as_it_is(self, monkeypatch):
        job = _inferred(monkeypatch, MISSHAPEN)

        response = _through_the_proxy(INFER_JOB_READ, job, {"columnRestricted": "false"})

        assert json.loads(response["body"])["error"] == job["error"]
