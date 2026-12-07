"""Per-example world resets for the state machines.

Hypothesis runs every example of a ``RuleBasedStateMachine`` inside ONE pytest test, so
the autouse ``clean_tables`` wipe never runs between examples. Each machine starts from a
clean slice of the ledger (the rows it creates — never users, workspaces or the installed
presets), so a previous example's queued job or stuck canary flag cannot leak into the
next one's expectations.
"""

from __future__ import annotations

from sqlalchemy import delete

from app.core.db import SessionLocal
from app.evaluation.models import EvalDataset, OnlineEvalConfig
from app.evaluation.plan.models import EvalAssetOperation, EvalAssetPlan, EvalPlanSource
from app.models.ledger import Agent, Deployment, Job, SpecSnapshot
from app.optimization.models import ExperimentAssignment, RuntimeCanary


def reset_canary_world(*, keep_datasets: bool = True) -> None:
    db = SessionLocal()
    try:
        for model in (EvalAssetOperation, EvalAssetPlan, EvalPlanSource,
                      ExperimentAssignment, OnlineEvalConfig, RuntimeCanary, Job, Deployment,
                      SpecSnapshot):
            db.execute(delete(model))
        if not keep_datasets:
            db.execute(delete(EvalDataset))
        db.execute(delete(Agent).where(Agent.system_key.is_(None)))
        db.commit()
    finally:
        db.close()


