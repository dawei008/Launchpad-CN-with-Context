"""`DELETE /api/registry/records/{id}` on an AGENT_SKILLS record sweeps the
record's whole prefix in the artifacts bucket (the version its last content write
uploaded, `skills/_v/<id>/<name>/`, or the unversioned prefix `skills/<name>/`)
after the row delete — the current objects (a
versioned bucket keeps noncurrent versions for its lifecycle rules) — but ONLY when no
other record or live agent references the prefix;
the sweep is best-effort and refuses nothing. Contract: registry-backend.md, api.md
Console Registry API."""
from __future__ import annotations

import uuid

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from app.schemas import skill_path
from app.services import aws_clients, registry_console
from tests.conftest import set_default_resources, ws_ctx
from tests.test_registry_manage import FakeS3 as RegistryFakeS3


def _skill(client, name: str) -> str:
    res = client.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": name, "skill_md": f"---\nname: {name}\n---\n# {name}",
    })
    assert res.status_code == 201, res.text
    return res.json()["record_id"]


def _prefix(fake: RegistryFakeS3, name: str) -> str:
    """The version prefix the registration of `name` uploaded to."""
    (key,) = fake.uploaded
    skill = skill_path.parse(f"s3://bkt/{key[:-len('SKILL.md')]}")
    assert skill.name == name and skill.version
    return skill.key


def _fake(monkeypatch) -> RegistryFakeS3:
    set_default_resources({"artifacts_bucket": "bkt", "registry_id": "local-default"})
    fake = RegistryFakeS3()
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: fake)
    return fake


def test_delete_sweeps_the_prefix_when_nothing_else_references_it(client, monkeypatch):
    fake = _fake(monkeypatch)
    name = f"sweep-{uuid.uuid4().hex[:6]}"
    rid = _skill(client, name)
    prefix = _prefix(fake, name)

    res = client.delete(f"/api/registry/records/{rid}")

    assert res.status_code == 200, res.text
    assert res.json()["objects"] == {"objects_deleted": True, "prefix": prefix}
    assert fake.deleted == [f"{prefix}SKILL.md"]
    assert client.get(f"/api/registry/records/{rid}").status_code == 404


def test_delete_keeps_the_prefix_while_a_live_agent_mounts_it(client, monkeypatch):
    """`spec.skills` lists the prefix as an s3 URI (the deployer's shape) — the objects stay
    and the response names the holder; the row is still deleted."""
    fake = _fake(monkeypatch)
    name = f"held-{uuid.uuid4().hex[:6]}"
    rid = _skill(client, name)
    prefix = _prefix(fake, name)
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=f"reader-{name}",
                      method="zip_runtime", status="active",
                      spec={"name": f"reader-{name}", "skills": [f"s3://bkt/{prefix}"]})
        db.add(agent)
        db.commit()
        agent_id = agent.id
    finally:
        db.close()

    res = client.delete(f"/api/registry/records/{rid}")

    assert res.status_code == 200, res.text
    body = res.json()["objects"]
    assert body["objects_deleted"] is False and body["prefix"] == prefix
    assert body["kept_for"] == [{"kind": "agent", "id": agent_id, "name": f"reader-{name}"}]
    assert fake.deleted == []
    assert client.get(f"/api/registry/records/{rid}").status_code == 404


def test_every_uri_shape_the_deployer_accepts_holds_the_prefix(client, monkeypatch):
    """`s3://bkt/<prefix>` without its trailing slash, the bare prefix
    with and without it all reference the prefix — the holder match normalises both sides
    once."""
    for shape in ("s3://bkt/{n}", "{n}", "{n}/", "s3://bkt/{n}/"):
        fake = _fake(monkeypatch)
        name = f"shape-{uuid.uuid4().hex[:6]}"
        rid = _skill(client, name)
        held = _prefix(fake, name).rstrip("/")
        db = SessionLocal()
        try:
            db.add(Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=f"holder-{name}",
                         method="zip_runtime", status="active",
                         spec={"skills": [shape.format(n=held)]}))
            db.commit()
        finally:
            db.close()
        res = client.delete(f"/api/registry/records/{rid}")
        assert res.status_code == 200, res.text
        body = res.json()["objects"]
        assert body["objects_deleted"] is False, (shape, body)
        assert body["kept_for"][0]["name"] == f"holder-{name}", (shape, body)
        assert fake.deleted == [], shape
    # and a reference to a DIFFERENT skill never holds it
    fake = _fake(monkeypatch)
    name = f"other-{uuid.uuid4().hex[:6]}"
    rid = _skill(client, name)
    prefix = _prefix(fake, name)
    db = SessionLocal()
    try:
        db.add(Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=f"nothold-{name}",
                     method="zip_runtime", status="active",
                     # another skill, another version of this one, the unversioned prefix
                     spec={"skills": [f"s3://bkt/{prefix.rstrip('/')}-2",
                                      f"s3://bkt/skills/_v/{'0' * 16}/{name}/",
                                      f"s3://bkt/skills/{name}/"]}))
        db.commit()
    finally:
        db.close()
    out = client.delete(f"/api/registry/records/{rid}").json()["objects"]
    assert out["objects_deleted"] is True
    assert fake.deleted == [f"{prefix}SKILL.md"]


def test_a_deleted_agents_reference_does_not_hold_the_prefix(client, monkeypatch):
    fake = _fake(monkeypatch)
    name = f"freed-{uuid.uuid4().hex[:6]}"
    rid = _skill(client, name)
    prefix = _prefix(fake, name)
    db = SessionLocal()
    try:
        db.add(Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=f"gone-{name}", method="zip_runtime",
                     status="deleted", spec={"skills": [prefix]}))
        db.commit()
    finally:
        db.close()
    res = client.delete(f"/api/registry/records/{rid}")
    assert res.status_code == 200 and res.json()["objects"]["objects_deleted"] is True
    assert fake.deleted == [f"{prefix}SKILL.md"]


def test_an_mcp_record_delete_sweeps_nothing(client, monkeypatch):
    fake = _fake(monkeypatch)
    res = client.post("/api/registry/records", json={
        "type": "MCP", "name": f"mcp-{uuid.uuid4().hex[:6]}",
        "endpoint": "https://mcp.example.internal/mcp",
    })
    if res.status_code != 201:  # the MCP create needs more than this test stages: unit-level
        rec = {"descriptorType": "MCP", "name": "x", "recordId": "r"}
        assert registry_console.skill_prefix(rec) is None
        assert registry_console.delete_skill_objects(ws_ctx(), rec) == {
            "objects_deleted": False, "prefix": None}
        return
    rid = res.json()["record_id"]
    out = client.delete(f"/api/registry/records/{rid}")
    assert out.status_code == 200 and "objects" not in out.json()  # non-skill: nothing swept
    assert fake.deleted == []


def test_a_prefix_outside_skills_is_never_a_target():
    """A definition path that is not exactly one record's bundle prefix — `skills/<name>/`
    or one version, `skills/_v/<id>/<name>/` — yields no prefix, so the sweep cannot touch
    it: not another prefix of the bucket, not `skills/` itself, and not a prefix that holds
    every version, or every version of a name."""
    import json

    for path in ("s3://bkt/other-skills/hr/1.0.0-abc/", "s3://bkt/agents/x/", "s3://bkt/skills/",
                 "s3://bkt/skills/_v/", "s3://bkt/skills/_v/0123456789abcdef/",
                 "s3://bkt/skills/_v/writer/", "s3://bkt/skills/writer/scripts/",
                 "s3://bkt/agent-skills/0123abcd/writer/", "s3://bkt/skills/*/"):
        rec = {"descriptorType": "AGENT_SKILLS", "name": "hr", "recordId": "r",
               "descriptors": {"agentSkills": {"skillDefinition": {
                   "inlineContent": json.dumps({"path": path})}}}}
        assert registry_console.skill_prefix(rec) is None, path
    rec = {"descriptorType": "AGENT_SKILLS", "name": "writer", "recordId": "r",
           "descriptors": {"agentSkills": {"skillDefinition": {
               "inlineContent": json.dumps({"path": "s3://bkt/skills/writer/"})}}}}
    assert registry_console.skill_prefix(rec) == "skills/writer/"
    rec["descriptors"]["agentSkills"]["skillDefinition"]["inlineContent"] = json.dumps(
        {"path": "s3://bkt/skills/_v/0123456789abcdef/writer/"})
    assert registry_console.skill_prefix(rec) == "skills/_v/0123456789abcdef/writer/"
    # a record without a readable path: the name's unversioned prefix
    assert registry_console.skill_prefix({"descriptorType": "AGENT_SKILLS", "name": "writer"}) \
        == "skills/writer/"
    assert registry_console.skill_prefix({"descriptorType": "AGENT_SKILLS", "name": "*"}) is None


def test_an_s3_failure_is_reported_not_raised(client, monkeypatch):
    fake = _fake(monkeypatch)
    name = f"flaky-{uuid.uuid4().hex[:6]}"
    rid = _skill(client, name)

    def boom(*a, **k):
        raise RuntimeError("s3 down")

    monkeypatch.setattr(registry_console, "_delete_prefix", boom)
    res = client.delete(f"/api/registry/records/{rid}")
    assert res.status_code == 200, res.text
    body = res.json()["objects"]
    assert body["objects_deleted"] is False and body["error"].startswith("RuntimeError")
    assert client.get(f"/api/registry/records/{rid}").status_code == 404
    assert fake.deleted == []
