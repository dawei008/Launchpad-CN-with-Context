# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the vector store facts and the health probe (coa_common.vector_store)."""

from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from coa_common.vector_store import (
    endpoint_host,
    graphrag_index_body,
    index_dimensions,
    index_settings,
    signing_service,
    vector_store_status,
)
from opensearch_capture import FIXED_NOW, TEST_CREDENTIALS, SentRequest, expected_authorization

pytestmark = pytest.mark.unit

AOSS_HOST = "abc123def456.us-west-2.aoss.amazonaws.com"
AOSS_ON_AWS_HOST = "abc123def456.aoss.us-west-2.on.aws"
DOMAIN_HOST_CN = "vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn"
DOMAIN_HOST = "vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.us-west-2.es.amazonaws.com"


class TestSigningService:
    def test_the_domain_signs_for_es(self):
        assert signing_service() == "es"

    def test_no_variable_selects_another_service(self, monkeypatch):
        """``VECTOR_STORE_BACKEND`` is not read: the signing service is always ``es``."""
        monkeypatch.setenv("VECTOR_STORE_BACKEND", "aoss")
        assert signing_service() == "es"


class TestEndpointHost:
    @pytest.mark.parametrize(
        ("endpoint", "host"),
        [
            (f"https://{DOMAIN_HOST_CN}", DOMAIN_HOST_CN),
            (f"https://{DOMAIN_HOST_CN}/", DOMAIN_HOST_CN),
            (DOMAIN_HOST_CN, DOMAIN_HOST_CN),
            (f"http://{DOMAIN_HOST}", DOMAIN_HOST),
        ],
    )
    def test_vpc_domain_endpoint(self, endpoint, host):
        assert endpoint_host(endpoint) == host

    @pytest.mark.parametrize("endpoint", [f"https://{AOSS_HOST}", AOSS_ON_AWS_HOST])
    def test_a_serverless_host_is_refused(self, endpoint):
        with pytest.raises(ValueError, match="OpenSearch Serverless"):
            endpoint_host(endpoint)

    def test_a_host_of_neither_kind_passes(self):
        assert endpoint_host("https://search.internal.example") == "search.internal.example"


class TestIndexSettings:
    def test_one_shard_and_auto_expanding_replicas(self):
        assert index_settings() == {"index": {"knn": True, "number_of_shards": 1, "auto_expand_replicas": "0-1"}}

    def test_returns_a_fresh_dict_each_time(self):
        first = index_settings()
        first["index"]["knn"] = False
        assert index_settings()["index"]["knn"] is True


class TestGraphragIndexBody:
    def test_body_names_the_engine_and_the_domain_settings(self):
        assert graphrag_index_body(1024) == {
            "settings": {"index": {"knn": True, "number_of_shards": 1, "auto_expand_replicas": "0-1"}},
            "mappings": {
                "properties": {
                    "embedding": {
                        "type": "knn_vector",
                        "dimension": 1024,
                        "method": {"name": "hnsw", "engine": "faiss", "space_type": "l2"},
                    }
                }
            },
        }


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._payload = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class TestStatus:
    """A signed data-plane probe of the domain; no control-plane client is created."""

    def _probe(self, cluster_status: str = "green"):
        calls: list = []

        def _urlopen(request, timeout=None):
            calls.append((request, timeout))
            return _FakeHttpResponse({"cluster_name": "c", "status": cluster_status})

        session = MagicMock()
        session.get_credentials.return_value = TEST_CREDENTIALS
        with (
            patch("boto3.client", side_effect=AssertionError("no control-plane client on a domain")),
            patch("boto3.Session", return_value=session),
            patch("urllib.request.urlopen", _urlopen),
            patch("botocore.auth.get_current_datetime", return_value=FIXED_NOW),
        ):
            result = vector_store_status(f"https://{DOMAIN_HOST_CN}", "cn-northwest-1")
        return result, calls

    @pytest.mark.parametrize("colour", ["green", "yellow"])
    def test_green_and_yellow_are_ok(self, colour):
        result, _calls = self._probe(colour)
        assert result == "ok"

    def test_red_is_reported(self):
        result, _calls = self._probe("red")
        assert result == "cluster_status: red"

    def test_probe_is_one_get_of_cluster_health_with_a_short_timeout(self):
        _result, calls = self._probe()
        ((request, timeout),) = calls
        assert request.get_method() == "GET"
        assert request.full_url == f"https://{DOMAIN_HOST_CN}/_cluster/health"
        assert timeout == 10

    def test_probe_is_signed_for_es(self):
        _result, calls = self._probe()
        ((request, _timeout),) = calls
        sent = SentRequest(method="GET", url=request.full_url, headers=dict(request.header_items()), body=b"")
        assert sent.signing_service == "es"
        assert sent.signing_region == "cn-northwest-1"
        assert sent.authorization == expected_authorization(sent, "es", "cn-northwest-1")

    def test_missing_credentials_raise(self):
        session = MagicMock()
        session.get_credentials.return_value = None
        with patch("boto3.Session", return_value=session), pytest.raises(RuntimeError, match="credentials"):
            vector_store_status(f"https://{DOMAIN_HOST_CN}", "cn-northwest-1")

    def test_unreachable_domain_propagates_to_the_caller(self):
        session = MagicMock()
        session.get_credentials.return_value = TEST_CREDENTIALS
        with (
            patch("boto3.Session", return_value=session),
            patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")),
            pytest.raises(TimeoutError),
        ):
            vector_store_status(f"https://{DOMAIN_HOST_CN}", "cn-northwest-1")


class TestImportsWithoutOpensearchPy:
    """The ontology API-proxy Lambda bundles coa_common but not opensearch-py."""

    def test_module_imports_when_opensearchpy_is_absent(self):
        code = (
            "import sys\n"
            "class _Block:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'opensearchpy' or name.startswith('opensearchpy.'):\n"
            "            raise ModuleNotFoundError(name)\n"
            "sys.meta_path.insert(0, _Block())\n"
            "from coa_common.vector_store import signing_service, vector_store_status\n"
            "assert signing_service() == 'es'\n"
            "assert 'opensearchpy' not in sys.modules\n"
            "print('imported')\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "imported"


class TestIndexDimensions:
    """One rule: BEDROCK_EMBED_DIMENSIONS, else OSS_DIMENSIONS, else 1024; a set value must be valid."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        monkeypatch.delenv("BEDROCK_EMBED_DIMENSIONS", raising=False)
        monkeypatch.delenv("OSS_DIMENSIONS", raising=False)

    def test_defaults_to_1024_when_neither_is_set(self):
        assert index_dimensions() == 1024

    def test_reads_the_embedder_key(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
        assert index_dimensions() == 512

    def test_the_embedder_key_wins_over_the_older_variable(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
        monkeypatch.setenv("OSS_DIMENSIONS", "256")
        assert index_dimensions() == 512

    def test_older_variable_is_used_when_the_key_is_not_set(self, monkeypatch):
        monkeypatch.setenv("OSS_DIMENSIONS", "256")
        assert index_dimensions() == 256

    def test_surrounding_whitespace_is_tolerated(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", " 768 ")
        assert index_dimensions() == 768

    @pytest.mark.parametrize("bad", ["", "  ", "abc", "10.5", "0", "-5"])
    def test_an_invalid_key_raises_and_never_falls_through(self, monkeypatch, bad):
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", bad)
        monkeypatch.setenv("OSS_DIMENSIONS", "256")  # a valid next source must not rescue it
        with pytest.raises(ValueError, match="BEDROCK_EMBED_DIMENSIONS"):
            index_dimensions()

    @pytest.mark.parametrize("bad", ["", "  ", "abc", "10.5", "0", "-5"])
    def test_an_invalid_older_variable_raises_instead_of_defaulting(self, monkeypatch, bad):
        monkeypatch.setenv("OSS_DIMENSIONS", bad)
        with pytest.raises(ValueError, match="OSS_DIMENSIONS"):
            index_dimensions()

    def test_a_valid_key_hides_an_invalid_older_variable(self, monkeypatch):
        """The first source that is set decides; the next one is not consulted."""
        monkeypatch.setenv("BEDROCK_EMBED_DIMENSIONS", "512")
        monkeypatch.setenv("OSS_DIMENSIONS", "abc")
        assert index_dimensions() == 512
