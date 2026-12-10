"""An agent attaches only APPROVED Registry skills.

The console's attach list offers approved skills
only (`GET /api/registry/attachables`), but a list is not a check: a member can write the
path of a draft, a pending or a rejected skill record into `skills[]` by hand, and the
bundle would go into the package (`zip_runtime`) or be fetched by the
runtime at session start (Harness).

Pinned here, through the routes a member uses: the record's status is judged on the server
for every request that publishes a spec — create, re-publish, accepting or revising a
recommendation, opening a runtime canary — in ONE place
(`method_validation.require_approved_skills`); the refusal names the skill, its status and
who decides; a skill that left APPROVED after it was attached is refused at the next
publish and the deployed agent is left as it is.

What the rule does NOT cover, on purpose: a bundle attached without a record
(`agent-skills/<id>/<name>/`, the wizard's "upload a zip") has no review to ask about —
see `test_a_bundle_attached_without_a_record_is_not_under_the_registry_review`.
"""

import io
import json
import zipfile

import pytest

import app.optimization.canary_service as canary_service
import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, Job, RegistryRecord
from app.schemas import skill_path
from app.schemas.agent import AgentSpec, Method
from app.services import aws_clients, method_validation, registry_console
from tests import test_visibility as tv
from tests.evaluation.test_run_recommendations import _rec, _run, _stub
from tests.skill_records import SkillBucketS3

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

BUCKET = "launchpad-artifacts-test"  # the suite workspace's artifacts bucket (conftest)
SPEC = {"name": "skill-probe", "method": "zip_runtime", "system_prompt": "p"}
NOT_APPROVED = "agent.skill_not_approved"

# how a record gets into each state: (who, action) over the real action route
WALK = {
    "DRAFT": [],
    "PENDING_APPROVAL": [("member", "submit")],
    "REJECTED": [("member", "submit"), ("admin", "reject")],
    "APPROVED": [("member", "submit"), ("admin", "approve")],
    "DEPRECATED": [("member", "submit"), ("admin", "approve"), ("admin", "disable")],
}
REFUSED = ["DRAFT", "PENDING_APPROVAL", "REJECTED", "DEPRECATED"]


@pytest.fixture
def s3(monkeypatch):
    fake = SkillBucketS3()
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: fake)
    # the attach list also walks the account's gateways; none here
    monkeypatch.setattr(registry_console, "_list_live_mcp_gateways", lambda workspace: [])
    return fake


@pytest.fixture
def no_real_deploy(monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", launched.append)
    return launched


def _register(member, name: str) -> tuple[str, str]:
    """A member registers a skill in the Registry: `(record id, the path it would attach)`."""
    res = member.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": name,
        "skill_md": f"---\nname: {name}\ndescription: probe\n---\n# {name}\n",
    })
    assert res.status_code == 201, res.text
    body = res.json()
    definition = json.loads(
        body["descriptors"]["agentSkills"]["skillDefinition"]["inlineContent"])
    # a version of its own (`schemas/skill_path`): the content this record was written with
    skill = skill_path.in_bucket(definition["path"], BUCKET)
    assert skill.name == name and skill.version
    return body["record_id"], definition["path"]


def _act(client, record_id: str, action: str):
    """A lifecycle action the way the console sends it: with the record version its page
    shows — required to approve a skill (`tests/test_skill_approved_content.py`)."""
    version = client.get(f"/api/registry/records/{record_id}").json()["version"]
    return client.post(f"/api/registry/records/{record_id}/action",
                       json={"action": action, "version": version})


def _skill(member, admin_client, name: str, status: str) -> tuple[str, str]:
    """A skill record of `member` in `status`, reached the way people reach it."""
    record_id, path = _register(member, name)
    for who, action in WALK[status]:
        client = admin_client if who == "admin" else member
        res = _act(client, record_id, action)
        assert res.status_code == 200, res.text
    assert member.get(f"/api/registry/records/{record_id}").json()["status"] == status
    return record_id, path


def _agents() -> list[Agent]:
    db = SessionLocal()
    try:
        return db.query(Agent).order_by(Agent.name).all()
    finally:
        db.close()


def _jobs() -> int:
    db = SessionLocal()
    try:
        return db.query(Job).count()
    finally:
        db.close()


def _serving(agent_id: str) -> None:
    """The deploy finished: the agent is active and may be re-published."""
    from tests.conftest import settle_deploy_jobs

    settle_deploy_jobs(agent_id)
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status = "active"
        agent.version = "1"
        agent.resource_id = "skill_probe-0123456789"
        agent.arn = ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:"
                     "runtime/skill_probe-0123456789")
        db.commit()
    finally:
        db.close()


def _refusal(res, *, skill: str, status: str, record_id: str, path: str) -> dict:
    """The answer says which skill, what state it is in and who decides."""
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == NOT_APPROVED, body
    detail = body["detail"]
    assert detail["field"] == "skills" and detail["value"] == path
    assert detail["skill"] == skill and detail["status"] == status
    assert detail["record_id"] == record_id
    assert detail["decided_by"] == "administrator"
    assert skill in body["message"] and status in body["message"]
    assert "administrator" in body["message"] and detail["how_to_fix"]
    return body


# ── a member writes the path by hand ─────────────────────────────────────────────────


@pytest.mark.parametrize("status", REFUSED)
def test_a_member_cannot_create_an_agent_with_a_skill_that_is_not_approved(
        admin, ada, s3, no_real_deploy, status):
    _ada_id, member = ada
    record_id, path = _skill(member, admin, "notes-writer", status)
    # the console's list never offered it; the member types the path
    offered = member.get("/api/registry/attachables").json()["skills"]
    assert path not in [row["path"] for row in offered]

    res = member.post("/api/agents", json={**SPEC, "skills": [path]})

    _refusal(res, skill="notes-writer", status=status, record_id=record_id, path=path)
    assert _agents() == [] and _jobs() == 0 and no_real_deploy == []


@pytest.mark.parametrize("status", REFUSED)
def test_a_member_cannot_add_one_on_a_republish(admin, ada, s3, no_real_deploy, status):
    _ada_id, member = ada
    created = member.post("/api/agents", json=SPEC)
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    _serving(agent_id)
    record_id, path = _skill(member, admin, "notes-writer", status)

    res = member.post(f"/api/agents/{agent_id}/redeploy", json={**SPEC, "skills": [path]})

    _refusal(res, skill="notes-writer", status=status, record_id=record_id, path=path)
    (agent,) = _agents()
    assert agent.status == "active" and not agent.spec.get("skills")
    assert len(no_real_deploy) == 1  # the creation's job, and no other


def test_an_administrator_is_held_to_it_too(admin, ada, s3, no_real_deploy):
    """The rule is about the skill, not about who attaches it: an administrator approves
    the record first, like anybody's."""
    _ada_id, member = ada
    record_id, path = _skill(member, admin, "notes-writer", "PENDING_APPROVAL")
    res = admin.post("/api/agents", json={**SPEC, "skills": [path]})
    _refusal(res, skill="notes-writer", status="PENDING_APPROVAL", record_id=record_id,
             path=path)
    assert _act(admin, record_id, "approve").status_code == 200
    assert admin.post("/api/agents", json={**SPEC, "skills": [path]}).status_code == 202


def test_an_approved_skill_attaches_on_create_and_on_republish(admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    _record_id, path = _skill(member, admin, "notes-writer", "APPROVED")
    assert path in [r["path"] for r in member.get("/api/registry/attachables").json()["skills"]]
    created = member.post("/api/agents", json={**SPEC, "skills": [path]})
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    _serving(agent_id)
    again = member.post(f"/api/agents/{agent_id}/redeploy",
                        json={**SPEC, "system_prompt": "p2", "skills": [path]})
    assert again.status_code == 202, again.text
    assert len(no_real_deploy) == 2


def test_a_path_no_record_names_is_refused(admin, ada, s3, no_real_deploy):
    """Nothing to ask about is not "approved": a `skills/<name>/` path without a Registry
    record — never registered, or its record deleted — is not a skill of the workspace."""
    _ada_id, member = ada
    path = f"s3://{BUCKET}/skills/never-registered/"
    res = member.post("/api/agents", json={**SPEC, "skills": [path]})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "agent.reference_missing"
    assert body["detail"]["field"] == "skills" and body["detail"]["value"] == path
    assert _agents() == [] and no_real_deploy == []


def test_one_refused_skill_refuses_the_spec(admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    _ok_id, good = _skill(member, admin, "notes-writer", "APPROVED")
    bad_id, bad = _skill(member, admin, "draft-writer", "DRAFT")
    res = member.post("/api/agents", json={**SPEC, "skills": [good, bad]})
    _refusal(res, skill="draft-writer", status="DRAFT", record_id=bad_id, path=bad)
    assert _agents() == []


def test_another_workspaces_approval_does_not_count(admin, ada, s3, no_real_deploy):
    """The record asked about is THIS workspace's: an approved record of the same name
    elsewhere says nothing about the bundle under this workspace's prefix."""
    _ada_id, member = ada
    db = SessionLocal()
    try:
        db.add(RegistryRecord(
            workspace_id="ws-elsewhere", record_type="AGENT_SKILLS", name="notes-writer",
            description="d", record_version="1.0.0", status="APPROVED", descriptors={}))
        db.commit()
    finally:
        db.close()
    path = f"s3://{BUCKET}/skills/notes-writer/"
    res = member.post("/api/agents", json={**SPEC, "skills": [path]})
    assert res.status_code == 422 and res.json()["code"] == "agent.reference_missing", res.text


# ── already attached: the skill left APPROVED afterwards ─────────────────────────────


def _attached(member, admin_client, name: str = "notes-writer") -> tuple[str, str, str]:
    record_id, path = _skill(member, admin_client, name, "APPROVED")
    created = member.post("/api/agents", json={**SPEC, "skills": [path]})
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    _serving(agent_id)
    return agent_id, record_id, path


def _edited(member, admin_client, record_id: str) -> str:
    """Its creator changed the content: the record goes back to DRAFT."""
    res = member.put(f"/api/registry/records/{record_id}",
                     json={"skill_md": "---\nname: notes-writer\n---\n# changed\n"})
    assert res.status_code == 200, res.text
    return "DRAFT"


def _disabled(member, admin_client, record_id: str) -> str:
    res = admin_client.post(f"/api/registry/records/{record_id}/action",
                            json={"action": "disable"})
    assert res.status_code == 200, res.text
    return "DEPRECATED"


def _rejected_after_an_edit(member, admin_client, record_id: str) -> str:
    _edited(member, admin_client, record_id)
    for client, action in ((member, "submit"), (admin_client, "reject")):
        res = client.post(f"/api/registry/records/{record_id}/action", json={"action": action})
        assert res.status_code == 200, res.text
    return "REJECTED"


@pytest.mark.parametrize("leave", [_edited, _disabled, _rejected_after_an_edit])
def test_a_skill_that_left_approved_is_refused_at_the_next_publish(
        admin, ada, s3, no_real_deploy, leave):
    _ada_id, member = ada
    agent_id, record_id, path = _attached(member, admin)
    before = _agents()[0]

    status = leave(member, admin, record_id)

    # the deployed agent is not touched by the record's change: same row, no job
    (agent,) = _agents()
    assert (agent.status, agent.version, agent.spec) == ("active", "1", before.spec)
    assert len(no_real_deploy) == 1
    # publishing it again — the same spec, or any edit that keeps the skill — is refused
    res = member.post(f"/api/agents/{agent_id}/redeploy",
                      json={**SPEC, "system_prompt": "p2", "skills": [path]})
    _refusal(res, skill="notes-writer", status=status, record_id=record_id, path=path)
    (agent,) = _agents()
    assert (agent.status, agent.spec) == ("active", before.spec)
    assert len(no_real_deploy) == 1
    # without the skill the agent publishes
    res = member.post(f"/api/agents/{agent_id}/redeploy", json={**SPEC, "system_prompt": "p2"})
    assert res.status_code == 202, res.text


def test_a_skill_whose_record_was_deleted_is_refused_at_the_next_publish(
        admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    agent_id, record_id, path = _attached(member, admin)
    gone = member.delete(f"/api/registry/records/{record_id}")
    assert gone.status_code == 200, gone.text
    # the bundle stays while the agent holds it (the sweep's own rule) …
    assert gone.json()["objects"]["kept_for"] == [
        {"kind": "agent", "id": agent_id, "name": "skill-probe"}]
    # … and the next publish finds no record to ask
    res = member.post(f"/api/agents/{agent_id}/redeploy", json={**SPEC, "skills": [path]})
    assert res.status_code == 422 and res.json()["code"] == "agent.reference_missing", res.text
    assert len(no_real_deploy) == 1


# ── the other requests that publish a spec ───────────────────────────────────────────


def _stored_agent(name: str, method: Method, path: str, **fields) -> str:
    """A serving agent whose stored spec carries the skill (attached while it was approved)."""
    spec = AgentSpec(name=name, method=method, system_prompt="old prompt",
                     skills=[path]).model_dump()
    db = SessionLocal()
    try:
        agent = Agent(
            workspace_id=DEFAULT_WORKSPACE_ID, name=name, method=method, status="active",
            spec=spec, version="1", resource_id=f"{name}-abcdefghij",
            arn=("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:"
                 f"runtime/{name}-abcdefghij"), **fields)
        db.add(agent)
        db.commit()
        return agent.id
    finally:
        db.close()


def _status_of(record_id: str, status: str) -> None:
    db = SessionLocal()
    try:
        db.get(RegistryRecord, record_id).status = status
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize("action,body", [
    ("accept", None),
    ("accept", {"system_prompt": "reviewed prompt"}),
    ("revise", {"system_prompt": "edited by hand", "expected_version": "1"}),
])
def test_a_recommendation_is_not_published_onto_a_skill_that_left_approved(
        admin, ada, s3, monkeypatch, no_real_deploy, action, body):
    _stub(monkeypatch)
    ada_id, member = ada
    record_id, path = _skill(member, admin, "notes-writer", "APPROVED")
    agent_id = _stored_agent("rec-agent", "harness", path, created_by=ada_id)
    run_id = _run(agent_id)
    accepted = {"accepted": {"by": "ada", "system_prompt": "new prompt"}} if action == "revise" \
        else {}
    rec_id = _rec(run_id, **accepted)
    url = f"/api/eval/runs/{run_id}/recommendations/{rec_id}/{action}"
    _status_of(record_id, "REJECTED")

    res = member.post(url, json=body)

    _refusal(res, skill="notes-writer", status="REJECTED", record_id=record_id, path=path)
    (agent,) = _agents()
    assert agent.status == "active" and agent.spec["system_prompt"] == "old prompt"
    assert no_real_deploy == [] and _jobs() == 0
    # approved again, the same request publishes
    _status_of(record_id, "APPROVED")
    assert member.post(url, json=body).status_code == 202


def test_a_runtime_canary_does_not_mint_a_version_with_a_skill_that_left_approved(
        admin, ada, s3, monkeypatch):
    """A canary's candidate is a new version of the agent, packaged from its spec."""
    started: list[tuple] = []
    monkeypatch.setattr(canary_service, "start_canary",
                        lambda *a, **k: started.append(a) or pytest.fail("a canary began"))
    ada_id, member = ada
    record_id, path = _skill(member, admin, "notes-writer", "APPROVED")
    agent_id = _stored_agent("canary-subject", "zip_runtime", path, created_by=ada_id)
    _status_of(record_id, "DEPRECATED")

    res = member.post("/api/runtime-canaries", json={
        "agent_id": agent_id, "candidate": {"system_prompt": "candidate prompt"}})

    _refusal(res, skill="notes-writer", status="DEPRECATED", record_id=record_id, path=path)
    assert started == []


def test_every_publishing_request_asks_the_same_function(
        admin, ada, s3, monkeypatch, no_real_deploy):
    """One judgement: create, re-publish, accept, revise and the canary all reach
    `require_approved_skills` — no entrance carries its own copy of the rule."""
    _stub(monkeypatch)
    asked: list[list[str]] = []
    real = method_validation.require_approved_skills

    def spy(db, workspace, spec, **kw):
        asked.append(list(spec.skills))
        return real(db, workspace, spec, **kw)

    monkeypatch.setattr(method_validation, "require_approved_skills", spy)
    monkeypatch.setattr(canary_service, "start_canary",
                        lambda *a, **k: pytest.fail("a canary began"))
    ada_id, member = ada
    record_id, path = _skill(member, admin, "notes-writer", "DRAFT")
    stored = _stored_agent("rec-agent", "harness", path, created_by=ada_id)
    run_id = _run(stored)
    calls = [
        ("/api/agents", {**SPEC, "skills": [path]}),
        (f"/api/agents/{stored}/redeploy",
         {"name": "rec-agent", "method": "harness", "system_prompt": "p2", "skills": [path]}),
        (f"/api/eval/runs/{run_id}/recommendations/{_rec(run_id)}/accept", None),
        (f"/api/eval/runs/{run_id}/recommendations/"
         f"{_rec(run_id, accepted={'by': 'ada', 'system_prompt': 'new prompt'})}/revise",
         {"system_prompt": "edited by hand", "expected_version": "1"}),
        ("/api/runtime-canaries",
         {"agent_id": stored, "candidate": {"system_prompt": "candidate prompt"}}),
    ]
    for count, (url, body) in enumerate(calls, start=1):
        res = member.post(url, json=body)
        assert res.status_code == 422 and res.json()["code"] == NOT_APPROVED, (url, res.text)
        assert len(asked) == count and asked[-1] == [path], url
    assert no_real_deploy == []


# ── the wizard's "upload a zip": attached without a record ───────────────────────────


def _zip(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("SKILL.md", f"---\nname: {name}\ndescription: probe\n---\n# {name}\n")
        archive.writestr("scripts/helper.py", "print(1)\n")
    return buf.getvalue()


def test_a_bundle_attached_without_a_record_is_not_under_the_registry_review(
        admin, ada, s3, no_real_deploy):
    """What the rule does not reach, stated so that nobody reads more into it. The create
    wizard's "upload a zip" puts a bundle under `agent-skills/<id>/<name>/` for the agent
    being built; it creates no Registry record, so there is no status to ask and it
    attaches. The same files a reviewer rejected in the Registry can be attached this way —
    whether that path stays open to members is a product decision
    (`docs/cn/interfaces/registry-backend.md`, "What an agent may attach"), not this rule's."""
    _ada_id, member = ada
    record_id, record_path = _skill(member, admin, "notes-writer", "REJECTED")

    inspected = member.post("/api/registry/skills/inspect", files={
        "file": ("notes-writer.zip", _zip("notes-writer"), "application/zip")})
    assert inspected.status_code == 200, inspected.text
    attached = member.post("/api/agent-skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    assert attached.status_code == 200, attached.text
    (row,) = attached.json()["skills"]
    assert row["ok"] and row["path"].startswith(f"s3://{BUCKET}/agent-skills/")

    # no record came of it, and the rejected one is as it was
    records = member.get("/api/registry/records").json()["records"]
    assert [(r["record_id"], r["status"]) for r in records] == [(record_id, "REJECTED")]
    # the uploaded bundle attaches; the rejected record's own path does not
    assert member.post("/api/agents", json={**SPEC, "skills": [row["path"]]}).status_code == 202
    res = member.post("/api/agents", json={**SPEC, "name": "second", "skills": [record_path]})
    _refusal(res, skill="notes-writer", status="REJECTED", record_id=record_id,
             path=record_path)
