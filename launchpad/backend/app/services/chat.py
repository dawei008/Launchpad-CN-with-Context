"""The single chat/invoke chain shared by the Chat playground and the public /v1 API.

Claude SDK container and generated Strands zip-runtime agents stream real deltas,
including tool-use events. Other runtime methods keep the buffered compatibility
path.
"""

import json
import time
from collections.abc import Iterator
from typing import Any

from app.core.display_time import stream_event_payload
from app.core.errors import AppError, envelope
from app.core.features import feature_unavailable
from app.core.secret_mask import masked
from app.models.ledger import Agent
from app.services import chat_ledger
from app.services.agentcore.runtime import new_session_id
from app.services.attachments import PreparedAttachments
from app.services.invoke import NATIVE_STREAM_METHODS, invoke_agent_events, own_session
from app.services.policy_entities import Principal
from app.services.runtime_discovery import is_discovered_harness
from app.services.turn_errors import turn_failure
from app.services.workspace import WorkspaceContext, context_for_workspace


def _failure(data: dict[str, Any]) -> dict[str, Any]:
    """The `error` event of a turn — a refusal's envelope, the runtime's last frame, any
    exception's words. Every one leaves through here, masked (message and detail alike):
    the event is shown to the member as it happens and kept in the conversation's ledger
    and the turn's event log."""
    return {"event": "error", "data": masked(data)}


def chat_stream(
    agent: Agent,
    prompt: str,
    session_id: str | None = None,
    *,
    actor_id: str,
    runtime_user_id: str | None = None,
    workspace: WorkspaceContext | None = None,
    attachments: PreparedAttachments | None = None,
    console_user: bool = True,
    principal: Principal | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield SSE-ready events: meta → (heartbeat|tool|delta)* → done.

    Never raises mid-stream; errors surface as an `error` event. ``workspace``
    defaults to the agent's own — see ``invoke._agent_workspace``.
    ``console_user=False`` (public /v1) refuses as_user consent asks by name —
    see ``invoke._record_auth_sessions``. ``principal`` is forwarded to the
    invoke gate; a policy refusal arrives as the first ``error`` event after ``meta``
    (code ``policy.denied`` / ``policy.undecidable`` with the envelope's ``detail``).

    A turn the session gate refuses — another person's conversation, an ENDED id — is the
    ONE event ``error``, with no ``meta`` before it: ``meta`` is what makes the recorders
    upsert the session row and save the prompt (``chat_ledger.record_stream``,
    ``chat_turns.TranscriptRecorder``), and a refused turn must leave the conversation
    exactly as it was. The entrances answer both refusals as plain responses before a
    stream opens; this is the chain's own word for one that did not.
    """
    try:
        chat_ledger.require_session_open(own_session(agent, session_id, principal))
    except AppError as exc:
        yield _failure(envelope(exc.code, exc.message, exc.detail))
        return
    session_id = session_id or new_session_id()
    workspace = workspace if workspace is not None else context_for_workspace(
        agent.workspace_id
    )
    # A2A-protocol runtimes answer one JSON-RPC Task — buffered, whatever the method
    # (invoke.invoke_agent_events makes the same choice).
    mode = (
        "stream"
        if agent.method in NATIVE_STREAM_METHODS
        and (agent.spec or {}).get("protocol", "http") != "a2a"
        else "buffered"
    )
    meta = {"session_id": session_id, "agent": agent.name, "mode": mode}
    if attachments:
        meta["attachments"] = attachments.metadata
    yield {
        "event": "meta",
        "data": meta,
    }
    started = time.monotonic()
    # did anything the console renders reach the member this turn? A reasoning-only
    # `end_turn` (an OpenAI-compatible reasoning model that spent the turn thinking) streams
    # frames the hub counts as answered but draws nothing — the `done` says so (`empty_turn`),
    # the transcript keeps a flagged empty agent row, and the console shows a placeholder.
    visible = False
    try:
        if is_discovered_harness(agent):
            raise feature_unavailable("harness")
        invoke_kwargs: dict[str, Any] = {}
        if runtime_user_id:
            invoke_kwargs["runtime_user_id"] = runtime_user_id
        if attachments:
            invoke_kwargs["attachments"] = attachments
        if not console_user:
            invoke_kwargs["console_user"] = False
        if principal is not None:
            invoke_kwargs["principal"] = principal
        for event in invoke_agent_events(
            agent,
            prompt,
            session_id=session_id,
            actor_id=actor_id,
            workspace=workspace,
            **invoke_kwargs,
        ):
            visible = visible or renders_a_row(event)
            if event.get("event") == "policy_denied":
                # a refusal's words, like an `error`'s — the same reason is a masked
                # column in `policy_decisions`
                event = {**event, "data": masked(event.get("data"))}
            yield event
    except Exception as exc:  # noqa: BLE001 — every failure of a turn ends in one event
        # ONE rule for what the sender of a turn reads (`turn_errors`): an
        # `AppError` is the platform's own sentence; anything else — the SDK's terminal error
        # frame (`agent.runtime_error` with `detail.error_type`), an AWS answer, a
        # transport failure, a local exception — is a static per-code sentence, and what the
        # exception said goes to the log. The transcript row and the turn event log are
        # written from this event, so a reattach and the history replay the same sentence.
        failure = turn_failure(exc, agent_id=agent.id, session_id=session_id)
        yield _failure(envelope(failure.code, failure.message, failure.detail))
        return
    done: dict[str, Any] = {"latency_ms": int((time.monotonic() - started) * 1000)}
    if not visible:
        done["empty_turn"] = True
    yield {"event": "done", "data": done}


# The frames the console draws a row for: text (whitespace-only text renders an empty
# bubble, so it does not count), a tool card, a consent ask, a policy card, the max_tokens
# notice. `tool_input` / `tool_result` complete a card, `policy_decision` (log_only) and the
# bookkeeping frames draw nothing.
_ROW_EVENTS = frozenset({"tool", "auth_required", "policy_denied", "error"})


def renders_a_row(event: dict[str, Any]) -> bool:
    kind = event.get("event")
    data = event.get("data") or {}
    if kind == "delta":
        return bool(str(data.get("text") or "").strip())
    if kind in ("truncated", "complete"):
        return bool(data.get("truncated"))
    return kind in _ROW_EVENTS


def sse_encode(event: dict[str, Any]) -> str:
    """One SSE frame. An event carrying ``seq`` (an assistant turn's event-log position)
    is framed with the standard ``id:`` field so a client can resume from
    it; heartbeats are comment frames."""
    if event["event"] == "heartbeat":
        return ": keep-alive\n\n"
    head = f"id: {event['seq']}\n" if event.get("seq") is not None else ""
    data = stream_event_payload(event["event"], event["data"])  # the envelope only
    return (f"{head}event: {event['event']}\n"
            f"data: {json.dumps(data, ensure_ascii=False)}\n\n")
