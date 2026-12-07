# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Session action handlers of the invoke entrypoint.

These handle non-streaming session operations:
- getRecentSession: Restore the most recent session for a namespace
- getSessionHistory: Paginated message history for a session
- createSession: Create a new empty session
- listSessions: List sessions for a user/namespace
- deleteSession: Remove a session

All actions return a single dict (yielded once by invoke).

The session-metadata table says which sessions a user has; the messages of a
session are the user's own turns in the query trace history
(``session_context.session_page``). The two actions that return messages run in
two parts: ``prepare_*`` before the namespace admission gate (validation, whose
session it is, which namespace it belongs to) and ``handle_*`` after it, so
that nobody is handed turns of a namespace they may no longer query.
"""

from __future__ import annotations

from typing import Any

import structlog

from .query_trace_store import ID_PATTERN, QueryTraceStore
from .schema_visibility import SchemaVisibility
from .session_context import EMPTY_PAGE, RESTORE_FIRST_PAGE_TURNS, SessionPage, session_page
from .session_metadata import SessionMetadataStore

logger = structlog.get_logger(__name__)

GET_RECENT_SESSION_ACTION = "getRecentSession"
GET_SESSION_HISTORY_ACTION = "getSessionHistory"
# The two actions that return a session's messages.
SESSION_READ_ACTIONS = (GET_RECENT_SESSION_ACTION, GET_SESSION_HISTORY_ACTION)

HISTORY_LIMIT_DEFAULT = 5
HISTORY_LIMIT_MAX = 10


def _validation_error(request_id: str, message: str) -> dict:
    return {"error": "ValidationError", "message": message, "requestId": request_id, "statusCode": 400}


def _empty_history(session_id: str, request_id: str) -> dict:
    return {
        "sessionId": session_id,
        "messages": [],
        "hasMore": False,
        "cursor": None,
        "requestId": request_id,
        "statusCode": 200,
    }


def _whole_number(value: Any, default: int) -> int | None:
    """``value`` as a whole number, ``default`` when absent, None when it is not one."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


async def prepare_get_recent_session(
    payload: dict,
    request_id: str,
    user_id: str,
    session_metadata: SessionMetadataStore | None,
) -> dict | None:
    """The part of ``getRecentSession`` before the admission gate.

    Returns:
        The response when the request ends here: no caller, no session-metadata
        table, or no namespace (the most recent session of any namespace, as
        metadata only: no messages). None when ``payload['namespace']`` names the
        namespace to restore and the request goes on through the gate.
    """
    if not user_id:
        return _validation_error(request_id, "userId required in profile")
    if session_metadata is None:
        return {"sessionId": None, "requestId": request_id, "statusCode": 204}
    if payload.get("namespace"):
        return None

    recent = await session_metadata.get_recent(user_id)
    if not recent:
        return {"sessionId": None, "requestId": request_id, "statusCode": 204}
    return {
        "sessionId": recent.session_id,
        "createdAt": recent.created_at,
        "lastActiveAt": recent.last_active_at,
        "messageCount": recent.message_count,
        "status": recent.status,
        "requestId": request_id,
        "statusCode": 200,
    }


async def prepare_get_session_history(
    payload: dict,
    request_id: str,
    user_id: str,
    session_metadata: SessionMetadataStore | None,
) -> dict | None:
    """The part of ``getSessionHistory`` before the admission gate.

    Checks the request, that the session is one of the caller's, and which
    namespace it belongs to (the web client sends none: it is taken from the
    session's metadata and written to ``payload['namespace']``).

    Returns:
        The response when the request ends here (invalid, not the caller's
        session, or a session of no known namespace: an empty page). None when
        the request goes on through the gate of ``payload['namespace']``.
    """
    session_id = payload.get("sessionId", "")
    if not user_id or not session_id:
        return _validation_error(request_id, "userId (in profile) and sessionId required")
    if not isinstance(session_id, str) or not ID_PATTERN.fullmatch(session_id):
        return _validation_error(request_id, "sessionId is not a session id")
    if _whole_number(payload.get("cursor"), 0) is None or _whole_number(payload.get("limit"), 0) is None:
        return _validation_error(request_id, "cursor and limit must be whole numbers")

    namespace = payload.get("namespace", "")
    if session_metadata:
        if not await session_metadata.validate_ownership(user_id, session_id):
            return {
                "error": "AccessDeniedError",
                "message": "Session not found",
                "requestId": request_id,
                "statusCode": 403,
            }
        if not namespace:
            namespace = await session_metadata.get_session_namespace(user_id, session_id) or ""
    if not namespace:
        # Turns are filed by namespace: without one there is nothing to read.
        return _empty_history(session_id, request_id)
    payload["namespace"] = namespace
    return None


async def _page(
    store: QueryTraceStore | None,
    *,
    namespace: str,
    session_id: str,
    subject: str,
    visibility: SchemaVisibility,
    offset: int,
    turns: int,
) -> SessionPage | None:
    """A page of the caller's own turns, or None when the history could not be read."""
    try:
        return await session_page(
            store,
            namespace_id=namespace,
            session_id=session_id,
            subject=subject,
            visibility=visibility,
            offset=offset,
            turns=turns,
        )
    except Exception as exc:
        logger.warning("session_history_unavailable", session_id=session_id, error=type(exc).__name__)
        return None


async def handle_get_recent_session(
    request_id: str,
    namespace: str,
    user_id: str,
    session_metadata: SessionMetadataStore,
    *,
    store: QueryTraceStore | None,
    subject: str,
    visibility: SchemaVisibility,
) -> dict:
    """The caller's most recent session of ``namespace`` with its newest turns. Past the admission gate.

    ``user_id`` is the key of the caller's sessions in the metadata table;
    ``subject`` (empty for a caller who is given no turns) is the verified subject
    their turns are filed under, and ``visibility`` their current schema rights.
    A history that cannot be read still restores the session, without messages:
    the next question continues it.
    """
    recent = await session_metadata.get_recent_for_namespace(user_id, namespace)
    if not recent:
        return {
            "sessionId": None,
            "namespace": namespace,
            "messages": [],
            "requestId": request_id,
            "statusCode": 200,
        }
    page = await _page(
        store,
        namespace=namespace,
        session_id=recent.session_id,
        subject=subject,
        visibility=visibility,
        offset=0,
        turns=RESTORE_FIRST_PAGE_TURNS,
    )
    page = page or EMPTY_PAGE
    return {
        "sessionId": recent.session_id,
        "namespace": namespace,
        "title": recent.title,
        "messages": page.messages,
        "hasMore": page.has_more,
        "cursor": page.cursor,
        "requestId": request_id,
        "statusCode": 200,
    }


async def handle_get_session_history(
    payload: dict,
    request_id: str,
    namespace: str,
    *,
    store: QueryTraceStore | None,
    subject: str,
    visibility: SchemaVisibility,
) -> dict:
    """An older page of a session's messages. Past the admission gate of the session's namespace.

    ``cursor`` is how many turns (newest first) the client already has, as the
    previous page gave it; ``limit`` counts messages, and a page holds whole
    turns (a question and its answer), at least one.
    """
    session_id = payload.get("sessionId", "")
    cursor = max(0, _whole_number(payload.get("cursor"), 0) or 0)
    limit = _whole_number(payload.get("limit"), HISTORY_LIMIT_DEFAULT) or HISTORY_LIMIT_DEFAULT
    limit = max(1, min(limit, HISTORY_LIMIT_MAX))
    page = await _page(
        store,
        namespace=namespace,
        session_id=session_id,
        subject=subject,
        visibility=visibility,
        offset=cursor,
        turns=max(1, limit // 2),
    )
    if page is None:
        return {
            "error": "DataSourceUnavailableError",
            "message": "Session history is unavailable",
            "requestId": request_id,
            "statusCode": 502,
        }
    return {
        "sessionId": session_id,
        "messages": page.messages,
        "hasMore": page.has_more,
        "cursor": page.cursor,
        "requestId": request_id,
        "statusCode": 200,
    }


async def handle_create_session(
    payload: dict,
    request_id: str,
    user_id: str,
    session_metadata: SessionMetadataStore,
) -> dict:
    """Create a new chat session."""
    namespace = payload.get("namespace", "")
    if not user_id or not namespace:
        return {
            "error": "ValidationError",
            "message": "userId and namespace required",
            "requestId": request_id,
            "statusCode": 400,
        }

    meta_record = await session_metadata.create(user_id, namespace_id=namespace)
    return {
        "action": "sessionCreated",
        "sessionId": meta_record.session_id,
        "namespace": namespace,
        "requestId": request_id,
        "statusCode": 200,
    }


async def handle_list_sessions(
    payload: dict,
    request_id: str,
    user_id: str,
    session_metadata: SessionMetadataStore,
) -> dict:
    """List sessions for a user, optionally filtered by namespace."""
    namespace = payload.get("namespace", "")
    limit = min(int(payload.get("limit", 20)), 50)
    page_token = payload.get("pageToken")

    if not user_id:
        return {"error": "ValidationError", "message": "userId required", "requestId": request_id, "statusCode": 400}

    if namespace:
        sessions_list, next_token = await session_metadata.list_for_namespace(
            user_id, namespace, limit=limit, page_token=page_token
        )
    else:
        sessions_list, next_token = await session_metadata.list_sessions(user_id, limit=limit, page_token=page_token)

    return {
        "action": "sessionList",
        "sessions": [
            {
                "sessionId": s.session_id,
                "title": s.title or "",
                "lastActiveAt": s.last_active_at,
                "messageCount": s.message_count,
                "namespaceId": s.namespace_id,
            }
            for s in sessions_list
        ],
        "nextPageToken": next_token,
        "requestId": request_id,
        "statusCode": 200,
    }


async def handle_delete_session(
    payload: dict,
    request_id: str,
    user_id: str,
    session_metadata: SessionMetadataStore,
) -> dict:
    """Delete a session after ownership validation."""
    session_id = payload.get("sessionId", "")
    if not user_id or not session_id:
        return {
            "error": "ValidationError",
            "message": "userId and sessionId required",
            "requestId": request_id,
            "statusCode": 400,
        }

    is_owner = await session_metadata.validate_ownership(user_id, session_id)
    if not is_owner:
        return {
            "error": "AccessDeniedError",
            "message": "Session not found",
            "requestId": request_id,
            "statusCode": 404,
        }

    await session_metadata.delete(user_id, session_id)
    return {"action": "sessionDeleted", "sessionId": session_id, "requestId": request_id, "statusCode": 200}
