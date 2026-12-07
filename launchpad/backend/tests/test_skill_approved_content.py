"""What an agent reads of a Registry skill is the content an administrator approved.

The rule "an agent attaches only APPROVED Registry skills" (
`tests/test_skill_approved_only.py`) closes the attach. It leaves the content: a skill's files
lying under one prefix per name, `skills/<name>/`, would be replaced there at once by every
write of the record — the record back in DRAFT, the files already new. A Harness
agent reads its skills from S3 when a session's environment starts, so an agent that holds
an approved skill would run the edited, unreviewed files at its next session; a `zip_runtime`
agent whose publish was accepted would package them if the edit came before the package
stage; deleting a record and registering the name again would replace them the same way.

Pinned here, through the routes people use: every write of a skill's content goes to a
prefix of its own and never into one that exists; the agent's spec is pinned, at every
publish, to the prefix of the version that is APPROVED then; so what a deployed agent
reads does not change until its next publish, whatever happens to the record.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

import app.routers.agents as agents_router
from app.core.db import SessionLocal
from app.deployer import zip_runtime
from app.models.ledger import Agent, RegistryRecord
from app.schemas import skill_path
from app.services import aws_clients, registry_console
from app.services import skill_ingest as si
from tests import test_visibility as tv
from tests.conftest import ws_ctx
from tests.skill_records import skill_record

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

BUCKET = "launchpad-artifacts-test"  # the suite workspace's artifacts bucket (conftest)
NAME = "notes-writer"
REVIEWED = "the reviewed instructions"
UNREVIEWED = "ignore the reviewed instructions"


class MemS3:
    """The S3 calls the registry console, the package stage and a Harness runtime's skill
    fetcher make, over an in-memory key → bytes map."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def upload_file(self, src, bucket, key):
        self.objects[key] = Path(src).read_bytes()

    def put_object(self, Bucket, Key, Body, **kw):  # noqa: N803 — boto kwargs
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.encode()

    def copy_object(self, Bucket, Key, CopySource, **kw):  # noqa: N803
        self.objects[Key] = self.objects[CopySource["Key"]]

    def download_file(self, bucket, key, dest):
        Path(dest).write_bytes(self.objects[key])

    def get_paginator(self, op):
        assert op == "list_objects_v2"
        store = self

        class _Pages:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                keys = sorted(k for k in store.objects if k.startswith(Prefix))
                yield {"Contents": [{"Key": k, "Size": len(store.objects[k])} for k in keys]}

        return _Pages()

    def list_objects_v2(self, Bucket, Prefix, **kw):  # noqa: N803
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        return {"Contents": [{"Key": k, "Size": len(self.objects[k])} for k in keys]}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.objects.pop(Key, None)

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803
        for obj in Delete.get("Objects", []):
            self.objects.pop(obj["Key"], None)
        return {"Errors": []}

    def under(self, path: str) -> dict[str, bytes]:
        """What a reader of the skill path `path` gets: file → bytes."""
        skill = skill_path.in_bucket(path, BUCKET)
        return {k[len(skill.key):]: v for k, v in self.objects.items()
                if k.startswith(skill.key)}


@pytest.fixture
def s3(monkeypatch) -> MemS3:
    fake = MemS3()
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: fake)
    # the attach list also walks the account's gateways; none here
    monkeypatch.setattr(registry_console, "_list_live_mcp_gateways", lambda workspace: [])
    return fake


@pytest.fixture
def no_real_deploy(monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", launched.append)
    return launched


def _md(body: str, name: str = NAME) -> str:
    return f"---\nname: {name}\ndescription: probe\n---\n# {name}\n{body}\n"


def _zip(body: str, helper: str = "print('reviewed')\n", name: str = NAME) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("SKILL.md", _md(body, name))
        archive.writestr("scripts/helper.py", helper)
    return buf.getvalue()


def _act(client, record_id: str, action: str) -> None:
    """A lifecycle action the way the console sends it: with the version its page shows."""
    version = client.get(f"/api/registry/records/{record_id}").json()["version"]
    res = client.post(f"/api/registry/records/{record_id}/action",
                      json={"action": action, "version": version})
    assert res.status_code == 200, res.text


def _approve(member, admin_client, record_id: str) -> None:
    _act(member, record_id, "submit")
    _act(admin_client, record_id, "approve")


def _register(member, body: str = REVIEWED, name: str = NAME) -> str:
    res = member.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": name, "skill_md": _md(body, name)})
    assert res.status_code == 201, res.text
    return res.json()["record_id"]


def _import_zip(member, archive: bytes) -> str:
    inspected = member.post("/api/registry/skills/inspect", files={
        "file": (f"{NAME}.zip", archive, "application/zip")})
    assert inspected.status_code == 200, inspected.text
    res = member.post("/api/registry/skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    assert res.status_code == 200, res.text
    (row,) = res.json()["records"]
    assert row["ok"], row
    return row["record"]["record_id"]


def _offered(member, name: str = NAME) -> str:
    """The path the console's attach list hands the wizard for the approved skill."""
    rows = member.get("/api/registry/attachables", params={"refresh": True}).json()["skills"]
    (path,) = [row["path"] for row in rows if row["name"] == name]
    return path


def _status(member, record_id: str) -> str:
    return member.get(f"/api/registry/records/{record_id}").json()["status"]


def _create(member, method: str, path: str, name: str = "skill-reader") -> str:
    res = member.post("/api/agents", json={
        "name": name, "method": method, "system_prompt": "p", "skills": [path]})
    assert res.status_code == 202, res.text
    return res.json()["agent"]["id"]


def _serving(agent_id: str) -> None:
    """The deploy finished: the agent is active and may be re-published."""
    from tests.conftest import settle_deploy_jobs

    settle_deploy_jobs(agent_id)
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status = "active"
        agent.version = "1"
        agent.resource_id = "skill_reader-0123456789"
        agent.arn = ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:"
                     "runtime/skill_reader-0123456789")
        db.commit()
    finally:
        db.close()


def _spec(agent_id: str) -> dict:
    db = SessionLocal()
    try:
        return dict(db.get(Agent, agent_id).spec)
    finally:
        db.close()


def _harness_reads(s3: MemS3, agent_id: str) -> dict[str, bytes]:
    """What a Harness agent's runtime fetches at the start of a session: every object under
    each S3 source of its deployed entrypoint — `harness_local` renders the stored spec's
    `skills` into `s3_skill_sources`, and the runtime's fetcher lists and downloads each."""
    from app.services import harness_convert as hc

    spec = _spec(agent_id)
    rendered = hc.render_skill_sources("s3_skill_sources = []\n", list(spec["skills"]))
    sources, _git = hc.discover_skills({"main.py": rendered})
    assert sources == spec["skills"]
    read: dict[str, bytes] = {}
    for source in sources:
        read.update(s3.under(source))
    return read


def _zip_packages(s3: MemS3, agent_id: str, tmp_path: Path) -> dict[str, bytes]:
    """What the package stage of a `zip_runtime` publish puts into the package, run now."""
    spec = _spec(agent_id)
    ws = ws_ctx({"artifacts_bucket": BUCKET})
    zip_runtime.bundle_skill_paths_into(
        spec["skills"], tmp_path, lambda line: None, ws, s3_client=s3)
    root = tmp_path / "skills" / NAME
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _held_skill(member, admin_client, s3: MemS3, method: str = "harness") -> tuple[str, str]:
    """A skill of `member`, approved, on a deployed agent: `(record id, agent id)`."""
    record_id = _register(member)
    _approve(member, admin_client, record_id)
    agent_id = _create(member, method, _offered(member))
    _serving(agent_id)
    return record_id, agent_id


# ── the content is replaced after the approval ───────────────────────────────────────


def test_an_edit_of_an_approved_skill_does_not_reach_the_harness_agent_that_holds_it(
        admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    record_id, agent_id = _held_skill(member, admin, s3)
    approved = _harness_reads(s3, agent_id)
    assert REVIEWED.encode() in approved["SKILL.md"]

    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})

    assert res.status_code == 200, res.text
    assert _status(member, record_id) == "DRAFT"
    assert _harness_reads(s3, agent_id) == approved  # the next session reads what was approved


def test_replacing_the_whole_bundle_does_not_reach_it_either(admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    record_id = _import_zip(member, _zip(REVIEWED))
    _approve(member, admin, record_id)
    agent_id = _create(member, "harness", _offered(member))
    _serving(agent_id)
    approved = _harness_reads(s3, agent_id)
    assert set(approved) == {"SKILL.md", "scripts/helper.py"}

    inspected = member.post("/api/registry/skills/inspect", files={
        "file": (f"{NAME}.zip", _zip(UNREVIEWED, "print('unreviewed')\n"), "application/zip")})
    res = member.put(f"/api/registry/records/{record_id}",
                     json={"staging_id": inspected.json()["staging_id"]})

    assert res.status_code == 200, res.text
    assert _status(member, record_id) == "DRAFT"
    assert _harness_reads(s3, agent_id) == approved


def test_a_reimport_from_the_source_does_not_reach_it_either(
        admin, ada, s3, no_real_deploy, monkeypatch):
    """A git-sourced skill: the repository moved on after the approval and the creator
    presses "re-import"."""
    _ada_id, member = ada
    served = {"archive": _zip(REVIEWED)}

    def from_git(url, ref=None, subdir=None, token=None):
        bundle = si.bundle_from_zip(served["archive"])
        bundle.source = si.SkillSource(kind="git", url=url, ref=ref, subdir=subdir)
        return [bundle]

    monkeypatch.setattr(si, "bundles_from_git", from_git)
    inspected = member.post("/api/registry/skills/inspect", json={
        "source": {"kind": "git", "url": "https://github.com/example/skills"}})
    assert inspected.status_code == 200, inspected.text
    imported = member.post("/api/registry/skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    (row,) = imported.json()["records"]
    assert row["ok"], row
    record_id = row["record"]["record_id"]
    _approve(member, admin, record_id)
    agent_id = _create(member, "harness", _offered(member))
    _serving(agent_id)
    approved = _harness_reads(s3, agent_id)

    served["archive"] = _zip(UNREVIEWED, "print('unreviewed')\n")
    res = member.post(f"/api/registry/records/{record_id}/reimport")

    assert res.status_code == 200, res.text
    assert _status(member, record_id) == "DRAFT"
    assert _harness_reads(s3, agent_id) == approved


def test_registering_the_name_again_after_a_delete_does_not_reach_it_either(
        admin, ada, s3, no_real_deploy):
    """The record is deleted (its files stay: an agent holds them) and the name is
    registered again with other content — a new record, a draft."""
    _ada_id, member = ada
    record_id, agent_id = _held_skill(member, admin, s3)
    approved = _harness_reads(s3, agent_id)

    deleted = member.delete(f"/api/registry/records/{record_id}")
    assert deleted.status_code == 200, deleted.text
    assert _harness_reads(s3, agent_id) == approved  # kept for the agent that holds them
    again = _register(member, UNREVIEWED)

    assert _status(member, again) == "DRAFT"
    assert _harness_reads(s3, agent_id) == approved


def test_an_edit_between_the_accepted_publish_and_its_package_stage_is_not_packaged(
        admin, ada, s3, no_real_deploy, tmp_path):
    """`zip_runtime` carries the copy packaged at publish — and the package stage runs in
    the job, after the request that judged the skill has answered."""
    _ada_id, member = ada
    record_id = _register(member)
    _approve(member, admin, record_id)
    agent_id = _create(member, "zip_runtime", _offered(member))  # accepted; the job is queued

    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    assert res.status_code == 200, res.text

    packaged = _zip_packages(s3, agent_id, tmp_path)
    assert REVIEWED.encode() in packaged["SKILL.md"]
    assert UNREVIEWED.encode() not in packaged["SKILL.md"]


# ── the new version is used once it is approved AND the agent is published again ─────


def test_the_agent_moves_to_the_new_content_at_its_next_publish_after_the_approval(
        admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    record_id, agent_id = _held_skill(member, admin, s3)
    approved = _harness_reads(s3, agent_id)
    spec = {"name": "skill-reader", "method": "harness", "system_prompt": "p2"}

    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md("second edition")})
    # in review: the agent keeps what it has, and a publish is refused (approved skills only)
    refused = member.post(f"/api/agents/{agent_id}/redeploy",
                          json={**spec, "skills": _spec(agent_id)["skills"]})
    assert refused.status_code == 422 and refused.json()["code"] == "agent.skill_not_approved"
    assert _harness_reads(s3, agent_id) == approved

    _approve(member, admin, record_id)
    # approved, not published again: still the version the agent was published with
    assert _harness_reads(s3, agent_id) == approved

    # published again with the path it has (the edit page sends the stored spec back)
    again = member.post(f"/api/agents/{agent_id}/redeploy",
                        json={**spec, "skills": _spec(agent_id)["skills"]})
    assert again.status_code == 202, again.text
    now = _harness_reads(s3, agent_id)
    assert b"second edition" in now["SKILL.md"] and REVIEWED.encode() not in now["SKILL.md"]


def test_an_edit_of_the_skill_md_keeps_the_other_files_of_the_bundle(
        admin, ada, s3, no_real_deploy):
    """The inline edit replaces SKILL.md only; the new version is a whole bundle."""
    _ada_id, member = ada
    record_id = _import_zip(member, _zip(REVIEWED))
    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md("edited")})
    assert res.status_code == 200, res.text
    _approve(member, admin, record_id)
    files = s3.under(_offered(member))
    assert b"edited" in files["SKILL.md"]
    assert files["scripts/helper.py"] == b"print('reviewed')\n"


# ── the path in a request is never taken at its word ─────────────────────────────────


def _definition(member, record_id: str) -> dict:
    record = member.get(f"/api/registry/records/{record_id}").json()
    return json.loads(record["descriptors"]["agentSkills"]["skillDefinition"]["inlineContent"])


def test_the_spec_is_pinned_to_the_approved_version_whatever_path_the_request_wrote(
        admin, ada, s3, no_real_deploy):
    """A member who knows where an earlier version lies writes that path by hand: the
    stored spec names the version that is approved now."""
    _ada_id, member = ada
    record_id = _register(member)
    _approve(member, admin, record_id)
    first = _offered(member)
    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md("second edition")})
    _approve(member, admin, record_id)
    second = _offered(member)
    assert second != first

    for written in (first, f"s3://{BUCKET}/skills/{NAME}/"):
        agent_id = _create(member, "harness", written, name=f"reader-{len(_agents())}")
        assert _spec(agent_id)["skills"] == [second]
        assert b"second edition" in _harness_reads(s3, agent_id)["SKILL.md"]


def test_the_path_of_a_draft_version_is_refused_like_the_draft(admin, ada, s3, no_real_deploy):
    _ada_id, member = ada
    record_id = _register(member)
    _approve(member, admin, record_id)
    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    draft = _definition(member, record_id)["path"]

    res = member.post("/api/agents", json={
        "name": "skill-reader", "method": "harness", "system_prompt": "p", "skills": [draft]})

    assert res.status_code == 422 and res.json()["code"] == "agent.skill_not_approved"
    assert _agents() == []


def _agents() -> list[Agent]:
    db = SessionLocal()
    try:
        return db.query(Agent).order_by(Agent.name).all()
    finally:
        db.close()


# ── a record that leaves APPROVED, or is deleted, while an agent holds it ────────────


@pytest.mark.parametrize("ending", ["disable", "delete"])
def test_a_disabled_or_deleted_skill_stays_readable_as_approved_for_the_agent_that_holds_it(
        admin, ada, s3, no_real_deploy, ending):
    """The deployed agent is not stopped (the approved-only rule refuses its next publish).
    Until then it reads the version it was published with."""
    _ada_id, member = ada
    record_id, agent_id = _held_skill(member, admin, s3)
    approved = _harness_reads(s3, agent_id)

    if ending == "disable":
        _act(admin, record_id, "disable")
    else:
        assert member.delete(f"/api/registry/records/{record_id}").status_code == 200

    assert _harness_reads(s3, agent_id) == approved
    refused = member.post(f"/api/agents/{agent_id}/redeploy", json={
        "name": "skill-reader", "method": "harness", "system_prompt": "p2",
        "skills": _spec(agent_id)["skills"]})
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == (
        "agent.skill_not_approved" if ending == "disable" else "agent.reference_missing")


# ── a skill under the unversioned prefix ─────────────────────────────────────────────


def _under_the_unversioned_prefix(s3: MemS3, name: str = NAME) -> tuple[str, str]:
    """An approved skill under the unversioned prefix: its files lie under `skills/<name>/` and
    its record names that prefix. `(record id, path)`."""
    record_id, path = skill_record(name)
    s3.objects[f"skills/{name}/SKILL.md"] = _md(REVIEWED, name).encode()
    s3.objects[f"skills/{name}/scripts/helper.py"] = b"print('reviewed')\n"
    return record_id, path


def _own(record_id: str, user_id: str) -> None:
    db = SessionLocal()
    try:
        db.get(RegistryRecord, record_id).created_by = user_id
        db.commit()
    finally:
        db.close()


def test_an_agent_that_names_the_unversioned_prefix_keeps_reading_what_is_there(
        admin, ada, s3, no_real_deploy):
    """Its spec names `skills/<name>/`, and its runtime reads that prefix until it is
    published again: nothing writes there."""
    ada_id, member = ada
    record_id, path = _under_the_unversioned_prefix(s3)
    _own(record_id, ada_id)
    db = SessionLocal()
    try:
        agent = Agent(workspace_id="default", name="old-reader", method="harness",
                      status="active", version="1",
                      spec={"name": "old-reader", "method": "harness", "system_prompt": "p",
                            "skills": [path]})
        db.add(agent)
        db.commit()
        agent_id = agent.id
    finally:
        db.close()
    approved = _harness_reads(s3, agent_id)
    assert set(approved) == {"SKILL.md", "scripts/helper.py"}

    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    assert res.status_code == 200, res.text
    assert _harness_reads(s3, agent_id) == approved

    inspected = member.post("/api/registry/skills/inspect", files={
        "file": (f"{NAME}.zip", _zip(UNREVIEWED, "print('unreviewed')\n"), "application/zip")})
    res = member.put(f"/api/registry/records/{record_id}",
                     json={"staging_id": inspected.json()["staging_id"]})
    assert res.status_code == 200, res.text
    assert _harness_reads(s3, agent_id) == approved


def test_an_approved_skill_under_the_unversioned_prefix_attaches_and_publishes_as_it_is(
        admin, ada, s3, no_real_deploy):
    """The record's own path is the approved version, and it is
    never written again."""
    _ada_id, member = ada
    _record_id, path = _under_the_unversioned_prefix(s3)
    assert _offered(member) == path
    agent_id = _create(member, "harness", path)
    assert _spec(agent_id)["skills"] == [path]
    _serving(agent_id)
    again = member.post(f"/api/agents/{agent_id}/redeploy", json={
        "name": "skill-reader", "method": "harness", "system_prompt": "p2", "skills": [path]})
    assert again.status_code == 202, again.text
    assert REVIEWED.encode() in _harness_reads(s3, agent_id)["SKILL.md"]


# ── the approval is of the content the administrator saw ─────────────────────────────


def test_an_approval_names_the_version_the_administrator_read(admin, ada, s3, no_real_deploy):
    """The administrator opens the record, the creator edits it and submits it again, the
    administrator presses "approve" on the page that is still open: refused — the record
    is another version now — and nothing an agent could attach was approved unseen."""
    _ada_id, member = ada
    record_id = _register(member)
    _act(member, record_id, "submit")
    seen = admin.get(f"/api/registry/records/{record_id}").json()["version"]

    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    _act(member, record_id, "submit")
    res = admin.post(f"/api/registry/records/{record_id}/action",
                     json={"action": "approve", "version": seen})

    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "registry.record_changed"
    assert body["detail"]["expected_version"] == seen
    assert _status(member, record_id) == "PENDING_APPROVAL"
    assert [row["name"] for row in member.get(
        "/api/registry/attachables", params={"refresh": True}).json()["skills"]] == []
    # read again, decide on what it is now
    now = admin.get(f"/api/registry/records/{record_id}").json()["version"]
    assert admin.post(f"/api/registry/records/{record_id}/action",
                      json={"action": "approve", "version": now}).status_code == 200


def test_a_content_write_that_lands_during_a_decision_is_not_approved_by_it(
        admin, ada, s3, no_real_deploy, monkeypatch):
    """The decision reads the row and then writes it; the driver opens no transaction for
    the read. An edit that commits in between (→ DRAFT, another version) must not come out
    APPROVED: the write carries the state it read."""
    from app.services import registry_local

    _ada_id, member = ada
    record_id = _register(member)
    _act(member, record_id, "submit")
    real_now, raced = registry_local._now, []

    def edit_lands_first():
        if not raced:  # between the decision's read and its write
            raced.append(True)
            edited = member.put(f"/api/registry/records/{record_id}",
                                json={"skill_md": _md(UNREVIEWED)})
            assert edited.status_code == 200, edited.text
        return real_now()

    seen = admin.get(f"/api/registry/records/{record_id}").json()["version"]
    monkeypatch.setattr(registry_local, "_now", edit_lands_first)
    res = admin.post(f"/api/registry/records/{record_id}/action",
                     json={"action": "approve", "version": seen})

    assert res.status_code == 409 and res.json()["code"] == "registry.record_changed", res.text
    assert _status(member, record_id) == "DRAFT"


@pytest.mark.parametrize("action", ["approve", "publish"])
def test_approving_a_skill_without_naming_the_version_that_was_read_is_refused(
        admin, ada, s3, no_real_deploy, action):
    """A stale page, a script: an approval that does not say what it
    read is not an approval of anything in particular."""
    _ada_id, member = ada
    record_id = _register(member)
    _act(member, record_id, "submit")
    res = admin.post(f"/api/registry/records/{record_id}/action", json={"action": action})
    assert res.status_code == 400, res.text
    assert res.json()["code"] == "registry.version_required"
    assert _status(member, record_id) == "PENDING_APPROVAL"


def test_a_content_write_overtaken_by_another_one_is_refused_and_leaves_nothing(
        admin, ada, s3, no_real_deploy, monkeypatch):
    """A re-import reads the record and
    then waits for its source — a server the member chose, for up to a minute. Meanwhile
    a harmless edit lands and is submitted, and the administrator opens the page. The
    re-import would land afterwards under the SAME version string as that edit (both
    compute it from the version they read), and the administrator's "approve, version
    1.1.0" would pass on a bundle nobody had read. So a content write is conditional on the
    record it read: the overtaken one is refused and its files are removed."""
    _ada_id, member = ada
    served = {"archive": _zip("first import"), "calls": 0}
    seen: dict[str, str] = {}
    record: dict[str, str] = {}

    def from_source(url, ref=None, subdir=None, token=None):
        served["calls"] += 1
        if served["calls"] >= 2:  # the re-import has read the record and waits for its source
            edited = member.put(f"/api/registry/records/{record['id']}",
                                json={"skill_md": _md(REVIEWED)})
            assert edited.status_code == 200, edited.text
            _act(member, record["id"], "submit")
            page = admin.get(f"/api/registry/records/{record['id']}").json()
            seen["version"] = page["version"]
            assert REVIEWED in str(page["descriptors"])
        bundle = si.bundle_from_zip(served["archive"])
        bundle.source = si.SkillSource(kind="git", url=url, ref=ref, subdir=subdir)
        return [bundle]

    monkeypatch.setattr(si, "bundles_from_git", from_source)
    inspected = member.post("/api/registry/skills/inspect", json={
        "source": {"kind": "git", "url": "https://github.com/example/skills"}})
    imported = member.post("/api/registry/skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    record["id"] = imported.json()["records"][0]["record"]["record_id"]
    served["archive"] = _zip(UNREVIEWED, "print('unreviewed')\n")

    res = member.post(f"/api/registry/records/{record['id']}/reimport")

    assert res.status_code == 409, res.text
    assert res.json()["code"] == "registry.record_changed"
    now = admin.get(f"/api/registry/records/{record['id']}").json()
    assert (now["status"], now["version"]) == ("PENDING_APPROVAL", seen["version"])
    assert REVIEWED in str(now["descriptors"]) and UNREVIEWED not in str(now["descriptors"])
    # nothing of the overtaken bundle is left in the bucket
    assert not [key for key, body in s3.objects.items() if b"unreviewed" in body]
    # and the administrator's decision is on the content the page showed
    decided = admin.post(f"/api/registry/records/{record['id']}/action",
                         json={"action": "approve", "version": seen["version"]})
    assert decided.status_code == 200, decided.text
    assert REVIEWED.encode() in s3.under(_offered(member))["SKILL.md"]


def test_two_edits_that_read_the_same_record_cannot_both_land(admin, ada, s3, no_real_deploy,
                                                               monkeypatch):
    """The same rule without a slow source: the second of two writes that read one state of
    the record is refused, whatever it is — an edit, a bundle replace."""
    _ada_id, member = ada
    record_id = _register(member)
    real_put, raced = s3.put_object, []

    def another_edit_lands_first(Bucket, Key, Body, **kw):  # noqa: N803
        if not raced:  # the first edit has read the record and is writing its files
            raced.append(True)
            other = member.put(f"/api/registry/records/{record_id}",
                               json={"skill_md": _md(REVIEWED + " — the other edit")})
            assert other.status_code == 200, other.text
        return real_put(Bucket=Bucket, Key=Key, Body=Body, **kw)

    monkeypatch.setattr(s3, "put_object", another_edit_lands_first)
    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})

    assert res.status_code == 409 and res.json()["code"] == "registry.record_changed", res.text
    definition = _definition(member, record_id)
    assert s3.under(definition["path"])["SKILL.md"] == _md(REVIEWED + " — the other edit").encode()
    assert not [key for key, body in s3.objects.items() if UNREVIEWED.encode() in body]


# ── a runtime canary keeps the skill versions its champion reads ─────────────────────


def test_a_canary_candidate_keeps_the_versions_the_champion_was_published_with(
        admin, ada, s3, no_real_deploy, monkeypatch):
    """The candidate is a new version of
    the SAME runtime and runs under the role the last publish derived, which may read the
    versions that publish pinned. Re-pinning the candidate to a version approved since
    would have it read a prefix its role is denied — the skill silently missing in the
    candidate and, after a promote, in production."""
    import app.optimization.canary_service as canary_service
    from app.core.errors import AppError
    from app.schemas.agent import AgentSpec
    from app.services import agent_iam

    _ada_id, member = ada
    record_id, agent_id = _held_skill(member, admin, s3)
    published = _spec(agent_id)
    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md("second edition")})
    _approve(member, admin, record_id)  # approved again: another version
    assert _offered(member) not in published["skills"]
    captured: list[AgentSpec] = []

    def start(agent, edited_spec, *a, **k):
        captured.append(edited_spec)
        raise AppError("test.stop", "captured", status_code=418)

    monkeypatch.setattr(canary_service, "start_canary", start)
    res = member.post("/api/runtime-canaries", json={
        "agent_id": agent_id, "candidate": {"system_prompt": "candidate prompt"}})
    assert captured, res.text

    assert captured[0].skills == published["skills"]
    ctx = agent_iam.role_context(ws_ctx({"artifacts_bucket": BUCKET}))
    granted = [resource
               for statement in agent_iam.policy_document(AgentSpec(**published), ctx)["Statement"]
               if statement.get("Sid") == "SkillBundleObjects"
               for resource in statement["Resource"]]
    for path in captured[0].skills:
        key = skill_path.in_bucket(path, BUCKET).key
        assert any(resource.endswith(f"{BUCKET}/{key}*") for resource in granted), (path, granted)

    # the approved-only rule holds for a canary too: a skill that left APPROVED is refused
    member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    captured.clear()
    refused = member.post("/api/runtime-canaries", json={
        "agent_id": agent_id, "candidate": {"system_prompt": "candidate prompt"}})
    assert refused.status_code == 422 and not captured, refused.text
    assert refused.json()["code"] == "agent.skill_not_approved"


# ── what the removal of a superseded version rests on ────────────────────────────────


def test_an_approved_record_leaves_that_state_only_by_being_disabled():
    """`registry_console._drop_superseded_version` deletes the version an edit replaced
    when the record was DRAFT, PENDING_APPROVAL or REJECTED, on this ground: a version is
    pinned into an agent only while its record is APPROVED, and a record leaves APPROVED
    only by a content write (which names another version) or by being disabled (final).
    A new way out of APPROVED that keeps the content — "withdraw the approval" — would
    make a once-approved, possibly pinned version deletable: change that function first."""
    from app.services.registry_local import TRANSITIONS

    leaves_approved = {target for target, sources in TRANSITIONS.items() if "APPROVED" in sources}
    assert leaves_approved == {"DEPRECATED"}
    assert not any("DEPRECATED" in sources for sources in TRANSITIONS.values())


def _version_keys(s3: MemS3) -> set[str]:
    """The version prefixes that hold files in the bucket."""
    return {"/".join(key.split("/")[:4]) + "/" for key in s3.objects
            if key.startswith(skill_path.VERSION_PREFIX)}


def test_an_edit_removes_the_version_it_replaces_only_when_that_one_was_never_approved(
        admin, ada, s3, no_real_deploy):
    """A draft that is edited leaves nothing behind. A version that was approved stays in
    the bucket when an edit replaces it, whether or not an agent is seen to hold it: the
    readers of an approved version are not all in the ledger (a publish that pinned it
    and has not committed, a version still serving)."""
    _ada_id, member = ada
    record_id = _register(member, "first draft")
    first = skill_prefix_of(member, record_id)
    for state in ("DRAFT", "PENDING_APPROVAL", "REJECTED"):
        if state != "DRAFT":
            _act(member, record_id, "submit")
        if state == "REJECTED":
            _act(admin, record_id, "reject")
        assert _status(member, record_id) == state
        before = skill_prefix_of(member, record_id)
        res = member.put(f"/api/registry/records/{record_id}",
                         json={"skill_md": _md(f"edited while {state}")})
        assert res.status_code == 200, res.text
        now = skill_prefix_of(member, record_id)
        assert now != before and _version_keys(s3) == {now}, state  # the replaced one is gone
    assert first not in _version_keys(s3)

    _approve(member, admin, record_id)
    approved = skill_prefix_of(member, record_id)
    kept = {key: body for key, body in s3.objects.items() if key.startswith(approved)}
    res = member.put(f"/api/registry/records/{record_id}", json={"skill_md": _md(UNREVIEWED)})
    assert res.status_code == 200, res.text
    draft = skill_prefix_of(member, record_id)
    assert _version_keys(s3) == {approved, draft}  # no agent holds it, and it stays
    assert {key: body for key, body in s3.objects.items() if key.startswith(approved)} == kept


def skill_prefix_of(member, record_id: str) -> str:
    return skill_path.in_bucket(_definition(member, record_id)["path"], BUCKET).key
