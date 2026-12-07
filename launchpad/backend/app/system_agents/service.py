"""Install / repair / status / uninstall of system-managed presets.

Everything that touches the ledger or AWS for a preset lives here so the router stays a
thin HTTP mapping and the rest of the app can ask one question (``is_system_agent`` /
``refuse_system_mutation``).

Invariants this module upholds:

* **No AWS on read.** ``preset_status`` reads the ledger and the workspace row only.
* **Server-owned identity.** The spec is derived from the preset catalogue alone; a
  request can only ask for the install / repair to happen (and to be forced).
* **Never adopt.** A live ordinary agent that already holds the reserved name is a
  refusal, not a takeover — an operator removes or renames it first.
* **Durable, atomic maintenance claims.** Fresh installs race into the partial unique
  index on ``(workspace_id, system_key)``; repair and uninstall race through a
  compare-and-set on ``agents.status`` executed in the same transaction as the job
  row they create. Whoever loses re-reads the winner and returns *its* job, so
  repeated or concurrent requests converge on one outcome and never stack jobs.
* **Pinned releases.** The install pins ``{version, digest, files}`` of the preset's
  template release on the job **in the same commit** as the job row; a job — fresh or
  resumed — refuses to run unless that pin, the stored spec's release tag and this
  checkout's template agree.
* **Uninstall is a durable job.** The row moves to the non-terminal ``uninstalling``
  status (identity kept, unique index still held) together with an
  ``uninstall_system_agent`` job; only the worker's successful teardown marks it
  ``deleted``. A crash resumes through ``resume_pending_jobs``; a failed teardown is
  retried by another explicit uninstall; install/repair refuse meanwhile.
* **Dedicated role or nothing.** A preset is never created or updated on the shared
  workspace execution role (see ``require_dedicated_role``).
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.deployer.pipeline import create_deployment
from app.models.ledger import Agent, Deployment, Job, Workspace
from app.schemas.agent import AgentSpec
from app.services import agent_iam, canary_references
from app.services.workspace import WorkspaceContext
from app.system_agents import presets as catalogue
from app.system_agents.presets import SystemPreset

logger = logging.getLogger("launchpad.system_agents")

READY = "ready"

STATUS_CONFIGURATION_REQUIRED = "configuration_required"
STATUS_NOT_INSTALLED = "not_installed"
STATUS_DEPLOYING = "deploying"
STATUS_ACTIVE = "active"
STATUS_FAILED = "failed"
STATUS_UNINSTALLING = "uninstalling"

# Statuses a repair claim may take over (a deploying row belongs to its job, an
# uninstalling row to its teardown).
_CLAIMABLE = ("active", "failed", "draft")
# Statuses an uninstall claim may take over: a failed earlier teardown is retried.
_UNINSTALLABLE = ("active", "failed", "draft", STATUS_UNINSTALLING)

UNINSTALL_JOB_TYPE = "uninstall_system_agent"
_LIVE_JOB = ("queued", "running")


# ---------------------------------------------------------------------------
# identity helpers used across the app
# ---------------------------------------------------------------------------


def is_system_agent(agent: Agent | None) -> bool:
    return bool(agent is not None and agent.system_key)


def refuse_system_mutation(agent: Agent, action: str) -> None:
    """Raise the one error every ordinary mutation path answers for a preset.

    Called *before* any AWS client is built, so a refusal has no side effect. The
    ``perm:*`` a member holds is irrelevant here: presets are not member-lifecycle
    agents, and even an administrator uses ``/api/system-agents`` instead.
    """
    if is_system_agent(agent):
        raise AppError(
            "agent.system_managed",
            f"'{agent.name}' is a system-managed preset; {action} is not available on "
            "it. Administrators maintain it through the System presets panel.",
            {
                "agent_id": agent.id,
                "system_key": agent.system_key,
                "action": action,
                "maintenance_route": f"/api/system-agents/{agent.system_key}",
            },
            status_code=403,
        )


def assert_not_system_agent(db: Session, agent_id: str | None, action: str) -> None:
    """Router-side guard for rows that *reference* an agent (canaries)."""
    if not agent_id:
        return
    agent = db.get(Agent, agent_id)
    if agent is not None:
        refuse_system_mutation(agent, action)


def refuse_system_agent_id(agent_id: str | None, action: str) -> None:
    """Service-side guard with its own short-lived session (background actions)."""
    if not agent_id:
        return
    db = SessionLocal()
    try:
        assert_not_system_agent(db, agent_id, action)
    finally:
        db.close()


def system_projection(agent: Agent) -> dict[str, Any] | None:
    """The ``system`` member of the agent API projection (None for ordinary rows)."""
    if not is_system_agent(agent):
        return None
    preset = catalogue.get_preset(agent.system_key or "")
    return {
        "managed": True,
        "key": agent.system_key,
        "label": preset.label if preset else agent.system_key,
        "version": catalogue.release_version_from_spec(agent.spec or {}),
        "protected_actions": ["redeploy", "delete", "convert", "canary"],
    }


# ---------------------------------------------------------------------------
# workspace readiness
# ---------------------------------------------------------------------------

REQ_BOOTSTRAP = "bootstrap_not_ready"
REQ_BUCKET = "missing_artifacts_bucket"
REQ_ROLE = "missing_execution_role"
REQ_PER_AGENT_ROLES = "per_agent_roles_disabled"


def workspace_requirements(row: Workspace, settings: Any | None = None) -> list[dict[str, str]]:
    """What still stands between this workspace and a preset install.

    Each entry is ``{code, message}``: the console localizes on ``code`` and shows the
    English ``message`` only as a fallback. Ledger + settings only — no AWS.
    """
    missing: list[dict[str, str]] = []
    if row.bootstrap_status != READY:
        missing.append({
            "code": REQ_BOOTSTRAP,
            "message": f"workspace bootstrap is '{row.bootstrap_status}', needs 'ready'",
        })
    resources = row.resources or {}
    if not resources.get("artifacts_bucket"):
        missing.append({
            "code": REQ_BUCKET,
            "message": "artifacts_bucket missing from the workspace resource map",
        })
    if not resources.get("execution_role_arn"):
        missing.append({
            "code": REQ_ROLE,
            "message": "execution_role_arn missing from the workspace resource map",
        })
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    if not settings.per_agent_execution_roles:
        missing.append({
            "code": REQ_PER_AGENT_ROLES,
            "message": (
                "per-agent execution roles are disabled (LAUNCHPAD_PER_AGENT_EXECUTION_"
                "ROLES=false) — a preset never runs on the shared role"
            ),
        })
    return missing


def require_dedicated_role(
    agent: Agent, role_arn: str | None, workspace: WorkspaceContext, settings: Any
) -> None:
    """Fail closed: a preset is deployed on its own restricted role or not at all.

    ``role_arn`` is the ARN about to be sent (None at generate time, when only the
    setting can be checked). The shared CDK role can read every member's skill
    bundle and mutate gateways — the opposite of the preset contract.
    """
    if not settings.per_agent_execution_roles:
        raise RuntimeError(
            f"system preset '{agent.system_key}' requires per-agent execution roles; "
            "set LAUNCHPAD_PER_AGENT_EXECUTION_ROLES=true (the default) and re-run "
            "the install — the preset is never deployed on the shared workspace role"
        )
    shared = agent_iam.shared_role_arn(workspace)
    if role_arn is not None and (not role_arn or role_arn == shared):
        raise RuntimeError(
            f"system preset '{agent.system_key}' resolved to the shared workspace "
            f"execution role ({shared or 'unset'}); refusing to deploy it — the "
            "provision stage must produce the dedicated launchpad-agent-* role"
        )


# ---------------------------------------------------------------------------
# status (ledger-only)
# ---------------------------------------------------------------------------


def find_installed(db: Session, workspace_id: str, preset: SystemPreset) -> Agent | None:
    return (
        db.query(Agent)
        .filter(
            Agent.workspace_id == workspace_id,
            Agent.system_key == preset.key,
            Agent.status != "deleted",
        )
        .first()
    )


def find_name_holder(db: Session, workspace_id: str, preset: SystemPreset) -> Agent | None:
    """A live *ordinary* agent squatting on the reserved name (never adopted)."""
    return (
        db.query(Agent)
        .filter(
            Agent.workspace_id == workspace_id,
            Agent.name == preset.name,
            Agent.status != "deleted",
            Agent.system_key.is_(None),
        )
        .first()
    )


def _latest_deployment(
    db: Session, agent_id: str, *, exclude_failed: bool = False
) -> Deployment | None:
    """The newest deployment row; with ``exclude_failed`` the newest one that did NOT fail
    (running or succeeded) — the one whose rendered snapshot the Runtime can be serving.
    a failed re-publish is pinned at the new catalog by the pipeline before its
    `generate` stage runs (or not pinned at all when it failed earlier), while the live
    version still serves the previous snapshot; reading that row's pin would mask the
    preset as current."""
    query = db.query(Deployment).filter(Deployment.agent_id == agent_id)
    if exclude_failed:
        query = query.filter(Deployment.status != "failed")
    return query.order_by(Deployment.started_at.desc(), Deployment.id.desc()).first()


def serving_pin(db: Session, agent_id: str) -> int | None:
    """The model-catalog version the preset's snapshot was rendered from: the pin of the
    newest NON-failed deployment (None before one). The one source for `catalog_behind`,
    the status read's `catalog_version.installed` and the banner."""
    deployment = _latest_deployment(db, agent_id, exclude_failed=True)
    return deployment.catalog_version if deployment else None


def latest_uninstall_job(db: Session, agent_id: str) -> Job | None:
    """The newest uninstall job for this row (jobs carry the agent id in payload)."""
    return _owner_job(db, agent_id)


def _owner_job(db: Session, agent_id: str) -> Job | None:
    """The job that currently owns the row's teardown: the newest uninstall job."""
    rows = (
        db.query(Job)
        .filter(Job.type == UNINSTALL_JOB_TYPE)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .all()
    )
    for job in rows:
        if (job.payload or {}).get("agent_id") == agent_id:
            return job
    return None


def _latest_job(db: Session, agent: Agent) -> tuple[Deployment | None, Job | None]:
    deployment = _latest_deployment(db, agent.id)
    job = db.get(Job, deployment.job_id) if deployment and deployment.job_id else None
    return deployment, job


# Per-process memo of ``release_info``: the template files are immutable for
# the life of the process, and ``GET /api/system-agents`` is polled every 4 s by the
# presets panel — re-hashing them on every read is waste. Successes only: a release that
# could not be read is re-tried on the next read so a fixed build is seen.
_RELEASE_INFO: dict[str, dict[str, Any]] = {}

E_BUNDLE_INVALID = "system_agent.bundle_invalid"


def _release_outcome(preset: SystemPreset) -> tuple[dict[str, Any] | None, str | None]:
    """``(release, None)`` when this build's release of the preset can be read,
    ``(None, message)`` when it cannot — the one place the template is proven for a
    status read. Never raises."""
    cached = _RELEASE_INFO.get(preset.key)
    if cached is not None:
        return dict(cached), None
    try:
        rel = catalogue.template_release(preset)
        info = {"version": rel["version"], "digest": str(rel["digest"])[:12],
                "tag": rel["tag"]}
    except Exception as exc:  # noqa: BLE001 — a read must not 500 on a bad template
        logger.warning("system preset %s: release unavailable: %s", preset.key, exc)
        return None, str(exc)
    _RELEASE_INFO[preset.key] = info
    return dict(info), None


def release_info(preset: SystemPreset) -> dict[str, Any] | None:
    """This build's release of the preset — what an install pins and what a repair
    compares the stored spec against: ``{version, digest (12 hex), tag}`` of its template.
    A release this build cannot read yields ``None`` (``release_error`` carries why; the
    install route answers ``409 system_agent.bundle_invalid``); a status read never fails
    on it. Memoised per preset key."""
    return _release_outcome(preset)[0]


def release_error(preset: SystemPreset) -> str | None:
    """Why this build cannot release the preset (``None`` when it can) — the message the
    install / repair route would refuse with."""
    return _release_outcome(preset)[1]


def current_catalog_version(db: Session) -> int:
    """THE "current model-catalog version" of every preset staleness signal —
    the ledger stamp (`model_registry.stamp`): `catalog_behind` (banner, `snapshot_behind`,
    the repair decision) and the status read's `catalog_version.current`. Taking
    `current` from the in-process snapshot while `catalog_behind` reads the ledger would
    let a second process show "current v12" next to `snapshot_behind: true` for ≤ 30 s
    (model-registry.md §9: the behind signals never disagree). The snapshot's
    `catalog_version()` stays what a render pins (`Deployment.catalog_version`) — the
    version the rendered worker states, not a staleness read."""
    from app.services import model_registry

    return model_registry.stamp(db)


def catalog_behind(db: Session, agent: Agent) -> tuple[int, int] | None:
    """``(installed, current)`` when the preset's newest NON-failed deployment pinned an
    OLDER model catalog than the ledger's (`current_catalog_version`), else None. The ONE
    predicate behind the `preset_snapshot_behind` banner, the status read's `snapshot_behind`
    and the repair decision: a row without a pin (no `generate` stage succeeded
    yet) or a pin equal to / newer than the stamp is never behind. Failed deployments are
    skipped: their pin describes a snapshot the Runtime never received."""
    installed = serving_pin(db, agent.id)
    if installed is None:
        return None
    current = current_catalog_version(db)
    if int(installed) >= current:
        return None
    return int(installed), int(current)


def default_changed(agent: Agent | None, preset: SystemPreset) -> bool:
    """``True`` when an installed preset's stored model is not what the ``agent_default``
    role resolves to NOW — the next repair re-publishes it with the new model (the presets
    panel's "model default changed — repair to apply" note)."""
    if agent is None:
        return False
    return str((agent.spec or {}).get("model_id") or "") != preset.resolved_model_id()


def catalog_snapshot_warnings(db: Session) -> list[dict[str, Any]]:
    """One `preset_snapshot_behind` warning per installed preset whose latest
    deployment pinned an OLDER model catalog than the ledger's (`model_registry.stamp`):
    its rendered snapshot (the eval worker's model tables) is stale until a repair.
    Registered as a `model_registry.warnings` producer from `app/main.py`."""
    from app.services import model_registry

    out: list[dict[str, Any]] = []
    rows = (
        db.query(Agent)
        .filter(Agent.system_key.isnot(None), Agent.status != "deleted")
        .order_by(Agent.workspace_id, Agent.system_key)
        .all()
    )
    for agent in rows:
        behind = catalog_behind(db, agent)
        if behind is None:
            continue
        installed, current = behind
        out.append({
            "code": model_registry.W_PRESET_SNAPSHOT_BEHIND,
            "message": (
                f"system preset {agent.system_key}: the installed snapshot states model "
                f"catalog v{installed}, the current catalog is v{current} — open "
                "New agent → System presets and repair the snapshot"
            ),
            "detail": {"installed": int(installed), "current": int(current),
                       "preset_key": agent.system_key, "workspace_id": agent.workspace_id,
                       "agent_id": agent.id},
        })
    return out


def installed_release(spec: dict[str, Any]) -> str | None:
    """The release tag (``<version>-<digest12>``) the stored spec pins — the counterpart
    of ``release_info()['tag']``."""
    return catalogue.template_release_from_spec(spec)


def _job_summary(job: Job | None) -> dict[str, Any] | None:
    if job is None:
        return None
    payload = job.payload or {}
    return {
        "id": job.id,
        "type": job.type,
        "status": job.status,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        # additive: who asked for a repair (`auto` = the sweep, null = a card /
        # API action) and why — the card renders a deploying `auto` job as 自动修复中
        "trigger": payload.get("repair_trigger"),
        "repair_reason": payload.get("repair_reason"),
    }


def _newest(*jobs: Job | None) -> Job | None:
    # SQLite hands a reloaded row a naive UTC datetime and a row created in this session
    # an aware one; both are UTC, so compare them stripped of tzinfo.
    def key(j: Job) -> tuple[datetime, str]:
        at = j.created_at or datetime.min
        return (at.replace(tzinfo=None), j.id)

    live = [j for j in jobs if j is not None]
    return max(live, key=key) if live else None


def job_belongs_to_preset(db: Session, job: Job, workspace_id: str, preset: SystemPreset) -> bool:
    """Whether ``job`` is one of this preset's deploy/uninstall jobs in ``workspace_id`` —
    judged by the agent row it names, not by ``job.workspace_id`` (a preset's install job
    can be filed under a system workspace id the agents API does not expose).
    Rows an uninstall already marked ``deleted`` still count, so the last uninstall's log
    stays readable."""
    agent = db.get(Agent, (job.payload or {}).get("agent_id") or "")
    return (
        agent is not None
        and agent.system_key == preset.key
        and agent.workspace_id == workspace_id
        and job.type in ("deploy_agent", UNINSTALL_JOB_TYPE)
    )


def preset_status(
    db: Session, row: Workspace, preset: SystemPreset, *, is_admin: bool
) -> dict[str, Any]:
    """One preset's state in one workspace. Ledger + workspace row only — no AWS."""
    from app.services import model_roles

    model_roles.ensure_loaded(db)  # `default_changed` judged on the ledger's roles
    requirements = workspace_requirements(row)
    agent = find_installed(db, row.id, preset)
    holder = find_name_holder(db, row.id, preset)
    if agent is None:
        status = STATUS_CONFIGURATION_REQUIRED if requirements else STATUS_NOT_INSTALLED
    elif agent.status == "deploying":
        status = STATUS_DEPLOYING
    elif agent.status == STATUS_UNINSTALLING:
        status = STATUS_UNINSTALLING
    elif agent.status == "active":
        status = STATUS_ACTIVE
    else:
        status = STATUS_FAILED
    deployment = _latest_deployment(db, agent.id) if agent else None
    deploy_job = db.get(Job, deployment.job_id) if deployment and deployment.job_id else None
    spec = (agent.spec or {}) if agent else {}
    installed_version = catalogue.release_version_from_spec(spec) if agent else None
    installed = agent is not None
    settled = installed and agent.status not in ("deploying", STATUS_UNINSTALLING)
    uninstall_job = latest_uninstall_job(db, agent.id) if agent else None
    uninstall_live = bool(uninstall_job and uninstall_job.status in _LIVE_JOB)
    operation = None
    if agent is not None and agent.status == STATUS_UNINSTALLING and uninstall_job is not None:
        operation = {
            "kind": "uninstall",
            "job_id": uninstall_job.id,
            "job_status": uninstall_job.status,
            "attempt": (uninstall_job.payload or {}).get("attempt", 1),
            "error": uninstall_job.error,
            # a failed teardown is retried by another explicit uninstall request
            "retryable": not uninstall_live,
            # what the attempt verified gone / stopped at
            **{
                key: list(((uninstall_job.payload or {}).get("teardown") or {}).get(key, []))
                for key in ("removed", "failed")
            },
        }
    release, release_error_message = _release_outcome(preset)
    return {
        "key": preset.key,
        "name": preset.name,
        "label": preset.label,
        "description": preset.description,
        "method": preset.method,
        # the template's version moved since the install (the release tags below say
        # exactly which release each side is)
        "update_available": bool(agent and installed_version != preset.version),
        "status": status,
        "requirements": requirements,
        "name_collision": (
            {"agent_id": holder.id, "agent_name": holder.name, "method": holder.method}
            if holder
            else None
        ),
        "agent_id": agent.id if agent else None,
        "agent_status": agent.status if agent else None,
        "error": agent.error if agent else None,
        # a failed repair of an ACTIVE preset keeps it serving; `error` then
        # describes that failed attempt, not the live version
        "last_deploy_failed": bool(agent and agent.status == "active" and agent.error),
        "job_id": deployment.job_id if deployment else None,
        "deployment_id": deployment.id if deployment else None,
        "deployment_status": deployment.status if deployment else None,
        # the live runtime version and the releases — this build's (what
        # a repair compares against) and the one the stored spec pins
        "version": agent.version if agent else None,
        "release": release,
        # why `release` is null — this build cannot read the preset's
        # template; install and repair refuse with
        # `409 system_agent.bundle_invalid` carrying the same message
        "release_error": release_error_message,
        "installed_release": installed_release(spec) if agent else None,
        # the model catalog the SERVING snapshot was rendered from (the newest
        # non-failed deployment's pin; None before one) vs the published one —
        # the presets panel's "snapshot states catalog v12, current v14 → Repair" banner
        "catalog_version": {
            "installed": serving_pin(db, agent.id) if agent else None,
            "current": current_catalog_version(db),  # catalog_behind's source
        },
        # the ledger verdict the repair decision and the banner share — a
        # bodiless install / repair of such a preset re-publishes WITHOUT `force`, so the
        # card's "Repair snapshot" action can never answer "already current"
        "snapshot_behind": (agent is not None and catalog_behind(db, agent) is not None),
        # the preset's current/last job (install, repair or uninstall);
        # its log is read through GET /api/system-agents/{key}/jobs/{id} (admin)
        "last_job": _job_summary(_newest(deploy_job, uninstall_job)),
        "model_id": spec.get("model_id"),
        # the spec names the `agent_default` model role as it stood at the last
        # install / repair; `default_changed` says the role has moved since — the card's
        # "model default changed — repair to apply" note; the repair re-publishes it
        "default_changed": default_changed(agent, preset),
        # The in-flight or failed maintenance operation, when one owns the row.
        "operation": operation,
        # Operation-specific server verdicts — the console disables on these, the
        # routes re-check them.
        "can_install": is_admin and not installed and not requirements and holder is None,
        "can_repair": is_admin and settled and not requirements,
        "can_uninstall": is_admin and installed and (
            settled or (agent.status == STATUS_UNINSTALLING and not uninstall_live)
        ),
        "updated_at": agent.updated_at.isoformat() if agent and agent.updated_at else None,
    }


def list_status(db: Session, row: Workspace, *, is_admin: bool) -> list[dict[str, Any]]:
    return [
        preset_status(db, row, preset, is_admin=is_admin)
        for preset in catalogue.PRESETS.values()
    ]


# ---------------------------------------------------------------------------
# install / repair
# ---------------------------------------------------------------------------


@dataclass
class InstallOutcome:
    agent: Agent
    job: Job | None
    deployment: Deployment | None
    created: bool
    changed: bool  # True ⇔ this call started a new job (caller launches it)

    @property
    def status_code(self) -> int:
        return 202 if self.job is not None and self.agent.status == "deploying" else 200


def _require_ready(row: Workspace) -> None:
    missing = workspace_requirements(row)
    if missing:
        raise AppError(
            "system_agent.workspace_not_ready",
            "this workspace cannot host a system preset yet: "
            + "; ".join(m["message"] for m in missing),
            {"requirements": missing, "workspace_id": row.id},
            status_code=409,
        )


def desired_spec(preset: SystemPreset) -> AgentSpec:
    """This build's spec for the preset, proven before any row, job or AWS call. The one
    thing that can be wrong with it is the model: an unset ``agent_default`` role (or a
    role naming a model the catalog no longer offers) is a structured ``422
    system_agent.not_publishable`` naming it, never a 500."""
    try:
        return catalogue.build_spec(preset)
    except ValidationError as exc:
        errors = [
            {"loc": list(e.get("loc") or ()), "msg": str(e.get("msg", ""))}
            for e in exc.errors()
        ]
        raise AppError(
            "system_agent.not_publishable",
            f"preset '{preset.key}' cannot be published as it stands: "
            + "; ".join(e["msg"] for e in errors),
            {"errors": errors, "preset": preset.key},
            status_code=422,
        ) from exc


def _release_pin(preset: SystemPreset) -> dict[str, Any]:
    """The exact release identity of the preset's template, captured BEFORE the queue
    commit (``payload.preset_bundle``).

    A template this build cannot read is a structured ``409
    system_agent.bundle_invalid`` — never a 500: nothing has been claimed or written yet,
    and the status read exposes the same message as ``release_error``."""
    try:
        rel = catalogue.template_release(preset)
        return {"preset_bundle": {"version": rel["version"], "digest": rel["digest"],
                                  "files": rel["files"], "template": preset.template}}
    except Exception as exc:  # noqa: BLE001 — a bad template is a verdict, not a crash
        logger.warning("system preset %s: release unavailable: %s", preset.key, exc)
        raise AppError(
            E_BUNDLE_INVALID,
            f"this build cannot publish preset '{preset.key}' {preset.version}: {exc}",
            {"preset_key": preset.key, "version": preset.version, "reason": str(exc)},
            status_code=409,
        ) from exc


def _in_flight(db: Session, agent: Agent) -> InstallOutcome:
    deployment, job = _latest_job(db, agent)
    return InstallOutcome(agent=agent, job=job, deployment=deployment, created=False,
                          changed=False)


def install_preset(
    db: Session,
    row: Workspace,
    preset: SystemPreset,
    *,
    force: bool = False,
    trigger: str | None = None,
) -> InstallOutcome:
    """Install, or repair, one preset in one workspace. Idempotent.

    * not installed → row + create job (a racing twin collapses onto the winner and
      returns the winner's job)
    * deploying → the in-flight job, never a second one
    * active, same release and same model, not forced → no-op (200, no job) — unless
      the latest deployment pinned an OLDER model catalog than the ledger's
      (``catalog_behind``): that re-publishes exactly like ``force``
    * failed, a newer release, a moved ``agent_default`` role, a behind catalog snapshot,
      or ``force`` → update job (re-publish)

    The only AWS work this starts is the deploy job on a background thread; the request
    itself makes no cloud call.

    ``trigger`` names a non-interactive caller of a repair — ``auto`` for the
    sweep; it rides on the job payload
    (``repair_trigger``) and prefixes ``repair_reason`` so the status read can say so. It
    changes no decision.
    """
    from app.services import model_roles

    # resolve the model roles from the LEDGER, whatever process this
    # is — the bootstrap CLI never ran `load_overrides`, and a preset must never be
    # re-published on env values a console override replaced
    model_roles.ensure_loaded(db)
    _require_ready(row)
    holder = find_name_holder(db, row.id, preset)
    if holder is not None:
        raise AppError(
            "system_agent.name_collision",
            f"an ordinary agent named '{preset.name}' already exists in this workspace; "
            "the preset never adopts it — delete or rename that agent first",
            {"agent_id": holder.id, "agent_name": holder.name, "method": holder.method},
            status_code=409,
        )

    existing = find_installed(db, row.id, preset)
    if existing is not None:
        return _repair(db, existing, preset, force=force, trigger=trigger)

    # the release first: a template this build cannot render is its own 409, and the spec
    # (which names the release) cannot be derived without it
    pin = _release_pin(preset)  # the release identity, before anything is written
    spec = desired_spec(preset)
    agent = Agent(
        workspace_id=row.id,
        name=preset.name,
        method=preset.method,
        status="deploying",
        spec=spec.model_dump(),
        # no creator: a preset is server-owned (`system_key`), whoever asked to install it
        system_key=preset.key,
    )
    db.add(agent)
    try:
        db.flush()
        # row + deployment + job + release pin land in ONE commit
        deployment, job = create_deployment(db, agent, payload_extra=pin)
    except IntegrityError:
        # A concurrent install won the unique index; hand back its row AND its job.
        db.rollback()
        winner = find_installed(db, row.id, preset)
        if winner is None:  # pragma: no cover — the index only fires for a live twin
            raise
        return _in_flight(db, winner)
    logger.info("system preset %s: install job %s in workspace %s", preset.key, job.id, row.id)
    return InstallOutcome(agent=agent, job=job, deployment=deployment, created=True, changed=True)


_CLAIM_ATTEMPTS = 3


def _repair(
    db: Session,
    agent: Agent,
    preset: SystemPreset,
    *,
    force: bool,
    trigger: str | None = None,
) -> InstallOutcome:
    """Re-publish an installed preset on this build's spec.

    The claim is one UPDATE conditioned on the status being taken over AND on the
    row version (``updated_at``) this attempt decided against. A row that changed
    in between fails the compare-and-set: the attempt re-reads the row and decides
    again on the new state. A row that is meanwhile ``deploying`` answers its
    in-flight job.
    """
    for _attempt in range(_CLAIM_ATTEMPTS):
        db.refresh(agent)  # never decide on a stale ORM snapshot
        if agent.status == "deploying":
            return _in_flight(db, agent)  # repeated clicks while a job runs stack nothing
        if agent.status == STATUS_UNINSTALLING:
            _refuse_uninstalling(db, agent, preset)

        stored = dict(agent.spec or {})
        seen = agent.updated_at  # the row version this decision is valid for
        pin = _release_pin(preset)  # before the claim, so nothing is claimed for a bad release
        # the model is resolved again (`build_spec` reads the role NOW)
        desired = desired_spec(preset).model_dump()
        # Compare through the schema so a stored spec that lacks a member
        # (the key is simply absent) equals the same spec re-derived today.
        # an unchanged spec whose latest deployment pinned an OLDER model
        # catalog than the ledger's is NOT current — the rendered snapshot (the eval
        # worker's model tables) is stale, so the repair re-publishes exactly like
        # `force` and records why. Equal / newer pins with an unchanged spec stay a no-op.
        behind = catalog_behind(db, agent)
        spec_changed = desired != _normalized(stored)
        if agent.status == "active" and not force and not spec_changed and behind is None:
            deployment, job = _latest_job(db, agent)
            return InstallOutcome(agent=agent, job=job, deployment=deployment, created=False,
                                  changed=False)
        reasons = []
        if behind is not None:
            reasons.append(f"catalog snapshot behind v{behind[0]} < v{behind[1]}")
        if desired.get("model_id") != stored.get("model_id"):
            # the `agent_default` role moved since the last publish
            reasons.append(
                f"model default changed {stored.get('model_id')} -> {desired.get('model_id')}"
            )
        reason = "; ".join(reasons) or None
        if trigger is not None:
            # a non-interactive repair records who asked and why (a newer release
            # or an added spec member re-derives a different spec; `force` is the rest)
            reason = f"{trigger}: " + (
                reason or ("release update" if spec_changed else "forced re-publish")
            )

        # Durable claim: status AND version, in the same transaction as the job row.
        now = datetime.now(UTC)
        claimed = db.execute(
            update(Agent)
            .where(
                Agent.id == agent.id,
                Agent.status.in_(_CLAIMABLE),
                Agent.updated_at == seen,
            )
            .values(status="deploying", spec=desired, error=None, updated_at=now)
        ).rowcount
        if claimed == 1:
            db.expire(agent)
            # claim + deployment + job + release pin commit together; the behind reason
            # rides on the job payload and the spec snapshot (`note`) as the journal
            deployment, job = create_deployment(
                db, agent, mode="update",
                payload_extra={
                    **pin,
                    **({"repair_reason": reason} if reason else {}),
                    **({"repair_trigger": trigger} if trigger else {}),
                },
                note=reason,
            )
            logger.info(
                "system preset %s: repair job %s for agent %s%s", preset.key, job.id, agent.id,
                f" ({reason})" if reason else "",
            )
            return InstallOutcome(agent=agent, job=job, deployment=deployment, created=False,
                                  changed=True)

        db.rollback()
        db.expire_all()
        current = db.get(Agent, agent.id)
        if current is None or current.status == "deleted":
            raise NotFoundError(
                "system_agent.not_installed", f"'{preset.key}' was uninstalled meanwhile"
            )
        if current.status == STATUS_UNINSTALLING:
            _refuse_uninstalling(db, current, preset)
        if current.status == "deploying":
            return _in_flight(db, current)  # a twin claimed first
        # settled again with a different version: decide again on the new state
        agent = current
    raise AppError(
        "system_agent.conflict",
        f"'{preset.key}' kept changing while this request was being resolved; retry",
        {"agent_id": agent.id},
        status_code=409,
    )


def _normalized(stored: dict[str, Any]) -> dict[str, Any]:
    try:
        return AgentSpec(**stored).model_dump()
    except ValidationError:  # an unreadable stored spec is never "already current"
        return {}


def _refuse_uninstalling(db: Session, agent: Agent, preset: SystemPreset) -> None:
    job = latest_uninstall_job(db, agent.id)
    raise AppError(
        "system_agent.uninstalling",
        f"'{preset.key}' is being uninstalled (or its last uninstall failed and awaits a "
        "retry); install and repair are refused until the teardown completes",
        {
            "agent_id": agent.id,
            "job_id": job.id if job else None,
            "job_status": job.status if job else None,
            "error": job.error if job else None,
        },
        status_code=409,
    )


# ---------------------------------------------------------------------------
# the release pin, proven at job entry
# ---------------------------------------------------------------------------


def assert_job_release_pinned(payload: dict[str, Any] | None, agent: Agent) -> dict[str, Any]:
    """Job-entry guard for every system-preset deploy job, run BEFORE any stage —
    including a resumed job whose stages already succeeded or were skipped.

    The pin must exist and be well-formed; the job's pin, the stored spec's release tag
    and this checkout's template release must agree; and the spec must carry no skill
    bundle at all (the preset's code is its template). Reads may still display such a
    spec; execution fails closed with the repair instruction before any AWS write.
    """
    preset = catalogue.get_preset(agent.system_key or "")
    if preset is None:
        raise RuntimeError(f"unknown system preset key {agent.system_key!r} on agent {agent.id}")
    pinned = (payload or {}).get("preset_bundle")
    if (
        not isinstance(pinned, dict)
        or not isinstance(pinned.get("files"), dict)
        or not pinned.get("digest")
        or not pinned.get("version")
    ):
        raise RuntimeError(
            "this job carries no valid release pin (payload.preset_bundle) — it was not "
            "queued by the preset install/repair route; re-run the install from the "
            "System presets panel so the release identity is pinned with the job"
        )
    current = catalogue.template_release(preset)
    if pinned.get("version") != preset.version or pinned.get("digest") != current["digest"]:
        raise RuntimeError(
            f"queued release mismatch: the job pins v{pinned.get('version')} "
            f"{str(pinned.get('digest'))[:12]}, this checkout renders v{preset.version} "
            f"{current['digest'][:12]} — re-run the preset install (repair) so the pin and the "
            "template are re-derived together"
        )
    tag = catalogue.template_release_from_spec(agent.spec or {})
    if tag != current["tag"]:
        raise RuntimeError(
            f"the stored spec pins template release {tag!r} but this checkout renders "
            f"{current['tag']!r} — re-run the preset install"
        )
    if list((agent.spec or {}).get("skills") or []):
        raise RuntimeError(
            f"a '{preset.template}' preset carries no skill bundle, but the stored spec loads "
            f"{(agent.spec or {}).get('skills')} — re-run the preset install"
        )
    return {"pin": pinned}


# ---------------------------------------------------------------------------
# uninstall: durable claim + job (the worker lives in system_agents/uninstall.py)
# ---------------------------------------------------------------------------


@dataclass
class UninstallOutcome:
    agent: Agent
    job: Job
    started: bool  # True ⇔ this call created the job (caller launches the worker)
    attempt: int


def uninstall_preset(db: Session, row: Workspace, preset: SystemPreset) -> UninstallOutcome:
    """Claim the row for teardown and queue the uninstall job. Idempotent.

    The claim is the non-terminal ``uninstalling`` status: the row keeps its system
    identity (and the partial unique index), so no install or repair can take the
    key while the AWS resources are still being removed. Claim and job commit
    together. A live job is returned as-is; a failed one is retried with a new job;
    only the worker's successful teardown marks the row ``deleted``.
    """
    agent = find_installed(db, row.id, preset)
    if agent is None:
        raise NotFoundError("system_agent.not_installed", f"'{preset.key}' is not installed here")
    if agent.status == "deploying":
        raise AppError(
            "agent.deploy_in_progress",
            "a deployment is in progress for this preset — wait for it to finish",
            status_code=409,
        )
    # a canary that names the preset as an arm (the create path refuses presets as
    # `system-managed`; a stored row may still name one) would route to a torn-down Runtime
    canary_references.refuse_agent_in_use(db, agent)
    previous = latest_uninstall_job(db, agent.id)
    live = previous is not None and previous.status in _LIVE_JOB
    if agent.status == STATUS_UNINSTALLING and live:
        return UninstallOutcome(agent=agent, job=previous, started=False,
                                attempt=(previous.payload or {}).get("attempt", 1))
    attempt = ((previous.payload or {}).get("attempt", 0) + 1) if previous else 1
    now = datetime.now(UTC)
    # Optimistic CAS: the row version is its updated_at as this session read it. Two
    # simultaneous requests (initial or failed-retry) read the same value; the first
    # UPDATE moves it, the second matches 0 rows and adopts the first's job.
    seen = agent.updated_at
    claimed = db.execute(
        update(Agent)
        .where(
            Agent.id == agent.id,
            Agent.status.in_(_UNINSTALLABLE),
            Agent.updated_at == seen,
        )
        .values(status=STATUS_UNINSTALLING, updated_at=now)
    ).rowcount
    if claimed != 1:
        db.rollback()
        db.expire_all()
        current = db.get(Agent, agent.id)
        if current is None or current.status == "deleted":
            raise NotFoundError(
                "system_agent.not_installed", f"'{preset.key}' is not installed here"
            )
        if current.status == STATUS_UNINSTALLING:
            owner = _owner_job(db, current.id)
            if owner is not None and owner.status in _LIVE_JOB:
                return UninstallOutcome(agent=current, job=owner, started=False,
                                        attempt=(owner.payload or {}).get("attempt", 1))
        raise AppError(
            "agent.deploy_in_progress",
            "the preset changed underneath this request — reload and retry",
            status_code=409,
        )
    # a new attempt carries forward only steps the previous one VERIFIED done; the
    # worker re-checks that each carried step names the same exact resource id
    prior_progress = ((previous.payload or {}).get("progress") or {}) if previous else {}
    carried: dict[str, Any] = {}
    for step, entry in prior_progress.items():
        if isinstance(entry, dict) and entry.get("state") == "done":
            carried[step] = entry  # skip-eligible (the worker re-checks the resource id)
    payload: dict[str, Any] = {"agent_id": agent.id, "preset_key": preset.key, "attempt": attempt}
    if carried:
        payload["progress"] = carried
    job = Job(workspace_id=row.id, type=UNINSTALL_JOB_TYPE, payload=payload)
    db.add(job)
    db.commit()  # claim + job together
    db.refresh(agent)
    logger.info("system preset %s: uninstall job %s (attempt %s) for agent %s",
                preset.key, job.id, attempt, agent.id)
    return UninstallOutcome(agent=agent, job=job, started=True, attempt=attempt)
