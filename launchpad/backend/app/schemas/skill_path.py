"""The one shape of a skill path (`AgentSpec.skills`).

A skill path is acted on with more authority than the member who wrote it has: the
agent's execution role is granted `s3:GetObject` on it, and for a generated runtime the
package stage downloads it with the console host's credentials. So it is never a free
string. The platform hands out exactly three shapes, all in the workspace's artifacts
bucket, and nothing else is a skill path:

* `s3://<bucket>/skills/_v/<16 hex>/<name>/` — one VERSION of a Registry skill record's
  bundle (`services/registry_console`): every write of a skill's content — register,
  import, edit, re-import, the platform sample's refresh — goes to a prefix of its own
  (`new_version_key`) and nothing is ever written into one that exists, so what lies
  under a version does not change after the record that names it was approved;
* `s3://<bucket>/skills/<name>/` — the unversioned prefix: the bundle of a skill record
  whose path is not under `skills/_v/`. A name has one such prefix, and a write to it
  would replace what an agent reads in place: nothing writes there, so it is a version
  like the others;
* `s3://<bucket>/agent-skills/<8 hex>/<name>/` — a bundle attached without a record
  (`routers/agent_skills`).

Which version an agent reads is not the member's to choose: at every publish
`method_validation.require_approved_skills` replaces a record's path, whatever version it
names, with the path of the record that is APPROVED then (`SkillPath.record`).

`parse` is the definition every reader shares: the `AgentSpec` validator (shape), the
creation entry (`method_validation`: the bucket is this workspace's), the role derivation
(`agent_iam`) and the package stage (`zip_runtime`) — the last two ask `in_bucket`
again, because a spec can reach them without having passed a request (a stored row, a
caller that builds the model itself).
"""

import re
import secrets
from dataclasses import dataclass

# A skill's name, wherever it is written: a Registry record, a bundle's directory.
SKILL_NAME_PATTERN = r"[a-z][a-z0-9-]{2,63}"

RECORD_PREFIX = "skills/"
# `_v` is not a skill name (a name starts with a letter), so a version never lies under a
# name's unversioned prefix: an agent whose spec names `skills/<name>/` reads it whole.
VERSION_PREFIX = RECORD_PREFIX + "_v/"
ATTACHED_PREFIX = "agent-skills/"
_VERSION_ID_BYTES = 8

REQUIRED_FORM = (
    "a skill path is s3://<artifacts bucket>/skills/_v/<version>/<name>/ or "
    "s3://<artifacts bucket>/skills/<name>/ (a Registry skill record's path) or "
    "s3://<artifacts bucket>/agent-skills/<id>/<name>/ (returned by "
    "POST /api/agent-skills/import)"
)

# The bucket part only has to be a bucket NAME (no wildcard, no slash): which bucket it
# must be is `in_bucket`'s question, answered where the workspace is known.
_PATH_RE = re.compile(
    r"s3://(?P<bucket>[a-z0-9][a-z0-9.-]{0,62})/"
    rf"(?P<key>(?:{VERSION_PREFIX}(?P<version>[0-9a-f]{{{2 * _VERSION_ID_BYTES}}})/"
    rf"|{RECORD_PREFIX}|{ATTACHED_PREFIX}[0-9a-f]{{8}}/)"
    rf"(?P<name>{SKILL_NAME_PATTERN})/)"
)


@dataclass(frozen=True)
class SkillPath:
    bucket: str
    key: str  # the bundle's prefix in the bucket, with its closing slash
    name: str
    version: str | None = None  # the version id of a `skills/_v/<version>/<name>/` path

    @property
    def attached(self) -> bool:
        """A bundle attached without a Registry record (`agent-skills/<id>/<name>/`)."""
        return self.key.startswith(ATTACHED_PREFIX)

    @property
    def record(self) -> bool:
        """A Registry skill record's bundle — a version, or the unversioned prefix."""
        return not self.attached

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.key}"


def parse(path: object) -> SkillPath:
    """`path` as a skill path, or `ValueError` naming the required form."""
    match = _PATH_RE.fullmatch(path) if isinstance(path, str) else None
    if match is None:
        raise ValueError(f"{path!r} is not a skill path — {REQUIRED_FORM}")
    return SkillPath(bucket=match["bucket"], key=match["key"], name=match["name"],
                     version=match["version"])


def new_version_key(name: str) -> str:
    """The prefix of a NEW version of skill `name`'s bundle: `skills/_v/<16 hex>/<name>/`
    with a random id, so no two writes share a prefix and none lands in one that exists."""
    if not re.fullmatch(SKILL_NAME_PATTERN, name or ""):
        raise ValueError(f"{name!r} is not a skill name")
    return f"{VERSION_PREFIX}{secrets.token_hex(_VERSION_ID_BYTES)}/{name}/"


def in_bucket(path: object, bucket: str | None) -> SkillPath:
    """`parse`, and the path must be in `bucket` — the workspace's artifacts bucket."""
    skill = parse(path)
    if not bucket or skill.bucket != bucket:
        raise ValueError(
            f"{path!r} is not a skill of this workspace — its bundle must be in the "
            "workspace's artifacts bucket"
        )
    return skill
