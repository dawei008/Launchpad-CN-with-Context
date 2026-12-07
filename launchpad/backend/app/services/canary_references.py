"""Referrers of an Agent row that refuse its removal.

A Runtime canary whose status is not terminal (`CANARY_BLOCKING_STATUSES`) still routes
traffic to — or holds versions of — its champion and challenger; an evaluation run that is
ACTIVE (`evaluation.service.ACTIVE_STATUSES`, the same definition that blocks dataset deletes)
is about to replay against the agent's Runtime. Every path that removes an Agent row asks
here first and refuses with 409 ``agent.in_use {canaries, runs}`` while one exists: the
ordinary delete (``routers/agents.teardown_agent_row``) and the system-preset uninstall
(``system_agents.service.uninstall_preset``). A re-publish asks for the canaries only (a
queued run is designed to pick up the version live at dispatch, §22).
"""
from __future__ import annotations

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.evaluation import eval_access
from app.evaluation.models import EvalRun
from app.evaluation.service import ACTIVE_STATUSES
from app.models.ledger import Agent
from app.optimization import canary_service
from app.optimization.models import CANARY_BLOCKING_STATUSES, RuntimeCanary
from app.services.visibility import Viewer


def blocking_canaries(db: Session, agent_id: str) -> list[RuntimeCanary]:
    """Non-terminal canaries naming ``agent_id`` as champion or challenger, oldest first.
    Matched on the agent id alone (ids are global): a canary naming this agent routes to it
    whatever its own ``workspace_id`` column says (a row whose column is NULL included)."""
    return (
        db.query(RuntimeCanary)
        .filter(
            RuntimeCanary.status.in_(CANARY_BLOCKING_STATUSES),
            or_(RuntimeCanary.champion_agent_id == agent_id,
                RuntimeCanary.challenger_agent_id == agent_id),
        )
        .order_by(RuntimeCanary.created_at.asc())
        .all()
    )


def blocking_runs(db: Session, agent_id: str) -> list[EvalRun]:
    """ACTIVE evaluation runs (queued / invoking / waiting / evaluating) naming ``agent_id``,
    oldest first — the runs that would dispatch against a torn-down Runtime."""
    return (
        db.query(EvalRun)
        .filter(EvalRun.agent_id == agent_id, EvalRun.status.in_(ACTIVE_STATUSES))
        .order_by(EvalRun.created_at.asc())
        .all()
    )


REFERRER_KINDS = ("canaries", "runs")


def refuse_agent_in_use(
    db: Session, agent: Agent, *, action: str = "removing the agent",
    kinds: tuple[str, ...] = REFERRER_KINDS, viewer: Viewer = Viewer.ALL,
) -> None:
    """409 ``agent.in_use {canaries: [{id, name, status, stage}], runs: [{id, name, status}]}``
    while a running canary — or an ACTIVE evaluation run — names the agent:
    members and administrators alike, no force; `completed` / `rolled_back` / `cleaned`
    canaries and terminal runs never block. The operator settles the canary (`cleanup`,
    `rollback` or `complete`) or stops / waits for the run first. ``kinds`` selects the
    referrers consulted: the delete asks for both, a re-publish for the canaries only.
    A canary or a run ``viewer`` may not read (``evaluation/eval_access.py`` — the agent's
    creator and an administrator read them all; a discovered runtime has no creator and is
    detached by any `agents.delete` holder) still refuses and still counts, and is not
    named: ``{id: null, name: null, status, hidden: true}``."""
    canaries = blocking_canaries(db, agent.id) if "canaries" in kinds else []
    runs = blocking_runs(db, agent.id) if "runs" in kinds else []
    if not canaries and not runs:
        return
    parts = []
    if canaries:
        parts.append(f"{len(canaries)} Runtime canary(ies) on this agent are still running — "
                     "settle them (cleanup, rollback or complete)")
    if runs:
        parts.append(f"{len(runs)} evaluation run(s) on this agent are still active — stop "
                     "them or wait for them to finish")
    raise AppError(
        "agent.in_use",
        "; ".join(parts) + f" before {action}",
        {"canaries": [
            {"id": c.id, "name": c.name, "status": c.status, "stage": c.stage}
            if eval_access.reads(viewer, db, agent.workspace_id, c.created_by,
                                 c.champion_agent_id, c.challenger_agent_id)
            else {"id": None, "name": None, "status": c.status, "stage": None, "hidden": True}
            for c in canaries
        ], "runs": [
            {"id": r.id, "name": r.name, "status": r.status}
            if eval_access.reads(viewer, db, agent.workspace_id, r.created_by, r.agent_id)
            else {"id": None, "name": None, "status": r.status, "hidden": True}
            for r in runs
        ]},
        status_code=409,
    )


def refuse_republish(db: Session, agent: Agent) -> None:
    """The canary guard of a re-publish of ``agent``, where the route answers it: 409
    ``agent.in_use`` while a running canary names the agent (its later
    ``complete`` would put a candidate built on the old spec into production). A canary
    whose rollback began is the exception: its candidate is rejected, ``complete`` is
    refused, and a rollback that cannot finish would otherwise hold the agent for good. That
    canary stays ``running`` and goes on sending every session to its stable endpoint; the
    re-publish moves DEFAULT only (evaluation-engine.md §30.11). Reads only — the write that
    makes it hold is :func:`hold_for_republish`."""
    for canary in blocking_canaries(db, agent.id):
        if not canary_service.rollback_began(canary) or canary.running_action:
            refuse_agent_in_use(db, agent, action="re-publishing the agent",
                                kinds=("canaries",))


def hold_for_republish(db: Session, agent: Agent) -> list[str]:
    """:func:`refuse_republish` again, in the re-publish's own transaction and right before
    its first write; returns the ids of the canaries it passed.

    The canary's own publishes and this one exclude each other. A canary action refuses
    while the agent has a deploy job, but between the route's check and the job there is
    none to read. So this check is a conditional UPDATE on the caller's session — it matches
    the canary only while no action has it, and changes nothing: an action that has the
    canary is 409 ``agent.in_use``, and from this statement to the commit that creates the
    job the re-publish is the ledger's one writer, so an action that arrives then waits for
    that commit and finds the job. It comes after the re-publish's other checks: one of them
    calls AWS, and nobody else can write the ledger while this request is its writer. A split
    that reads ``STOPPED`` never runs again, so that read needs no such care."""
    passed: list[str] = []
    for canary in blocking_canaries(db, agent.id):
        free = canary_service.rollback_began(canary) and db.execute(
            update(RuntimeCanary)
            .where(RuntimeCanary.id == canary.id, RuntimeCanary.running_action.is_(None))
            .values(updated_at=RuntimeCanary.updated_at)
            .execution_options(synchronize_session=False)
        ).rowcount
        if not free:
            refuse_agent_in_use(db, agent, action="re-publishing the agent",
                                kinds=("canaries",))
        passed.append(canary.id)
    return passed
