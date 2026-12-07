# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Signed requests of the shared vector client, as they go on the wire.

The real opensearch-py client is built and only the socket is replaced, so
these tests see the method, URL, headers, signature and body of each request.

The request sequence and the search, count, bulk and delete bodies are the
ones the v0.3.11 client sent to OpenSearch Serverless; only the signing
service, the host and the index settings are the domain's.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_common.opensearch import AossVectorClient
from coa_common.opensearch import client as client_mod
from coa_common.opensearch import retry as retry_mod
from opensearch_capture import capture_signed_requests, expected_authorization

pytestmark = pytest.mark.unit

AOSS_ENDPOINT = "https://abc123def456.us-west-2.aoss.amazonaws.com"
AOSS_HOST = "abc123def456.us-west-2.aoss.amazonaws.com"


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch.object(retry_mod.time, "sleep", return_value=None):
        yield


def _run_every_operation(client: AossVectorClient) -> None:
    """One call of each request kind the shared client issues."""
    client.ensure_index("ont-ns1")
    client.index_document("ont-ns1", {"entity_uri": "urn:a", "embedding": [0.5, 0.25, 0.0, 1.0]})
    client.bulk_index("ont-ns1", [{"entity_uri": "urn:b", "embedding": [1.0, 0.0, 0.0, 0.0]}])
    client.knn_search("ont-ns1", [0.1, 0.2, 0.3, 0.4], top_k=3, filters=[{"term": {"ontology_id": "o1"}}])
    client.count("ont-ns1", filters=[{"exists": {"field": "data_source_id"}}])
    client.delete_by_term("ont-ns1", "entity_uri", "urn:a")
    client.delete_index("ont-ns1")


REQUESTS = [
    ("HEAD", "/ont-ns1"),
    ("PUT", "/ont-ns1"),
    ("GET", "/ont-ns1/_mapping"),
    ("POST", "/ont-ns1/_doc"),
    ("POST", "/_bulk"),
    ("POST", "/ont-ns1/_search"),
    ("POST", "/ont-ns1/_search"),
    ("POST", "/ont-ns1/_search"),
    ("POST", "/ont-ns1/_search"),
    ("HEAD", "/ont-ns1"),
]

UPSTREAM_CREATE_BODY = {
    "settings": {"index": {"knn": True}},
    "mappings": {
        "properties": {
            "entity_uri": {"type": "keyword"},
            "ontology_id": {"type": "keyword"},
            "entity_type": {"type": "keyword"},
            "embedding_type": {"type": "keyword"},
            "model_id": {"type": "keyword"},
            "namespace": {"type": "keyword"},
            "data_source_id": {"type": "keyword"},
            "query_backend": {"type": "keyword"},
            "text": {"type": "text"},
            "context_text": {"type": "text"},
            "context_value_spans": {"type": "text"},
            "embedding": {
                "type": "knn_vector",
                "dimension": 4,
                "method": {"name": "hnsw", "engine": "faiss", "space_type": "l2"},
            },
        }
    },
}


# ── The OpenSearch Service domain ───────────────────────────────────────────

DOMAIN_HOST = "vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn"
DOMAIN_ENDPOINT = f"https://{DOMAIN_HOST}"

DOMAIN_CREATE_BODY = {
    **UPSTREAM_CREATE_BODY,
    "settings": {"index": {"knn": True, "number_of_shards": 1, "auto_expand_replicas": "0-1"}},
}


class TestDomainRequests:
    """The domain in the VPC: SigV4 service ``es``."""

    def _capture(self, **client_kwargs):
        with capture_signed_requests(client_mod.boto3) as sent:
            _run_every_operation(
                AossVectorClient(endpoint=DOMAIN_ENDPOINT, region="cn-northwest-1", dimensions=4, **client_kwargs)
            )
        return sent

    def test_request_sequence(self):
        assert [r.summary() for r in self._capture()] == REQUESTS

    def test_every_request_goes_to_the_domain_host_on_443(self):
        for request in self._capture():
            assert request.url.startswith(f"https://{DOMAIN_HOST}:443/"), request.url

    def test_every_request_is_signed_for_es_in_the_client_region(self):
        for request in self._capture():
            assert request.signing_service == "es", request.summary()
            assert request.signing_region == "cn-northwest-1"

    def test_signature_is_the_one_botocore_computes_for_es(self):
        for request in self._capture():
            assert request.authorization == expected_authorization(request, "es", "cn-northwest-1"), request.summary()
            assert request.authorization != expected_authorization(request, "aoss", "cn-northwest-1")

    def test_create_index_body_carries_the_domain_settings(self):
        create = next(r for r in self._capture() if r.method == "PUT")
        assert create.json() == DOMAIN_CREATE_BODY

    def test_session_token_and_payload_hash_are_sent(self):
        for request in self._capture():
            assert request.headers["X-Amz-Security-Token"] == "TESTSESSIONTOKEN"
            assert request.headers["X-Amz-Date"] == "20260102T030405Z"
            assert "x-amz-content-sha256" in request.authorization

    def test_knn_search_body(self):
        search = next(r for r in self._capture() if r.method == "POST" and r.path.endswith("/_search"))
        assert search.json() == {
            "size": 3,
            "query": {
                "knn": {
                    "embedding": {
                        "vector": [0.1, 0.2, 0.3, 0.4],
                        "k": 3,
                        "filter": {"bool": {"filter": [{"term": {"ontology_id": "o1"}}]}},
                    }
                }
            },
        }

    def test_bulk_body_has_no_client_id(self):
        bulk = next(r for r in self._capture() if r.path.startswith("/_bulk"))
        lines = bulk.body.decode().strip().split("\n")
        assert lines[0] == '{"index":{"_index":"ont-ns1"}}'
        assert lines[1] == '{"entity_uri":"urn:b","embedding":[1.0,0.0,0.0,0.0]}'

    def test_no_variable_selects_another_signing_service(self, monkeypatch):
        """``VECTOR_STORE_BACKEND`` is not read: the signing service is always ``es``."""
        monkeypatch.setenv("VECTOR_STORE_BACKEND", "aoss")
        assert {r.signing_service for r in self._capture()} == {"es"}

    def test_serverless_endpoint_fails_at_construction(self):
        with (
            capture_signed_requests(client_mod.boto3) as sent,
            pytest.raises(ValueError, match="OpenSearch Serverless"),
        ):
            AossVectorClient(endpoint=AOSS_ENDPOINT, region="us-west-2")
        assert sent == []

    def test_proxy_transport_client_without_endpoint_is_not_checked(self):
        client = AossVectorClient(transport=lambda *_a: {"hits": {"hits": [], "total": {"value": 0}}})
        assert client.count("ont-ns1") == 0


class TestCapacityRejection:
    """A domain out of k-NN memory refuses vector writes with HTTP 400; say so."""

    BREAKER = {
        "type": "mapper_parsing_exception",
        "reason": "failed to parse field [embedding] of type [knn_vector] in document with id 'x'.",
        "caused_by": {
            "type": "knn_circuit_breaker_exception",
            "reason": "Parsing the created knn vector fields prior to indexing has failed as the circuit breaker "
            "triggered.",
        },
    }

    def _client(self, responder):
        return capture_signed_requests(client_mod.boto3, responder=responder), AossVectorClient(
            endpoint=DOMAIN_ENDPOINT, region="cn-northwest-1", dimensions=4
        )

    def test_single_write_raises_vector_capacity_error(self):
        from coa_common.opensearch import PartialIndexError, VectorCapacityError

        capture, client = self._client(lambda _r: (400, {"error": self.BREAKER, "status": 400}))
        with capture, pytest.raises(VectorCapacityError, match="out of k-NN memory") as excinfo:
            client.index_document("ont-ns1", {"embedding": [1.0, 0.0, 0.0, 0.0]})
        assert isinstance(excinfo.value, PartialIndexError)
        assert (excinfo.value.failed, excinfo.value.submitted) == (1, 1)

    def test_bulk_write_raises_vector_capacity_error_not_a_partial_success(self):
        from coa_common.opensearch import VectorCapacityError

        def _responder(request):
            lines = [line for line in request.body.decode().split("\n") if line]
            items = [{"index": {"_index": "ont-ns1", "status": 400, "error": self.BREAKER}} for _ in lines[::2]]
            return 200, {"errors": True, "items": items}

        capture, client = self._client(_responder)
        with capture, pytest.raises(VectorCapacityError) as excinfo:
            client.bulk_index("ont-ns1", [{"embedding": [1.0, 0.0, 0.0, 0.0]} for _ in range(3)])
        assert (excinfo.value.failed, excinfo.value.submitted) == (3, 3)

    def test_other_400s_are_unchanged(self):
        from coa_common.opensearch import VectorCapacityError
        from opensearchpy.exceptions import RequestError

        other = {"type": "mapper_parsing_exception", "reason": "failed to parse field [x]"}
        capture, client = self._client(lambda _r: (400, {"error": other, "status": 400}))
        with capture, pytest.raises(RequestError) as excinfo:
            client.index_document("ont-ns1", {"x": 1})
        assert not isinstance(excinfo.value, VectorCapacityError)


class TestBuildIndexMapping:
    def test_mapping(self):
        assert client_mod.build_index_mapping(4) == DOMAIN_CREATE_BODY

    def test_method_less_fallback_keeps_the_settings(self):
        body = client_mod.build_index_mapping(4, method=False)
        assert "method" not in body["mappings"]["properties"]["embedding"]
        assert body["settings"] == DOMAIN_CREATE_BODY["settings"]
