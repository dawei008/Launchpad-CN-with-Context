"""Registry skill records and the skills bucket, for the tests that need them.

`skill_record` writes a record in a given state, for a test whose subject is something else.

An agent attaches only APPROVED Registry skills (`method_validation.require_approved_skills`,
`tests/test_skill_approved_only.py` walks the rule through the routes): a test that puts a
`skills/<name>/` path into a spec through a route needs the record it stands for.
"""

import io
import json
import re
import zipfile

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import RegistryRecord
from app.services import aws_clients
from app.services.registry_backend import build_skills_descriptors, set_backend
from app.services.registry_local import LocalRegistryBackend

BUCKET = "launchpad-artifacts-test"  # the suite workspace's artifacts bucket (conftest)


def skill_record(name: str, status: str = "APPROVED", *, bucket: str = BUCKET,
                 workspace_id: str = DEFAULT_WORKSPACE_ID) -> tuple[str, str]:
    """Write the record of skill `name` in `status`: `(record id, the path it attaches as)`."""
    path = f"s3://{bucket}/skills/{name}/"
    definition = {"name": name, "description": name, "version": "1.0.0", "path": path,
                  "files": ["SKILL.md"], "source": {"kind": "inline"}}
    db = SessionLocal()
    try:
        row = RegistryRecord(
            workspace_id=workspace_id, record_type="AGENT_SKILLS", name=name,
            description=name, record_version="1.0.0-skill", status=status,
            descriptors=build_skills_descriptors(
                skill_md=f"---\nname: {name}\n---\n# {name}\n", definition=definition),
        )
        db.add(row)
        db.commit()
        return row.id, json.loads(
            row.descriptors["agentSkills"]["skillDefinition"]["inlineContent"])["path"]
    finally:
        db.close()


_VERSION = re.compile(r"^skills/_v/[0-9a-f]{16}/")


def unversioned(keys) -> list[str]:
    """`keys` — all under ONE version prefix (`skills/_v/<id>/<name>/…`) — with the version
    taken out (`skills/<name>/…`): for a test that pins WHICH files a write uploaded. That
    every write gets a prefix of its own is `tests/test_skill_approved_content.py`'s."""
    keys = list(keys)
    heads = {match.group(0) for key in keys if (match := _VERSION.match(key))}
    assert len(heads) == 1 and all(_VERSION.match(key) for key in keys), keys
    return [_VERSION.sub("skills/", key) for key in keys]


def version_prefix(keys) -> str:
    """The one version prefix `keys` lie under: `skills/_v/<id>/<name>/`."""
    keys = list(keys)
    unversioned(keys)
    return "/".join(keys[0].split("/")[:4]) + "/"


SKILL_MD = (
    "---\nname: meeting-summarizer\ndescription: Summarize meetings\n"
    "version: 0.3.0\n---\n# md\n"
)


def multifile_zip() -> bytes:
    """A skill bundle of three files: `SKILL.md`, `scripts/helper.py`, `references/doc.md`."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", SKILL_MD)
        zf.writestr("scripts/helper.py", "print(1)\n")
        zf.writestr("references/doc.md", "# doc\n")
    return buf.getvalue()


class SkillBucketS3:
    """The artifacts bucket as the skill registry and the skill attach write to it.

    Every write lands in one ordered log, `ops`: `("upload" | "put" | "delete", key)` or
    `("copy", "<from> -> <to>")`; `uploaded`, `put` and `deleted` are its keys by kind. A listing
    answers `existing`, then every key uploaded, then every key put, minus every key deleted,
    as it stands when `get_paginator` is called. An upload whose key contains one of
    `fail_keys` raises instead.
    """

    def __init__(self, existing=None, *, fail_keys=()):
        self.existing = list(existing or [])
        self.fail_keys = set(fail_keys)
        self.ops: list[tuple[str, str]] = []

    def _keys(self, kind: str) -> list[str]:
        return [key for op, key in self.ops if op == kind]

    @property
    def uploaded(self) -> list[str]:
        return self._keys("upload")

    @property
    def put(self) -> list[str]:
        return self._keys("put")

    @property
    def deleted(self) -> list[str]:
        return self._keys("delete")

    def upload_file(self, src, bucket, key):
        if any(fragment in key for fragment in self.fail_keys):
            raise RuntimeError("s3 down")
        self.ops.append(("upload", key))

    def put_object(self, Bucket, Key, Body):  # noqa: N803 (boto3 kwarg names)
        self.ops.append(("put", Key))

    def copy_object(self, Bucket, Key, CopySource):  # noqa: N803
        self.ops.append(("copy", f"{CopySource['Key']} -> {Key}"))

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.ops.append(("delete", Key))

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803
        for obj in Delete.get("Objects", []):
            self.delete_object(Bucket=Bucket, Key=obj["Key"])
        return {"Deleted": [{"Key": o["Key"]} for o in Delete.get("Objects", [])]}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        deleted = self.deleted
        live = [key for key in [*self.existing, *self.uploaded, *self.put] if key not in deleted]

        class Pages:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                yield {"Contents": [{"Key": key} for key in live if key.startswith(Prefix)]}

        return Pages()


def registry_on(monkeypatch, s3) -> LocalRegistryBackend:
    """Every AWS client is `s3`; the registry is a fresh local backend on the test ledger."""
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: s3)
    backend = LocalRegistryBackend()
    set_backend(backend)
    return backend


def advance(backend, ws, record_id, status):
    """Walk a DRAFT record to `status` the way a reviewer would."""
    if status == "DRAFT":
        return
    backend.submit_record(ws, record_id)
    if status == "PENDING_APPROVAL":
        return
    backend.approve_record(ws, record_id)
    if status == "APPROVED":
        return
    if status == "DEPRECATED":
        backend.disable_record(ws, record_id)
        return
    raise ValueError(status)


def definition_from(record) -> dict:
    """The skill definition a registry record carries."""
    return json.loads(record["descriptors"]["agentSkills"]["skillDefinition"]["inlineContent"])
