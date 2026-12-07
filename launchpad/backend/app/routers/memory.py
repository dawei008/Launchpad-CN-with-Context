"""Memory console API — read-only views over the workspace's memory store.

Thin router over the ``MemoryBackend`` Protocol (``app.services.memory_backend``)
plus the ledger joins that turn raw identifiers into console-legible rows
(compound actor id → agent name, session id → chat-session metadata). Until a backend
is registered every handler answers 503 ``feature.unavailable``.

**Read-only by construction, with one exception:** the only mutation here is
``DELETE /api/memory/records/{record_id}``. Whoever may read the page may
call it, and the handler decides whose record it is: an administrator deletes any, a member
their OWN memory — a record of an actor ``<agent>__<their username>`` — whoever created
the agent. The two record listings say whether
the caller may delete (``can_delete``), so the page offers the action only where it works.

**A member's memory is their own (in both visibility modes).** Short-term
events are the conversation itself and long-term records are what was extracted from it, so
they follow the rule of `services/session_visibility.py`: a member reads only THEIR OWN
memory, in a `shared` workspace as in an `isolated` one.
An actor id `<agent>__<human>` is theirs when its human
segment is their signed-in username (the ledger's human actor, `routers/chat._caller`); an
unscoped actor (no `__`, written outside the platform) is theirs only when it IS their username.
Every other actor — another member's, an administrator's, the shared `default` — is
dropped from `GET /actors` and `GET /extraction-jobs`, and every route keyed by such an actor
or a namespace carrying it answers `404 memory.actor_not_found`, exactly like the actors of
agents isolation hides (`HiddenAgents`). Administrators read everything.

**`GET /events` takes the id the console knows a conversation by.** With the principal
carrier on, a conversation's turns run in derived per-principal runtime sessions (`lpp-…`,
`services/runtime_sessions.py`), so its events are stored under THOSE ids — the Chat page's
link into this page, and anybody who copies a session id from the Chat page, names the
conversation. The route therefore reads the conversation's own id and then its derived
sessions, in order (`_event_sessions`), exactly as the Chat page's memory rail does; a
derived id asked for by itself still reads that one session. Whose conversation it is stays
the one rule of `services/session_visibility.py`: another member's conversation — by its
own id or by a derived one — answers `404 memory.actor_not_found` before the store is asked.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import (
    AppError,
    NotFoundError,
    mapped_aws_error,
    mapped_opensearch_error,
    redacted_error,
)
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.routers.auth import enabled as auth_enabled
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import memory_backend, runtime_sessions, session_visibility
from app.services.agent_access import HiddenAgents
from app.services.memory_backend import SCOPE_SEP
from app.services.visibility import Viewer, require_viewer

logger = logging.getLogger("launchpad.memory")

router = APIRouter(prefix="/api/memory", tags=["memory"])


class SearchRequest(BaseModel):
    """Semantic retrieval over one namespace (RetrieveMemoryRecords)."""

    query: str = Field(min_length=1, max_length=2000)
    actor_id: str | None = None
    strategy_id: str | None = None
    namespace: str | None = None
    top_k: int = Field(default=5, ge=1, le=100)


def _guard(fn, *args, **kwargs):
    """Map AWS/botocore failures onto the ``memory.unavailable`` envelope.

    Domain errors raised by the backend (and ``feature.unavailable`` from
    ``memory_backend.get_backend``) already carry a code, so they pass through
    untouched — mirrors ``routers/chat.py``. An AWS
    ``ClientError`` the console can translate (``ResourceNotFoundException`` for
    an unknown actor, ``AccessDeniedException``, …), or a self-hosted-substrate
    ``OpenSearchError`` the console can translate (
    throttled/unhealthy → 503, missing index/doc → 404), is left to the matching
    global handler in ``app.core.errors`` so the toast reads "not found" or
    "backend unavailable", not raw boto/OpenSearch text.
    """
    try:
        return fn(*args, **kwargs)
    except AppError:
        raise
    except Exception as exc:  # botocore ClientError, OpenSearchError, ...
        if mapped_aws_error(exc) or mapped_opensearch_error(exc):
            raise
        raise _unavailable("memory lookup failed", fn, exc) from exc


def _unavailable(message: str, fn: Any, exc: BaseException) -> AppError:
    """The 502 `memory.unavailable` fallback for a failure the console cannot translate.
    The message is STATIC: `str(exc)` is never embedded — for an unmapped
    OpenSearch 403 / 400 that is the raw body (the IAM sentence with the instance role ARN,
    the `parsing_exception` root cause), exactly what `opensearch_error_handler` keeps out of
    every mapped envelope. The exception type travels in `detail`; the redacted line (type +
    status / error code, never a body) goes to the log."""
    logger.warning(
        "memory: %s failed: %s", getattr(fn, "__name__", "call"), redacted_error(exc)
    )
    return AppError(
        "memory.unavailable", message, {"error_type": type(exc).__name__}, status_code=502
    )


def _agent_names(db: Session, ws: WorkspaceScope, agent_ids: list[str]) -> dict[str, str]:
    """One batched lookup per page — never N+1 across the actor list.

    Scoped to the request's workspace: an actor id names an agent of *this*
    environment, and an id that resolves elsewhere stays nameless rather than
    leaking a foreign agent's name.
    """
    ids = [i for i in dict.fromkeys(agent_ids) if i]
    if not ids:
        return {}
    rows = (
        db.query(Agent.id, Agent.name)
        .filter(Agent.workspace_id == ws.id, Agent.id.in_(ids))
        .all()
    )
    return {row[0]: row[1] for row in rows}


class _Hidden:
    """What the memory console hides from one caller: the actors of the agents workspace
    isolation hides (`HiddenAgents`) and — for a member, in either visibility mode — every
    actor that is not their own (`own_human` is the caller's username; `None`
    for an administrator or the open console, where nothing is hidden on that axis).
    Falsy when nothing is hidden, so callers skip all filtering."""

    def __init__(self, agents: HiddenAgents, own_human: str | None):
        self.agents = agents
        self.own_human = own_human

    def __bool__(self) -> bool:
        return bool(self.agents) or self.own_human is not None

    def _foreign(self, actor_id: str) -> bool:
        """A scoped actor of another human, or an unscoped actor that is not the caller's
        username (`decode_actor`: the human segment of an unscoped id is the id itself)."""
        return (
            self.own_human is not None
            and memory_backend.decode_actor(actor_id)["human_actor"] != self.own_human
        )

    def hides_actor(self, actor_id: str | None) -> bool:
        if not actor_id:
            return False
        return self.agents.hides_actor(actor_id) or self._foreign(actor_id)

    def hides_namespace(self, namespace: str | None) -> bool:
        """A long-term namespace (`/facts/<actor>`, `/summaries/<actor>/<session>`, …: the
        catalog's `{actorId}` is substituted as one whole segment) that carries a hidden
        agent's actor, or — for a scoped member — one that carries NO segment that is their
        own actor. The strategy words (`facts`, `summaries`, …) carry no `__`, so an unscoped
        foreign actor (`/facts/default`) cannot be told from one by shape: the member must
        name their own actor somewhere, which is exactly what their resolved namespaces do."""
        if not namespace:
            return False
        if self.agents.hides_namespace(namespace):
            return True
        if self.own_human is None:
            return False
        parts = namespace.split("/")
        if any(SCOPE_SEP in part and self._foreign(part) for part in parts):
            return True
        return not any(part and not self._foreign(part) for part in parts)

    def hides_session(self, session_id: str | None) -> bool:
        return self.agents.hides_session(session_id)


def _hidden(db: Session, ws: WorkspaceScope, viewer: Viewer, request: Request) -> _Hidden:
    """What the caller may not read: the actors of hidden agents (workspace isolation), plus
    — for every member, in a shared workspace as in an isolated one — every actor whose
    human segment is not the caller's own. Dropped from lists; every read keyed by such an
    actor — or a namespace carrying it — answers 404. Empty for an administrator."""
    own_human = None
    identity = require_identity(request)
    if auth_enabled() and not identity.is_admin:
        # a registered non-admin: the ledger's human actor is the username
        # (`routers/chat._caller`, `session_visibility`)
        own_human = identity.username
    return _Hidden(HiddenAgents(db, viewer, ws.id), own_human)


def _human_actor(request: Request) -> str:
    """The ledger's human actor of the caller (`routers/chat._caller`)."""
    return require_identity(request).username if auth_enabled() else "river"


def _event_sessions(db: Session, ws: WorkspaceScope, viewer: Viewer, actor_id: str,
                    session_id: str) -> list[str]:
    """The sessions the events of `session_id` are stored under, in reading order: the id
    itself and — when it names a console conversation whose turns ran under the principal
    carrier — the conversation's derived runtime sessions of the actor's agent, oldest first
    (`runtime_sessions.runtime_sessions_for`, which applies the viewer's rules). One element,
    and no query beyond the lookup, for a session that has none."""
    agent_id = memory_backend.decode_actor(actor_id)["agent_id"]
    derived = runtime_sessions.runtime_sessions_for(
        db, ws.id, session_id, viewer, agent_id=agent_id)
    return list(dict.fromkeys([session_id, *derived]))


# A page token of a read that spans several sessions: `src:<index>:<the store's own token>`.
# A token without the prefix is the store's own and belongs to the first session — what a
# client holds when the conversation gained a derived session between two of its pages.
_SOURCE_TOKEN = "src:"


def _events_page(
    ws: WorkspaceScope, actor_id: str, sessions: list[str], include_payloads: bool,
    next_token: str | None, max_results: int | None,
) -> dict[str, Any]:
    """One page of the events stored under `sessions`, read one session after the other.
    A single session is passed straight through (the store's token unchanged); several are
    chained — a page never mixes two sessions, a session with nothing in it is skipped, and
    the token says which session the next page continues in."""
    backend = memory_backend.get_backend()
    if len(sessions) == 1:
        return _guard(backend.list_events, ws.context, actor_id, sessions[0],
                      include_payloads, next_token, max_results)
    index, token = 0, next_token
    if next_token and next_token.startswith(_SOURCE_TOKEN):
        head, _, rest = next_token[len(_SOURCE_TOKEN):].partition(":")
        if not head.isdigit() or int(head) >= len(sessions):
            # our own token, naming a session this read does not have: never the store's
            raise AppError(
                "memory.invalid_page_token",
                "this page token does not belong to this session's events — read the first "
                "page again",
                status_code=400,
            )
        index, token = int(head), rest or None
    while True:
        page = _guard(backend.list_events, ws.context, actor_id, sessions[index],
                      include_payloads, token, max_results)
        if page.get("next_token"):
            return {**page, "next_token": f"{_SOURCE_TOKEN}{index}:{page['next_token']}"}
        if index + 1 >= len(sessions):
            return {**page, "next_token": None}
        if page.get("items"):
            return {**page, "next_token": f"{_SOURCE_TOKEN}{index + 1}:"}
        index, token = index + 1, None


def _require_actor_visible(hidden: _Hidden, actor_id: str | None) -> None:
    if hidden.hides_actor(actor_id):
        raise NotFoundError("memory.actor_not_found", "memory actor not found")


def _require_namespace_visible(hidden: _Hidden, namespace: str | None) -> None:
    if hidden.hides_namespace(namespace):
        raise NotFoundError("memory.actor_not_found", "memory actor not found")


def _resolve_namespace(
    ws: WorkspaceScope,
    namespace: str | None,
    actor_id: str | None,
    strategy_id: str | None,
) -> str:
    """Explicit namespace wins; otherwise derive it from (actor, strategy)."""
    if namespace:
        return namespace
    if not actor_id:
        raise AppError(
            "memory.namespace_required",
            "Provide either `namespace`, or `actor_id` (+ optional `strategy_id`).",
            status_code=400,
        )
    candidates = _guard(memory_backend.get_backend().resolve_namespaces, ws.context, actor_id)
    usable = [c for c in candidates if c["resolvable"]]
    if strategy_id:
        usable = [c for c in usable if c["strategy_id"] == strategy_id]
    if not usable:
        raise AppError(
            "memory.namespace_required",
            "No resolvable namespace for this actor/strategy combination.",
            status_code=400,
        )
    return usable[0]["namespace"]


@router.get("/overview")
def overview(
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """The default memory and, in `other_memories`, the memories of THIS environment the
    caller may see: the ones the workspace manages (`services/memory_ownership.py`), less
    those workspace isolation hides. Whatever else a backend lists is not named here — to
    an administrator either, who finds it on the resources list to adopt."""
    from app.services import memory_ownership

    out = _guard(memory_backend.get_backend().memory_overview, ws.context)
    managed = memory_ownership.managed_ids(db, ws.context)
    hidden = memory_ownership.hidden_ids(db, ws.context, viewer)
    out["other_memories"] = [
        memory for memory in out.get("other_memories") or []
        if memory.get("id") in managed and memory.get("id") not in hidden
    ]
    return out


@router.get("/actors")
def actors(
    request: Request,
    next_token: str | None = None,
    max_results: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    page = _guard(memory_backend.get_backend().list_actors, ws.context, next_token, max_results)
    hidden = _hidden(db, ws, viewer, request)
    if hidden:
        page["items"] = [a for a in page["items"] if not hidden.hides_actor(a["actor_id"])]
    names = _agent_names(
        db, ws, [a["agent_id"] for a in page["items"] if a["agent_id"]]
    )
    for item in page["items"]:
        # A scoped actor whose agent row is gone keeps scoped=True with a null
        # name — the memory partition outlives the agent it belonged to.
        item["agent_name"] = names.get(item["agent_id"] or "")
    return page


@router.get("/sessions")
def sessions(
    request: Request,
    actor_id: str = Query(min_length=1),
    next_token: str | None = None,
    max_results: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    hidden = _hidden(db, ws, viewer, request)
    _require_actor_visible(hidden, actor_id)
    page = _guard(
        memory_backend.get_backend().list_sessions, ws.context, actor_id, next_token, max_results
    )
    if hidden:
        # an actor's sessions may be attributed by the ledger to a hidden agent (chat /
        # eval run): drop those

        page["items"] = [
            s for s in page["items"] if not hidden.hides_session(s.get("session_id"))
        ]
    session_ids = [s["session_id"] for s in page["items"] if s["session_id"]]
    ledger: dict[str, dict[str, Any]] = {}
    if session_ids:
        rows = (
            db.query(ChatSession, Agent.name)
            .outerjoin(Agent, Agent.id == ChatSession.agent_id)
            .filter(
                ChatSession.workspace_id == ws.id,
                ChatSession.session_id.in_(session_ids),
            )
            .all()
        )
        counts = {
            row[0]: row[1]
            for row in db.query(ChatMessage.session_id, func.count(ChatMessage.id))
            .filter(
                ChatMessage.workspace_id == ws.id,
                ChatMessage.session_id.in_(session_ids),
            )
            .group_by(ChatMessage.session_id)
            .all()
        }
        for chat_session, agent_name in rows:
            ledger[chat_session.session_id] = {
                "agent_id": chat_session.agent_id,
                "agent_name": agent_name,
                "human_actor": chat_session.actor_id,
                "turns": chat_session.turns,
                "message_count": counts.get(chat_session.session_id, 0),
            }
    # per-user policy: a derived per-principal runtime session (`lpp-…`) is one principal's
    # part of a console conversation — it carries that conversation's ledger entry and names
    # it (`conversation_session_id`, additive)
    derived = runtime_sessions.conversation_of(db, ws.id, session_ids)
    if derived:
        missing = sorted(set(derived.values()) - set(ledger))
        if missing:
            more_counts = dict(
                db.query(ChatMessage.session_id, func.count(ChatMessage.id))
                .filter(ChatMessage.workspace_id == ws.id, ChatMessage.session_id.in_(missing))
                .group_by(ChatMessage.session_id)
                .all()
            )
            for chat_session, agent_name in (
                db.query(ChatSession, Agent.name)
                .outerjoin(Agent, Agent.id == ChatSession.agent_id)
                .filter(ChatSession.workspace_id == ws.id, ChatSession.session_id.in_(missing))
                .all()
            ):
                ledger[chat_session.session_id] = {
                    "agent_id": chat_session.agent_id, "agent_name": agent_name,
                    "human_actor": chat_session.actor_id, "turns": chat_session.turns,
                    "message_count": more_counts.get(chat_session.session_id, 0),
                }
    for item in page["items"]:
        # None for sessions the console never wrote (eval runs, /v1 API callers).
        conversation = derived.get(item["session_id"])
        item["ledger"] = ledger.get(conversation or item["session_id"])
        if conversation:
            item["conversation_session_id"] = conversation
    return page


@router.get("/events")
def events(
    request: Request,
    actor_id: str = Query(min_length=1),
    session_id: str = Query(min_length=1),
    include_payloads: bool = True,
    next_token: str | None = None,
    max_results: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    hidden = _hidden(db, ws, viewer, request)
    _require_actor_visible(hidden, actor_id)
    if hidden.hides_session(session_id) or session_id in session_visibility.hidden_session_ids(
        db, ws.id, require_identity(request), _human_actor(request)
    ):
        # a hidden agent's session, or a conversation somebody else opened (by its own id or
        # by one of its derived runtime sessions): not this caller's to read, in either mode
        raise NotFoundError("memory.actor_not_found", "memory actor not found")
    return _events_page(
        ws, actor_id, _event_sessions(db, ws, viewer, actor_id, session_id),
        include_payloads, next_token, max_results,
    )


@router.get("/namespaces")
def namespaces(
    request: Request,
    actor_id: str = Query(min_length=1),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _require_actor_visible(_hidden(db, ws, viewer, request), actor_id)
    return {"items": _guard(memory_backend.get_backend().resolve_namespaces, ws.context, actor_id)}


@router.get("/records")
def records(
    request: Request,
    actor_id: str | None = None,
    strategy_id: str | None = None,
    namespace: str | None = None,
    next_token: str | None = None,
    max_results: int | None = Query(default=None, ge=1, le=100),
    include_superseded: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Long-term records of one namespace. Records the merge strategy
    superseded, soft-deleted or expired are hidden by default — ``include_superseded=true``
    lists them too (each row carries ``active`` and the op-history fields). ``can_delete``
    (additive): whether the caller may delete records of the ``actor_id`` they asked
    with — false without one, a delete needs it."""
    hidden = _hidden(db, ws, viewer, request)
    _require_actor_visible(hidden, actor_id)
    _require_namespace_visible(hidden, namespace)
    resolved = _resolve_namespace(ws, namespace, actor_id, strategy_id)
    _require_namespace_visible(hidden, resolved)
    page = _guard(
        memory_backend.get_backend().list_records,
        ws.context,
        resolved,
        strategy_id,
        next_token,
        max_results,
        include_superseded=include_superseded,
    )
    # may the caller delete the records of the actor they listed (the delete takes
    # that actor)? The page offers the action from this, the delete route decides again.
    return {**page, "can_delete": _may_delete_records(request, actor_id)}


@router.post("/records/search")
def search_records(
    req: SearchRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    hidden = _hidden(db, ws, viewer, request)
    _require_actor_visible(hidden, req.actor_id)
    _require_namespace_visible(hidden, req.namespace)
    resolved = _resolve_namespace(ws, req.namespace, req.actor_id, req.strategy_id)
    _require_namespace_visible(hidden, resolved)
    found = _guard(
        memory_backend.get_backend().search_records,
        ws.context,
        resolved,
        req.query,
        req.top_k,
        req.strategy_id,
    )
    return {**found, "can_delete": _may_delete_records(request, req.actor_id)}


def _may_delete_records(request: Request, actor_id: str | None) -> bool:
    """Whose long-term records these are to delete: an administrator's always; a
    member's when the actor is the platform's partition of THEIR OWN memory
    (``<agent>__<their username>``, `memory_backend.scoped_actor`). Who created the agent
    does not matter — what an agent learnt about a person is that person's to remove. An
    unscoped actor (written outside the platform; nothing says it is this person's) stays an
    administrator's. Another person's actor never reaches here: `_hidden` answers 404."""
    identity = require_identity(request)
    if identity.is_admin:
        return True
    if not actor_id:
        return False
    decoded = memory_backend.decode_actor(actor_id)
    return bool(decoded["agent_id"]) and decoded["human_actor"] == _human_actor(request)


def _require_record_owner(request: Request, actor_id: str) -> None:
    if not _may_delete_records(request, actor_id):
        raise AppError(
            "memory.record_forbidden",
            "only an administrator may delete the records of a memory that was not "
            "written for one person by the platform",
            {"actor_id": actor_id, "agent_id": memory_backend.decode_actor(actor_id)["agent_id"]},
            status_code=403,
        )


@router.delete("/records/{record_id}")
def delete_record(
    record_id: str,
    request: Request,
    actor_id: str = Query(min_length=1),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Delete one long-term record. ``actor_id`` is mandatory: the backend
    confirms the record belongs to that actor AND this workspace's store before deleting,
    so a record id alone never identifies — or removes — another actor's memory."""
    _require_actor_visible(_hidden(db, ws, viewer, request), actor_id)  # hidden → 404 before 403
    _require_record_owner(request, actor_id)
    return _guard(memory_backend.get_backend().delete_record, ws.context, record_id, actor_id)


@router.get("/extraction-jobs")
def extraction_jobs(
    request: Request,
    actor_id: str | None = None,
    session_id: str | None = None,
    strategy_id: str | None = None,
    status: str | None = None,
    next_token: str | None = None,
    max_results: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    hidden = _hidden(db, ws, viewer, request)
    _require_actor_visible(hidden, actor_id)
    page = _guard(
        memory_backend.get_backend().list_extraction_jobs,
        ws.context,
        actor_id,
        session_id,
        strategy_id,
        status,
        next_token,
        max_results,
    )
    if hidden:
        page["items"] = [
            j for j in page["items"] if not hidden.hides_actor(j.get("actor_id"))
        ]
    return page
