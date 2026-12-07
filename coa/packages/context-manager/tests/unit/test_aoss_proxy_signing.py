# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Signed requests of the search-proxy Lambda, as they go on the wire.

The Lambda builds its own opensearch-py client. These tests load the handler
module with a given environment, replace only the socket, and check the
signature of what it sends.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parents[4]
_LAMBDA_INDEX = Path(__file__).parents[2] / "lambda" / "aoss-search-proxy" / "index.py"
# The capture helper lives with the shared client's tests.
sys.path.insert(0, str(_REPO_ROOT / "libs" / "common" / "tests" / "unit"))

from opensearch_capture import capture_signed_requests, expected_authorization  # noqa: E402

pytestmark = pytest.mark.unit

AOSS_HOST = "abc123def456.us-west-2.aoss.amazonaws.com"
KNN_BODY = {"query": {"knn": {"embedding": {"vector": [0.1, 0.2], "k": 5}}}, "size": 5}


def _load_proxy(monkeypatch, *, endpoint: str, region: str):
    """Import the handler module fresh, as a Lambda cold start with this environment would."""
    monkeypatch.setenv("OPENSEARCH_ENDPOINT", endpoint)
    monkeypatch.setenv("AWS_REGION", region)
    # No variable selects a backend: the handler must not read this one.
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "aoss")
    spec = importlib.util.spec_from_file_location("aoss_search_proxy_under_test", _LAMBDA_INDEX)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── The OpenSearch Service domain ───────────────────────────────────────────

DOMAIN_HOST = "vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn"


class TestDomainRequests:
    def _search(self, monkeypatch):
        proxy = _load_proxy(monkeypatch, endpoint=f"https://{DOMAIN_HOST}", region="cn-northwest-1")
        with capture_signed_requests(proxy.boto3) as sent:
            result = proxy.handler({"action": "search", "index": "ont-ns1", "body": dict(KNN_BODY)}, None)
        assert result["statusCode"] == 200
        return sent

    def test_search_is_one_post_to_the_domain_host(self, monkeypatch):
        sent = self._search(monkeypatch)
        assert [r.summary() for r in sent] == [("POST", "/ont-ns1/_search")]
        assert sent[0].url == f"https://{DOMAIN_HOST}:443/ont-ns1/_search"
        assert sent[0].json() == KNN_BODY

    def test_search_is_signed_for_es(self, monkeypatch):
        (request,) = self._search(monkeypatch)
        assert request.signing_service == "es"
        assert request.signing_region == "cn-northwest-1"
        assert request.authorization == expected_authorization(request, "es", "cn-northwest-1")

    def test_health_check_returns_the_cluster_info(self, monkeypatch):
        proxy = _load_proxy(monkeypatch, endpoint=f"https://{DOMAIN_HOST}", region="cn-northwest-1")
        with capture_signed_requests(proxy.boto3) as sent:
            result = proxy.handler({"action": "health_check"}, None)
        assert result["statusCode"] == 200
        assert [r.summary() for r in sent] == [("GET", "/")]
        assert sent[0].signing_service == "es"

    def test_serverless_endpoint_fails_at_cold_start(self, monkeypatch):
        with pytest.raises(ValueError, match="OpenSearch Serverless"):
            _load_proxy(monkeypatch, endpoint=f"https://{AOSS_HOST}", region="us-west-2")


class TestProxyAndSharedClientDoNotDrift:
    """The Lambda has its own client; it must sign exactly as the shared client does.

    The same search goes through both and must come out as
    the same method, URL, body and signature. Fails if either side stops
    taking the signing service or the host from ``coa_common.vector_store``.
    """

    def test_same_search_same_signed_request(self, monkeypatch):
        host, region = DOMAIN_HOST, "cn-northwest-1"
        from coa_common.opensearch import AossVectorClient
        from coa_common.opensearch import client as client_mod

        proxy = _load_proxy(monkeypatch, endpoint=f"https://{host}", region=region)
        with capture_signed_requests(proxy.boto3) as via_proxy:
            proxy.handler({"action": "search", "index": "ont-ns1", "body": dict(KNN_BODY)}, None)

        with capture_signed_requests(client_mod.boto3) as via_client:
            AossVectorClient(endpoint=f"https://{host}", region=region).search_raw("ont-ns1", dict(KNN_BODY))

        (ours,), (theirs,) = via_proxy, via_client
        assert (ours.method, ours.url, ours.body) == (theirs.method, theirs.url, theirs.body)
        assert ours.signing_service == theirs.signing_service
        assert ours.authorization == theirs.authorization
