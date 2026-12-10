# ruff: noqa: F811  — pytest fixtures are imported by name from the sibling suites
"""Fault probes at the storage seams no lifecycle graph edge reaches (testing.md
§6.9): the registry skill-record sweep (`skills/<name>/` per-key `delete_object`) and the S3
`DeleteObjects` partial-failure body on the memory store purge. Each probe serves ONE recorded /
pinned shape at the seam and judges the outcome against the contract sentence it cites; a probe
that fails is a finding (registered + strict pin), never a weaker oracle.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import aws_clients
from tests.conftest import set_default_resources
from tests.graph import faults
from tests.graph.test_graph_crossgraph import mem_fakes  # noqa: F401 — fixture by name
from tests.skill_records import SkillBucketS3, unversioned, version_prefix
from tests.test_memory_selfhosted import T0
from tests.test_visibility import ada, admin, app, bob  # noqa: F401 — fixtures by name

# ---------------------------------------------------------------------------
# registry skill-record delete — the `skills/<name>/` sweep
# ---------------------------------------------------------------------------


class RefusingRegistryS3(SkillBucketS3):
    """The registry test fake whose `DeleteObjects` raises the shape (the shared deleter
    `s3_sweep.delete_keys` batches through it)."""

    def __init__(self, exc: BaseException, existing=None) -> None:
        super().__init__(existing)
        self.exc = exc
        self.attempts: list[str] = []

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803 — boto kwargs
        self.attempts.extend(o["Key"] for o in Delete.get("Objects", []))
        raise self.exc


def _register_skill(client, fake, monkeypatch) -> tuple[str, str]:
    set_default_resources({"artifacts_bucket": "bkt", "registry_id": "local-default"})
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: fake)
    name = f"fault-skill-{uuid.uuid4().hex[:6]}"
    res = client.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": name, "skill_md": f"---\nname: {name}\n---\n# {name}",
    })
    assert res.status_code == 201, res.text
    assert unversioned(fake.uploaded) == [f"skills/{name}/SKILL.md"]
    return name, res.json()["record_id"]


@pytest.mark.parametrize("shape_name", ["s3_access_denied", "s3_slow_down", "s3_internal_error"])
def test_registry_skill_sweep_reports_a_refused_object_delete(client, monkeypatch, shape_name):
    """api.md "Deleting a skill record removes its files" /
    registry-backend.md `delete_record`: the sweep is best-effort — "`objects.error` on an S3
    failure, the delete still 200". A `DeleteObjects` the shape refuses answers
    `objects_deleted: false` with a REDACTED `error` (type, code, operation — never the S3
    message), never `objects_deleted: true` while the file is still there:
    `skill_ingest._delete_keys` must not swallow a per-key exception."""
    shape = faults.SHAPES[shape_name]
    exc = shape.exception("DeleteObjects")
    fake = RefusingRegistryS3(exc)
    name, record_id = _register_skill(client, fake, monkeypatch)
    res = client.delete(f"/api/registry/records/{record_id}")
    assert res.status_code == 200 and res.json()["deleted"] is True, res.text
    assert fake.attempts == fake.uploaded, fake.attempts  # the sweep did try
    assert fake.uploaded[0] not in fake.deleted
    objects = res.json()["objects"]
    assert objects["objects_deleted"] is False, (
        "the sweep reported the object deleted although the delete was refused", objects)
    assert objects["error"] == f"ClientError: {shape.code} (DeleteObjects)", objects
    assert shape.message not in res.text  # api.md "Errors": no AWS message leaves the hub
    assert client.get(f"/api/registry/records/{record_id}").status_code == 404


def test_registry_skill_sweep_reports_a_key_refused_inside_a_200(client, monkeypatch):
    """The `DeleteObjects` partial-failure body (200 + `Errors[]`) on the
    registry sweep — the refused key is residue the response names (`objects_deleted: false`,
    `error` = the sweep summary with the S3 CODE only), the row is gone either way."""
    fake = SkillBucketS3()
    name, record_id = _register_skill(client, fake, monkeypatch)
    shape = faults.SHAPES["s3_delete_partial"]
    seen: list[list[str]] = []

    def delete_objects(Bucket, Delete, **kw):  # noqa: N803 — boto kwargs
        keys = [o["Key"] for o in Delete.get("Objects", [])]
        seen.append(keys)
        return shape.partial_delete([""] + keys)  # every REAL key refused

    monkeypatch.setattr(fake, "delete_objects", delete_objects)
    res = client.delete(f"/api/registry/records/{record_id}")
    assert res.status_code == 200 and res.json()["deleted"] is True, res.text
    assert seen == [fake.uploaded], seen
    objects = res.json()["objects"]
    assert objects == {"objects_deleted": False, "prefix": version_prefix(fake.uploaded),
                       "error": "1 of 1 objects refused (AccessDenied)"}, objects
    assert "Access Denied" not in res.text


# ---------------------------------------------------------------------------
# S3 DeleteObjects partial failure — the memory store purge
# ---------------------------------------------------------------------------


class PartialDeleteS3:
    """`FakeS3` whose `delete_objects` answers the partial-failure body: the first key goes,
    the rest stay (S3 answers 200 with `Errors[]` for the keys it refused)."""

    def __init__(self, inner: Any, shape: faults.Shape) -> None:
        self.inner, self.shape, self.calls = inner, shape, 0

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if name != "delete_objects":
            return attr

        def delete_objects(*, Bucket, Delete, **kw):  # noqa: N803 — boto kwargs
            self.calls += 1
            keys = [o["Key"] for o in Delete.get("Objects", [])]
            if keys:
                attr(Bucket=Bucket, Delete={"Objects": [{"Key": keys[0]}]})
            return self.shape.partial_delete(keys)

        return delete_objects


def test_memory_store_purge_reports_a_partial_delete_objects_failure(admin, mem_fakes, caplog):
    """memory-backend.md: the store delete is complete
    once the ledger row is gone and the storage purge is best-effort — but best-effort has to
    SEE a refused key: a `DeleteObjects` 200 whose `Errors[]` names keys that stayed is
    `cleanup.s3 = skipped` with one redacted `cleanup_warnings` line (`S3SweepResidue`: counts
    and S3 codes, never a key or the S3 message) and one WARNING log line; the index purge
    still runs. `_purge_s3_prefix` reads the answer of every `delete_objects`
    call."""
    fakes = mem_fakes
    res = admin.post("/api/memory/resources", json={"name": f"g_purge_{uuid.uuid4().hex[:6]}"})
    assert res.status_code == 201, res.text
    sid = res.json()["id"]
    from tests.test_memory_selfhosted import SUBSTRATE

    prefix = f"{SUBSTRATE['memory_prefix']}/{sid}/"
    bucket = SUBSTRATE["memory_bucket"]
    keys = [f"{prefix}events/{i}.json" for i in range(3)]
    for k in keys:
        fakes["s3"].put_object(Bucket=bucket, Key=k, Body=b"{}")
    partial = PartialDeleteS3(fakes["s3"], faults.SHAPES["s3_delete_partial"])
    from app.services import memory_backend
    from app.services.memory_selfhosted import SelfHostedMemoryBackend
    from tests.memory_fakes import FakeSQS

    memory_backend.set_backend(SelfHostedMemoryBackend(
        s3=partial, opensearch=fakes["opensearch"], sqs=FakeSQS(), embedder=fakes["embedder"],
        clock=lambda: T0))
    with caplog.at_level("WARNING", logger="launchpad.memory"):
        res = admin.delete(f"/api/memory/resources/{sid}")
    assert res.status_code == 200, res.text
    assert res.json() == {
        "id": sid, "deleted": True, "cleanup": {"s3": "skipped", "index": "ok"},
        "cleanup_warnings": ["s3: S3SweepResidue: 2 of 3 objects refused (AccessDenied ×2)"],
    }, res.text
    assert partial.calls == 1
    left = sorted(k for (b, k) in fakes["s3"].objects if k.startswith(prefix))
    assert left == keys[1:], left  # the residue S3 named is exactly what the warning counts
    assert "Access Denied" not in res.text and "Access Denied" not in caplog.text
    assert not any(k in res.text for k in keys), "no key in the response"
    assert sum(1 for r in caplog.records if r.levelname == "WARNING" and sid in r.getMessage()) == 1
    assert admin.get(f"/api/memory/resources/{sid}").status_code == 404
