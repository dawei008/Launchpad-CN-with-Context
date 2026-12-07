# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The earlier turns of a playground session: a follow-up question's context, and a restored conversation.

Interface: ``docs/cn/interfaces/query-trace-history.md``, section 12.

The query trace history keeps every question with its session id, who
asked it and the answer as that person received it. A follow-up ("and the east
region?") is given the last few of those turns through the orchestrator's
``conversation_history``, which reaches the answer synthesis of Tier 3 and of
deep reasoning.

What a question is given:

* only turns of the session the request names, asked in the same namespace by
  the asker's own verified subject, through the playground, and answered (see
  ``QueryTraceStore.session_turns``). A session id is the client's: by itself
  it selects nothing;
* only a question a person asks through the playground (the streaming call).
  A query through the MCP endpoint or any other blocking call gets none: an
  agent keeps its own conversation;
* never more than ``getQueryTrace`` would show the asker of the same records
  now: a turn whose answer was written for schema rights the asker no longer
  holds is left out whole (``answer_visible``, the rule of the history itself);
* at most ``FOLLOWUP_MAX_TURNS`` turns, each message cut to
  ``FOLLOWUP_MESSAGE_CHARS`` characters.

The read is best effort: a failure or a timeout means a question without
context, never a failed question.

The same turns are what ``getRecentSession`` and ``getSessionHistory`` hand the
playground after a reload (``session_page``): the asker's own, with the rights
they hold now, each built from the record as ``getQueryTrace`` would return it.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import structlog

from .followup_rewrite import INTERPRETED_QUERY_KEY
from .query_trace_actions import answer_visible, record_view
from .query_trace_store import (
    SESSION_TURNS_MAX,
    AnsweredBy,
    QueryTraceRecorder,
    QueryTraceStore,
    answer_preview_cut,
    session_subject,
)
from .schema_visibility import SchemaVisibility

logger = structlog.get_logger(__name__)

# How many earlier turns a question is given, newest ones. A follow-up refers to
# what was just said; three turns carry a short chain ("and the east?", "and
# year on year?") back to the question that named the subject.
FOLLOWUP_MAX_TURNS = 3
# Each message (a question, or the stored preview of an answer) is cut to this
# many characters, so the whole context is at most 3 x 2 x 500 characters. The
# synthesis prompt applies its own, shorter cut per message.
FOLLOWUP_MESSAGE_CHARS = 500
# How long a question waits for its context before it goes on without.
FOLLOWUP_WAIT_BUDGET_S = 1.5

# A restored conversation: how many turns the first page holds, and the most one
# page can hold. Turns older than the store's look-back are not restored.
RESTORE_FIRST_PAGE_TURNS = 5
RESTORE_PAGE_TURNS_MAX = 5
_CUT_MARK = " …"
_TIERS = {
    AnsweredBy.TIER1.value: 1,
    AnsweredBy.TIER2_SQL.value: 2,
    AnsweredBy.TIER2_VKG.value: 2,
    AnsweredBy.TIER2_SPARQL.value: 2,
    AnsweredBy.TIER3.value: 3,
    AnsweredBy.DEEP_REASONING.value: 3,
}


@dataclass(frozen=True)
class FollowupContext:
    """What one question was given, and what its trace step says about it (counts only)."""

    # As the orchestrator takes it: ``{"role", "content"}`` messages, oldest first.
    history: list[dict[str, str]] | None
    turns: int
    # Turns left out because the asker no longer holds the schema rights their answer was written for.
    withheld: int = 0
    # Why there is no context although one was looked for: ``timeout`` or ``unavailable``.
    reason: str | None = None
    duration_ms: int = 0
    # The read reached a bound (records or time) before it had the turns it was
    # asked for: there may be earlier turns it did not get to.
    incomplete: bool = False

    @property
    def status(self) -> str:
        """The trace step's status: ``degraded`` when the turns could not be read."""
        return "degraded" if self.reason else "success"

    @property
    def detail(self) -> dict[str, Any]:
        """The trace step's detail: numbers and a fixed code, never a turn's text."""
        detail: dict[str, Any] = {"turns": self.turns}
        if self.withheld:
            detail["withheld"] = self.withheld
        if self.reason:
            detail["reason"] = self.reason
        if self.incomplete:
            detail["incomplete"] = True
        return detail


def turn_messages(item: dict[str, Any], visibility: SchemaVisibility) -> list[dict[str, str]] | None:
    """One stored turn as conversation messages, or None when the asker may not be given it now.

    The question is the asker's own text. The answer is the stored preview, which
    was redacted for the rights the asker held then; with fewer rights now the
    whole turn is left out rather than a question without its answer.
    """
    question = item.get("question")
    if not isinstance(question, str) or not question:
        return None
    visible = answer_visible(item, visibility)
    # A turn that was itself a follow-up is given as the stand-alone question it
    # was restated as, so that a chain of short follow-ups keeps its subject.
    # That text was written by the model (it can hold what an earlier answer
    # said), so it follows the answer's rule; the question as asked is the
    # asker's own words.
    interpreted = item.get("interpretedQuestion")
    if visible and isinstance(interpreted, str) and interpreted:
        question = interpreted
    answer = item.get("answerPreview")
    if not isinstance(answer, str) or not answer:
        # Answered with rows only: the question still says what was being asked about.
        return [{"role": "user", "content": question[:FOLLOWUP_MESSAGE_CHARS]}]
    if not visible:
        return None
    return [
        {"role": "user", "content": question[:FOLLOWUP_MESSAGE_CHARS]},
        {"role": "assistant", "content": answer[:FOLLOWUP_MESSAGE_CHARS]},
    ]


async def load_followup_context(
    recorder: QueryTraceRecorder | None,
    session_id: str | None,
    visibility: SchemaVisibility,
) -> FollowupContext | None:
    """The earlier turns of ``session_id`` for the question ``recorder`` belongs to.

    None when no context is due and nothing was read: the deployment keeps no
    trace history, the question is not a person's playground question, or the
    request named no session. Otherwise what was found, which may be nothing.

    Never raises: a read that fails or takes longer than ``FOLLOWUP_WAIT_BUDGET_S``
    is logged and the question goes on without context.
    """
    if recorder is None or not session_id or not recorder.session_asker:
        return None
    started = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    try:
        found = await asyncio.wait_for(
            recorder.session_turns(session_id, limit=FOLLOWUP_MAX_TURNS), timeout=FOLLOWUP_WAIT_BUDGET_S
        )
    except TimeoutError:
        logger.warning("followup_context_unavailable", reason="timeout", ms=elapsed())
        return FollowupContext(None, 0, reason="timeout", duration_ms=elapsed())
    except Exception as exc:
        logger.warning("followup_context_unavailable", reason="unavailable", error=type(exc).__name__, ms=elapsed())
        return FollowupContext(None, 0, reason="unavailable", duration_ms=elapsed())

    history: list[dict[str, str]] = []
    turns = withheld = 0
    # Newest first as read; the model reads them in the order they were asked.
    for item in reversed(found.items[:FOLLOWUP_MAX_TURNS]):
        messages = turn_messages(item, visibility)
        if messages is None:
            withheld += 1
            continue
        history.extend(messages)
        turns += 1
    logger.info("followup_context_loaded", turns=turns, withheld=withheld, scanned=found.scanned, ms=elapsed())
    incomplete = not found.exhausted and len(found.items) < FOLLOWUP_MAX_TURNS
    return FollowupContext(history or None, turns, withheld=withheld, duration_ms=elapsed(), incomplete=incomplete)


# ── A restored conversation ─────────────────────────────────────────────────


@dataclass(frozen=True)
class SessionPage:
    """One page of a restored conversation: messages oldest first, and where the next (older) page starts."""

    messages: list[dict[str, Any]]
    has_more: bool
    cursor: int | None


EMPTY_PAGE = SessionPage([], False, None)


def restored_messages(item: dict[str, Any], visibility: SchemaVisibility) -> list[dict[str, Any]] | None:
    """One stored turn as the playground restores it, or None when the asker may not be given it now.

    Built from the record as ``getQueryTrace`` returns it to someone with
    ``visibility``, so a restored conversation never shows more than the history
    does: the statements only with the right they need, and a turn whose answer
    is withheld is left out whole, as it is from a follow-up's context.
    """
    view, withheld = record_view(item, visibility)
    question = view.get("question")
    if not isinstance(question, str) or not question or "answerPreview" in withheld:
        return None
    answer = str(view.get("answerPreview") or "")
    # The history keeps the start of an answer, not the whole of it.
    if answer and answer_preview_cut(item):
        answer += _CUT_MARK
    metadata: dict[str, Any] = {"requestId": view.get("requestId"), "query": question}
    answered_by = str(view.get("answeredBy") or "")
    if answered_by in _TIERS:
        metadata["tier"] = _TIERS[answered_by]
    if answered_by == AnsweredBy.DEEP_REASONING.value:
        metadata["executionMode"] = "deep-reasoning"
    if view.get("interpretedQuestion"):
        # As a live answer carries it: the question the answer answers.
        metadata["metadata"] = {INTERPRETED_QUERY_KEY: view["interpretedQuestion"]}
    if isinstance(view.get("rowCount"), int):
        # An answer of rows: the history keeps how many, not the rows. The playground
        # says so in place of the table instead of showing an empty answer. A caller
        # who may not be given the count now (``record_view`` withholds it with the
        # answer) still gets the turn: no word of an answer of rows is stored, so
        # there is none to withhold.
        metadata["rowCount"] = view["rowCount"]
    if view.get("sql"):
        metadata["queryUsed"] = view["sql"]
    if view.get("sparql"):
        metadata["sparqlGenerated"] = view["sparql"]
    return [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer, "metadata": metadata},
    ]


async def session_page(
    store: QueryTraceStore | None,
    *,
    namespace_id: str,
    session_id: str,
    subject: str,
    visibility: SchemaVisibility,
    offset: int,
    turns: int,
) -> SessionPage:
    """A page of ``subject``'s own turns of ``session_id``: ``turns`` of them after skipping the ``offset`` newest.

    Empty without a trace history or a subject records can be filed under. At
    most ``SESSION_TURNS_MAX`` turns of a session can be reached this way.

    Raises:
        Exception: Whatever the store raises; the caller answers for a failed read.
    """
    subject = session_subject(subject)
    offset = max(0, offset)
    turns = max(1, min(turns, RESTORE_PAGE_TURNS_MAX))
    if store is None or not subject or offset >= SESSION_TURNS_MAX:
        return EMPTY_PAGE
    found = await store.session_turns(namespace_id, session_id, subject, limit=offset + turns + 1)
    window = found.items[offset : offset + turns]
    has_more = len(found.items) > offset + turns
    messages: list[dict[str, Any]] = []
    for item in reversed(window):
        messages.extend(restored_messages(item, visibility) or [])
    return SessionPage(messages, has_more, offset + len(window) if has_more else None)
