"""Who may read and work on a generated evaluation plan (``eval_plan_sources`` and the
plan revisions / operations under it).

One rule, the platform's creator rule in its PERSONAL form — the one chat sessions and
API keys already follow (``services/session_visibility``, users-and-ownership §4):

* the **person who started the generation** (``created_by`` == their ``users.id``) reads
  it, edits its plan and creates / retries / cleans up its assets;
* an **administrator** does the same on every row of the workspace;
* a row with **no creator** (the built-in administrator's, the auth-disabled operator's)
  is an administrator's;
* everybody else gets the row's ordinary not-found — in ``shared`` and ``isolated``
  workspaces alike.

Why personal and not the workspace's ``resource_visibility``: a generation may be seeded
with the caller's own conversations, whose content only that person and administrators
may read; the draft scenarios quote from them. What the person later CREATES from the
plan (the dataset, the evaluators) is an ordinary workspace resource under the ordinary
visibility rule — the wizard says so before the click.

The route's condition is ``core/route_policy``'s (``eval.run`` for every write, the
evaluation centre's read rule for the reads); this module is the row's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import false
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.evaluation.plan.models import EvalPlanSource

if TYPE_CHECKING:
    from app.routers.auth import Identity

NOT_FOUND_CODE = "eval_plan.source_not_found"


def may_use(row: EvalPlanSource | None, identity: Identity | None) -> bool:
    """Whether ``identity`` may read and work on ``row``."""
    if row is None or identity is None:
        return False
    if identity.is_admin:
        return True
    return identity.user_id is not None and row.created_by == identity.user_id


def user_clause(identity: Identity) -> Any:
    """``may_use`` as a SQL predicate on ``eval_plan_sources``; ``None`` (no filter) for an
    administrator."""
    if identity.is_admin:
        return None
    if identity.user_id is None:
        return false()
    return EvalPlanSource.created_by == identity.user_id


def require_source(
    db: Session, workspace_id: str | None, identity: Identity, source_id: str
) -> EvalPlanSource:
    """THE lookup of every by-id route: the caller's row of this workspace, or 404."""
    row = db.get(EvalPlanSource, source_id)
    if row is None or row.workspace_id != workspace_id or not may_use(row, identity):
        raise NotFoundError(NOT_FOUND_CODE, "evaluation plan not found")
    return row
