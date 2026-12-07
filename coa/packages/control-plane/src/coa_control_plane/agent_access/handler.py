# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Agent access handler: read, open and close a namespace to the agent endpoint.

Routes:
  GET    /namespaces/{namespaceId}/agent-access  — the state, and whether the caller may change it
  PUT    /namespaces/{namespaceId}/agent-access  — open the namespace to agents
  DELETE /namespaces/{namespaceId}/agent-access  — close it

"Open to agents" is one fact: the namespace id is in ``namespaces`` (a string set) of
the service identity's control item, which the service runtime reads with a consistent
read at every tool call (``coa_mcp.service_mode.CallGate``). This function is the
second writer of that attribute, beside the identity provider's initializer, and it
is built to be able to do nothing else:

* **What it may touch.** Its role allows ``GetItem`` on the control item and an
  ``UpdateItem`` restricted to ``pk``, ``sk``, ``namespaces``, ``namespacesSetAt``,
  ``namespacesSetBy`` and ``namespaceOpenings`` (the stack that deploys it). It cannot
  enable the endpoint, record a verification or change a limit, and its update
  carries ``attribute_exists``, so it never creates a control item.
* **Which namespace.** Only the one in the path. There is no request body and no
  query parameter that names a namespace. The API authentication wrapper has already
  matched the authorizer's decision to the dispatched method, resource and path
  parameters; this handler additionally requires the authorizer's own mark
  (``coa_authorization.agent_access``) to name the same method and the same
  namespace, and writes nothing without it.
* **Who.** A person: the authorizer refuses a token that is not a person's, and this
  handler refuses again. Who that is - ``sub`` and e-mail as the authorizer verified
  them - goes into the log line of every change and of every refusal, and into the
  control item beside the namespace.
* **Failure.** Every failure leaves the item as it was. Opening needs the namespace
  to exist and be ACTIVE; closing needs nothing, so that it is always possible. A
  state that cannot be read is answered 503, never "not open".
* **Concurrency.** One conditional update: the set must still be what this call read
  (the initializer's own condition). When somebody else changed it in between, the
  call reads again and repeats - adding one id or removing one id is safe to repeat -
  a few times, then answers 409.

``namespaceOpenings`` is a record, not a decision: for each namespace opened here, who
opened it, when, and what it was called then (the service runtime shows those names to
an agent that asks which data domains it may use). Nothing reads it to decide a call.
"""

from __future__ import annotations

import datetime
import os
import re
import time
from typing import Any

import boto3
import structlog
from coa_authorization.agent_access import WRITE_METHODS, decided_for, may_change
from coa_common import sync_boto_config
from coa_common.constants import validate_namespace_id
from coa_common.response import api_response

logger = structlog.get_logger(__name__)

RESOURCE = "/namespaces/{namespaceId}/agent-access"

# The same bounds the service runtime and the initializer hold the set to.
MAX_OPEN_NAMESPACES = 10
_NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CONTROL_SORT_KEY = "CONTROL"
_WRITE_ATTEMPTS = 3

_NAMESPACES = "namespaces"
_SET_AT = "namespacesSetAt"
_SET_BY = "namespacesSetBy"
_OPENINGS = "namespaceOpenings"

_ORIGIN_CONSOLE = "CONSOLE"
# What this function writes as ``namespacesSetBy``, before the verified ``sub`` of the person.
_CONSOLE_WRITER = "console:"
_ORIGIN_OPERATOR = "OPERATOR"
_PERSON_TOKEN = "JWT"
# The states a namespace is in once its deletion was asked for (namespace/delete_handler.py).
_GONE_STATUSES = frozenset({"DELETING", "DELETED", "DELETE_FAILED"})
_LABEL_LIMITS = {"name": 64, "displayName": 256, "description": 300}
_BY_LIMIT = 256

_dynamodb_client: Any = None


class _Answer(Exception):  # noqa: N818 - an answer to the caller, not an error of the program
    """An HTTP answer that ends the request: status and message."""

    def __init__(self, status: int, message: str, reason: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.reason = reason


class _Changed(Exception):  # noqa: N818 - control flow of the conditional write
    """The control item is not what this call read: read again."""


def _dynamodb() -> Any:
    global _dynamodb_client
    if _dynamodb_client is None:
        _dynamodb_client = boto3.client("dynamodb", region_name=os.environ["AWS_REGION"], config=sync_boto_config())
    return _dynamodb_client


def _setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        logger.error("agent_access_misconfigured", variable=name)
        raise _Answer(503, "Agent access is not available in this deployment", "misconfigured")
    return value


def _control_key() -> dict[str, Any]:
    return {"pk": {"S": f"SERVICE#{_setting('AGENT_ACCESS_PRINCIPAL')}"}, "sk": {"S": _CONTROL_SORT_KEY}}


# ── The control item ────────────────────────────────────────────────────────


def _read_control() -> dict[str, Any]:
    """The control item, by a consistent read. No item: the agent endpoint was never enabled."""
    try:
        response = _dynamodb().get_item(
            TableName=_setting("AGENT_ACCESS_TABLE"), Key=_control_key(), ConsistentRead=True
        )
    except _Answer:
        raise
    except Exception as exc:
        logger.error("agent_access_state_unreadable", error=type(exc).__name__)
        raise _Answer(503, "The agent access state cannot be read right now; try again", "state_unreadable") from exc
    item = response.get("Item")
    if not isinstance(item, dict):
        raise _Answer(503, "The agent endpoint of this deployment has not been enabled yet", "no_control_item")
    return item


def _open_set(item: dict[str, Any]) -> list[str]:
    """The namespaces open to agents, sorted; ``[]`` when there are none.

    Anything under the attribute that the service runtime would not accept - not a
    string set, an id of another shape, more than the limit - is not a state this
    function builds on: it answers 503 and leaves the repair to an operator.
    """
    raw = item.get(_NAMESPACES)
    if raw is None:
        return []
    values = raw.get("SS") if isinstance(raw, dict) and set(raw) == {"SS"} else None
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= MAX_OPEN_NAMESPACES
        or len(set(values)) != len(values)
        or any(not isinstance(value, str) or not _NAMESPACE_ID.fullmatch(value) for value in values)
    ):
        logger.error("agent_access_state_malformed")
        raise _Answer(
            503,
            "The agent access state of this deployment is damaged; an operator has to repair it",
            "state_malformed",
        )
    return sorted(values)


def _text(attribute: Any, limit: int) -> str | None:
    value = attribute.get("S") if isinstance(attribute, dict) else None
    return value[:limit] if isinstance(value, str) and value else None


def _last_change_was_here(item: dict[str, Any]) -> bool:
    """Whether the open set was last written by this function (``namespacesSetBy`` is ``console:<sub>``).

    Every write of this function sets that mark, and every other writer of the set (the
    initializer's action, as the operator states who asks) sets another. So when the mark
    is not this function's, the set was changed by another way after every record this
    function wrote - and whether a namespace was taken out and put back in between
    cannot be known from the item.
    """
    by = _text(item.get(_SET_BY), _BY_LIMIT)
    return by is not None and by.startswith(_CONSOLE_WRITER)


def _openings(item: dict[str, Any], open_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The records of who opened which namespace here that still stand, for the namespaces that are open.

    A record stands only while the open set was last changed through this function: after
    a change by another way none of them is known to describe the opening that is in
    effect, so none is shown and none is carried into the next write. Read leniently.
    """
    if not _last_change_was_here(item):
        return {}
    raw = item.get(_OPENINGS)
    entries = raw.get("M") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    kept: dict[str, dict[str, Any]] = {}
    for namespace_id in open_ids:
        entry = entries.get(namespace_id)
        fields = entry.get("M") if isinstance(entry, dict) else None
        if not isinstance(fields, dict) or _text(fields.get("by"), _BY_LIMIT) is None:
            continue
        at = fields.get("at")
        if not isinstance(at, dict) or not str(at.get("N", "")).isdigit():
            continue
        kept[namespace_id] = fields
    return kept


def _iso(epoch_seconds: Any) -> str | None:
    try:
        moment = datetime.datetime.fromtimestamp(int(epoch_seconds), tz=datetime.UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _state(namespace_id: str, item: dict[str, Any], *, can_change: bool) -> dict[str, Any]:
    open_ids = _open_set(item)
    state: dict[str, Any] = {
        "namespaceId": namespace_id,
        "open": namespace_id in open_ids,
        "openCount": len(open_ids),
        "limit": MAX_OPEN_NAMESPACES,
        "canChange": can_change,
    }
    if not state["open"]:
        return state
    record = _openings(item, open_ids).get(namespace_id)
    if record is not None:
        state["openedVia"] = _ORIGIN_CONSOLE
        state["openedBy"] = _text(record.get("by"), _BY_LIMIT)
        state["openedAt"] = _iso(record["at"]["N"])
    else:
        # Not known to have been opened here: opened by the initializer's action, or
        # opened here before the set was changed by another way.
        state["openedVia"] = _ORIGIN_OPERATOR
        if not _last_change_was_here(item):
            # The item keeps who last set the whole list, as that operator stated it, and when.
            state["openedBy"] = _text(item.get(_SET_BY), _BY_LIMIT)
            at = item.get(_SET_AT)
            state["openedAt"] = _iso(at.get("N")) if isinstance(at, dict) else None
        # Otherwise the last writer was this function, for another namespace: who opened
        # this one, and when, is not on record, and nobody is named.
    return {key: value for key, value in state.items() if value is not None}


def _unchanged(item: dict[str, Any], attribute: str, name: str, values: dict[str, Any]) -> str:
    """The condition that ``attribute`` is still what ``item`` held when it was read."""
    held = item.get(attribute)
    if held is None:
        return f"attribute_not_exists({name})"
    values[f":read_{attribute}"] = held
    return f"{name} = :read_{attribute}"


def _write(item: dict[str, Any], current: list[str], wanted: list[str], openings: dict[str, Any], who: str) -> int:
    """One conditional update of the open set, on an item that exists.

    The set must still be ``current``, and who last changed it and when must still be
    what ``item`` held: the records carried into this write were judged against those
    (``_openings``), so a change in between - even one that left the same set behind -
    sends the caller back to read again.
    """
    at = int(time.time())
    names = {"#pk": "pk", "#namespaces": _NAMESPACES, "#at": _SET_AT, "#by": _SET_BY, "#openings": _OPENINGS}
    values: dict[str, Any] = {":at": {"N": str(at)}, ":by": {"S": who}, ":openings": {"M": openings}}
    if wanted:
        expression = "SET #namespaces = :namespaces, #at = :at, #by = :by, #openings = :openings"
        values[":namespaces"] = {"SS": wanted}
    else:
        expression = "SET #at = :at, #by = :by, #openings = :openings REMOVE #namespaces"
    if current:
        condition = "attribute_exists(#pk) AND #namespaces = :expected"
        values[":expected"] = {"SS": current}
    else:
        condition = "attribute_exists(#pk) AND attribute_not_exists(#namespaces)"
    condition += " AND " + _unchanged(item, _SET_AT, "#at", values) + " AND " + _unchanged(item, _SET_BY, "#by", values)
    client = _dynamodb()
    try:
        client.update_item(
            TableName=_setting("AGENT_ACCESS_TABLE"),
            Key=_control_key(),
            UpdateExpression=expression,
            ConditionExpression=condition,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except client.exceptions.ConditionalCheckFailedException:
        raise _Changed from None
    return at


# ── The namespace ───────────────────────────────────────────────────────────


def _namespace_record(namespace_id: str) -> dict[str, Any] | None:
    """The namespace's record, read consistently; ``None`` when there is none. Raises when it cannot be read."""
    try:
        response = _dynamodb().get_item(
            TableName=_setting("NAMESPACES_TABLE"),
            Key={"PK": {"S": f"NS#{namespace_id}"}, "SK": {"S": "METADATA"}},
            ConsistentRead=True,
        )
    except _Answer:
        raise
    except Exception as exc:
        logger.error("agent_access_namespace_unreadable", error=type(exc).__name__)
        raise _Answer(503, "The namespace cannot be read right now; try again", "namespace_unreadable") from exc
    record = response.get("Item")
    return record if isinstance(record, dict) else None


def _gone(namespace_id: str) -> str | None:
    """Why an id in the open set no longer stands for a namespace, or ``None`` when that is not established.

    Established means: the table answered, consistently, that there is no such record
    (``not_found``; ids are random and never reused), or that the record is in one of
    the states a namespace only reaches after somebody with the right to delete it asked
    for its deletion. Anything else - ``ACTIVE``, ``ARCHIVED`` (an archived namespace can
    still be queried, and closing it is for its owner to decide), a state this function does
    not know, a record that cannot be read just now - leaves the id where it is.
    """
    try:
        record = _namespace_record(namespace_id)
    except _Answer:
        return None
    if record is None:
        return "not_found"
    status = _text(record.get("status"), 32)
    return status if status in _GONE_STATUSES else None


def _active_namespace(namespace_id: str) -> dict[str, Any]:
    """The namespace's record, or the refusal: opening needs a namespace that exists and is ACTIVE."""
    record = _namespace_record(namespace_id)
    if record is None:
        raise _Answer(404, "Namespace not found", "namespace_not_found")
    if _text(record.get("status"), 32) != "ACTIVE":
        raise _Answer(409, "Only an ACTIVE namespace can be opened to agents", "namespace_not_active")
    return record


def _label(record: dict[str, Any]) -> dict[str, Any]:
    """What the namespace is called now, kept with the opening for the agent's list of data domains."""
    label: dict[str, Any] = {}
    for key, limit in _LABEL_LIMITS.items():
        value = _text(record.get(key), limit)
        if value is not None:
            label[key] = {"S": value}
    return label


# ── The three operations ────────────────────────────────────────────────────


def _person(authorizer: dict[str, Any]) -> tuple[str, str]:
    """``(sub, e-mail)`` of the signed-in person the authorizer verified, or the refusal."""
    if authorizer.get("tokenType") != _PERSON_TOKEN:
        raise _Answer(403, "Only a signed-in person may open or close a namespace to agents", "not_a_person")
    sub = authorizer.get("sub")
    email = authorizer.get("email") or authorizer.get("userId")
    if not isinstance(sub, str) or not sub.strip() or not isinstance(email, str) or not email.strip():
        raise _Answer(403, "Only a signed-in person may open or close a namespace to agents", "no_identity")
    return sub.strip()[:_BY_LIMIT], email.strip()[:_BY_LIMIT]


def _change(method: str, namespace_id: str, authorizer: dict[str, Any]) -> dict[str, Any]:
    """Open (``PUT``) or close (``DELETE``) ``namespace_id``; returns the state afterwards."""
    if not decided_for(authorizer, method, namespace_id):
        raise _Answer(403, "Not allowed to open or close this namespace to agents", "no_decision")
    sub, email = _person(authorizer)
    opening = method == "PUT"
    record = _active_namespace(namespace_id) if opening else None
    for _attempt in range(_WRITE_ATTEMPTS):
        item = _read_control()
        current = _open_set(item)
        if opening == (namespace_id in current):
            # Already as asked: nothing is written, who opened it first and when are kept.
            return _state(namespace_id, item, can_change=True)
        # Ids whose namespace was deleted are taken out with this opening, before the count:
        # nobody can close them on a page any more, and ten of them would stop every opening.
        # Only on a real opening - a read, a closing and a repeated opening change nothing here -
        # and only after ``_active_namespace`` read this very table and found the namespace
        # that is being opened: "no such record" is then the table's answer, not a wrong table's.
        gone = {entry: why for entry in current if (why := _gone(entry)) is not None} if opening else {}
        standing = [entry for entry in current if entry not in gone]
        if opening and len(standing) >= MAX_OPEN_NAMESPACES:
            raise _Answer(
                409,
                f"{MAX_OPEN_NAMESPACES} namespaces are open to agents already, which is the limit; "
                "close one of them first",
                "limit_reached",
            )
        wanted = sorted({*standing, namespace_id}) if opening else [entry for entry in current if entry != namespace_id]
        openings = _openings(item, wanted)
        if opening:
            assert record is not None  # noqa: S101
            openings[namespace_id] = {
                "by": {"S": email},
                "sub": {"S": sub},
                "at": {"N": str(int(time.time()))},
                **_label(record),
            }
        stored = {key: {"M": value} for key, value in openings.items()}
        who = f"{_CONSOLE_WRITER}{sub}"
        try:
            at = _write(item, current, wanted, stored, who)
        except _Changed:
            continue
        except _Answer:
            raise
        except Exception as exc:
            logger.error("agent_access_write_failed", error=type(exc).__name__)
            raise _Answer(
                503, "The change could not be written; nothing was changed. Try again", "write_failed"
            ) from exc
        logger.info(
            "agent_access_changed",
            action="open" if opening else "close",
            namespace=namespace_id,
            by_sub=sub,
            by_email=email,
            previous=current,
            namespaces=wanted,
            at=at,
            identity=os.environ.get("AGENT_ACCESS_IDENTITY", ""),
        )
        if gone:
            # The other half of the record: which ids left the set with this opening, and why.
            logger.info(
                "agent_access_swept",
                removed=sorted(gone),
                reasons=gone,
                with_opening_of=namespace_id,
                by_sub=sub,
                by_email=email,
                at=at,
                identity=os.environ.get("AGENT_ACCESS_IDENTITY", ""),
            )
        # The state as it was just written (the conditional write succeeded on exactly
        # this item): a second read that failed would report a change that was made as an error.
        written = {**item, _SET_AT: {"N": str(at)}, _SET_BY: {"S": who}, _OPENINGS: {"M": stored}}
        if wanted:
            written[_NAMESPACES] = {"SS": wanted}
        else:
            written.pop(_NAMESPACES, None)
        return _state(namespace_id, written, can_change=True)
    raise _Answer(
        409,
        "The namespaces open to agents were being changed by somebody else at the same time; "
        "nothing was changed. Try again",
        "concurrent_change",
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """API Gateway proxy-integration Lambda handler for the agent-access resource."""
    method = str(event.get("httpMethod") or "").upper()
    resource = event.get("resource", "")
    path_params = event.get("pathParameters") or {}
    namespace_id = str(path_params.get("namespaceId") or "")
    request_context = event.get("requestContext")
    authorizer = request_context.get("authorizer") if isinstance(request_context, dict) else None
    authorizer = authorizer if isinstance(authorizer, dict) else {}
    try:
        if resource != RESOURCE:
            raise _Answer(404, "Unknown route", "unknown_route")
        if method != "GET" and method not in WRITE_METHODS:
            raise _Answer(405, "Method not allowed", "method_not_allowed")
        try:
            validate_namespace_id(namespace_id)
        except ValueError as exc:
            raise _Answer(400, str(exc), "invalid_namespace_id") from exc
        if method == "GET":
            state = _state(namespace_id, _read_control(), can_change=may_change(authorizer))
        else:
            state = _change(method, namespace_id, authorizer)
    except _Answer as answer:
        if method in WRITE_METHODS:
            # Somebody asked to change which namespaces agents may query and was stopped.
            logger.warning(
                "agent_access_refused",
                action="open" if method == "PUT" else "close",
                namespace=namespace_id[:64],
                by_sub=str(authorizer.get("sub") or "")[:_BY_LIMIT],
                by_email=str(authorizer.get("email") or authorizer.get("userId") or "")[:_BY_LIMIT],
                reason=answer.reason,
                status=answer.status,
            )
        return api_response(answer.status, {"message": answer.message})
    return api_response(200, {"agentAccess": state})


__all__ = ["MAX_OPEN_NAMESPACES", "RESOURCE", "handler"]
