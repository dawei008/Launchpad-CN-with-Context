# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The vector-store readiness probe on an OpenSearch Service domain.

The serverless probe ensures the index of the default namespace, the bare
``OSS_INDEX``. On a domain the engine's role is allowed the per-namespace indexes
``<OSS_INDEX>-*`` only, so that probe's first request is refused: ``/readiness``
would report ``vector_store: error``, and System Health "degraded", while every use
of the store works. These tests run the store against a fake domain that enforces
that grant.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from coa_common import AossVectorClient
from coa_common.opensearch import client as client_module
from coa_ontology.stores import opensearch_vector
from coa_ontology.stores.opensearch_vector import OpenSearchVectorStore
from opensearchpy.exceptions import AuthorizationException, ConnectionTimeout

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[4]
_ENDPOINT = "https://vpc-coa-dev-vector-store-abcdefghijklmnopqrstuvwxyz.cn-northwest-1.es.amazonaws.com.cn"
_PREFIX = opensearch_vector.OSS_INDEX


class _Indices:
    """`indices.*` of a domain that admits the engine's role on ``<prefix>-*`` only, as the stack grants it."""

    def __init__(self, existing: set[str]) -> None:
        self.existing = existing
        self.requests: list[tuple[str, str]] = []

    def _admit(self, method: str, index: str) -> None:
        self.requests.append((method, index))
        if not index.startswith(f"{_PREFIX}-"):
            raise AuthorizationException(
                403,
                "security_exception",
                {"message": f"User: arn:aws-cn:sts::000000000000:x is not authorized: {_ENDPOINT}"},
            )

    def exists(self, index: str) -> bool:
        self._admit("HEAD", index)
        return index in self.existing

    def create(self, index: str, body: dict | None = None) -> dict:
        self._admit("PUT", index)
        self.existing.add(index)
        return {"acknowledged": True}

    def get_mapping(self, index: str) -> dict:
        self._admit("GET", index)
        return {index: {"mappings": {"properties": {"embedding": {"method": {"engine": "faiss"}}}}}}


@pytest.fixture
def domain(monkeypatch: pytest.MonkeyPatch):
    """A store whose client is a real ``AossVectorClient`` for a domain, over the fake above."""
    indices = _Indices(existing=set())
    fake = MagicMock()
    fake.indices = indices
    monkeypatch.setattr(client_module, "_build_signed_client", lambda *args, **kwargs: fake)
    client = AossVectorClient(endpoint=_ENDPOINT, region="cn-northwest-1", dimensions=1024)
    store = OpenSearchVectorStore()
    store._client = client
    return store, indices


def test_the_probe_is_healthy_on_a_domain_whose_role_has_the_namespace_indexes_only(domain) -> None:
    """A probe that asks `HEAD /<bare prefix>` is refused there and the store reports an error."""
    store, _ = domain
    assert store.health_check()["status"] == "ok"


def test_the_probe_sends_one_head_request_for_a_namespace_shaped_index_and_creates_nothing(domain) -> None:
    store, indices = domain
    store.health_check()

    assert indices.requests == [("HEAD", f"{_PREFIX}-readiness-probe")]
    assert indices.existing == set()
    # Again, and with the index present: still one read, still nothing created.
    indices.existing.add(f"{_PREFIX}-readiness-probe")
    assert store.health_check()["status"] == "ok"
    assert [method for method, _ in indices.requests] == ["HEAD", "HEAD"]
    assert indices.existing == {f"{_PREFIX}-readiness-probe"}


def test_the_probe_index_is_one_the_stack_grants_the_engine_on_a_domain() -> None:
    """The grant is `<collection name>-*` and OSS_INDEX is the collection name: the probe name must fit it."""
    stack = (_ROOT / "infra" / "lib" / "stacks" / "services" / "ontology-stack.ts").read_text()
    assert "OSS_INDEX: opensearchCollectionName," in stack
    grant = re.search(r'access: "readWrite",\s*indexPatterns: \[`\$\{opensearchCollectionName\}-\*`\],', stack)
    assert grant is not None
    suffix = opensearch_vector._DOMAIN_PROBE_INDEX_SUFFIX
    assert suffix.startswith("-") and re.fullmatch(r"-[a-z0-9-]+", suffix)
    # No comma and no asterisk: the grant denies any path that could name a second index.
    assert "," not in suffix and "*" not in suffix


@pytest.mark.parametrize(
    ("error", "name", "status"),
    [
        (
            AuthorizationException(403, "security_exception", {"m": f"not authorized on {_ENDPOINT}"}),
            "AuthorizationException",
            "403",
        ),
        (
            ConnectionTimeout("TIMEOUT", f"HTTPSConnectionPool(host='{_ENDPOINT}')", Exception("x")),
            "ConnectionTimeout",
            "none",
        ),
        (
            RuntimeError(f"cannot sign for {_ENDPOINT} as arn:aws-cn:iam::000000000000:role/engine"),
            "RuntimeError",
            "none",
        ),
    ],
)
def test_a_failing_probe_reports_an_error_and_logs_the_class_not_the_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception, name: str, status: str
) -> None:
    fake = MagicMock()
    fake.indices.exists.side_effect = error
    monkeypatch.setattr(client_module, "_build_signed_client", lambda *args, **kwargs: fake)
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None, raising=False)
    store = OpenSearchVectorStore()
    store._client = AossVectorClient(endpoint=_ENDPOINT, region="cn-northwest-1", dimensions=1024)

    with caplog.at_level(logging.WARNING, logger=opensearch_vector.__name__):
        result = store.health_check()

    assert result == {"status": "error", "error_type": name}
    line = f"vector_store_health_probe_failed error_type={name} status_code={status}"
    assert line in caplog.text
    # Neither the response nor the log line carries the endpoint or an ARN.
    assert "amazonaws" not in str(result) and "arn:" not in str(result)
    ours = [record.getMessage() for record in caplog.records if record.name == opensearch_vector.__name__]
    assert ours and all("amazonaws" not in message and "arn:" not in message for message in ours)
