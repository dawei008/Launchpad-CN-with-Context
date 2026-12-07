# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The two read actions of the query trace history: ``listQueryTraces`` and ``getQueryTrace``.

Interface: ``docs/cn/interfaces/query-trace-history.md``.

Who may read what is decided here, from the viewer's CURRENT rights (the
entrypoint resolves them for this request; nothing is taken from the payload):

* a viewer who may manage the namespace (platform admin, namespace owner or
  maintainer, or any role permitted ``manageNamespace``) sees every record of it;
* any other viewer admitted to the namespace sees only records whose principal
  they are, in the list (read through the per-principal index) and by id;
* a service identity is refused.

What of a record a viewer sees follows the live path's rule: step details only
with both ``viewSource`` and ``viewOntology``, the SQL only with ``viewSource``,
the SPARQL only with ``viewOntology``. A field the viewer may not see is left
out, never emptied.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog

from .query_trace_store import (
    ID_PATTERN,
    LIST_PAGE_DEFAULT,
    LIST_PAGE_MAX,
    TS_PATTERN,
    AnsweredBy,
    Entry,
    ListQuery,
    Position,
    QueryTraceStore,
    Status,
    caller_ref_of,
    iso_ms,
)
from .schema_visibility import SchemaVisibility
from .trace import without_engine_text

logger = structlog.get_logger(__name__)

LIST_ACTION = "listQueryTraces"
GET_ACTION = "getQueryTrace"
ACTIONS = (LIST_ACTION, GET_ACTION)

QUESTION_FILTER_MAX_CHARS = 200


@dataclass(frozen=True)
class Viewer:
    """Who is asking, as the entrypoint resolved it for this request."""

    # The subject id the viewer's own queries are filed under ('' when unknown).
    subject: str
    # May see every record of the namespace.
    can_manage: bool
    # Current schema rights on the namespace.
    visibility: SchemaVisibility
    # One of the deployment's configured service identities of the MCP endpoint
    # (configuration, not a role: a person granted the service's role is not one).
    is_service: bool = False
    # The viewer's grant on the namespace restricts tables or columns: a metric's
    # expression is not shown to them (the statement of a record a metric answered).
    restricted: bool = False

    @property
    def scope(self) -> str:
        """``namespace`` (every record) or ``own``."""
        return "namespace" if self.can_manage else "own"


# ── Responses ───────────────────────────────────────────────────────────────


def disabled_response(request_id: str) -> dict[str, Any]:
    """The answer of a deployment that keeps no query traces."""
    return {
        "error": "QueryTraceHistoryDisabled",
        "message": "Query trace history is not enabled in this deployment",
        "requestId": request_id,
        "statusCode": 404,
    }


def _invalid(request_id: str, field_name: str, reason: str) -> dict[str, Any]:
    return {
        "error": "ValidationError",
        "message": "Invalid request payload",
        "details": [{"field": field_name, "type": reason}],
        "requestId": request_id,
        "statusCode": 400,
    }


def _denied(request_id: str) -> dict[str, Any]:
    return {
        "error": "AccessDeniedError",
        "message": "Access denied",
        "requestId": request_id,
        "statusCode": 403,
    }


def _not_found(request_id: str) -> dict[str, Any]:
    return {
        "error": "QueryTraceNotFound",
        "message": "Query trace not found",
        "requestId": request_id,
        "statusCode": 404,
    }


def _unavailable(request_id: str) -> dict[str, Any]:
    return {
        "error": "DataSourceUnavailableError",
        "message": "Unable to read query traces",
        "requestId": request_id,
        "statusCode": 502,
    }


class _Invalid(Exception):
    """A request field that does not validate: the field's name and why."""

    def __init__(self, field_name: str, reason: str) -> None:
        super().__init__(field_name)
        self.field_name = field_name
        self.reason = reason


# ── Views ───────────────────────────────────────────────────────────────────


def _plain(value: Any) -> Any:
    """A DynamoDB number as an int."""
    return int(value) if isinstance(value, Decimal) else value


def _whole(value: Any) -> Any:
    """A DynamoDB number as an int when it is a whole number; anything else as it is."""
    return int(value) if isinstance(value, Decimal) and value == value.to_integral_value() else value


_SUMMARY_ALWAYS = (
    "requestId",
    "namespaceId",
    "ts",
    "entry",
    "mode",
    "answeredBy",
    "status",
    "totalMs",
    "stepCount",
    "truncated",
    "question",
)
_SUMMARY_OPTIONAL = ("errorType", "partial", "sessionId")
_PRINCIPAL_FIELDS = ("principal", "principalLabel")


def summary_view(item: dict[str, Any], *, with_principal: bool) -> dict[str, Any]:
    """A stored record as a list row."""
    view = {name: _plain(item[name]) for name in _SUMMARY_ALWAYS if name in item}
    if with_principal:
        view.update({name: item[name] for name in _PRINCIPAL_FIELDS if name in item})
    view.update({name: _plain(item[name]) for name in _SUMMARY_OPTIONAL if item.get(name) not in (None, False, "")})
    # The calling system's own reference: self-reported, shown as a label and
    # nothing more. Passed through the same check as when it was written, so a
    # record is never the way an unchecked value gets out.
    stored_ref = item.get("callerRef")
    if isinstance(stored_ref, dict):
        caller_ref = caller_ref_of({name: _whole(value) for name, value in stored_ref.items()})
        if caller_ref is not None:
            view["callerRef"] = caller_ref
    return view


def answer_visible(item: dict[str, Any], visibility: SchemaVisibility) -> bool:
    """Whether a record's answer may be shown to someone with ``visibility``.

    The answer was redacted for the asker's rights only: it may name what each
    right the asker held lets one see (tables with viewSource, classes with
    viewOntology). So it is shown to a viewer who holds every right the asker
    held. A record that does not say is treated as written for both rights.

    The one rule for a stored answer, and for the question a follow-up was
    restated as (written by the model from earlier answers too), wherever they
    go: ``getQueryTrace``, a restored conversation, and the earlier turns a
    follow-up question is given.
    """
    asker_source = item.get("askerViewSource") is not False
    asker_ontology = item.get("askerViewOntology") is not False
    return bool((visibility.source or not asker_source) and (visibility.ontology or not asker_ontology))


def record_view(
    item: dict[str, Any], visibility: SchemaVisibility, *, restricted: bool = False, own: bool = True
) -> tuple[dict[str, Any], list[str]]:
    """A stored record as ``getQueryTrace`` returns it to a viewer with ``visibility``.

    ``restricted`` is whether the viewer's grant restricts tables or columns. The
    statement of a record a metric answered is that metric's expression, text a
    person wrote: such a viewer is not shown it, whoever asked.

    ``own`` is whether the viewer asked the question. What a record holds was made
    for its asker: the writers of an asker without a restriction are handed metric
    statements and sampled values, their statements are judged by the asker's grant,
    and the answer is the asker's data. A restricted viewer of somebody else's record
    (one who may manage the data domain) is therefore shown how it went and nothing
    that was written or answered: no statement, no step detail, no answer.

    Returns:
        The record and the names of the parts it has that this viewer may not see.
    """
    others = restricted and not own
    withheld: list[str] = []
    view = summary_view(item, with_principal=True)
    if "originalStepCount" in item:
        view["originalStepCount"] = _plain(item["originalStepCount"])

    if item.get("interpretedQuestion"):
        # The question a follow-up was restated as. The model wrote it from the
        # asker's earlier turns, answers included, so it goes where an answer goes.
        if answer_visible(item, visibility) and not others:
            view["interpretedQuestion"] = item["interpretedQuestion"]
        else:
            withheld.append("interpretedQuestion")
    if item.get("answerPreview"):
        if answer_visible(item, visibility) and not others:
            view["answerPreview"] = item["answerPreview"]
        else:
            withheld.append("answerPreview")
    row_count = _plain(item.get("rowCount"))
    if isinstance(row_count, int) and not isinstance(row_count, bool):
        # An answer of rows: how many the asker received (the rows are not stored).
        # It goes where an answer goes.
        if answer_visible(item, visibility) and not others:
            view["rowCount"] = row_count
        else:
            withheld.append("rowCount")
    if item.get("sql"):
        metric_expression = item.get("answeredBy") == AnsweredBy.TIER1.value
        if visibility.source and not others and not (restricted and metric_expression):
            view["sql"] = item["sql"]
        else:
            withheld.append("sql")
    if item.get("sparql"):
        if visibility.ontology and not others:
            view["sparql"] = item["sparql"]
        else:
            withheld.append("sparql")

    try:
        steps = json.loads(item.get("steps") or "[]")
    except (TypeError, ValueError):
        steps = []
    if not isinstance(steps, list):
        steps = []
    steps = [s for s in steps if isinstance(s, dict)]
    if not visibility.full or others:
        # The live path's rule (schema_visibility.scrub_trace_step): name, status
        # and timings stay, the detail goes.
        if any("detail" in s for s in steps):
            withheld.insert(0, "steps.detail")
        steps = [{k: v for k, v in s.items() if k != "detail"} for s in steps]
    elif restricted:
        # What an engine said about a failed statement can quote a value of a row, and
        # the statement is text a person or the model wrote: a viewer whose grant
        # restricts tables or columns is given neither, whoever asked.
        kept = [{**s, "detail": without_engine_text(s["detail"])} if "detail" in s else s for s in steps]
        if kept != steps:
            withheld.insert(0, "steps.engineText")
        steps = kept
    view["steps"] = steps

    ttl = _plain(item.get("ttl"))
    if isinstance(ttl, int):
        view["expiresAt"] = iso_ms(datetime.fromtimestamp(ttl, UTC))
    view["schemaVersion"] = _plain(item.get("schemaVersion", 1))
    order = ("steps.detail", "steps.engineText", "sql", "sparql", "interpretedQuestion", "answerPreview", "rowCount")
    return view, sorted(withheld, key=order.index)


# ── Validation ──────────────────────────────────────────────────────────────


def _moment(payload: dict, field_name: str) -> datetime | None:
    raw = payload.get(field_name)
    if raw is None:
        return None
    if not isinstance(raw, str) or not 10 <= len(raw) <= 40:
        raise _Invalid(field_name, "datetime_type")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise _Invalid(field_name, "datetime_parsing") from None
    if parsed.tzinfo is None:
        raise _Invalid(field_name, "timezone_required")
    return parsed.astimezone(UTC)


def _choice(payload: dict, field_name: str, allowed: type) -> str | None:
    raw = payload.get(field_name)
    if raw is None:
        return None
    if not isinstance(raw, str) or raw not in {str(member) for member in allowed}:
        raise _Invalid(field_name, "enum")
    return raw


def _list_query(payload: dict, namespace: str, viewer: Viewer, retention_days: int, now: datetime) -> ListQuery:
    end = _moment(payload, "to")
    start = _moment(payload, "from")
    if end is None:
        end = now
    if start is None:
        start = end - timedelta(days=retention_days)
    if start > end:
        raise _Invalid("from", "after_to")
    # No record is older than the retention period or newer than now: a wider
    # range is narrowed, which also bounds the number of day partitions read.
    oldest = now - timedelta(days=retention_days + 1)
    start = max(start, oldest)
    end = min(end, now + timedelta(minutes=5))

    limit = payload.get("limit", LIST_PAGE_DEFAULT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= LIST_PAGE_MAX:
        raise _Invalid("limit", "range")

    mine = payload.get("mine", False)
    if mine is None:
        mine = False
    if not isinstance(mine, bool):
        raise _Invalid("mine", "bool_type")

    contains = payload.get("questionContains")
    if contains is not None:
        if not isinstance(contains, str):
            raise _Invalid("questionContains", "string_type")
        contains = contains.strip()
        if not 1 <= len(contains) <= QUESTION_FILTER_MAX_CHARS:
            raise _Invalid("questionContains", "length")

    position = None
    token = payload.get("nextToken")
    if token is not None:
        try:
            position = Position.decode(token)
        except ValueError:
            raise _Invalid("nextToken", "invalid") from None
        first_day, last_day = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
        if not first_day <= position.day <= last_day:
            raise _Invalid("nextToken", "out_of_range")
        if position.sort_key and position.sort_key[:10].replace("-", "") != position.day:
            raise _Invalid("nextToken", "invalid")

    return ListQuery(
        namespace_id=namespace,
        start=start,
        end=end,
        limit=limit,
        entry=_choice(payload, "entry", Entry),
        answered_by=_choice(payload, "answeredBy", AnsweredBy),
        status=_choice(payload, "status", Status),
        question_contains=contains,
        # A viewer who may see the whole namespace reads it, and ``mine`` narrows their
        # page to their own records. Anyone else reads their own records and nothing
        # else, whatever ``mine`` says (``ListQuery.own``).
        subject=(viewer.subject or None) if mine or not viewer.can_manage else None,
        position=position,
        own=not viewer.can_manage,
    )


# ── Actions ─────────────────────────────────────────────────────────────────


def _refusal(viewer: Viewer, request_id: str) -> dict[str, Any] | None:
    """Who may not use these actions at all, whatever the record."""
    if viewer.can_manage:
        return None
    if viewer.is_service:
        # A service identity is not a person looking at a page.
        return _denied(request_id)
    if not viewer.subject:
        # Without an identity "their own records" has no meaning.
        return _denied(request_id)
    return None


async def handle_list_query_traces(
    payload: dict, request_id: str, namespace: str, viewer: Viewer, store: QueryTraceStore
) -> dict[str, Any]:
    """One page of the namespace's query records the viewer may see."""
    refused = _refusal(viewer, request_id)
    if refused is not None:
        return refused
    scope_only = payload.get("scopeOnly", False)
    if scope_only is None:
        scope_only = False
    if not isinstance(scope_only, bool):
        return _invalid(request_id, "scopeOnly", "bool_type")
    if scope_only:
        # What this viewer may see here, and nothing else: the table is not touched.
        # The web app asks this to decide whether to show the page's navigation entry.
        return {
            "scope": viewer.scope,
            "retentionDays": store.retention_days,
            "requestId": request_id,
            "statusCode": 200,
        }
    # A viewer who may not see the whole namespace lists their own records. They are
    # read through the per-principal index, never found among everybody's: such a
    # read would leave behind a resume position and a count that say something about
    # other people's queries (``QueryTraceStore._list_own_sync``).
    try:
        query = _list_query(payload, namespace, viewer, store.retention_days, datetime.now(UTC))
    except _Invalid as exc:
        return _invalid(request_id, exc.field_name, exc.reason)
    try:
        page = await store.list(query)
    except Exception as exc:
        logger.warning("query_trace_list_failed", namespace=namespace, error=type(exc).__name__, request_id=request_id)
        return _unavailable(request_id)
    return {
        "items": [summary_view(item, with_principal=viewer.can_manage) for item in page.items],
        "nextToken": page.next_position.encode() if page.next_position is not None else None,
        "scope": viewer.scope,
        "scanned": page.scanned,
        "retentionDays": store.retention_days,
        "requestId": request_id,
        "statusCode": 200,
    }


async def handle_get_query_trace(
    payload: dict, request_id: str, namespace: str, viewer: Viewer, store: QueryTraceStore
) -> dict[str, Any]:
    """One record of the namespace, if the viewer may see it."""
    refused = _refusal(viewer, request_id)
    if refused is not None:
        return refused
    # Not ``requestId``: the entrypoint reads that field of any payload as the id
    # of the call itself.
    wanted = payload.get("traceRequestId")
    if not isinstance(wanted, str) or not ID_PATTERN.fullmatch(wanted):
        return _invalid(request_id, "traceRequestId", "pattern_mismatch")
    # Optional: the record's start time, as a list row gives it. With it the record
    # is opened by its key, which tells apart two records filed under one request id.
    ts = payload.get("ts")
    if ts is not None and (not isinstance(ts, str) or not TS_PATTERN.fullmatch(ts)):
        return _invalid(request_id, "ts", "datetime_format")
    try:
        # A viewer who may not see the namespace is given their own record of that id
        # if there is one, whatever else was filed under it since.
        item, same_id = await store.find(
            namespace, wanted, subject=None if viewer.can_manage else viewer.subject, ts=ts
        )
    except Exception as exc:
        logger.warning("query_trace_get_failed", namespace=namespace, error=type(exc).__name__, request_id=request_id)
        return _unavailable(request_id)
    if item is None:
        return _not_found(request_id)
    if not viewer.can_manage and item.get("principal") != viewer.subject:
        # The same answer as for a record that does not exist.
        return _not_found(request_id)
    trace, withheld = record_view(
        item, viewer.visibility, restricted=viewer.restricted, own=item.get("principal") == viewer.subject
    )
    response: dict[str, Any] = {"trace": trace, "withheld": withheld, "requestId": request_id, "statusCode": 200}
    if viewer.can_manage and same_id > 1:
        # Only to someone who may see them all: more records carry this request id;
        # this is the newest. Each can be opened with its ``ts``.
        response["sameRequestIdCount"] = same_id
    return response
