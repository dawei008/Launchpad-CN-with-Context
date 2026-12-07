"""The data pages' requests, authorized by the console's own session.

Design: ``docs/cn/interfaces/deploy.md`` §11.0. The data pages are COA's pages inside the
console. Their requests go to the console's address carrying nothing but the console's
session cookie; nginx forwards them to COA's entry. Before it forwards one, it asks this
module (``GET /api/coa/authorize``, an ``auth_request`` subrequest) two things: may this
request go, and with which token. The browser never sees a token COA accepts.

**May it go.** The session is valid — which already means the account is approved, not
disabled and not expired, read from the ledger on this very request, so a sign-out, a
disable or an expiry stops the data pages at once. The account is a person at the identity
provider: the built-in administrator has no identity there and gets 403
``data_pages.no_identity`` (it could only ever borrow somebody else's). And the request was
made by the console's own pages (``require_same_origin``).

**With which token.** A short-lived access token of exactly that person, traded for the
refresh token their sign-in left server-side — the same code an Agent's turn uses
(``services/coa_delegation.user_token``), asked for with the optional client scope that adds
the audience COA's entry accepts (how to ask for it is the provider's adapter's,
``services/identity_provider.py``). It differs
from the token of a turn on purpose: that one travels into an Agent's runtime, is asked for
WITHOUT this scope and is accepted by COA's dedicated, read-only service alone; this one can
do everything the person can do in COA and never leaves this host (back end → nginx →
COA's entry). It is cached in memory only, per (account,
session epoch), and renewed two minutes before it runs out; it is never written to the
ledger, a log line or an answer body.

**The cached token lives no longer than the sign-in it was traded from.** COA's entry
confirms every token at the provider, and the provider ends a session's tokens when the
console forgets that sign-in (it revokes the refresh token: sign-out, ended sessions, a
disabled or deleted account, a lapsed sign-in, an account that ran out — the last two
without a new session epoch). So the cache entry names its sign-in and is asked on every
use whether the console still keeps it (`coa_delegation.sign_in_kept`, one read of the
ledger); nobody has to tell the cache.

**A token the entry refuses all the same is traded once more.** What ends a token at the
provider without the console knowing (a session ended there by hand, a notice that never
arrived) leaves a cached token the entry answers 401 to. The page then sends the request
once more, marked (`X-Launchpad-Data: retry`), and for that one the cached token is not
used: a new one is traded — unless the cached one was itself traded for a retry less than
`RETRADE_AFTER_REFUSAL_S` ago, which is the token a retry just before this one traded (a
page's requests come several at a time), and the bound on what a person can make the
console ask the provider. Of one account at most `MAX_RETRIES_WAITING` such requests wait
for the provider at a time: the queue is everybody's. A second 401 is the page's to say
("sign in again"); nothing here answers it with another identity or a longer-lived token —
the same checks, the same trade.

**The session is read again where the request may have waited.** The session check is made
when the request arrives; the request then waits for a worker thread, for the account's
lock, for the provider. A token — cached or traded — is handed out only if, read from the
ledger at that moment, the account is active, has not run out and its sessions have not
been ended since the request's cookie was issued (`_current`): a request of a session that
ended while it waited is answered 401 and asks the provider nothing, also when the person
has signed in again meanwhile.

**Only nginx may ask.** The route answers 404 unless the request carries the header nginx
adds to its subrequest — and removes from anything a client sends through the public
``/api/`` location (``infra/ec2/nginx-site.sh``).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fastapi import Request

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.services import coa_delegation, identity_provider, oidc

logger = logging.getLogger("launchpad.data_pages")

# nginx → back end: "this is my auth subrequest" (cleared on every client request)
SUBREQUEST_HEADER = "X-Launchpad-Subrequest"
SUBREQUEST_VALUE = "data-pages"
# nginx → back end: the method of the request being authorized (a subrequest is a GET)
ORIGINAL_METHOD_HEADER = "X-Original-Method"
# the console's pages → nginx → back end, on every request that changes something
ANTI_FORGERY_HEADER = "X-Launchpad-Data"
ANTI_FORGERY_VALUE = "1"
# the same header on the page's one retry of a request COA's entry answered 401: the
# token the console put on it was refused, so it is not served from the cache again
RETRY_VALUE = "retry"
_PAGE_VALUES = frozenset({ANTI_FORGERY_VALUE, RETRY_VALUE})
# back end → nginx only: the credential nginx puts on the forwarded request, and why not
AUTHORIZATION_HEADER = "X-Coa-Authorization"
REFUSAL_HEADER = "X-Coa-Refusal"
# back end → nginx only: the account the session belongs to. nginx counts what is in flight
# by it — a person is one however many sessions or spellings of a cookie they hold.
USER_HEADER = "X-Coa-User"

# which token of the signed-in user this module asks the provider's adapter for
PURPOSE = identity_provider.PURPOSE_CONSOLE

CODE_NO_IDENTITY = "data_pages.no_identity"
CODE_CROSS_SITE = "data_pages.cross_site"
CODE_UNAVAILABLE = "data_pages.unavailable"
CODE_NOT_SUPPORTED = "data_pages.not_supported"

_SAFE_METHODS = frozenset({"GET", "HEAD"})
# a token is used until this long before it expires, then traded again
RENEW_BEFORE_S = 120
# a token COA's entry refused is traded again only when it is at least this old: a younger
# one was traded by the retry just before (the page's requests come several at a time), and
# no person makes the console ask the provider more often than this
RETRADE_AFTER_REFUSAL_S = 10
# how many marked requests (retries) of ONE account may be waiting for the provider at a
# time — a page's own (a browser opens six connections); one more is 503 at once. Without
# it one signed-in account could fill `MAX_WAITING`, which is everybody's, at will: an
# unmarked request of an account with a cached token never waits, a marked one always may.
MAX_RETRIES_WAITING = 6
_MAX_CACHED = 2000


@dataclass
class _Cached:
    token: str = field(repr=False)
    good_until: float
    sign_in: str  # the sign-in it was traded from (`coa_delegation.UserToken.sign_in`)
    traded_at: float  # when the provider's answer was there
    for_retry: bool  # traded for the retry of a request COA's entry refused


_CACHE: dict[tuple[str, int], _Cached] = {}
_USER_LOCKS: dict[str, threading.Lock] = {}
_GUARD = threading.Lock()
# After a trade found the provider unreachable nobody asks it again for this long.
RETRY_AFTER_FAILURE_S = 5
# until when (monotonic) the provider counts as unreachable; one cell, for every account
_UNREACHABLE_UNTIL = [0.0]
# account -> how many of its marked requests are waiting for the provider (`_GUARD`)
_RETRIES_WAITING: dict[str, int] = {}
# How many requests may be waiting for the provider at one time — the ones asking it (one
# per account) and the ones queued behind them. Well below the back end's worker threads
# (40): a provider that hangs ties up these and no more. A browser opens six connections,
# so this is several people's pages starting at the same instant.
MAX_WAITING = 16
_WAITING = [0]


def reset_cache() -> None:
    """Forget every cached token and what is remembered about the provider (tests)."""
    with _GUARD:
        _CACHE.clear()
        _USER_LOCKS.clear()
        _RETRIES_WAITING.clear()
        _UNREACHABLE_UNTIL[0] = 0.0


def waiting() -> int:
    """How many requests are waiting for the provider right now."""
    return _WAITING[0]


def enabled(settings: Settings | None = None) -> bool:
    current = settings or get_settings()
    return bool(current.coa_console_scope) and oidc.enabled(current)


def _refused(code: str, message: str, status: int) -> AppError:
    # the code travels to nginx in a header too: an auth subrequest's body is discarded
    return AppError(code, message, status_code=status, headers={REFUSAL_HEADER: code})


def _with_refusal(exc: AppError) -> AppError:
    return AppError(exc.code, exc.message, status_code=exc.status_code,
                    headers={**(exc.headers or {}), REFUSAL_HEADER: exc.code})


def require_same_origin(request: Request, settings: Settings) -> None:
    """The request was made by a page of this console — not by another site, not by another
    port of the same host, not by a link somebody was sent.

    The session cookie is ``SameSite=Lax``, which neither stops a page on the same site
    (another port of the same address is the same site) nor a top-level navigation. So:
    ``Sec-Fetch-Site``, which every current browser sends and no page can set, must say
    ``same-origin`` when present; ``Origin``, when present, must be the console's own; and
    a request that changes something must carry a header a cross-origin page cannot add
    (the console grants no cross-origin request anything) and a form cannot add at all.
    """
    site = request.headers.get("Sec-Fetch-Site")
    origin = request.headers.get("Origin")
    method = (request.headers.get(ORIGINAL_METHOD_HEADER) or "").upper()
    console = urlsplit(settings.public_base_url)
    ours = f"{console.scheme}://{console.netloc}"
    if (
        (site is not None and site != "same-origin")
        or (origin is not None and origin != ours)
        or (method not in _SAFE_METHODS
            and request.headers.get(ANTI_FORGERY_HEADER) not in _PAGE_VALUES)
    ):
        raise _refused(CODE_CROSS_SITE, "This request did not come from the console", 403)


def _lock_for(user_id: str) -> threading.Lock:
    with _GUARD:
        return _USER_LOCKS.setdefault(user_id, threading.Lock())


def _unavailable(message: str) -> AppError:
    return _refused(CODE_UNAVAILABLE, message, 503)


def _provider_unreachable(now: float) -> bool:
    return _UNREACHABLE_UNTIL[0] > now


def _current(user_id: str, epoch: int, sign_in: str | None = None) -> bool:
    """Read from the ledger NOW: the account is active, has not run out and its sessions
    have not been ended since the request's cookie was issued (`epoch`) — the session
    check of `routers.auth._resolve_session`, made again where the request may have waited
    — and, with `sign_in`, that sign-in is still kept (`coa_delegation.sign_in_kept`)."""
    from app.core.db import SessionLocal
    from app.models.ledger import User
    from app.services import users as users_service  # lazy: the session's rules live there

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if (user is None or user.status != users_service.STATUS_ACTIVE
                or users_service.is_expired(user) or (user.session_epoch or 0) != epoch):
            return False
        return sign_in is None or coa_delegation.sign_in_kept(user_id, sign_in, db=db)
    finally:
        db.close()


def _ended() -> AppError:
    return _refused("auth.required", "Authentication required", 401)


def _usable(key: tuple[str, int], now: float, *, refused: bool = False) -> str | None:
    """The cached token of `key` when it may be put on a request: it has time left, the
    session the request came with still holds and the sign-in the token was traded from is
    still kept (the module's docstring). For the retry of a request the entry refused,
    only a token that was itself traded for a retry a moment ago — any other is the one
    that was refused."""
    cached = _CACHE.get(key)
    if cached is None or cached.good_until <= now:
        return None
    if refused and not (cached.for_retry
                        and now - cached.traded_at < RETRADE_AFTER_REFUSAL_S):
        return None
    if not _current(key[0], key[1], cached.sign_in):
        return None
    return cached.token


def token_for(user_id: str, epoch: int, settings: Settings, *, refused: bool = False) -> str:
    """The account's access token for COA's entry: the cached one while it has more than
    ``RENEW_BEFORE_S`` left and the sign-in it came from is kept, else a fresh trade.
    ``refused``: COA's entry answered 401 to the token this account's last request carried
    — the cached one is passed over unless it was traded for such a retry a moment ago.
    Concurrent requests of one account trade once. Never a token of anybody else, never a
    fallback identity, and none for a session that ended while the request waited (401
    ``auth.required``):

    * the provider turned the person away → 401 ``auth.sign_in_again``, their console
      sessions ended (``coa_delegation.user_token``);
    * the sign-in is older than the console's access to the data service (its refresh token
      was never granted the scope; the provider then answers without it, silently —
      measured on Keycloak 26) → 401 ``auth.sign_in_again``, nothing ended: signing in
      once more is all it takes;
    * the provider does not offer the scope at all, or the scope adds an unexpected
      audience → 503 ``coa.delegation_misconfigured``: an administrator's to fix;
    * the provider's adapter has no such token at all (any provider but the bundled one,
      today) → 503 ``data_pages.not_supported``;
    * the provider cannot be asked → 503 ``data_pages.unavailable``.

    **A provider that hangs must not take the console down with it** (every
    data request is a worker thread of this back end, and the pages retry). So: the trade
    waits for the provider ``oidc._REFRESH_TIMEOUT_S`` at most; once it could not be asked,
    nobody asks again for ``RETRY_AFTER_FAILURE_S`` — every request, of every account,
    is answered 503 at once, and the ones that were queued behind the failed trade share
    that failure instead of each waiting their turn; and at most ``MAX_WAITING`` requests
    may be waiting for the provider at one time (an account asks one at a time, so that
    bounds the calls to the provider too) — one more is 503 at once, so the other worker
    threads stay free for the rest of the console (the built-in administrator's pages,
    which exist for exactly that hour).
    """
    key = (user_id, epoch)
    cached = _usable(key, time.monotonic(), refused=refused)
    if cached is not None:
        return cached
    with _GUARD:
        retries = _RETRIES_WAITING.get(user_id, 0)
        admitted = _WAITING[0] < MAX_WAITING and not (refused and retries >= MAX_RETRIES_WAITING)
        _WAITING[0] += admitted
        if admitted and refused:
            _RETRIES_WAITING[user_id] = retries + 1
    if not admitted:
        raise _unavailable("Too many requests are waiting for the identity provider; the "
                           "data pages are unavailable, try again shortly")
    try:
        return _trade(key, settings, refused=refused)
    finally:
        with _GUARD:
            _WAITING[0] -= 1
            if refused:
                left = _RETRIES_WAITING.get(user_id, 1) - 1
                if left > 0:
                    _RETRIES_WAITING[user_id] = left
                else:
                    _RETRIES_WAITING.pop(user_id, None)


def _trade(key: tuple[str, int], settings: Settings, *, refused: bool = False) -> str:
    user_id = key[0]
    with _lock_for(user_id):
        now = time.monotonic()
        cached = _usable(key, now, refused=refused)
        if cached is not None:
            return cached
        if not _current(user_id, key[1]):
            # the session ended while this request waited (for a worker thread, for this
            # lock): no trade — it would be made with a sign-in the person made since
            raise _ended()
        if _provider_unreachable(now):
            # found unreachable a moment ago — by the request this one queued behind, or
            # by anybody's
            raise _unavailable("The identity provider could not be reached a moment ago; "
                               "the data pages are unavailable, try again shortly")
        if not coa_delegation.supported(PURPOSE, settings):
            raise _refused(
                CODE_NOT_SUPPORTED,
                "The data pages are not available with this identity provider: it cannot "
                "issue the console a token for the data service",
                503,
            )
        try:
            granted = coa_delegation.user_token(user_id, settings, purpose=PURPOSE)
        except coa_delegation.UnexpectedAudience as exc:
            adapter = identity_provider.current(settings)
            if not adapter.stale_sign_in(PURPOSE, exc.granted_scopes, settings):
                # nothing a new sign-in would change: an administrator's to fix
                raise _with_refusal(exc) from None
            raise _refused(
                coa_delegation.CODE_SIGN_IN_AGAIN,
                "Sign in again to use the data pages: this sign-in is older than the "
                "console's access to the data service",
                401,
            ) from None
        except AppError as exc:
            raise _with_refusal(exc) from None
        if granted is None:
            _UNREACHABLE_UNTIL[0] = time.monotonic() + RETRY_AFTER_FAILURE_S
            raise _unavailable("The identity provider cannot be reached; the data pages "
                               "are unavailable")
        if not _current(user_id, key[1]):
            # … or while the provider was asked: the token is not this session's to have
            raise _ended()
        with _GUARD:
            # one live entry per account: an earlier session epoch's token is of no use
            for stale in [k for k in _CACHE if k[0] == user_id]:
                del _CACHE[stale]
            if len(_CACHE) < _MAX_CACHED:  # (an entry with no time left is never served)
                # good until: counted from before the provider was asked (the cautious
                # end); traded at: from its answer (a slow trade is still a new token)
                _CACHE[key] = _Cached(granted.token, now + granted.expires_in - RENEW_BEFORE_S,
                                      granted.sign_in, time.monotonic(), refused)
        logger.info("data pages: access token traded for user_id=%s", user_id)
        return granted.token


@dataclass(frozen=True)
class Authorized:
    """What nginx forwards a request with, and whose it counts it as."""

    token: str = field(repr=False)
    user_id: str


def authorize(request: Request, settings: Settings | None = None) -> Authorized:
    """The token for the request nginx is about to forward and the account it belongs to,
    or the refusal."""
    from app.routers import auth  # the session lives there; imported late (cycle)

    current = settings or get_settings()
    if not enabled(current) or request.headers.get(SUBREQUEST_HEADER) != SUBREQUEST_VALUE:
        # not nginx's subrequest: for a browser this route does not exist
        raise AppError("not_found", "Not found", status_code=404)
    # the session middleware has already answered 401 `auth.required` without one
    identity = auth.require_identity(request, current)
    if identity.user_id is None:
        raise _refused(
            CODE_NO_IDENTITY,
            "The built-in administrator has no account at the identity provider and "
            "cannot use the data pages; sign in with your own account",
            403,
        )
    require_same_origin(request, current)
    refused = request.headers.get(ANTI_FORGERY_HEADER) == RETRY_VALUE
    return Authorized(
        token_for(identity.user_id, identity.session_epoch, current, refused=refused),
        identity.user_id)
