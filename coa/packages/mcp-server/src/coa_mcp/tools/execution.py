# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Execution tools — query, translate_sparql, rag_retrieval, graph_traversal via the Context Manager.

Every helper takes an optional ``runtime_session_id``, the AgentCore runtime session the call is routed to
(``clients.context_manager``): it picks the CM microVM, never changes the payload.

No request built here streams or names a session (``PLAYGROUND_REQUEST_KEYS``). The question service relies
on that: see the constant.
"""

from __future__ import annotations

from typing import Any

import structlog
from coa_common.smithy_shapes import normalize_dimensions

from ..clients.context_manager import (
    _INVOKE_TIMEOUT_S,
    TIMEOUT_HINT,
    ContextManagerClient,
    ContextManagerDeniedError,
    ContextManagerError,
)

logger = structlog.get_logger(__name__)

# Top-level keys this server never puts in a request to the question service.
#
# The question service gives a query the earlier turns of a conversation, and
# restates a follow-up from them, only when the request streams (``"stream":
# true``) and names a session (``"sessionId"``): that is how it recognises the
# Playground (docs/cn/interfaces/query-trace-history.md section 12.3). An agent or
# an MCP client keeps its own conversation, so a tool call must look like neither.
# A request from here that carried either key could be given the user's own
# Playground turns of that session as context for the agent's question.
#
# So: neither key in any request this module builds, whatever arguments a tool is
# called with. ``callerRef.sessionId`` is something else (the calling application's
# own label, nested, read by no decision), and so is ``runtime_session_id`` (a
# transport header). tests/unit/test_execution_tools.py holds all four helpers to
# this; if you need a tool to stream, change the question service's rule first.
PLAYGROUND_REQUEST_KEYS = frozenset({"stream", "sessionId"})

# MCP calls the Context Manager directly, so the upper bound is the transport
# read timeout, not the REST 29000 ms API Gateway limit.
_HTTP_GATEWAY_TIMEOUT = 504
QUERY_TIMEOUT_MS_MIN = 1
QUERY_TIMEOUT_MS_MAX = _INVOKE_TIMEOUT_S * 1000


def _build_cm_profile(profile: dict) -> dict:
    """Build the profile dict the CM entrypoint expects.

    The CM strips globalRoles/resourceRoles (security) but reads userId
    and groups to resolve roles authoritatively from its own RRM table.
    We pass the original IdP groups (not the already-resolved globalRoles)
    so the CM can query Group::<idp_group> in the RRM table.
    """
    return {
        "userId": profile.get("userId", ""),
        "groups": profile.get("idpGroups") or profile.get("globalRoles", []),
        "namespace": profile.get("namespace", ""),
    }


def _raise_for_cm_error(response: dict) -> None:
    """Raise ContextManagerError if CM signalled a >=400 status.

    Data-layer's handler forwards CM's ``statusCode`` verbatim; the MCP tool
    layer must not silently downgrade every failure to a 500. Callers that
    catch ``ContextManagerError`` can preserve the code. A 403 is raised as
    ``ContextManagerDeniedError`` (same status, same message), so a caller can
    count it apart by type. It is usually the CM's access decision, but the CM
    also answers 403 when it could not decide (its policies unavailable), so
    the type does not tell a refusal from an outage of its authorization.

    An ``error`` without a status is a failure too (502): see the comment below.
    """
    status_code = response.get("statusCode")
    if isinstance(status_code, int) and status_code >= 400:
        message = response.get("message") or response.get("error") or "Context Manager error"
        error_type = ContextManagerDeniedError if status_code == 403 else ContextManagerError
        if status_code == _HTTP_GATEWAY_TIMEOUT:
            # The CM ran out of the call's time. The calling agent's model reads this text: it is told
            # that no answer is not "no data", and what to do.
            message = f"{str(message).rstrip('.')}. {TIMEOUT_HINT}"
        raise error_type(status_code, str(message))
    if "error" in response and not isinstance(status_code, int):
        # Not the CM's own answer: every error it sends carries a status. This is the event its
        # runtime framework writes when an exception escapes the entrypoint
        # (``{error, error_type, message}``), where ``error`` is the exception's text. It is a
        # failure, and that text is the CM's internals: the type goes to this log, neither to the caller.
        logger.error("cm_stream_error_event", error_type=str(response.get("error_type"))[:80])
        raise ContextManagerError(502, "Context Manager failed while answering")


async def execute_query(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    execute: bool | None = None,
    tier_override: int | None = None,
    mode: str | None = None,
    strategy: str | None = None,
    dimensions: list[dict] | None = None,
    include_supporting: bool = True,
    include_debug_info: bool = False,
    max_results: int = 1000,
    timeout_ms: int | float | None = None,
    runtime_session_id: str | None = None,
    caller_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """End-to-end NL query with tiered resolution.

    ``strategy`` pins the resolution path (the only way to reach Ontop/VKG
    deliberately). ``timeout_ms`` may request a shorter budget than the transport
    allows; it must be an int in range (bools, floats and strings are rejected,
    since ``int(1.5)`` would smuggle a 1ms budget).

    Returns the ``{result, requestId, sessionId}`` envelope. Raises
    :class:`ContextManagerError` on CM >=400 and ``ValueError`` on invalid
    ``timeout_ms`` or a non-bool ``include_debug_info``.
    """
    if not isinstance(include_debug_info, bool):
        raise ValueError("Invalid includeDebugInfo. Must be a boolean.")
    if timeout_ms is not None and (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, int)
        or not QUERY_TIMEOUT_MS_MIN <= timeout_ms <= QUERY_TIMEOUT_MS_MAX
    ):
        raise ValueError(
            f"Invalid timeoutMs. Must be an integer from {QUERY_TIMEOUT_MS_MIN} to {QUERY_TIMEOUT_MS_MAX}."
        )
    payload: dict[str, Any] = {
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": {"maxResults": min(max_results, 10000)},
        # Which entry the query came through, for the query trace history
        # (docs/cn/interfaces/query-trace-history.md §8.1). A label only: serve
        # uses it for display and takes no decision from it (a service identity's
        # queries are recognised by its role, not by this), and a serve without
        # the trace history ignores the key.
        "entryHint": "mcp",
    }
    if execute is False:
        payload["options"]["execute"] = False
    if tier_override is not None:
        payload["options"]["tierOverride"] = tier_override
    if mode is not None:
        payload["options"]["mode"] = mode
    if strategy is not None:
        payload["options"]["strategy"] = strategy
    if dimensions:
        # Smithy DimensionFilterList arrives as ``[{name, value}, ...]``; CM's
        # Tier-1 ``substitute_dimensions`` calls ``.items()`` and expects a
        # mapping. Normalize here so a Tier-1 metric query with dimensions does
        # not 500 with ``AttributeError``.
        normalized = normalize_dimensions(dimensions)
        if normalized:
            payload["options"]["dimensions"] = normalized
    if not include_supporting:
        payload["options"]["includeSupporting"] = False
    if include_debug_info:
        payload["options"]["includeDebugInfo"] = True
    if timeout_ms is not None:
        payload["options"]["timeoutMs"] = timeout_ms
    if caller_ref:
        # What the calling application said about its own side of the query (a service
        # runtime's ``coa/caller-ref``). Labels for the trace record; serve reads no
        # decision from them and keeps only what fits the documented shape.
        payload["callerRef"] = caller_ref

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    return {
        "result": response.get("result", _strip_envelope(response)),
        "requestId": response.get("requestId"),
        "sessionId": response.get("sessionId"),
    }


async def execute_translate_sparql(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    runtime_session_id: str | None = None,
) -> dict[str, Any]:
    """Translate NL to SPARQL using the published ontology.

    Response shape matches the Smithy ``TranslateSPARQL`` output:
    ``{sparqlQuery, confidence, trace, ontologyVersion}``.
    """
    payload: dict[str, Any] = {
        "action": "translate",
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
    }

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    sparql = unwrapped.get("sparqlQuery") or unwrapped.get("sparql_generated") or unwrapped.get("queryUsed", "")
    return {
        "sparqlQuery": sparql,
        "confidence": unwrapped.get("confidence", {"score": 0.0, "rationale": ""}),
        "trace": unwrapped.get("trace", []),
        "ontologyVersion": unwrapped.get("ontologyVersion"),
    }


async def execute_rag_retrieval(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    top_k: int = 10,
    min_score: float | None = None,
    source_filter: list[str] | None = None,
    entity_filter: list[str] | None = None,
    runtime_session_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve semantically similar document chunks from the knowledge base.

    Response shape matches the Smithy ``KBSearch`` output:
    ``{chunks, trace, queryEmbeddingModel}``.
    """
    payload: dict[str, Any] = {
        "action": "kbSearch",
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": {"topK": min(top_k, 100)},
    }
    if min_score is not None:
        payload["options"]["minScore"] = min_score
    if source_filter:
        payload["options"]["sourceFilter"] = source_filter
    if entity_filter:
        payload["options"]["entityFilter"] = entity_filter

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    return {
        "chunks": unwrapped.get("chunks") or unwrapped.get("supportingContent") or [],
        "trace": unwrapped.get("trace", []),
        "queryEmbeddingModel": unwrapped.get("queryEmbeddingModel"),
    }


async def execute_graph_traversal(
    cm_client: ContextManagerClient,
    start_uri: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    max_depth: int = 2,
    direction: str = "both",
    max_results: int = 100,
    relationship_filter: list[str] | None = None,
    runtime_session_id: str | None = None,
) -> dict[str, Any]:
    """Traverse the semantic graph for entity relationships and context.

    Response shape matches the Smithy ``GraphTraverse`` output:
    ``{entities, relationships, trace}``.
    """
    _VALID_DIRECTIONS = ("outgoing", "incoming", "both")
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(f"Invalid direction '{direction}': must be one of {_VALID_DIRECTIONS}")

    options: dict[str, Any] = {
        "startUri": start_uri,
        "maxDepth": min(max_depth, 5),
        "direction": direction,
        "maxResults": min(max_results, 1000),
    }
    if relationship_filter:
        options["relationshipFilter"] = relationship_filter

    payload: dict[str, Any] = {
        "action": "graphTraverse",
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": options,
    }

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    graph_context = unwrapped.get("graphContext") or unwrapped.get("graph_context") or {}
    return {
        "entities": graph_context.get("entities") or unwrapped.get("entities", []),
        "relationships": graph_context.get("relationships") or unwrapped.get("relationships", []),
        "trace": unwrapped.get("trace", []),
    }


def _strip_envelope(response: dict) -> dict[str, Any]:
    """Return the inner CM result body, whether or not it was wrapped.

    The CM ``@app.entrypoint`` sometimes returns ``{"result": {...}, ...}``
    and sometimes returns the operation body flat; the operation-specific
    helpers above tolerate both.
    """
    if isinstance(response.get("result"), dict):
        return response["result"]
    return response
