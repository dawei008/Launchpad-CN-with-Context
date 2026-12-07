"""Who reads an evaluation: the person who started it, the owner of the evaluated agent,
an administrator — nobody else, in both visibility modes.

"An evaluation" is a run and everything read through it (its scores, per-session results,
insights, comparison, recommendations), a runtime canary (its verdict and traffic), an
online configuration (its results and reports) and every number counted over them (the
queue, the scorecards, the workbench's figures). None of them follows workspace visibility,
and a run is not opened by its id by any other member.

The rule is asked here and nowhere else:

* the starter is `created_by` — a row without one (the built-in administrator starts
  rows without one) is an administrator's;
* the owner is the creator of the agent the row is on (`Agent.created_by`, a deleted agent
  included: its evaluations stay its creator's to read);
* an administrator, the open console (sign-in off) and an internal caller (`Viewer.ALL`:
  workers, schedulers, purge) are not asked.

A row the caller may not read answers its kind's not-found, exactly as an id that does not
exist, and no list, count or summary carries it. Workspace visibility (`shared` /
`isolated`) decides nothing here: this rule is narrower than either mode for everybody but
the agent's owner, who reads the evaluations of their own agent in both.

What a reader is shown of the TEXT a judge wrote, and of a replay's transcript, keeps its
own narrower rule (`evaluation/privacy.py`, `services/session_visibility.py`): the person
whose conversation or replay it is, and an administrator. The agent's owner opens a run
somebody else started on their agent and reads its scores, labels and counts — not what
the replay returned to the person it ran as.

Contract: `docs/cn/interfaces/users-and-ownership.md` §7.6. Tests:
`tests/test_evaluation_is_per_person.py`.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import and_, false, or_, select, true
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.ledger import Agent
from app.services import agent_access
from app.services.visibility import Viewer

# what a summary over evaluations covers, said in its payload (`scope_of`)
SCOPE_OWN = "own"                  # the evaluations the caller may read
SCOPE_ENVIRONMENT = "environment"  # every evaluation of this environment


def scope_of(viewer: Viewer) -> str:
    """Which evaluations a count or a mean computed for ``viewer`` covers."""
    return SCOPE_OWN if viewer.member else SCOPE_ENVIRONMENT


def cache_key(viewer: Viewer) -> str:
    """A key that is the same for two callers exactly when they read the same
    evaluations: one per member, one for everybody who reads the environment's."""
    return f"u:{viewer.user_id or ''}" if viewer.member else "all"


def _own_agents(viewer: Viewer, workspace_id: str | None) -> Any:
    return select(Agent.id).where(
        Agent.workspace_id == workspace_id,
        Agent.created_by.is_not(None), Agent.created_by == viewer.user_id)


def clause(viewer: Viewer, workspace_id: str | None, created_by: Any, *agent_ids: Any) -> Any:
    """``reads`` as a SQL predicate over a row's ``created_by`` column and the column(s)
    naming the agent it is on. TRUE or FALSE for every row, never NULL."""
    if not viewer.member:
        return true()
    if not viewer.user_id:
        return false()
    own = _own_agents(viewer, workspace_id)
    return or_(
        and_(created_by.is_not(None), created_by == viewer.user_id),
        *(and_(column.is_not(None), column.in_(own)) for column in agent_ids),
    )


def reads(viewer: Viewer, db: Session, workspace_id: str | None,
          created_by: str | None, *agent_ids: str | None) -> bool:
    """May ``viewer`` read an evaluation started by ``created_by`` on ``agent_ids``?"""
    if not viewer.member:
        return True
    if not viewer.user_id:
        return False
    if created_by is not None and created_by == viewer.user_id:
        return True
    named = [agent_id for agent_id in agent_ids if agent_id]
    if not named:
        return False
    return db.scalar(_own_agents(viewer, workspace_id).where(Agent.id.in_(named)).limit(1)
                     ) is not None


def reads_agent(viewer: Viewer, agent: Any) -> bool:
    """Whether what was evaluated ON ``agent`` is ``viewer``'s to read as a whole: its
    creator and an administrator. An agent is visible to more people than its evaluations
    are, so what the agent's own pages say about them — that a version came from a
    canary and how the canary ended, the canary's endpoints — asks this."""
    if not viewer.member:
        return True
    # one definition of "the agent's owner" for the two personal rules: this one and the
    # one for an agent's calls the ledger gives nobody (`services/observability_access.py`)
    return agent_access.is_creator(viewer, agent)


def require(viewer: Viewer, db: Session, workspace_id: str | None, created_by: str | None,
            *agent_ids: str | None, error: AppError) -> None:
    """Raise ``error`` — the kind's not-found — for a row ``viewer`` may not read."""
    if not reads(viewer, db, workspace_id, created_by, *agent_ids):
        raise error
