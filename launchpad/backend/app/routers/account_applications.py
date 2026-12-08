"""Applying for an account, and deciding the applications.

Two audiences, two prefixes:

* **somebody without an account** — `GET /api/auth/oidc/apply` (PUBLIC, like the sign-in
  legs next to it): a navigation that answers a redirect to the identity provider's own
  registration page. It is an ordinary sign-in request plus the parameter that asks for
  that page, so the provider knows which application the person came from and where to
  send them back; the login name and the password are typed at the provider and never
  reach this backend. Applying creates an account that cannot sign in until an
  administrator approves it; the provider tells the applicant so and nothing comes back
  here. 404 `applications.not_supported` when the provider has no such page for us.
* **an administrator** — `/api/users/applications` (ADMIN in `core/route_policy`): the
  applications that wait, a page at a time, approving or rejecting one, and rejecting
  several at once (`services/idp_applications.py`).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.routers import auth as auth_router
from app.services import identity_provider, idp_applications, oidc
from app.services import users as users_service

router = APIRouter(tags=["account-applications"])

_ID_PATTERN = r"^[A-Za-z0-9-]{1,64}$"
_SEARCH_PATTERN = r"[a-z0-9._-]{1,32}"


@router.get(oidc.APPLY_PATH)
def apply_for_an_account() -> RedirectResponse:
    """302 to the provider's registration page (code + PKCE, like a sign-in)."""
    settings = get_settings()
    auth_router._require_oidc(settings)  # noqa: SLF001 — the sign-in legs' own precondition
    extra = identity_provider.current(settings).registration_request(settings)
    if extra is None:
        raise AppError(
            idp_applications.CODE_NOT_SUPPORTED,
            "Accounts are not applied for through this console",
            status_code=404,
        )
    # A sign-in transaction like any other: should the provider ever answer this request
    # with a code, the callback handles it as the sign-in it then is.
    tx = oidc.new_transaction("/")
    try:
        target = oidc.authorization_url(settings, tx, extra)
    except AppError as exc:
        return auth_router._sso_failure(exc.code, settings)  # noqa: SLF001
    response = auth_router._redirect(target)  # noqa: SLF001
    auth_router._set_oidc_cookie(  # noqa: SLF001
        response,
        auth_router.OIDC_TX_COOKIE,
        auth_router._encode_transaction(tx, settings),  # noqa: SLF001
        oidc.TRANSACTION_TTL_S,
        settings,
    )
    return response


class Approval(BaseModel):
    """What an administrator decides when approving: the same choices as approving a
    pending account in Users, plus the provider's groups to join. Unknown keys are 422."""

    model_config = ConfigDict(extra="forbid")

    # groups at the identity provider, from the list `GET /api/users/applications` gives
    groups: list[str] = Field(default_factory=list, max_length=8)
    workspace_ids: list[str] | None = None
    extend_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: datetime | None = None
    permissions: dict[str, StrictBool] | None = None


@router.get("/api/users/applications")
def list_applications(
    offset: int = Query(default=0, ge=0, le=10_000_000),
    limit: int = Query(default=idp_applications.PAGE_SIZE, ge=1, le=idp_applications.PAGE_MOST),
    q: str | None = Query(default=None, max_length=32),
) -> dict[str, Any]:
    """One page of the applications, by login name; `q` keeps the login names that contain it."""
    search = (q or "").strip().lower() or None
    if search is not None and not re.fullmatch(_SEARCH_PATTERN, search):
        raise AppError(
            "validation.invalid_request",
            "q is a part of a login name: letters, digits, dots, underscores or hyphens",
            status_code=422,
        )
    return idp_applications.list_pending(get_settings(), offset=offset, limit=limit, q=search)


class NamedApplication(BaseModel):
    """An application as the page listed it: its id, and the login name the administrator read."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=_ID_PATTERN)
    username: str = Field(min_length=1, max_length=64)


class Rejections(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applications: list[NamedApplication] = Field(
        min_length=1, max_length=idp_applications.BATCH_MOST
    )


@router.post("/api/users/applications/reject")
def reject_applications(rejections: Rejections, request: Request) -> dict[str, Any]:
    """Rejects several applications in one call: `{rejected, not_found, refused}`, each a list
    of `{id, username}` (`refused` with `why`: the provider kept that one)."""
    identity = auth_router.require_identity(request)
    named = [{"id": a.id, "username": a.username} for a in rejections.applications]
    if len({a["id"] for a in named}) != len(named):
        raise AppError(
            "validation.invalid_request", "Each application is named once", status_code=422
        )
    return idp_applications.reject_many(
        named, decided_by=identity.username, settings=get_settings()
    )


@router.post("/api/users/applications/{application_id}/approve")
def approve_application(
    application_id: str,
    approval: Approval,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    identity = auth_router.require_identity(request)
    _require_id(application_id)
    sent = {
        key: getattr(approval, key)
        for key in approval.model_fields_set
        if key not in ("groups", "workspace_ids")
    }
    if "workspace_ids" in approval.model_fields_set:
        sent["workspaces"] = approval.workspace_ids
    approved = idp_applications.approve(
        db,
        application_id,
        groups=approval.groups,
        approval=sent,
        decided_by=identity.username,
        settings=get_settings(),
    )
    user = approved.user
    answer = users_service.serialize(
        user, workspaces=users_service.workspace_grants(db, [user.id]).get(user.id, [])
    )
    if approved.data_grants_revoked is not None:
        # how many grants the data service still had for this login name's address, left by
        # an earlier account of the name: taken back before the applicant was let in
        answer["data_grants_revoked"] = approved.data_grants_revoked
    return answer


@router.post("/api/users/applications/{application_id}/reject")
def reject_application(application_id: str, request: Request) -> dict[str, Any]:
    identity = auth_router.require_identity(request)
    _require_id(application_id)
    return idp_applications.reject(
        application_id, decided_by=identity.username, settings=get_settings()
    )


def _require_id(application_id: str) -> None:
    if not re.fullmatch(_ID_PATTERN, application_id):
        raise AppError(
            idp_applications.CODE_NOT_FOUND, "No such application", status_code=404
        )
