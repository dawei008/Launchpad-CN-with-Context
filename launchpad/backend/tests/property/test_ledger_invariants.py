"""The control-plane section of the shared ledger scan (``ledger_invariants.scan_control_plane``,
folded into ``scan_ledger``): clean on a fresh ledger, and each orphan class it names is
reported."""

from __future__ import annotations

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation.plan.models import EvalAssetPlan, EvalPlanSource
from app.optimization.models import ExperimentAssignment, RuntimeCanary
from tests.property.ledger_invariants import scan_control_plane, scan_ledger


def test_fresh_ledger_is_clean(client):
    assert scan_ledger(SessionLocal) == []


def test_orphans_are_reported(client):
    db = SessionLocal()
    try:
        db.add(EvalAssetPlan(workspace_id=DEFAULT_WORKSPACE_ID, source_id="gone",
                             source_content_hash="0" * 64, revision=1, origin="platform",
                             content={}, content_hash="0" * 64, status="draft",
                             created_by="river"))
        db.add(EvalPlanSource(id="hollow", workspace_id=DEFAULT_WORKSPACE_ID,
                              agent_id="no-agent", status="ready"))
        db.add(RuntimeCanary(workspace_id=DEFAULT_WORKSPACE_ID, name="c",
                             champion_agent_id="no-agent", challenger_agent_id="no-agent",
                             champion_agent_name="a", challenger_agent_name="a",
                             status="cleaned", running_action="teardown", artifacts={}))
        db.add(ExperimentAssignment(workspace_id=DEFAULT_WORKSPACE_ID, owner_kind="canary",
                                    owner_id="no-canary", session_id="s" * 33, arm="C"))
        db.commit()
        found = scan_control_plane(db)
    finally:
        db.close()
    assert any("orphan evaluation plan rows of source gone" == f for f in found)
    assert any("ready evaluation-plan source hollow has no hashed content" == f for f in found)
    assert any("names missing agent no-agent" in f for f in found)
    assert any("unknown running_action 'teardown'" in f for f in found)
    assert any("missing owner no-canary" in f for f in found)
