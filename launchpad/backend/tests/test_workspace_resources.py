"""Where per-workspace state is written and cached.

The resource map is owned by the workspace row and every module-level cache is keyed
by workspace. A mistake in either is invisible in a single-workspace world
and wrong the moment a second environment exists, so they get their own tests.
"""



import pytest

import app.routers.overview as overview_mod
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Workspace
from app.services import bootstrap
from app.services import observability as obs
from app.services import workspace as ws

from .conftest import ws_ctx

OTHER = "acct-euc1"


@pytest.fixture
def other_workspace() -> str:
    db = SessionLocal()
    try:
        db.add(
            Workspace(
                id=OTHER,
                name="Frankfurt",
                account_id="444455556666",
                region="eu-central-1",
                bootstrap_status="ready",
                resources={"gateway_id": "gw-euc1"},
            )
        )
        db.commit()
    finally:
        db.close()
    return OTHER


def _row_resources(workspace_id: str) -> dict:
    db = SessionLocal()
    try:
        return dict(db.get(Workspace, workspace_id).resources or {})
    finally:
        db.close()


class TestMergeWorkspaceResources:
    """The default workspace's resources are re-converged from launchpad.yaml on
    every startup (core/db.init_db), so a row-only merge would silently evaporate at
    the next restart and take a deployment's worker keys with it.
    The merge itself owns the yaml mirror."""

    def test_default_merge_lands_in_the_yaml_too(self, monkeypatch):
        import yaml as yaml_mod


        monkeypatch.setattr(ws.get_settings, "cache_clear", lambda: None)
        context = ws_ctx({}, id=DEFAULT_WORKSPACE_ID)
        ws.merge_workspace_resources(context, {"eval_worker_runtime_arn": "arn:rt"})

        assert _row_resources(DEFAULT_WORKSPACE_ID)["eval_worker_runtime_arn"] == "arn:rt"
        # conftest repoints bootstrap.CONFIG_FILE at a per-test temp file
        persisted = yaml_mod.safe_load(bootstrap.CONFIG_FILE.read_text())
        assert persisted["resources"]["eval_worker_runtime_arn"] == "arn:rt"

    def test_non_default_merge_stays_off_the_yaml(self, other_workspace):

        db = SessionLocal()
        try:
            context = ws.workspace_context(db.get(Workspace, other_workspace))
        finally:
            db.close()
        ws.merge_workspace_resources(context, {"eval_worker_runtime_arn": "arn:rt"})

        assert _row_resources(other_workspace)["eval_worker_runtime_arn"] == "arn:rt"
        assert not bootstrap.CONFIG_FILE.exists()


class TestCachesAreKeyedByWorkspace:
    def test_a_dashboard_cached_for_one_workspace_is_not_served_to_another(self):
        """The dashboard's input — the trace list, the session list, the tool calls — is
        cached per workspace: the same range elsewhere is another read."""
        obs.reset_cache()
        hub = ws_ctx(id=DEFAULT_WORKSPACE_ID)
        other = ws_ctx(id=OTHER, region="eu-central-1")
        logs = _CountingLogs()
        db = SessionLocal()
        try:
            obs.dashboard_rows("24h", db, hub, logs=logs)
            again = obs.dashboard_rows("24h", db, hub, logs=logs)
            elsewhere = obs.dashboard_rows("24h", db, other, logs=logs)
        finally:
            db.close()

        for part in ("traces", "sessions", "tools"):
            assert again[part]["cache"]["hit"] is True  # same workspace → cached
            assert elsewhere[part]["cache"]["hit"] is False  # other workspace → its own
        # one read is four Insights queries in one batch; two reads ran, not three
        assert logs.queries == 8
        obs.reset_cache()

    def test_the_overview_tiles_cache_per_workspace(self, monkeypatch):
        overview_mod._cache.clear()
        seen: list[str] = []

        class _Registry:
            def list_records(self, context, descriptor_type=None, status=None):
                seen.append(context.id)
                return [{"recordId": "r1", "descriptorType": "A2A", "status": "APPROVED"}]

        from app.services import registry_backend

        registry_backend.set_backend(_Registry())
        hub = ws_ctx(id=DEFAULT_WORKSPACE_ID)

        overview_mod._registry_assets(hub)
        overview_mod._registry_assets(hub)
        overview_mod._registry_assets(ws_ctx(id=OTHER))

        assert seen == [DEFAULT_WORKSPACE_ID, OTHER]
        overview_mod._cache.clear()

class _CountingLogs:
    """Logs Insights stub that reports how many query rounds it served."""

    def __init__(self) -> None:
        self.queries = 0

    def start_query(self, **_kwargs):
        self.queries += 1
        return {"queryId": f"q{self.queries}"}

    def get_query_results(self, queryId):  # noqa: N803 — botocore casing
        return {"status": "Complete", "results": []}
