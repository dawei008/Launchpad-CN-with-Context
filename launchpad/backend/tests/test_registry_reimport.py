"""Reimport pipeline: re-acquire a git/url-sourced skill, upload it as a new version of
the record's bundle (a prefix of its own — the one the record named is left as it is), and
update the record with a bumped recordVersion and a refreshed imported_at. S3 is a fake;
the registry is the real local backend on the test ledger; no live AWS calls."""


import pytest

import app.routers.registry as registry_router
import app.services.registry_console as console_mod
from app.core.errors import AppError
from app.schemas import skill_path
from app.services import registry_backend as reg
from app.services import skill_ingest as si
from tests.conftest import ws_ctx
from tests.skill_records import (
    SKILL_MD,
    SkillBucketS3,
    advance,
    definition_from,
    multifile_zip,
    registry_on,
)

WS = ws_ctx({"artifacts_bucket": "bkt"})


def _seed(backend, source, *, status="DRAFT", version="1.0.0-skill",
         name="meeting-summarizer") -> str:
    definition = {
        "name": name,
        "description": "old",
        "version": "0.1.0",
        "path": f"s3://bkt/skills/{name}/",
        "files": ["SKILL.md"],
        "source": source,
    }
    record, _ = backend.upsert_record(
        WS, name=name, description="old desc", descriptor_type="AGENT_SKILLS",
        descriptors=reg.build_skills_descriptors(skill_md="# old", definition=definition),
        record_version=version,
    )
    rid = record["recordId"]
    advance(backend, WS, rid, status)
    return rid


# ---------- happy paths ----------

def test_reimport_git_source_writes_a_new_version_and_bumps(monkeypatch):
    src = {"kind": "git", "url": "https://github.com/org/skills", "ref": "main",
           "subdir": "skills/meeting-summarizer"}
    fake = SkillBucketS3(existing=[
        "skills/meeting-summarizer/OLD.md",      # removed at source — not in the new version
        "skills/meeting-summarizer/SKILL.md",
    ])
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, src, status="DRAFT", version="1.0.0-skill")

    def fake_bundles_from_git(url, ref=None, subdir=None, token=None):
        assert (url, ref, subdir) == (src["url"], "main", src["subdir"])
        assert token is None  # no token was persisted on the record
        b = si.bundle_from_zip(multifile_zip())
        b.source = si.SkillSource(kind="git", url=url, ref=ref, subdir=subdir)
        return [b]

    monkeypatch.setattr(si, "bundles_from_git", fake_bundles_from_git)

    out = console_mod.reimport_skill(WS, rid)
    assert out["status"] == "DRAFT"

    # the re-acquired bundle is a version of its own; the prefix the record named — a
    # unversioned one here — is neither written to nor deleted (agents may read it)
    new = skill_path.in_bucket(definition_from(out)["path"], "bkt")
    assert new.name == "meeting-summarizer" and new.version
    assert fake.ops == [("upload", f"{new.key}{rel}")
                        for rel in ("SKILL.md", "references/doc.md", "scripts/helper.py")]

    assert out["recordVersion"] == "1.1.0-skill"  # minor bump
    definition = definition_from(out)
    assert definition["name"] == "meeting-summarizer"  # record name kept
    assert definition["source"]["kind"] == "git"
    assert definition["source"]["imported_at"].endswith("Z")  # refreshed
    assert definition["files"] == ["SKILL.md", "references/doc.md", "scripts/helper.py"]


def test_reimport_git_keeps_name_when_frontmatter_renamed(monkeypatch):
    src = {"kind": "git", "url": "https://github.com/org/skills", "subdir": "skills/x"}
    fake = SkillBucketS3(existing=["skills/registered-name/SKILL.md"])
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, src, name="registered-name")

    def fake_bundles_from_git(url, ref=None, subdir=None, token=None):
        # frontmatter now says a different name — the record's name must win
        b = si.bundle_from_inline(SKILL_MD)  # name: meeting-summarizer
        b.source = si.SkillSource(kind="git", url=url, subdir=subdir)
        return [b]

    monkeypatch.setattr(si, "bundles_from_git", fake_bundles_from_git)
    out = console_mod.reimport_skill(WS, rid)
    assert out["name"] == "registered-name"
    new = skill_path.in_bucket(definition_from(out)["path"], "bkt")
    assert new.name == "registered-name" and new.version
    assert fake.ops == [("upload", f"{new.key}SKILL.md")]
    assert definition_from(out)["name"] == "registered-name"


def test_reimport_url_source_happy_path(monkeypatch):
    fake = SkillBucketS3(existing=["skills/meeting-summarizer/SKILL.md"])
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, {"kind": "url", "url": "https://example.com/pack.zip"},
               version="2.4.0-skill")

    def fake_bundle_from_url(url):
        b = si.bundle_from_zip(multifile_zip())
        b.source = si.SkillSource(kind="url", url=url)
        return b

    monkeypatch.setattr(si, "bundle_from_url", fake_bundle_from_url)
    out = console_mod.reimport_skill(WS, rid)
    assert out["status"] == "DRAFT"
    assert out["recordVersion"] == "2.5.0-skill"  # minor bump off 2.4.0-skill
    assert definition_from(out)["source"]["kind"] == "url"


# ---------- rejections ----------

@pytest.mark.parametrize("kind", ["inline", "zip"])
def test_reimport_non_retrievable_source_400(monkeypatch, kind):
    fake = SkillBucketS3()
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, {"kind": kind})
    with pytest.raises(AppError) as exc:
        console_mod.reimport_skill(WS, rid)
    assert exc.value.status_code == 400
    assert exc.value.code == "registry.not_reimportable"
    assert fake.ops == []  # nothing touched in S3


def test_reimport_deprecated_record_400(monkeypatch):
    fake = SkillBucketS3()
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, {"kind": "git", "url": "https://github.com/o/r"},
               status="DEPRECATED")
    with pytest.raises(AppError) as exc:
        console_mod.reimport_skill(WS, rid)
    assert exc.value.status_code == 400
    assert exc.value.code == "registry.not_reimportable"
    assert fake.ops == []


def test_reimport_zero_bundle_git_4xx(monkeypatch):
    fake = SkillBucketS3()
    backend = registry_on(monkeypatch, fake)
    rid = _seed(backend, {"kind": "git", "url": "https://github.com/o/r", "subdir": "skills/x"})
    monkeypatch.setattr(si, "bundles_from_git", lambda url, ref=None, subdir=None, token=None: [])
    with pytest.raises(AppError) as exc:
        console_mod.reimport_skill(WS, rid)
    assert 400 <= exc.value.status_code < 500
    assert fake.ops == []  # a failed re-acquire never touches S3


# ---------- router wiring ----------

def test_reimport_endpoint_returns_record(client, monkeypatch):
    # the creator-or-admin gate reads the record first; this test pins the
    # response projection only, so it is bypassed here (tests/test_mutation_ownership.py)
    monkeypatch.setattr(registry_router, "_require_record_mutable", lambda *a, **k: {})
    monkeypatch.setattr(
        registry_router.console, "reimport_skill",
        lambda _ws, rid: {"recordId": rid, "name": "s", "descriptorType": "AGENT_SKILLS",
                     "status": "DRAFT", "recordVersion": "1.1.0"},
    )
    res = client.post("/api/registry/records/r1/reimport")
    assert res.status_code == 200
    body = res.json()
    assert body["record_id"] == "r1"
    assert body["version"] == "1.1.0"
    assert body["status"] == "DRAFT"


def test_reimport_endpoint_surfaces_not_reimportable(client, monkeypatch):
    def boom(_ws, rid):
        raise AppError("registry.not_reimportable", "inline record", status_code=400)

    monkeypatch.setattr(registry_router, "_require_record_mutable", lambda *a, **k: {})
    monkeypatch.setattr(registry_router.console, "reimport_skill", boom)
    res = client.post("/api/registry/records/r1/reimport")
    assert res.status_code == 400
    assert res.json()["code"] == "registry.not_reimportable"
