"""Skill bundles attached without a Registry record: who holds one, and removing the ones
no agent holds any more.

The create wizard's "upload a zip" / "import from Git" (`routers/agent_skills`) puts a
bundle under `agent-skills/<8 hex>/<name>/` of the workspace's artifacts bucket and hands
the path to `spec.skills`. No record owns it, so nothing else removes it: deleting the agent
would leave the files, and the console has no page for them.

Two moments remove one:

* the agent's delete (`deployer.teardown._step_skill_bundles`): every bundle the agent's
  specs named — the current one and each spec it published (`spec_snapshots`), so a bundle
  dropped in a re-publish whose own sweep never ran is found too;
* a re-publish that took the bundle off the agent, once that publish SUCCEEDED
  (`sweep_after_publish`, called by the deploy job's finalizer): until then the version
  that serves is the earlier one, and a Harness runtime downloads the prefix when a
  session's environment first needs it.

What may be deleted is decided positively, never by absence:

1. the path is an attached bundle of THIS workspace's artifacts bucket
   (`schemas/skill_path`: `agent-skills/<8 hex>/<name>/`) — a Registry record's bundle
   (`skills/<name>/`) goes with its record, never here, and anything else is not a path;
2. the caller names it from the agent's own stored specs — the bucket is never listed for
   "bundles nobody references": an upload waiting for an agent that is not created yet has
   no holder either;
3. no live agent of the ledger holds it (any workspace: two workspaces of one region share
   a bucket), the agent itself included unless it is the one being deleted.

A failure here never fails the delete or the publish that asked: it is reported (counts and
S3 error codes, never a key or a message) and the files stay for the next delete to find.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import redacted_error
from app.models.ledger import Agent, Job, SpecSnapshot
from app.schemas import skill_path
from app.services import s3_sweep

logger = logging.getLogger("launchpad.skills")

#: `Job.payload` key: the attached bundles a re-publish took off the agent
#: (`routers/agents._start_redeploy`), for the job's finalizer to remove on success.
DROPPED_KEY = "dropped_skill_bundles"


def paths_of(spec: dict[str, Any] | None) -> list[str]:
    """The attached-bundle paths of a stored spec, as written, first mention first. A spec
    is read as it is: an entry that is not a skill path, or
    is a Registry record's, is simply not one of these."""
    paths: list[str] = []
    for path in (spec or {}).get("skills") or []:
        try:
            skill = skill_path.parse(path)
        except ValueError:
            continue
        if skill.attached and path not in paths:
            paths.append(path)
    return paths


def dropped(previous_spec: dict[str, Any] | None, spec: dict[str, Any] | None) -> list[str]:
    """The attached bundles `previous_spec` named and `spec` does not."""
    kept = set(paths_of(spec))
    return [path for path in paths_of(previous_spec) if path not in kept]


def ever_named(db: Session, agent: Agent) -> list[str]:
    """Every attached bundle one of the agent's specs named: the row's spec and each
    published one (the version ledger)."""
    paths = paths_of(agent.spec)
    rows = (db.query(SpecSnapshot.spec).filter(SpecSnapshot.agent_id == agent.id)
            .order_by(SpecSnapshot.seq).all())
    for (spec,) in rows:
        for path in paths_of(spec):
            if path not in paths:
                paths.append(path)
    return paths


def _holders(db: Session, *, except_agent_id: str | None) -> dict[tuple[str, str], list[str]]:
    """`(bucket, key)` → the names of the live agents whose spec lists that bundle."""
    held: dict[tuple[str, str], list[str]] = {}
    query = db.query(Agent.id, Agent.name, Agent.spec).filter(Agent.status != "deleted")
    for agent_id, name, spec in query.all():
        if agent_id == except_agent_id:
            continue
        for path in paths_of(spec):
            skill = skill_path.parse(path)
            held.setdefault((skill.bucket, skill.key), []).append(str(name))
    return held


@dataclass
class Outcome:
    """What a sweep did, by bundle (`<upload id>/<skill name>`, the path's own tail)."""

    removed: list[str] = field(default_factory=list)   # bundles that are gone
    kept: dict[str, int] = field(default_factory=dict)  # bundle → live agents holding it
    failed: dict[str, str] = field(default_factory=dict)  # bundle → counts and S3 codes
    objects: int = 0

    def summary(self) -> str:
        """One line for a person: bundles and counts only (another agent's name is not
        this reader's to learn; it is in the backend log)."""
        parts: list[str] = []
        if self.removed:
            parts.append(f"removed {len(self.removed)} bundle(s), {self.objects} object(s): "
                         + ", ".join(self.removed))
        for name, count in self.kept.items():
            parts.append(f"kept {name}: held by {count} other agent(s)")
        for name, reason in self.failed.items():
            parts.append(f"could not remove {name}: {reason}")
        return "; ".join(parts) or "nothing to remove"


def sweep(db: Session, workspace: Any, paths: list[str], *,
          except_agent_id: str | None = None) -> Outcome:
    """Remove the bundles of `paths` that no live agent holds (`except_agent_id`: the agent
    being deleted, whose own spec does not count). A path that is not an attached bundle of
    this workspace's artifacts bucket is skipped without a listing."""
    bucket = (getattr(workspace, "resources", None) or {}).get("artifacts_bucket")
    targets: list[skill_path.SkillPath] = []
    for path in paths:
        try:
            skill = skill_path.in_bucket(path, bucket)
        except ValueError:
            continue
        if skill.attached and skill not in targets:
            targets.append(skill)
    outcome = Outcome()
    if not targets:
        return outcome
    held = _holders(db, except_agent_id=except_agent_id)
    s3 = None
    for skill in targets:
        label = skill.key[len(skill_path.ATTACHED_PREFIX):-1]  # <upload id>/<skill name>
        holders = held.get((skill.bucket, skill.key))
        if holders:
            outcome.kept[label] = len(holders)
            logger.info("skill bundle s3://%s/%s kept: held by %s", skill.bucket, skill.key,
                        ", ".join(sorted(holders)))
            continue
        try:
            s3 = s3 or workspace.client("s3")
            result = s3_sweep.delete_prefix(s3, skill.bucket, skill.key)
        except Exception as exc:  # noqa: BLE001 — reported, never raised into the caller
            outcome.failed[label] = redacted_error(exc)
            logger.warning("skill bundle s3://%s/%s not removed: %s", skill.bucket, skill.key,
                           outcome.failed[label])
            continue
        outcome.objects += len(result.deleted)
        if result.complete:
            outcome.removed.append(label)
            logger.info("skill bundle s3://%s/%s removed (%d object(s))", skill.bucket,
                        skill.key, len(result.deleted))
        else:
            outcome.failed[label] = result.summary()
            logger.warning("skill bundle s3://%s/%s left residue: %s", skill.bucket,
                           skill.key, result.summary())
    return outcome


def sweep_after_publish(db: Session, job: Job | None, agent: Agent | None) -> str | None:
    """After a re-publish succeeded: remove the bundles it took off the agent
    (`Job.payload[DROPPED_KEY]`). The agent's spec NOW decides, not the job's list — a bundle
    a later publish attached again is the agent's, and stays. While a runtime canary still
    names the agent nothing is removed: beside a rollback that began, sessions keep going
    to the canary's stable endpoint, the earlier version, which reads the bundle; the
    agent's delete finds it later (`ever_named`). Returns the line for the job's log, or
    `None` when the publish dropped nothing."""
    listed = (job.payload or {}).get(DROPPED_KEY) if job is not None else None
    if not listed or agent is None:
        return None
    current = set(paths_of(agent.spec))
    paths = [path for path in listed if isinstance(path, str) and path not in current]
    if not paths:
        return "skill bundles taken off the agent: attached again since, nothing removed"
    from app.services import canary_references  # local: it imports the canary service
    from app.services.workspace import context_for_workspace

    if canary_references.blocking_canaries(db, agent.id):
        return ("skill bundles taken off the agent: kept — a runtime canary still serves an "
                "earlier version of this agent; they are removed when the agent is deleted")
    outcome = sweep(db, context_for_workspace(agent.workspace_id), paths)
    return f"skill bundles taken off the agent: {outcome.summary()}"
