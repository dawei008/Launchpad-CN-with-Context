"""Chat transcript ledger — the ``ChatSession`` / ``ChatMessage`` rows behind the
console's session list and replayable history.

Both entrances write here: the Chat console (``routers/chat.py``) and the public
``/v1`` API (``routers/public_api.py``). Each row carries a ``source`` so an
operator can tell public-API traffic from console traffic in the session list;
without that marker only the console router would persist rows
and a ``/v1`` session would never be listed.

Writes open their own short-lived session: the SSE generators outlive the
request scope that owned the request's ``db``.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.secret_mask import mask
from app.models.ledger import ChatMessage, ChatSession
from app.services import creators

SOURCE_CONSOLE = "console"
SOURCE_PUBLIC_API = "public_api"
SOURCE_FEISHU = "feishu"  # a turn through a chat channel (`services/channels.py`)


# The deny card's facts a `policy` history row keeps (additive `policy` key on restore);
# + the deciding gateway and its engine, so the restored card links where the live
# card did (`restoredPolicyDeny` reads `policy.engine_id`)
POLICY_ROW_FACTS = ("policy_id", "policy_name", "stage", "source", "decision_id", "mode",
                    "gateway_id", "engine_id")


def policy_row_facts(data: dict[str, Any]) -> dict[str, Any] | None:
    facts = {k: data[k] for k in POLICY_ROW_FACTS if data.get(k)}
    return {"policy": facts} if facts else None


def save_message(
    workspace_id: str,
    agent_id: str,
    session_id: str,
    role: str,
    text: str,
    name: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    truncated: bool = False,
    tool_call: dict[str, Any] | None = None,
    empty_turn: bool = False,
    stopped: bool = False,
) -> None:
    """``truncated`` marks an agent row the runtime closed at the model's token limit;
    the console replays it as an inline notice. ``tool_call`` is
    the bounded call summary of a ``tool`` row (``{id}`` at the call, completed by
    ``update_tool_message``). ``empty_turn`` marks the empty agent row of a
    turn that rendered nothing; the console replays it as the placeholder. ``stopped``
    marks the agent row of a turn its sender stopped."""
    if role == "error":
        # `text` is what people said and what the agent answered — except on this row,
        # where it is a failure's words (an exception, an upstream error): masked like
        # every other failure text kept for people (`core/masked_columns.py`)
        text = mask(text)
    db = SessionLocal()
    try:
        db.add(ChatMessage(workspace_id=workspace_id, agent_id=agent_id,
                           session_id=session_id,
                           role=role, text=text[:100000], name=name, attachments=attachments,
                           truncated=truncated, tool_call=tool_call, empty_turn=empty_turn,
                           stopped=stopped))
        db.commit()
    finally:
        db.close()


def tool_call_stamp(data: dict[str, Any]) -> dict[str, Any] | None:
    """The ``tool_call`` a ``tool`` event opens: its id when the runtime gave one."""
    tool_id = str(data.get("id") or "").strip()
    return {"id": tool_id} if tool_id else None


def update_tool_message(
    workspace_id: str, agent_id: str, session_id: str, tool_id: str | None,
    name: str | None = None, **fields: Any,
) -> bool:
    """Complete the ``tool_call`` of the session's matching ``tool`` row:
    by ``tool_id`` when the runtime gave one, else the newest row of that ``name``, else
    the newest tool row. ``fields`` are the summary keys (``input``, ``result_summary``,
    ``status``) — values are stored as given (the invoke layer already bounded them).
    ``False`` when no row matched (a summary the runtime streamed before its ``tool``
    event is dropped, never invented)."""
    db = SessionLocal()
    try:
        rows = (
            db.query(ChatMessage)
            .filter(
                ChatMessage.workspace_id == workspace_id,
                ChatMessage.agent_id == agent_id,
                ChatMessage.session_id == session_id,
                ChatMessage.role == "tool",
            )
            .order_by(ChatMessage.id.desc())
            .limit(20)
            .all()
        )
        row = None
        if tool_id:
            row = next((r for r in rows if (r.tool_call or {}).get("id") == tool_id), None)
        if row is None and name:
            row = next((r for r in rows if r.name == name), None)
        if row is None and not tool_id and rows:
            row = rows[0]
        if row is None:
            return False
        merged = dict(row.tool_call or {})
        merged.update({k: v for k, v in fields.items() if v is not None})
        row.tool_call = merged
        db.commit()
        return True
    finally:
        db.close()


def track_session(
    workspace_id: str, agent_id: str, session_id: str, actor_id: str,
    runtime_version: str | None = None,
    source: str = SOURCE_CONSOLE,
    creator: creators.Creator | None = None,
) -> None:
    """Upsert the session row and count one more turn. ``source`` and ``creator`` (the
    account that opened the session — the console's, or the one behind the ``/v1``
    access credential) are recorded when the row is created; a
    continuing session keeps its original entrance, its first opener and its actor
    (``turn_actor``), whoever sends the later turns."""
    db = SessionLocal()
    try:
        row = (
            db.query(ChatSession)
            .filter(
                ChatSession.workspace_id == workspace_id,
                ChatSession.agent_id == agent_id,
                ChatSession.session_id == session_id,
            )
            .first()
        )
        if row is None:
            row = ChatSession(workspace_id=workspace_id, agent_id=agent_id,
                              session_id=session_id, actor_id=actor_id,
                              runtime_version=runtime_version, source=source)
            creators.stamp(row, creator)
            db.add(row)
        row.turns = (row.turns or 0) + 1
        row.last_at = datetime.now(UTC)
        # ``ended_at`` is never cleared here: a turn under an ENDED id is refused by
        # ``require_session_open`` in the shared invoke chain before any entrance reaches
        # this upsert (console and ``/v1``), so the marker outlasts
        # every later request on that id.
        db.commit()
    finally:
        db.close()


def claim_session(
    workspace_id: str, agent_id: str, session_id: str, actor_id: str,
    runtime_version: str | None = None,
    source: str = SOURCE_CONSOLE,
    creator: creators.Creator | None = None,
) -> bool:
    """Make the conversation its sender's BEFORE a buffered turn is sent (the console's
    test invoke, the sync ``/v1`` invoke): the row is created — no turn counted — when it
    does not exist, and True is returned. While the turn runs, its spans and memory are
    then never under a session without an opener, which would be read as an external
    caller's — the agent's owner's. ``record_turn`` counts the turn afterwards; an
    existing row is left as it is (a continued conversation keeps its opener). A turn
    that fails KEEPS the claim: it may have reached the runtime and left its spans, and
    the derived runtime session it ran in is recorded under this conversation — deleting
    the row would make a person's call one the ledger gives nobody. The row counts no turn and
    holds no message, so no conversation list shows it."""
    db = SessionLocal()
    try:
        exists = (
            db.query(ChatSession.id)
            .filter(
                ChatSession.workspace_id == workspace_id,
                ChatSession.agent_id == agent_id,
                ChatSession.session_id == session_id,
            )
            .first()
        )
        if exists is None:
            row = ChatSession(workspace_id=workspace_id, agent_id=agent_id,
                              session_id=session_id, actor_id=actor_id,
                              runtime_version=runtime_version, source=source, turns=0)
            creators.stamp(row, creator)
            db.add(row)
            db.commit()
            return True
        return False
    finally:
        db.close()


def session_ended(session_id: str, ended_at: datetime) -> AppError:
    """The one ``409 chat.session_ended {session_id, ended_at}`` envelope both entrances
    answer (console route and ``/v1``)."""
    return AppError(
        "chat.session_ended",
        "this chat session was ended; start a new session",
        {"session_id": session_id, "ended_at": ended_at.isoformat()},
        status_code=409,
    )


def session_row(workspace_id: str, agent_id: str, session_id: str) -> ChatSession | None:
    """The ledger row of ``session_id`` under this agent and workspace, detached — what the
    invoke chain reads (``services.invoke.own_session``); None for an id nothing was ever
    written under."""
    db = SessionLocal()
    try:
        row = (
            db.query(ChatSession)
            .filter(
                ChatSession.workspace_id == workspace_id,
                ChatSession.agent_id == agent_id,
                ChatSession.session_id == session_id,
            )
            .first()
        )
        if row is not None:
            db.expunge(row)
        return row
    finally:
        db.close()


def turn_actor(session: ChatSession | None, human_actor: str) -> str:
    """The bare actor a turn runs under and is ledgered with — ONE rule for every entrance
    (the Chat page, ``/v1``, the console's test invoke): a turn that continues a
    conversation keeps that conversation's actor, a new conversation is its sender's
    (``human_actor``: the username of the account behind the request). Nothing a request
    body says takes part: the memory partition is ``scoped_actor(agent, <this>)``, and a
    caller that could name the actor could read and write another person's memory."""
    return session.actor_id if session is not None and session.actor_id else human_actor


def require_session_open(session: ChatSession | None) -> None:
    """Refuse a turn under an ENDED session id — the invoke chain's lifecycle gate, given
    the row ``services.invoke.own_session`` answered (whose conversation it is comes
    first).

    END SESSION stamps the ledger row ``ended_at`` and terminates the runtime session;
    the next prompt opens a NEW session. The
    check sits in ``services.invoke`` — ``invoke_agent_text`` / ``invoke_agent_events``,
    before the policy gate and any AWS call — so every entrance refuses identically, and
    the stream routes call it once more before their response opens so the refusal is a
    plain 409, not an ``error`` frame. An id with no row (a new session) passes."""
    if session is not None and session.ended_at is not None:
        raise session_ended(session.session_id, session.ended_at)


def record_turn(
    workspace_id: str,
    agent_id: str,
    session_id: str,
    actor_id: str,
    prompt: str,
    answer: str,
    *,
    runtime_version: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    source: str = SOURCE_CONSOLE,
    truncated: bool = False,
    creator: creators.Creator | None = None,
) -> None:
    """One buffered turn (the sync ``/v1`` invoke): session row + user and agent items.
    ``truncated`` is the buffered result's max_tokens marker."""
    track_session(workspace_id, agent_id, session_id, actor_id,
                  runtime_version=runtime_version, source=source, creator=creator)
    save_message(workspace_id, agent_id, session_id, "user", prompt, attachments=attachments)
    if answer:
        save_message(workspace_id, agent_id, session_id, "agent", answer, truncated=truncated)


def record_stream(
    events: Iterator[dict[str, Any]],
    *,
    workspace_id: str,
    agent_id: str,
    actor_id: str,
    prompt: str,
    runtime_version: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
    source: str = SOURCE_PUBLIC_API,
    creator: creators.Creator | None = None,
) -> Iterator[dict[str, Any]]:
    """Pass a ``chat_stream`` event sequence through, persisting the transcript
    in event order (``meta`` → session + user item; ``tool`` splits the answer
    bubble; ``error`` keeps the partial answer; ``done`` closes it). Used by the
    public ``/v1`` stream, which has no console identity or consent flow — an
    ``auth_required`` ask cannot occur there (``console_user=False`` turns it
    into an ``error`` event). The runtime's ``truncated: true`` marker (its own
    ``truncated`` event or ``complete{truncated: true}``) flags the open bubble
    — one flag per bubble, exactly as the console router does."""
    session_id: str | None = None
    answer_parts: list[str] = []
    bubble_truncated = False

    def close_bubble() -> None:
        nonlocal bubble_truncated
        if answer_parts and session_id:
            save_message(workspace_id, agent_id, session_id, "agent", "".join(answer_parts),
                         truncated=bubble_truncated)
        answer_parts.clear()
        bubble_truncated = False

    for event in events:
        kind, data = event["event"], event["data"]
        if kind == "meta":
            session_id = data["session_id"]
            track_session(workspace_id, agent_id, session_id, actor_id,
                          runtime_version=runtime_version, source=source, creator=creator)
            save_message(workspace_id, agent_id, session_id, "user", prompt,
                         attachments=attachments)
        elif kind == "tool" and session_id:
            close_bubble()
            save_message(workspace_id, agent_id, session_id, "tool", "", name=data.get("name"),
                         tool_call=tool_call_stamp(data))
        elif kind == "tool_input" and session_id:
            update_tool_message(workspace_id, agent_id, session_id, data.get("id"),
                                data.get("name"), input=data.get("input"))
        elif kind == "tool_result" and session_id:
            update_tool_message(workspace_id, agent_id, session_id, data.get("id"),
                                data.get("name"), result_summary=data.get("summary"),
                                status=data.get("status"))
        elif kind == "policy_denied" and session_id:
            save_message(workspace_id, agent_id, session_id, "policy",
                         data.get("reason", ""), name=data.get("tool"),
                         tool_call=policy_row_facts(data))
        elif kind == "delta":
            answer_parts.append(data.get("text", ""))
        elif kind in ("truncated", "complete") and data.get("truncated"):
            # the notice text arrived as a delta just before; the marker only flags it
            bubble_truncated = True
        elif kind == "error" and session_id:
            close_bubble()
            save_message(workspace_id, agent_id, session_id, "error", data.get("message", ""))
        elif kind == "done" and session_id:
            if data.get("empty_turn"):  # the turn rendered nothing — one flagged row
                save_message(workspace_id, agent_id, session_id, "agent", "", empty_turn=True)
                answer_parts.clear()
            close_bubble()
        yield event
    if session_id:
        close_bubble()
