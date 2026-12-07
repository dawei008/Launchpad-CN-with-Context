"""Deployed capability is bound to package-time evidence across job resumes."""

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer.pipeline import StageContext, create_deployment
from app.deployer.version_build import VersionPackage, record_facts, stamp_live
from app.models.ledger import Agent, Job
from app.services.attachments import attachment_capability
from tests.conftest import ws_ctx


def _contract(code: str) -> str | None:
    return VersionPackage(code=code, requirements=[], source="test").facts["attachment_contract"]


def test_only_top_level_explicit_contract_is_recognized():
    assert _contract("LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") == "v1"
    assert _contract("# LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") is None
    assert _contract("def f():\n    LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") is None
    assert _contract("LAUNCHPAD_ATTACHMENT_CONTRACT = 'v2'") is None
    assert _contract("broken (") is None


def test_package_marker_survives_resume_but_does_not_enable_before_deploy():
    with SessionLocal() as db:
        agent = Agent(
            workspace_id=DEFAULT_WORKSPACE_ID, name="contract", method="zip_runtime",
            version="1", status="active", spec={},
        )
        db.add(agent)
        db.commit()
        deployment, job = create_deployment(db, agent)
        ctx = StageContext(
            agent.id, deployment.id, job.id, workspace=ws_ctx(),
        )
        agent_id, job_id = agent.id, job.id

    def packaged(code: str) -> None:
        record_facts(ctx, VersionPackage(code=code, requirements=[], source="test"))

    def live(version: str) -> Agent:
        """The deploy stage of a RESUMED job (nothing in memory): what the Job row kept."""
        with SessionLocal() as db:
            agent = db.get(Agent, agent_id)
            agent.version = version
            stamp_live(db, agent, db.get(Job, job_id).payload, None, job_id=job_id)
            db.refresh(agent)
            return agent

    packaged("LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'")
    with SessionLocal() as db:
        assert db.get(Agent, agent_id).attachment_version is None
        payload = db.get(Job, job_id).payload
        assert payload["attachment_contract"] == "v1" and payload["principal_carrier"] is False
    assert live("2").attachment_version == "2"
    # A later package with a custom text-only entrypoint revokes native support.
    packaged("def invoke(payload): return payload['prompt']")
    assert live("3").attachment_version is None


def test_harness_rows_are_not_forced_text_only_with_the_harness_reason_code():
    """A self-built harness row is Runtime-backed like zip_runtime: it is not forced
    text-only with ``reason_code == "harness"``."""
    with SessionLocal() as db:
        agent = Agent(
            workspace_id=DEFAULT_WORKSPACE_ID, name="harness-attach", method="harness",
            version="1", status="active", attachment_version="1",
            arn="arn:aws:bedrock-agentcore:us-west-2:1:runtime/harness-attach",
            spec={"model_id": "modelgw.kimi-k3"},
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)
        capability = attachment_capability(agent)
    assert capability["reason_code"] != "harness"
