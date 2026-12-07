"""Governance API — Gateway lifecycle, rate limits, and target synchronization."""

from typing import Any

from fastapi import APIRouter, Depends, Path, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.schemas.governance import RateLimitCreateRequest, RateLimitUpdateRequest
from app.services import gateway_ownership
from app.services import governance as governance_service
from app.services.agentcore.client import control_client
from app.services.creators import Creator

router = APIRouter(prefix="/api", tags=["governance"])

GATEWAY_ID = Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# AWS rateLimitId: 2-64 chars, dots allowed (unlike policy/target ids)
RATE_LIMIT_ID = Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}[A-Za-z0-9]$")
# AWS targetId: exactly 10 alphanumerics
TARGET_ID = Path(pattern=r"^[0-9a-zA-Z]{10}$")


def _environment_gateway(db: Session, ws: WorkspaceScope, gateway_id: str) -> None:
    """Every per-gateway route but the detail asks this first: a gateway this environment
    does not manage (`services/gateway_ownership.py`) answers like one that does not
    exist — to an administrator too, who adopts it before doing anything with it — and the
    cloud is not asked about it."""
    gateway_ownership.require_managed(ws.context, gateway_id, db)


@router.get("/governance/gateways")
def get_gateways(
    request: Request,
    refresh: bool = False,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The environment's gateways. An administrator is also shown the account's other MCP
    gateways, apart (`unmanaged_gateways`: detected, not this environment's — to adopt
    from); for a member that list is empty and the account is not listed at all."""
    return {
        **governance_service.list_gateway_views(
            control_client(ws.context),
            ws.context,
            account=require_identity(request).is_admin,
            refresh=refresh,
        ),
        # one console session scopes exactly one account/region
        "account_id": ws.context.account_id or None,
        "region": ws.context.region,
    }


@router.get("/governance/gateways/{gateway_id}")
def get_gateway_detail(
    request: Request,
    gateway_id: str = GATEWAY_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """One of the environment's gateways. An administrator may also open another gateway
    of the account (`managed: false`), to decide whether to adopt it."""
    if not require_identity(request).is_admin:
        _environment_gateway(db, ws, gateway_id)
    return governance_service.gateway_detail(
        control_client(ws.context),
        gateway_id,
        ws.context,
    )


@router.post("/governance/gateways/{gateway_id}/manage")
def manage_gateway(
    request: Request,
    gateway_id: str = GATEWAY_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Adopt a gateway of this account into the environment. Administrator-only (route
    policy): it is the decision that lets members list it, limit it, import its targets
    and give it to their agents. A ledger record — nothing is written on the gateway."""
    gateway = governance_service.require_gateway(control_client(ws.context), gateway_id)
    gateway_ownership.adopt(db, ws.context, gateway, creator=Creator.of_request(request))
    governance_service.invalidate_gateway_cache()
    return {"gateway_id": gateway_id, "managed": True}


@router.delete("/governance/gateways/{gateway_id}/manage")
def unmanage_gateway(
    gateway_id: str = GATEWAY_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Release an adopted gateway (administrator-only). The environment's own gateway is
    always managed: 409 `governance.gateway_platform`."""
    gateway_ownership.release(db, ws.context, gateway_id)
    governance_service.invalidate_gateway_cache()
    return {"gateway_id": gateway_id, "managed": False}


@router.get("/governance/gateways/{gateway_id}/rate-limits")
def get_gateway_rate_limits(
    gateway_id: str = GATEWAY_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    _environment_gateway(db, ws, gateway_id)
    return governance_service.list_rate_limits(control_client(ws.context), gateway_id)


@router.post("/governance/gateways/{gateway_id}/rate-limits", status_code=201)
def create_gateway_rate_limit(
    req: RateLimitCreateRequest,
    gateway_id: str = GATEWAY_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    _environment_gateway(db, ws, gateway_id)
    return governance_service.create_rate_limit(
        db, control_client(ws.context), ws.id, gateway_id, req
    )


@router.put("/governance/gateways/{gateway_id}/rate-limits/{rate_limit_id}")
def update_gateway_rate_limit(
    req: RateLimitUpdateRequest,
    gateway_id: str = GATEWAY_ID,
    rate_limit_id: str = RATE_LIMIT_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    _environment_gateway(db, ws, gateway_id)
    return governance_service.update_rate_limit(
        db, control_client(ws.context), ws.id, gateway_id, rate_limit_id, req
    )


@router.delete("/governance/gateways/{gateway_id}/rate-limits/{rate_limit_id}")
def delete_gateway_rate_limit(
    gateway_id: str = GATEWAY_ID,
    rate_limit_id: str = RATE_LIMIT_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    _environment_gateway(db, ws, gateway_id)
    return governance_service.delete_rate_limit(
        db, control_client(ws.context), ws.id, gateway_id, rate_limit_id
    )


@router.post(
    "/governance/gateways/{gateway_id}/targets/{target_id}/synchronize",
    status_code=202,
)
def synchronize_gateway_target(
    gateway_id: str = GATEWAY_ID,
    target_id: str = TARGET_ID,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    _environment_gateway(db, ws, gateway_id)
    # SynchronizeGatewayTargets answers 202 and the target moves to SYNCHRONIZING;
    # the console polls the gateway detail (no local operation row) for the outcome.
    return governance_service.synchronize_target(
        db, control_client(ws.context), ws.id, gateway_id, target_id
    )
