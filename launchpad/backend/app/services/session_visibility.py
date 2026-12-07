"""Chat-session visibility — the CN member rule as ONE predicate.

A member lists only the chat sessions THEY opened —
`chat_sessions.created_by` = their `users.id`, or, for a row without a creator, one
whose first actor is their username — an administrator every session.

Chat sessions are PERSONAL in BOTH visibility modes (users-and-ownership §4 / §7):
every by-id chat route — history, memory
rail, stop, reattach, and a `POST /api/chat/{agent}` that names an existing `session_id` —
resolves the row through `require_own` and answers `404 chat.session_not_found` for a
session the caller could not list, under `shared` as under `isolated`. (By-id access that
stayed open under `shared` would let a member end an administrator's live
session, read its memory rail and append turns into it.) The same rule decides who may
CONTINUE a conversation on every entrance — the Chat page, `/v1 …/invoke[-stream]` and the
console's test invoke: it is asked inside the one invoke chain
(`services.invoke.own_session`, by the caller's facts: `opened_by`), so an entrance cannot
forget it. A session with no ledger row (never written by the console or `/v1`, or the
first turn still running) has an unknown owner and stays open to whoever holds the id.

The CONTENT of a conversation follows the same predicate, in BOTH visibility modes: what
its opener said, what the agent answered, every tool's input and output, and anything a
session id or a trace id resolves to — the observability `traces` / `sessions` lists and
details, a session's transcript and previews, on-demand scoring, the Chat page's trace rail
and the Memory page's per-user reads — is read by the member who opened the conversation and
by an administrator, nobody else (`hidden_session_ids` / `mentions`). A by-id read of
another member's conversation answers the route's 404, never 403; a list does not carry it.
Members' conversations are private, whatever the workspace shares. Workspace sharing still decides
who sees an AGENT, a dataset, a run — not who reads what somebody said to an agent.

A REPLAY the platform ran is read like a conversation of the person who started it:
it acts as its initiator — their policies, their COA grants — so what
it said and what came back holds what that person may see. The sessions an evaluation run,
a round of canary traffic or an optimiser's rollouts sent their turns in are recorded with
their initiator before the job is dispatched (`services/replay_sessions.py`), and this
module folds them into the same predicate: another person's replay sessions are on the
denylist (`others_session_ids` — every surface above inherits it, and the evaluation pages'
judge text through `evaluation/privacy.py`), a turn sent under one is `404
chat.session_not_found` (`replay_guard`), and only a person's OWN replays are among what an
evaluation they start may cover. A replay without a recorded initiator (the built-in
administrator's) is an administrator's. Were a replayed session "nobody's conversation"
that followed the run's visibility, a member
could write a dataset, have somebody with more rights replay it, and read the result.

Not a person's conversation, so not covered by this predicate: a runtime session with no
ledger row and no replay row (an external caller invoking the runtime directly) is nobody's
here — `services/observability_access.py` gives it to the owner of the agent that served it
and to an administrator. Internal readers (the evaluation
worker, online evaluation, job threads) call the services, not these routes, and are not
filtered here;
`/v1` has no read route. The two entry points that turn a conversation into a dataset on
a member's behalf (`evaluation/pipeline_routers`: from-sessions and pipeline runs) do ask it.

WHAT AN EVALUATION MAY READ follows its initiator:
a member holding `eval.run` has the evaluators judge the conversations THEY opened;
judging everybody's is an administrator's to start. The internal readers stay unfiltered —
the scope is fixed where the hub decides which sessions a worker is handed
(`evaluable_session_ids` / `own_window_session_ids`, asked by `evaluation.service.plan_run`,
the online scheduler's scan and the recommendation evidence), from a snapshot of whoever
started it (`reader_of`) or, for a standing online configuration, from its creator's
identity at every tick (`reader_of_creator`). It is an ALLOWLIST, unlike the reads above:
the initiator's own ledger conversations, the runtime sessions derived from them, and the
sessions of the replays that person started (their own, like a conversation). A session no
ledger row claims is not provably the initiator's and is left to an administrator.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, not_, or_
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.models.ledger import ChatSession
from app.services.runtime_sessions import PREFIX as DERIVED_PREFIX

if TYPE_CHECKING:
    from app.routers.auth import Identity
    from app.services.visibility import Viewer



def _own(user_id: str | None, human_actor: str) -> Any:
    """The rows a caller opened, as a predicate that is TRUE or FALSE for every row, never
    NULL — so it can be negated. A bare `created_by = :id` is NULL for a row without a
    creator (the built-in administrator's conversations, a row stored without one), and
    `NOT NULL` selects nothing: such a conversation would be missing from the denylist, i.e.
    readable by every member the observability routes let in."""
    legacy = and_(ChatSession.created_by.is_(None), ChatSession.actor_id == human_actor)
    if user_id is None:
        return legacy
    mine = and_(ChatSession.created_by.is_not(None), ChatSession.created_by == user_id)
    return or_(mine, legacy)


def own_clause(identity: Identity, human_actor: str) -> Any:
    """The sessions `identity` may list, as a SQL predicate — or None (no filter) for an
    administrator."""
    if identity.is_admin:
        return None
    return _own(identity.user_id, human_actor)


def may_list(identity: Identity, human_actor: str, session: ChatSession | None) -> bool:
    """The per-row form of `own_clause`. A missing row (no ledger session yet) is open."""
    return opened_by(session, user_id=identity.user_id, human_actor=human_actor,
                     is_admin=identity.is_admin)


def opened_by(session: ChatSession | None, *, user_id: str | None, human_actor: str,
              is_admin: bool) -> bool:
    """`may_list` for a caller known by its three facts — what the invoke chain has of the
    person behind a turn (`services.invoke.own_session`: a console session or a `/v1`
    access credential, the same account either way)."""
    if session is None or is_admin:
        return True
    mine = session.created_by is not None and session.created_by == user_id
    legacy_mine = session.created_by is None and session.actor_id == human_actor
    return mine or legacy_mine


def require_own(identity: Identity, human_actor: str, session: ChatSession | None,
                ) -> ChatSession | None:
    """THE choke point of every by-id chat route: the row the caller may act
    on — their own (`may_list`), or any as an administrator — in BOTH visibility modes; a
    missing row (no ledger session yet) passes through as None for the caller to treat as
    open or as the route's 404. Anything else is `404 chat.session_not_found`, never 403:
    a session id is not probeable, and the answer is the one an unknown id gets."""
    if not may_list(identity, human_actor, session):
        raise NotFoundError("chat.session_not_found", "chat session not found")
    return session


def hidden_session_ids(
    db: Session, workspace_id: str | None, identity: Identity, human_actor: str,
    viewer: Viewer | None = None,
) -> frozenset[str]:
    """The ledger session ids of this workspace the caller could not list — every
    conversation another member opened — with the runtime sessions derived from them. In
    BOTH visibility modes (`viewer` is accepted for the callers that have one and
    decides nothing); empty, without a query, for an administrator only."""
    return others_session_ids(
        db, workspace_id, user_id=identity.user_id, human_actor=human_actor,
        is_admin=identity.is_admin,
    )


class OthersSessions(frozenset[str]):
    """The denylist `others_session_ids` answers a member with: the ledger's sessions that
    are somebody else's, plus ONE rule no finite set can hold — a derived runtime session
    (`lpp-…`, `principal_mint.runtime_session_id`) the ledger does not give the caller is
    somebody else's too.

    Such an id exists only because the hub ran a PERSON's turn under it, so "no record
    says whose" is never "nobody's": the record may be gone, or not written yet.
    `own_derived` is what the ledger does give the caller beyond the conversations they
    opened: their derived sessions, the sessions their A2A peers ran in and the sessions of
    the replays they started.

    Always true as a condition (the rule holds even when no ledger session is hidden), and
    a union keeps the rule. An administrator's answer is a plain empty `frozenset`."""

    own_derived: frozenset[str]

    def __new__(cls, hidden: Iterable[str] = (),
                own_derived: Iterable[str] = ()) -> OthersSessions:
        self = super().__new__(cls, hidden)
        self.own_derived = frozenset(own_derived)
        return self

    def __contains__(self, session_id: object) -> bool:
        if super().__contains__(session_id):
            return True
        return (isinstance(session_id, str) and session_id.startswith(DERIVED_PREFIX)
                and session_id not in self.own_derived)

    def __bool__(self) -> bool:
        return True

    def __or__(self, other: Any) -> OthersSessions:
        own = self.own_derived
        if isinstance(other, OthersSessions):
            own = own & other.own_derived
        return OthersSessions(frozenset(self).union(other), own)

    __ror__ = __or__


def others_session_ids(
    db: Session, workspace_id: str | None, *, user_id: str | None, human_actor: str,
    is_admin: bool,
) -> frozenset[str]:
    """`hidden_session_ids` for a caller known by its three facts — what a background job
    snapshots on the request thread (`reader_of`) and re-reads the ledger with.
    `workspace_id=None` asks about every workspace: for a reader that is not bound to one
    (the evaluation pages' session picker takes any log group of the account).

    Three kinds of session are somebody else's: a conversation another person opened, a
    session of a replay another person started (`services/replay_sessions.py`), and a
    derived runtime session the ledger does not give the caller (`OthersSessions`). A
    replay session wins over a ledger row of the same id: a member who opens a
    "conversation" under the id of somebody's replay does not make that replay theirs."""
    if is_admin:
        return frozenset()
    own = _own(user_id, human_actor)
    rows = db.query(ChatSession.session_id, own.label("own"))
    if workspace_id is not None:
        rows = rows.filter(ChatSession.workspace_id == workspace_id)
    hidden: set[str] = set()
    mine: set[str] = set()
    for sid, is_own in rows:
        if sid:
            (mine if is_own else hidden).add(sid)
    # per-user policy: a hidden conversation's per-principal runtime sessions (`lpp-…`,
    # principal_mint) carry its spans and memory — hidden with it
    from app.services import principal_mint, replay_sessions

    hidden |= principal_mint.derived_session_ids(db, session_ids=hidden)
    hidden |= _peer_sessions(db, hidden)
    hidden |= replay_sessions.others(db, workspace_id, user_id)
    own_derived = principal_mint.derived_session_ids(db, session_ids=mine - hidden)
    # … and the sessions the A2A peers of the caller's own conversations ran in: the
    # ledger has no row for them either, and they are part of those conversations
    own_derived |= _peer_sessions(db, (mine - hidden) | own_derived)
    own_derived |= replay_sessions.own(db, workspace_id, user_id)
    return OthersSessions(hidden, own_derived - hidden)


def _peer_sessions(db: Session, hidden: set[str]) -> set[str]:
    """The sessions the A2A PEERS of a set of conversations ran in: the generated agent
    code calls each declared peer in `sha256("<its runtime session>|<peer ARN>")`
    (`replay_sessions.peer_session_ids`), and what it asked the peer and what the peer
    answered is part of that conversation. No ledger row names such a session, so without
    this it would read as an external caller's — nobody's, i.e. the peer agent's owner's. `hidden`:
    the conversations asked about (somebody else's, or the caller's own), with their
    derived runtime sessions. Peers of peers are not known here.
    One query for the agents that declare a peer; none of them, no further query."""
    from app.models.ledger import Agent
    from app.models.policy import PolicyRuntimeSession
    from app.services import replay_sessions

    if not hidden:
        return set()
    callers = {
        agent_id: spec for agent_id, spec in db.query(Agent.id, Agent.spec)
        if any(isinstance(tool, dict) and tool.get("type") == "a2a"
               for tool in (spec or {}).get("tools") or [])
    }
    if not callers:
        return set()
    by_agent: dict[str, set[str]] = {}
    rows = db.query(ChatSession.agent_id, ChatSession.session_id).filter(
        ChatSession.agent_id.in_(list(callers)))
    for agent_id, session_id in rows:
        if session_id in hidden:
            by_agent.setdefault(agent_id, set()).add(session_id)
    derived = db.query(PolicyRuntimeSession.agent_id, PolicyRuntimeSession.session_id,
                       PolicyRuntimeSession.runtime_session_id).filter(
        PolicyRuntimeSession.agent_id.in_(list(callers)))
    for agent_id, session_id, runtime_session_id in derived:
        if session_id in hidden and runtime_session_id:
            by_agent.setdefault(agent_id, set()).add(runtime_session_id)
    peers: set[str] = set()
    for agent_id, sessions in by_agent.items():
        peers.update(replay_sessions.peer_session_ids(callers[agent_id], sorted(sessions)))
    return peers


def namesake_guard(db: Session, workspace_id: str | None, agent_id: str,
                   session_id: str | None, *, user_id: str | None, human_actor: str) -> None:
    """The invoke chain's word on an id that has no row under THIS agent: a conversation
    is not opened under an id another person's conversation already has on another agent
    of the workspace — `404 chat.session_not_found`, the answer another person's
    conversation gets, with nothing sent or recorded. The ledger is per (agent, session id)
    while everything that says whose a session is asks by the id alone: a second row would make
    the first one "the caller's own" to the evaluation entrances, and "somebody else's" to
    the person who opened it. For an administrator too — an administrator reads every
    conversation without taking its id. A person's own id on a second agent stays theirs
    to use."""
    if not session_id:
        return
    rows = db.query(ChatSession).filter(
        ChatSession.workspace_id == workspace_id, ChatSession.session_id == session_id,
        ChatSession.agent_id != agent_id)
    if any(not opened_by(row, user_id=user_id, human_actor=human_actor, is_admin=False)
           for row in rows):
        raise NotFoundError("chat.session_not_found", "chat session not found")


def replay_guard(db: Session, workspace_id: str | None, session_id: str | None, *,
                 user_id: str | None, is_admin: bool) -> None:
    """The invoke chain's half of the replay rule: a turn under the session id of a replay
    somebody else started is `404 chat.session_not_found` — the answer an unknown id gets —
    and nothing is sent or recorded. Without it a member who learnt such an id (a run lists
    its sessions) could open a conversation under it; its spans would then be read as
    theirs."""
    from app.services import replay_sessions

    row = replay_sessions.row_of(db, workspace_id, session_id)
    if not replay_sessions.started_by(row, user_id=user_id, is_admin=is_admin):
        raise NotFoundError("chat.session_not_found", "chat session not found")


def reader_of(identity: Identity, human_actor: str) -> dict[str, Any]:
    """The caller as a job payload keeps it (JSON): enough for `others_of_reader` later."""
    return {"user_id": identity.user_id, "human_actor": human_actor,
            "admin": bool(identity.is_admin)}


def reader_of_request(request: Any) -> dict[str, Any]:
    """`reader_of` for the caller of a request (the human actor as `routers/chat._caller`
    names it: the username, or the local operator's fixed name while sign-in is off)."""
    from app.routers.auth import enabled, require_identity

    identity = require_identity(request)
    return reader_of(identity, identity.username if enabled() else "river")


def others_of_reader(db: Session, workspace_id: str | None, reader: Any) -> frozenset[str]:
    """`others_session_ids` for a snapshotted `reader_of`. A payload without one
    reads as a member nobody is: every ledger conversation of the
    workspace is another person's."""
    reader = reader if isinstance(reader, dict) else {}
    return others_session_ids(
        db, workspace_id, user_id=reader.get("user_id"),
        human_actor=str(reader.get("human_actor") or ""), is_admin=reader.get("admin") is True,
    )


ADMIN_READER: dict[str, Any] = {"user_id": None, "human_actor": "", "admin": True}
_CHUNK = 500  # ids per IN (…): well under SQLite's bound-parameter limit


def reader_is_admin(reader: Any) -> bool:
    """Only a snapshot that SAYS administrator is one: a missing or malformed reader (a
    caller that names nobody) reads as a member nobody is."""
    return (isinstance(reader, dict) and reader.get("admin") is True
            and reader.get("active") is not False)


def reader_is_active(reader: Any) -> bool:
    """False only for `reader_of_creator`'s answer about an account that is gone, disabled
    or expired: nobody is left to read for, so nothing is read."""
    return not (isinstance(reader, dict) and reader.get("active") is False)


def reader_of_creator(db: Session, created_by: str | None) -> dict[str, Any]:
    """The CURRENT identity of a row's creator, as a reader — for work that outlives the
    request that started it (an online evaluation configuration is scanned every tick, an
    evaluation-plan generation reads its seed conversations on a background task). No
    recorded creator is an administrator's (the built-in administrator, a system path, a
    row stored without one — the ownership rule, users-and-ownership §4); an account that is an
    administrator now reads everything; any other account reads its own conversations; a
    creator whose account is gone, disabled or expired reads NOTHING (`active: False`) —
    not even what it opened: nobody is left to read for."""
    if created_by is None:
        return dict(ADMIN_READER)
    from app.models.ledger import User
    from app.services import users as users_service

    user = db.get(User, created_by)
    if user is None:
        return {"user_id": created_by, "human_actor": "", "admin": False, "active": False}
    active = user.status == users_service.STATUS_ACTIVE and not users_service.is_expired(user)
    return {"user_id": user.id, "human_actor": user.username,
            "admin": active and user.role == "admin", "active": active}


def _chunks(values: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start:start + _CHUNK]


def evaluable_session_ids(db: Session, workspace_id: str | None, reader: Any,
                          session_ids: Iterable[str], *,
                          agent_id: str | None = None) -> list[str]:
    """Those of `session_ids`, in order, a passive evaluation started by `reader` may hand
    to a worker: all of them for an administrator; for anybody else the conversations the
    reader opened (the own-session predicate), the runtime sessions derived from those, and
    the sessions of the replays the reader started. Everything else — another member's
    conversation, another person's replay, a session no ledger row claims, an id that does
    not exist — is dropped alike, so the answer does not tell which it was.

    `agent_id`: the agent that is evaluated, where the caller has one — a conversation is
    then the reader's ON THAT AGENT (the ledger is per agent and session id; a row the
    reader has under the id on another agent says nothing about this one's telemetry). And
    an id that is also somebody else's conversation, on any agent, is never the reader's:
    the id alone cannot say which of the two a worker would read."""
    wanted = list(dict.fromkeys(str(s) for s in session_ids if s))
    if reader_is_admin(reader) or not wanted:
        return wanted
    if not reader_is_active(reader):
        return []
    reader = reader if isinstance(reader, dict) else {}
    own = _own(reader.get("user_id"), str(reader.get("human_actor") or ""))
    on_agent = (ChatSession.agent_id == agent_id,) if agent_id else ()
    from app.models.policy import PolicyRuntimeSession

    keep: set[str] = set()
    shared: set[str] = set()
    for chunk in _chunks(wanted):
        keep |= {sid for (sid,) in db.query(ChatSession.session_id).filter(
            ChatSession.workspace_id == workspace_id, ChatSession.session_id.in_(chunk), own,
            *on_agent)}
        shared |= {sid for (sid,) in db.query(ChatSession.session_id).filter(
            ChatSession.workspace_id == workspace_id, ChatSession.session_id.in_(chunk),
            not_(own))}
        # a governed conversation runs under per-principal runtime sessions (`lpp-…`): one
        # of those is the reader's when the conversation it was derived from is
        derived = db.query(PolicyRuntimeSession.runtime_session_id).join(
            ChatSession, and_(ChatSession.session_id == PolicyRuntimeSession.session_id,
                              ChatSession.agent_id == PolicyRuntimeSession.agent_id)
        ).filter(ChatSession.workspace_id == workspace_id,
                 PolicyRuntimeSession.runtime_session_id.in_(chunk), own, *on_agent)
        keep |= {sid for (sid,) in derived}
    keep -= shared
    from app.services import replay_sessions

    user_id = reader.get("user_id")
    # a replay session is its initiator's whatever a ledger row of the same id says
    foreign = replay_sessions.others(db, workspace_id, user_id, wanted)
    keep |= replay_sessions.own(db, workspace_id, user_id, wanted)
    return [sid for sid in wanted if sid in keep and sid not in foreign]


def evaluable_universe(db: Session, workspace_id: str | None, reader: Any) -> frozenset[str]:
    """Every session of the workspace `evaluable_session_ids` would keep for a reader who
    is not an administrator — for a caller that filters rows one at a time (the evaluation
    pages' session pickers): the reader's conversations, their derived runtime sessions and
    the sessions of the replays the reader started."""
    if not reader_is_active(reader):
        return frozenset()
    reader = reader if isinstance(reader, dict) else {}
    mine = _own(reader.get("user_id"), str(reader.get("human_actor") or ""))
    own = {sid for (sid,) in db.query(ChatSession.session_id).filter(
        ChatSession.workspace_id == workspace_id, mine) if sid}
    # an id that is also somebody else's conversation is not the reader's (see
    # `evaluable_session_ids`)
    own -= {sid for (sid,) in db.query(ChatSession.session_id).filter(
        ChatSession.workspace_id == workspace_id, not_(mine)) if sid}
    from app.services import principal_mint, replay_sessions

    own |= principal_mint.derived_session_ids(db, session_ids=own)
    user_id = reader.get("user_id")
    own -= replay_sessions.others(db, workspace_id, user_id)
    own |= replay_sessions.own(db, workspace_id, user_id)
    return frozenset(own)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def own_window_session_ids(
    db: Session, workspace_id: str | None, reader: Any, *, agent_id: str | None,
    start: datetime, end: datetime, limit: int,
) -> list[str]:
    """The conversations `reader` opened with `agent_id` that were active between `start`
    and `end`, newest first, at most `limit` — a member's time-window evaluation. Read from
    the ledger, not from the telemetry: the ledger is what says whose a conversation is,
    and a telemetry scan capped at `limit` sessions of everybody could miss the reader's."""
    if not agent_id or not reader_is_active(reader):
        return []  # a log source has no ledger conversations; a lapsed account reads nothing
    reader = reader if isinstance(reader, dict) else {}
    rows = db.query(ChatSession.session_id).filter(
        ChatSession.workspace_id == workspace_id, ChatSession.agent_id == agent_id,
        _own(reader.get("user_id"), str(reader.get("human_actor") or "")),
        ChatSession.last_at >= _naive_utc(start), ChatSession.created_at <= _naive_utc(end),
    ).order_by(ChatSession.last_at.desc()).limit(int(limit))
    return list(dict.fromkeys(sid for (sid,) in rows if sid))


def mentions(payload: Any, hidden: frozenset[str], depth: int = 0) -> bool:
    """True when an observability payload carries a hidden session id anywhere."""
    if not hidden or depth > 12:
        return False
    if isinstance(payload, str):
        return payload in hidden
    if isinstance(payload, dict):
        return any(mentions(v, hidden, depth + 1) for v in payload.values())
    if isinstance(payload, list | tuple):
        return any(mentions(v, hidden, depth + 1) for v in payload)
    return False
