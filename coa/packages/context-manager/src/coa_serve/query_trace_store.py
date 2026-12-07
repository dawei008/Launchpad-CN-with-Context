# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Query trace history: one stored record per resolved query.

Interface:
``docs/cn/interfaces/query-trace-history.md``.

Active only when ``QUERY_TRACES_TABLE`` is set (deployment switch
``query_trace_history``, off by default): without it serve builds no store,
writes nothing and answers the two read actions with ``QueryTraceHistoryDisabled``.

Three rules shape this module:

* **A query never fails and is not noticeably delayed because of its trace.**
  The record is built and written on a worker thread; the request waits for it
  at most :data:`WRITE_WAIT_BUDGET_S`, and the write has its own client with
  short timeouts and a single attempt (the shared default client can hold a
  thread for 20 seconds). Every failure is swallowed and logged.
* **What nobody may see is never stored**: exception messages, prompts, result
  rows, document chunks. Step details pass a deny-pattern scrub
  (:func:`scrub_text`), and a detail whose producer is not classified in
  :data:`STEP_DETAIL_CLASSES` is not stored at all.
* **What depends on the viewer is stored and filtered when read** (table names,
  SQL, model reasoning): see ``query_trace_actions``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

import boto3
import structlog
from boto3.dynamodb.conditions import Attr, ConditionBase, Key
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError
from coa_common import sync_boto_config

logger = structlog.get_logger(__name__)

SCHEMA_VERSION = 1

# ── Settings ────────────────────────────────────────────────────────────────

RETENTION_DAYS_DEFAULT = 30
RETENTION_DAYS_MIN = 1
RETENTION_DAYS_MAX = 90

# How long a request waits for its trace to be written before it answers.
# A warm write takes single-digit milliseconds, the first call of a fresh
# microVM 200 ms or more, which is why the client is created and warmed at
# startup. Measure it on the deployment (warm at 3, 8 and 32 KB; first writes
# in fresh sessions) and change it here.
WRITE_WAIT_BUDGET_S = 0.25
# The write's own client: one attempt, about a second to connect and to answer,
# so a stuck write frees its worker thread after two seconds at most.
WRITE_CONNECT_TIMEOUT_S = 1.0
WRITE_READ_TIMEOUT_S = 1.0

# One stored record (DynamoDB allows 400 KB; this bounds cost and page size).
MAX_ITEM_BYTES = 32 * 1024
MAX_STEPS = 100
ANSWER_PREVIEW_CHARS = 1000
# A follow-up as it was restated before it was resolved (``followup_rewrite``).
INTERPRETED_QUESTION_CHARS = 1000
REWRITE_STEP = "query.rewrite"
# Truncation stages (see _fit).
_CUT_DETAIL_STRING_CHARS = 200
_CUT_ANSWER_PREVIEW_CHARS = 200
_CUT_STATEMENT_CHARS = 4000

# listQueryTraces: bounds of one request.
LIST_MAX_RECORDS_READ = 2000
LIST_TIME_BUDGET_S = 10.0
LIST_PAGE_DEFAULT = 50
LIST_PAGE_MAX = 100
_LIST_QUERY_PAGE = 500

REQUEST_ID_INDEX = "requestId-index"
_MAX_INDEX_PAGES = 10

# A person's own records, newest first: partition key ``principal`` (the subject id
# a record is filed under), sort key ``sk``. A listing for someone who may not see
# the whole namespace reads this index and nothing else, so it never touches a
# record of anybody else: no count, no resume position and no read time of such a
# listing says anything about another person's queries.
OWN_INDEX = "principal-index"

# A session's turns (follow-up context of the playground, and restoring a
# conversation): how far back they are looked for, and the bounds of one read.
# Records are filed by namespace and UTC day, so a day of look-back is at most two
# partitions. A read that reaches a bound returns what it has.
SESSION_LOOKBACK_HOURS = 24
SESSION_TURNS_MAX = 50
SESSION_MAX_RECORDS_READ = 1000
_SESSION_QUERY_PAGE = 200
# The follow-up read is on a question's path: about a second, then no context.
SESSION_FAST_READ_BUDGET_S = 1.0

# Ids as they may appear in keys: the namespace pattern of the entrypoint, and a
# request or session id (a UUID, a ULID, or what a caller sent in their place).
ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

# Writes and reads have a pool each: a slow list or get must not make a query's
# write queue behind it and wait out its budget.
_WRITE_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="query-trace-write")
_READ_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="query-trace-read")
# The follow-up read has its own pool for the same reason: it must wait neither
# behind a slow list nor behind the writes of other queries.
_CONTEXT_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="query-trace-context")

# getQueryTrace: how many records filed under one request id are looked at. A
# request id can be chosen by the caller, so several records can share one.
MAX_SAME_ID_RECORDS = 100
# ASCII digits only: \d also matches the digits of other scripts, which would
# pass the pattern and then build a key no record has.
TS_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$")


class Entry(StrEnum):
    """The path a query took into serve."""

    PLAYGROUND = "playground"
    MCP = "mcp"
    MCP_SERVICE = "mcp-service"
    API = "api"


class Status(StrEnum):
    """How a query ended."""

    OK = "ok"
    NO_RESULT = "no_result"
    DENIED = "denied"
    TIMEOUT = "timeout"
    ERROR = "error"
    CANCELLED = "cancelled"


class AnsweredBy(StrEnum):
    """Which tier produced the answer."""

    TIER1 = "tier1"
    TIER2_SQL = "tier2-sql"
    TIER2_VKG = "tier2-vkg"
    TIER2_SPARQL = "tier2-sparql"
    TIER3 = "tier3"
    DEEP_REASONING = "deep-reasoning"
    NONE = "none"


MODES = ("standard", "deep-reasoning")

# Error type names a record may carry. Anything else is stored as InternalError:
# the field holds a type name, never a message.
ERROR_TYPES = frozenset(
    {
        "NoResultError",
        "AccessDeniedError",
        "TimeoutError",
        "ClientDisconnected",
        "QueryTranslationError",
        "AmbiguousReferenceError",
        "DataSourceUnavailableError",
        "StatementFailedError",
        "ReadOnlyError",
        "InternalError",
    }
)

# The step the store appends to a query that ended without an answer. A step is
# recorded when it ends, so the step that was running is not in the list; this
# marks where the list stops.
CLOSING_STEP = "query.aborted"

# Statuses after which a step's detail is kept longest when a record is cut.
_FAILURE_STATUSES = frozenset({"error", "failed", "denied", "deny", "timeout", "degraded"})


# ── What a step detail may hold, by producer ────────────────────────────────


class DetailClass(StrEnum):
    """The most sensitive kind of content a step's detail can carry.

    Every class but ``ANSWER_COPY`` is stored (after :func:`scrub_text`) and is
    returned only to a viewer who holds both ``viewSource`` and ``viewOntology``.
    The class says why; ``tests/unit/test_query_trace_detail_producers.py`` keeps
    the table complete.
    """

    STRUCTURED = "structured"  # counts, flags, fixed codes, exception type names
    SCHEMA = "schema"  # table, metric, source, class or edge names
    PRINCIPAL = "principal"  # the asker's display name with an allow/deny decision
    REFUSAL = "refusal"  # firewall reason or ambiguity text: names the table refused or in doubt
    QUESTION = "question"  # the question or a sub-question
    MODEL_TEXT = "model_text"  # text the model wrote: reasoning, sufficiency, stability
    TOOL_SUMMARY = "tool_summary"  # a tool's own summary: counts, document keys, chunk ids, type names
    ANSWER_COPY = "answer_copy"  # a second copy of the answer: NOT stored


_S, _SC, _P, _R, _Q, _M, _T = (
    DetailClass.STRUCTURED,
    DetailClass.SCHEMA,
    DetailClass.PRINCIPAL,
    DetailClass.REFUSAL,
    DetailClass.QUESTION,
    DetailClass.MODEL_TEXT,
    DetailClass.TOOL_SUMMARY,
)

STEP_DETAIL_CLASSES: dict[str, DetailClass] = {
    # Shared
    "session.context": _S,  # how many earlier turns of the session the question was given: a count
    "query.rewrite": _M,  # the follow-up as asked and as the model restated it
    "query.embed": _S,
    "routing.select": _S,
    "response.assemble": _S,
    # Tier 1
    "t1.metric_match": _SC,  # metric name; the question when a qualifier cannot be applied
    "t1.authorize": _R,  # principal, decision, deny reason
    "t1.firewall": _R,
    "t1.execute": _SC,
    # Tier 2, NL to SQL
    "t2.sql.generate": _SC,
    "t2.sql.authorize": _P,
    "t2.sql.firewall": _R,
    "t2.sql.execute": _R,  # tables; the ambiguity text of an unqualifiable reference
    "t2.sql.vote": _S,
    "t2.sql.failed": _S,
    # Tier 2, VKG (Ontop)
    "t2.vkg.context": _S,
    "t2.vkg.translate": _S,
    "t2.vkg.validate": _S,
    "t2.vkg.compile": _SC,
    "t2.vkg.authorize": _P,
    "t2.vkg.firewall": _R,
    "t2.vkg.execute": _R,
    "t2.vkg.retry": _R,  # "retry also failed: Firewall denied: ..."
    "t2.vkg.failed": _S,
    # Tier 2, native SPARQL
    "t2.sparql.context": _S,
    "t2.sparql.translate": _S,
    "t2.sparql.validate": _S,
    "t2.sparql.firewall": _S,
    "t2.sparql.execute": _SC,
    "t2.sparql.failed": _S,
    "t2.strategy_selected": _S,
    # The SQL generator's own stages (carried in a Tier 2 result's steps)
    "embed": _S,
    "retrieve": _S,
    "retrieve_uploaded": _S,
    "graph_expand": _S,
    "graph_expand_ontology": _S,
    "table_placements": _S,
    "same_name_partial": _S,
    "same_name_tables": _S,
    "generate_sql": _S,
    # Tier 3
    "t3.retrieve": _S,
    "t3.vector_search": _S,
    "t3.graph_traverse": _S,
    "t3.catalog_context": _S,
    "t3.synthesize": _S,
    "lexical_baseline_retrieve": _S,
    "answer_language": _S,
    # Deep Reasoning (names are plain strings, outside step_ids.py)
    "agentic_session_start": _Q,
    "decompose": _Q,
    "subquestion_start": _Q,
    "subquestion_stop": _S,
    "option_unavailable": _S,
    "tools_gated": _S,
    "ontology_preload": _T,
    "ontology_resolved": _S,
    "ontology_edge_filter": _SC,
    "present_edges_discovered": _SC,
    "find_documents_preload": _T,
    "prefetch_sql": _T,
    "prefetch_sql_late": _T,
    "prefetch_read_documents": _T,
    "prefetch_done": _S,
    "pending_sql_wait": _S,
    "sql_result_check": _M,
    "sql_result_revise": _T,
    "next_step_select": _M,
    "unknown_fields_dropped": _T,
    "ad_hoc_query": _S,
    "exploration_branch": _M,
    "sufficiency_guard": _M,
    "sufficiency_confidence_hold": _M,
    "answer_stability": _M,
    "stop_signals": _S,
    "no_progress_step": _S,
    "budget_spent": _S,
    "agentic_final_semantic_search": _T,
    "agentic_retrieval_stop": _S,
    "synthesis_context_capped": _S,
    "agentic_supporting_content": _S,
    "agentic_working_answer": DetailClass.ANSWER_COPY,
    "llm_synthesize": _S,
}

# Deep Reasoning records a tool call under the tool's own name. These are the
# tools serve registers; a retrieval strategy tool is named ``strategy:<value>``.
TOOL_STEP_NAMES = frozenset(
    {
        "vector_search",
        "chunk_window",
        "read_document",
        "find_documents",
        "graph_traversal",
        "ontology_lookup",
        "nl_to_sql",
        "nl_to_sparql",
    }
)
TOOL_STEP_PREFIX = "strategy:"


def detail_class(step: str) -> DetailClass | None:
    """The class of ``step``'s detail, or None for a producer nobody classified."""
    known = STEP_DETAIL_CLASSES.get(step)
    if known is not None:
        return known
    if step in TOOL_STEP_NAMES or step.startswith(TOOL_STEP_PREFIX):
        return DetailClass.TOOL_SUMMARY
    return None


# ── Deny-pattern scrub ──────────────────────────────────────────────────────
# A safety net, not the protection: by the code no producer emits any of
# these. It costs nothing.

REDACTED = "[redacted]"

# Always applied: nothing a user asks or is answered legitimately has this shape.
_DENY_ALWAYS = (
    # An ARN of any partition.
    re.compile(r"\barn:aws[a-z-]*:[A-Za-z0-9-]*:[A-Za-z0-9-]*:\d*:[^\s\"'<>,;)\]}]+"),
    # AWS service hosts of either partition, and private host names.
    re.compile(r"\b[A-Za-z0-9][A-Za-z0-9.-]*\.amazonaws\.[a-z]{2,3}(?:\.cn)?\b"),
    re.compile(r"\b[A-Za-z0-9][A-Za-z0-9.-]*\.internal\b"),
    # Access key ids and the other IAM unique-id prefixes.
    re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AGPA|ANPA|AIPA)[A-Z0-9]{16}\b"),
    # A signed token (three base64url segments).
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
)
# Applied to step details and error fields only. These two also blank
# business values (a 12-digit order or phone number, a dotted version), so
# the answer preview and the question do not pass through them.
_DENY_DETAIL_ONLY = (
    re.compile(r"(?<!\d)\d{12}(?!\d)"),  # an account id
    re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),  # an IPv4 address
)


def scrub_text(text: str, *, detail: bool = True) -> str:
    """Replace what matches the deny patterns by ``[redacted]``.

    Args:
        text: The string to clean.
        detail: True for a step detail or an error field (every pattern). False
            for the answer preview (the account-id and IPv4 patterns are left
            out: they would blank business values).
    """
    for pattern in _DENY_ALWAYS:
        text = pattern.sub(REDACTED, text)
    if detail:
        for pattern in _DENY_DETAIL_ONLY:
            text = pattern.sub(REDACTED, text)
    return text


def _scrub_value(value: Any, *, max_chars: int | None = None, depth: int = 0) -> Any:
    """Scrub every string in a detail, at any depth; optionally cut each to ``max_chars``."""
    if isinstance(value, str):
        cleaned = scrub_text(value)
        if max_chars is not None and len(cleaned) > max_chars:
            cleaned = cleaned[:max_chars] + "..."
        return cleaned
    if depth >= 6:
        # A detail is one or two levels deep; anything deeper is not one.
        return None
    if isinstance(value, dict):
        return {str(k)[:128]: _scrub_value(v, max_chars=max_chars, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v, max_chars=max_chars, depth=depth + 1) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # Anything else (an enum, a Decimal) by its text.
    return _scrub_value(str(value), max_chars=max_chars, depth=depth)


# ── Caller reference ────────────────────────────────────────────────────────
# What a calling system says about its own side of a query (Launchpad: the
# agent, its conversation and the turn), so that a record can be matched with
# that system's trace. Self-reported and for display only: it is stored and
# returned, never compared with anything, and takes part in no decision about
# who may ask or see what (interface document, section 5.4).

CALLER_REF_ID_FIELDS = ("agentId", "sessionId")
CALLER_REF_TURN_MAX = 1_000_000
# A caller's own ids: what a request id may hold, and the underscore (conversation ids of the console).
CALLER_REF_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
CALLER_REF_TURN_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _is_caller_id(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value)) and scrub_text(value, detail=False) == value


def caller_ref_of(raw: Any) -> dict[str, Any] | None:
    """The caller reference in ``raw`` in its stored shape, or None when nothing of it can be kept.

    Never raises and never refuses: a field that is not exactly as documented is
    left out, and so is any field nobody documented. An id is 1 to 128 of the
    characters a request id may hold, or underscores, and must pass the deny patterns
    unchanged (an ARN fits those characters). ``turn`` is a whole number from 0 to a
    million, or an opaque id of at most 64 such characters for a caller that numbers
    nothing.
    """
    if not isinstance(raw, dict):
        return None
    ref: dict[str, Any] = {}
    for name in CALLER_REF_ID_FIELDS:
        value = raw.get(name)
        if _is_caller_id(value, CALLER_REF_ID_PATTERN):
            ref[name] = value
    turn = raw.get("turn")
    numbered = isinstance(turn, int) and not isinstance(turn, bool) and 0 <= turn <= CALLER_REF_TURN_MAX
    if numbered or _is_caller_id(turn, CALLER_REF_TURN_PATTERN):
        ref["turn"] = turn
    return ref or None


# ── The record ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QueryTraceInput:
    """What the entrypoint knows about a finished query. Holds no exception and no message."""

    request_id: str
    namespace_id: str
    started_at: datetime
    entry: str
    # The asker: the subject id their queries are filed under, and their display name.
    subject: str
    subject_label: str
    question: str
    status: str
    total_ms: int
    # ``TraceCollector.steps_with_offsets``: the steps as a response carries them, plus atMs.
    steps: list[dict] = field(default_factory=list)
    error_type: str | None = None
    session_id: str | None = None
    mode: str = "standard"
    answered_by: str = AnsweredBy.NONE
    # The answer as the asker received it (after the schema scrub), and the schema
    # rights the asker had then: the answer may name whatever those rights let them
    # see. Without a statement the asker is taken to have had both.
    answer: str | None = None
    asker_view_source: bool = True
    asker_view_ontology: bool = True
    # The statements as generated, before the response gates.
    sql: str | None = None
    sparql: str | None = None
    partial: bool = False
    # How many result rows the asker received, when the answer was rows. A count:
    # the rows themselves are never stored.
    row_count: int | None = None
    # What the calling system said about its own side (``callerRef`` of the
    # request, unchecked): build_record keeps what caller_ref_of accepts.
    caller_ref: Any = None
    # The stand-alone question a follow-up was restated as, when it was (the
    # question the tiers resolved). ``question`` stays the question as asked.
    interpreted_question: str | None = None


def iso_ms(moment: datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC: fixed width, so it sorts as time."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def partition_key(namespace_id: str, day: str) -> str:
    """Key of one namespace's records of one UTC day (``yyyymmdd``)."""
    return f"NS#{namespace_id}#D#{day}"


def namespace_key_prefix(namespace_id: str) -> str:
    """What every partition key of a namespace starts with."""
    return f"NS#{namespace_id}#D#"


def _stored_step(step: dict, *, keep_detail: bool) -> dict[str, Any]:
    """One step in its stored shape: name, status, timing, and its detail when it may be kept."""
    name = scrub_text(str(step.get("step") or "unknown"))[:128]
    stored: dict[str, Any] = {
        "step": name,
        "status": scrub_text(str(step.get("status") or "unknown"))[:64],
        "durationMs": _as_int(step.get("durationMs")),
        "atMs": _as_int(step.get("atMs")),
    }
    for key in ("toolUsed", "parallelGroup", "graphSeedMode"):
        value = step.get(key)
        if isinstance(value, str) and value:
            stored[key] = scrub_text(value)[:128]
    if isinstance(step.get("wallMs"), int) and not isinstance(step.get("wallMs"), bool):
        stored["wallMs"] = step["wallMs"]
    detail = step.get("detail")
    if keep_detail and detail not in (None, "", {}, []):
        cls = detail_class(name)
        if cls is None:
            # A producer nobody classified: its detail is not stored. The producer
            # test fails for it; this keeps a missed one out of the table meanwhile.
            logger.warning("query_trace_unclassified_step_detail_dropped", step=name)
        elif cls is not DetailClass.ANSWER_COPY:
            stored["detail"] = _scrub_value(detail)
    return stored


def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _utf8(text: str) -> int:
    return len(text.encode("utf-8"))


def item_size(item: dict[str, Any]) -> int:
    """Size of an item as DynamoDB counts it: attribute names plus values, UTF-8."""
    total = 0
    for name, value in item.items():
        total += _utf8(name)
        if isinstance(value, bool):
            total += 1
        elif isinstance(value, str):
            total += _utf8(value)
        else:
            total += len(str(value)) + 1
    return total


def _dump_steps(steps: list[dict]) -> str:
    return json.dumps(steps, ensure_ascii=False, separators=(",", ":"), default=str)


def build_record(inp: QueryTraceInput, retention_days: int = RETENTION_DAYS_DEFAULT) -> dict[str, Any]:
    """Build the item to store for one query: redacted, classified and within the size limit.

    Raises:
        ValueError: If the request id or the namespace id cannot be a key.
    """
    if not isinstance(inp.request_id, str) or not ID_PATTERN.fullmatch(inp.request_id):
        raise ValueError("request id cannot be stored")
    if not isinstance(inp.namespace_id, str) or not ID_PATTERN.fullmatch(inp.namespace_id):
        raise ValueError("namespace id cannot be stored")

    started = inp.started_at.astimezone(UTC)
    ts = iso_ms(started)
    status = inp.status if inp.status in set(Status) else Status.ERROR
    answered = status == Status.OK
    # A denied query keeps step names, statuses and timing only: a denial's
    # detail is the name of the table the asker was refused.
    keep_detail = status != Status.DENIED

    steps = [_stored_step(s, keep_detail=keep_detail) for s in inp.steps if isinstance(s, dict)]
    total_ms = _as_int(inp.total_ms)
    if not answered:
        steps.append({"step": CLOSING_STEP, "status": str(status), "durationMs": 0, "atMs": total_ms})

    question = str(inp.question or "")
    item: dict[str, Any] = {
        "pk": partition_key(inp.namespace_id, started.strftime("%Y%m%d")),
        "sk": f"{ts}#{inp.request_id}",
        "requestId": inp.request_id,
        "namespaceId": inp.namespace_id,
        "ts": ts,
        "entry": inp.entry if inp.entry in set(Entry) else Entry.API.value,
        # ``principal`` is the subject id (the key of "my own records"); the name
        # shown to people is ``principalLabel``, which comes from display_principal().
        "principal": str(inp.subject or "unknown")[:256],
        "principalLabel": str(inp.subject_label or inp.subject or "unknown")[:256],
        "mode": inp.mode if inp.mode in MODES else "standard",
        "answeredBy": (inp.answered_by if inp.answered_by in set(AnsweredBy) else AnsweredBy.NONE.value)
        if answered
        else AnsweredBy.NONE.value,
        "status": str(status),
        "totalMs": total_ms,
        "question": question,
        "questionLower": question.lower(),
        "askerViewSource": bool(inp.asker_view_source),
        "askerViewOntology": bool(inp.asker_view_ontology),
        "ttl": int(started.timestamp()) + retention_days * 86400,
        "schemaVersion": SCHEMA_VERSION,
    }
    if status != Status.OK:
        item["errorType"] = inp.error_type if inp.error_type in ERROR_TYPES else "InternalError"
    if inp.partial:
        item["partial"] = True
    if isinstance(inp.session_id, str) and ID_PATTERN.fullmatch(inp.session_id):
        item["sessionId"] = inp.session_id
    caller_ref = caller_ref_of(inp.caller_ref)
    if caller_ref is not None:
        item["callerRef"] = caller_ref
    if isinstance(inp.interpreted_question, str) and inp.interpreted_question.strip():
        # Kept for a query that failed too: what was resolved is then the first thing to look at.
        item["interpretedQuestion"] = scrub_text(inp.interpreted_question[:INTERPRETED_QUESTION_CHARS], detail=False)
    if answered and inp.answer:
        item["answerPreview"] = scrub_text(str(inp.answer)[:ANSWER_PREVIEW_CHARS], detail=False)
    if answered and isinstance(inp.row_count, int) and not isinstance(inp.row_count, bool) and inp.row_count >= 0:
        # An answer of rows has no text to keep a start of. The count says what
        # the asker received; the history still holds no row.
        item["rowCount"] = inp.row_count
    if answered and inp.sql:
        item["sql"] = str(inp.sql)
    if answered and inp.sparql:
        item["sparql"] = str(inp.sparql)

    _fit(item, steps)
    return item


def _fit(item: dict[str, Any], steps: list[dict]) -> None:
    """Set ``steps``, ``stepCount`` and ``truncated`` on ``item``, cutting until it fits.

    Order: at most 100 steps; detail strings to 200
    characters; details of successful steps dropped, oldest first; the answer
    preview to 200 characters and each statement to 4,000; every remaining
    detail dropped. Two more stages exist for a record that still does not fit
    (a 4,000-character question in a wide script): the answer preview and the
    statements go, then steps from the end.
    """
    original_count = len(steps)

    def place() -> bool:
        item["steps"] = _dump_steps(steps)
        item["stepCount"] = len(steps)
        return item_size(item) <= MAX_ITEM_BYTES

    item["truncated"] = False
    if place():
        return
    item["truncated"] = True

    # 1. At most 100 steps. The closing marker of a failed query stays last.
    if len(steps) > MAX_STEPS:
        closing = steps[-1] if steps[-1].get("step") == CLOSING_STEP else None
        del steps[MAX_STEPS - (1 if closing else 0) :]
        if closing:
            steps.append(closing)
        item["originalStepCount"] = original_count
        if place():
            return

    # 2. Every string inside a detail to 200 characters.
    for step in steps:
        if "detail" in step:
            step["detail"] = _scrub_value(step["detail"], max_chars=_CUT_DETAIL_STRING_CHARS)
    if place():
        return

    # 3. Details of successful steps, oldest first.
    for step in steps:
        if "detail" in step and step.get("status") not in _FAILURE_STATUSES:
            del step["detail"]
            if place():
                return

    # 4. The answer preview and the statements.
    if "answerPreview" in item:
        item["answerPreview"] = item["answerPreview"][:_CUT_ANSWER_PREVIEW_CHARS]
    for key in ("sql", "sparql"):
        if key in item:
            item[key] = item[key][:_CUT_STATEMENT_CHARS]
    if place():
        return

    # 5. Every remaining detail: name, status and timing only.
    for step in steps:
        step.pop("detail", None)
    if place():
        return

    # Beyond the five stages above, for the extreme case only.
    for key in ("answerPreview", "sql", "sparql", "interpretedQuestion"):
        item.pop(key, None)
    if place():
        return
    item.setdefault("originalStepCount", original_count)
    while steps:
        del steps[len(steps) // 2 :]
        if place():
            return
    place()


# ── Paging token ────────────────────────────────────────────────────────────


_SORT_KEY_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z#[A-Za-z0-9._:-]{1,128}"
)


@dataclass(frozen=True)
class Position:
    """Where a listing continues: a UTC day, and the sort key already returned ('' = the day's start)."""

    day: str
    sort_key: str = ""

    def encode(self) -> str:
        """The opaque token a client sends back."""
        raw = json.dumps({"d": self.day, "s": self.sort_key}, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, token: str) -> Position:
        """Parse a token.

        Raises:
            ValueError: If it is not one this module produced.
        """
        if not isinstance(token, str) or not 1 <= len(token) <= 1024:
            raise ValueError("token")
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("token") from None
        if not isinstance(data, dict) or set(data) != {"d", "s"}:
            raise ValueError("token")
        day, sort_key = data["d"], data["s"]
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day):
            raise ValueError("token")
        if not isinstance(sort_key, str) or len(sort_key) > 200:
            raise ValueError("token")
        if sort_key and not _SORT_KEY_PATTERN.fullmatch(sort_key):
            raise ValueError("token")
        return cls(day=day, sort_key=sort_key)


@dataclass(frozen=True)
class ListQuery:
    """One ``listQueryTraces`` request, validated."""

    namespace_id: str
    start: datetime
    end: datetime
    limit: int = LIST_PAGE_DEFAULT
    entry: str | None = None
    answered_by: str | None = None
    status: str | None = None
    question_contains: str | None = None
    # Set to return only the records filed under this subject id.
    subject: str | None = None
    position: Position | None = None
    # Read ``subject``'s own records through ``OWN_INDEX`` and nothing else: the
    # listing of someone who may not see the whole namespace.
    own: bool = False


@dataclass
class ListPage:
    """One page of summaries and where the next one starts (None: the range is exhausted)."""

    items: list[dict[str, Any]]
    next_position: Position | None
    scanned: int


# Attributes a list row needs: everything but the steps, the answer and the statements.
SUMMARY_ATTRIBUTES = (
    "pk",
    "sk",
    "requestId",
    "namespaceId",
    "ts",
    "entry",
    "principal",
    "principalLabel",
    "mode",
    "answeredBy",
    "status",
    "errorType",
    "totalMs",
    "stepCount",
    "truncated",
    "partial",
    "sessionId",
    "callerRef",
    "question",
    "ttl",
)

# What ``OWN_INDEX`` projects next to its keys (``principal``, ``sk``) and the table's
# (``pk``): a list row, and the attributes a listing filters on. The index is declared
# in ``infra/lib/stacks/services/serve-stack.ts`` with exactly these.
OWN_INDEX_ATTRIBUTES = (
    *(name for name in SUMMARY_ATTRIBUTES if name not in ("pk", "sk", "principal")),
    "questionLower",
)


# Attributes a session turn needs: who asked what in which session, the answer as
# the asker received it with the schema rights the asker had then, and the
# statements (a restored conversation shows them to whoever may see them now).
SESSION_TURN_ATTRIBUTES = (
    "pk",
    "sk",
    "requestId",
    "namespaceId",
    "ts",
    "entry",
    "principal",
    "status",
    "sessionId",
    "question",
    "interpretedQuestion",
    "answerPreview",
    "askerViewSource",
    "askerViewOntology",
    "answeredBy",
    "rowCount",
    "sql",
    "sparql",
    "truncated",
    "ttl",
)


@dataclass
class SessionTurns:
    """The answered turns of one session, newest first.

    ``exhausted`` is False when the read stopped before the end of the look-back
    period: it had what was asked for, or it reached a bound.
    """

    items: list[dict[str, Any]]
    exhausted: bool
    scanned: int


def answer_preview_cut(item: dict[str, Any]) -> bool:
    """Whether a record's ``answerPreview`` is the start of a longer answer (as far as the record can tell)."""
    preview = item.get("answerPreview")
    if not isinstance(preview, str):
        return False
    return len(preview) >= ANSWER_PREVIEW_CHARS or (
        bool(item.get("truncated")) and len(preview) == _CUT_ANSWER_PREVIEW_CHARS
    )


def session_subject(subject: Any) -> str:
    """``subject`` when records can be filed under it and read back as one person's, else ``''``.

    A record's ``principal`` is the subject cut to 256 characters, or ``unknown``
    when the query had none. Neither a longer subject nor ``unknown`` identifies
    one person's records, so neither is ever read back as somebody's own turns.
    """
    if not isinstance(subject, str) or not subject or len(subject) > 256 or subject == "unknown":
        return ""
    return subject


def is_session_turn(item: Any, *, namespace_id: str, session_id: str, subject: str, now: int) -> bool:
    """Whether a stored record is an answered playground turn of this session, asked by ``subject``.

    The read asks DynamoDB for exactly these records; every record it returns is
    checked again here, so that whose turn a record is never rests on a filter
    expression alone. A record that lacks any of the marks is not a turn.
    """
    if not isinstance(item, dict) or not subject:
        return False
    try:
        live = int(item.get("ttl", 0)) > now
    except (TypeError, ValueError):
        return False
    return (
        live
        and item.get("principal") == subject
        and item.get("sessionId") == session_id
        and item.get("namespaceId") == namespace_id
        and item.get("entry") == Entry.PLAYGROUND.value
        and item.get("status") == Status.OK.value
        and isinstance(item.get("question"), str)
        and bool(item["question"])
    )


def _own_position(sort_key: str) -> Position:
    """Where a listing of one's own records continues: below ``sort_key`` (``<ts>#<request id>``)."""
    return Position(sort_key[:10].replace("-", ""), sort_key)


def _days_descending(start: datetime, end: datetime) -> list[str]:
    day = end.astimezone(UTC).date()
    first = start.astimezone(UTC).date()
    days = []
    while day >= first:
        days.append(day.strftime("%Y%m%d"))
        day -= timedelta(days=1)
    return days


_ERROR_CODE_PATTERN = re.compile(r"^[A-Za-z0-9.]{1,64}$")


def error_name(exc: BaseException) -> str:
    """What failed, as a name and never a message.

    For an error the service answered, its code (``AccessDeniedException``,
    ``ResourceNotFoundException``, a throttling code): the exception's type is
    ``ClientError`` for most of them, which says nothing about what to fix.
    Otherwise the exception's type name. A botocore message names the table's
    ARN and the account; a code does not.
    """
    if isinstance(exc, ClientError):
        code = (exc.response.get("Error") or {}).get("Code") if isinstance(exc.response, dict) else None
        if isinstance(code, str) and _ERROR_CODE_PATTERN.fullmatch(code):
            return code
    return type(exc).__name__


class QueryTraceStore:
    """The trace table: a best-effort writer and the two reads."""

    def __init__(
        self,
        table_name: str,
        region: str | None = None,
        retention_days: int = RETENTION_DAYS_DEFAULT,
        *,
        write_table: Any = None,
        read_table: Any = None,
    ) -> None:
        """Create both clients now, so the first query does not pay for it.

        Args:
            table_name: The table (``QUERY_TRACES_TABLE``).
            region: AWS region of the table.
            retention_days: Days a record is kept; outside 1 to 90 the default is used.
            write_table: A DynamoDB ``Table`` to write through (tests).
            read_table: A DynamoDB ``Table`` to read through (tests).
        """
        if not RETENTION_DAYS_MIN <= retention_days <= RETENTION_DAYS_MAX:
            logger.warning("query_trace_retention_invalid", value=retention_days, used=RETENTION_DAYS_DEFAULT)
            retention_days = RETENTION_DAYS_DEFAULT
        self.retention_days = retention_days
        self._write_table = write_table or boto3.resource(
            "dynamodb",
            region_name=region,
            config=Config(
                connect_timeout=WRITE_CONNECT_TIMEOUT_S,
                read_timeout=WRITE_READ_TIMEOUT_S,
                retries={"mode": "standard", "total_max_attempts": 1},
            ),
        ).Table(table_name)
        self._read_table = read_table or boto3.resource(
            "dynamodb", region_name=region, config=sync_boto_config()
        ).Table(table_name)
        self._writes = 0
        # Display names of the deployment's service identities, by subject id
        # (QUERY_TRACE_SERVICE_LABELS, from the deployment's own configuration).
        self.service_labels: dict[str, str] = {}
        # Subject ids of the deployment's service identities of the MCP endpoint (the keys
        # of the same variable). Who is a service identity is the deployment's
        # configuration, never a role someone holds.
        self.service_subjects: frozenset[str] = frozenset()
        # Outcomes since startup, for tests and for a log line an operator can count.
        self.counters: dict[str, int] = {"written": 0, "timeout": 0, "failed": 0, "skipped": 0}

    # ── write ───────────────────────────────────────────────────────────────

    def prewarm(self) -> None:
        """Open the write client's connection (credentials, DNS, TLS) with one cheap read.

        Called once at startup, off the event loop. The first DynamoDB
        call of a fresh microVM takes 211 to 230 ms, most of the write's wait
        budget. A failure here is logged and nothing else.
        """
        started = time.perf_counter()
        try:
            self._write_table.get_item(Key={"pk": "PREWARM", "sk": "PREWARM"}, ProjectionExpression="pk")
            logger.info("query_trace_store_prewarmed", ms=int((time.perf_counter() - started) * 1000))
        except Exception as exc:
            logger.warning(
                "query_trace_store_prewarm_failed",
                error=error_name(exc),
                ms=int((time.perf_counter() - started) * 1000),
            )

    def _write_sync(self, inp: QueryTraceInput) -> str:
        """Build and put one record. Never raises; returns the outcome."""
        started = time.perf_counter()
        try:
            try:
                item = build_record(inp, self.retention_days)
            except ValueError as exc:
                self.counters["skipped"] += 1
                logger.warning("query_trace_write_skipped", reason=str(exc))
                return "skipped"
            built = time.perf_counter()
            first = self._writes == 0
            self._writes += 1
            self._write_table.put_item(Item=item)
            done = time.perf_counter()
            self.counters["written"] += 1
            write_ms = round((done - built) * 1000, 1)
            logger.info(
                "query_trace_written",
                request_id=inp.request_id,
                status=item["status"],
                bytes=item_size(item),
                steps=item["stepCount"],
                truncated=item["truncated"],
                build_ms=round((built - started) * 1000, 1),
                write_ms=write_ms,
                first_write=first,
                over_wait_budget=(done - started) > WRITE_WAIT_BUDGET_S,
            )
            return "written"
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            self.counters["timeout"] += 1
            logger.warning(
                "query_trace_write_timeout",
                request_id=inp.request_id,
                stage="connect" if isinstance(exc, ConnectTimeoutError) else "read",
                ms=int((time.perf_counter() - started) * 1000),
            )
            return "timeout"
        except Exception as exc:
            # A name only (the service's error code, or the type): a botocore
            # message names the table's ARN and the account.
            self.counters["failed"] += 1
            logger.warning(
                "query_trace_write_failed",
                request_id=inp.request_id,
                error=error_name(exc),
                ms=int((time.perf_counter() - started) * 1000),
            )
            return "failed"

    def submit(self, inp: QueryTraceInput) -> asyncio.Future[str] | None:
        """Start the write on a worker thread without waiting for it. Never raises."""
        try:
            return asyncio.get_running_loop().run_in_executor(_WRITE_EXECUTOR, self._write_sync, inp)
        except Exception as exc:
            self.counters["failed"] += 1
            logger.warning("query_trace_write_failed", request_id=inp.request_id, error=type(exc).__name__, ms=0)
            return None

    async def write(self, inp: QueryTraceInput, *, wait_s: float | None = None) -> str:
        """Write one record, waiting at most ``wait_s`` (default :data:`WRITE_WAIT_BUDGET_S`). Never raises.

        Returns:
            ``written``, ``skipped``, ``failed``, or ``timeout`` (the wait ended
            first, or the client timed out; the write may still complete on its
            thread, which then logs ``query_trace_written`` with
            ``over_wait_budget``).
        """
        if wait_s is None:
            wait_s = WRITE_WAIT_BUDGET_S
        future = self.submit(inp)
        if future is None:
            return "failed"
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=wait_s)
        except TimeoutError:
            self.counters["timeout"] += 1
            logger.warning("query_trace_write_timeout", request_id=inp.request_id, stage="wait", ms=int(wait_s * 1000))
            return "timeout"
        except Exception as exc:
            self.counters["failed"] += 1
            logger.warning("query_trace_write_failed", request_id=inp.request_id, error=type(exc).__name__, ms=0)
            return "failed"

    # ── read ────────────────────────────────────────────────────────────────

    async def get(self, namespace_id: str, request_id: str) -> dict[str, Any] | None:
        """The newest live record of ``request_id`` in ``namespace_id``, or None."""
        item, _count = await self.find(namespace_id, request_id)
        return item

    async def find(
        self, namespace_id: str, request_id: str, *, subject: str | None = None, ts: str | None = None
    ) -> tuple[dict[str, Any] | None, int]:
        """One live record of ``request_id`` in ``namespace_id``, and how many are filed under that id.

        A request id can be chosen by the caller, so more than one record of a
        namespace can carry the same one. Which is returned:

        * with ``ts`` (the start time of the record, as a list row gives it): exactly
          that record, by its key;
        * with ``subject``: the newest one filed under that subject, so a later
          record of somebody else under the same id cannot hide a person's own;
        * otherwise the newest.

        The count is 1 with ``ts`` (no other record is looked for).
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_READ_EXECUTOR, self._find_sync, namespace_id, request_id, subject, ts)

    def _live(self, key: dict[str, Any], namespace_id: str, request_id: str) -> dict[str, Any] | None:
        """The item at ``key`` if it is this namespace's record of this id and has not expired."""
        item = self._read_table.get_item(Key={"pk": key["pk"], "sk": key["sk"]}).get("Item")
        if not item or item.get("namespaceId") != namespace_id or item.get("requestId") != request_id:
            return None
        if int(item.get("ttl", 0)) <= int(time.time()):
            # Past its expiry; DynamoDB deletes within days, a reader must not see it meanwhile.
            return None
        return item

    def _find_sync(
        self, namespace_id: str, request_id: str, subject: str | None, ts: str | None
    ) -> tuple[dict[str, Any] | None, int]:
        if ts is not None:
            # The record's own key: no index, no other record considered.
            key = {"pk": partition_key(namespace_id, ts[:10].replace("-", "")), "sk": f"{ts}#{request_id}"}
            item = self._live(key, namespace_id, request_id)
            return item, (1 if item is not None else 0)

        # The same id may also exist in another namespace: only keys of THIS
        # namespace's partitions count.
        prefix = namespace_key_prefix(namespace_id)
        keys: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": REQUEST_ID_INDEX,
            "KeyConditionExpression": Key("requestId").eq(request_id),
        }
        # The index holds keys only (about 150 bytes each), so the entries of other
        # namespaces under the same id are simply read past: a megabyte a page.
        for _ in range(_MAX_INDEX_PAGES):
            response = self._read_table.query(**kwargs)
            keys.extend(k for k in response.get("Items", []) if str(k.get("pk", "")).startswith(prefix))
            last = response.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        keys.sort(key=lambda k: str(k.get("sk", "")), reverse=True)
        for key in keys[:MAX_SAME_ID_RECORDS]:
            item = self._live(key, namespace_id, request_id)
            if item is None:
                continue
            if subject is None or item.get("principal") == subject:
                return item, len(keys)
        return None, len(keys)

    async def list(self, query: ListQuery) -> ListPage:
        """One page of summaries, newest first, within the read and time bounds."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_READ_EXECUTOR, self._list_sync, query)

    def _list_sync(self, query: ListQuery) -> ListPage:
        if query.start > query.end:
            # An empty range (possible once a range is narrowed to the retention
            # period): nothing to read, and DynamoDB refuses BETWEEN with its
            # bounds the wrong way round.
            return ListPage([], None, 0)
        if query.own:
            return self._list_own_sync(query)
        deadline = time.monotonic() + LIST_TIME_BUDGET_S
        now = int(time.time())
        low = iso_ms(query.start)
        # '~' sorts after every character a request id can hold.
        high = iso_ms(query.end) + "#~"

        condition: ConditionBase = Attr("ttl").gt(now)
        for name, wanted in (
            ("entry", query.entry),
            ("answeredBy", query.answered_by),
            ("status", query.status),
            ("principal", query.subject),
        ):
            if wanted is not None:
                condition = condition & Attr(name).eq(wanted)
        if query.question_contains:
            condition = condition & Attr("questionLower").contains(query.question_contains.lower())

        names = {f"#p{i}": name for i, name in enumerate(SUMMARY_ATTRIBUTES)}
        days = _days_descending(query.start, query.end)
        position = query.position
        if position is not None:
            days = [d for d in days if d <= position.day]

        items: list[dict[str, Any]] = []
        scanned = 0
        for index, day in enumerate(days):
            start_key: dict[str, Any] | None = None
            if position is not None and day == position.day and position.sort_key:
                # DynamoDB refuses a start key outside the key condition, and the
                # range of a later page can differ slightly from the first one's
                # (a default "from" or "to" follows the clock). Below the range:
                # this day has nothing more. Above it: the day starts from its top.
                if position.sort_key < low:
                    continue
                if position.sort_key <= high:
                    start_key = {"pk": partition_key(query.namespace_id, day), "sk": position.sort_key}
            while True:
                if scanned >= LIST_MAX_RECORDS_READ or time.monotonic() >= deadline:
                    resume = Position(day, start_key["sk"] if start_key else "")
                    return ListPage(items, resume, scanned)
                kwargs: dict[str, Any] = {
                    "KeyConditionExpression": Key("pk").eq(partition_key(query.namespace_id, day))
                    & Key("sk").between(low, high),
                    "FilterExpression": condition,
                    "ProjectionExpression": ", ".join(names),
                    "ExpressionAttributeNames": dict(names),
                    "ScanIndexForward": False,
                    "Limit": min(_LIST_QUERY_PAGE, LIST_MAX_RECORDS_READ - scanned),
                }
                if start_key:
                    kwargs["ExclusiveStartKey"] = start_key
                response = self._read_table.query(**kwargs)
                scanned += int(response.get("ScannedCount", 0))
                for item in response.get("Items", []):
                    items.append(item)
                    if len(items) >= query.limit:
                        return ListPage(items, Position(day, str(item["sk"])), scanned)
                start_key = response.get("LastEvaluatedKey")
                if not start_key:
                    break
            if index + 1 < len(days) and (scanned >= LIST_MAX_RECORDS_READ or time.monotonic() >= deadline):
                return ListPage(items, Position(days[index + 1]), scanned)
        return ListPage(items, None, scanned)

    def _list_own_sync(self, query: ListQuery) -> ListPage:
        """One page of ``query.subject``'s own records of the namespace, newest first.

        Reads ``OWN_INDEX`` only: every record considered is the subject's own, in
        whichever namespace, and the ones of another namespace are filtered out. A
        page continues below the sort key of the last record read, which is one of
        the subject's; no key of the table is carried from one page to the next.
        """
        subject = session_subject(query.subject)
        if not subject:
            # Nothing is filed under such a subject: nothing to read.
            return ListPage([], None, 0)
        deadline = time.monotonic() + LIST_TIME_BUDGET_S
        now = int(time.time())
        low = iso_ms(query.start)
        high = iso_ms(query.end) + "#~"
        already_returned = ""
        position = query.position
        if position is not None:
            if position.sort_key:
                already_returned = position.sort_key
                high = min(high, position.sort_key)
            else:
                # A position that names only a day: that day from its top.
                high = min(high, f"{position.day[:4]}-{position.day[4:6]}-{position.day[6:]}T23:59:59.999Z#~")
        if high < low:
            return ListPage([], None, 0)

        condition: ConditionBase = Attr("ttl").gt(now) & Attr("namespaceId").eq(query.namespace_id)
        for name, wanted in (("entry", query.entry), ("answeredBy", query.answered_by), ("status", query.status)):
            if wanted is not None:
                condition = condition & Attr(name).eq(wanted)
        if query.question_contains:
            condition = condition & Attr("questionLower").contains(query.question_contains.lower())
        names = {f"#p{i}": name for i, name in enumerate(SUMMARY_ATTRIBUTES)}

        items: list[dict[str, Any]] = []
        scanned = 0
        while True:
            kwargs: dict[str, Any] = {
                "IndexName": OWN_INDEX,
                "KeyConditionExpression": Key("principal").eq(subject) & Key("sk").between(low, high),
                "FilterExpression": condition,
                "ProjectionExpression": ", ".join(names),
                "ExpressionAttributeNames": dict(names),
                "ScanIndexForward": False,
                "Limit": min(_LIST_QUERY_PAGE, LIST_MAX_RECORDS_READ - scanned),
            }
            response = self._read_table.query(**kwargs)
            scanned += int(response.get("ScannedCount", 0))
            for item in response.get("Items", []):
                sort_key = str(item["sk"])
                if sort_key == already_returned:
                    continue
                if item.get("principal") != subject or item.get("namespaceId") != query.namespace_id:
                    # The key condition and the filter asked for this person's records of
                    # this namespace only; one that is not is left out and reported.
                    logger.warning("query_trace_own_list_mismatch", request_id=item.get("requestId"))
                    continue
                items.append(item)
                if len(items) >= query.limit:
                    return ListPage(items, _own_position(sort_key), scanned)
            last = response.get("LastEvaluatedKey")
            if not last:
                return ListPage(items, None, scanned)
            # Below the last record read, which is the subject's own.
            already_returned = high = str(last["sk"])
            if scanned >= LIST_MAX_RECORDS_READ or time.monotonic() >= deadline:
                return ListPage(items, _own_position(high), scanned)

    # ── a session's turns ───────────────────────────────────────────────────

    async def session_turns(
        self,
        namespace_id: str,
        session_id: str,
        subject: str,
        *,
        limit: int,
        fast: bool = False,
        now: datetime | None = None,
    ) -> SessionTurns:
        """The answered playground turns of ``session_id`` that ``subject`` asked in ``namespace_id``, newest first.

        A session id is chosen by the client, so it selects nothing by itself: a
        record is a turn only when it is filed under ``subject`` (the asker's
        verified subject id) in this namespace and this session, came through the
        playground, was answered (status ``ok``) and has not expired. Turns older
        than ``SESSION_LOOKBACK_HOURS`` are not looked for.

        With ``fast`` the read goes through the write path's client (one attempt,
        a second to connect and to answer, already warm) on its own pool and stops
        after ``SESSION_FAST_READ_BUDGET_S``; a question waits for it. It is a
        strongly consistent read either way: the turn just answered is there.

        Raises:
            Exception: Whatever the table raises. The caller decides what a failed read means.
        """
        loop = asyncio.get_running_loop()
        executor = _CONTEXT_EXECUTOR if fast else _READ_EXECUTOR
        return await loop.run_in_executor(
            executor, self._session_turns_sync, namespace_id, session_id, subject, limit, fast, now
        )

    def _session_turns_sync(
        self, namespace_id: str, session_id: str, subject: str, limit: int, fast: bool, now: datetime | None
    ) -> SessionTurns:
        subject = session_subject(subject)
        ids_usable = all(isinstance(v, str) and ID_PATTERN.fullmatch(v) for v in (namespace_id, session_id))
        if not subject or not ids_usable:
            # Nothing is filed under such a subject or such ids: nothing to read.
            return SessionTurns([], True, 0)
        limit = max(1, min(int(limit), SESSION_TURNS_MAX))
        table = self._write_table if fast else self._read_table
        deadline = time.monotonic() + (SESSION_FAST_READ_BUDGET_S if fast else LIST_TIME_BUDGET_S)
        end = (now or datetime.now(UTC)).astimezone(UTC)
        start = end - timedelta(hours=SESSION_LOOKBACK_HOURS)
        epoch = int(end.timestamp())
        low = iso_ms(start)
        high = iso_ms(end) + "#~"

        condition = (
            Attr("ttl").gt(epoch)
            & Attr("principal").eq(subject)
            & Attr("sessionId").eq(session_id)
            & Attr("entry").eq(Entry.PLAYGROUND.value)
            & Attr("status").eq(Status.OK.value)
        )
        names = {f"#p{i}": name for i, name in enumerate(SESSION_TURN_ATTRIBUTES)}

        items: list[dict[str, Any]] = []
        scanned = 0
        for day in _days_descending(start, end):
            start_key: dict[str, Any] | None = None
            while True:
                if scanned >= SESSION_MAX_RECORDS_READ or time.monotonic() >= deadline:
                    return SessionTurns(items, False, scanned)
                kwargs: dict[str, Any] = {
                    "KeyConditionExpression": Key("pk").eq(partition_key(namespace_id, day))
                    & Key("sk").between(low, high),
                    "FilterExpression": condition,
                    "ProjectionExpression": ", ".join(names),
                    "ExpressionAttributeNames": dict(names),
                    "ScanIndexForward": False,
                    "ConsistentRead": True,
                    "Limit": min(_SESSION_QUERY_PAGE, SESSION_MAX_RECORDS_READ - scanned),
                }
                if start_key:
                    kwargs["ExclusiveStartKey"] = start_key
                response = table.query(**kwargs)
                scanned += int(response.get("ScannedCount", 0))
                for item in response.get("Items", []):
                    if not is_session_turn(
                        item, namespace_id=namespace_id, session_id=session_id, subject=subject, now=epoch
                    ):
                        # The filter asked for this asker's turns only; a record that
                        # is not one is left out and reported, never passed on.
                        logger.warning("query_trace_session_turn_mismatch", request_id=item.get("requestId"))
                        continue
                    items.append(item)
                    if len(items) >= limit:
                        return SessionTurns(items, False, scanned)
                start_key = response.get("LastEvaluatedKey")
                if not start_key:
                    break
        return SessionTurns(items, True, scanned)


# ── One query's record, from the entrypoint ─────────────────────────────────


def store_from_environment(region: str | None) -> QueryTraceStore | None:
    """The store of this deployment, or None when it keeps no query traces.

    ``QUERY_TRACES_TABLE`` is set by the serve stack only with the deployment
    switch ``query_trace_history`` on. A store that cannot be built is logged
    and treated as off: the feature must never stop serve from starting.
    """
    table_name = os.environ.get("QUERY_TRACES_TABLE", "").strip()
    if not table_name:
        return None
    raw_days = os.environ.get("QUERY_TRACE_RETENTION_DAYS", "").strip()
    try:
        retention_days = int(raw_days) if raw_days else RETENTION_DAYS_DEFAULT
    except ValueError:
        retention_days = -1  # reported and replaced by the store
    try:
        store = QueryTraceStore(table_name, region=region, retention_days=retention_days)
    except Exception as exc:
        logger.error("query_trace_store_unavailable", error=type(exc).__name__)
        return None
    store.service_labels = service_labels_from_environment()
    store.service_subjects = service_subjects_from_environment()
    return store


_SERVICE_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")


def _service_identities_from_environment() -> dict[str, Any]:
    """``QUERY_TRACE_SERVICE_LABELS`` as written by the serve stack: subject id to configured name.

    The stack writes it from the deployment's ``mcp_service_identities``. It is
    deployment configuration, not something a caller sends. Anything that is not
    a JSON object is ignored (and reported once per read).
    """
    raw = os.environ.get("QUERY_TRACE_SERVICE_LABELS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("query_trace_service_labels_invalid")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("query_trace_service_labels_invalid")
        return {}
    return parsed


def service_labels_from_environment() -> dict[str, str]:
    """Display names of the service identities of the MCP endpoint, by subject id.

    So a record of a service identity shows the name the deployment gave it
    instead of a bare id. A name that is not a plain label is left out: the
    label then stays the subject id.
    """
    return {
        subject: label
        for subject, label in _service_identities_from_environment().items()
        if isinstance(subject, str) and isinstance(label, str) and _SERVICE_LABEL_PATTERN.fullmatch(label)
    }


def service_subjects_from_environment() -> frozenset[str]:
    """Subject ids of the deployment's service identities of the MCP endpoint.

    The keys of the same variable, whatever their names look like: a subject
    whose name is not a plain label is still a service identity. This, and not a
    role, is what makes a principal a service identity to the trace history: a
    person granted ``mcp-service-reader`` stays a person, and the configured
    principal stays a service identity whatever it is granted.
    """
    return frozenset(
        subject for subject in _service_identities_from_environment() if isinstance(subject, str) and subject
    )


def entry_of(*, streaming: bool, service_identity: bool, hint: Any, delegated: bool = False) -> str:
    """The entry path of a query.

    ``playground`` (the call streams) and ``mcp-service`` (through a service runtime
    of the MCP endpoint: the principal is one of the deployment's configured service
    identities, or is a user whose token that runtime handed on, from the verified
    token's audience) are decided by serve. Otherwise the
    caller's label counts, for display and filtering only: it takes part in no
    authorization decision.

    ``delegated``: the verified token names the delegated audience. A service runtime
    hands on such a token - and so does the console, whose own token names that
    audience too (both audiences hang on its one client). The token therefore cannot
    tell an agent's query for a user from the same user calling REST with the
    console's token; the component that made the blocking call can. The REST function
    labels its requests ``api`` and the MCP server ``mcp`` (neither label is the
    caller's to choose), so a delegated token is a service runtime's unless the REST
    function says the request is its own. A configured service identity is one
    whatever the label.
    """
    if streaming:
        return Entry.PLAYGROUND.value
    if service_identity:
        return Entry.MCP_SERVICE.value
    if delegated and hint != Entry.API.value:
        return Entry.MCP_SERVICE.value
    if hint in (Entry.MCP.value, Entry.API.value):
        return str(hint)
    return Entry.API.value


def interpreted_question_of(steps: list[dict]) -> str | None:
    """The question a follow-up was restated as, from the steps of its query; None when it was not.

    The orchestrator records one ``query.rewrite`` step for a question it was
    given earlier turns for; its detail holds the restated question when the
    model changed it.
    """
    for step in steps:
        if not isinstance(step, dict) or step.get("step") != REWRITE_STEP:
            continue
        detail = step.get("detail")
        if isinstance(detail, dict) and detail.get("rewritten") is True and isinstance(detail.get("question"), str):
            return detail["question"]
        return None
    return None


def _row_count_of(result: Any) -> int | None:
    """How many rows the asker received, or None for an answer that is not rows."""
    rows = getattr(result, "result_rows", None)
    return len(rows) if isinstance(rows, list) else None


def answered_by_of(result: Any, steps: list[dict]) -> str:
    """Which tier answered, from a query result and its steps."""
    try:
        tier = int(result.tier)
    except (TypeError, ValueError):
        return AnsweredBy.NONE.value
    if tier == 1:
        return AnsweredBy.TIER1.value
    if tier == 3:
        deep = getattr(result, "execution_mode", None) == "deep-reasoning"
        return AnsweredBy.DEEP_REASONING.value if deep else AnsweredBy.TIER3.value
    if tier != 2:
        return AnsweredBy.NONE.value
    strategy = (getattr(result, "metadata", None) or {}).get("strategy")
    if strategy is None:
        # No strategy stamp: the family of the last execute step that succeeded.
        for step in reversed(steps):
            name = str(step.get("step", ""))
            if name.endswith(".execute") and step.get("status") == "success":
                strategy = {"t2.vkg.execute": "ontop", "t2.sparql.execute": "nl_to_sparql"}.get(name)
                break
    if strategy == "ontop":
        return AnsweredBy.TIER2_VKG.value
    if strategy == "nl_to_sparql":
        return AnsweredBy.TIER2_SPARQL.value
    return AnsweredBy.TIER2_SQL.value


class QueryTraceRecorder:
    """Writes the one record of one query. Created by the entrypoint for each query.

    Every method is safe whatever happens inside: none raises, and at most one
    record is written however many are called.
    """

    def __init__(
        self,
        store: QueryTraceStore,
        *,
        request_id: str,
        namespace_id: str,
        entry: str,
        subject: str,
        subject_label: str,
        question: str,
        requested_mode: Any = None,
        session_id: str | None = None,
        caller_ref: Any = None,
        service_identity: bool = False,
    ) -> None:
        """Note when the query started and who asked what, through which entry.

        ``service_identity`` says the asker is one of the deployment's configured
        service identities of the MCP endpoint (never a person).
        """
        self._store = store
        self._service_identity = service_identity
        self._request_id = request_id
        self._namespace_id = namespace_id
        self._entry = entry
        self._subject = subject
        self._subject_label = subject_label
        self._question = question
        self._requested_mode = requested_mode
        self.session_id = session_id
        self._caller_ref = caller_ref
        self._started_at = datetime.now(UTC)
        self._done = False

    @property
    def session_asker(self) -> str:
        """The subject whose earlier turns of a session may be this query's context, or ``''``.

        Only a question a person asked through the playground has one: the entry is
        ``playground`` (the call streams, which only the playground's does: the MCP
        server and the data layer send blocking calls), and the asker is not one of
        the deployment's service identities. An agent or an MCP client keeps its own
        conversation, so a query from there is never given earlier turns. The
        subject is the one this query's record is filed under, so what is read back
        is keyed exactly as it was written.
        """
        if self._entry != Entry.PLAYGROUND.value or self._service_identity:
            return ""
        return session_subject(self._subject)

    async def session_turns(self, session_id: str, *, limit: int) -> SessionTurns:
        """This asker's answered turns of ``session_id`` in the query's namespace, newest first.

        Empty for a query that takes no context (see :attr:`session_asker`).
        Raises what the store raises.
        """
        asker = self.session_asker
        if not asker:
            return SessionTurns([], True, 0)
        return await self._store.session_turns(self._namespace_id, session_id, asker, limit=limit, fast=True)

    def _input(
        self, trace: Any, *, status: str, error_type: str | None, total_ms: int, result: Any = None, **extra: Any
    ) -> QueryTraceInput:
        steps = list(trace.steps_with_offsets) if trace is not None else []
        deep = (
            getattr(result, "execution_mode", None) == "deep-reasoning"
            or any(s.get("step") == "agentic_session_start" for s in steps)
            or (result is None and self._requested_mode in ("deep-reasoning", "agentic"))
        )
        return QueryTraceInput(
            interpreted_question=interpreted_question_of(steps),
            request_id=self._request_id,
            namespace_id=self._namespace_id,
            started_at=self._started_at,
            entry=self._entry,
            subject=self._subject,
            subject_label=self._subject_label,
            question=self._question,
            status=status,
            error_type=error_type,
            total_ms=total_ms,
            steps=steps,
            session_id=self.session_id,
            caller_ref=self._caller_ref,
            mode="deep-reasoning" if deep else "standard",
            **extra,
        )

    def _take(self) -> bool:
        if self._done:
            return False
        self._done = True
        return True

    async def answered(self, trace: Any, result: Any, *, total_ms: int, asker_visibility: Any) -> None:
        """Record a query that produced a result.

        ``result`` is the one the asker receives (already scrubbed for them);
        ``asker_visibility`` is the ``SchemaVisibility`` that scrub was done with.
        """
        if not self._take():
            return
        try:
            inp = self._input(
                trace,
                status=Status.OK.value,
                error_type=None,
                total_ms=total_ms,
                result=result,
                answered_by=answered_by_of(result, list(trace.steps_with_offsets)),
                answer=getattr(result, "synthesized_answer", None),
                row_count=_row_count_of(result),
                asker_view_source=bool(getattr(asker_visibility, "source", True)),
                asker_view_ontology=bool(getattr(asker_visibility, "ontology", True)),
                # ``kept_query_used``: none for a metric's expression answered to a restricted asker.
                sql=getattr(result, "kept_query_used", getattr(result, "raw_query_used", None)),
                sparql=getattr(result, "kept_sparql", getattr(result, "raw_sparql", None)),
                partial=bool(getattr(result, "partial", False)),
            )
            await self._store.write(inp)
        except Exception as exc:
            logger.warning("query_trace_write_failed", request_id=self._request_id, error=type(exc).__name__, ms=0)

    async def failed(self, trace: Any, *, status: str, error_type: str, total_ms: int) -> None:
        """Record a query that ended without a result. Takes a type name, never a message."""
        if not self._take():
            return
        try:
            await self._store.write(self._input(trace, status=status, error_type=error_type, total_ms=total_ms))
        except Exception as exc:
            logger.warning("query_trace_write_failed", request_id=self._request_id, error=type(exc).__name__, ms=0)

    def abandoned(self, trace: Any, *, total_ms: int) -> None:
        """Record a query whose client went away. Does not wait: nobody is left to answer."""
        if not self._take():
            return
        try:
            self._store.submit(
                self._input(trace, status=Status.CANCELLED.value, error_type="ClientDisconnected", total_ms=total_ms)
            )
        except Exception as exc:
            logger.warning("query_trace_write_failed", request_id=self._request_id, error=type(exc).__name__, ms=0)
