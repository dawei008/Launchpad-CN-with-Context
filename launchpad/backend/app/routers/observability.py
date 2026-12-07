"""Observability API — read-only aggregations over aws/spans + AgentCore metrics.

Read endpoints are GET, cached 60s per (view, range) inside the service layer;
`force=true` bypasses the cache. The one scoring endpoint
(`POST /sessions/{id}/evaluate`) is synchronous, uncached and persists nothing.
Input validation is strict: range whitelist, trace ids are 32 lowercase hex chars,
session ids match the platform id shape.
Violations return the standard {code, message, detail} envelope (422).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import NotFoundError
from app.evaluation import eval_access
from app.evaluation.models import EvalEvaluator
from app.models.ledger import ChatSession
from app.routers.auth import enabled as auth_enabled
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import observability, runtime_sessions, session_visibility, visibility
from app.services import traces as trace_service
from app.services.agent_access import HiddenAgents
from app.services.observability_access import TelemetryAccess
from app.services.visibility import Viewer, require_viewer

router = APIRouter(prefix="/api/observability", tags=["observability"])
# The Chat page's trace rail keeps upstream's path (`/api/traces/{session_id}`), outside
# the `/api/observability` prefix; it reads the same spans source as the views above.
traces_router = APIRouter(prefix="/api", tags=["observability"])

RangeParam = Annotated[str, Query(pattern="^(1h|6h|24h|7d)$")]
TraceIdParam = Annotated[str, Path(pattern="^[0-9a-f]{32}$")]
# Same alphabet as observability.SESSION_ID_RE — external callers compose
# runtimeSessionIds like `<ulid>#feishu#<chat_id>`, so `#` `:` `.` `@` are
# legitimate; quote / backslash / pipe stay excluded (Logs Insights literals).
SessionIdParam = Annotated[str, Path(pattern=r"^[A-Za-z0-9_\-#:.@]{8,256}$")]
AgentParam = Annotated[str | None, Query(max_length=64, pattern=r"^[A-Za-z0-9._-]+$")]
StatusParam = Annotated[str | None, Query(pattern="^(ok|error)$")]
SessionSearchParam = Annotated[
    str | None, Query(max_length=256, pattern=r"^[A-Za-z0-9_\-#:.@]+$")
]


def _hidden(db: Session, ws: WorkspaceScope, viewer: Viewer) -> HiddenAgents:
    """Agents workspace isolation hides from the caller: their rows are dropped and
    their details answer 404 — after the per-workspace cache."""
    return HiddenAgents(db, viewer, ws.id)


def reads_the_account(request: Request) -> bool:
    """Whether this request reads the account's spans log without the provenance question:
    the open console only (sign-in off — a local operator who holds the account's own
    credentials). Whoever signs in, an administrator included, reads THIS environment's
    telemetry: another environment's sessions are not this console's to list, count or
    open (`services/observability_access.py`)."""
    return not auth_enabled()


def _access(request: Request, db: Session, ws: WorkspaceScope, viewer: Viewer,
            own: frozenset[str] = frozenset()) -> TelemetryAccess:
    """The caller's telemetry rule (`services/observability_access.py`). ``own``: sessions
    a ledger row the route itself read gives this caller."""
    return TelemetryAccess(
        db, ws.context, viewer, admin=require_identity(request).is_admin,
        denied_sessions=_hidden_sessions(request, db, ws, viewer)
        | _hidden(db, ws, viewer).session_ids,
        everything=reads_the_account(request), own_sessions=own,
    )


def _hidden_sessions(
    request: Request, db: Session, ws: WorkspaceScope, viewer: Viewer
) -> frozenset[str]:
    """The ledger chat sessions the caller did not open (`services/session_visibility.py`):
    a conversation's content is its opener's and an administrator's, in a shared workspace
    as in an isolated one — dropped from the span-derived lists, 404 by id. Computed once
    per request; empty without a query for an administrator."""
    cached = getattr(request.state, "others_sessions", None)
    if isinstance(cached, frozenset):
        return cached
    identity = require_identity(request)
    human_actor = identity.username if auth_enabled() else "river"
    hidden = session_visibility.hidden_session_ids(db, ws.id, identity, human_actor, viewer)
    request.state.others_sessions = hidden
    return hidden


def _drop_hidden(
    rows: list[dict[str, Any]], hidden: HiddenAgents, sessions: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    if not hidden and not sessions:
        return rows
    return [
        r for r in rows
        if not hidden.hides_service(r.get("service"))
        and not hidden.hides_session(r.get("session_id"))
        and (r.get("session_id") or "") not in sessions
    ]


def _listed_traces(
    request: Request, db: Session, ws: WorkspaceScope, viewer: Viewer,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """The trace rows of ``payload`` this caller's trace list shows — the ONE filter of the
    list route and of the dashboard, so the two cannot count different traces."""
    rows = payload["traces"]
    rows = _drop_hidden(rows, _hidden(db, ws, viewer), _hidden_sessions(request, db, ws, viewer))
    access = _access(request, db, ws, viewer)
    return [access.trace_row(row) for row in rows if access.row(row)]


def _listed_sessions(
    request: Request, db: Session, ws: WorkspaceScope, viewer: Viewer,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """The session rows of ``payload`` this caller's session list shows (see
    `_listed_traces`)."""
    rows = payload["sessions"]
    rows = _drop_hidden(rows, _hidden(db, ws, viewer), _hidden_sessions(request, db, ws, viewer))
    access = _access(request, db, ws, viewer)
    return [row for row in rows if access.row(row)]


@router.get("/dashboard")
def dashboard(
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """The dashboard of the rows this caller's session and trace lists show: a member's is
    about the telemetry that member may read, an administrator's about everything the
    administrator's lists hold — the same read, the same filter, so the figures and the
    lists agree. ``scope`` says which it is, whether the lists' row windows cut the range
    short (``truncated``) and how many health-check traces were left out."""
    source = observability.dashboard_rows(range, db, ws.context, force=force)
    traces_payload, sessions_payload = source["traces"], source["sessions"]
    listed_traces = _listed_traces(request, db, ws, viewer, traces_payload)
    listed_sessions = _listed_sessions(request, db, ws, viewer, sessions_payload)
    body = observability.dashboard_of(
        range, listed_traces, listed_sessions, source["tools"].get("tool_calls") or [])
    trace_limit = traces_payload.get("limit")
    session_limit = sessions_payload.get("limit")
    is_admin = require_identity(request).is_admin
    # the windows are cut BEFORE the visibility rules, so a full window may have pushed
    # out rows this caller could read. An administrator is told when the windows are
    # full; a member only when THEIR OWN rows fill one — a full window of other people's
    # calls is not theirs to learn of (the page says the windows' sizes to everybody)
    seen_traces = traces_payload.get("traces") or [] if is_admin else listed_traces
    seen_sessions = sessions_payload.get("sessions") or [] if is_admin else listed_sessions
    ages = [float((part.get("cache") or {}).get("age_seconds") or 0.0)
            for part in source.values()]
    return {
        **{key: value for key, value in body.items() if key != "system_traces"},
        "scope": {
            "viewer": "admin" if is_admin else "member",
            "trace_limit": trace_limit,
            "session_limit": session_limit,
            "truncated": bool(
                (trace_limit and len(seen_traces) >= trace_limit)
                or (session_limit and len(seen_sessions) >= session_limit)
            ),
            "system_traces": body["system_traces"],
        },
        "cache": {"hit": all((part.get("cache") or {}).get("hit") for part in source.values()),
                  "age_seconds": max(ages, default=0.0)},
    }


@router.get("/traces")
def traces(
    request: Request,
    range: RangeParam = "24h",
    agent: AgentParam = None,
    status: StatusParam = None,
    session: SessionSearchParam = None,
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    payload = observability.list_traces(range, db, ws.context, force=force)
    rows = _listed_traces(request, db, ws, viewer, payload)
    if agent:
        rows = [r for r in rows if r["agent"] == agent or r["service"] == agent]
    if status:
        rows = [r for r in rows if r["status"] == status]
    if session:
        rows = [
            r for r in rows
            if session in (r["session_id"] or "") or session in (r["trace_id"] or "")
        ]
    return {**payload, "traces": rows, "count": len(rows)}


@router.get("/traces/{trace_id}")
def trace_detail(
    trace_id: TraceIdParam,
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    access = _access(request, db, ws, viewer)
    access.require_remote_trace(trace_id, observability.RANGE_HOURS[range])
    payload = observability.get_trace(trace_id, range, db, ws.context, force=force)
    if (
        not access.trace(payload)
        or _hidden(db, ws, viewer).mentions(payload)
        or session_visibility.mentions(payload, _hidden_sessions(request, db, ws, viewer))
    ):
        raise NotFoundError("observability.trace_not_found", "trace not found")
    # one conversation, one id on every page: a trace that ran in a derived per-principal
    # runtime session (`lpp-…`) names the conversation the Chat page and the session list
    # know it by (additive; the cached payload is shared, so it is not written into)
    meta = payload.get("meta") or {}
    conversation = runtime_sessions.conversation_of(
        db, ws.id, [meta.get("session_id") or ""]).get(meta.get("session_id") or "")
    if conversation:
        return {**payload, "meta": {**meta, "conversation_session_id": conversation}}
    return payload


@traces_router.get("/traces/{session_id}")
def chat_session_trace(
    session_id: SessionIdParam,
    request: Request,
    lookback_hours: Annotated[int, Query(ge=1, le=336)] = 3,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """The Chat Inspector's trace rail: `{span_count, spans, cloudwatch_url, …}` for one
    chat session (`services.traces.session_trace`).

    Ownership is the chat-history rule: the id must be a chat session of THIS workspace
    (any agent of it) — otherwise 404 `chat.session_not_found`, indistinguishable from a
    missing one. Fail-soft on
    the Logs Insights side (`unavailable_reason`), never an error for the side panel."""
    owned = (
        db.query(ChatSession.id)
        .filter(ChatSession.workspace_id == ws.id, ChatSession.session_id == session_id)
        .first()
    )
    # a hidden agent's session — or a session the caller did not open, in either
    # visibility mode — reads as missing too
    if (
        owned is None
        or _hidden(db, ws, viewer).hides_session(session_id)
        or session_id in _hidden_sessions(request, db, ws, viewer)
    ):
        raise NotFoundError("chat.session_not_found", "chat session not found")
    agent_id = db.query(ChatSession.agent_id).filter(
        ChatSession.workspace_id == ws.id, ChatSession.session_id == session_id).scalar()
    from app.services import principal_mint

    # a conversation the principal carrier ran also lives under each
    # principal's derived runtime session — the rail reads their spans too
    derived = principal_mint.runtime_sessions_for(agent_id, session_id) if agent_id else []
    try:
        return trace_service.session_trace(
            session_id, ws.context, lookback_hours=lookback_hours, also=derived,
            records_guard=_access(request, db, ws, viewer).records_guard(),
        )
    except NotFoundError:
        # what the id recorded is not (all) this conversation's — a call made under it
        # before the conversation was opened, another service's: the route's one answer
        raise NotFoundError("chat.session_not_found", "chat session not found") from None


@router.get("/sessions")
def sessions(
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    payload = observability.list_sessions(range, db, ws.context, force=force)
    rows = _listed_sessions(request, db, ws, viewer, payload)
    return {**payload, "sessions": rows, "count": len(rows)}


@router.get("/sessions/{session_id}")
def session_detail(
    session_id: SessionIdParam,
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    hidden = _hidden(db, ws, viewer)
    sessions = _hidden_sessions(request, db, ws, viewer)
    if hidden.hides_session(session_id) or session_id in sessions:  # not the viewer's
        raise NotFoundError("observability.session_not_found", "session not found")
    access = _access(request, db, ws, viewer)
    sources = runtime_sessions.source_session_ids(db, ws.id, session_id, viewer)
    access.require_remote_conversation(
        session_id, observability.RANGE_HOURS[range], source_ids=sources)
    payload = observability.get_session(
        session_id, range, db, ws.context, force=force, viewer=viewer,
        records_guard=access.records_guard(session_ids=frozenset(sources)),
        source_session_ids=sources,
    )
    payload = {**payload, "traces": [access.trace_row(row) for row in payload.get("traces") or []]}
    if "online_scores" in payload:
        # what online evaluation scored of this session: of the configurations the caller
        # may read — applied here, to a copy, because the payload is cached per session
        from app.evaluation import online as online_eval

        payload["online_scores"] = online_eval.session_scores_for(
            db, viewer, ws.id, payload["online_scores"])
    if (
        not access.session(payload)
        or hidden.mentions(payload)
        or session_visibility.mentions(payload, sessions)
    ):
        raise NotFoundError("observability.session_not_found", "session not found")
    return payload


@router.get("/sessions/{session_id}/transcript")
def session_transcript(
    session_id: SessionIdParam,
    request: Request,
    agent_id: AgentParam = None,
    since: datetime | None = None,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Conversation only (no span query) — the evaluation result drawer's read;
    `agent_id` attributes a session no ledger row claims, `since` (its first
    span) lets such a session fall back to that agent's content logs."""
    hidden = _hidden(db, ws, viewer)
    sessions = _hidden_sessions(request, db, ws, viewer)
    if hidden.hides_session(session_id) or hidden.hides(agent_id) or session_id in sessions:
        raise NotFoundError("observability.session_not_found", "session not found")
    # a replayed session is read through its evaluation run — one that is
    # not the caller's to read (`eval_access`) reads exactly like a missing session
    run = observability.replay_run_of(db, ws.id, session_id)
    if run is not None and not eval_access.reads(
            viewer, db, ws.id, run.created_by, run.agent_id):
        raise NotFoundError("observability.session_not_found", "session not found")
    # a replay without a recorded initiator (no `replay_sessions` row) still says whose
    # it is: the run names the session, and its starter is the person the ledger
    # gives it to (a run without one is an administrator's)
    vouched = frozenset({session_id}) if (
        run is not None and run.created_by is not None
        and run.created_by == viewer.user_id) else frozenset()
    access = _access(request, db, ws, viewer, own=vouched)
    access.require_session(session_id)
    payload = observability.get_session_transcript(
        session_id, db, ws.context, agent_id, started_at=since, viewer=viewer,
        records_guard=access.records_guard(),
    )
    if hidden.mentions(payload) or session_visibility.mentions(payload, sessions):
        raise NotFoundError("observability.session_not_found", "session not found")
    return payload


class PreviewSession(BaseModel):
    session_id: str = Field(pattern=r"^[A-Za-z0-9_\-#:.@]{8,256}$")
    # the session list's `first` (first span): where a session no ledger row
    # claims starts reading the agent's content logs
    first: datetime | None = None


class SessionPreviewsBody(BaseModel):
    sessions: list[PreviewSession] = Field(
        min_length=1, max_length=observability.MAX_PREVIEW_SESSIONS
    )
    agent_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


@router.post("/session-previews")
def session_previews(
    body: SessionPreviewsBody,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """First input / last output of each session (the task wizard's trajectory
    picker, one page of rows per call; a read, POST only for the per-session
    start times). A session the caller may not see reads as `not_found` — the
    row stays, its content does not."""
    hidden = _hidden(db, ws, viewer)
    # CN: a member's chat sessions are their own (users-and-ownership.md §7) — the same
    # rule the transcript route applies, so a preview never discloses another member's chat
    sessions = _hidden_sessions(request, db, ws, viewer)
    if hidden.hides(body.agent_id):
        raise NotFoundError("observability.session_not_found", "session not found")
    first: dict[str, datetime | None] = {}
    for item in body.sessions:
        first.setdefault(item.session_id, item.first)
    ids = list(first)
    readable = {
        sid: first[sid] for sid in ids
        if not hidden.hides_session(sid) and sid not in sessions
    }
    access = _access(request, db, ws, viewer)
    for sid in list(readable):
        try:
            access.require_session(sid)
        except NotFoundError:
            del readable[sid]
    transcripts = observability.session_transcripts(
        readable, ws.context, body.agent_id, viewer=viewer, records_guard=access.records_guard(),
    )
    gone = {"available": False, "reason": "not_found"}
    previews = []
    for sid in ids:
        transcript = transcripts.get(sid, gone)
        if hidden.mentions(transcript) or session_visibility.mentions(transcript, sessions):
            transcript = gone
        previews.append(observability.transcript_preview(sid, transcript))
    return {"previews": previews}


class SessionEvaluateBody(BaseModel):
    evaluator_ids: list[
        Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")]
    ] = Field(min_length=1, max_length=observability.MAX_ON_DEMAND_EVALUATORS)
    range: Literal["1h", "6h", "24h", "7d"] = "24h"


@router.post("/sessions/{session_id}/evaluate")
def session_evaluate(
    session_id: SessionIdParam,
    body: SessionEvaluateBody,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from app.evaluation.strands_engine import evaluation_lookback_hours

    # another member's conversation answers like a missing one, in either visibility mode:
    # scoring it would read it (and the scores quote it). SCORE NOW scores the ONE session
    # the caller is reading on this page, so its rule is the page's read rule (this denylist
    # and the telemetry provenance below) — not the allowlist of the batch entrances, which
    # hand a worker sessions nobody checked one by one (users-and-ownership §7.2)
    if session_id in _hidden_sessions(request, db, ws, viewer):
        raise NotFoundError("observability.session_not_found", "session not found")
    if viewer.filters:
        # a ledger-attributed session of a hidden agent answers like a missing one
        if HiddenAgents(db, viewer, ws.id).hides_session(session_id):
            raise NotFoundError("observability.session_not_found", "session not found")
        # Reject a hidden evaluator before probing any AWS telemetry.
        custom = [e for e in body.evaluator_ids if not e.startswith("Builtin.")]
        for row in db.query(EvalEvaluator).filter(
            EvalEvaluator.workspace_id == ws.id, EvalEvaluator.id.in_(custom)
        ) if custom else []:
            if not visibility.sees(viewer, db, row.created_by):
                raise NotFoundError(
                    "evaluator.not_found", f"evaluator {row.id} not found"
                )
    access = _access(request, db, ws, viewer)
    sources = runtime_sessions.source_session_ids(db, ws.id, session_id, viewer)
    hours = max(observability.RANGE_HOURS[body.range], evaluation_lookback_hours())
    if len(sources) > 1:
        access.require_remote_conversation(session_id, hours, source_ids=sources)
    else:
        access.require_remote_session(session_id, hours)
    """Score the session on demand through the evaluation engine (SCORE NOW, in-process).

    Synchronous (one judge inference per evaluator), results are returned
    inline and never written to the ledger; 409
    `observability.session_spans_missing` when no spans have landed yet."""
    return observability.evaluate_session(
        session_id, body.range, body.evaluator_ids, ws.context,
        records_guard=access.records_guard(session_ids=frozenset(sources)),
        **({"source_session_ids": sources} if len(sources) > 1 else {}),
    )
