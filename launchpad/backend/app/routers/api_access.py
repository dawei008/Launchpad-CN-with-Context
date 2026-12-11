"""A person's access credential for ``/v1``: the console's routes, the program's pairing
routes, and the re-authentication that stands between a console session and a credential.

Service and rules: ``services/api_access.py``; contract: ``docs/cn/interfaces/api-access.md``.

Three parties:

* the **program** (no session): ``POST /v1/auth/pairings`` opens a pairing and
  ``POST /v1/auth/pairings/token`` polls for the credential with the device code;
* the **person in the console** (session cookie): looks a pairing up by the user code the
  program shows, confirms or declines it, asks for a credential for themselves, lists and
  deletes credentials;
* the **identity provider**: every confirmation — of a program's pairing or of a credential
  asked for in the console — leaves the console for the provider with ``prompt=login`` and
  ``max_age=0``. The answer comes back to the console's ONE registered callback
  (``routers/auth.oidc_callback``, which hands it to ``finish_confirmation`` here when the
  ``state`` is a confirmation's): the code is exchanged, the ID token must be for the
  account whose session asked and must carry an authentication made FOR THIS REQUEST, and
  the refresh token of that authentication is what the credential keeps.

"Made for this request" is checked, not assumed — the two parameters travel through the
browser, which can drop them and be answered with the provider's existing authentication:

* the answer must be the one to the confirmation under way for that pairing: the pairing
  row remembers the single request it is waiting for (``ApiPairing.confirm_hash``, a digest
  of what the browser's cookie holds: ``state``, ``nonce``, account, environment, moment),
  a new request replaces it, and an answer spends it;
* the authentication must be new (``oidc.require_new_authentication``): strictly later, by
  the provider's own clock, than every authentication of the account the console has seen
  (the sign-in, earlier confirmations — ``users.idp_auth_time``), and no older than the
  request it answers.

A confirmation can only be STARTED by a ``POST`` with the session cookie (never by a link:
another site cannot make a browser send it), so nobody is sent to the provider's password
page for a pairing whose details they were not shown.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal, get_db
from app.core.errors import AppError
from app.models.ledger import ApiPairing, User
from app.routers import auth
from app.services import api_access, channels, login_guard, oidc, provider_roles
from app.services import users as users_service

router = APIRouter(prefix="/api/auth", tags=["api-access"])
public_router = APIRouter(prefix="/v1/auth", tags=["public-v1"])
logger = logging.getLogger("launchpad.api_access")

# Both HttpOnly, scoped to these routes (and the provider's callback beside them):
# the confirmation under way (state, nonce, PKCE verifier, which pairing, for whom, when —
# encrypted, ten minutes), and the device code of a credential the console page asked for
# itself (the page collects with it; a script never reads it).
CONFIRM_COOKIE = "launchpad_api_confirm"
COLLECT_COOKIE = "launchpad_api_collect"
COOKIE_PATH = auth.OIDC_COOKIE_PATH
PAGE = "/v2/api-access"

CODE_SESSION_CHANGED = "api_access.session_changed"
CODE_REAUTH_CANCELLED = "api_access.reauth_cancelled"
CODE_OTHER_ACCOUNT = "api_access.other_account"
CODE_NOT_CONFIRMED = "api_access.not_confirmed"
CODE_NOTHING_TO_COLLECT = "api_access.nothing_to_collect"
CODE_PASSWORD_NOT_ENTERED = "api_access.password_not_entered"
CODE_NOT_THIS_CONFIRMATION = "api_access.confirmation_replaced"


# ── the confirmation's transaction ───────────────────────────────────────────


@dataclass(frozen=True)
class Confirmation:
    tx: oidc.Transaction
    pairing_id: str
    user_id: str
    workspace_id: str
    started_ms: int  # when the person pressed confirm: this host's clock, milliseconds

    @property
    def binding(self) -> str:
        """What the pairing row remembers of this request (`ApiPairing.confirm_hash`)."""
        raw = "\n".join((self.tx.state, self.tx.nonce, self.pairing_id, self.user_id,
                         self.workspace_id, str(self.started_ms)))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cipher(settings: Settings) -> Fernet:
    """Its own key under its own label: a confirmation cookie is not a sign-in
    transaction and neither opens the other."""
    material = f"agentcore-launchpad-api-confirm:{auth.session_secret(settings)}"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material.encode("utf-8")).digest()))


def _seal(confirmation: Confirmation, settings: Settings) -> str:
    raw = json.dumps([
        confirmation.tx.state, confirmation.tx.nonce, confirmation.tx.verifier,
        confirmation.pairing_id, confirmation.user_id, confirmation.workspace_id,
        confirmation.started_ms,
    ], separators=(",", ":"))
    return _cipher(settings).encrypt(raw.encode("utf-8")).decode("ascii")


def _open(cookie: str | None, settings: Settings) -> Confirmation | None:
    if not cookie:
        return None
    try:
        raw = _cipher(settings).decrypt(cookie.encode("ascii"), ttl=oidc.TRANSACTION_TTL_S)
        fields = json.loads(raw)
    except (InvalidToken, ValueError, UnicodeError):
        return None
    if (not isinstance(fields, list) or len(fields) != 7
            or not all(isinstance(field, str) and field for field in fields[:6])
            or not isinstance(fields[6], int)):
        return None
    return Confirmation(oidc.Transaction(fields[0], fields[1], fields[2], "/"),
                        fields[3], fields[4], fields[5], fields[6])


def _set_cookie(response: Response, name: str, value: str, settings: Settings) -> None:
    response.set_cookie(name, value, max_age=oidc.TRANSACTION_TTL_S, httponly=True,
                        secure=auth.cookie_secure(settings), samesite="lax", path=COOKIE_PATH)


def _delete_cookie(response: Response, name: str, settings: Settings) -> None:
    response.delete_cookie(name, path=COOKIE_PATH, secure=auth.cookie_secure(settings),
                           httponly=True, samesite="lax")


def _begin_confirmation(db: Session, response: Response, pairing: ApiPairing, user: User,
                        workspace_id: str, settings: Settings) -> str:
    """Where the browser goes to enter the password again; the transaction rides in the
    confirmation cookie set on `response`, and the pairing remembers it as the one
    confirmation under way."""
    tx = oidc.new_transaction(None)
    target = oidc.authorization_url(settings, tx, reauthenticate=True)
    confirmation = Confirmation(tx, pairing.id, user.id, workspace_id,
                                int(time.time() * 1000))
    api_access.begin_confirmation(db, pairing, confirmation.binding)
    _set_cookie(response, CONFIRM_COOKIE, _seal(confirmation, settings), settings)
    response.headers["Cache-Control"] = "no-store"
    return target


def _back(view: str, settings: Settings, **query: str) -> RedirectResponse:
    target = f"{PAGE}?view={view}" + "".join(f"&{key}={value}" for key, value in query.items())
    response = RedirectResponse(target, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    _delete_cookie(response, CONFIRM_COOKIE, settings)
    return response


def finish_confirmation(request: Request, settings: Settings, *, code: str | None,
                        state: str | None, error: str | None) -> RedirectResponse | None:
    """The provider's answer to a confirmation, at the console's one callback. ``None``:
    this callback is not the answer to a confirmation of this browser (an ordinary sign-in,
    or nobody's) — the caller goes on with the sign-in.

    Always a redirect to the credentials page otherwise: confirmed, or why not. The
    confirmation cookie is single-use: every outcome that matched its ``state`` clears it.
    """
    confirmation = _open(request.cookies.get(CONFIRM_COOKIE), settings)
    if confirmation is None or not state or not hmac.compare_digest(
            state.encode("utf-8"), confirmation.tx.state.encode("utf-8")):
        return None
    db = SessionLocal()
    try:
        row = db.get(ApiPairing, confirmation.pairing_id)
        view = "issued" if row is not None and row.origin == api_access.ORIGIN_CONSOLE else "pair"
        back: dict[str, str] = {}
        if row is not None and row.origin == api_access.ORIGIN_CHANNEL:
            # a chat channel's binding request returns to ITS page, with its code: the
            # page then asks for the number (`routers/channels.py`)
            view, back = "bind", {"code": channels.format_bind_code(row.user_code)}

        def refused(reason: str) -> RedirectResponse:
            logger.info("api access: confirmation refused: %s", reason)
            return _back(view, settings, error=reason, **back)

        # one answer per request: spent here whatever follows, and only the request the
        # pairing is waiting for counts (a later one replaced it; a second answer finds
        # nothing)
        current = api_access.take_confirmation(db, confirmation.pairing_id,
                                               confirmation.binding)
        identity = auth.resolve_identity(request, settings, db)
        if identity is None or identity.user_id != confirmation.user_id:
            # the console session that asked is gone, or is somebody else's by now
            return refused(CODE_SESSION_CHANGED)
        if error:
            return refused(CODE_REAUTH_CANCELLED)
        if not code:
            return refused(oidc.CODE_STATE_MISMATCH)
        if not current:
            return refused(CODE_NOT_THIS_CONFIRMATION)
        user = db.get(User, confirmation.user_id)
        try:
            grant = oidc.exchange_code(settings, code, confirmation.tx)
            claims = oidc.validate_id_token(settings, grant.id_token, confirmation.tx.nonce)
            if (user is None or claims.get("sub") != user.idp_subject
                    or settings.oidc_issuer != user.idp_issuer):
                # somebody else entered THEIR password: nothing of theirs is kept
                return refused(CODE_OTHER_ACCOUNT)
            try:
                # the person's own authentication — but is it the password entered for
                # THIS request, or one the provider already had?
                oidc.require_new_authentication(
                    settings, claims, asked_at=confirmation.started_ms / 1000,
                    claim=lambda moment: users_service.claim_authentication(
                        db, user.id, moment))
            except oidc.OidcError:
                return refused(CODE_PASSWORD_NOT_ENTERED)
            # What this validated answer says about the provider's administrators' group
            # is applied as at a sign-in (`services/provider_roles.py`): a credential is
            # not issued to an administrator the provider no longer names. Somebody taken
            # out of the group is a member again — which ends every session and credential
            # of the account, this confirmation's session included; a token and a
            # directory that disagree refuse it (`auth.oidc_misconfigured`).
            if provider_roles.apply_at_sign_in(
                    db, user, provider_roles.membership_from_claims(claims, settings),
                    settings) == "demoted":
                return refused(CODE_SESSION_CHANGED)
            pairing = api_access.open_pairing(db, confirmation.pairing_id)
            if pairing is None:
                return refused(api_access.CODE_PAIRING_EXPIRED)
            api_access.require_workspace_access(db, user, confirmation.workspace_id)
            if pairing.origin == api_access.ORIGIN_CHANNEL:
                channels.require_confirmable(db, pairing, confirmation.workspace_id)
            kept = api_access.kept_from_grant(user, grant.refresh_token, claims.get("sid"),
                                              settings)
            api_access.approve_pairing(db, pairing, user=user,
                                       workspace_id=confirmation.workspace_id,
                                       kept=kept, settings=settings)
        except AppError as exc:
            return refused(exc.code)
        if back:   # a chat channel's binding: back to its page, with its code
            return _back(view, settings, confirmed="1", **back)
        return _back(view, settings, confirmed="1")
    finally:
        db.close()


# ── the person in the console ────────────────────────────────────────────────


def _account(request: Request, db: Session, settings: Settings) -> User:
    """The signed-in account asking for or confirming a credential. The built-in
    administrator has none: it is nobody at the identity provider, and a credential is a
    person's."""
    identity = auth.require_identity(request, settings)
    user = db.get(User, identity.user_id) if identity.user_id else None
    if user is None or not oidc.enabled(settings):
        raise AppError(
            api_access.CODE_NO_IDENTITY,
            "API credentials belong to accounts of the identity provider; the built-in "
            "administrator cannot hold one",
            status_code=409,
        )
    return user


def _policy(settings: Settings) -> dict[str, Any]:
    return {
        "ttl_seconds": settings.api_access_ttl_seconds,
        "idle_seconds": settings.api_access_idle_seconds,
        "max_per_user": settings.api_access_max_per_user,
        "calls_per_minute": settings.api_access_user_rate_per_minute,
    }


class CredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    workspace_id: str = Field(min_length=1, max_length=32)


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(min_length=1, max_length=32)


@router.get("/api-credentials")
def list_credentials(request: Request, everyone: bool = False,
                     db: Session = Depends(get_db)) -> dict[str, Any]:
    """The caller's live credentials — every account's for an administrator who asks
    (`?everyone=true`). Never a credential itself: what, for whom, from where, since when,
    last used, and when it ends."""
    settings = get_settings()
    identity = auth.require_identity(request, settings)
    available = identity.user_id is not None and oidc.enabled(settings)
    rows = api_access.list_credentials(
        db, user_id=identity.user_id, everyone=bool(everyone and identity.is_admin),
        settings=settings)
    # the caller's own credentials an administrator ended lately; never part of
    # everybody's list — a note is for the person it is about
    notes = [] if everyone else api_access.notices_of(db, identity.user_id)
    db.commit()
    return {
        "credentials": rows,
        "ended_by_administrator": notes,
        "available": available,
        "reason": None if available else "no_identity",
        "policy": _policy(settings),
    }


@router.post("/api-credentials")
def request_credential(req: CredentialRequest, request: Request, response: Response,
                       db: Session = Depends(get_db)) -> dict[str, Any]:
    """Ask for a credential for oneself: answers where to go to enter the password again.
    Nothing exists yet — the credential is made when the page collects it afterwards."""
    settings = get_settings()
    user = _account(request, db, settings)
    workspace_id = api_access.require_workspace_access(db, user, req.workspace_id)
    api_access.require_room(db, user.id, settings)
    pairing, device_code = api_access.start_pairing(
        db, client_name=req.name, client_host=None,
        requested_from=login_guard.peer_address(request),
        origin=api_access.ORIGIN_CONSOLE, settings=settings)
    _set_cookie(response, COLLECT_COOKIE, device_code, settings)
    return {"redirect": _begin_confirmation(db, response, pairing, user, workspace_id,
                                            settings)}


@router.post("/api-credentials/collect", status_code=201)
def collect_credential(request: Request, response: Response,
                       db: Session = Depends(get_db)) -> dict[str, Any]:
    """Hand the console page the credential it asked for, after the re-authentication —
    once: the request behind the cookie is spent by this answer."""
    settings = get_settings()
    user = _account(request, db, settings)
    device_code = request.cookies.get(COLLECT_COOKIE)
    _delete_cookie(response, COLLECT_COOKIE, settings)
    response.headers["Cache-Control"] = "no-store"
    try:
        outcome = api_access.collect(db, device_code, settings, expected_user_id=user.id)
    except api_access.Invalid:
        raise AppError(CODE_NOTHING_TO_COLLECT, "There is no confirmed request to collect",
                       status_code=409) from None
    if isinstance(outcome, api_access.Pending):
        raise AppError(CODE_NOT_CONFIRMED, "The request was not confirmed", status_code=409)
    credential, raw, _owner = outcome
    return {**api_access.serialize(credential, settings, owner=user.username), "token": raw}


@router.delete("/api-credentials/{credential_id}")
def delete_credential(credential_id: str, request: Request,
                      db: Session = Depends(get_db)) -> dict[str, Any]:
    identity = auth.require_identity(request)
    api_access.delete_credential(db, credential_id, user_id=identity.user_id,
                                 is_admin=identity.is_admin, ended_by=identity.username)
    return {"deleted": True, "credential_id": credential_id}


@router.delete("/api-credentials")
def delete_all_credentials(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """End every credential of the caller's own account at once (and what a program has
    been confirmed for but not collected). The console session stays."""
    identity = auth.require_identity(request)
    deleted = api_access.delete_all(db, identity.user_id) if identity.user_id else 0
    return {"deleted": deleted}


@router.get("/pairings/{user_code}")
def show_pairing(user_code: str, request: Request,
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    """What the confirmation page shows for a user code: what the program says it is, and
    what the console saw of the request."""
    settings = get_settings()
    user = _account(request, db, settings)
    return {
        **api_access.describe_pairing(api_access.pairing_for_code(db, user.id, user_code)),
        # the page says for how long confirming gives the program the person's access
        "credential_ttl_seconds": settings.api_access_ttl_seconds,
    }


@router.post("/pairings/{user_code}/approve")
def approve_pairing(user_code: str, req: ApproveRequest, request: Request, response: Response,
                    db: Session = Depends(get_db)) -> dict[str, Any]:
    """The person confirms the program behind `user_code`: answers where to go to enter
    the password again. The pairing is confirmed when the provider's answer comes back."""
    settings = get_settings()
    user = _account(request, db, settings)
    pairing = api_access.pairing_for_code(db, user.id, user_code)
    workspace_id = api_access.require_workspace_access(db, user, req.workspace_id)
    api_access.require_room(db, user.id, settings)
    return {"redirect": _begin_confirmation(db, response, pairing, user, workspace_id,
                                            settings)}


@router.post("/pairings/{user_code}/deny")
def deny_pairing(user_code: str, request: Request,
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    user = _account(request, db, settings)
    api_access.deny_pairing(db, api_access.pairing_for_code(db, user.id, user_code))
    return {"denied": True}


# ── the program ──────────────────────────────────────────────────────────────


class PairingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # what the program calls itself and the machine it runs on: CLAIMS, shown as such
    client_name: str | None = Field(default=None, max_length=64)
    client_host: str | None = Field(default=None, max_length=128)


class CollectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_code: str = Field(min_length=1, max_length=128)


@public_router.post("/pairings", summary="Ask for an access credential (start a pairing)")
def start_pairing(req: PairingRequest, request: Request, response: Response,
                  db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    # No limit per source: behind the load balancer every program shares one, and whoever
    # used it up would lock everybody's programs out. What bounds the table is the number
    # of pairings open at once (`api_access.start_pairing`).
    # a program is not a chat channel and may not be called like one or like its bot
    # (422 `pairing.name_reserved`): its pairing is confirmed without the number a
    # binding needs, and its credential reaches every Agent its person sees
    channels.refuse_reserved_name(db, client_name=req.client_name, client_host=req.client_host)
    row, device_code = api_access.start_pairing(
        db, client_name=req.client_name, client_host=req.client_host,
        requested_from=login_guard.peer_address(request), settings=settings)
    user_code = api_access.format_user_code(row.user_code)
    page = f"{settings.public_base_url.rstrip('/')}{PAGE}?view=pair"
    response.headers["Cache-Control"] = "no-store"
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": page,
        "verification_uri_complete": f"{page}&code={user_code}",
        "expires_in": settings.api_access_pairing_ttl_seconds,
        "interval": settings.api_access_pairing_interval_seconds,
    }


@public_router.post("/pairings/token", summary="Collect the access credential of a pairing")
def collect_pairing(req: CollectRequest, request: Request, response: Response,
                    db: Session = Depends(get_db)) -> dict[str, Any]:
    """202 while nobody confirmed; 200 with the credential once — the pairing is spent by
    that answer. A device code that names nothing counts against the caller's source like
    an invalid credential."""
    settings = get_settings()
    response.headers["Cache-Control"] = "no-store"
    try:
        outcome = api_access.collect(db, req.device_code, settings,
                                     origin=api_access.ORIGIN_PAIRING)
    except api_access.Invalid:
        login_guard.note_invalid_credential(login_guard.peer_address(request), settings)
        raise AppError(api_access.CODE_PAIRING_NOT_FOUND, "Unknown or spent pairing",
                       status_code=404) from None
    if isinstance(outcome, api_access.Pending):
        response.status_code = 202
        return {"status": "pending", "interval": outcome.interval}
    credential, raw, user = outcome
    now = api_access.clock.now()
    return {
        "access_token": raw,
        "token_type": "Bearer",
        "expires_at": credential.expires_at.isoformat(),
        "expires_in": max(0, int((api_access.users_service.as_utc(credential.expires_at)
                                  - now).total_seconds())),
        "idle_seconds": settings.api_access_idle_seconds,
        "username": user.username,
        "workspace_id": credential.workspace_id,
        "credential_id": credential.id,
    }
