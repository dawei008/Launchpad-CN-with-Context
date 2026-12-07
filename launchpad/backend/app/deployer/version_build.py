"""The one place a spec becomes a version of an agent's runtime.

Everything that publishes a version of a platform-built runtime — a deploy, a re-publish
(the pipeline's ``generate`` / ``package`` / ``deploy`` stages) and both versions a Runtime
canary publishes (the candidate of ``setup``, the restore version of ``rollback``) — gets
three things here and nowhere else:

- ``render``: the package of the version — the entrypoint, the other files, the
  requirements — from the method's own renderer (``register_method(..., package=…)``),
  with the job's one decision about the principal carrier;
- ``build``: that package as the zip the runtime runs;
- ``update_arguments``: every argument of the ``CreateAgentRuntime`` /
  ``UpdateAgentRuntime`` call that makes it a version.

Who publishes must not decide what is published: a package assembled anywhere else can
leave the principal carrier out, and then a promoted candidate and a rollback's restore
version call the Gateway without the asker's identity. A second assembly anywhere else
fails ``tests/test_version_build_is_one_place.py``.

What a package carries is read off the package (``VersionPackage.facts``), never off the
decision it was rendered with or the spec: that is what a publisher records while the
version is not live yet and stamps onto the agent once it is (``stamp_live``).
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.deployer.environment import runtime_environment
from app.deployer.filesystem import filesystem_configurations
from app.deployer.pipeline import StageContext, package_renderer
from app.models.ledger import Agent, Job
from app.schemas.agent import AgentSpec
from app.services import policy_enforcement
from app.services.policy_enforcement import DeployPolicy
from app.templates.attachment_support import ATTACHMENT_CONTRACT, has_attachment_contract
from app.templates.principal_support import carries_principal

Log = Callable[[str], None]
#: what is copied into the package directory instead of rendered (skill snapshots, the
#: evaluation worker's library): ``(pkg_dir, log)`` → what it bundled, for the stage detail
Stage = Callable[[Path, Log], Mapping[str, Any]]

#: the keys of ``VersionPackage.facts`` — on ``Job.payload`` for a deploy job, under
#: ``package`` in a canary's artifacts
FACT_ATTACHMENTS = "attachment_contract"
FACT_CARRIER = "principal_carrier"


@dataclass(frozen=True)
class VersionPackage:
    """What one version of a runtime is made of, as its method rendered it."""

    code: str  # main.py
    requirements: list[str]
    source: str  # the label the job log names the entrypoint's origin by
    files: Mapping[str, str] = field(default_factory=dict)  # the other files, by relative path
    stage: Stage | None = None
    notes: Mapping[str, str] = field(default_factory=dict)  # per capability, for the job log

    @property
    def carrier(self) -> bool:
        """Whether THIS package puts the asker's principal token on its Gateway requests."""
        return carries_principal([self.code, *self.files.values()])

    @property
    def facts(self) -> dict[str, Any]:
        return {
            FACT_ATTACHMENTS: ATTACHMENT_CONTRACT if has_attachment_contract(self.code) else None,
            FACT_CARRIER: self.carrier,
        }


def render(ctx: StageContext, agent: Agent, spec: AgentSpec) -> VersionPackage:
    """The package a version of ``agent`` built from ``spec`` is made of. The deploy-time
    policy context is computed (and logged) once per job on ``ctx.scratch``; the carrier is
    that job's one decision (``policy_enforcement.job_carrier_decision``)."""
    policy_enforcement.stage_policy(ctx, agent, spec)
    carrier = policy_enforcement.job_carrier_decision(ctx, agent, spec)[0]
    return package_renderer(spec.method)(agent, spec, ctx.workspace, carrier)


def build(
    package: VersionPackage, build_dir: Path, *, log: Log,
    pip_runner: Callable[..., Any] = subprocess.run,
    on_lock_ready: Callable[[int], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """``(zip path, what the method's stage hook bundled)``."""
    from app.deployer.zip_runtime import build_zip

    bundled: dict[str, Any] = {}

    def _on_pkg_ready(pkg_dir: Path) -> None:
        for rel, content in package.files.items():
            dest = pkg_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        if package.files:
            log(f"bundle files staged: {len(package.files)} (+ main.py)")
        if package.stage is not None:
            bundled.update(package.stage(pkg_dir, log))

    zip_path = build_zip(
        package.code, package.requirements, build_dir, pip_runner=pip_runner,
        on_pkg_ready=_on_pkg_ready, on_lock_ready=on_lock_ready,
    )
    return zip_path, bundled


def preset_lifecycle(agent: Agent) -> dict[str, int] | None:
    """A system preset's Runtime lifecycle (idle timeout / max lifetime); None for every
    ordinary agent."""
    if not getattr(agent, "system_key", None):
        return None
    from app.system_agents.presets import get_preset

    preset = get_preset(agent.system_key or "")
    return dict(preset.lifecycle) if preset and preset.lifecycle else None


def update_arguments(
    agent: Agent, spec: AgentSpec, resources: Mapping[str, Any], *,
    s3_bucket: str, s3_key: str, role_arn: str,
    authorizer: dict[str, Any] | None,
) -> dict[str, Any]:
    """Every argument of the call that publishes a version, besides the runtime's id or
    name. ``UpdateAgentRuntime`` replaces the whole configuration and resets what a call
    leaves out, so each publisher sends all of it:

    - ``environment``: the spec's and the platform's keys — the runtime keeps naming itself
      (``LAUNCHPAD_AGENT_ID``, ``LAUNCHPAD_WORKLOAD_NAME``);
    - ``protocol``: an omitted protocolConfiguration goes back to HTTP;
    - ``authorizer_configuration``: the RESOLVED inbound auth — None (IAM) omits the field,
      which is also how a JWT runtime goes back to SigV4;
    - ``filesystem_configurations``: an omitted list detaches the mounts;
    - ``lifecycle``: a system preset's (the evaluation worker's 8 h budget) — an omitted
      lifecycleConfiguration goes back to the defaults (900 s idle).
    """
    return {
        "s3_bucket": s3_bucket,
        "s3_key": s3_key,
        "role_arn": role_arn,
        "environment": runtime_environment(
            spec, resources, workload_name=str(getattr(agent, "resource_id", "") or ""),
            agent_id=str(getattr(agent, "id", "") or ""),
        ),
        "protocol": spec.protocol,
        "authorizer_configuration": authorizer,
        "filesystem_configurations": filesystem_configurations(spec) or None,
        "lifecycle": preset_lifecycle(agent),
    }


def record_facts(ctx: StageContext, package: VersionPackage) -> None:
    """A deploy job keeps what its package carries on the Job row at package success, so a
    deploy stage resumed after a restart stamps what was packaged, not what a new render
    would be."""
    with ctx.session() as db:
        job = db.get(Job, ctx.job_id)
        if job:
            job.payload = {**job.payload, **package.facts}
            db.commit()


def stamp_live(
    db: Session, agent: Agent, facts: Mapping[str, Any], policy: DeployPolicy | None, *,
    job_id: str | None, operator: str | None = None, interceptor: bool | None = None,
) -> None:
    """``agent.version`` now serves a package with these ``facts``: say so on the row — the
    attachment contract of that version, and ``policy_applied`` (what ``policy_stale`` and
    the console's "carries the asker's identity" read). Commits."""
    agent.attachment_version = (
        agent.version if facts.get(FACT_ATTACHMENTS) == ATTACHMENT_CONTRACT else None)
    carrier = bool(facts.get(FACT_CARRIER))
    policy_enforcement.mark_applied(
        db, agent, policy, job_id=job_id, operator=operator, carrier=carrier,
        # a version without the carrier is not one the interceptor decides for
        interceptor=interceptor if carrier else False, read_from_package=True,
    )
