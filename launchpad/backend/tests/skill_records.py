"""A Registry skill record in a given state, for a test whose subject is something else.

An agent attaches only APPROVED Registry skills (`method_validation.require_approved_skills`,
`tests/test_skill_approved_only.py` walks the rule through the routes): a test that puts a
`skills/<name>/` path into a spec through a route needs the record it stands for.
"""

import json
import re

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import RegistryRecord
from app.services.registry_backend import build_skills_descriptors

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
