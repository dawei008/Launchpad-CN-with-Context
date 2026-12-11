"""A person's access credential for the public ``/v1`` API, and the pairing that hands
one to a program.

Contract: ``docs/cn/interfaces/api-access.md``.

**What it is.** An opaque random string (``lpat_`` + 256 random bits) a program sends as
``Authorization: Bearer``. The ledger keeps its SHA-256 only. It stands for ONE console
account in ONE environment: a ``/v1`` call that carries it is that person's call — the
agents that person may see, a chat session of theirs, the user principal of the policy
engine, and, on an Agent's call to COA, that person's own 15-minute token.

**Whose sign-in it is.** Its own. Nobody gets a credential on the strength of a console
session alone: confirming one sends the person through the identity provider again, where
they enter their password NOW (``prompt=login``, ``max_age=0``; the ID token that comes back
must be for the same account and say the password was entered after the confirmation was
asked for — ``routers/api_access.py``). The refresh token of THAT authentication is what the
credential keeps (encrypted like ``oidc_sessions.refresh_token``), so the credential row is
a kept sign-in of its own (``coa_delegation.user_token(..., credential=)`` trades ITS token,
never another sign-in's): the console session still ends after eight hours, the
credential goes on. A stolen or unattended console session cannot be turned into one.

**How long.** Until the first of: ``api_access_ttl_seconds`` after it was confirmed (seven
days), the account's own expiry, ``api_access_idle_seconds`` without a ``/v1`` call (three
days), whatever ends the account's sessions — sign-out, the provider's logout notification,
a disabled / deleted / expired account, a refresh the provider refuses — and its owner (or
an administrator) deleting it. Each is checked on every use; a dead credential's row is
deleted on the spot, and the pass every five minutes (``token_revocation.Sweep``) deletes
the ones nobody uses any more. Nothing is ever disabled-and-kept.

**The provider's side of "seven days".** The console's client keeps its eight-hour IDLE rule
there and is allowed a longer MAXIMUM (the initializer's ``LAUNCHPAD_SESSION_MAX_S``). A
refresh token is good for eight hours after it was issued and every trade returns a new
one, so the row's copy is traded at least every ``api_access_keepalive_seconds``
(``keep_alive``, the same pass). A console sign-in that nobody turned into a credential is
still forgotten — and revoked — after eight hours.

**Pairing** (RFC 8628 in shape; the provider's device grant stays off). The program asks
``POST /v1/auth/pairings`` and gets a device code (256 random bits, its secret: only its
holder can collect) and a user code (8 letters of a 20-letter alphabet, ten minutes). A
signed-in person opens the console page for that code, sees what the program said about
itself, where and when the request came from, confirms and re-enters their password at the
provider; the program's next poll is handed the credential — once: the pairing row is
deleted in the same transaction. Guessing is capped per account (user codes) and per source
(device codes, together with invalid credentials); the number of open pairings is capped.
A credential asked for in the console is the same thing with the browser as the program:
the device code sits in an HttpOnly cookie and the page collects with it.

Nothing here logs or returns a credential, a device code or a refresh token after the one
answer that hands the credential over.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.models.ledger import (
    ApiCredential,
    ApiCredentialNotice,
    ApiPairing,
    User,
    UserWorkspace,
    Workspace,
)
from app.services import identity_provider, login_guard, oidc, provider_roles
from app.services import users as users_service

logger = logging.getLogger("launchpad.api_access")

TOKEN_PREFIX = "lpat_"
DEVICE_PREFIX = "lpdc_"
_MAX_SECRET_LENGTH = 128
ORIGIN_CONSOLE = "console"
ORIGIN_PAIRING = "pairing"
# a registered chat channel asked, for one sender of its chat application
# (`services/channels.py`): confirmed on its own page, by its own ten-letter code, and
# collected by the channel only, with the number the confirming person was shown. None
# of the program's routes below finds, confirms or hands over such a row.
ORIGIN_CHANNEL = "channel"

# RFC 8628 §6.1: consonants only (no word can appear), no look-alikes; 20^8 ≈ 2.6e10
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
USER_CODE_LENGTH = 8
# Open pairings at any moment, whoever opened them. Opening one is not limited per
# source — behind the load balancer every program shares one source, and a limit there
# is a limit for everybody. When the table is full the OLDEST pairing nobody has looked
# at makes room (then the oldest still unconfirmed), so a flood costs waiting programs
# their place only if it opens this many while they wait; it never fills the table or
# the code space (2000 of 2.6e10), and it never answers anybody 429. Wrong user codes
# one account may enter per window come after it.
MAX_OPEN_PAIRINGS = 2000
USER_CODE_MISS_LIMIT = 10
USER_CODE_MISS_WINDOW_S = 600

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"

# a hot credential writes `last_used_at` at most this often — and never so rarely that a
# credential in constant use could look idle (`last_used_resolution`)
LAST_USED_RESOLUTION = timedelta(minutes=1)

CODE_INVALID = "auth.invalid_token"
CODE_SIGN_IN_AGAIN = "auth.sign_in_again"
CODE_NO_IDENTITY = "api_access.no_identity"
CODE_TOO_MANY = "api_access.too_many"
CODE_NOT_FOUND = "api_access.not_found"
CODE_PROVIDER_UNAVAILABLE = "api_access.provider_unavailable"
CODE_PAIRING_NOT_FOUND = "pairing.not_found"
CODE_PAIRING_EXPIRED = "pairing.expired"
CODE_PAIRING_DENIED = "pairing.denied"
CODE_PAIRING_SLOW_DOWN = "pairing.slow_down"
CODE_PAIRING_BUSY = "pairing.busy"

_NAME_RE = re.compile(r"[^\w .:@()+\-/]", re.UNICODE)


class Clock:
    """The time this module reads. Tests replace ``clock.now`` to walk a credential
    through its seven days and its three idle days without waiting."""

    def now(self) -> datetime:
        return datetime.now(UTC)


clock = Clock()


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def display_text(value: Any, limit: int) -> str | None:
    """What a program said about itself, made safe to show: printable, one line, bounded.
    It is a CLAIM — the console labels it as one."""
    if not isinstance(value, str):
        return None
    text = " ".join(_NAME_RE.sub("", value).split())[:limit].strip()
    return text or None


# ── a valid credential ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Access:
    """The caller behind a valid credential: an account, in one environment."""

    credential_id: str
    user_id: str
    username: str
    role: str
    workspace_id: str
    expires_at: datetime
    idle_expires_at: datetime
    # the chat channel the call came through (`services/channels.Via`), when the
    # credential was confirmed for one; None for a program's call
    via: Any = None


class Invalid(Exception):  # noqa: N818 — an outcome, never shown: `/v1` answers one 401
    """The string is not a credential that works. ``reason`` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _granted(db: Session, user: User, workspace_id: str) -> bool:
    if user.role == "admin":
        return True
    return db.execute(
        select(UserWorkspace.workspace_id).where(
            UserWorkspace.user_id == user.id, UserWorkspace.workspace_id == workspace_id)
    ).first() is not None


def last_used_resolution(settings: Settings) -> timedelta:
    """How old the stamp of the last use may be before a use renews it: a minute, or a
    quarter of the idle limit when that is shorter — the idle rule reads the stamp, so a
    stamp older than the limit would end a credential that was used a moment ago."""
    return min(LAST_USED_RESOLUTION, timedelta(seconds=settings.api_access_idle_seconds / 4))


def idle_deadline(row: ApiCredential, settings: Settings) -> datetime:
    last = users_service.as_utc(row.last_used_at) or users_service.as_utc(row.created_at)
    return last + timedelta(seconds=settings.api_access_idle_seconds)


def _ended(db: Session, row: ApiCredential, user: User | None, now: datetime,
           settings: Settings) -> str | None:
    """Why this credential does not work any more, or None. One definition, read by every
    use (`resolve`), every trade of its refresh token and the periodic pass."""
    if user is None:
        return "account_deleted"
    if user.status != users_service.STATUS_ACTIVE:
        return "account_disabled"
    if users_service.is_expired(user, now):
        return "account_expired"
    if int(row.session_epoch or 0) != int(user.session_epoch or 0):
        return "sessions_ended"  # sign-out, the provider's notice, a disable since
    if provider_roles.unconfirmed(user, now, settings):
        # an administrator by the provider's group, and the provider has not said so for
        # longer than a console session lasts: not on that word any more
        return "role_unconfirmed"
    if users_service.as_utc(row.expires_at) <= now:
        return "expired"
    if idle_deadline(row, settings) <= now:
        return "idle"
    if db.get(Workspace, row.workspace_id) is None:
        return "workspace_gone"
    if not _granted(db, user, row.workspace_id):
        return "no_workspace_grant"
    return None


def resolve(db: Session, raw: str | None, settings: Settings | None = None) -> Access:
    """The caller of a ``/v1`` request that carries ``raw`` as its bearer credential.

    Raises ``Invalid`` for everything that is not a working credential — and deletes the
    row of one that stopped working, so the same string is nothing from then on."""
    current = settings or get_settings()
    if not raw or not raw.startswith(TOKEN_PREFIX) or len(raw) > _MAX_SECRET_LENGTH:
        raise Invalid("not_a_credential")
    row = db.scalars(select(ApiCredential).where(ApiCredential.token_hash == _hash(raw))).first()
    if row is None:
        raise Invalid("unknown")
    now = clock.now()
    user = db.get(User, row.user_id)
    reason = _ended(db, row, user, now, current)
    if reason is not None:
        logger.info("api access: credential %s of account %s ended: %s",
                    row.id, row.user_id, reason)
        users_service.forget_kept(db, credentials=[row], why=reason)
        db.commit()
        raise Invalid(reason)
    last = users_service.as_utc(row.last_used_at)
    if last is None or now - last >= last_used_resolution(current):
        row.last_used_at = now
        db.commit()
    return Access(
        credential_id=row.id, user_id=user.id, username=user.username, role=user.role,
        workspace_id=row.workspace_id, expires_at=users_service.as_utc(row.expires_at),
        idle_expires_at=idle_deadline(row, current),
    )


def admit_call(access: Access, settings: Settings | None = None) -> None:
    """Count one valid ``/v1`` call of this person; 429 ``api.rate_limited`` above
    ``api_access_user_rate_per_minute`` (per account, whichever credential carries it)."""
    current = settings or get_settings()
    waiting = login_guard.api_user_calls.admit(
        access.user_id, current.api_access_user_rate_per_minute, 60.0)
    if waiting:
        raise AppError(
            "api.rate_limited",
            f"Too many API calls for this account. Try again in {waiting} seconds.",
            {"retry_after": waiting, "limit_per_minute": current.api_access_user_rate_per_minute},
            status_code=429, headers={"Retry-After": str(waiting)},
        )


# ── the sign-in a credential is confirmed from ───────────────────────────────


@dataclass(frozen=True)
class Kept:
    """What a credential keeps of the sign-in that confirmed it."""

    refresh_token: str | None  # sealed; None when the provider's adapter keeps none
    idp_session_id: str | None


def _delegated_scope(settings: Settings) -> str | None:
    request = identity_provider.current(settings).audience_request(
        identity_provider.PURPOSE_DELEGATED, settings)
    return request.scope if request is not None else None


def kept_from_grant(user: User, refresh_token: str | None, session_id: Any,
                    settings: Settings | None = None) -> Kept:
    """What a credential keeps of the re-authentication that confirmed it: the refresh
    token that code grant returned (its own, minutes old) and the provider session it
    belongs to. With a provider whose adapter issues no token for COA (`generic`) no
    token is kept: the credential then lives by the console's own rules alone."""
    from app.services import coa_delegation

    current = settings or get_settings()
    session = session_id if isinstance(session_id, str) and session_id else None
    if _delegated_scope(current) is None:
        return Kept(refresh_token=None, idp_session_id=session)
    if not refresh_token:
        logger.error("api access: the identity provider returned no refresh token for "
                     "account %s — nothing to keep a credential on", user.id)
        raise AppError(
            CODE_PROVIDER_UNAVAILABLE,
            "The identity provider returned nothing to keep this credential on — "
            "tell an administrator",
            status_code=503,
        )
    return Kept(refresh_token=coa_delegation.seal(refresh_token, current),
                idp_session_id=session)


# ── issuing, listing, deleting ───────────────────────────────────────────────


def require_room(db: Session, user_id: str, settings: Settings, *, freed: int = 0) -> None:
    """The account may hold one more credential. ``freed``: how many of its credentials
    the one being issued ends in the same commit (a chat channel's binding that replaces
    the account's earlier one, `channels.freed_by`) — they do not count against it."""
    held = db.scalar(select(func.count()).select_from(ApiCredential)
                     .where(ApiCredential.user_id == user_id)) or 0
    if held - max(0, freed) >= settings.api_access_max_per_user:
        raise AppError(
            CODE_TOO_MANY,
            f"This account already holds {held} API credentials — delete one first",
            {"limit": settings.api_access_max_per_user}, status_code=409,
        )


def issue(db: Session, *, user: User, workspace_id: str, kept: Kept, name: str, origin: str,
          client_host: str | None = None, requested_from: str | None = None,
          session_epoch: int | None = None,
          settings: Settings | None = None, freed: int = 0) -> tuple[ApiCredential, str]:
    """A new credential of ``user`` in ``workspace_id`` (staged; the caller commits).
    Returns the row and the credential itself — the only time it exists outside the
    caller's memory."""
    current = settings or get_settings()
    now = clock.now()
    purge(db, current)
    require_room(db, user.id, current, freed=freed)
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires_at = now + timedelta(seconds=current.api_access_ttl_seconds)
    account_end = users_service.as_utc(user.expires_at)
    if account_end is not None:
        expires_at = min(expires_at, account_end)  # never outlive the account
    row = ApiCredential(
        user_id=user.id, workspace_id=workspace_id, token_hash=_hash(raw),
        prefix=raw[: len(TOKEN_PREFIX) + 4] + "…", name=name, origin=origin,
        client_host=client_host, requested_from=requested_from,
        session_epoch=int(user.session_epoch or 0) if session_epoch is None else session_epoch,
        refresh_token=kept.refresh_token, idp_session_id=kept.idp_session_id,
        refreshed_at=now, created_at=now, expires_at=expires_at,
    )
    db.add(row)
    db.flush()
    logger.info("api access: credential %s issued to account %s (%s)", row.id, user.id, origin)
    return row, raw


def serialize(row: ApiCredential, settings: Settings, *,
              owner: str | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "prefix": row.prefix,
        "origin": row.origin,
        "client_host": row.client_host,
        "workspace_id": row.workspace_id,
        "user_id": row.user_id,
        "username": owner,
        "created_at": users_service.as_utc(row.created_at).isoformat(),
        "last_used_at": (users_service.as_utc(row.last_used_at).isoformat()
                         if row.last_used_at else None),
        "expires_at": users_service.as_utc(row.expires_at).isoformat(),
        "idle_expires_at": idle_deadline(row, settings).isoformat(),
    }


def list_credentials(db: Session, *, user_id: str | None, everyone: bool,
                     settings: Settings | None = None) -> list[dict[str, Any]]:
    """The live credentials of ``user_id`` — or of every account (an administrator)."""
    current = settings or get_settings()
    purge(db, current)
    db.commit()
    query = select(ApiCredential).order_by(ApiCredential.created_at.desc())
    if not everyone:
        if user_id is None:
            return []
        query = query.where(ApiCredential.user_id == user_id)
    rows = db.scalars(query).all()
    names = dict(db.execute(select(User.id, User.username)
                            .where(User.id.in_({row.user_id for row in rows}))).all()) \
        if rows else {}
    from app.services import channels  # lazy: it builds on this module

    # `channel`: the chat channel and sender a credential was confirmed for; None for
    # a program's or the console page's
    return [{**serialize(row, current, owner=names.get(row.user_id)),
             "channel": channels.label_of(db, row.id)} for row in rows]


# How long the owner of a credential an administrator ended reads that on their own list.
NOTICE_DAYS = 14


def delete_credential(db: Session, credential_id: str, *, user_id: str | None,
                      is_admin: bool, ended_by: str = "", why: str | None = None) -> None:
    """Its owner, or an administrator, ends a credential. Anybody else's reads as missing.

    An administrator who ends somebody ELSE's leaves that person a note (`notices_of`):
    their list would otherwise just lose a line."""
    row = db.get(ApiCredential, credential_id)
    if row is None or not (is_admin or (user_id is not None and row.user_id == user_id)):
        raise NotFoundError(CODE_NOT_FOUND, "API credential not found")
    if row.user_id != user_id:
        db.add(ApiCredentialNotice(
            user_id=row.user_id, name=row.name, prefix=row.prefix,
            ended_by=ended_by[:64], ended_at=clock.now(),
        ))
    users_service.forget_kept(
        db, credentials=[row],
        why=("revoked_by_administrator" if row.user_id != user_id
             else why or "revoked_by_owner"))
    db.commit()
    logger.info("api access: credential %s deleted", credential_id)


def notices_of(db: Session, user_id: str | None) -> list[dict[str, Any]]:
    """The credentials of `user_id` an administrator ended lately, newest first — for that
    account's own list and nobody else's. Notes past `NOTICE_DAYS` are forgotten here
    (staged; the caller commits)."""
    db.execute(delete(ApiCredentialNotice).where(
        ApiCredentialNotice.ended_at <= clock.now() - timedelta(days=NOTICE_DAYS)))
    if user_id is None:
        return []
    rows = db.scalars(
        select(ApiCredentialNotice)
        .where(ApiCredentialNotice.user_id == user_id)
        .order_by(ApiCredentialNotice.ended_at.desc())
    ).all()
    return [
        {
            "id": row.id,
            "name": row.name,
            "prefix": row.prefix,
            "ended_by": row.ended_by,
            "ended_at": users_service.as_utc(row.ended_at).isoformat(),
        }
        for row in rows
    ]


def forget_notices_of(db: Session, user_id: str) -> None:
    """The account is deleted: nobody is left to read its notes (staged)."""
    db.execute(delete(ApiCredentialNotice).where(ApiCredentialNotice.user_id == user_id))


def delete_all(db: Session, user_id: str) -> int:
    """The account ends all its credentials at once, and whatever a program was confirmed
    for but has not collected. Its console sessions are not touched."""
    rows = credentials_of(db, [user_id])
    forget_pairings_of(db, user_id)
    users_service.forget_kept(db, credentials=rows, why="revoked_by_owner")
    db.commit()
    logger.info("api access: account %s deleted its %d credential(s)", user_id, len(rows))
    return len(rows)


def purge(db: Session, settings: Settings | None = None) -> int:
    """Forget every credential that no longer works and every pairing whose time is up
    (staged; the caller commits). Returns how many credentials went."""
    current = settings or get_settings()
    now = clock.now()
    db.execute(delete(ApiPairing).where(ApiPairing.expires_at <= now))
    _forget_channel_requests(db)
    users: dict[str, User | None] = {}
    gone = []
    why: dict[str, str] = {}
    for row in db.scalars(select(ApiCredential)).all():
        if row.user_id not in users:
            users[row.user_id] = db.get(User, row.user_id)
        reason = _ended(db, row, users[row.user_id], now, current)
        if reason is not None:
            logger.info("api access: credential %s of account %s ended: %s",
                        row.id, row.user_id, reason)
            gone.append(row)
            why[row.id] = reason
    users_service.forget_kept(db, credentials=gone, why=why)
    return len(gone)


# ── the credential's refresh token (coa_delegation, keep-alive) ──────────────


def kept_token(credential_id: str) -> tuple[str | None, list[tuple[str, str]]]:
    """``(the account's provider subject, [(credential id, sealed refresh token)])`` of a
    credential that still works — the shape of ``coa_delegation._sessions``; an empty
    list when it does not, or keeps no token."""
    current = get_settings()
    db = SessionLocal()
    try:
        row = db.get(ApiCredential, credential_id)
        user = db.get(User, row.user_id) if row is not None else None
        if row is None or _ended(db, row, user, clock.now(), current) is not None:
            return None, []
        if not row.refresh_token or not user.idp_subject:
            return user.idp_subject, []
        return user.idp_subject, [(row.id, row.refresh_token)]
    finally:
        db.close()


def store_token(credential_id: str, sealed: str | None) -> None:
    """Replace the credential's refresh token after a trade (None: the provider refused
    it — the credential is over, see ``provider_refused``)."""
    db = SessionLocal()
    try:
        row = db.get(ApiCredential, credential_id)
        if row is not None:
            row.refresh_token = sealed
            row.refreshed_at = clock.now()
            db.commit()
    finally:
        db.close()


def renewed(credential_id: str, grant: oidc.AccessGrant, refresh_token: str,
            settings: Settings | None = None) -> bool:
    """A trade of this credential's refresh token was answered: keep the token the
    provider returned (``refresh_token``, the one traded, when it returned none) — after
    hearing what the answer says about the provider's administrators' group, as a sign-in
    does (``services/provider_roles.py``). False when nothing was kept: the account was an
    administrator by the group, the answer's ID token does not list the group and the
    directory does not say otherwise — it is a member again and every session and
    credential of it, this one included, is over.

    Raises:
        AppError: ``auth.oidc_misconfigured`` — the token lists no administrators' group
            and the directory says the account is in it. Nothing was changed and nothing
            kept: this renewal does not count.
    """
    from app.services import coa_delegation

    current = settings or get_settings()
    if identity_provider.current(current).admin_group(current) is not None:
        db = SessionLocal()
        try:
            row = db.get(ApiCredential, credential_id)
            user = db.get(User, row.user_id) if row is not None else None
            if user is None:
                return False
            claims = oidc.refreshed_claims(current, grant, subject=user.idp_subject)
            if claims is not None and provider_roles.apply_at_sign_in(
                    db, user, provider_roles.membership_from_claims(claims, current),
                    current) == "demoted":
                logger.info("api access: credential %s ended: its account is no longer in "
                            "the provider's administrators' group", credential_id)
                return False
        finally:
            db.close()
    store_token(credential_id, coa_delegation.seal(grant.refresh_token or refresh_token, current))
    return True


def provider_refused(credential_id: str, settings: Settings | None = None) -> AppError:
    """The provider turned this credential's sign-in away (the person signed out there, was
    disabled, or the session ran out): the credential is deleted, the directory is asked
    about the person at once, and the call is refused. The account's console sessions are
    left alone — a credential that lapsed at the provider says nothing about them."""
    from app.services import idp_directory

    db = SessionLocal()
    user_id = None
    try:
        row = db.get(ApiCredential, credential_id)
        if row is not None:
            user_id = row.user_id
            row.refresh_token = None  # refused: nothing left to revoke
            users_service.forget_kept(db, credentials=[row], why="provider_refused")
            db.commit()
            logger.info("api access: credential %s ended: refused by the identity provider",
                        credential_id)
    finally:
        db.close()
    if user_id is not None:
        idp_directory.reconcile_in_background(user_id, settings or get_settings())
    return AppError(
        CODE_SIGN_IN_AGAIN,
        "This API credential's sign-in at the identity provider has ended — pair again",
        status_code=401,
    )


def keep_alive(settings: Settings | None = None) -> int:
    """Trade the refresh token of every credential whose last trade is older than
    ``api_access_keepalive_seconds`` — the provider forgets a refresh token eight hours
    after it issued it. A refusal ends the credential; a provider that cannot be asked
    ends the pass (the next one tries again). Each answer is also the provider's word about
    its administrators' group (``renewed``). Returns how many were renewed."""
    from app.services import coa_delegation

    current = settings or get_settings()
    scope = _delegated_scope(current)
    if scope is None or not oidc.enabled(current):
        return 0
    due = clock.now() - timedelta(seconds=current.api_access_keepalive_seconds)
    db = SessionLocal()
    try:
        rows = db.execute(
            select(ApiCredential.id, ApiCredential.refresh_token)
            .where(ApiCredential.refresh_token.is_not(None), ApiCredential.refreshed_at <= due)
        ).all()
    finally:
        db.close()
    kept = 0
    for credential_id, sealed in rows:
        refresh_token = coa_delegation.unseal(sealed, current)
        if refresh_token is None:  # sealed under another session secret: unusable for good
            provider_refused(credential_id, current)
            continue
        try:
            grant = oidc.refresh_access_token(current, refresh_token, scope=scope)
        except oidc.RefreshRefused:
            provider_refused(credential_id, current)
            continue
        except (oidc.RefreshUnavailable, oidc.RefreshMisconfigured) as exc:
            logger.warning("api access: keep-alive stopped, the identity provider cannot be "
                           "asked (%s)", exc)
            break
        try:
            kept += renewed(credential_id, grant, refresh_token, current)
        except AppError as exc:  # token and directory disagree about the account's group
            logger.error("api access: credential %s was not renewed (%s)", credential_id,
                         exc.code)
    return kept


# ── pairing ──────────────────────────────────────────────────────────────────


def normalize_user_code(value: str | None) -> str | None:
    """``bcdf-ghjk`` → ``BCDFGHJK``; None for anything that is not a user code."""
    text = re.sub(r"[\s-]", "", value or "").upper()
    if len(text) != USER_CODE_LENGTH or any(char not in USER_CODE_ALPHABET for char in text):
        return None
    return text


def format_user_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def start_pairing(db: Session, *, client_name: str | None, client_host: str | None,
                  requested_from: str | None, origin: str = ORIGIN_PAIRING,
                  settings: Settings | None = None, code_length: int = USER_CODE_LENGTH,
                  commit: bool = True) -> tuple[ApiPairing, str]:
    """Open a pairing for a program (or, ``origin=console``, for the console page that
    will collect in the browser); returns the row and the device code (its secret)."""
    current = settings or get_settings()
    now = clock.now()
    db.execute(delete(ApiPairing).where(ApiPairing.expires_at <= now))
    _forget_channel_requests(db)
    open_now = db.scalar(select(func.count()).select_from(ApiPairing)) or 0
    if open_now >= MAX_OPEN_PAIRINGS:
        _make_room(db)
    device_code = DEVICE_PREFIX + secrets.token_urlsafe(32)
    for _ in range(8):
        user_code = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(code_length))
        taken = db.scalars(select(ApiPairing.id).where(ApiPairing.user_code == user_code)).first()
        if taken is None:
            break
    else:  # pragma: no cover — 200 codes of 2.6e10
        raise AppError(CODE_PAIRING_BUSY, "Try again", status_code=429)
    row = ApiPairing(
        device_hash=_hash(device_code), user_code=user_code,
        client_name=display_text(client_name, 64) or "unnamed program",
        client_host=display_text(client_host, 128), requested_from=requested_from,
        origin=origin, status=STATUS_PENDING, created_at=now,
        # a request the console page makes is its person's from the start
        seen_at=now if origin == ORIGIN_CONSOLE else None,
        expires_at=now + timedelta(seconds=current.api_access_pairing_ttl_seconds),
    )
    db.add(row)
    if commit:
        db.commit()
    else:  # a channel's request: its own row is written in the same transaction
        db.flush()
    return row, device_code


_ROOM_WARNED = [0.0]


def _make_room(db: Session) -> None:
    """The table of open pairings is full: the oldest one nobody has looked at goes —
    failing that the oldest still unconfirmed. A confirmed pairing (a password was
    entered for it) is never evicted; a table full of those refuses."""
    waiting = (ApiPairing.status == STATUS_PENDING)
    victim = db.scalars(
        select(ApiPairing.id).where(waiting)
        .order_by(ApiPairing.seen_at.is_not(None), ApiPairing.created_at).limit(1)).first()
    if victim is None:
        raise AppError(CODE_PAIRING_BUSY, "Too many pairings are waiting — try again shortly",
                       {"retry_after": 30}, status_code=429, headers={"Retry-After": "30"})
    db.execute(delete(ApiPairing).where(ApiPairing.id == victim, waiting))
    if time.monotonic() - _ROOM_WARNED[0] > 60:
        _ROOM_WARNED[0] = time.monotonic()
        logger.warning("api access: %d pairings are open; the oldest unconfirmed ones are "
                       "making room for new ones", MAX_OPEN_PAIRINGS)


def pairing_for_code(db: Session, user_id: str, user_code: str | None) -> ApiPairing:
    """The open pairing a signed-in account entered the user code of. A wrong code is
    counted against that ACCOUNT (ten per ten minutes), so codes cannot be walked."""
    waiting = login_guard.pairing_code_misses.retry_after(
        user_id, USER_CODE_MISS_LIMIT, USER_CODE_MISS_WINDOW_S)
    if waiting:
        raise login_guard.rate_limited_error(waiting, what="pairing-code")
    code = normalize_user_code(user_code)
    row = None
    if code is not None:
        row = db.scalars(select(ApiPairing).where(
            ApiPairing.user_code == code, ApiPairing.status == STATUS_PENDING,
            # a request the console page made for itself is confirmed by its own flow only
            ApiPairing.origin == ORIGIN_PAIRING,
            ApiPairing.expires_at > clock.now())).first()
    if row is None:
        login_guard.pairing_code_misses.record(
            user_id, USER_CODE_MISS_LIMIT, USER_CODE_MISS_WINDOW_S)
        raise NotFoundError(
            CODE_PAIRING_NOT_FOUND,
            "No program is waiting with this code — it may have expired; start again",
        )
    from app.services import channels  # lazy: it builds on this module

    if channels.named_like_a_channel_since(db, row):
        # a chat channel was registered under this name after the program asked: the
        # pairing is not shown, confirmed or declined — it is gone (the code was right,
        # so nothing is counted against the account)
        db.delete(row)
        db.commit()
        logger.warning("api access: pairing %s dropped — it is named like a chat channel "
                       "registered since", row.id)
        raise NotFoundError(
            CODE_PAIRING_NOT_FOUND,
            "No program is waiting with this code — it may have expired; start again",
        )
    if row.seen_at is None:
        row.seen_at = clock.now()  # somebody is looking at it: no longer the first to go
        db.commit()
    return row


def describe_pairing(row: ApiPairing) -> dict[str, Any]:
    """What the confirmation page shows: what the program CLAIMS, and when it asked. Not
    the address the request came from (`requested_from` stays in the ledger for an
    operator): behind the load balancer that is the balancer's address for every request,
    and shown beside the program's own words it would pass for evidence it is not."""
    return {
        "user_code": format_user_code(row.user_code),
        "client_name": row.client_name,
        "client_host": row.client_host,
        "requested_at": users_service.as_utc(row.created_at).isoformat(),
        "expires_at": users_service.as_utc(row.expires_at).isoformat(),
    }


def approve_pairing(db: Session, row: ApiPairing, *, user: User, workspace_id: str,
                    kept: Kept, settings: Settings | None = None) -> None:
    """The signed-in ``user`` confirms: the pairing now carries what the credential will
    be made from, until the program collects it."""
    current = settings or get_settings()
    freed = 0
    if row.origin == ORIGIN_CHANNEL:
        from app.services import channels  # lazy: it builds on this module

        freed = channels.freed_by(db, row.id, user.id)
    require_room(db, user.id, current, freed=freed)
    changed = db.execute(
        ApiPairing.__table__.update()
        .where(ApiPairing.id == row.id, ApiPairing.status == STATUS_PENDING,
               ApiPairing.expires_at > clock.now())
        .values(status=STATUS_APPROVED, user_id=user.id, approved_workspace=workspace_id,
                session_epoch=int(user.session_epoch or 0),
                refresh_token=kept.refresh_token, idp_session_id=kept.idp_session_id)
    ).rowcount
    if changed != 1:  # confirmed, denied or expired a moment ago
        db.rollback()
        raise NotFoundError(CODE_PAIRING_NOT_FOUND, "No program is waiting with this code")
    db.commit()
    logger.info("api access: pairing %s confirmed by account %s", row.id, user.id)


def begin_confirmation(db: Session, row: ApiPairing, binding: str) -> None:
    """A person pressed confirm for this pairing and is being sent to the provider:
    remember THAT request (``binding``: the SHA-256 over what the browser's confirmation
    cookie holds). Whatever was under way before is replaced — its answer will not be
    accepted any more."""
    db.execute(ApiPairing.__table__.update()
               .where(ApiPairing.id == row.id, ApiPairing.status == STATUS_PENDING)
               .values(confirm_hash=binding))
    db.commit()


def take_confirmation(db: Session, pairing_id: str, binding: str) -> bool:
    """Whether ``binding`` is the confirmation under way for that pairing — and spend it:
    one answer of the provider per request, whatever the answer turns out to be."""
    taken = db.execute(
        ApiPairing.__table__.update()
        .where(ApiPairing.id == pairing_id, ApiPairing.confirm_hash == binding)
        .values(confirm_hash=None)
    ).rowcount
    db.commit()
    return taken == 1


def open_pairing(db: Session, pairing_id: str) -> ApiPairing | None:
    """The pairing of that id while it still waits for a confirmation."""
    row = db.get(ApiPairing, pairing_id)
    if (row is None or row.status != STATUS_PENDING
            or users_service.as_utc(row.expires_at) <= clock.now()):
        return None
    return row


def require_workspace_access(db: Session, user: User, workspace_id: str | None) -> str:
    """The environment a credential is asked for, if this account may work in it (the
    rule of the console's own request boundary: a member's grant, any for an admin)."""
    if (not workspace_id or db.get(Workspace, workspace_id) is None
            or not _granted(db, user, workspace_id)):
        raise NotFoundError("workspace.not_found", "No such environment for this account")
    return workspace_id


def deny_pairing(db: Session, row: ApiPairing) -> None:
    db.execute(ApiPairing.__table__.update()
               .where(ApiPairing.id == row.id, ApiPairing.status == STATUS_PENDING)
               .values(status=STATUS_DENIED))
    db.commit()


@dataclass(frozen=True)
class Pending:
    interval: int


def collect(db: Session, device_code: str | None, settings: Settings | None = None, *,
            origin: str | None = None,
            expected_user_id: str | None = None) -> tuple[ApiCredential, str, User] | Pending:
    """One poll of the program that holds ``device_code``: ``Pending`` while nobody
    confirmed; the credential — ONCE — after somebody did. ``origin`` narrows it to one
    kind of request (a program's poll never collects what a console page asked for);
    ``expected_user_id`` (the console page's collect) refuses another account's.

    Raises ``Invalid`` for a device code that names no open pairing (counted by the
    caller like an invalid credential), 429 ``pairing.slow_down`` for a poll sooner than
    the interval, 410 ``pairing.expired`` / ``pairing.denied``."""
    current = settings or get_settings()
    if (not device_code or not device_code.startswith(DEVICE_PREFIX)
            or len(device_code) > _MAX_SECRET_LENGTH):
        raise Invalid("not_a_device_code")
    row = db.scalars(select(ApiPairing).where(ApiPairing.device_hash == _hash(device_code))).first()
    if row is None or (origin is not None and row.origin != origin) or (
            expected_user_id is not None and row.user_id not in (None, expected_user_id)
            # a chat channel's request is handed over by `channels.collect` alone: with the
            # channel's key, for its sender, with the number
            ) or (row.origin == ORIGIN_CHANNEL and origin != ORIGIN_CHANNEL):
        raise Invalid("unknown_device_code")
    now = clock.now()
    if users_service.as_utc(row.expires_at) <= now:
        db.delete(row)
        db.commit()
        raise AppError(CODE_PAIRING_EXPIRED, "This pairing expired — start again", status_code=410)
    from app.services import channels  # lazy: it builds on this module

    if channels.named_like_a_channel_since(db, row):
        # a chat channel was registered under the program's name since it asked: no
        # credential named like a bot is handed over, confirmed or not
        db.delete(row)
        db.commit()
        logger.warning("api access: pairing %s dropped — it is named like a chat channel "
                       "registered since", row.id)
        raise AppError(CODE_PAIRING_DENIED,
                       "A chat channel now has this program's name — start again under "
                       "another name", status_code=410)
    if row.status == STATUS_DENIED:
        db.delete(row)
        db.commit()
        raise AppError(CODE_PAIRING_DENIED, "The request was declined in the console",
                       status_code=410)
    interval = current.api_access_pairing_interval_seconds
    if row.status == STATUS_PENDING:
        last = users_service.as_utc(row.last_polled_at)
        row.last_polled_at = now
        db.commit()
        if last is not None and (now - last).total_seconds() < interval:
            raise AppError(CODE_PAIRING_SLOW_DOWN, "Polling too fast", {"interval": interval},
                           status_code=429, headers={"Retry-After": str(interval)})
        return Pending(interval=interval)
    # approved: hand the credential over once — the row goes in the same transaction
    with users_service.account_mutation_lock():
        db.expire_all()
        try:
            credential, raw, user = hand_over(db, row, current)
        except Declined as declined:
            db.commit()  # the pairing is spent either way
            raise declined.error from None
        db.commit()
        return credential, raw, user


class Declined(Exception):  # noqa: N818 — an outcome of `hand_over`, raised as `error`
    """A confirmed pairing whose credential is not issued after all. The pairing's
    deletion is staged; the caller commits it and raises ``error``."""

    def __init__(self, error: AppError | Invalid) -> None:
        super().__init__(str(error))
        self.error = error


def hand_over(db: Session, row: ApiPairing, settings: Settings, *,
              freed: int = 0) -> tuple[ApiCredential, str, User]:
    """Spend the confirmed pairing ``row`` and issue its credential — staged, under the
    caller's ``account_mutation_lock`` and on rows the caller read inside it; the caller
    commits. Raises ``Declined`` (the pairing's deletion staged with it) when another
    poll took it a moment ago or the account may not have a credential any more.
    ``freed``: the account's credentials the caller ends in the same commit
    (`require_room`)."""
    try:
        confirmed = {name: getattr(row, name) for name in (
            "id", "user_id", "approved_workspace", "session_epoch", "refresh_token",
            "idp_session_id", "client_name", "client_host", "requested_from", "origin")}
    except ObjectDeletedError:  # another poll collected it a moment ago
        db.rollback()
        raise Declined(Invalid("already_collected")) from None
    declined = AppError(CODE_PAIRING_DENIED,
                        "The confirmation is no longer valid — start again", status_code=410)
    taken = db.execute(delete(ApiPairing).where(
        ApiPairing.id == confirmed["id"], ApiPairing.status == STATUS_APPROVED)).rowcount
    if taken != 1:  # another poll collected it a moment ago
        db.rollback()
        raise Declined(Invalid("already_collected"))
    user = db.get(User, confirmed["user_id"]) if confirmed["user_id"] else None
    workspace_id = confirmed["approved_workspace"]
    if (user is None or user.status != users_service.STATUS_ACTIVE
            or users_service.is_expired(user, clock.now())
            # signed out (or disabled) between the confirmation and this poll
            or int(user.session_epoch or 0) != int(confirmed["session_epoch"] or 0)
            or not workspace_id or db.get(Workspace, workspace_id) is None
            or not _granted(db, user, workspace_id)):
        raise Declined(declined)
    try:
        return (*issue(
            db, user=user, workspace_id=workspace_id,
            kept=Kept(confirmed["refresh_token"], confirmed["idp_session_id"]),
            name=confirmed["client_name"], origin=confirmed["origin"],
            client_host=confirmed["client_host"],
            requested_from=confirmed["requested_from"], settings=settings, freed=freed), user)
    except AppError:
        db.rollback()
        db.execute(delete(ApiPairing).where(ApiPairing.id == confirmed["id"]))
        raise Declined(declined) from None


def forget_pairings_of(db: Session, user_id: str) -> None:
    """Drop the confirmations of an account whose sessions end (staged): what a program
    has not collected yet is never handed over. Their copy of the refresh token belongs
    to the provider session of the sign-in that confirmed them, which ends with it."""
    db.execute(delete(ApiPairing).where(ApiPairing.user_id == user_id))
    _forget_channel_requests(db)


def _forget_channel_requests(db: Session) -> None:
    """What a chat channel recorded about pairing rows that are gone (staged)."""
    from app.services import channels  # lazy: it builds on this module

    channels.sweep(db)


def credentials_of(db: Session, user_ids: Any) -> list[ApiCredential]:
    return list(db.scalars(select(ApiCredential).where(ApiCredential.user_id.in_(user_ids))).all())


def forget_workspace(db: Session, workspace_id: str) -> int:
    """An environment is purged (staged): its credentials go the way every credential
    goes — their refresh tokens revoked or held by `users.forget_kept`'s rule — instead of
    being dropped by the purge's raw DELETE with the tokens left good at the provider."""
    rows = list(db.scalars(
        select(ApiCredential).where(ApiCredential.workspace_id == workspace_id)).all())
    users_service.forget_kept(db, credentials=rows, why="workspace_gone")
    return len(rows)
