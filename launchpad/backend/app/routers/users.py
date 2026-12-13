"""Admin-only console user management (identity-provider accounts + statistics).

Accounts are never created here: a `users` row appears, `pending`, the first time its
owner signs in through the identity provider, and an administrator approves it with
`PATCH /api/users/{id} {"status": "active"}`. Credentials are the provider's — there is
no password to reset and no lockout to clear on this side.

Every route is `ADMIN` in `core/route_policy.ROUTE_POLICY`, enforced by the app-level
`enforce_route_policy` dependency before any handler runs: an administrator identity is the
built-in admin, an admin-role account, or — when the console gate is disabled
entirely — the implicit local operator. The handlers do not repeat the check.
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import SQLITE_MAX_INT, get_db
from app.core.errors import AppError
from app.routers.auth import require_identity
from app.services import idp_applications, idp_directory, memory_access, person_memory
from app.services import users as users_service

router = APIRouter(prefix="/api/users", tags=["users"])


class UserPatch(BaseModel):
    """Partial admin update. Only the keys actually sent are applied, so
    `{"expires_at": null}` means "never expires" while omitting it keeps the
    current validity. Unknown keys are 422: a mistyped field such as
    `expire_at` would otherwise be ignored, and the admin would see 200 and no change."""

    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    role: str | None = None
    extend_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: datetime | None = None
    # {permission_key: bool}; unsent keys keep their stored choice, null forgets
    # every choice (each key back to its default). Strict so "no"/"0" cannot coerce into a denial.
    permissions: dict[str, StrictBool] | None = None
    # Full replacement of the account's workspace grants (null clears them) —
    # the per-user shape. `PUT /api/workspaces/{id}/grants` is the workspace-side
    # bulk one; both write only `user_workspaces`.
    workspaces: list[str] | None = None
    # The approval dialog grants workspaces in the SAME
    # call — `{"status": "active", "workspace_ids": [...]}` — so a freshly approved
    # member never sits with an account and nothing to open. The same full
    # replacement as `workspaces` (one write path for grants); sending both is 422.
    workspace_ids: list[str] | None = None

    @model_validator(mode="after")
    def _require_one_field(self) -> "UserPatch":
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        if {"workspaces", "workspace_ids"} <= self.model_fields_set:
            raise ValueError("send either workspaces or workspace_ids, not both")
        return self


@router.get("")
def list_users(
    q: str | None = None,
    status: str = "all",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=SQLITE_MAX_INT),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if status not in users_service.STATUS_FILTERS:
        raise AppError(
            "validation.invalid_request",
            f"status must be one of {', '.join(users_service.STATUS_FILTERS)}",
            status_code=422,
        )
    page = users_service.list_users(db, q=q, status=status, limit=limit, offset=offset)
    return {
        "items": page.items,
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
    }


@router.get("/stats")
def user_stats(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    settings = get_settings()
    return {
        **users_service.compute_stats(db, settings),
        # Whether deleting an account here deletes it at the identity provider as well
        # (the provider has an applications function). Where it does not, only the console
        # account goes, and the Users page says so before the administrator confirms.
        "deletes_identity": idp_applications.supported(settings),
    }


@router.get("/{user_id}/groups")
def user_groups(
    user_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """The groups the account is in at the identity provider, by their bare names.

    The data service grants roles to groups as well as to people (`Group::<name>`, the
    name its tokens list), so an administrator who reads what one person may reach there
    has to know the person's groups. The console keeps none: this asks the provider's
    directory (`idp_directory.lookup`, the read the periodic check makes) and changes
    nothing. `known` is false when the directory did not say — no directory with this
    provider, the call failed, the account is not there, or the address is held by ANOTHER
    account there today (deleted and opened again: its groups are not this account's) — and
    `groups` is then empty: never read an empty list as "in no group" without it."""
    user = users_service.get_user(db, user_id)
    standing = idp_directory.lookup(user.email, get_settings())
    unknown = {"known": False, "groups": []}
    if standing is None or not standing.exists or standing.group_names is None:
        return unknown
    # accounts are keyed by the provider's subject, never by the address: what the directory
    # says about the address is this account's only while the same identity holds it
    if standing.subject and user.idp_subject and standing.subject != user.idp_subject:
        return unknown
    return {"known": True, "groups": sorted(standing.group_names)}


@router.patch("/{user_id}")
def update_user(
    user_id: str,
    patch: UserPatch,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    user = users_service.get_user(db, user_id)
    sent = {key: getattr(patch, key) for key in patch.model_fields_set}
    if "workspace_ids" in sent:
        sent["workspaces"] = sent.pop("workspace_ids")
    users_service.apply_patch(db, user, sent, get_settings())
    return users_service.serialize(
        user, workspaces=users_service.workspace_grants(db, [user.id]).get(user.id, [])
    )


@router.delete("/{user_id}")
def delete_user(
    user_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Delete an account on both sides, or not at all.

    In this order, so that no failure leaves half of it: what the console itself refuses
    (a self-delete, the last administrator row) is refused first, with nothing changed;
    then the account at the identity provider is deleted (`idp_applications.delete_identity`
    — a refusal or an outage there ends the request, with nothing changed); only then the
    console account goes. `identity` in the answer says what became of the provider's
    account: `deleted`, `absent` (it was gone already) or `unmanaged` (this provider's
    accounts are not the console's to delete: the person can sign in again and is then a
    new pending account).

    What the data service granted the person goes with the provider's account, before it:
    the provider's function has the data service take the grants back, and
    `data_grants_revoked` says how many (absent where the function did not say — no data
    service there, or `unmanaged`). The console reads and writes no grant itself. The
    only owner of a data domain is not deleted: 409 `users.sole_data_owner` names the
    domains, with nothing changed.

    What agents remember about the person — the memory filed under their user name — is
    deleted once the account is: `memory` in the answer (an environment with the memory
    substrate) counts the agent partitions, objects and records removed, and lists in
    `failed` what could not be (the account stays deleted). An account that is only
    disabled keeps its memory."""
    identity = require_identity(request)
    settings = get_settings()
    user = users_service.get_user(db, user_id)
    username = user.username
    users_service.require_deletable(db, user, actor_user_id=identity.user_id)
    outcome = idp_applications.delete_identity(
        user, decided_by=identity.username, settings=settings
    )
    users_service.delete_user(
        db,
        user,
        actor_user_id=identity.user_id,
        identity_gone=outcome.identity == idp_applications.IDENTITY_DELETED,
    )
    answer: dict[str, Any] = {"ok": True, "identity": outcome.identity}
    if outcome.data_grants_revoked is not None:
        answer["data_grants_revoked"] = outcome.data_grants_revoked
    # the account is gone: what agents remember about the person goes too, or the next
    # account of that name is recalled it (`services/person_memory.py`). Never fails the
    # delete — what could not be removed is said in the answer and stays listed by
    # `scripts/agent-memory.sh unowned`.
    workspaces = list(memory_access.contexts(db).values())
    if workspaces:
        answer["memory"] = person_memory.purge(workspaces, username).as_dict()
    return answer
