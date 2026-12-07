# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""/system-health and the vector store.

The store is an OpenSearch Service domain. The ``opensearchserverless`` API
does not exist in the region, so it must never be called; the handler probes
the domain itself.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

DOMAIN_ENDPOINT = "https://vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn"
EVENT = {"httpMethod": "GET", "resource": "/system-health"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")
    monkeypatch.setenv("SOURCES_TABLE", "")
    monkeypatch.setenv("NEPTUNE_ENDPOINT", "")


@pytest.fixture()
def mod():
    from coa_ontology import api_proxy_handler

    return api_proxy_handler


@pytest.fixture(autouse=True)
def _no_readiness_call(mod):
    """The /readiness probe of the same endpoint is not under test; keep it off the network."""
    with patch.object(mod.urllib_request, "urlopen", side_effect=OSError("readiness not under test")):
        yield


def _health(mod) -> dict:
    result = mod.handler(EVENT, None)
    assert result["statusCode"] == 200
    return json.loads(result["body"])


class TestDomain:
    @pytest.fixture(autouse=True)
    def _domain_endpoint(self, monkeypatch):
        monkeypatch.setenv("OPENSEARCH_ENDPOINT", DOMAIN_ENDPOINT)

    @patch("coa_ontology.api_proxy_handler.resolve_region", return_value="cn-northwest-1")
    def test_probes_the_domain_and_never_the_serverless_api(self, _region, mod):
        services: list[str] = []

        def _client(service, **_kwargs):
            services.append(service)
            return MagicMock()

        with (
            patch("boto3.client", side_effect=_client),
            patch("coa_common.vector_store._domain_cluster_status", return_value="green") as probe,
        ):
            body = _health(mod)

        assert body["opensearch"] == "ok"
        assert "opensearchserverless" not in services
        host, region, _credentials = probe.call_args.args
        assert host == DOMAIN_ENDPOINT.removeprefix("https://")
        assert region == "cn-northwest-1"

    @patch("coa_ontology.api_proxy_handler.resolve_region", return_value="cn-northwest-1")
    def test_red_cluster_is_reported_without_details(self, _region, mod):
        with patch("coa_common.vector_store._domain_cluster_status", return_value="red"):
            assert _health(mod)["opensearch"] == "cluster_status: red"

    @patch("coa_ontology.api_proxy_handler.resolve_region", return_value="cn-northwest-1")
    def test_probe_failure_is_opaque(self, _region, mod):
        """A timeout or a 403 must not put the domain host in the response."""
        failure = OSError(f"403 Forbidden for {DOMAIN_ENDPOINT}/_cluster/health")
        with patch("coa_common.vector_store._domain_cluster_status", side_effect=failure):
            result = mod.handler(EVENT, None)
        assert json.loads(result["body"])["opensearch"] == "error"
        assert "vpc-coa-dev-vectors" not in result["body"]
