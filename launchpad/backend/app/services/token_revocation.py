"""Refresh tokens the console stops keeping are revoked at the identity provider.

A sign-in leaves its
refresh token server-side, encrypted (`services/coa_delegation.py`): the data pages and an
Agent's call to COA trade it for the user's short-lived access tokens. When the console
forgets that sign-in — the person signs out, an administrator disables or deletes the
account, the provider says the session ended, the session's or the account's time runs
out — forgetting is not enough: the token itself would stay good at the provider until it
expires there, for whoever holds a copy of the ledger. So the console also tells the
provider, with the standard revocation request (RFC 7009) of its own confidential client.

Through the provider's adapter (`services/identity_provider.py`): a
provider whose metadata names no revocation endpoint lacks the capability
`token_revocation`; nothing is sent, the consequence is said in the log once
(`identity_provider.announce`), and nothing else changes — the console forgets the token
all the same.

Never in the way of what ended the session, and never lost: the tokens to revoke are
written to the ledger (``pending_revocations``, still encrypted) in the SAME transaction
that forgets the sign-in — a transaction that is rolled back revokes nothing, and a process
that stops right after the commit leaves the rows for the next start. After the commit a
worker thread of this module sends them, with the refresh grant's short timeout, and
deletes each row the provider answered. A provider that cannot be asked is asked again by
the pass every five minutes (``Sweep``) — for the next ``RETRY_AFTER_FAILURE_S`` nothing
is sent to it at all: the requests queued behind the one that failed would each wait out
the same timeout, also while the process is being stopped — until it answers or the token
is older than any refresh token can be there (``GIVE_UP_AFTER_S``); giving up is a WARNING
with the count. ``pending()`` is the record of what is still owed. Nothing of a token
reaches a log line.

WHEN a token is sent is ``users.forget_kept``'s rule: a provider session's tokens go when
the console's last record of that session goes — until then they are HELD in the queue
(``queue(hold=True)``, ``release``), because revoking one ends the console's part of the
provider session and with it the `/v1` access credential that is still using it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models.ledger import ApiCredential, ApiPairing, OidcSession, PendingRevocation
from app.services import identity_provider, oidc

logger = logging.getLogger("launchpad.oidc")

# one pass never asks for more than this many (an account has a handful of sign-ins)
MAX_PER_PASS = 50
# A refresh token of the console's client that nobody uses is dead at the provider eight
# hours after it was issued; one that somebody keeps trading can be renewed for as long
# as the person's session there lasts — at the bundled provider thirty days (the
# initializer's LAUNCHPAD_SESSION_MAX_S). A row is given up only after that: until then
# a token might still be renewable, so the provider is still asked.
GIVE_UP_AFTER_S = 31 * 86400
_SEND_LOCK = threading.Lock()
_HOOKED = "launchpad_revocations_hooked"
# after the provider could not be asked, nothing is sent to it for this long
RETRY_AFTER_FAILURE_S = 30
_UNREACHABLE_UNTIL = [0.0]
_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="oidc-revoke")
_PENDING: set[Future] = set()
_PENDING_LOCK = threading.Lock()


def queue(db: Session, sealed: str | None, *, session_id: str | None = None,
          hold: bool = False, settings: Settings | None = None) -> None:
    """Have the kept (encrypted) refresh token `sealed` revoked at the provider once
    `db`'s transaction commits. It is queued on `db` now — the caller's commit makes the
    queue durable together with whatever forgot the token; a rollback drops both.
    `hold`: the console keeps another record of the provider session `session_id`, so the
    token waits in the queue until `release` (`users.forget_kept` decides)."""
    current = settings or get_settings()
    if not sealed or not oidc.enabled(current):
        return
    db.add(PendingRevocation(refresh_token=sealed, idp_session_id=session_id,
                             held=bool(hold and session_id)))
    if not hold:
        _send_after_commit(db, current)


def release(db: Session, session_ids: Iterable[str], settings: Settings | None = None) -> None:
    """The console keeps no record of these provider sessions any more: the tokens held
    for them are sent with the rest (staged on `db`)."""
    ids = [session_id for session_id in session_ids if session_id]
    if not ids:
        return
    freed = db.execute(
        update(PendingRevocation)
        .where(PendingRevocation.held.is_(True), PendingRevocation.idp_session_id.in_(ids))
        .values(held=False)
    ).rowcount
    if freed:
        _send_after_commit(db, settings or get_settings())


def after_commit(db: Session, sealed: Iterable[str | None],
                 settings: Settings | None = None) -> None:
    """`queue` for several tokens that share no provider session with anything kept."""
    for token in sealed:
        queue(db, token, settings=settings)


def _send_after_commit(db: Session, settings: Settings) -> None:
    """Send the queue once `db` commits (one hook per transaction, however many tokens)."""
    if db.info.get(_HOOKED):
        return
    db.info[_HOOKED] = True

    def committed(_session: Session) -> None:
        if db.info.pop(_HOOKED, None):
            kick(settings)

    def rolled_back(_session: Session) -> None:
        db.info.pop(_HOOKED, None)

    event.listen(db, "after_commit", committed, once=True)
    event.listen(db, "after_rollback", rolled_back, once=True)


def kick(settings: Settings | None = None) -> None:
    """Send what is queued, on a worker thread; returns at once."""
    future = _WORKERS.submit(send_pending, settings or get_settings())
    with _PENDING_LOCK:
        _PENDING.add(future)
    future.add_done_callback(_done)


def _done(future: Future) -> None:
    with _PENDING_LOCK:
        _PENDING.discard(future)


def pending(*, held: bool = False) -> int:
    """How many forgotten refresh tokens the provider has not been told about yet —
    `held`: how many wait for the last record of their provider session instead."""
    from app.core.db import SessionLocal

    db = SessionLocal()
    try:
        return db.scalar(select(func.count()).select_from(PendingRevocation)
                         .where(PendingRevocation.held.is_(held))) or 0
    finally:
        db.close()


def send_pending(settings: Settings | None = None) -> int:
    """One pass over the queue: how many tokens the provider confirmed revoked.

    A row goes when the provider answered for it (revoked, or refused: it knows of no
    such token), when it cannot be read any more (sealed under another session secret),
    when the provider has no revocation endpoint (nothing can be sent, the log said so
    once) or when it is older than `GIVE_UP_AFTER_S`. A provider that cannot be asked
    ends the pass; the rows stay, with the attempt counted."""
    # imported here: services.coa_delegation is imported by modules this one serves
    from app.core.db import SessionLocal
    from app.services import coa_delegation

    current = settings or get_settings()
    with _SEND_LOCK:
        db = SessionLocal()
        try:
            now = datetime.now(UTC)
            # a token that waited for its provider session longer than any refresh token
            # lives there has nothing left to revoke — and nobody was waiting for it
            db.execute(delete(PendingRevocation).where(
                PendingRevocation.held.is_(True),
                PendingRevocation.created_at <= now - timedelta(seconds=GIVE_UP_AFTER_S)))
            db.commit()
            rows = db.scalars(select(PendingRevocation)
                              .where(PendingRevocation.held.is_(False))
                              .order_by(PendingRevocation.created_at)
                              .limit(MAX_PER_PASS)).all()
            if not rows:
                return 0
            given_up = [row for row in rows
                        if (now - _utc(row.created_at)).total_seconds() > GIVE_UP_AFTER_S]
            for row in given_up:
                db.delete(row)
            if given_up:
                db.commit()
                logger.warning(
                    "oidc: gave up revoking %d kept refresh token(s) after %d attempt(s): "
                    "the provider could not be asked for longer than such a token lives",
                    len(given_up), max(row.attempts for row in given_up))
            rows = [row for row in rows if row not in given_up]
            if not rows:
                return 0
            if _UNREACHABLE_UNTIL[0] > time.monotonic():
                logger.info("oidc: %d kept refresh token(s) not revoked yet: the provider "
                            "could not be asked a moment ago", len(rows))
                return 0
            try:
                metadata = oidc.provider(current)
                capable = identity_provider.current(current).capabilities(current, metadata)
            except Exception as exc:  # noqa: BLE001 — nothing waits for this pass
                return _unreachable(db, rows, type(exc).__name__)
            if not capable.token_revocation:
                for row in rows:
                    db.delete(row)
                db.commit()
                return 0
            revoked = 0
            for index, row in enumerate(rows):
                token = coa_delegation.unseal(row.refresh_token, current)
                if token is None:  # sealed under another session secret: nothing to send
                    db.delete(row)
                    db.commit()
                    continue
                # Revoking one token ends the WHOLE provider session it belongs to. This
                # row was free to go when it was queued; the provider could not be asked
                # then, and the person may have signed in again since — in the same
                # browser that is the same provider session. So it is aimed again now:
                if _kept_again(db, row.idp_session_id):
                    # the console keeps a record of that session once more: wait for the
                    # last one of them to go, like any other token of the session
                    row.held = True
                    db.commit()
                    logger.info("oidc: a queued revocation waits again: the console keeps "
                                "a new record of its provider session")
                    continue
                if not row.idp_session_id and row.attempts:
                    # no session to aim at, and no longer the moment it was forgotten:
                    # what a late revocation would end cannot be known, so it is not
                    # sent — unused, the token is dead eight hours after it was issued
                    db.delete(row)
                    db.commit()
                    logger.warning("oidc: a kept refresh token without a provider session "
                                   "was not revoked late; it expires on its own")
                    continue
                try:
                    outcome = oidc.revoke_refresh_token(current, token)
                except Exception as exc:  # noqa: BLE001
                    return revoked + _unreachable(db, rows[index:], type(exc).__name__)
                if outcome is None:
                    # the provider cannot be asked: no point in asking again for the rest
                    return revoked + _unreachable(db, rows[index:], "no answer")
                revoked += bool(outcome)
                db.delete(row)
                db.commit()
            logger.info("oidc: %d of %d kept refresh token(s) revoked at the provider",
                        revoked, len(rows))
            return revoked
        finally:
            db.close()


def _kept_again(db: Session, session_id: str | None) -> bool:
    """Whether the console keeps a record of that provider session right now: a console
    sign-in, an access credential, or a confirmed pairing waiting to be collected."""
    if not session_id:
        return False
    for model in (OidcSession, ApiCredential, ApiPairing):
        if db.scalars(select(model.idp_session_id)
                      .where(model.idp_session_id == session_id).limit(1)).first():
            return True
    return False


def _unreachable(db: Session, rows: list[PendingRevocation], why: str) -> int:
    _UNREACHABLE_UNTIL[0] = time.monotonic() + RETRY_AFTER_FAILURE_S
    now = datetime.now(UTC)
    for row in rows:
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
    db.commit()
    logger.warning("oidc: %d kept refresh token(s) not revoked at the provider yet (%s); "
                   "the next pass tries again", len(rows), why)
    return 0


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def reset() -> None:
    """Forget that the provider could not be asked (tests)."""
    _UNREACHABLE_UNTIL[0] = 0.0


def drain(timeout: float = 30.0) -> None:
    """Wait for the revocations under way (tests, shutdown)."""
    with _PENDING_LOCK:
        pending = list(_PENDING)
    for future in pending:
        try:
            future.result(timeout)
        except Exception:  # noqa: BLE001, S110 — `_revoke` logs its own failures
            pass


class Sweep:
    """The periodic pass over what the console keeps of sign-ins, on a daemon thread of the
    hub process (`once`): forget — and revoke — the console sign-ins whose time has run
    out (`services.users.purge_oidc_sessions`; without it a lapsed sign-in would wait for
    the next person to sign in) and the `/v1` access credentials that ended
    (`services.api_access.purge`), trade the refresh tokens of the credentials that go on
    (`api_access.keep_alive`), and send the revocations still owed (`send_pending`)."""

    INTERVAL_S = 300.0

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, settings: Settings) -> bool:
        if not oidc.enabled(settings) or self._thread is not None:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="oidc-session-sweep",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(self.INTERVAL_S):
            try:
                once()
            except Exception:  # noqa: BLE001 — the sweep must outlive one bad pass
                logger.exception("oidc: the pass over lapsed sign-ins failed")


def once() -> int:
    """One pass: how many lapsed console sign-ins and ended credentials were forgotten."""
    from app.core.db import SessionLocal
    from app.services import api_access, users

    db = SessionLocal()
    try:
        forgotten = users.purge_oidc_sessions(db)
        forgotten += api_access.purge(db)
        db.commit()
    finally:
        db.close()
    try:
        api_access.keep_alive()
    except Exception:  # noqa: BLE001 — the revocations below must not wait for it
        logger.exception("oidc: keeping access credentials alive failed")
    send_pending()
    return forgotten


sweep = Sweep()
