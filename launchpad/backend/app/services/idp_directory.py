"""Whether the identity provider still lets a person sign in — and what follows when it
does not.

Disabling someone at the identity provider must also stop their console account and its
`/v1` access credentials; otherwise a credential keeps working for as long as its own
validity lasts. The provider has no public endpoint that says "this user is disabled", and
its logout notification does not say why a session ended. So the console asks the
provider's directory itself, through the provider's adapter
(`identity_provider.IdentityProvider.standing`; for the bundled provider that is the
identity stack's read-only function). A provider without a directory is never asked, and
none of the below happens for it.

When it asks:

* **on a back-channel logout** for an account (`routers.auth.oidc_backchannel_logout`):
  an operator's `disable-user` disables the person and then ends their provider sessions,
  which is what sends that notification — so the usual delay is seconds. The question is
  asked on a thread of its own (`reconcile_in_background`): the provider is still inside
  its own request while it notifies, and the route must answer it at once;
* **periodically**, for every active account (`DirectoryWatch`, every
  `oidc_directory_check_seconds`, default 15 minutes): the person had no provider session
  to end, or the notification was lost. This interval is the upper bound of the delay.

The same answer says which groups the person is in, and so whether they are (still) an
administrator of the console by the provider's group (`services/provider_roles.py`).

What follows: `users.disable_for_provider` — the account is disabled and its sessions end,
its `/v1` access credentials with them, in one transaction. An account the provider enables
again is NOT re-enabled here; an administrator does that in the Users console.

When the directory cannot be asked (no function configured, the call fails, the answer is
malformed) nothing changes: the account is left as it is and the journal says so. Failing
closed here would let an outage of the provider's administration function sign every user
out of the console.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.models.ledger import User
from app.services import identity_provider, provider_roles
from app.services import users as users_service
from app.services.identity_provider import Standing

logger = logging.getLogger("launchpad.oidc")


def configured(settings: Settings | None = None) -> bool:
    """Whether there is a directory to ask: unified sign-in is on and the provider's
    adapter has one (`identity_provider.IdentityProvider.has_directory`)."""
    current = settings or get_settings()
    return bool(current.oidc_issuer) and identity_provider.current(current).has_directory(current)


def lookup(email: str, settings: Settings | None = None, *, client: Any = None) -> Standing | None:
    """The person's standing at the provider, or None when it could not be learned."""
    current = settings or get_settings()
    if not current.oidc_issuer:
        return None
    # (an adapter without a directory answers None itself)
    return identity_provider.current(current).standing(email, current, client=client)


def reconcile(
    db: Session, user: User, settings: Settings | None = None, *, client: Any = None
) -> bool:
    """Disable `user` when the provider no longer lets them sign in. True when it did."""
    if user.status == users_service.STATUS_DISABLED:
        return False
    standing = lookup(user.email, settings, client=client)
    reason = standing.withdrawn(user) if standing is not None else None
    if reason is None:
        if standing is not None:
            # still theirs to sign in with: is it (still) an administrator by the
            # provider's group? (`services/provider_roles.py`)
            provider_roles.apply(
                db, user, provider_roles.membership_from_directory(standing, settings), settings
            )
        return False
    return users_service.disable_for_provider(db, user, reason)


_BACKGROUND: set[threading.Thread] = set()
_BACKGROUND_LOCK = threading.Lock()


def reconcile_in_background(user_id: str, settings: Settings | None = None) -> bool:
    """`reconcile` for one account on a thread of its own; True when one was started."""
    current = settings or get_settings()
    if not configured(current):
        return False

    def run() -> None:
        db = SessionLocal()
        try:
            user = db.get(User, user_id)
            if user is not None:
                reconcile(db, user, current)
        except Exception:  # noqa: BLE001 — nothing waits for this thread
            logger.exception("directory: check after a logout notification failed")
        finally:
            db.close()
            with _BACKGROUND_LOCK:
                _BACKGROUND.discard(threading.current_thread())

    thread = threading.Thread(target=run, name="idp-directory-check", daemon=True)
    with _BACKGROUND_LOCK:
        _BACKGROUND.add(thread)
    thread.start()
    return True


def drain(timeout: float = 30.0) -> None:
    """Wait for the checks started by `reconcile_in_background` (tests, shutdown)."""
    with _BACKGROUND_LOCK:
        pending = list(_BACKGROUND)
    for thread in pending:
        thread.join(timeout)


def reconcile_all(settings: Settings | None = None, *, client: Any = None) -> int:
    """One pass over every account that is not disabled; returns how many were disabled."""
    current = settings or get_settings()
    if not configured(current):
        return 0
    db = SessionLocal()
    try:
        users = list(
            db.scalars(select(User).where(User.status != users_service.STATUS_DISABLED))
        )
        return sum(1 for user in users if reconcile(db, user, current, client=client))
    finally:
        db.close()


class DirectoryWatch:
    """The periodic pass, on a daemon thread of the hub process."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, settings: Settings) -> bool:
        if not configured(settings) or self._thread is not None:
            return False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(float(settings.oidc_directory_check_seconds),),
            name="idp-directory-watch",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def _run(self, interval: float) -> None:
        # the first pass waits one interval: a restart is not a reason to ask about everyone
        while not self._stop.wait(interval):
            try:
                disabled = reconcile_all()
                if disabled:
                    logger.warning(
                        "directory: %d account(s) disabled by the periodic pass", disabled
                    )
            except Exception:  # noqa: BLE001 — the watch must outlive one bad pass
                logger.exception("directory: periodic pass failed")


watch = DirectoryWatch()
