"""Routes of a chat channel (``services/channels.py``; contract
``docs/cn/interfaces/channels.md``).

* the **channel's process** (no session; ``X-Launchpad-Channel`` carries the channel key,
  honoured only on a request from the host itself): ``POST /v1/channel/bindings`` opens a
  binding request for one sender of the chat application, ``POST
  /v1/channel/bindings/token`` collects it with the number that sender typed;
* the **person in the console** (session cookie; the member's own): the binding page's
  ``GET /api/auth/channel-bindings/{code}``, ``…/approve``, ``…/deny`` and, after the
  password, ``…/number``.

None of these is a program's pairing: another page, another code (ten letters), and a
request of one kind is not found by the routes of the other (``routers/api_access.py``).
A turn is the ordinary ``/v1`` invoke (``routers/public_api.py``) with the person's access
credential, the channel key and the sender beside it.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError
from app.routers import api_access as api_access_router
from app.services import api_access, channels, login_guard

CHANNEL_HEADER = "X-Launchpad-Channel"
SUBJECT_HEADER = "X-Launchpad-Channel-Subject"
BIND_VIEW = "bind"

router = APIRouter(prefix="/api/auth/channel-bindings", tags=["channels"])
public_router = APIRouter(prefix="/v1/channel", tags=["public-v1"])


# ── the person in the console ────────────────────────────────────────────────────────


@router.get("/{code}")
def show_request(code: str, request: Request, response: Response,
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    """What the binding page shows for a code: which bot asks, for which Agent in which
    environment, for which sender, and for how long confirming gives that sender the
    person's access."""
    settings = get_settings()
    user = api_access_router._account(request, db, settings)
    pairing, fact, channel = channels.request_for_code(db, user.id, code)
    response.headers["Cache-Control"] = "no-store"
    # an account without a grant to the channel's environment cannot bind and is told
    # that — not which Agent answers there or what the environment is called
    channels.require_environment(db, user, channel)
    return channels.describe(db, pairing, fact, channel, settings)


@router.post("/{code}/approve")
def approve_request(code: str, request: Request, response: Response,
                    db: Session = Depends(get_db)) -> dict[str, Any]:
    """The person confirms: answers where to go to enter the password again. The
    environment is the channel's — the request has no body, nothing is chosen here."""
    settings = get_settings()
    user = api_access_router._account(request, db, settings)
    pairing, _fact, channel = channels.request_for_code(db, user.id, code)
    workspace_id = channels.require_environment(db, user, channel)
    return {"redirect": api_access_router._begin_confirmation(
        db, response, pairing, user, workspace_id, settings)}


@router.post("/{code}/deny")
def deny_request(code: str, request: Request,
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    user = api_access_router._account(request, db, settings)
    pairing, _fact, _channel = channels.request_for_code(db, user.id, code)
    api_access.deny_pairing(db, pairing)
    return {"denied": True}


@router.get("/{code}/number")
def show_number(code: str, request: Request, response: Response,
                db: Session = Depends(get_db)) -> dict[str, Any]:
    """After the password: the number the confirming account sends back in the chat.
    Never stored by a browser or anything between."""
    settings = get_settings()
    user = api_access_router._account(request, db, settings)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return channels.number_for(db, user, code)


# ── the channel's process ────────────────────────────────────────────────────────────


class OpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # who wrote to the bot, as the chat application names them:
    # `<application id>:<organization key>:<sender id>`
    sender: str = Field(min_length=1, max_length=200)


class CollectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_code: str = Field(min_length=1, max_length=128)
    number: str | None = Field(default=None, max_length=16)


@public_router.post("/bindings", summary="A channel opens a binding request for a sender")
def open_request(req: OpenRequest, request: Request, response: Response,
                 key: str | None = Header(default=None, alias=CHANNEL_HEADER),
                 db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    channel = channels.require(db, key, request)
    row, device_code = channels.open_request(
        db, channel, subject=req.sender, requested_from=login_guard.peer_address(request),
        settings=settings)
    response.headers["Cache-Control"] = "no-store"
    return {
        "device_code": device_code,
        "code": channels.format_bind_code(row.user_code),
        # the binding page, never the program's pairing page; no code in the address
        "page": f"{settings.public_base_url.rstrip('/')}{api_access_router.PAGE}?view={BIND_VIEW}",
        "sender": channels.display_subject(req.sender),
        "expires_in": settings.api_access_pairing_ttl_seconds,
        "interval": settings.api_access_pairing_interval_seconds,
    }


@public_router.post("/bindings/token", summary="A channel collects a confirmed binding")
def collect_request(req: CollectRequest, request: Request, response: Response,
                    key: str | None = Header(default=None, alias=CHANNEL_HEADER),
                    subject: str | None = Header(default=None, alias=SUBJECT_HEADER),
                    db: Session = Depends(get_db)) -> dict[str, Any]:
    """202 ``pending`` while nobody confirmed; 202 ``awaiting_number`` once somebody did;
    200 with the credential — once — when ``number`` is the one that person was shown and
    the request says it comes from the sender the binding was opened for."""
    settings = get_settings()
    response.headers["Cache-Control"] = "no-store"
    channel = channels.require(db, key, request)
    try:
        outcome = channels.collect(db, channel, req.device_code, req.number, subject, settings)
    except api_access.Invalid:
        login_guard.note_invalid_credential(login_guard.peer_address(request), settings)
        raise AppError(api_access.CODE_PAIRING_NOT_FOUND, "Unknown or spent binding request",
                       status_code=404) from None
    if isinstance(outcome, api_access.Pending):
        response.status_code = 202
        return {"status": "pending", "interval": outcome.interval}
    if isinstance(outcome, channels.AwaitingNumber):
        response.status_code = 202
        return {"status": "awaiting_number", "interval": outcome.interval}
    credential = outcome.credential
    return {
        "access_token": outcome.raw,
        "token_type": "Bearer",
        "expires_at": api_access.users_service.as_utc(credential.expires_at).isoformat(),
        "idle_seconds": settings.api_access_idle_seconds,
        "username": outcome.user.username,
        "workspace_id": credential.workspace_id,
        "credential_id": credential.id,
        "agent_id": channel.agent_id,
        # the senders whose binding of the same account this one ended: tell them
        "replaced": list(outcome.replaced),
    }
