"""Console accounts for the hermetic suite, without an identity provider.

Accounts only come into being by signing in through the identity provider, and a
`TestClient` has none to go to. These helpers stop one step short of the network: they
call the same service functions the OIDC callback calls once the provider has vouched
for an identity (`users.sign_in_with_identity`, `auth._set_session_cookie`), so the row
and the cookie are exactly what a real sign-in leaves behind. The provider legs
themselves (redirect, code exchange, token validation, back-channel logout) are covered
in `test_oidc_login.py` against a fake provider.

    user_id = accounts.first_sign_in("ada")          # pending row, as after a first sign-in
    accounts.approve("ada")                          # what an administrator's PATCH does
    accounts.sign_in(client, "ada")                  # session cookie on `client`
    user_id = accounts.member(client, "ada")         # the three in one

A member these helpers approve is a BUILDER — every permission granted, as an
administrator would for someone who builds agents — because that is who most of the suite
is about. The product's default is the opposite: an account approved without naming
permissions is a business user (`users.PERMISSION_DEFAULTS`). Pass
`permissions=accounts.BUSINESS` for that one, or approve through `PATCH /api/users/{id}`
as `tests/test_default_member_permissions.py` does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Response
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.routers import auth
from app.services import users as users_service

# A built-in administrator password a production-mode process accepts
# (`core.config.admin_password_problem`). Synthetic; used by tests that run in prod mode.
PROD_ADMIN_PASSWORD = "Synthetic-break-glass-0001"

# What an administrator grants someone who builds: every member permission, explicitly.
BUILDER: dict[str, bool] = dict.fromkeys(users_service.AGENT_PERMISSIONS, True)
# No choice stored: the product's default for a newly approved account.
BUSINESS = None

# The `iss` of every account these helpers create.
ISSUER = "https://idp.test/realms/test"


def subject_of(username: str) -> str:
    """The provider's `sub` for a test account — derived, so helpers agree on it."""
    return f"sub-{username.lower()}"


def email_of(username: str) -> str:
    return f"{username.lower()}@acme-corp.com"


def _resolve(db, username: str, email: str | None):
    return users_service.sign_in_with_identity(
        db,
        issuer=ISSUER,
        subject=subject_of(username),
        email=email or email_of(username),
        preferred_username=username,
        settings=get_settings(),
    )


def first_sign_in(username: str, email: str | None = None) -> str:
    """An identity's first sign-in: leaves a `pending` member row and is refused.

    Returns the new `users.id`.
    """
    db = SessionLocal()
    try:
        try:
            _resolve(db, username, email)
        except AppError as exc:
            assert exc.code == "auth.account_pending", exc.code
        else:
            raise AssertionError(f"{username!r} already has an approved account")
        user = users_service.find_by_identity(db, ISSUER, subject_of(username))
        assert user is not None
        return user.id
    finally:
        db.close()


def approve(
    username: str,
    *,
    role: str = "member",
    workspaces: tuple[str, ...] | list[str] = (DEFAULT_WORKSPACE_ID,),
    valid_days: int | None = 7,
    permissions: dict[str, bool] | None = BUILDER,
) -> str:
    """Approve a pending account the way the Users console does, granting `permissions`
    in the same PATCH (a builder unless told otherwise); returns its `users.id`."""
    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        assert user is not None, username
        patch: dict[str, Any] = {
            "status": users_service.STATUS_ACTIVE,
            "role": role,
            "workspaces": list(workspaces),
            "expires_at": (
                datetime.now(UTC) + timedelta(days=valid_days) if valid_days else None
            ),
        }
        if permissions is not None:
            patch["permissions"] = dict(permissions)
        users_service.apply_patch(db, user, patch, get_settings())
        return user.id
    finally:
        db.close()


def sign_in(client: TestClient, username: str, email: str | None = None) -> dict[str, Any]:
    """Sign `username` in on `client`; raises the callback's `AppError` when the account
    may not (`auth.account_pending` / `auth.account_disabled` / `auth.account_expired`).

    Returns the identity fields `GET /api/auth/status` would now answer.
    """
    db = SessionLocal()
    try:
        user = _resolve(db, username, email)
        users_service.record_login(db, user)
        identity = auth.Identity(
            username=user.username,
            role=user.role,
            email=user.email,
            account_expires_at=users_service.as_utc(user.expires_at),
            user_id=user.id,
            permissions=auth.granted_permissions(user.permissions),
            session_epoch=user.session_epoch or 0,
        )
    finally:
        db.close()
    set_session(client, identity)
    return auth._identity_fields(identity)  # noqa: SLF001


def set_session(client: TestClient, identity: auth.Identity) -> None:
    """Put the session cookie the console would issue for `identity` on `client`, under
    the domain and path a real `Set-Cookie` lands on (so a later sign-out replaces it)."""
    settings = get_settings()
    response = Response()
    auth._set_session_cookie(response, identity, settings)  # noqa: SLF001
    name = auth.COOKIE_NAME
    value = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    host = client.base_url.host
    client.cookies.set(
        name,
        value,
        domain=host if "." in host else f"{host}.local",
        path=auth.SESSION_COOKIE_PATH,
    )


def member(
    client: TestClient,
    username: str,
    email: str | None = None,
    *,
    role: str = "member",
    workspaces: tuple[str, ...] | list[str] = (DEFAULT_WORKSPACE_ID,),
    valid_days: int | None = 7,
    permissions: dict[str, bool] | None = BUILDER,
) -> str:
    """An approved account (a builder unless told otherwise) with a live session on
    `client`; returns its `users.id`."""
    first_sign_in(username, email)
    user_id = approve(username, role=role, workspaces=workspaces, valid_days=valid_days,
                      permissions=permissions)
    sign_in(client, username, email)
    return user_id


# --- `/v1` access credentials ---------------------------------------------------------


def api_credential(
    username: str = "v1-caller",
    *,
    role: str = "member",
    workspaces: tuple[str, ...] | list[str] = (DEFAULT_WORKSPACE_ID,),
    workspace_id: str = DEFAULT_WORKSPACE_ID,
    permissions: dict[str, bool] | None = BUILDER,
    name: str = "test program",
) -> str:
    """A `/v1` access credential of `username` in `workspace_id`, as a confirmed pairing
    leaves it; returns the credential (`Authorization: Bearer …`).

    The account is created and approved when it does not exist yet. Only the ROW is made
    here — a `TestClient` has no identity provider to enter a password at; the walk
    through the provider (pairing, the password asked again, what the credential keeps)
    is `tests/api_access`, against the fake provider."""
    from app.services import api_access

    db = SessionLocal()
    try:
        user = users_service.find_by_username(db, username)
        if user is None:
            db.close()
            first_sign_in(username)
            approve(username, role=role, workspaces=workspaces, permissions=permissions)
            db = SessionLocal()
            user = users_service.find_by_username(db, username)
        assert user is not None and user.status == users_service.STATUS_ACTIVE, username
        _row, raw = api_access.issue(
            db, user=user, workspace_id=workspace_id,
            kept=api_access.Kept(refresh_token=None, idp_session_id=None),
            name=name, origin=api_access.ORIGIN_PAIRING)
        db.commit()
        return raw
    finally:
        db.close()


def bearer(credential: str) -> dict[str, str]:
    """The header a program sends its access credential in."""
    return {"Authorization": f"Bearer {credential}"}


def v1_headers(username: str = "v1-caller", **account: Any) -> dict[str, str]:
    """`bearer(api_credential(username, …))`: the headers of a `/v1` call by that person."""
    return bearer(api_credential(username, **account))
