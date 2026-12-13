"""A data domain's grant by login name, for somebody who may not read the console's accounts.

The data service knows a person by the address on their token: their mailbox, or for an
account without one the address the identity provider made up from the login name
(``<login>@platform.invalid``). People know login names. A console administrator's
Permissions page reads the account list and sends the address itself; anybody else — a data
domain's owner who is not one of the console's administrators — cannot, and a login name
the page turned into the made-up address named nobody when the account has a mailbox.

So the page sends such a grant here: the login name, the role and the restrictions. This
module looks the login name up in the ledger (an ACTIVE account: not waiting for approval,
not disabled, not run out) and sends the data service the same ``CreateGrant`` the page
would have sent, with the account's address as the principal and **the caller's own
token** (``data_pages.token_for``: the same token, cache and checks as the data pages'
own requests). The data service decides, as it does for the page: whether this person
may grant on that data domain, the role, the restrictions. Nothing here reads or keeps a
grant, and nothing is decided about the caller's rights in the data service.

What a caller learns, and how much of it:

* the principal goes to the data service, never into this route's answer: an accepted grant
  is answered ``{"granted": true}`` (the data service's answer names the principal, and so
  does the grant's id, which it builds from the principal), and a refused one with the data
  service's sentence, the principal taken out of it should it ever be there;
* a login name no ACTIVE account has is one answer, whatever the reason (no such account,
  waiting, disabled, run out), and it is given only after the data service was asked too:
  the same ``CreateGrant`` goes there WITHOUT a principal and a role (``NOBODY``). The
  data service's entry asks its authorizer before anything else, so somebody who may not
  grant on that data domain gets the authorizer's refusal for an unknown login name exactly
  as for a known one, and cannot tell the two apart; somebody who may grant there gets the
  handler's 400 for the incomplete body (it writes nothing before it checks the body), and
  only then this module's "no such account";
* somebody who MAY grant on a data domain can still turn a login name into an address: the
  grant is listed with its principal on the data domain's member list, which everybody who
  may view that data domain reads. That is the feature itself; the count below bounds it;
* every call counts, found or not: ``MAX_PER_WINDOW`` per account in ``WINDOW_S`` (429
  ``data_grants.rate_limited``), and each one is a line of the ``launchpad.data_grants``
  log: who asked, on which data domain, for which login name, what came of it. Never the
  address and never the token.
"""

from __future__ import annotations

import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.secret_mask import clip
from app.services import data_pages
from app.services import users as users_service

logger = logging.getLogger("launchpad.data_grants")

# how many grants by login name one account may ask for in WINDOW_S
MAX_PER_WINDOW = 30
WINDOW_S = 600
_ASKED: dict[str, deque[float]] = {}
_ASKED_GUARD = threading.Lock()

# a data domain's identifier, as the data service writes them; anything else is never sent
NAMESPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# what the host writes next to nginx's site (infra/ec2/data-pages.sh)
ENTRY_FILE = "data-pages.env"
_ORIGIN = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
_TIMEOUT_S = 20

CODE_LOGIN_UNKNOWN = "data_grants.login_unknown"
CODE_RATE_LIMITED = "data_grants.rate_limited"
CODE_UNAVAILABLE = "data_grants.unavailable"
CODE_REFUSED = "data_grants.refused"
CODE_SIGN_IN_AGAIN = "data_grants.sign_in_again"

# what is sent for a login name no active account has: a ``CreateGrant`` without a principal
# and a role, which the data service's authorizer judges like any other and its handler
# refuses (400) before it writes anything
NOBODY: dict[str, str] = {"principalType": "User"}


def reset() -> None:
    """Forget what was counted (tests)."""
    with _ASKED_GUARD:
        _ASKED.clear()


def _count(user_id: str, now: float) -> bool:
    """Count this call; False when the account has asked ``MAX_PER_WINDOW`` times already."""
    with _ASKED_GUARD:
        asked = _ASKED.setdefault(user_id, deque())
        while asked and asked[0] <= now - WINDOW_S:
            asked.popleft()
        if len(asked) >= MAX_PER_WINDOW:
            return False
        asked.append(now)
        return True


def principal_of_login(db: Session, login: str) -> str | None:
    """The address of the ACTIVE account with this login name, or None.

    The ledger's address is the one the account's last sign-in carried — what the data
    service is shown on that person's token: their mailbox, or the made-up address of an
    account without one."""
    user = users_service.find_by_username(db, login)
    if user is None or users_service.account_state(user) != users_service.STATUS_ACTIVE:
        return None
    return users_service.normalize_email(user.email or "") or None


def entry_origin(settings: Settings) -> str | None:
    """COA's entry, as nginx forwards the data pages to it — the same file, so the two never
    talk to different entries; None on a host without data pages."""
    path = Path(settings.data_pages_dir) / ENTRY_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    values = [line.partition("=")[2].strip() for line in lines
              if line.startswith("COA_ENTRY_ORIGIN=")]
    origin = values[-1] if values else ""
    return origin if _ORIGIN.fullmatch(origin) else None


@dataclass(frozen=True)
class Answer:
    status: int
    body: Any


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the entry's refusal, never somewhere to take the person's token."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _send(url: str, body: dict[str, Any], token: str, settings: Settings) -> Answer:
    """POST ``body`` to COA's entry as the person whose token this is (a module-level seam:
    the hermetic suite replaces it). Straight to the entry, as nginx goes there: no proxy
    from the environment, and a redirect is answered as it came (a 3xx, which ``grant``
    takes for a refusal) instead of being followed with the token on it."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/json"},
    )
    context = ssl.create_default_context(cafile=settings.oidc_ca_bundle or None)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context),
        _NoRedirect())
    try:
        with opener.open(request, timeout=_TIMEOUT_S) as response:  # an https origin, checked
            return Answer(response.status, _json(response.read()))
    except urllib.error.HTTPError as exc:
        return Answer(exc.code, _json(exc.read()))


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _refusal(answer: Answer, principal: str) -> AppError:
    """The data service's refusal, in the console's envelope: its status and its sentence,
    without the principal (its messages do not echo one; this keeps it so)."""
    body = answer.body if isinstance(answer.body, dict) else {}
    message = body.get("message") or body.get("Message")
    if isinstance(message, str) and principal:
        message = re.sub(re.escape(principal), "…", message, flags=re.IGNORECASE)
    status = answer.status if 400 <= answer.status < 500 and answer.status != 401 else 502
    return AppError(
        CODE_REFUSED,
        clip(message, 400) if isinstance(message, str) and message
        else f"The data service refused the grant ({answer.status})",
        status_code=status,
        detail={"status": answer.status},
    )


def _token(user_id: str, epoch: int, settings: Settings, *, refused: bool = False) -> str:
    try:
        return data_pages.token_for(user_id, epoch, settings, refused=refused)
    except AppError as exc:
        if exc.status_code == 401 and exc.code != "auth.required":
            # the data pages' "sign in again": not a session that ended, so not a 401 that
            # sends the console to its sign-in page
            raise AppError(CODE_SIGN_IN_AGAIN, exc.message, status_code=409) from None
        raise AppError(exc.code, exc.message, status_code=exc.status_code) from None


def grant(
    request: Request,
    db: Session,
    namespace_id: str,
    *,
    login: str,
    grant_body: dict[str, Any],
    settings: Settings | None = None,
) -> Answer:
    """Grant ``grant_body`` (role and restrictions) on ``namespace_id`` to the active account
    with this login name, as the caller; the data service's answer, or the refusal."""
    from app.routers import auth  # the session lives there; imported late (cycle)

    current = settings or get_settings()
    identity = auth.require_identity(request, current)
    if identity.user_id is None:
        raise AppError(
            data_pages.CODE_NO_IDENTITY,
            "The built-in administrator has no account at the identity provider and "
            "cannot grant in the data service; sign in with your own account",
            status_code=403,
        )
    _require_page(request, current)
    if not NAMESPACE_ID.fullmatch(namespace_id):
        raise AppError("validation.invalid_request", "Not a data domain's identifier",
                       status_code=422)
    name = users_service.normalize_username(login)
    if not _count(identity.user_id, time.monotonic()):
        _audit(identity.user_id, namespace_id, name, "rate_limited")
        raise AppError(
            CODE_RATE_LIMITED,
            f"Too many grants by login name; try again in {WINDOW_S // 60} minutes",
            status_code=429,
        )
    origin = entry_origin(current)
    if origin is None:
        _audit(identity.user_id, namespace_id, name, "no_data_service")
        raise AppError(CODE_UNAVAILABLE,
                       "This console has no data service to grant in", status_code=503)
    principal = principal_of_login(db, name)
    url = f"{origin}/api/namespaces/{urllib.parse.quote(namespace_id, safe='')}/grants"
    body = ({**grant_body, "principalType": "User", "principalId": principal}
            if principal is not None else dict(NOBODY))
    found = "data_service" if principal is not None else "login_unknown"
    try:
        token = _token(identity.user_id, identity.session_epoch, current)
    except AppError as exc:
        _audit(identity.user_id, namespace_id, name, f"{found}_no_token_{exc.code}")
        raise
    try:
        answer = _send(url, body, token, current)
        if answer.status == 401:
            # the entry refused the token the cache held: traded once more, as the pages'
            # retry does (`data_pages.token_for(refused=True)`)
            try:
                token = _token(identity.user_id, identity.session_epoch, current, refused=True)
            except AppError as exc:
                _audit(identity.user_id, namespace_id, name, f"{found}_no_token_{exc.code}")
                raise
            answer = _send(url, body, token, current)
    except (OSError, ssl.SSLError) as exc:
        _audit(identity.user_id, namespace_id, name, f"{found}_unreachable")
        logger.warning("data grants: the data service could not be reached (%s)",
                       type(exc).__name__)
        raise AppError(CODE_UNAVAILABLE, "The data service cannot be reached right now",
                       status_code=503) from None
    _audit(identity.user_id, namespace_id, name, f"{found}_{answer.status}")
    if answer.status == 401:
        raise AppError(CODE_SIGN_IN_AGAIN,
                       "The data service did not accept this sign-in; sign in again",
                       status_code=409)
    if principal is None:
        if answer.status == 400:
            # the authorizer let the caller grant here and the handler refused the body that
            # names nobody: the caller may grant, so the login name is theirs to correct
            raise AppError(
                CODE_LOGIN_UNKNOWN,
                f"No active console account has the login name {name}",
                status_code=422,
                detail={"login": name},
            )
        # the authorizer's refusal, word for word what a known login name gets; anything
        # else (an answer the data service never gives to a body without a principal) is no
        # grant either
        raise _refusal(answer, "")
    if not _created(answer):
        raise _refusal(answer, principal)
    return answer


def _created(answer: Answer) -> bool:
    """The data service's answer to a grant it wrote, and no other: 201 and the grant."""
    return (answer.status == 201 and isinstance(answer.body, dict)
            and isinstance(answer.body.get("grant"), dict))


def _require_page(request: Request, settings: Settings) -> None:
    """Sent by the console's own page: same origin, and the header a form cannot add."""
    data_pages.require_same_origin(request, settings)
    if request.headers.get(data_pages.ANTI_FORGERY_HEADER) != data_pages.ANTI_FORGERY_VALUE:
        raise AppError(data_pages.CODE_CROSS_SITE, "This request did not come from the console",
                       status_code=403)


def _audit(user_id: str, namespace_id: str, login: str, outcome: str) -> None:
    logger.info(
        "data grant by login name: user_id=%s namespace=%s login=%s outcome=%s",
        user_id, namespace_id, json.dumps(login, ensure_ascii=False), outcome,
    )
