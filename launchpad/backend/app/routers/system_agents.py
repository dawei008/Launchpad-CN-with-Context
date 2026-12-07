"""System-managed presets API — status (ledger read), admin install/repair, uninstall.

The install route is the *only* way a preset reaches AWS, and it is an explicit,
billable operator action: nothing here runs on startup, and the status read never
touches a cloud client. Authorization comes from ``ROUTE_POLICY`` (GET member, POST /
DELETE admin) plus the same check re-asserted in the handlers, so a table edit alone
cannot open the mutation paths.
"""

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import NotFoundError
from app.deployer.pipeline import start_deploy_async
from app.models.ledger import Job
from app.routers.agents import _agent_out, job_out
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.system_agents import presets as catalogue
from app.system_agents import service
from app.system_agents.uninstall import start_uninstall_async

router = APIRouter(prefix="/api/system-agents", tags=["system-agents"])


class InstallRequest(BaseModel):
    """What an administrator may ask of an install / repair: nothing but that it happens.

    An empty JSON object (``{}``) installs the preset or repairs it when something moved
    (a newer release, the ``agent_default`` model role, the model catalog); the body
    itself is required. Any other member (``name``, ``model_id``, ``skills``, ``tools``,
    ``system_key``, …) is refused with 422 before anything is read or written: the spec
    is the catalogue's and is not reachable from a request body.
    """

    model_config = ConfigDict(extra="forbid")

    # Re-publish even when nothing changed (e.g. after an out-of-band AWS change).
    force: bool = False


def _preset(preset_key: str):
    preset = catalogue.get_preset(preset_key)
    if preset is None:
        raise NotFoundError("system_agent.unknown", f"no system preset named '{preset_key}'")
    return preset


@router.get("")
def list_system_agents(
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    return {
        "workspace_id": ws.id,
        "presets": service.list_status(db, ws.row, is_admin=identity.is_admin),
    }


@router.post("/{preset_key}/install")
def install_system_agent(
    preset_key: str,
    req: InstallRequest,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> Any:
    from app.core.display_time import DisplayTimeJSONResponse

    preset = _preset(preset_key)
    outcome = service.install_preset(db, ws.row, preset, force=req.force)
    db.commit()
    if outcome.job is not None and outcome.changed:  # only the claim winner launches
        start_deploy_async(outcome.job.id)
    body = {
        "agent": _agent_out(outcome.agent, outcome.deployment),
        "job_id": outcome.job.id if outcome.job else None,
        "deployment_id": outcome.deployment.id if outcome.deployment else None,
        "created": outcome.created,
        "changed": outcome.changed,
        "preset": service.preset_status(db, ws.row, preset, is_admin=True),
    }
    return DisplayTimeJSONResponse(status_code=outcome.status_code, content=body)


@router.get("/{preset_key}/jobs/{job_id}")
def get_system_agent_job(
    preset_key: str,
    job_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The preset's install / repair / uninstall job with its log.

    A preset's job may be filed under a workspace id the agents API does not expose, so
    ``GET /api/jobs/{id}`` answers 404 for it; this route resolves the job through the
    preset's own agent row in the caller's workspace instead. Administrator only — the
    log names AWS resources and the install's release pin."""
    preset = _preset(preset_key)
    job = db.get(Job, job_id)
    if job is None or not service.job_belongs_to_preset(db, job, ws.id, preset):
        raise NotFoundError("job.not_found", "job not found")
    return job_out(job)


@router.delete("/{preset_key}")
def uninstall_system_agent(
    preset_key: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    from app.core.display_time import DisplayTimeJSONResponse

    preset = _preset(preset_key)
    outcome = service.uninstall_preset(db, ws.row, preset)
    # The claim owner launches the worker. A repeated request for a job that is still
    # QUEUED launches one too: its worker may have given up waiting for a retiring
    # predecessor's lock, and a queued job must never depend on an app restart. Two
    # workers on one queued job are harmless — the queued→running CAS admits exactly
    # one, the other exits; one thread per request, never a loop.
    if outcome.started or outcome.job.status == "queued":
        start_uninstall_async(outcome.job.id)
    return DisplayTimeJSONResponse(
        status_code=202,
        content={
            "agent": _agent_out(outcome.agent),
            "job_id": outcome.job.id,
            "operation": "uninstall",
            "attempt": outcome.attempt,
            "started": outcome.started,
            "preset": service.preset_status(db, ws.row, preset, is_admin=True),
        },
    )
