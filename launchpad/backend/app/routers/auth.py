"""Console authentication: unified sign-in plus the built-in admin.

Two ways in, one session cookie:

* **everyone** signs in at the shared identity provider (OpenID Connect, Authorization
  Code + PKCE; `services/oidc.py`). This backend exchanges the code, validates the ID
  token and maps (`iss`, `sub`) to a `users` row (`services/users.sign_in_with_identity`):
  a first sign-in creates a `pending` row that an administrator approves in the Users
  console. No token ever reaches the browser;
* the **built-in admin**, config-driven (`auth_username`/`auth_password`), signs in with
  its local password. It has no `users` row and no identity at the provider, so it can
  never be locked out — it is the way in while the provider is down, and it approves the
  first accounts of a new installation. It is the ONLY local password there is.

Either way the console issues its own cookie, which carries the subject (username) and
its own expiry, signed as one unit. The *role* is deliberately not in the cookie:
authorization is resolved per request from the ledger row, so demoting, disabling or
expiring an account takes effect immediately instead of when the cookie lapses. The
provider only answers "who is this"; it is not asked again until the next sign-in.
"""

import base64
import binascii
import dataclasses
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.core.display_time import DisplayTimeJSONResponse
from app.core.errors import AppError, envelope
from app.models.ledger import User
from app.services import (
    coa_delegation,
    idp_applications,
    idp_directory,
    login_guard,
    oidc,
    provider_roles,
)
from app.services import users as users_service

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger("launchpad.auth")

COOKIE_NAME = "launchpad_session"
# The session cookie is sent to the console's own API and nowhere else. A cookie is
# scoped by host and path but NOT by port, so with `/` it would also travel to whatever
# else answers on this host — the identity provider on another port, or under `/idp`.
SESSION_COOKIE_PATH = "/api"
# Default (and longest allowed) absolute session lifetime; the effective value is
# `Settings.auth_session_ttl_seconds` — read it through `session_ttl_seconds()`.
SESSION_TTL_SECONDS = 8 * 3600
# A v3 cookie binds a session to the account's IMMUTABLE ``users.id`` (the username
# alone would keep a deleted-and-recreated username's cookie valid for the NEW
# account) and to the session epoch: an account's ``users.session_epoch`` (bumped
# when the provider reports the identity's session ended, or an administrator disables
# the account), or a digest of the configured password for the built-in admin — so
# either event signs the account's sessions out at once. A cookie of another version is refused.
_COOKIE_VERSION = "3"

# The cookies of a sign-in through the provider, all HttpOnly and scoped to these routes:
# the sign-in transaction (state, nonce, PKCE verifier — encrypted, ten minutes), and the
# opaque handle of the `oidc_sessions` row that keeps the ID token for the provider's
# logout. A transaction has a cookie of its own, named after a digest of its `state`
# (`oidc_tx_cookie`): a browser that opens several tabs without a session starts as many
# sign-ins at once, and each callback finds its own transaction by the `state` it brings.
OIDC_TX_COOKIE = "launchpad_oidc_tx"
# What the transactions in flight of one browser may take, together, of the Cookie header the
# browser sends to /api/auth/*; a start beyond either bound drops the oldest first.
#
# The bytes: the product's nginx site (infra/ec2/nginx-site.sh) sets no
# large_client_header_buffers, so nginx keeps its default of 4 buffers of 8 KB and answers
# 400 to a request whose one header line passes 8,192 bytes, the Cookie line included; at
# that point every /api/auth/* request of the browser fails until the cookies expire. The
# same line carries the session cookie and the provider-session handle (under 300 bytes
# together) and the transactions of sign-ins started at the same moment in other tabs, which
# do not see each other's cookies: the transactions a start leaves get half the line, 4,096
# bytes, counted as the browser writes them ("name=value; ").
# The count: eight is more tabs than a browser restores at once to sign in.
OIDC_TX_BYTES_MOST = 4096
OIDC_TX_MOST = 8
# A transaction's size is set by the page it returns to (its `next`): about 270 bytes for a
# short path, 610 for 256 characters, 1,640 for the 1,024 `oidc.safe_next_path` allows.
# A longer `next` is not carried: that sign-in lands on `/`, and a transaction stays small
# enough for six to fit the budget (and far below the 4,096 bytes a browser keeps of one cookie).
OIDC_TX_NEXT_MOST = 256
OIDC_SESSION_COOKIE = "launchpad_oidc_session"
OIDC_COOKIE_PATH = "/api/auth"

_OPEN_API_PATHS = {
    "/api/auth/login",
    "/api/auth/status",
    "/api/health",
    # the provider sign-in legs run before any session exists; the back-channel logout
    # is called by the provider itself and authenticated by its signed logout token
    oidc.LOGIN_PATH,
    oidc.CALLBACK_PATH,
    oidc.BACKCHANNEL_LOGOUT_PATH,
    # somebody without an account, on the way to the provider's registration page
    # (routers/account_applications.py)
    oidc.APPLY_PATH,
}

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

# Member-grantable capabilities (route_policy `perm:` values). A member holds a key when
# an administrator granted it, or — with no choice stored — when its default says so
# (`users_service.PERMISSION_DEFAULTS`: a new member is a business user and holds only
# `identity.grant`). Admins (and the config-driven built-in admin) implicitly hold all.
AGENT_PERMISSIONS = users_service.AGENT_PERMISSIONS


def granted_permissions(overrides: dict[str, bool] | None) -> frozenset[str]:
    """The granted keys for a member row's `permissions` column value."""
    return frozenset(
        key for key in AGENT_PERMISSIONS
        if users_service.permission_granted(overrides, key)
    )


@dataclass(frozen=True)
class Identity:
    """The resolved caller behind a valid session cookie."""

    username: str
    role: str
    email: str | None = None
    account_expires_at: datetime | None = None
    user_id: str | None = None  # None for the config-driven admin
    # a MEMBER's granted keys (`granted_permissions`); nothing unless named — an
    # administrator holds every key by role, see `granted`
    permissions: frozenset[str] = frozenset()
    session_epoch: int = 0  # `users` accounts: users.session_epoch at issue time

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def granted(self) -> frozenset[str]:
        """Every key this caller holds: all of them for an administrator."""
        return frozenset(AGENT_PERMISSIONS) if self.is_admin else self.permissions

    def can(self, permission: str) -> bool:
        return permission in self.granted


def _password(settings: Settings | None = None) -> str | None:
    secret = (settings or get_settings()).auth_password
    if secret is None:
        return None
    return secret.get_secret_value() or None


def enabled(settings: Settings | None = None) -> bool:
    return _password(settings) is not None


def cookie_secure(settings: Settings | None = None) -> bool:
    """Whether the session cookie carries `Secure`.

    Production is secure by default, and so is every console that signs users in at an
    identity provider (its public address is https by validation, and the sign-in
    transaction must never travel in the clear whatever the run mode says);
    `auth_cookie_secure` can still force it on in dev. Deliberately not a hardcoded True:
    local smoke tests serve plain HTTP, and a `Secure` cookie there is silently never
    sent back.
    """
    current = settings or get_settings()
    return current.auth_cookie_secure or current.run_mode == "prod" or oidc.enabled(current)


def session_ttl_seconds(settings: Settings | None = None) -> int:
    """Absolute lifetime of a freshly issued session cookie (not an idle timeout: the
    signed expiry is never refreshed on activity — see `docs/cn/interfaces/
    users-and-ownership.md` §8)."""
    return int((settings or get_settings()).auth_session_ttl_seconds)


_SECRET_LOCK = threading.Lock()
_SECRET_CACHE: dict[str, str] = {}


def _generate_session_secret_file(path: Path) -> str:
    """Create `path` 0600 with a fresh 32-byte hex secret; return the winner's content.

    `O_EXCL` makes two processes starting at once agree on one secret: the loser
    reads what the winner wrote.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    candidate = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(candidate + "\n")
    logger.warning("session secret generated at %s (every existing session is signed out)", path)
    return candidate


def session_secret(settings: Settings | None = None) -> str:
    """The cookie-signing secret.

    `LAUNCHPAD_SESSION_SECRET` wins when set; otherwise the secret lives in
    `session_secret_file` (default `data/session_secret`, 0600), generated on first
    start. Cached per path so the hot path never touches the disk; rotating = set a
    new env value, or delete the file and restart. The secret is deliberately NOT
    derived from the admin password: a password rotation keeps sessions,
    and a leaked password does not let anyone forge a cookie offline.
    """
    current = settings or get_settings()
    if current.session_secret is not None and current.session_secret.get_secret_value():
        return current.session_secret.get_secret_value()
    path_text = current.session_secret_file
    with _SECRET_LOCK:
        cached = _SECRET_CACHE.get(path_text)
        if cached:
            return cached
        path = Path(path_text)
        value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        if not value:
            if path.exists():
                path.unlink()  # empty / truncated file: regenerate rather than sign with ""
            value = _generate_session_secret_file(path)
        _SECRET_CACHE[path_text] = value
        return value


def reset_session_secret_cache() -> None:
    """Forget the cached secret so the next cookie re-reads env / file (tests, rotation)."""
    with _SECRET_LOCK:
        _SECRET_CACHE.clear()


def _signing_key(settings: Settings | None = None) -> bytes:
    material = f"agentcore-launchpad-session:{session_secret(settings)}"
    return hashlib.sha256(material.encode("utf-8")).digest()


_ADMIN_GENERATION_LOCK = threading.Lock()
_ADMIN_GENERATION_CACHE: dict[str, int] = {}


def _admin_generation_path(settings: Settings) -> Path:
    return Path(settings.session_secret_file).with_name("admin_session_generation")


def admin_session_generation(settings: Settings | None = None) -> int:
    """How many times the built-in admin's sessions were ended (sign-out). The admin has no
    `users` row to carry a session epoch, so the counter lives in a small file beside the
    session secret — a restart must not bring a signed-out cookie back. Cached per path:
    one uvicorn worker, and the hot path never touches the disk."""
    current = settings or get_settings()
    path = _admin_generation_path(current)
    key = str(path)
    with _ADMIN_GENERATION_LOCK:
        if key not in _ADMIN_GENERATION_CACHE:
            try:
                value = int(path.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                value = 0
            _ADMIN_GENERATION_CACHE[key] = value
        return _ADMIN_GENERATION_CACHE[key]


def end_admin_sessions(settings: Settings | None = None) -> None:
    """End every session of the built-in admin: bump the persisted generation."""
    current = settings or get_settings()
    path = _admin_generation_path(current)
    value = admin_session_generation(current) + 1
    with _ADMIN_GENERATION_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(f"{value}\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _ADMIN_GENERATION_CACHE[str(path)] = value


def reset_admin_generation_cache() -> None:
    """Forget the cached counter so the next request re-reads the file (tests)."""
    with _ADMIN_GENERATION_LOCK:
        _ADMIN_GENERATION_CACHE.clear()


def admin_session_epoch(settings: Settings | None = None) -> str:
    """The built-in admin's epoch: a digest of its configured password and of the sign-out
    counter, so rotating the password — or signing out — invalidates its sessions even
    though it has no `users` row to bump."""
    current = settings or get_settings()
    material = (
        f"agentcore-launchpad-admin-epoch:{_password(current) or ''}"
        f":{admin_session_generation(current)}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _encode_payload(
    subject: str, expiry: int, user_id: str | None = None, epoch: str = ""
) -> str:
    # ``user_id`` is empty for the row-less config admin — its own stable principal.
    raw = f"{_COOKIE_VERSION}:{subject}:{user_id or ''}:{epoch}:{expiry}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign(payload: str, settings: Settings | None = None) -> str:
    signature = hmac.new(
        _signing_key(settings), payload.encode("ascii"), hashlib.sha256
    )
    return f"{payload}.{signature.hexdigest()}"


def _issue(
    subject: str,
    expiry: int,
    settings: Settings | None = None,
    user_id: str | None = None,
    epoch: str | None = None,
) -> str:
    # Default epoch = the one a freshly issued cookie would carry today, so tests that
    # mint a cookie by hand keep working while a password rotation still ends it.
    if epoch is None:
        epoch = admin_session_epoch(settings) if user_id is None else "0"
    return _sign(_encode_payload(subject, expiry, user_id, epoch), settings)


def _decode(
    cookie: str | None, settings: Settings | None = None
) -> tuple[str, str | None, str, int] | None:
    """`(subject, user_id | None, epoch, expiry)` for an authentic, unexpired v3 cookie."""
    if not cookie or "." not in cookie:
        return None
    payload = cookie.rpartition(".")[0]
    if not hmac.compare_digest(cookie, _sign(payload, settings)):
        return None
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    version, _, rest = raw.partition(":")
    head, _, expiry_text = rest.rpartition(":")
    head, _, epoch = head.rpartition(":")
    subject, _, user_id = head.rpartition(":")
    if version != _COOKIE_VERSION or not subject or not expiry_text.isdigit():
        return None
    expiry = int(expiry_text)
    return (subject, user_id or None, epoch, expiry) if expiry > time.time() else None


# Why a session this console signed is not accepted any more — what the sign-in page then
# says first. Told only to a request that carries the cookie:
# its holder was signed in as that account, so nothing here says anything about a login
# name to somebody who merely knows one.
ENDED_ACCOUNT_DISABLED = "auth.account_disabled"
ENDED_ACCOUNT_EXPIRED = "auth.account_expired"
ENDED_ACCOUNT_REMOVED = "auth.account_removed"
# signed out (here, in another tab, at the provider), or ended by a change to the account
ENDED_SESSION = "auth.session_ended"


def _resolve_session(
    request: Request,
    settings: Settings,
    db: Session | None = None,
) -> tuple[Identity | None, str | None]:
    """The caller, or — for a cookie this console signed that is not accepted any more —
    why not (one of the `ENDED_*` codes). `(None, None)` for everything else: no cookie, a
    tampered or run-out one."""
    decoded = _decode(request.cookies.get(COOKIE_NAME), settings)
    if decoded is None:
        return None, None
    subject, user_id, epoch, _ = decoded
    if user_id is None and hmac.compare_digest(
        subject.encode("utf-8"), settings.auth_username.encode("utf-8")
    ):
        # the admin's epoch is its password digest: a rotation ends every admin session
        if not hmac.compare_digest(epoch.encode("ascii"), admin_session_epoch(settings).encode()):
            return None, ENDED_SESSION
        return Identity(username=settings.auth_username, role=ROLE_ADMIN), None
    if user_id is None:
        return None, None  # a `users` account's session always names its user id

    owned = db is None
    session = db or SessionLocal()
    try:
        # Resolved by the immutable id, then the display name must still match: a
        # deleted account's cookie names an id that no longer exists, and never a
        # new account that was given the same username.
        user = session.get(User, user_id)
        if user is None or user.username_key != users_service.normalize_username(subject).lower():
            return None, ENDED_ACCOUNT_REMOVED
        if user.status != "active":
            return None, ENDED_ACCOUNT_DISABLED
        if users_service.is_expired(user):
            return None, ENDED_ACCOUNT_EXPIRED
        if epoch != str(user.session_epoch or 0):
            # issued before the account's sessions were last ended
            return None, ENDED_SESSION
        return Identity(
            username=user.username,
            role=user.role,
            email=user.email,
            account_expires_at=users_service.as_utc(user.expires_at),
            user_id=user.id,
            permissions=granted_permissions(user.permissions),
            # equal to the cookie's, checked above: what a per-session cache keys on
            session_epoch=user.session_epoch or 0,
        ), None
    finally:
        if owned:
            session.close()


def resolve_identity(
    request: Request,
    settings: Settings | None = None,
    db: Session | None = None,
) -> Identity | None:
    """Resolve the caller, or None when the session must be rejected.

    Rejected: missing/tampered/expired cookie, unknown subject, disabled account,
    expired account. The config admin short-circuits before any DB access, so the
    single-operator deployment stays database-free on the hot path.
    """
    return _resolve_session(request, settings or get_settings(), db)[0]


def _required(reason: str | None) -> dict[str, Any]:
    """The body of `401 auth.required`; `detail.reason` when the session was ended."""
    return envelope(
        "auth.required", "Authentication required", {"reason": reason} if reason else None
    )


OPEN_CONSOLE_REMEDY = (
    "This console has no authentication configured and refuses non-local "
    "requests. Set auth_password in config/launchpad.yaml (or "
    "LAUNCHPAD_AUTH_PASSWORD) to enable the login gate, or set "
    "LAUNCHPAD_ALLOW_OPEN_CONSOLE=true to accept an open console."
)


def _peer_is_loopback(request: Request) -> bool:
    """Whether the request's *transport peer* is loopback.

    Deliberately ignores `X-Forwarded-For`: a spoofable header would make this
    check decorative. The consequence is that a reverse proxy on the same host
    presents as 127.0.0.1 and is trusted — the same trust the console already
    places in localhost, and it never applies to the real production path, where
    authentication is enabled and this branch does not run.
    """
    client = request.client
    if client is None or not client.host:
        # ASGI transports without a peer (in-process calls) are local by nature.
        return True
    try:
        return ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        # Not an IP literal (e.g. a unix socket or a test transport) — treat it
        # as non-local so the guard fails closed.
        return False


def _is_guarded_api_path(path: str) -> bool:
    return (path == "/api" or path.startswith("/api/")) and path not in _OPEN_API_PATHS


async def auth_middleware(request: Request, call_next: Any) -> Any:
    """Require a live console session while leaving health and /v1 intact.

    Two guards, in order: an unauthenticated console may only be reached from
    loopback, and an authenticated one needs a live session. The first is
    checked per request rather than at startup because that is the only place the
    real peer is known — `create_app()` cannot see uvicorn's `--host`, so a
    startup-only check is bypassable by launching uvicorn directly.
    """
    settings = get_settings()
    if request.method != "OPTIONS":
        path = app_path(request)
        if _is_guarded_api_path(path):
            if not enabled(settings):
                if not settings.allow_open_console and not _peer_is_loopback(request):
                    return DisplayTimeJSONResponse(
                        status_code=403,
                        content=envelope("auth.open_console_refused", OPEN_CONSOLE_REMEDY),
                    )
            else:
                identity, ended = _resolve_session(request, settings)
                if identity is None:
                    return DisplayTimeJSONResponse(status_code=401, content=_required(ended))
                # Route-policy dependencies run after this middleware and need
                # the same live identity. Reuse it instead of opening a second
                # ledger session for every authenticated request.
                request.state.identity = identity
    return await call_next(request)


def require_identity(request: Request, settings: Settings | None = None) -> Identity:
    """Identity of the caller; the middleware has already rejected non-sessions."""
    current = settings or get_settings()
    if not enabled(current):
        # Gate disabled: the whole console is open, so the local operator is
        # treated as the built-in admin.
        return Identity(username=current.auth_username, role=ROLE_ADMIN)
    cached = getattr(request.state, "identity", None)
    if isinstance(cached, Identity):
        return cached
    identity = resolve_identity(request, current)
    if identity is None:
        raise AppError("auth.required", "Authentication required", status_code=401)
    return identity


def app_path(request: Request) -> str:
    """The request path as the app's routes see it — `request.url.path` minus the ASGI
    `root_path`. Starlette routes on the stripped path, while
    `url.path` keeps the prefix, so a prefix test on the raw `url.path` would skip every
    `/api` guard once a `root_path` is configured. `create_app()` sets none today (pinned by
    `tests/test_route_policy.py`); this keeps both guards right if one is ever set."""
    path = request.url.path
    root = (request.scope.get("root_path") or "").rstrip("/")
    if root and (path == root or path.startswith(f"{root}/")):
        path = path[len(root):] or "/"
    return path


def require_admin(request: Request) -> Identity:
    identity = require_identity(request)
    if not identity.is_admin:
        raise AppError(
            "auth.forbidden",
            "This action requires an administrator account",
            status_code=403,
        )
    return identity


def require_permission(request: Request, permission: str) -> Identity:
    """Admin always passes; a member needs the permission (granted to it, or on by
    default — `users_service.PERMISSION_DEFAULTS`)."""
    identity = require_identity(request)
    if not identity.can(permission):
        raise AppError(
            "auth.permission_required",
            f"This action requires the '{permission}' permission",
            {"permission": permission},
            status_code=403,
        )
    return identity


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def _identity_fields(identity: Identity | None) -> dict[str, Any]:
    if identity is None:
        return {
            "username": None,
            "user_id": None,
            "role": None,
            "email": None,
            "account_expires_at": None,
            "permissions": [],
        }
    return {
        "username": identity.username,
        # the ownership key (`users.id`) the console compares `created_by` against to
        # offer creator-only actions; None for the row-less config admin
        "user_id": identity.user_id,
        "role": identity.role,
        "email": identity.email,
        "account_expires_at": (
            identity.account_expires_at.isoformat()
            if identity.account_expires_at
            else None
        ),
        "permissions": sorted(identity.granted),
    }


@router.get("/status")
def status(request: Request, response: Response) -> dict[str, Any]:
    # who is signed in, read on every page load and acted on at once: never from a cache
    response.headers["Cache-Control"] = "no-store"
    settings = get_settings()
    required = enabled(settings)
    identity, ended = (
        (Identity(username=settings.auth_username, role=ROLE_ADMIN), None)
        if not required
        else _resolve_session(request, settings)
    )
    # Nothing about the configured identity is disclosed before authentication.
    return {
        "auth_required": required,
        "authenticated": identity is not None,
        # Where the console sends the browser to sign in (a NAVIGATION with
        # `?next=<path>`, not a fetch target); null = no provider is configured and
        # only the built-in administrator can sign in.
        "sso_login_url": oidc.LOGIN_PATH if required and oidc.enabled(settings) else None,
        # Where the sign-in page sends somebody who has no account (a NAVIGATION, like
        # the above); null = accounts are not applied for through this console.
        "apply_url": oidc.APPLY_PATH if required and idp_applications.offered(settings) else None,
        # Why the session this request still carries was ended (`ENDED_*`), for the sign-in
        # page to say first; null for a request without a session of this console's.
        "session_ended": ended,
        **_identity_fields(identity if required else None),
    }


@router.post("/login")
def login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    """The built-in administrator's local sign-in — the only password this console checks.

    Every other account signs in at the identity provider (`/api/auth/oidc/login`), so a
    name other than the configured one is the same 401 as a wrong password and nothing
    here reads the `users` table. The per-peer window is checked BEFORE the password: once
    a source has `auth_login_ip_limit` failures inside the window, every further attempt
    from it — the correct password included — is 429 until the window slides, so guessing
    is capped at that rate whatever the guesses are (see `services/login_guard.py` for
    what that costs behind the NLB and why there is still no per-name lock).
    """
    settings = get_settings()
    password = _password(settings)
    if password is None:
        return {
            "ok": True,
            "auth_required": False,
            "expires_at": None,
            **_identity_fields(None),
        }
    peer = login_guard.peer_address(request)
    waiting = login_guard.login_retry_after(peer, settings)
    if waiting:
        # before any credential work: a tripped window answers nothing about the password
        raise login_guard.rate_limited_error(waiting)
    username_ok = hmac.compare_digest(
        req.username.strip().encode("utf-8"),
        settings.auth_username.encode("utf-8"),
    )
    password_ok = hmac.compare_digest(
        req.password.encode("utf-8"),
        password.encode("utf-8"),
    )
    if not (username_ok and password_ok):
        login_guard.record_login_failure(peer, settings)
        raise AppError(
            "auth.invalid_credentials", "Invalid username or password", status_code=401
        )
    identity = Identity(username=settings.auth_username, role=ROLE_ADMIN)
    expiry = _set_session_cookie(response, identity, settings)
    return {
        "ok": True,
        "auth_required": True,
        "expires_at": expiry,
        **_identity_fields(identity),
    }


def _set_session_cookie(response: Response, identity: Identity, settings: Settings) -> int:
    """Issue the console session for `identity`; returns its expiry (epoch seconds)."""
    expiry = int(time.time()) + session_ttl_seconds(settings)
    if identity.account_expires_at is not None:
        # never outlive the account itself
        expiry = min(expiry, int(identity.account_expires_at.timestamp()))
    max_age = max(1, expiry - int(time.time()))
    response.set_cookie(
        COOKIE_NAME,
        _issue(
            identity.username,
            expiry,
            settings,
            user_id=identity.user_id,
            epoch=(
                admin_session_epoch(settings)
                if identity.user_id is None
                else str(identity.session_epoch)
            ),
        ),
        max_age=max_age,
        httponly=True,
        secure=cookie_secure(settings),
        samesite="lax",
        path=SESSION_COOKIE_PATH,
    )
    return expiry


@router.post("/logout")
def logout(request: Request, response: Response) -> dict[str, Any]:
    """End the console session; `logout_url` is where the browser ends the provider's.

    The console's cookie is cleared here, but the provider keeps its own session — left
    alone, the next "sign in" would be silent, which on a shared computer is no sign-out
    at all. So a session that came from the provider answers the provider's end-session
    URL (with the kept ID token as the hint, the provider does not ask for confirmation)
    and the console navigates there. The built-in administrator's sign-out has none.
    """
    settings = get_settings()
    identity = require_identity(request, settings)
    response.delete_cookie(
        COOKIE_NAME,
        path=SESSION_COOKIE_PATH,
        secure=cookie_secure(settings),
        httponly=True,
        samesite="lax",
    )
    logout_url: str | None = None
    id_token: str | None = None
    handle = request.cookies.get(OIDC_SESSION_COOKIE)
    db = SessionLocal()
    try:
        if handle:
            _delete_oidc_cookie(response, OIDC_SESSION_COOKIE, settings)
            id_token = users_service.close_oidc_session(db, handle)
        # Clearing the cookie only asks the browser to forget it; the VALUE must stop
        # working too (a copy taken from the browser, a proxy log, a shared machine).
        # Sign-out therefore ends the account's sessions server-side — all of them, the
        # only granularity a stateless cookie has.
        if identity.user_id is not None:
            user = db.get(User, identity.user_id)
            if user is not None:
                users_service.end_sessions(db, user, why="signed_out")
                db.commit()
        elif enabled(settings):
            end_admin_sessions(settings)
    finally:
        db.close()
    if handle:
        if id_token and oidc.enabled(settings):
            try:
                logout_url = oidc.logout_url(settings, id_token)
            except AppError as exc:
                # provider unreachable and nothing cached: the local sign-out stands
                logger.warning("oidc: no provider logout URL (%s)", exc.code)
    return {"ok": True, "logout_url": logout_url}


# --- sign-in through the identity provider ------------------------------------------


def _oidc_cipher(settings: Settings) -> Fernet:
    """The key of the transaction cookie: derived from the session secret, kept apart
    from the session-signing key by its own label."""
    material = f"agentcore-launchpad-oidc-tx:{session_secret(settings)}"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material.encode("utf-8")).digest()))


def _encode_transaction(tx: oidc.Transaction, settings: Settings) -> str:
    raw = json.dumps([tx.state, tx.nonce, tx.verifier, tx.next_path], separators=(",", ":"))
    return _oidc_cipher(settings).encrypt(raw.encode("utf-8")).decode("ascii")


def _decode_transaction(cookie: str | None, settings: Settings) -> oidc.Transaction | None:
    """The transaction of an authentic cookie younger than its lifetime, else None."""
    if not cookie:
        return None
    try:
        raw = _oidc_cipher(settings).decrypt(cookie.encode("ascii"), ttl=oidc.TRANSACTION_TTL_S)
        fields = json.loads(raw)
    except (InvalidToken, ValueError, UnicodeError):
        return None
    if (
        not isinstance(fields, list)
        or len(fields) != 4
        or not all(isinstance(field, str) and field for field in fields)
    ):
        return None
    return oidc.Transaction(*fields)


def _set_oidc_cookie(
    response: Response, name: str, value: str, max_age: int, settings: Settings
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        httponly=True,
        secure=cookie_secure(settings),
        samesite="lax",
        path=OIDC_COOKIE_PATH,
    )


def _delete_oidc_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(
        name,
        path=OIDC_COOKIE_PATH,
        secure=cookie_secure(settings),
        httponly=True,
        samesite="lax",
    )


def _redirect(target: str) -> RedirectResponse:
    response = RedirectResponse(target, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    return response


def _sso_failure(
    code: str, settings: Settings, *, spent: str | None = None
) -> RedirectResponse:
    """Back to the console's sign-in page, which shows the copy for `code`; `spent` is the
    cookie of the transaction this outcome used up."""
    response = _redirect(f"/?auth_error={code}")
    if spent:
        _delete_oidc_cookie(response, spent, settings)
    return response


def oidc_tx_cookie(state: str) -> str:
    """The name of the cookie that carries the transaction of `state`."""
    return f"{OIDC_TX_COOKIE}_{hashlib.sha256(state.encode('utf-8')).hexdigest()[:24]}"


def _in_flight(request: Request) -> list[str]:
    return [name for name in request.cookies if name.startswith(f"{OIDC_TX_COOKIE}_")]


def start_transaction(
    request: Request, response: Response, tx: oidc.Transaction, settings: Settings
) -> None:
    """Give the browser the cookie of a new sign-in, beside the ones already in flight.

    The new one and the newest of those in flight stay while together they are at most
    `OIDC_TX_MOST` cookies and `OIDC_TX_BYTES_MOST` bytes; the rest are cleared, oldest
    first (a cookie this console cannot read counts as the oldest; an age is in whole
    seconds, and cookies of the same second go in any order). Only a cookie's age is read
    here, never its content. A `next` longer than `OIDC_TX_NEXT_MOST` is not carried."""
    if len(tx.next_path) > OIDC_TX_NEXT_MOST:
        tx = dataclasses.replace(tx, next_path="/")
    name, value = oidc_tx_cookie(tx.state), _encode_transaction(tx, settings)
    cipher = _oidc_cipher(settings)
    aged: list[tuple[float, str]] = []
    for held in _in_flight(request):
        try:
            issued = cipher.extract_timestamp(request.cookies[held].encode("ascii"))
            aged.append((float(issued), held))
        except (InvalidToken, ValueError, UnicodeError):
            aged.append((float("-inf"), held))
    kept, used, full = 1, _cookie_bytes(name, value), False
    for _issued, held in sorted(aged, reverse=True):  # the newest first
        size = _cookie_bytes(held, request.cookies[held])
        full = full or kept >= OIDC_TX_MOST or used + size > OIDC_TX_BYTES_MOST
        if full:  # this one and every older one go
            _delete_oidc_cookie(response, held, settings)
        else:
            kept, used = kept + 1, used + size
    _set_oidc_cookie(response, name, value, oidc.TRANSACTION_TTL_S, settings)


def _cookie_bytes(name: str, value: str) -> int:
    """What one cookie takes of the Cookie header: `name=value` and the `; ` before the next."""
    return len(name) + 1 + len(value.encode("utf-8")) + 2


def _require_oidc(settings: Settings) -> None:
    if not (enabled(settings) and oidc.enabled(settings)):
        raise AppError(oidc.CODE_DISABLED, "Single sign-on is not configured", status_code=404)


@router.get("/oidc/login")
def oidc_login(request: Request, next: str = "/") -> RedirectResponse:  # noqa: A002 — the query name
    """Start a sign-in: 302 to the provider's authorization endpoint (code + PKCE)."""
    settings = get_settings()
    _require_oidc(settings)
    tx = oidc.new_transaction(next)
    try:
        target = oidc.authorization_url(settings, tx)
    except AppError as exc:
        return _sso_failure(exc.code, settings)
    response = _redirect(target)
    start_transaction(request, response, tx, settings)
    return response


@router.get("/oidc/callback")
def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Finish a sign-in: exchange the code, validate the ID token, issue the session.

    Always answers a redirect — to where the user was going, or to the sign-in page with
    `?auth_error=<code>`. The callback reads the one transaction cookie named after the
    `state` it brings, and that cookie must hold that very `state`. It is single-use: every
    outcome that matched its `state` clears it, so a replayed callback URL finds no
    transaction; a callback whose `state` is not a transaction's is refused without touching
    any, and the other sign-ins in flight in the browser are left alone.
    """
    settings = get_settings()
    _require_oidc(settings)
    # The console has ONE address at the provider. A person confirming a `/v1` access
    # credential is sent there to enter the password again (`routers/api_access.py`); that
    # answer comes back here too and is told apart by its `state` — it issues no session.
    from app.routers import api_access as api_access_router  # lazy: it imports this module

    confirmed = api_access_router.finish_confirmation(
        request, settings, code=code, state=state, error=error)
    if confirmed is not None:
        return confirmed
    spent = oidc_tx_cookie(state) if state else ""
    tx = _decode_transaction(request.cookies.get(spent), settings) if spent else None
    if (
        tx is None
        or not state
        or not hmac.compare_digest(state.encode("utf-8"), tx.state.encode("utf-8"))
    ):
        # Not the answer to this browser's own request (another site can make a browser
        # GET this URL with anything in it): refuse, and leave a sign-in that may be in
        # flight alone — its transaction is not spent by someone else's forgery.
        return _sso_failure(oidc.CODE_STATE_MISMATCH, settings)
    if error:
        # the provider's own refusal (e.g. the user cancelled); `error` is its code
        logger.info("oidc: provider returned error=%s", error[:64])
        return _sso_failure(oidc.CODE_DENIED, settings, spent=spent)
    if not code:
        return _sso_failure(oidc.CODE_STATE_MISMATCH, settings, spent=spent)
    db = SessionLocal()
    try:
        grant = oidc.exchange_code(settings, code, tx)
        id_token = grant.id_token
        claims = oidc.validate_id_token(settings, id_token, tx.nonce)
        # what the validated token says about the provider's administrators' group
        # (None = this provider has none for the console): applied before the account's
        # status decides, so a member of that group is not held at "pending"
        group_admin = provider_roles.membership_from_claims(claims, settings)
        user = users_service.sign_in_with_identity(
            db,
            issuer=settings.oidc_issuer,
            subject=claims["sub"],
            email=claims.get("email"),
            preferred_username=claims.get("preferred_username"),
            settings=settings,
            # (a token that would take the role away from an administrator the group made
            # is checked against the directory first, and refused when the two disagree)
            on_identified=lambda session, account: provider_roles.apply_at_sign_in(
                session, account, group_admin, settings
            ),
        )
        users_service.record_login(db, user)
        # what a later confirmation of a `/v1` access credential must be newer than
        users_service.note_authentication(db, user.id, claims.get("auth_time"))
        identity = Identity(
            username=user.username,
            role=user.role,
            email=user.email,
            account_expires_at=users_service.as_utc(user.expires_at),
            user_id=user.id,
            permissions=granted_permissions(user.permissions),
            session_epoch=user.session_epoch or 0,
        )
        response = _redirect(tx.next_path)
        expiry = _set_session_cookie(response, identity, settings)
        session_id = claims.get("sid")
        handle = users_service.open_oidc_session(
            db,
            user,
            id_token,
            session_id if isinstance(session_id, str) else None,
            datetime.fromtimestamp(expiry, UTC),
            # server-side only, encrypted at rest: a turn trades it for the access token
            # COA accepts for this user (`services/coa_delegation.py`)
            refresh_token=coa_delegation.seal(grant.refresh_token, settings),
        )
    except AppError as exc:
        logger.info("oidc: sign-in refused: %s", exc.code)
        return _sso_failure(exc.code, settings, spent=spent)
    finally:
        db.close()
    _delete_oidc_cookie(response, spent, settings)
    _set_oidc_cookie(
        response, OIDC_SESSION_COOKIE, handle, max(1, expiry - int(time.time())), settings
    )
    return response


@router.post("/oidc/backchannel-logout")
def oidc_backchannel_logout(response: Response, logout_token: str = Form()) -> dict[str, bool]:
    """OIDC Back-Channel Logout 1.0: the provider says an identity's session ended.

    Called by the provider, server to server, and authenticated by the logout token it
    signs — there is no console session on this request. Ends every console session of
    the account (`users.end_sessions_for_identity`). It is also what an operator's
    "disable this person" at the provider arrives as (the identity stack disables, then
    ends the person's sessions): the account is then looked up in the provider's
    directory and, when the person may no longer sign in there, disabled here — which
    ends its `/v1` access credentials too.
    """
    settings = get_settings()
    _require_oidc(settings)
    try:
        claims = oidc.validate_logout_token(settings, logout_token)
    except AppError as exc:
        raise AppError(exc.code, exc.message, status_code=400) from None
    subject, session_id = claims.get("sub"), claims.get("sid")
    db = SessionLocal()
    try:
        user = users_service.end_sessions_for_identity(
            db,
            settings.oidc_issuer,
            subject if isinstance(subject, str) else None,
            session_id if isinstance(session_id, str) else None,
        )
        user_id = user.id if user is not None else None
    finally:
        db.close()
    # The provider ends a person's sessions when an operator disables them there. A logout
    # token does not say why, so the account is looked up at the provider: a disabled (or
    # deleted) person loses the console account and its `/v1` access credentials. Off this
    # thread — the provider is waiting for the answer (`services/idp_directory.py`).
    if user_id is not None:
        idp_directory.reconcile_in_background(user_id, settings)
    logger.info("oidc: back-channel logout, sessions ended=%s", user_id is not None)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
    return {"ok": True}
