# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the graphrag-toolkit signer patch (coa_common.opensearch.graphrag_signing).

The happy-path tests run against the installed graphrag-lexical-graph, so they
also prove the guard accepts the pinned version. Nothing is sent: the urllib3
pool is replaced and the request the toolkit's client would send is captured.
"""

from __future__ import annotations

import asyncio
import logging
import types
from unittest.mock import MagicMock, patch

import pytest
import urllib3
from coa_common.opensearch import graphrag_signing
from coa_common.opensearch.graphrag_signing import (
    SUPPORTED_GRAPHRAG_VERSION,
    patch_graphrag_vector_signing,
)
from opensearch_capture import FIXED_NOW, TEST_CREDENTIALS

pytestmark = pytest.mark.unit

ovi = pytest.importorskip(
    "graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes",
    reason="graphrag-lexical-graph is not installed in this environment",
)

DOMAIN_ENDPOINT = "https://vpc-coa-dev-vectors-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn:443"
AOSS_ENDPOINT = "https://abc123def456.us-west-2.aoss.amazonaws.com:443"


@pytest.fixture(autouse=True)
def _restore_toolkit(monkeypatch):
    """Undo the patch after each test and give the toolkit constant credentials."""
    saved = {name: getattr(ovi, name) for name in ("Urllib3AWSV4SignerAuth", "AWSV4SignerAsyncAuth")}
    session = MagicMock()
    session.get_credentials.return_value = TEST_CREDENTIALS
    monkeypatch.setattr(
        ovi, "GraphRAGConfig", types.SimpleNamespace(session=session, aws_region="cn-northwest-1"), raising=True
    )
    yield
    for name, original in saved.items():
        setattr(ovi, name, original)


def _send_one_search(endpoint: str) -> dict:
    """Headers of the request the toolkit's sync client sends for a search."""
    captured: dict = {}

    def _urlopen(_pool, method, url, body=None, headers=None, **_kwargs):
        captured.update(method=method, url=url, headers=dict(headers or {}))
        response = MagicMock()
        response.status = 200
        response.data = b'{"hits": {"hits": []}}'
        response.headers = urllib3.HTTPHeaderDict({"content-type": "application/json"})
        return response

    client = ovi.create_os_client(endpoint, pool_maxsize=1)
    try:
        with (
            patch.object(urllib3.HTTPConnectionPool, "urlopen", _urlopen),
            patch("botocore.auth.get_current_datetime", return_value=FIXED_NOW),
        ):
            client.search(index="chunk_t1", body={"query": {"match_all": {}}})
    finally:
        client.close()
    return captured


def _scope(headers: dict) -> str:
    return headers["Authorization"].split("Credential=")[1].split(",")[0]


class TestPinnedToolkit:
    def test_installed_toolkit_is_the_supported_version(self):
        from importlib.metadata import version

        assert version("graphrag-lexical-graph") == SUPPORTED_GRAPHRAG_VERSION == "3.20.0"


class TestToolkitAsShipped:
    def test_unpatched_toolkit_signs_for_aoss(self):
        """Why the patch exists: the toolkit hard-codes the serverless service."""
        sent = _send_one_search(AOSS_ENDPOINT)
        assert _scope(sent["headers"]) == "TESTACCESSKEYID/20260102/cn-northwest-1/aoss/aws4_request"


class TestDomainSigning:
    def test_sync_client_signs_for_es(self):
        assert patch_graphrag_vector_signing() is True
        sent = _send_one_search(DOMAIN_ENDPOINT)
        assert sent["method"] == "POST"
        assert sent["url"] == "/chunk_t1/_search"
        assert _scope(sent["headers"]) == "TESTACCESSKEYID/20260102/cn-northwest-1/es/aws4_request"
        assert sent["headers"]["X-Amz-Security-Token"] == "TESTSESSIONTOKEN"

    def test_no_variable_selects_another_service(self, monkeypatch):
        """``VECTOR_STORE_BACKEND`` is not read: the signing service is always ``es``."""
        monkeypatch.setenv("VECTOR_STORE_BACKEND", "aoss")
        assert patch_graphrag_vector_signing() is True
        assert "/es/aws4_request" in _scope(_send_one_search(DOMAIN_ENDPOINT)["headers"])

    def test_async_client_signs_for_es(self):
        patch_graphrag_vector_signing()

        async def _build_and_sign() -> dict:
            client = ovi.create_os_async_client(DOMAIN_ENDPOINT, pool_maxsize=1)
            try:
                auth = client.transport.kwargs["http_auth"]
                with patch("botocore.auth.get_current_datetime", return_value=FIXED_NOW):
                    return auth("POST", f"{DOMAIN_ENDPOINT}/chunk_t1/_search", b"{}", {})
            finally:
                await client.close()

        headers = asyncio.run(_build_and_sign())
        assert _scope(headers) == "TESTACCESSKEYID/20260102/cn-northwest-1/es/aws4_request"

    def test_signer_objects_are_still_the_opensearch_py_classes(self):
        """opensearch-py checks the type of ``http_auth``; the patch must not change it."""
        from opensearchpy import AWSV4SignerAsyncAuth, Urllib3AWSV4SignerAuth

        patch_graphrag_vector_signing()
        assert isinstance(
            ovi.Urllib3AWSV4SignerAuth(TEST_CREDENTIALS, "cn-northwest-1", "aoss"), Urllib3AWSV4SignerAuth
        )
        assert isinstance(ovi.AWSV4SignerAsyncAuth(TEST_CREDENTIALS, "cn-northwest-1", "aoss"), AWSV4SignerAsyncAuth)
        assert ovi.Urllib3AWSV4SignerAuth(TEST_CREDENTIALS, "cn-northwest-1", "aoss").service == "es"

    def test_is_idempotent(self):
        assert patch_graphrag_vector_signing() is True
        first = (ovi.Urllib3AWSV4SignerAuth, ovi.AWSV4SignerAsyncAuth)
        assert patch_graphrag_vector_signing() is True
        assert (ovi.Urllib3AWSV4SignerAuth, ovi.AWSV4SignerAsyncAuth) == first

    def test_aoss_mode_of_the_llama_index_client_is_left_on(self):
        """The toolkit reads documents by the ``id`` field AOSS mode writes; only the signature changes."""
        patch_graphrag_vector_signing()
        assert ovi.DummyAuth(service="aoss").service == "aoss"
        import inspect

        assert "DummyAuth(service='aoss')" in inspect.getsource(ovi.create_opensearch_vector_client)

    def test_factory_accepts_a_domain_endpoint_behind_the_aoss_scheme(self):
        """COA hands the toolkit ``aoss://<host>:443``; the scheme is only a selector."""
        from graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_index_factory import (
            OpenSearchVectorIndexFactory,
        )

        host = DOMAIN_ENDPOINT.removeprefix("https://")
        indexes = OpenSearchVectorIndexFactory().try_create(
            ["chunk"], f"aoss://{host}", embed_model="test-embedding-model", dimensions=1024
        )
        assert [index.endpoint for index in indexes] == [DOMAIN_ENDPOINT]


class TestGuard:
    """A toolkit whose internals moved must stop the task, not sign for the wrong service."""

    def _signers(self):
        return (ovi.Urllib3AWSV4SignerAuth, ovi.AWSV4SignerAsyncAuth)

    def test_other_version_is_refused(self):
        before = self._signers()
        with (
            patch.object(graphrag_signing, "_installed_toolkit_version", return_value="3.21.0"),
            pytest.raises(RuntimeError, match=r"3\.21\.0") as excinfo,
        ):
            patch_graphrag_vector_signing()
        assert "3.20.0" in str(excinfo.value)
        assert self._signers() == before

    def test_unknown_version_is_refused(self):
        with (
            patch.object(graphrag_signing, "_installed_toolkit_version", return_value=None),
            pytest.raises(RuntimeError, match="version"),
        ):
            patch_graphrag_vector_signing()

    @pytest.mark.parametrize(
        "missing", ["create_os_client", "create_os_async_client", "Urllib3AWSV4SignerAuth", "AWSV4SignerAsyncAuth"]
    )
    def test_missing_name_is_refused(self, monkeypatch, missing):
        before = self._signers()
        monkeypatch.delattr(ovi, missing)
        with pytest.raises(RuntimeError, match=missing):
            patch_graphrag_vector_signing()
        monkeypatch.undo()
        assert self._signers() == before

    def test_changed_factory_source_is_refused(self, monkeypatch):
        def create_os_client(endpoint, **kwargs):  # same name, no hard-coded service any more
            return None

        monkeypatch.setattr(ovi, "create_os_client", create_os_client)
        before = self._signers()
        with pytest.raises(RuntimeError, match="create_os_client"):
            patch_graphrag_vector_signing()
        assert self._signers() == before

    def test_toolkit_that_cannot_be_imported_is_skipped_quietly(self, caplog):
        with (
            patch.object(graphrag_signing.importlib, "import_module", side_effect=ImportError("no toolkit")),
            caplog.at_level(logging.DEBUG, logger=graphrag_signing.__name__),
        ):
            assert patch_graphrag_vector_signing() is False
        assert "skipped" in caplog.text
