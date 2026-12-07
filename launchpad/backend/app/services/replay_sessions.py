"""Whose a replayed session is — the ledger behind "a replay is read like a conversation of
the person who started it" (contract: docs/cn/interfaces/users-and-ownership.md §7.3).

A replay the platform runs acts as its initiator (`services/eval_tokens.py`): the tested
agent calls the tools that person may call and reads the data COA grants that person. What
comes back — the agent's answers, every tool's input and output, what a judge wrote about
them — therefore holds what THAT person may see, and is theirs and an administrator's to
read, nobody else's. Without this rule a replayed session would be "nobody's conversation"
that every member who can open the evaluation or observability pages reads: a member could
write a dataset, have somebody with more rights replay it, and read the result.

One table, `replay_sessions`: a row per Runtime session a replay sends turns in, with the
initiator. It is written in ONE place, `eval_tokens.prepare` — the step every replay job
passes before it is dispatched (`executor.require_replay_identity`) — so a replayed session
never exists without its row:

* an evaluation run's scenarios (persona scenarios included): the plan's pre-assigned
  session ids;
* a round of canary traffic: the planned sessions;
* an optimiser's rollouts: the session ids the hub pre-assigns in the job
  (`spec.rollout_sessions`; were the worker to make them up, nobody could say whose
  they are).

`services/session_visibility.py` folds the rows into the conversation predicate: another
person's replay sessions join the denylist every content surface asks
(`others_session_ids`), a person's own join what an evaluation they start may cover
(`evaluable_session_ids`). Nothing else decides who reads a replay.

The dataset is not covered: its questions and expected answers stay shared as the workspace
shares them. Scores, labels and counts of a run stay readable to whoever sees the run.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import and_, false
from sqlalchemy.orm import Session

from app.models.ledger import ReplaySession

logger = logging.getLogger("launchpad.replay_sessions")

OWNER_EVAL_RUN = "eval_run"
OWNER_CANARY = "canary"
OWNER_OPTIMIZE = "optimize"
# an optimiser's pre-assigned rollout sessions in its job spec
ROLLOUT_SESSIONS_KEY = "rollout_sessions"
_CHUNK = 500  # ids per IN (…): well under SQLite's bound-parameter limit


class UnplannedReplay(ValueError):
    """A job that sends turns in sessions the hub cannot name: it is not dispatched."""


def planned_sessions(job_type: Any, spec: Mapping[str, Any] | None) -> list[str]:
    """The Runtime sessions a job will send turns in, as the hub planned them: the replayed
    sessions of a batch / insights job, the pre-assigned rollout sessions of an `optimize`
    job. Raises `UnplannedReplay` for a job that would make its session ids up."""
    spec = spec or {}
    if job_type == "optimize":
        sessions = [str(s) for s in spec.get(ROLLOUT_SESSIONS_KEY) or [] if s]
        if not sessions:
            raise UnplannedReplay(
                "an optimize job names the sessions of its rollouts (spec.rollout_sessions): "
                "a replayed session is recorded for the person who started it before it runs")
        return list(dict.fromkeys(sessions))
    if not spec.get("replay", True):
        return []
    return list(dict.fromkeys(
        str(s["session_id"]) for s in spec.get("sessions") or []
        if isinstance(s, Mapping) and s.get("session_id") and s.get("replay", True)))


def peer_session_ids(spec: Mapping[str, Any] | None, session_ids: Iterable[str]) -> list[str]:
    """The Runtime sessions the tested agent's declared A2A peers run in when it calls them
    from `session_ids`: the generated agent code derives one per (its own session, peer)
    as `sha256("<session>|<peer runtime ARN>")` (`templates/a2a_tools.py.tmpl`
    `_a2a_session_id`; a test keeps the two equal). What the agent asked a peer and what the
    peer answered is part of the replay, so those sessions are the initiator's too. Peers
    of peers are not known here."""
    arns: list[str] = []
    for tool in (spec or {}).get("tools") or []:
        if not isinstance(tool, Mapping) or tool.get("type") != "a2a":
            continue
        config = tool.get("config") if isinstance(tool.get("config"), Mapping) else {}
        arn = config.get("runtime_arn")
        if isinstance(arn, str) and arn and arn not in arns:
            arns.append(arn)
    return [hashlib.sha256(f"{sid}|{arn}".encode()).hexdigest()
            for sid in session_ids for arn in arns]


def record(db: Session, *, workspace_id: str | None, agent_id: str, job_id: str,
           owner_kind: str, owner_id: str, created_by: str | None,
           created_by_name: str | None, session_ids: Iterable[str]) -> int:
    """Record `session_ids` as replayed for one initiator; returns how many rows are new.
    A session already recorded keeps its row — its first initiator: a re-dispatched attempt
    replays the same sessions for the same person, and nothing may re-assign a session to
    somebody else. Staged; the caller commits."""
    wanted = list(dict.fromkeys(str(s) for s in session_ids if s))
    known: set[str] = set()
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start:start + _CHUNK]
        known |= {sid for (sid,) in db.query(ReplaySession.session_id).filter(
            ReplaySession.session_id.in_(chunk))}
    fresh = [sid for sid in wanted if sid not in known]
    for sid in fresh:
        db.add(ReplaySession(
            session_id=sid, workspace_id=workspace_id, agent_id=agent_id, job_id=job_id,
            owner_kind=owner_kind, owner_id=owner_id, created_by=created_by or None,
            created_by_name=created_by_name or None))
    return len(fresh)


def _own(user_id: str | None) -> Any:
    """The rows `user_id` started, as a predicate that is TRUE or FALSE for every row, never
    NULL (a row without an initiator is nobody's but an administrator's) — so it can be
    negated, like `session_visibility._own`."""
    if not user_id:
        return false()  # a caller without a users row started none of them
    return and_(ReplaySession.created_by.is_not(None), ReplaySession.created_by == user_id)


def _scoped(query: Any, workspace_id: str | None) -> Any:
    return query if workspace_id is None else query.filter(
        ReplaySession.workspace_id == workspace_id)


def _among(base: Any, session_ids: Iterable[str] | None) -> set[str]:
    if session_ids is None:
        return {sid for (sid,) in base if sid}
    wanted = list(dict.fromkeys(str(s) for s in session_ids if s))
    found: set[str] = set()
    for start in range(0, len(wanted), _CHUNK):
        found |= {sid for (sid,) in base.filter(
            ReplaySession.session_id.in_(wanted[start:start + _CHUNK]))}
    return found


def others(db: Session, workspace_id: str | None, user_id: str | None,
           session_ids: Iterable[str] | None = None) -> set[str]:
    """The replayed sessions of the workspace (`None`: of every workspace) that `user_id`
    did not start — a member's denylist; all of them, or those among `session_ids`. An
    administrator never asks."""
    return _among(_scoped(db.query(ReplaySession.session_id), workspace_id).filter(
        ~_own(user_id)), session_ids)


def own(db: Session, workspace_id: str | None, user_id: str | None,
        session_ids: Iterable[str] | None = None) -> set[str]:
    """The replayed sessions `user_id` started — all of them, or those among
    `session_ids`."""
    if not user_id:
        return set()
    return _among(_scoped(db.query(ReplaySession.session_id), workspace_id).filter(
        _own(user_id)), session_ids)


def others_owners(db: Session, workspace_id: str | None,
                  user_id: str | None) -> frozenset[tuple[str, str]]:
    """`(owner_kind, owner_id)` of every replay of the workspace `user_id` did not start —
    what a surface that reads a replay's product as a whole (a recommendation written from
    an optimiser's rollouts) asks."""
    rows = _scoped(db.query(ReplaySession.owner_kind, ReplaySession.owner_id).distinct(),
                   workspace_id).filter(~_own(user_id))
    return frozenset((kind, owner) for kind, owner in rows)


def row_of(db: Session, workspace_id: str | None, session_id: str | None) -> ReplaySession | None:
    """The replay `session_id` belongs to in this workspace, or None."""
    if not session_id:
        return None
    row = db.get(ReplaySession, session_id)
    if row is None or (workspace_id is not None and row.workspace_id != workspace_id):
        return None
    return row


def started_by(row: ReplaySession | None, *, user_id: str | None, is_admin: bool) -> bool:
    """Whether a caller may read (or continue) what `row`'s replay said: its initiator or
    an administrator. No row: not a replay — the caller's other rules decide."""
    if row is None or is_admin:
        return True
    return bool(user_id) and row.created_by is not None and row.created_by == user_id


# ── replays without a recorded initiator ─────────────────────────────────────


def backfill(db: Session) -> dict[str, int]:
    """Record the replays that have no row, once (idempotent: a recorded session is
    skipped): every evaluation run's replayed scenarios (`eval_runs.scenario_map`) for the
    run's creator — the caller who started it — and every canary's traffic sessions (its
    arm assignments that are no chat conversation) for the canary's creator: who pressed
    "send traffic" was not kept, and it was the creator or an administrator. A row without
    a creator is an administrator's. An optimiser's rollouts without a row cannot be recorded:
    their session ids were made up by the worker and are in no ledger. Commits."""
    from app.evaluation.models import EvalRun  # the evaluation package sits above this one
    from app.models.ledger import ChatSession
    from app.optimization.models import ExperimentAssignment, RuntimeCanary

    added = {"eval_run": 0, "canary": 0}
    for run in db.query(EvalRun).filter(EvalRun.scenario_map.is_not(None)):
        mapping = run.scenario_map
        if not isinstance(mapping, dict) or not mapping:
            continue
        added["eval_run"] += record(
            db, workspace_id=run.workspace_id, agent_id=run.agent_id or "",
            job_id=run.batch_eval_id or run.id, owner_kind=OWNER_EVAL_RUN, owner_id=run.id,
            created_by=run.created_by, created_by_name=run.created_by_name,
            session_ids=[str(sid) for sid in mapping])
    canaries = {row.id: row for row in db.query(RuntimeCanary)}
    by_canary: dict[str, list[str]] = {}
    for owner_id, session_id in db.query(
            ExperimentAssignment.owner_id, ExperimentAssignment.session_id).filter(
            ExperimentAssignment.owner_kind == OWNER_CANARY):
        if owner_id in canaries and session_id:
            by_canary.setdefault(owner_id, []).append(str(session_id))
    for canary_id, sessions in by_canary.items():
        canary = canaries[canary_id]
        chats: set[str] = set()
        for start in range(0, len(sessions), _CHUNK):
            chats |= {sid for (sid,) in db.query(ChatSession.session_id).filter(
                ChatSession.session_id.in_(sessions[start:start + _CHUNK]))}
        added["canary"] += record(
            db, workspace_id=canary.workspace_id, agent_id=canary.champion_agent_id,
            job_id=f"canary:{canary_id}", owner_kind=OWNER_CANARY, owner_id=canary_id,
            created_by=canary.created_by, created_by_name=canary.created_by_name,
            session_ids=[sid for sid in sessions if sid not in chats])
    db.commit()
    if any(added.values()):
        logger.info("replay sessions: recorded the initiator of %d evaluation and %d canary "
                    "session(s) that had none", added["eval_run"], added["canary"])
    return added

