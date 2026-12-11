"""Console account service — identity-provider accounts and their admin management.

The built-in admin lives in settings (`auth_username`/`auth_password`); every
*other* console account is a `users` row created here the first time its owner
signs in through the identity provider (`services/oidc.py`). The provider owns the
credential and says who someone is; this table says what they may do: accounts start
`pending` until an administrator approves them, and they are time-boxed —
`expires_at` is authoritative and re-checked on every guarded request, so an
expired or disabled account loses access immediately.
"""

import hashlib
import logging
import re
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError, NotFoundError
from app.models.ledger import ApiCredential, OidcSession, User, UserWorkspace, Workspace
from app.services import token_revocation
from app.services.strands_eval.replay_partition import REPLAY_MARK

logger = logging.getLogger("launchpad.auth")

# Member-grantable capabilities and what a member holds of each when nobody decided
# otherwise. Defined here (not in routers.auth, which imports this module) so both auth
# and the users console share one table.
#
# A newly approved member is a business user: it talks to agents and may consent to a
# tool acting as itself, and that is all. Every permission that lets a person create,
# change or delete something in the AWS account the environments share — agents and the
# roles they run under, outbound credentials, gateway targets, memories, policies, billable
# evaluation runs — is OFF until an administrator grants it to that person (the Users
# console; the approval dialog offers them, unticked). `users.permissions` stores the
# explicit choices ({key: bool}); a key that is absent, or a None column, means the
# default below — never "granted". A key added later must name its default here, and the
# safe default is False (`tests/test_default_member_permissions.py` pins the table).
PERMISSION_DEFAULTS: dict[str, bool] = {
    "agents.deploy": False,
    "agents.delete": False,
    "agents.convert": False,
    "eval.run": False,
    "identity.manage": False,
    # consenting to a tool acting as oneself (and withdrawing it): what a business user
    # needs to use an agent whose tool signs in as the caller
    "identity.grant": True,
    "memory.manage": False,
    # author / publish / apply Cedar policies (switching to enforce stays admin-only)
    "policy.manage": False,
}
AGENT_PERMISSIONS = tuple(PERMISSION_DEFAULTS)


def permission_granted(overrides: dict[str, bool] | None, key: str) -> bool:
    """Whether a MEMBER row with these stored choices holds `key`: the explicit choice
    when there is one, else the default. Only a literal True / False is a choice."""
    choice = (overrides or {}).get(key)
    return choice if isinstance(choice, bool) else PERMISSION_DEFAULTS[key]

# --- names ------------------------------------------------------------------

# The console's user-name rule; the provider's user name is fitted to it on the
# first sign-in (`derive_username`).
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$")
# What a console user name never begins with: the mark every replay memory partition
# carries after `<agent>__` (`strands_eval/replay_partition`). A job's replay memory is
# found by the prefix `<agent>__replay-<16 hex>-`; a person named like that would have
# their own partition under it. The purge deletes replay partitions by name and would
# leave it (`services/replay_memory.purge_scope`) — this keeps the two apart to begin with.
RESERVED_USERNAME_LEADS: tuple[str, ...] = (REPLAY_MARK,)
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9]([A-Za-z0-9.-]{0,251})\.[A-Za-z]{2,24}$"
)
_EMAIL_MAX_LENGTH = 160  # `users.email`


def normalize_username(username: str) -> str:
    return (username or "").strip()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


# --- state helpers ----------------------------------------------------------


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; re-attach UTC before comparing."""
    if value is None:
        return None
    # an inbound value may carry +08:00 — convert, never relabel
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def is_expired(user: User, now: datetime | None = None) -> bool:
    expires_at = as_utc(user.expires_at)
    if expires_at is None:
        return False
    return expires_at <= (now or datetime.now(UTC))


STATUS_PENDING = "pending"
STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"
STATUSES = (STATUS_PENDING, STATUS_ACTIVE, STATUS_DISABLED)


def account_state(user: User, now: datetime | None = None) -> str:
    """`pending` | `disabled` | `expired` | `active` — derived, never stored."""
    if user.status == STATUS_PENDING:
        return STATUS_PENDING
    if user.status != STATUS_ACTIVE:
        return STATUS_DISABLED
    return "expired" if is_expired(user, now) else STATUS_ACTIVE


def days_remaining(user: User, now: datetime | None = None) -> int | None:
    """Whole days left before expiry (0 once lapsed); None = never expires."""
    expires_at = as_utc(user.expires_at)
    if expires_at is None:
        return None
    seconds = (expires_at - (now or datetime.now(UTC))).total_seconds()
    return max(0, int(seconds // 86400))


def has_mailbox(email: str | None) -> bool:
    """Whether `email` can receive anything. An account opened without an address carries
    one the provider made up, `<login name>@….invalid` — a domain reserved so that no
    mailbox can have it. The address stays the account's key at the data service; it is not
    somewhere to write to, and not a mail domain to count."""
    return bool(email) and not (email or "").rpartition("@")[2].lower().endswith(".invalid")


def serialize(
    user: User, now: datetime | None = None, workspaces: list[str] | None = None
) -> dict[str, Any]:
    """Console-facing shape. The provider's subject identifier stays in the backend.

    `workspaces` is the account's grant list; the caller passes it because it
    needs a ledger session this function does not take. Admins reach every
    workspace by role, so their (usually empty) grant list is not a capability
    statement.
    """
    moment = now or datetime.now(UTC)
    expires_at = as_utc(user.expires_at)
    last_login = as_utc(user.last_login_at)
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": user.role,
        # "idp_group": an administrator by the identity provider's group — the provider
        # decides the role, the console cannot change it; null otherwise
        "role_source": user.role_source,
        "status": user.status,
        "state": account_state(user, moment),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "days_remaining": days_remaining(user, moment),
        "created_at": (as_utc(user.created_at) or moment).isoformat(),
        "last_login_at": last_login.isoformat() if last_login else None,
        "login_count": user.login_count,
        "permissions": effective_permissions(user),
        "workspaces": workspaces or [],
    }


def effective_permissions(user: User) -> dict[str, bool]:
    """Full permission map as it will be enforced (admins hold everything)."""
    return {
        key: user.role == "admin" or permission_granted(user.permissions, key)
        for key in AGENT_PERMISSIONS
    }


# --- lookups ----------------------------------------------------------------


def find_by_username(db: Session, username: str) -> User | None:
    key = normalize_username(username).lower()
    if not key:
        return None
    return db.scalars(select(User).where(User.username_key == key)).first()


def find_by_email(db: Session, email: str) -> User | None:
    address = normalize_email(email)
    if not address:
        return None
    return db.scalars(select(User).where(User.email == address)).first()


def active_admin_ids(db: Session, now: datetime | None = None) -> set[str]:
    """Ids of the `users` rows that can sign in as an administrator right now.

    The config-driven built-in admin is deliberately NOT counted: it is a
    break-glass credential, and the last-admin guard exists so that account
    management never depends on it — at least one real admin row must remain.
    """
    moment = now or datetime.now(UTC)
    rows = db.scalars(
        select(User).where(User.role == "admin", User.status == STATUS_ACTIVE)
    )
    return {row.id for row in rows if not is_expired(row, moment)}


def _is_active_admin(user: User) -> bool:
    return user.role == "admin" and user.status == STATUS_ACTIVE and not is_expired(user)


def _patch_removes_admin(user: User, patch: dict[str, Any]) -> bool:
    """Whether applying `patch` to an active admin row leaves it unable to administer."""
    if not _is_active_admin(user):
        return False
    # only the VALID non-admin values count: an invalid role / status still gets its 400
    if patch.get("role") == "member":
        return True
    if patch.get("status") in (STATUS_PENDING, STATUS_DISABLED):
        return True
    if "expires_at" in patch:
        value = patch["expires_at"]
        if isinstance(value, datetime) and as_utc(value) <= datetime.now(UTC):
            return True
    return False


def ensure_not_last_admin(db: Session, user: User) -> None:
    """409 `users.last_admin` when `user` is the only active administrator row."""
    if not active_admin_ids(db) - {user.id}:
        raise AppError(
            "users.last_admin",
            "This is the last active administrator account; promote another account "
            "before demoting, disabling, expiring or deleting it",
            {"user_id": user.id, "username": user.username},
            status_code=409,
        )


def get_user(db: Session, user_id: str) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise NotFoundError("users.not_found", "User not found")
    return user


# --- sign-in through the identity provider ----------------------------------

# `users.role_source` of an administrator the identity provider's group made one
# (`services/provider_roles.py`); the provider decides that role, not the console.
ROLE_SOURCE_GROUP = "idp_group"
CODE_ROLE_FROM_PROVIDER = "users.role_from_provider"

CODE_NO_EMAIL = "auth.oidc_no_email"
CODE_IDENTITY_CONFLICT = "auth.oidc_identity_conflict"


def find_by_identity(db: Session, issuer: str, subject: str) -> User | None:
    return db.scalars(
        select(User).where(User.idp_issuer == issuer, User.idp_subject == subject)
    ).first()


# The ledger's actor of every conversation recorded while sign-in was off (the local
# operator; `routers/chat._caller`). A row without a creator is its first actor's
# (`session_visibility._own`), so nobody is given this name.
OPEN_CONSOLE_ACTOR = "river"


def derive_username(db: Session, preferred: str, email: str, settings: Settings) -> str:
    """A free console user name for a provider account.

    The provider's user name is taken as it is when it fits the console's rule (3-32 of
    `[A-Za-z0-9._-]`, starting with a letter or digit). When it does not — it may be an
    e-mail address — the part before `@` is kept, what the rule does not allow is
    dropped, and it is numbered (`-2`, `-3`, …) until it is free. The built-in
    administrator's name and the open console's operator's are never handed out, and no
    name begins with `replay-`
    (`RESERVED_USERNAME_LEADS`): that lead is dropped like a character the rule does not
    allow.
    """
    source = normalize_username(preferred) or email
    base = re.sub(r"[^A-Za-z0-9._-]", "", source.split("@", 1)[0]).lstrip("._-")
    while base.lower().startswith(RESERVED_USERNAME_LEADS):
        lead = next(mark for mark in RESERVED_USERNAME_LEADS if base.lower().startswith(mark))
        base = base[len(lead):].lstrip("._-")
    base = base[:28]
    if len(base) < 3:
        base = f"{base or 'user'}-user"[:28]
    reserved = {settings.auth_username.strip().lower(), OPEN_CONSOLE_ACTOR}
    for suffix in ("", *(f"-{n}" for n in range(2, 1000))):
        candidate = f"{base}{suffix}"
        if candidate.lower() not in reserved and find_by_username(db, candidate) is None:
            return candidate
    raise AppError(
        CODE_IDENTITY_CONFLICT, "No free user name for this identity", status_code=401
    )


def _token_email(email: Any) -> str:
    address = normalize_email(email) if isinstance(email, str) else ""
    if not address or len(address) > _EMAIL_MAX_LENGTH or not _EMAIL_RE.match(address):
        raise AppError(
            CODE_NO_EMAIL,
            "The identity provider sent no usable e-mail address for this identity",
            status_code=401,
        )
    return address


def sign_in_with_identity(
    db: Session,
    *,
    issuer: str,
    subject: str,
    email: Any,
    preferred_username: Any = None,
    settings: Settings | None = None,
    on_identified: Callable[[Session, User], Any] | None = None,
) -> User:
    """The console account behind a validated ID token; raises why it may not sign in.

    `on_identified` runs once the account's row is known (found or just created) and
    before its status decides anything: what the token says about the person besides who
    they are — the provider's administrators' group — is applied there
    (`services/provider_roles.py`), so a member of that group is not held at "pending".

    The account is found by (`iss`, `sub`) only — never by e-mail or user name, which
    can change or be reused at the provider. An identity seen for the first time gets a
    `pending` member row and is refused with `auth.account_pending` until an
    administrator approves it in the Users console; no identity at the provider gains
    access to the console by itself. After that the row decides: `auth.account_pending`,
    `auth.account_disabled`, `auth.account_expired`, or the account. The e-mail address
    follows the provider on every sign-in (the provider is its source of truth); the
    user name is fixed at creation, because resources display their creator by it.
    """
    current = settings or get_settings()
    address = _token_email(email)
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        user = find_by_identity(db, issuer, subject)
        holder = find_by_email(db, address)
        if user is None:
            if holder is not None:
                # another identity's account already carries this address
                logger.warning(
                    "oidc: first sign-in refused, e-mail already belongs to user_id=%s",
                    holder.id,
                )
                raise AppError(
                    CODE_IDENTITY_CONFLICT,
                    "This e-mail address already belongs to another console account",
                    status_code=401,
                )
            user = _create_pending(db, issuer, subject, address, preferred_username, current)
            logger.info("oidc: first sign-in, pending account user_id=%s", user.id)
        elif user.email != address:
            if holder is None:
                user.email = address
                db.commit()
            else:
                logger.warning(
                    "oidc: e-mail of user_id=%s not updated, the new address belongs to "
                    "user_id=%s",
                    user.id,
                    holder.id,
                )
    if on_identified is not None:
        on_identified(db, user)
        db.refresh(user)
    if user.status == STATUS_PENDING:
        raise AppError(
            "auth.account_pending",
            "This account is waiting for administrator approval",
            status_code=401,
        )
    if user.status != STATUS_ACTIVE:
        raise AppError("auth.account_disabled", "This account is disabled", status_code=401)
    if is_expired(user):
        raise AppError("auth.account_expired", "This account has expired", status_code=401)
    return user


def _create_pending(
    db: Session, issuer: str, subject: str, address: str, preferred_username: Any,
    settings: Settings,
) -> User:
    """The `pending` member row of an identity the console has no account for yet."""
    preferred = preferred_username if isinstance(preferred_username, str) else ""
    name = derive_username(db, preferred, address, settings)
    user = User(
        username=name,
        username_key=name.lower(),
        email=address,
        idp_issuer=issuer,
        idp_subject=subject,
        role="member",
        status=STATUS_PENDING,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def account_for_approved_application(
    db: Session,
    *,
    issuer: str,
    subject: str,
    email: Any,
    preferred_username: Any = None,
    settings: Settings | None = None,
) -> User:
    """The console account of an identity an administrator has just approved at the
    provider, before its owner ever signs in: the same `pending` row a first sign-in
    creates, for the caller to approve with `apply_patch`. Found by (`iss`, `sub`) when
    it exists already. Raises `auth.oidc_identity_conflict` when another identity's
    account carries the address — the same refusal that identity's first sign-in would meet.
    """
    current = settings or get_settings()
    address = _token_email(email)
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        user = find_by_identity(db, issuer, subject)
        if user is not None:
            return user
        if find_by_email(db, address) is not None:
            raise AppError(
                CODE_IDENTITY_CONFLICT,
                "This e-mail address already belongs to another console account",
                status_code=409,
            )
        user = _create_pending(db, issuer, subject, address, preferred_username, current)
        logger.info("oidc: account for an approved application, user_id=%s", user.id)
        return user


def record_login(db: Session, user: User) -> None:
    user.last_login_at = datetime.now(UTC)
    user.login_count = (user.login_count or 0) + 1
    db.commit()


def note_authentication(db: Session, user_id: str, auth_time: Any) -> None:
    """A sign-in's ID token said the person authenticated at `auth_time` (the provider's
    clock): remember the latest. Commits."""
    claim_authentication(db, user_id, auth_time)


def claim_authentication(db: Session, user_id: str, auth_time: Any) -> bool:
    """Whether `auth_time` is LATER than every authentication of this account the provider
    has reported to the console so far — and, if so, remember it as the latest, in one
    statement: two answers that carry the same authentication cannot both claim it.
    Commits. `False` also for a value that is not a time."""
    if isinstance(auth_time, bool) or not isinstance(auth_time, (int, float)):
        return False
    moment = int(auth_time)
    claimed = db.execute(
        User.__table__.update()
        .where(User.id == user_id,
               or_(User.idp_auth_time.is_(None), User.idp_auth_time < moment))
        .values(idp_auth_time=moment)
    ).rowcount
    db.commit()
    return claimed == 1


# --- provider sessions --------------------------------------------------------
#
# One `oidc_sessions` row per console sign-in through the provider: the ID token the
# provider's logout wants back (`routers.auth.logout`) and the provider's session id
# (`sid`), which is all a back-channel logout token is required to carry.


def _handle_hash(handle: str) -> str:
    return hashlib.sha256(handle.encode("utf-8")).hexdigest()


def open_oidc_session(
    db: Session, user: User, id_token: str, session_id: str | None, expires_at: datetime,
    *, refresh_token: str | None = None,
) -> str:
    """Keep `id_token` for the sign-out and the (already encrypted) `refresh_token` for the
    turns that act for the user; returns the opaque handle the browser carries."""
    handle = secrets.token_urlsafe(32)
    purge_oidc_sessions(db)
    db.add(
        OidcSession(
            handle_hash=_handle_hash(handle),
            user_id=user.id,
            id_token=id_token,
            refresh_token=refresh_token,
            idp_session_id=session_id,
            expires_at=expires_at,
        )
    )
    db.commit()
    return handle


def purge_oidc_sessions(db: Session) -> int:
    """Forget the sign-ins whose time has run out — their own, or their account's — and
    have the refresh tokens they kept revoked at the provider (staged; the caller commits).
    Returns how many."""
    now = datetime.now(UTC)
    lapsed_accounts = select(User.id).where(User.expires_at.is_not(None), User.expires_at <= now)
    rows = db.scalars(select(OidcSession).where(or_(
        OidcSession.expires_at <= now, OidcSession.user_id.in_(lapsed_accounts)))).all()
    _forget(db, rows)
    return len(rows)


def _forget(db: Session, rows: Sequence[OidcSession]) -> None:
    """Delete the kept console sign-ins `rows` (see `forget_kept`)."""
    forget_kept(db, sign_ins=rows)


def forget_kept(db: Session, *, sign_ins: Sequence[OidcSession] = (),
                credentials: Sequence[ApiCredential] = (),
                why: str | Mapping[str, str] | None = None) -> None:
    """Delete kept sign-ins — console sign-ins and `/v1` access credentials
    (`services/api_access.py`), each of which keeps a refresh token — and have their
    refresh tokens revoked at the provider (`services/token_revocation.py`): forgetting a
    token here does not end it there. Staged; the caller commits.

    **A provider session's tokens are revoked when the console's LAST record of that
    session goes.** A credential belongs to the provider session (`sid`) of the browser
    that confirmed it, as that browser's console sign-in does, and revoking any refresh
    token of a provider session ends the console's part of that session there (measured
    against the platform's Keycloak: the console's other tokens of the same `sid` are
    refused afterwards — the whole session is gone when no other application is signed in
    to it). So when a console sign-in lapses after eight hours while a credential of
    the same provider session goes on, its token is not sent yet — the credential would
    die with it: it is HELD in the revocation queue and released, with every other held
    token of that session, when the last record of the session is forgotten. Every token
    is revoked in the end, whichever way the provider counts. A record without a `sid`
    shares nothing and is revoked at once."""
    gone = [*sign_ins, *credentials]
    if not gone:
        return
    if credentials:
        # a credential confirmed for a chat channel: its binding goes with it and leaves
        # a record of when and `why` (one reason, or one per credential id)
        from app.services import channels  # lazy: it builds on this module

        channels.credentials_ended(db, credentials, why)
    for row in gone:
        db.delete(row)
    db.flush()
    session_ids = {row.idp_session_id for row in gone if row.idp_session_id}
    still_kept: set[str] = set()
    if session_ids:
        for model in (OidcSession, ApiCredential):
            still_kept.update(db.scalars(
                select(model.idp_session_id).where(model.idp_session_id.in_(session_ids))
            ).all())
    for row in gone:
        token_revocation.queue(db, row.refresh_token, session_id=row.idp_session_id,
                               hold=row.idp_session_id in still_kept)
    token_revocation.release(db, session_ids - still_kept)


def handle_hash(handle: str) -> str:
    """The key of the `oidc_sessions` row behind a browser's sign-in handle."""
    return _handle_hash(handle)


def account_mutation_lock() -> threading.RLock:
    """The lock every account mutation takes (`_ACCOUNT_MUTATION_LOCK`): handing over an
    access credential re-reads the account under it."""
    return _ACCOUNT_MUTATION_LOCK


def close_oidc_session(db: Session, handle: str | None) -> str | None:
    """Forget the sign-in behind `handle`; returns its ID token (None = unknown / lapsed)."""
    if not handle:
        return None
    row = db.get(OidcSession, _handle_hash(handle))
    if row is None:
        return None
    id_token = row.id_token if as_utc(row.expires_at) > datetime.now(UTC) else None
    _forget(db, [row])
    db.commit()
    return id_token


def end_sessions(db: Session, user: User, *, why: str = "sessions_ended") -> None:
    """End every console session of the account at once (staged; the caller commits).

    The session cookie carries the epoch it was issued under and `resolve_identity`
    refuses any other, so bumping it is all it takes — there is no session store to
    sweep. The kept ID tokens go with it, and so do the kept refresh tokens, which are
    also revoked at the provider once this is committed. The account's `/v1` access
    credentials end here too (`services/api_access.py`): they carry the epoch as well, and
    their rows — with the confirmations a program has not collected yet — are deleted.
    """
    from app.services import api_access  # lazy: it reads this module's account helpers

    user.session_epoch = (user.session_epoch or 0) + 1
    api_access.forget_pairings_of(db, user.id)
    api_access.forget_notices_of(db, user.id)
    forget_kept(
        db,
        sign_ins=db.scalars(select(OidcSession).where(OidcSession.user_id == user.id)).all(),
        credentials=api_access.credentials_of(db, [user.id]),
        why=why,  # what a chat channel's binding record says ended it
    )


def end_sessions_for_identity(
    db: Session, issuer: str, subject: str | None, session_id: str | None = None
) -> User | None:
    """Back-channel logout: the provider says this identity's session ended.

    Ends EVERY console session of the account, not only the one that started from that
    provider session: the console cannot tell them apart from the cookie alone, and
    ending too many costs one click (the provider signs the user back in silently
    while their other provider sessions live). Returns the account, or None when the
    identity has none.
    """
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        user = find_by_identity(db, issuer, subject) if subject else None
        if user is None and session_id:
            row = db.scalars(
                select(OidcSession).where(OidcSession.idp_session_id == session_id)
            ).first()
            user = db.get(User, row.user_id) if row is not None else None
            if user is not None and user.idp_issuer != issuer:
                user = None
        if user is None:
            return None
        end_sessions(db, user, why="provider_logout")
        db.commit()
        return user


def disable_for_provider(db: Session, user: User, reason: str) -> bool:
    """The identity provider says this person may not sign in any more (disabled or
    deleted there): the console account is disabled and its sessions end — the `/v1`
    access credentials with them — in one transaction. True when the row changed.

    Deliberately NOT subject to the last-admin guard: the guard keeps administrators from
    locking themselves out by accident, while this is the provider withdrawing a person;
    the built-in administrator remains. Re-enabling is an administrator's explicit act in
    the Users console (and no credential comes back with the account).
    """
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        current = db.get(User, user.id)
        if current is None or current.status == STATUS_DISABLED:
            return False
        end_sessions(db, current, why="disabled_at_provider")
        current.status = STATUS_DISABLED
        db.commit()
    logger.warning(
        "account user_id=%s disabled: %s at the identity provider", user.id, reason
    )
    return True


# --- admin management -------------------------------------------------------

STATUS_FILTERS = ("all", "pending", "active", "expired", "disabled")


@dataclass(frozen=True)
class UserPage:
    items: list[dict[str, Any]]
    total: int
    limit: int
    offset: int


def list_users(
    db: Session,
    q: str | None = None,
    status: str = "all",
    limit: int = 50,
    offset: int = 0,
) -> UserPage:
    now = datetime.now(UTC)
    stmt = select(User)
    if q and q.strip():
        # What was typed, as text: any case, and `%` / `_` are characters of a name here,
        # not wildcards (as a wildcard, the `_` of `a_b` would match `a-b…`).
        typed = q.strip().lower()
        for special in ("\\", "%", "_"):
            typed = typed.replace(special, "\\" + special)
        needle = f"%{typed}%"
        stmt = stmt.where(
            or_(
                func.lower(User.username).like(needle, escape="\\"),
                func.lower(User.email).like(needle, escape="\\"),
            )
        )
    rows = list(db.scalars(stmt.order_by(User.created_at.desc())))
    # expiry is time-derived, so status filtering happens in Python against the
    # same helper the auth path uses (one definition of "expired")
    if status in (STATUS_PENDING, STATUS_ACTIVE, "expired", STATUS_DISABLED):
        rows = [row for row in rows if account_state(row, now) == status]
    total = len(rows)
    window = rows[offset : offset + limit] if limit > 0 else rows[offset:]
    grants = workspace_grants(db, [row.id for row in window])
    return UserPage(
        items=[serialize(row, now, grants.get(row.id, [])) for row in window],
        total=total,
        limit=limit,
        offset=offset,
    )


def compute_stats(db: Session, settings: Settings | None = None) -> dict[str, Any]:
    current = settings or get_settings()
    now = datetime.now(UTC)
    rows: Sequence[User] = list(db.scalars(select(User)))
    states = [account_state(row, now) for row in rows]

    def _created(row: User) -> datetime:
        return as_utc(row.created_at) or now

    week_ago = now - timedelta(days=7)
    expiring_soon = 0
    for row, state in zip(rows, states, strict=True):
        expires_at = as_utc(row.expires_at)
        if (
            state == STATUS_ACTIVE
            and expires_at is not None
            and expires_at - now <= timedelta(days=3)
        ):
            expiring_soon += 1

    day_keys = [(now - timedelta(days=offset)).date() for offset in range(13, -1, -1)]
    counts = dict.fromkeys(day_keys, 0)
    for row in rows:
        day = _created(row).date()
        if day in counts:
            counts[day] += 1

    domains: dict[str, int] = {}
    for row in rows:
        domain = row.email.rpartition("@")[2]
        if domain and has_mailbox(row.email):
            domains[domain] = domains.get(domain, 0) + 1
    top_domains = sorted(domains.items(), key=lambda item: (-item[1], item[0]))[:5]

    return {
        "total": len(rows),
        "pending": states.count(STATUS_PENDING),
        "active": states.count(STATUS_ACTIVE),
        "expired": states.count("expired"),
        "disabled": states.count(STATUS_DISABLED),
        "expiring_soon": expiring_soon,
        "registered_last_7d": sum(1 for row in rows if _created(row) >= week_ago),
        "active_last_7d": sum(
            1
            for row in rows
            if row.last_login_at is not None and (as_utc(row.last_login_at) or now) >= week_ago
        ),
        "registrations": [
            {"date": day.isoformat(), "count": counts[day]} for day in day_keys
        ],
        "top_domains": [{"domain": domain, "count": count} for domain, count in top_domains],
        "valid_days": current.auth_account_valid_days,
    }


def extend_validity(user: User, days: int) -> None:
    """Add `days` on top of the remaining validity (revive from now if lapsed)."""
    now = datetime.now(UTC)
    base = as_utc(user.expires_at) or now
    user.expires_at = max(base, now) + timedelta(days=days)


# The last-admin guard is a read-then-write; two administrators
# demoting / deleting each other at the same instant both read "another admin remains" and
# both commit. One uvicorn worker over SQLite, so a process-level lock around check + commit
# serialises every account mutation (the ledger's own writer lock does the cross-process part).
_ACCOUNT_MUTATION_LOCK = threading.RLock()


def apply_patch(
    db: Session,
    user: User,
    patch: dict[str, Any],
    settings: Settings | None = None,
) -> None:
    """Apply an admin patch in place (serialised — see `_ACCOUNT_MUTATION_LOCK`)."""
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()  # read the guard's rows as committed by the previous holder
        _apply_patch(db, user, patch, settings)


def _apply_patch(
    db: Session,
    user: User,
    patch: dict[str, Any],
    settings: Settings | None = None,
) -> None:
    """Apply an admin patch in place.

    `patch` only carries keys the caller actually sent, so `{"expires_at": None}`
    means "never expires" while an omitted key leaves the field alone.
    """
    current = settings or get_settings()
    # An administrator by the identity provider's group: the provider decides the role (and
    # with it that the account does not expire) at every sign-in. A change made here would
    # be undone at the next one without anybody being told, so it is refused with the way
    # to do it. Disabling the account stays the console's to decide.
    if user.role_source == ROLE_SOURCE_GROUP and {"role", "expires_at", "extend_days"} & set(patch):
        # Imported here: services.identity_provider is read by modules that read this one.
        from app.services import identity_provider

        if identity_provider.current(current).admin_group(current) is not None:
            raise AppError(
                CODE_ROLE_FROM_PROVIDER,
                "This account is an administrator because of its group at the identity "
                "provider; take it out of that group there to change its role or validity",
                {"user_id": user.id, "username": user.username},
                status_code=409,
            )
        # No group decides any more (the deployment withdrew it; another provider only): the
        # role the group once gave would otherwise stay for good, with nobody able to take it
        # away. It is the console's to change again, and the account's from now on.
        user.role_source = None
    # never let a patch (incl. an admin's own self-demotion) remove the last
    # active administrator row — the console would be left to the break-glass admin.
    if _patch_removes_admin(user, patch):
        ensure_not_last_admin(db, user)
    if "status" in patch:
        status = patch["status"]
        if status not in STATUSES:
            raise AppError(
                "users.invalid_status", f"Status must be one of {', '.join(STATUSES)}"
            )
        approving = user.status == STATUS_PENDING and status == STATUS_ACTIVE
        if status != STATUS_ACTIVE and user.status == STATUS_ACTIVE:
            # a disabled account's cookies must not come back to life when it is
            # re-enabled later
            end_sessions(db, user, why="account_disabled")
        user.status = status
        # approving a pending account starts its validity window, unless the same
        # patch sets the expiry explicitly
        if approving and user.expires_at is None and not {"expires_at", "extend_days"} & set(patch):
            user.expires_at = datetime.now(UTC) + timedelta(
                days=current.auth_account_valid_days
            )
    if "role" in patch:
        role = patch["role"]
        if role not in ("admin", "member"):
            raise AppError("users.invalid_role", "Role must be admin or member")
        user.role = role
    if "extend_days" in patch and patch["extend_days"] is not None:
        days = int(patch["extend_days"])
        if not 1 <= days <= 3650:
            raise AppError("users.invalid_extension", "Extension must be 1-3650 days")
        extend_validity(user, days)
    if "expires_at" in patch:
        value = patch["expires_at"]
        user.expires_at = as_utc(value) if isinstance(value, datetime) else None
    if "permissions" in patch:
        user.permissions = _merged_permissions(user.permissions, patch["permissions"])
    if "workspaces" in patch:
        set_workspace_grants(db, user, patch["workspaces"])
    db.commit()
    db.refresh(user)


def workspace_grants(db: Session, user_ids: Sequence[str]) -> dict[str, list[str]]:
    """Granted workspace ids per user id, for the ids asked about."""
    if not user_ids:
        return {}
    rows = db.execute(
        select(UserWorkspace.user_id, UserWorkspace.workspace_id).where(
            UserWorkspace.user_id.in_(list(user_ids))
        )
    ).all()
    grants: dict[str, list[str]] = {}
    for user_id, workspace_id in rows:
        grants.setdefault(user_id, []).append(workspace_id)
    return {user_id: sorted(ids) for user_id, ids in grants.items()}


def set_workspace_grants(db: Session, user: User, value: Any) -> None:
    """Replace this account's workspace grants with `value` (None clears them).

    A full replacement rather than a per-workspace toggle: the console edits the
    whole set, and two concurrent toggles against a replacement list cannot
    resurrect a grant the other one just removed. Staged on the session; the
    caller commits.
    """
    if value is None:
        requested: set[str] = set()
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        requested = {item.strip() for item in value if item.strip()}
    else:
        raise AppError(
            "users.invalid_workspaces", "workspaces must be a list of workspace ids"
        )
    if requested:
        known = set(
            db.scalars(select(Workspace.id).where(Workspace.id.in_(sorted(requested))))
        )
        unknown = sorted(requested - known)
        if unknown:
            raise AppError(
                "users.invalid_workspaces",
                f"Unknown workspace id(s): {', '.join(unknown)}",
            )
    current = set(
        db.scalars(
            select(UserWorkspace.workspace_id).where(UserWorkspace.user_id == user.id)
        )
    )
    for workspace_id in current - requested:
        db.query(UserWorkspace).filter(
            UserWorkspace.user_id == user.id,
            UserWorkspace.workspace_id == workspace_id,
        ).delete()
    for workspace_id in requested - current:
        db.add(UserWorkspace(user_id=user.id, workspace_id=workspace_id))


def _merged_permissions(
    current: dict[str, bool] | None, value: Any
) -> dict[str, bool] | None:
    """The stored choices after a PATCH that sent `value`.

    A map sets exactly the keys it names and leaves every other stored choice as it is —
    the console toggles one permission at a time, and granting or taking away one must
    never change another. `null` forgets every choice: the account is a business user
    again (`PERMISSION_DEFAULTS`). Nothing here turns "not mentioned" into "granted".
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AppError("users.invalid_permissions", "permissions must be an object")
    unknown = sorted(set(value) - set(AGENT_PERMISSIONS))
    if unknown:
        raise AppError(
            "users.invalid_permissions",
            f"Unknown permission key(s): {', '.join(unknown)}",
        )
    if not all(isinstance(flag, bool) for flag in value.values()):
        raise AppError("users.invalid_permissions", "permission values must be booleans")
    stored = {
        key: flag for key, flag in (current or {}).items()
        if key in PERMISSION_DEFAULTS and isinstance(flag, bool)
    }
    return {**stored, **value} or None


def require_deletable(db: Session, user: User, *, actor_user_id: str | None = None) -> None:
    """Raise what refuses the deletion of `user` on the console's own side, before anything
    is changed anywhere (the account's identity at the provider is deleted first).

    Guards: an administrator never deletes their own account (409
    `users.self_delete`; `actor_user_id` is None for the config admin, who has no row to
    delete), and the last active administrator row is never deleted (409 `users.last_admin`)."""
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        _require_deletable(db, user, actor_user_id)


def _require_deletable(db: Session, user: User, actor_user_id: str | None) -> None:
    if actor_user_id is not None and actor_user_id == user.id:
        raise AppError(
            "users.self_delete",
            "You cannot delete your own account; ask another administrator",
            {"user_id": user.id},
            status_code=409,
        )
    if _is_active_admin(user):
        ensure_not_last_admin(db, user)


def delete_user(
    db: Session,
    user: User,
    *,
    actor_user_id: str | None = None,
    identity_gone: bool = False,
) -> None:
    """Delete the account (serialised with every other account mutation).

    `identity_gone`: the account's identity at the provider was deleted a moment ago, after
    `require_deletable` passed. The row then goes whatever changed in between — an account
    nobody can sign in to must not stay behind as a half-deleted one."""
    with _ACCOUNT_MUTATION_LOCK:
        db.expire_all()
        _delete_user(db, user, actor_user_id=actor_user_id, guarded=not identity_gone)


def _delete_user(
    db: Session, user: User, *, actor_user_id: str | None = None, guarded: bool = True
) -> None:
    """Delete the account and its workspace grants (the guards: `require_deletable`)."""
    if guarded:
        _require_deletable(db, user, actor_user_id)

    # grants first: SQLite does not enforce the FK, so the rows would linger and
    # a recycled user id would inherit them
    db.query(UserWorkspace).filter(UserWorkspace.user_id == user.id).delete()
    from app.services import api_access  # lazy: it reads this module's account helpers

    api_access.forget_pairings_of(db, user.id)
    api_access.forget_notices_of(db, user.id)
    forget_kept(
        db,
        sign_ins=db.scalars(select(OidcSession).where(OidcSession.user_id == user.id)).all(),
        credentials=api_access.credentials_of(db, [user.id]),
        why="account_deleted",
    )
    db.delete(user)
    db.commit()
