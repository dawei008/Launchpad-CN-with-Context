"""A skill path is a skill of this workspace, at every place that acts on it.

`spec.skills` is not a list of free strings. The agent's execution
role is granted `s3:GetObject` on the prefixes it names (the member's own
`code_bundle` runs under that role), and for a generated runtime the package stage lists
and downloads the named prefix with the console host's credentials and
puts it into the artefact — a path a member wrote freely would reach ANY bucket.

The path the platform itself hands out has one of two shapes, in the workspace's artifacts
bucket: `s3://<bucket>/skills/<name>/` (a Registry skill record) or
`s3://<bucket>/agent-skills/<8 hex>/<name>/` (attached without a record). Pinned here:
the spec refuses any other shape, the creation entry refuses another bucket, the role
derivation and the package stage each refuse again, and under workspace isolation a member
cannot attach the bundle of an agent they cannot see.
"""

from pathlib import Path

import pytest

import app.routers.agents as agents_router
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.deployer import zip_runtime
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import agent_access, agent_iam
from app.services.visibility import Viewer
from tests import test_visibility as tv
from tests.conftest import ws_ctx
from tests.skill_records import skill_record
from tests.test_agent_iam_policy import CTX

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

BUCKET = "launchpad-artifacts-test"  # the suite workspace's artifacts bucket (conftest)
SPEC = {"name": "skill-probe", "method": "zip_runtime", "system_prompt": "p"}
RECORD = f"s3://{BUCKET}/skills/meeting-summarizer/"
ATTACHED = f"s3://{BUCKET}/agent-skills/0a1b2c3d/pdf-filler/"

NOT_A_SKILL_PATH = [
    "*",
    f"s3://{BUCKET}/*/",
    f"s3://{BUCKET}/skills/*/",
    f"s3://{BUCKET}/skills/a?c/",
    f"s3://{BUCKET}/eval-datasets/",
    f"s3://{BUCKET}/kb/",
    f"s3://{BUCKET}/byoc/",
    f"s3://{BUCKET}/memory/",
    f"s3://{BUCKET}/skills/",
    f"s3://{BUCKET}/",
    f"s3://{BUCKET}",
    "s3://launchpad-cn-host-backup-t1/ledger/",
    "s3://some-other-bucket",
    f"s3://{BUCKET}/skills/meeting-summarizer",        # no closing slash
    f"s3://{BUCKET}/skills/meeting-summarizer/extra/",
    f"s3://{BUCKET}/skills/../kb/",
    f"s3://{BUCKET}/skills/Meeting/",
    f"s3://{BUCKET}/skills/ab/",                       # shorter than a skill name
    f"s3://{BUCKET}/agent-skills/pdf-filler/",          # no import id
    f"s3://{BUCKET}/agent-skills/0A1B2C3D/pdf-filler/",
    f"s3://{BUCKET}/agent-skills/0a1b2c3/pdf-filler/",
    f"s3://{BUCKET}//skills/meeting-summarizer/",
    f"S3://{BUCKET}/skills/meeting-summarizer/",
    f"https://{BUCKET}.s3.cn-northwest-1.amazonaws.com.cn/skills/meeting-summarizer/",
    "skills/meeting-summarizer/",                       # not an address at all
    "/skills/meeting-summarizer/",
    f" s3://{BUCKET}/skills/meeting-summarizer/",
    f"s3://{BUCKET}/skills/meeting-summarizer/\n",
    "s3://*/skills/meeting-summarizer/",
    "s3://Bucket_Name/skills/meeting-summarizer/",
    "",
]


@pytest.fixture
def no_real_deploy(monkeypatch):
    """A route test: nothing deploys, and `RECORD` is what its name says — the bundle of an
    APPROVED Registry skill record (an agent attaches no other; the status rule itself is
    `tests/test_skill_approved_only.py`'s)."""
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", launched.append)
    _record_id, path = skill_record("meeting-summarizer")
    assert path == RECORD
    return launched


def _agent_names() -> list[str]:
    db = SessionLocal()
    try:
        return sorted(name for (name,) in db.query(Agent.name).all())
    finally:
        db.close()


def _unchecked(skills: list[str], **over) -> AgentSpec:
    """A spec whose skills did NOT pass the validator — a stored row, a
    caller that builds the model without validating."""
    return AgentSpec(**{**SPEC, **over}).model_copy(update={"skills": skills})


# ── the spec ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", NOT_A_SKILL_PATH)
def test_the_spec_refuses_what_is_not_a_skill_path(path):
    with pytest.raises(ValueError):
        AgentSpec(**SPEC, skills=[path])


def test_the_two_shapes_the_platform_hands_out_pass():
    assert AgentSpec(**SPEC, skills=[RECORD, ATTACHED]).skills == [RECORD, ATTACHED]


# ── the creation entry ───────────────────────────────────────────────────────────────


def test_the_report_request_is_refused_before_any_row_or_job(client, no_real_deploy):
    body = {**SPEC, "code_bundle": {"main.py": "print('member code')\n"},
            "skills": [f"s3://{BUCKET}/eval-datasets/", "*"]}
    res = client.post("/api/agents", json=body)
    assert res.status_code == 422, res.text
    assert no_real_deploy == [] and _agent_names() == []


@pytest.mark.parametrize("path", [
    "s3://launchpad-cn-host-backup-t1/skills/meeting-summarizer/",
    "s3://launchpad-artifacts-test-2/agent-skills/0a1b2c3d/pdf-filler/",
])
def test_a_skill_of_another_bucket_is_refused_by_the_route(client, no_real_deploy, path):
    res = client.post("/api/agents", json={**SPEC, "skills": [RECORD, path]})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "agent.reference_missing"
    assert body["detail"]["field"] == "skills" and body["detail"]["value"] == path
    assert no_real_deploy == [] and _agent_names() == []


def test_a_skill_of_this_workspace_is_accepted(client, no_real_deploy):
    res = client.post("/api/agents", json={**SPEC, "skills": [RECORD, ATTACHED]})
    assert res.status_code == 202, res.text
    assert len(no_real_deploy) == 1


def _serving(agent_id: str) -> None:
    """The first deploy finished: the agent is active and may be re-published."""
    from tests.conftest import settle_deploy_jobs

    settle_deploy_jobs(agent_id)
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status = "active"
        agent.resource_id = "skill_probe-0123456789"
        agent.arn = ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:"
                     "runtime/skill_probe-0123456789")
        db.commit()
    finally:
        db.close()


def test_a_republish_is_held_to_it_too(client, no_real_deploy):
    created = client.post("/api/agents", json={**SPEC, "skills": [RECORD]})
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    _serving(agent_id)
    foreign = "s3://launchpad-cn-host-backup-t1/skills/meeting-summarizer/"
    res = client.post(f"/api/agents/{agent_id}/redeploy",
                      json={**SPEC, "skills": [foreign]})
    assert res.status_code == 422 and res.json()["code"] == "agent.reference_missing", res.text
    res = client.post(f"/api/agents/{agent_id}/redeploy",
                      json={**SPEC, "skills": [f"s3://{BUCKET}/kb/"]})
    assert res.status_code == 422, res.text
    db = SessionLocal()
    try:
        assert db.get(Agent, agent_id).spec["skills"] == [RECORD]
    finally:
        db.close()
    assert len(no_real_deploy) == 1  # the creation's job, and no other


# ── the execution role ───────────────────────────────────────────────────────────────


def _skill_statements(spec: AgentSpec) -> dict[str, dict]:
    document = agent_iam.policy_document(spec, CTX)
    return {s["Sid"]: s for s in document["Statement"] if s["Sid"].startswith("SkillBundle")}


def test_the_role_reads_exactly_the_named_bundles():
    bucket = CTX.artifacts_bucket
    spec = AgentSpec(**SPEC, skills=[f"s3://{bucket}/skills/meeting-summarizer/",
                                     f"s3://{bucket}/agent-skills/0a1b2c3d/pdf-filler/"])
    statements = _skill_statements(spec)
    assert statements["SkillBundleObjects"]["Resource"] == [
        f"arn:aws:s3:::{bucket}/agent-skills/0a1b2c3d/pdf-filler/*",
        f"arn:aws:s3:::{bucket}/skills/meeting-summarizer/*",
    ]
    assert statements["SkillBundleList"]["Condition"] == {"StringLike": {"s3:prefix": [
        "agent-skills/0a1b2c3d/pdf-filler/*", "skills/meeting-summarizer/*"]}}


@pytest.mark.parametrize("path", [
    "*",
    f"s3://{CTX.artifacts_bucket}/eval-datasets/",
    f"s3://{CTX.artifacts_bucket}/skills/*/",
    f"s3://{CTX.artifacts_bucket}/",
    "skills/meeting-summarizer/",
    "s3://another-bucket/skills/meeting-summarizer/",  # right shape, not this workspace's
])
def test_the_role_derivation_refuses_on_its_own(path):
    """Nothing a spec carries reaches a `Resource` unchecked — the derivation does not
    rely on the request having been validated."""
    with pytest.raises(ValueError):
        agent_iam.policy_document(_unchecked([path], code_bundle={"main.py": "x = 1\n"}), CTX)


def test_a_workspace_without_an_artifacts_bucket_has_no_skills():
    import dataclasses

    spec = AgentSpec(**SPEC, skills=[f"s3://{CTX.artifacts_bucket}/skills/meeting-summarizer/"])
    with pytest.raises(ValueError):
        agent_iam.policy_document(spec, dataclasses.replace(CTX, artifacts_bucket=""))


# ── the package stage ────────────────────────────────────────────────────────────────


class _RecordingS3:
    def __init__(self, objects: dict[tuple[str, str], bytes]):
        self.objects = objects
        self.listed: list[tuple[str, str]] = []
        self.downloaded: list[tuple[str, str]] = []

    def get_paginator(self, _name):
        outer = self

        class _Pages:
            def paginate(self, Bucket, Prefix):  # noqa: N803 - the boto3 spelling
                outer.listed.append((Bucket, Prefix))
                yield {"Contents": [{"Key": key, "Size": len(body)}
                                    for (bucket, key), body in outer.objects.items()
                                    if bucket == Bucket and key.startswith(Prefix)]}

        return _Pages()

    def download_file(self, bucket, key, dest):
        self.downloaded.append((bucket, key))
        Path(dest).write_bytes(self.objects[(bucket, key)])


def _bundle(paths: list[str], tmp_path: Path, s3: _RecordingS3) -> tuple[dict, list[str]]:
    logs: list[str] = []
    out = zip_runtime.bundle_skill_paths_into(
        paths, tmp_path, logs.append, ws_ctx({"artifacts_bucket": BUCKET}), s3_client=s3)
    return out, logs


@pytest.mark.parametrize("path", [
    "s3://launchpad-cn-host-backup-t1/ledger/",
    "s3://some-other-bucket",
    "s3://launchpad-cn-host-backup-t1/skills/meeting-summarizer/",
    f"s3://{BUCKET}/memory/",
    f"s3://{BUCKET}/byoc/",
    f"s3://{BUCKET}/",
    "skills/meeting-summarizer/",
])
def test_the_package_stage_reads_nothing_for_such_a_path(tmp_path, path):
    s3 = _RecordingS3({
        ("launchpad-cn-host-backup-t1", "ledger/2026-12-01/launchpad.db.gz"): b"LEDGER",
        ("launchpad-cn-host-backup-t1", "skills/meeting-summarizer/SKILL.md"): b"x",
        ("some-other-bucket", "a/b.txt"): b"x",
        (BUCKET, "memory/launchpad_memory-default/a__ada/session_s1/events/e1.json"): b"said",
        (BUCKET, "byoc/default/UPLOAD1/source.zip"): b"PK",
        (BUCKET, "skills/meeting-summarizer/SKILL.md"): b"# skill",
    })
    out, logs = _bundle([path], tmp_path, s3)
    assert s3.listed == [] and s3.downloaded == []
    assert out == {"bundled": [], "files": 0, "bytes": 0}
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert any("refused" in line for line in logs), logs


def test_the_package_stage_reads_nothing_without_an_artifacts_bucket(tmp_path):
    s3 = _RecordingS3({(BUCKET, "skills/meeting-summarizer/SKILL.md"): b"# skill"})
    logs: list[str] = []
    out = zip_runtime.bundle_skill_paths_into([RECORD], tmp_path, logs.append, ws_ctx({}),
                                              s3_client=s3)
    assert s3.listed == [] and out["bundled"] == []
    assert any("refused" in line for line in logs), logs


def test_the_package_stage_still_bundles_the_workspaces_own_skills(tmp_path):
    s3 = _RecordingS3({
        (BUCKET, "skills/meeting-summarizer/SKILL.md"): b"# skill",
        (BUCKET, "agent-skills/0a1b2c3d/pdf-filler/SKILL.md"): b"# attached",
        (BUCKET, "skills/meeting-summarizer-2/SKILL.md"): b"# a neighbour",
    })
    out, _logs = _bundle([RECORD, ATTACHED], tmp_path, s3)
    assert out["bundled"] == ["meeting-summarizer", "pdf-filler"]
    assert s3.listed == [(BUCKET, "skills/meeting-summarizer/"),
                         (BUCKET, "agent-skills/0a1b2c3d/pdf-filler/")]
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()) == [
        "skills/meeting-summarizer/SKILL.md", "skills/pdf-filler/SKILL.md"]


# ── workspace isolation ──────────────────────────────────────────────────────────────


def _ada_agent_with(ada_id: str, skills: list[str], *, name: str = "ada-agent",
                    status: str = "active") -> str:
    return tv._add(Agent(name=name, method="zip_runtime", status=status,
                         created_by=ada_id, created_by_name="ada",
                         spec={**SPEC, "name": name, "skills": skills}))


def test_isolated_a_member_cannot_attach_the_bundle_of_an_agent_they_cannot_see(
        app, admin, ada, bob, no_real_deploy):
    ada_id, _ada_client = ada
    _bob_id, bob_client = bob
    both = f"s3://{BUCKET}/agent-skills/0a1b2c3d/haiku-writer/"
    _ada_agent_with(ada_id, [ATTACHED, both])
    # shared: ada's agent — and every path in its spec — is each member's to see
    shared = bob_client.post("/api/agents", json={**SPEC, "name": "bob-shared",
                                                  "skills": [both]})
    assert shared.status_code == 202, shared.text

    tv._isolate()
    res = bob_client.post("/api/agents", json={**SPEC, "name": "bob-reader",
                                               "skills": [ATTACHED]})
    assert res.status_code == 422 and res.json()["code"] == "agent.reference_missing", res.text
    assert res.json()["detail"]["field"] == "skills"
    assert "bob-reader" not in _agent_names()
    # what an agent of bob's own already carries stays his to attach
    res = bob_client.post("/api/agents", json={**SPEC, "name": "bob-again", "skills": [both]})
    assert res.status_code == 202, res.text
    # a Registry skill record is shared for read in both modes, and so is its bundle
    res = bob_client.post("/api/agents", json={**SPEC, "name": "bob-record",
                                               "skills": [RECORD]})
    assert res.status_code == 202, res.text
    # a bundle bob attached himself is carried by no agent he cannot see
    own = f"s3://{BUCKET}/agent-skills/deadbeef/pdf-filler/"
    res = bob_client.post("/api/agents", json={**SPEC, "name": "bob-own", "skills": [own]})
    assert res.status_code == 202, res.text


def test_check_pins_covers_skills(app, admin, ada, bob):
    ada_id, _ = ada
    bob_id, _ = bob
    _ada_agent_with(ada_id, [ATTACHED])
    gone = f"s3://{BUCKET}/agent-skills/0badf00d/haiku-writer/"
    _ada_agent_with(ada_id, [gone], name="ada-deleted", status="deleted")
    tv._isolate()
    ctx = ws_ctx({"artifacts_bucket": BUCKET})
    wanted = {"skills": [ATTACHED]}
    db = SessionLocal()
    try:
        bob_viewer = Viewer(bob_id, True)
        agent_access.check_pins(db, Viewer.ALL, ctx, wanted)  # unfiltered: no check
        agent_access.check_pins(db, Viewer(ada_id, True), ctx, wanted)  # her own agent's
        # a re-publish keeps what the stored spec already carried
        agent_access.check_pins(db, bob_viewer, ctx, wanted, previous_spec=wanted)
        with pytest.raises(AppError) as refused:
            agent_access.check_pins(db, bob_viewer, ctx, wanted)
        assert refused.value.code == "agent.reference_missing"
        with pytest.raises(AppError):  # added by a re-publish
            agent_access.check_pins(db, bob_viewer, ctx, {"skills": [RECORD, ATTACHED]},
                                    previous_spec={"skills": [RECORD]})
        agent_access.check_pins(db, bob_viewer, ctx, {"skills": [RECORD]})
        with pytest.raises(AppError):  # what a deleted agent carried is still its creator's
            agent_access.check_pins(db, bob_viewer, ctx, {"skills": [gone]})
    finally:
        db.close()
