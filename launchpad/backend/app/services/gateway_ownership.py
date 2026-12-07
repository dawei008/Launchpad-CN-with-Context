"""Which gateways are this workspace's (the memory rule of `memory_ownership`, for gateways).

A workspace is one AWS account × region, and the account is shared: it can hold the
gateways of other environments of this platform and of other tools. So a gateway is never
this workspace's because the account answers for its id. It is **managed** exactly when it is

* the gateway the workspace's bootstrap recorded (``resources.gateway_id``), or
* named by a ``ManagedGateway`` row — written only when an ADMINISTRATOR adopts a gateway
  of the account (``POST /api/governance/gateways/{id}/manage``).

Everything the console does with a gateway asks here first: the 工具与网关 list and detail,
rate limits, target synchronization, the Registry import, a policy engine's attachment and
the gateway an agent's tools may name (and so its execution role's ``InvokeGateway`` grant).
A member is shown nothing else of the account; an administrator is shown the rest apart, as
*detected, not managed*, to adopt from.

"Managed" is never a tag on the cloud resource: every environment of the account would
read the same tag, and one environment's page would count another's gateway as its own.
No tag is read or written.
"""

import re
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.models.ledger import ManagedGateway, Workspace
from app.services import creators
from app.services.creators import Creator
from app.services.workspace import WorkspaceContext


def own_gateway_id(workspace: WorkspaceContext) -> str:
    """The gateway the workspace's bootstrap recorded, or '': its ``gateway_id``, else the
    id its ``gateway_url`` is the endpoint of (a resource map that carries the URL only)."""
    resources = workspace.resources or {}
    gateway_id = str(resources.get("gateway_id") or "")
    if gateway_id:
        return gateway_id
    match = re.match(
        r"^https://(?P<gateway_id>[0-9a-z-]+)\.gateway\.bedrock-agentcore\."
        + re.escape(workspace.region) + r"\." + re.escape(workspace.dns_suffix) + r"(?:/|$)",
        str(resources.get("gateway_url") or ""),
    )
    return match["gateway_id"] if match else ""


def managed_ids(workspace: WorkspaceContext, db: Session | None = None) -> list[str]:
    """Every gateway id this workspace manages — its own first, then the adopted ones in
    the order they were adopted. A caller without a ledger session (a service the routers
    reach through several layers) gets a short one of its own."""
    session = db if db is not None else SessionLocal()
    try:
        adopted = [
            row.gateway_id for row in session.query(ManagedGateway)
            .filter(ManagedGateway.workspace_id == workspace.id)
            .order_by(ManagedGateway.created_at, ManagedGateway.id)
        ]
    finally:
        if db is None:
            session.close()
    own = own_gateway_id(workspace)
    return list(dict.fromkeys([*([own] if own else []), *adopted]))


def is_managed(workspace: WorkspaceContext, gateway_id: str | None,
               db: Session | None = None) -> bool:
    return bool(gateway_id) and gateway_id in managed_ids(workspace, db)


def not_found(gateway_id: str) -> NotFoundError:
    """What a gateway this workspace does not manage answers — the answer of an id that
    does not exist, so nothing is disclosed about the rest of the account."""
    return NotFoundError("governance.gateway_not_found", f"Gateway {gateway_id} was not found")


def require_managed(workspace: WorkspaceContext, gateway_id: str,
                    db: Session | None = None) -> None:
    """404 unless this workspace manages ``gateway_id`` — asked BEFORE the cloud is."""
    if not is_managed(workspace, gateway_id, db):
        raise not_found(gateway_id)


def rows(db: Session, workspace: WorkspaceContext) -> dict[str, ManagedGateway]:
    """The adoption rows by gateway id (the workspace's own gateway has none)."""
    return {
        row.gateway_id: row for row in db.query(ManagedGateway)
        .filter(ManagedGateway.workspace_id == workspace.id)
    }


def _other_workspace_of(db: Session, workspace: WorkspaceContext, gateway_id: str) -> str | None:
    """The other workspace of this hub whose bootstrap recorded ``gateway_id``, if any."""
    for row in db.query(Workspace).filter(Workspace.id != workspace.id):
        if str((row.resources or {}).get("gateway_id") or "") == gateway_id:
            return row.id
    return None


def adopt(db: Session, workspace: WorkspaceContext, gateway: dict[str, Any], *,
          creator: Creator | None = None) -> None:
    """Record the live gateway ``gateway`` (a ``GetGateway`` answer) as managed; idempotent.

    Refused for a gateway of another account or region (the answer of a missing one) and
    for the gateway another workspace of this hub was bootstrapped with — that one is
    positively somebody else's (409). The adopter is recorded by name only: the gateway
    pre-existed, so it has no owner among the members."""
    gateway_id = str(gateway.get("gatewayId") or "")
    arn = str(gateway.get("gatewayArn") or "").split(":")
    if not gateway_id or len(arn) < 6 or arn[3] != workspace.region or (
            workspace.account_id and arn[4] != workspace.account_id):
        raise not_found(gateway_id)
    if is_managed(workspace, gateway_id, db):
        return
    if _other_workspace_of(db, workspace, gateway_id) is not None:
        raise AppError(
            "governance.gateway_other_environment",
            "this gateway is another environment's own gateway and cannot be adopted",
            {"gateway_id": gateway_id}, status_code=409,
        )
    row = ManagedGateway(workspace_id=workspace.id, gateway_id=gateway_id)
    creators.stamp(row, Creator(user_id=None, name=creator.name) if creator else None)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:  # a racing adopter recorded the same id
        db.rollback()


def release(db: Session, workspace: WorkspaceContext, gateway_id: str) -> None:
    """Forget an adopted gateway. The workspace's own gateway is managed by definition and
    cannot be released (409); neither can one a policy engine is attached to (409)."""
    if gateway_id and gateway_id == own_gateway_id(workspace):
        raise AppError(
            "governance.gateway_platform",
            "this is the environment's own gateway; it is always managed",
            {"gateway_id": gateway_id}, status_code=409,
        )
    from app.services import policy_engines

    if is_managed(workspace, gateway_id, db) and \
            policy_engines.attachment_of(db, gateway_id) is not None:
        # released, it could not be detached any more: the attachment routes take an
        # environment gateway only
        raise AppError(
            "governance.gateway_in_use",
            "a policy engine is attached to this gateway — detach it first",
            {"gateway_id": gateway_id}, status_code=409,
        )
    db.query(ManagedGateway).filter(
        ManagedGateway.workspace_id == workspace.id,
        ManagedGateway.gateway_id == gateway_id,
    ).delete()
    db.commit()


def live_gateways(control: Any, workspace: WorkspaceContext,
                  db: Session | None = None) -> list[dict[str, Any]]:
    """``GetGateway`` of every managed MCP gateway that still exists, the workspace's own
    first. The account is not listed: an id this workspace does not manage is never read."""
    details: list[dict[str, Any]] = []
    for gateway_id in managed_ids(workspace, db):
        try:
            detail = control.get_gateway(gatewayIdentifier=gateway_id)
        except control.exceptions.ResourceNotFoundException:
            continue  # recorded here, gone from the account
        if detail.get("protocolType") == "MCP":
            details.append(detail)
    return details
