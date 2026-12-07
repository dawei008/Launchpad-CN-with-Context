"""The value of ``X-Coa-Authorizer-Context`` (docs/cn/interfaces/api-auth.md, sections 2.1 and 2.2).

With IAM-authenticated API methods API Gateway runs no Lambda authorizer; the entry has asked it instead and hands
the result to the integration Lambda in this header. The wrapper in front of each handler
(``coa_common.api_auth_wrapper``) restores ``requestContext.authorizer`` from it and compares ``route`` with what
API Gateway dispatched. The entry's image has no ``coa_common``; the encoding is re-implemented here and held to
the shared vectors (``libs/common/tests/data/api_auth_vectors.json``) and to the wrapper's decoder by tests.
"""

from __future__ import annotations

import base64
import json
import zlib
from collections.abc import Mapping
from typing import Any

MAX_HEADER_VALUE_BYTES = 8192
MAX_ENVELOPE_BYTES = 65536


class ContextTooLargeError(Exception):
    """The envelope fits the header in neither encoding. Nothing is ever truncated to make it fit."""


class ContextNotStringsError(Exception):
    """The authorizer's context is not an object of strings; the entry does not convert values by guessing."""


def build_envelope(
    *,
    principal_id: str,
    context: Mapping[str, Any],
    http_method: str,
    resource: str,
    path_parameters: Mapping[str, str],
    integration_latency_ms: int | None = None,
) -> dict[str, Any]:
    """The envelope for one request: the authorizer's answer and the route it was asked about."""
    if not isinstance(principal_id, str) or not principal_id:
        raise ContextNotStringsError("principalId")
    if not isinstance(context, Mapping) or "principalId" in context:
        raise ContextNotStringsError("context")
    if not all(isinstance(name, str) and isinstance(value, str) for name, value in context.items()):
        raise ContextNotStringsError("context value")
    envelope: dict[str, Any] = {
        "principalId": principal_id,
        "context": dict(context),
        "route": {
            "httpMethod": http_method.upper(),
            "resource": resource,
            "pathParameters": dict(path_parameters),
        },
    }
    if integration_latency_ms is not None:
        envelope["integrationLatency"] = max(0, int(integration_latency_ms))
    return envelope


def encode_envelope(envelope: Mapping[str, Any]) -> str:
    """``v1.<base64url JSON>`` if it fits 8192 bytes, else ``v1z.<base64url zlib JSON>``, else an error."""
    raw = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ContextTooLargeError
    plain = "v1." + _b64url(raw)
    if len(plain) <= MAX_HEADER_VALUE_BYTES:
        return plain
    compressed = "v1z." + _b64url(zlib.compress(raw, 9))
    if len(compressed) <= MAX_HEADER_VALUE_BYTES:
        return compressed
    raise ContextTooLargeError


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
