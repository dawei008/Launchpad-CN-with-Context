"""A skill bundle attached without a record goes when no agent holds it any more.

The create wizard's "upload a zip" puts a bundle under
`agent-skills/<id>/<name>/` of the artifacts bucket, and no page of the console can remove
it. So:

* deleting an agent removes the attached bundles its specs named — the current spec and
  every spec it ever published (the version ledger) — that no other live agent holds;
* a re-publish that takes a bundle off the agent removes it once that publish has
  SUCCEEDED (the version still serving reads it until then), unless another live agent
  holds it or a runtime canary still serves the agent's older version.

What makes a bundle a delete target is positive: an `agent-skills/<8 hex>/<name>/` path of
this workspace's artifacts bucket that THIS agent's own spec named. Nothing is ever deleted
because it merely looks unreferenced — a bundle uploaded for an agent that is not created
yet has no holder either. A Registry skill record's bundle (`skills/<name>/`) is never
touched here: it goes with its record (`registry_console.delete_skill_objects`).
"""

import io
import zipfile
from typing import Any

import pytest

import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import pipeline, teardown
from app.models.ledger import Agent, Deployment, Job
from app.optimization.models import RuntimeCanary
from app.services import aws_clients, registry_console
from tests import test_visibility as tv
from tests.skill_records import BUCKET, skill_record

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

SPEC = {"name": "bundle-probe", "method": "harness", "system_prompt": "p"}
STEP = "skill_bundles"


class Bucket:
    """The artifacts bucket: what the wizard's upload writes and the sweep lists / deletes."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.refuse: set[str] = set()  # keys S3 answers AccessDenied for inside a 200

    def upload_file(self, src, bucket, key):
        assert bucket == BUCKET
        self.keys.add(key)

    def put_object(self, Bucket, Key, Body):  # noqa: N803 — boto3 argument names
        self.keys.add(Key)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        bucket = self

        class Pages:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                keys = sorted(k for k in bucket.keys if k.startswith(Prefix))
                # two pages, so a listing that stops at the first is caught
                yield {"Contents": [{"Key": k} for k in keys[:1]]}
                yield {"Contents": [{"Key": k} for k in keys[1:]]}

        return Pages()

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803
        wanted = [o["Key"] for o in Delete["Objects"]]
        refused = [k for k in wanted if k in self.refuse]
        self.keys -= set(wanted) - set(refused)
        return {"Deleted": [{"Key": k} for k in wanted if k not in refused],
                "Errors": [{"Key": k, "Code": "AccessDenied", "Message": "no"}
                           for k in refused]}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.keys.discard(Key)

    def under(self, path: str) -> list[str]:
        key = path.split("/", 3)[3]
        return sorted(k for k in self.keys if k.startswith(key))


@pytest.fixture
def s3(monkeypatch) -> Bucket:
    bucket = Bucket()
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: bucket)
    monkeypatch.setattr(registry_console, "_list_live_mcp_gateways", lambda workspace: [])
    return bucket


@pytest.fixture
def world(monkeypatch, s3):
    """No AWS: deploys do not start, the Runtime delete is recorded, and every residue step
    but the one under test is stood in for — it has its own tests
    (`tests/test_agent_teardown.py`)."""
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    monkeypatch.setattr(agents_router.zip_method, "delete_agent_resources",
                        lambda agent, workspace: None)
    for name in ("_step_execution_role", "_step_artifacts", "_step_memory_snapshots",
                 "_step_memory_records", "_step_registry_record", "_step_build_dir",
                 "_step_log_groups"):
        monkeypatch.setattr(
            teardown, name,
            lambda *a, _name=name, **k: teardown.TeardownStep(_name, teardown.SKIPPED, "stub"))
    from app.services import policy_gateway_publish

    monkeypatch.setattr(policy_gateway_publish, "publish_after_deploy", lambda db, ws: None)
    return s3


def _zip(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("SKILL.md", f"---\nname: {name}\ndescription: probe\n---\n# {name}\n")
        archive.writestr("scripts/helper.py", "print(1)\n")
    return buf.getvalue()


def _upload(member, name: str = "pdf-filler") -> str:
    """The wizard's "upload a zip": the path it hands back for `skills[]`."""
    inspected = member.post("/api/registry/skills/inspect", files={
        "file": (f"{name}.zip", _zip(name), "application/zip")})
    assert inspected.status_code == 200, inspected.text
    attached = member.post("/api/agent-skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    assert attached.status_code == 200, attached.text
    (row,) = attached.json()["skills"]
    assert row["ok"], row
    return row["path"]


def _finish(agent_id: str, *, error: str | None = None, version: str | None = None) -> str:
    """The agent's newest deploy job ends through the pipeline's real finalizer."""
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        if error is None:
            agent.resource_id = agent.resource_id or "bundle_probe-0123456789"
            agent.arn = agent.arn or ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:"
                                      "111122223333:runtime/bundle_probe-0123456789")
            agent.version = version or str(int(agent.version or "0") + 1)
            db.commit()
        dep = (db.query(Deployment).filter(Deployment.agent_id == agent_id)
               .order_by(Deployment.started_at.desc()).first())
        pipeline._finish(db, dep.job_id, dep.id, agent_id, error)
        return dep.job_id
    finally:
        db.close()


def _create(member, skills: list[str], **over) -> str:
    res = member.post("/api/agents", json={**SPEC, **over, "skills": skills})
    assert res.status_code == 202, res.text
    agent_id = res.json()["agent"]["id"]
    _finish(agent_id)
    return agent_id


def _redeploy(member, agent_id: str, skills: list[str], **over) -> None:
    res = member.post(f"/api/agents/{agent_id}/redeploy",
                      json={**SPEC, **over, "skills": skills})
    assert res.status_code == 202, res.text


def _step(body: dict[str, Any]) -> dict[str, Any]:
    (step,) = [s for s in body["steps"] if s["step"] == STEP]
    return step


def _job_log(job_id: str) -> str:
    db = SessionLocal()
    try:
        return str(db.get(Job, job_id).log)
    finally:
        db.close()


# ── deleting the agent ───────────────────────────────────────────────────────────────


def test_deleting_the_agent_removes_the_bundle_uploaded_for_it(admin, ada, world):
    _ada_id, member = ada
    path = _upload(member)
    assert len(world.under(path)) == 2
    world.keys.add("agent-skills/0a1b2c3d/pdf-filler/SKILL.md")   # somebody else's upload
    world.keys.add("agents/bundle-probe/deployment_package.zip")  # not this step's
    agent_id = _create(member, [path])

    res = member.delete(f"/api/agents/{agent_id}")

    assert res.status_code == 200, res.text
    body = res.json()
    assert world.under(path) == []
    assert world.keys == {"agent-skills/0a1b2c3d/pdf-filler/SKILL.md",
                          "agents/bundle-probe/deployment_package.zip"}
    step = _step(body)
    assert step["status"] == "deleted" and STEP in body["removed"], body
    assert "1 bundle" in step["detail"] and "2 object" in step["detail"]


def test_a_bundle_another_agent_still_holds_stays(admin, ada, bob, world):
    """Shared visibility: bob wrote the path of ada's bundle into his own agent."""
    _ada_id, ada_client = ada
    _bob_id, bob_client = bob
    path = _upload(ada_client)
    ada_agent = _create(ada_client, [path])
    bob_agent = _create(bob_client, [path], name="bob-agent")

    body = ada_client.delete(f"/api/agents/{ada_agent}").json()

    assert len(world.under(path)) == 2
    step = _step(body)
    assert step["status"] == "skipped" and "held by 1 other agent" in step["detail"], step
    assert "bob-agent" not in step["detail"]  # whose agent it is is not ada's to learn here
    # the last holder's delete takes it
    body = bob_client.delete(f"/api/agents/{bob_agent}").json()
    assert world.under(path) == [] and _step(body)["status"] == "deleted"


def test_a_registry_skill_bundle_is_never_this_steps(admin, ada, world):
    _ada_id, member = ada
    _record_id, record_path = skill_record("meeting-summarizer")
    world.keys.add("skills/meeting-summarizer/SKILL.md")
    agent_id = _create(member, [record_path])

    body = member.delete(f"/api/agents/{agent_id}").json()

    assert world.keys == {"skills/meeting-summarizer/SKILL.md"}
    assert _step(body)["status"] == "skipped"


def test_an_agent_without_attached_bundles_reports_the_step_skipped(admin, ada, world):
    _ada_id, member = ada
    agent_id = _create(member, [])
    body = member.delete(f"/api/agents/{agent_id}").json()
    step = _step(body)
    assert step["status"] == "skipped" and STEP in body["skipped"]


def test_a_bundle_uploaded_for_an_agent_not_created_yet_is_not_swept(admin, ada, world):
    """Nobody holds it — and nothing deletes it: only a path the deleted agent's own spec
    named is a target."""
    _ada_id, member = ada
    waiting = _upload(member, "draft-skill")
    mine = _upload(member)
    agent_id = _create(member, [mine])

    member.delete(f"/api/agents/{agent_id}")

    assert world.under(mine) == [] and len(world.under(waiting)) == 2


def test_a_refused_object_is_a_failed_step_and_the_delete_still_answers(admin, ada, world):
    _ada_id, member = ada
    path = _upload(member)
    agent_id = _create(member, [path])
    kept = world.under(path)[0]
    world.refuse.add(kept)

    res = member.delete(f"/api/agents/{agent_id}")

    assert res.status_code == 200, res.text
    body = res.json()
    step = _step(body)
    assert step["status"] == "failed" and STEP in body["failed"], body
    assert "AccessDenied" in body["failed_detail"][STEP]
    assert kept not in body["failed_detail"][STEP]  # counts and codes, never a key
    assert world.under(path) == [kept]


def test_the_delete_also_takes_a_bundle_an_earlier_version_of_the_agent_named(
        admin, ada, world, monkeypatch):
    """A bundle the agent dropped in a re-publish that never finished (so the re-publish's
    own sweep never ran) is found at the delete, through the version ledger."""
    _ada_id, member = ada
    path = _upload(member)
    agent_id = _create(member, [path])
    _redeploy(member, agent_id, [], system_prompt="p2")
    _finish(agent_id, error="deploy failed")
    assert len(world.under(path)) == 2  # the version still serving reads it

    body = member.delete(f"/api/agents/{agent_id}").json()

    assert world.under(path) == [] and _step(body)["status"] == "deleted"


# ── taking a bundle off the agent ────────────────────────────────────────────────────


def test_a_republish_without_the_bundle_removes_it_once_the_publish_succeeded(
        admin, ada, world):
    _ada_id, member = ada
    path, keep = _upload(member), _upload(member, "kept-skill")
    agent_id = _create(member, [path, keep])

    _redeploy(member, agent_id, [keep], system_prompt="p2")
    # accepted, not deployed yet: the serving version still reads the bundle
    assert len(world.under(path)) == 2

    job_id = _finish(agent_id)

    assert world.under(path) == [] and len(world.under(keep)) == 2
    log = _job_log(job_id)
    assert "skill bundles taken off the agent: removed 1 bundle(s), 2 object(s)" in log
    assert "pdf-filler" in log and "kept-skill" not in log


def test_a_republish_that_failed_removes_nothing(admin, ada, world):
    _ada_id, member = ada
    path = _upload(member)
    agent_id = _create(member, [path])
    _redeploy(member, agent_id, [], system_prompt="p2")

    _finish(agent_id, error="deploy failed")

    assert len(world.under(path)) == 2


def test_a_republish_keeps_a_bundle_another_agent_holds(admin, ada, bob, world):
    _ada_id, ada_client = ada
    _bob_id, bob_client = bob
    path = _upload(ada_client)
    agent_id = _create(ada_client, [path])
    _create(bob_client, [path], name="bob-agent")

    _redeploy(ada_client, agent_id, [], system_prompt="p2")
    job_id = _finish(agent_id)

    assert len(world.under(path)) == 2
    assert "held by 1 other agent" in _job_log(job_id) and "bob-agent" not in _job_log(job_id)


def test_a_republish_keeps_the_bundle_while_a_canary_serves_the_older_version(
        admin, ada, world, monkeypatch):
    """Beside a canary whose rollback began, the re-publish moves DEFAULT only: sessions
    still go to the canary's stable endpoint — the older version, which reads the bundle."""
    _ada_id, member = ada
    path = _upload(member)
    agent_id = _create(member, [path])
    _redeploy(member, agent_id, [], system_prompt="p2")
    db = SessionLocal()
    try:
        db.add(RuntimeCanary(
            workspace_id=DEFAULT_WORKSPACE_ID, name="CANARY-bundle-probe", status="running",
            stage="rollback", champion_agent_id=agent_id, champion_agent_name="bundle-probe",
            challenger_agent_id=agent_id, challenger_agent_name="bundle-probe",
            artifacts={"agent_meta": {"id": agent_id}, "edited_spec": {}, "rounds": []}))
        db.commit()
    finally:
        db.close()

    job_id = _finish(agent_id)

    assert len(world.under(path)) == 2
    assert "canary" in _job_log(job_id)
    # the agent's delete (after the canary is settled) is what removes it then
    db = SessionLocal()
    try:
        db.query(RuntimeCanary).update({"status": "cleaned"})
        db.commit()
    finally:
        db.close()
    member.delete(f"/api/agents/{agent_id}")
    assert world.under(path) == []


def test_a_bundle_the_republish_put_back_is_not_removed(admin, ada, world):
    """Dropped in one accepted re-publish that failed, attached again in the next: the
    first job's list is old news — the agent's spec at the time of the sweep decides."""
    _ada_id, member = ada
    path = _upload(member)
    agent_id = _create(member, [path])
    _redeploy(member, agent_id, [], system_prompt="p2")
    first = _finish(agent_id, error="deploy failed")
    _redeploy(member, agent_id, [path], system_prompt="p3")
    _finish(agent_id)
    assert len(world.under(path)) == 2
    # and a late finalizer of the first job, run again, still removes nothing
    from app.services import attached_skills

    db = SessionLocal()
    try:
        attached_skills.sweep_after_publish(db, db.get(Job, first), db.get(Agent, agent_id))
    finally:
        db.close()
    assert len(world.under(path)) == 2


# ── the predicate ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [
    f"s3://{BUCKET}/skills/meeting-summarizer/",          # a record's bundle
    "s3://another-bucket/agent-skills/0a1b2c3d/pdf-filler/",
    f"s3://{BUCKET}/agent-skills/",
    f"s3://{BUCKET}/",
    f"s3://{BUCKET}/agents/bundle-probe/",
    "agent-skills/0a1b2c3d/pdf-filler/",
    "*",
    "",
])
def test_only_an_attached_bundle_of_this_bucket_is_ever_a_target(s3, path):
    """A stored spec is read as it is (an older build's row, a hand-edited ledger): whatever
    is not an attached bundle of THIS workspace's bucket is left alone, with nothing listed."""
    from app.services import attached_skills
    from tests.conftest import ws_ctx

    s3.keys = {"skills/meeting-summarizer/SKILL.md", "agents/bundle-probe/x.zip",
               "agent-skills/0a1b2c3d/pdf-filler/SKILL.md"}
    before = set(s3.keys)
    db = SessionLocal()
    try:
        outcome = attached_skills.sweep(
            db, ws_ctx({"artifacts_bucket": BUCKET}, id=DEFAULT_WORKSPACE_ID), [path])
    finally:
        db.close()
    assert s3.keys == before
    assert outcome.removed == [] and outcome.objects == 0
