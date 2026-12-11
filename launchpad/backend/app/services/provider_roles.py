"""Console administrators by the identity provider's group.

The identity provider has a group for the console's administrators (`launchpad-admins` at
the bundled provider; `Settings.oidc_admin_group` for another). Somebody in it is an
administrator of the console: their account is created active with the `admin` role at
their first sign-in — no approval, no promotion by hand — and does not expire. Somebody
taken out of it is a member again. The provider is the source of truth for this one fact
and is asked at two moments:

* **every sign-in, every confirmation of a `/v1` access credential** (the person
  enters the password again and the provider answers with an ID token like a sign-in's,
  `routers/api_access.finish_confirmation`) **and every renewal of one** (each trade of a
  credential's refresh token is answered with an ID token that restates the person's
  groups of that moment, `api_access.renewed`) — the claim of the ID token that lists the
  person's groups (at the
  bundled provider `group_paths`, full paths: only the top-level group `/launchpad-admins`
  counts, never a group of that name nested under another), which the back end itself got
  from the provider's token endpoint with its client secret and validated (signature,
  issuer, audience, nonce). Nothing a browser sends is ever read for it;
  **taking the role away at a sign-in** is not decided by the token alone, see below;
* **every directory check** (`services/idp_directory.py`: after a logout notification and
  every `oidc_directory_check_seconds`) — the groups the provider's read-only function
  reports for the account, so that taking somebody out of the group does not wait for
  their next sign-in.

What a change does:

* **in the group** → `role = admin`, `role_source = idp_group`; a `pending` account becomes
  `active`; the account stops expiring. A `disabled` account stays disabled: disabling is
  the console's own decision about one account and the group does not undo it.
* **no longer in the group**, for an account whose role came from it → `role = member`,
  with whatever permissions the account stores (none stored = a business user); its
  validity starts now, for the default length; **every session of the account ends** and
  with them its `/v1` access credentials (`users.end_sessions`: a credential was confirmed
  by the administrator the account no longer is). Deliberately not subject to the
  last-administrator guard: this is the provider withdrawing an administrator, and the
  built-in administrator remains.
* an administrator somebody promoted **by hand** in Users is not touched by any of this:
  only an account whose role the group gave loses it with the group.

Because the provider decides, the console refuses to change such an account's role or
validity by hand (`users.CODE_ROLE_FROM_PROVIDER`): the change would be undone at the next
sign-in. The Users page says where the role comes from.

**A token that lists no administrators' group, for an administrator the group made.** The
bundled provider leaves the claim out altogether for somebody who is in no group, so "the
claim is missing" and "the person was taken out of the group" look the same in a token —
and so would a mapper somebody broke. Before such a sign-in demotes the account
(`apply_at_sign_in`), the directory is asked once:

* it says the person is **not** in the group → demoted, sessions ended (as above);
* it says the person **is** in the group → token and directory disagree: nothing is
  changed, the sign-in is refused as a configuration error (`auth.oidc_misconfigured`) and
  an error is logged. The built-in administrator remains the way in;
* it **cannot be asked** (no directory for this adapter, the call failed, it answers for
  another account) → demoted: towards less privilege when nothing confirms the role.

Nobody else is affected: an account whose role did not come from the group is never asked
about, so somebody in no group signs in like anybody else.

When the provider gives no say — no group is configured for the adapter, or the directory
does not report groups — nothing changes.

**A `/v1` access credential and the provider's silence.** A console session lasts eight
hours at most and its next sign-in asks the provider; a credential lives for days. Every
time the provider says an account is in the group — any of the moments above — the account
records when (`users.role_confirmed_at`), and a credential of an administrator the group
made stops working once that is longer ago than a console session may last (`unconfirmed`,
read by `api_access._ended`: the credential is deleted, the person pairs again and that
confirmation asks the provider). With the bundled provider the word comes with every
renewal and every directory check, so the limit is only met when neither can be had; with
a provider that offers neither it is eight hours after the person last signed in or
confirmed.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.models.ledger import User
from app.services import identity_provider, oidc
from app.services import users as users_service
from app.services.identity_provider import Standing

logger = logging.getLogger("launchpad.oidc")


def membership_from_claims(claims: dict[str, Any], settings: Settings | None = None) -> bool | None:
    """Whether a validated ID token says its subject is in the administrators' group.

    None when the provider has no such group for this console. A token without the
    claim says "in no group" (the bundled provider omits the claim for somebody in none).
    """
    current = settings or get_settings()
    group = identity_provider.current(current).admin_group(current)
    if group is None:
        return None
    listed = claims.get(group.claim)
    names = listed if isinstance(listed, list) else []
    return any(isinstance(name, str) and name == group.listed_as for name in names)


def membership_from_directory(standing: Standing, settings: Settings | None = None) -> bool | None:
    """The same question, answered by the provider's directory. None when it does not say."""
    current = settings or get_settings()
    group = identity_provider.current(current).admin_group(current)
    if group is None or standing.groups is None:
        return None
    return group.listed_as in standing.groups


def apply_at_sign_in(
    db: Session, user: User, member: bool | None, settings: Settings | None = None,
    *, client: Any = None,
) -> str | None:
    """`apply` for what a validated ID token says, at the sign-in it was issued for.

    A token that does not list the group would demote an administrator the group made. A
    missing claim is how the bundled provider says "in no group" and also what a broken
    mapper looks like, so the directory is asked first (the module's docstring has the
    three answers).

    Raises:
        AppError: `auth.oidc_misconfigured` — the token lists no administrators' group and
            the directory says the person is in it. Nothing was changed.
    """
    current = settings or get_settings()
    if member is False and user.role_source == users_service.ROLE_SOURCE_GROUP:
        # (an adapter without a directory, and a call that failed, answer None)
        standing = identity_provider.current(current).standing(user.email, current, client=client)
        confirmed = (
            membership_from_directory(standing, current)
            if standing is not None and standing.withdrawn(user) is None else None
        )
        if confirmed is True:
            logger.error(
                "account user_id=%s: the ID token lists no administrators' group, the "
                "directory says the account is in it; the sign-in is refused and the role "
                "is left as it is (check the group mapper of the console's client)", user.id,
            )
            raise AppError(
                oidc.CODE_MISCONFIGURED,
                "The identity provider's token and its directory disagree about this "
                "account's groups",
                status_code=401,
            )
        if confirmed is None:
            logger.warning(
                "account user_id=%s: the ID token lists no administrators' group and the "
                "directory could not confirm the role; demoting", user.id,
            )
    return apply(db, user, member, current)


def unconfirmed(user: User, now: datetime, settings: Settings | None = None) -> bool:
    """Whether an administrator the group made has gone longer than a console session may
    last without the provider saying so again — by a token that lists the group (a sign-in,
    a confirmation or a renewal of a `/v1` access credential) or by the directory.

    A console session ends by itself after that long and the next sign-in asks the
    provider; a `/v1` access credential lives for days without any sign-in, so it is held
    to the same limit (`api_access._ended`): it does not go on acting as an administrator
    on a word the provider last gave more than a session ago. False for every account
    whose role did not come from the group."""
    if user.role_source != users_service.ROLE_SOURCE_GROUP:
        return False
    current = settings or get_settings()
    confirmed = users_service.as_utc(user.role_confirmed_at)
    return confirmed is None or now - confirmed > timedelta(
        seconds=current.auth_session_ttl_seconds)


def apply(
    db: Session, user: User, member: bool | None, settings: Settings | None = None
) -> str | None:
    """Bring the account's role to what the provider's group says.

    Returns "promoted" or "demoted" when the account changed, else None.
    """
    if member is None:
        return None
    current = settings or get_settings()
    with users_service._ACCOUNT_MUTATION_LOCK:  # noqa: SLF001 — one lock for account writes
        db.expire_all()
        row = db.get(User, user.id)
        if row is None:
            return None
        by_group = row.role_source == users_service.ROLE_SOURCE_GROUP
        if member:
            # the provider's word, just now: what `unconfirmed` measures from
            row.role_confirmed_at = datetime.now(UTC)
            settled = (
                row.role == "admin" and by_group and row.expires_at is None
                and row.status != users_service.STATUS_PENDING
            )
            if settled:
                db.commit()
                return None
            row.role = "admin"
            row.role_source = users_service.ROLE_SOURCE_GROUP
            row.expires_at = None
            if row.status == users_service.STATUS_PENDING:
                row.status = users_service.STATUS_ACTIVE
            db.commit()
            logger.warning(
                "account user_id=%s is an administrator: in the identity provider's "
                "administrators' group", row.id,
            )
            return "promoted"
        if not by_group:
            return None
        row.role = "member"
        row.role_source = None
        row.expires_at = datetime.now(UTC) + timedelta(days=current.auth_account_valid_days)
        # whatever the account was doing as an administrator stops here: its console
        # sessions and, with them, every `/v1` access credential it confirmed
        users_service.end_sessions(db, row, why="role_changed")
        db.commit()
        logger.warning(
            "account user_id=%s is a member again: no longer in the identity provider's "
            "administrators' group; its sessions were ended", row.id,
        )
        return "demoted"
