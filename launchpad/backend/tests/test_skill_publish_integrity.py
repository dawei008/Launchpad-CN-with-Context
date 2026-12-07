"""Skill record write integrity.

* ``upload_skill_bundle`` (the platform sample): every consumer downloads the whole
  prefix, so a write over an existing prefix would keep the keys the bundle no longer
  ships — a stale file would survive a refresh and ship. A refresh is a version of its
  own (``skills/_v/<id>/<name>/``): nothing written before it is under it, and the
  unversioned prefix is left as it is for the agents that read it.
* ``register_skill_bundle``: an upload before ``upsert_record`` (create-if-
  absent, ``created=False`` on a same-name row) would overwrite the prefix of a record
  created between the name check and the upsert, and hand that record back. The record
  is claimed first (``created=False`` → 409 ``registry.name_exists``, nothing uploaded)
  and the platform sample's name is reserved (409 ``registry.sample_name_reserved``).

Real LocalRegistryBackend on the hermetic ledger, an in-memory S3 — no AWS.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.schemas import skill_path
from app.services import aws_clients, registry_console
from app.services import skill_ingest as si
from tests import test_visibility as tv
from tests.conftest import set_default_resources, ws_ctx

app, admin, ada = tv.app, tv.admin, tv.ada



class MemS3:
    """The S3 calls the registry console makes, over an in-memory key → bytes map."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.refuse: set[str] = set()

    def upload_file(self, src, bucket, key):
        with open(src, "rb") as fh:
            self.objects[key] = fh.read()

    def put_object(self, Bucket, Key, Body, **kw):  # noqa: N803 — boto kwargs
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.encode()

    def get_paginator(self, op):
        assert op == "list_objects_v2"
        store = self

        class _P:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                keys = sorted(k for k in store.objects if k.startswith(Prefix))
                yield {"Contents": [{"Key": k} for k in keys]}

        return _P()

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803
        errors = []
        for obj in Delete.get("Objects", []):
            if obj["Key"] in self.refuse:
                errors.append({"Key": obj["Key"], "Code": "AccessDenied"})
            else:
                self.objects.pop(obj["Key"], None)
        return {"Errors": errors}

    def under(self, prefix: str) -> dict[str, bytes]:
        return {k: v for k, v in self.objects.items() if k.startswith(prefix)}


@pytest.fixture
def s3(monkeypatch) -> MemS3:
    fake = MemS3()
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: fake)
    set_default_resources({"artifacts_bucket": "bkt"})
    return fake


# ─── a platform write is a complete bundle with no stale key ─────────────


def _version(path: str, name: str) -> str:
    skill = skill_path.in_bucket(path, "bkt")
    assert skill.name == name and skill.version
    return skill.key


def test_a_sample_refresh_is_a_version_of_its_own_and_leaves_the_earlier_prefix_alone(s3):
    ws = ws_ctx({"artifacts_bucket": "bkt"})
    name = registry_console.SKILL_NAME
    earlier = {f"skills/{name}/scripts/old_release_helper.py": b"stale",
               f"skills/{name}/SKILL.md": b"old",
               "skills/other-skill/SKILL.md": b"untouched"}  # and a sibling prefix
    s3.objects.update(earlier)
    out = registry_console.upload_skill_bundle(ws)
    assert s3.objects == earlier  # nothing is written until a record is about to name it
    out["upload"]()
    prefix = _version(out["definition"]["path"], name)
    assert set(s3.under(prefix)) == {f"{prefix}{rel}" for rel in out["definition"]["files"]}
    assert "SKILL.md" in out["definition"]["files"]
    assert {k: v for k, v in s3.objects.items() if not k.startswith(prefix)} == earlier
    # two refreshes never share a prefix
    assert registry_console.upload_skill_bundle(ws)["definition"]["path"] != \
        out["definition"]["path"]


def test_a_sample_upload_that_fails_half_way_leaves_no_version_behind(s3, monkeypatch):
    ws = ws_ctx({"artifacts_bucket": "bkt"})
    real, calls = s3.upload_file, []

    def second_fails(src, bucket, key):
        calls.append(key)
        if len(calls) == 2:
            raise RuntimeError("S3 down mid-upload")
        real(src, bucket, key)

    monkeypatch.setattr(s3, "upload_file", second_fails)
    out = registry_console.upload_skill_bundle(ws)
    assert len(out["definition"]["files"]) >= 2
    with pytest.raises(RuntimeError):
        out["upload"]()
    assert s3.objects == {}


# ─── register claims the name before any upload ──────────────────────────


@pytest.fixture
def local_registry():
    from app.services import registry_backend
    from app.services.registry_local import LocalRegistryBackend

    registry_backend.set_backend(LocalRegistryBackend())
    return registry_backend.get_backend()


def _bundle(name: str) -> si.SkillBundle:
    return si.bundle_from_inline(f"---\nname: {name}\ndescription: d\n---\n# member bytes\n")


def test_a_record_created_between_the_name_check_and_the_claim_is_a_409(
    s3, monkeypatch, local_registry
):
    """Race: ``_require_new_name`` passes, then a platform row with the same name appears
    (a defaults sync) before ``upsert_record`` — the member gets 409 ``registry.name_exists``,
    the other record's prefix is untouched and its row is not handed back."""
    from app.services import registry_backend

    ws = ws_ctx({"artifacts_bucket": "bkt"})
    backend = local_registry
    platform_md = b"---\nname: shared-name\n---\n# platform bytes\n"
    s3.objects["skills/shared-name/SKILL.md"] = platform_md
    real_check = registry_console._require_new_name
    holder: dict[str, Any] = {}

    def check_then_race(be, w, name, kind):
        real_check(be, w, name, kind)
        holder["rec"], _ = backend.upsert_record(  # the concurrent platform write
            w, name=name, description="platform", descriptor_type="AGENT_SKILLS",
            descriptors=registry_backend.build_skills_descriptors(
                skill_md=platform_md.decode(), definition={"name": name}),
        )

    monkeypatch.setattr(registry_console, "_require_new_name", check_then_race)
    bundle = _bundle("shared-name")
    try:
        with pytest.raises(registry_console.AppError) as exc:
            registry_console.register_skill_bundle(bundle, ws)
    finally:
        bundle.close()
    assert (exc.value.status_code, exc.value.code) == (409, "registry.name_exists")
    assert s3.under("skills/shared-name/") == {"skills/shared-name/SKILL.md": platform_md}
    kept = backend.get_record(ws, holder["rec"]["recordId"])
    assert kept["description"] == "platform"


def test_register_refuses_the_platform_sample_name(s3, admin, ada):
    """The sample skill's name is the defaults sync's: an ordinary register (paste or
    import, member or administrator) is refused before any lookup or upload."""
    _ada_id, ada_client = ada
    name = registry_console.SKILL_NAME
    for client in (ada_client, admin):
        res = client.post("/api/registry/records", json={
            "type": "AGENT_SKILLS", "name": name, "description": "d",
            "skill_md": f"---\nname: {name}\n---\n# mine\n",
        })
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "registry.sample_name_reserved"
    assert s3.under(f"skills/{name}/") == {}
    assert registry_console.sample_skill_records(
        registry_console._backend(), ws_ctx({"artifacts_bucket": "bkt"})) == []


def test_a_failed_upload_after_the_claim_drops_the_record_and_its_objects(
    s3, monkeypatch, local_registry
):
    ws = ws_ctx({"artifacts_bucket": "bkt"})

    def half_upload(bundle, bucket, prefix, s3_client, *, uploaded):
        s3.objects[f"{prefix}SKILL.md"] = b"partial"
        uploaded.append(f"{prefix}SKILL.md")
        raise RuntimeError("S3 down mid-upload")

    monkeypatch.setattr(registry_console, "upload_bundle_files", half_upload)
    bundle = _bundle("half-skill")
    try:
        with pytest.raises(RuntimeError):
            registry_console.register_skill_bundle(bundle, ws)
    finally:
        bundle.close()
    assert s3.objects == {}
    assert local_registry.find_record(ws, "half-skill", "AGENT_SKILLS") is None


# ─── a new record never inherits a deleted same-name record's residue ─────


def test_a_new_record_does_not_write_where_an_earlier_record_of_the_name_wrote(
        s3, local_registry):
    """A refused delete of an earlier same-name record leaves ``scripts/old.py`` under
    ``skills/<name>/``, and every deploy downloads a whole prefix: a new record written
    there would ship it. The new record's files are a version of their own: the residue
    is not under it, and it is not touched either — an agent may still hold the files of
    the record that was deleted (``delete_skill_objects`` kept them for it)."""
    ws = ws_ctx({"artifacts_bucket": "bkt"})
    earlier = {"skills/reused/scripts/old.py": b"residue of a deleted record",
               "skills/reused/SKILL.md": b"old bytes",
               "skills/reused-two/SKILL.md": b"a sibling prefix"}
    s3.objects.update(earlier)
    bundle = _bundle("reused")
    try:
        record = registry_console.register_skill_bundle(bundle, ws)
    finally:
        bundle.close()
    prefix = registry_console.skill_prefix(record)
    assert prefix == _version(f"s3://bkt/{prefix}", "reused")
    assert set(s3.under(prefix)) == {f"{prefix}SKILL.md"}
    assert {k: v for k, v in s3.objects.items() if not k.startswith(prefix)} == earlier
    assert record["name"] == "reused"
