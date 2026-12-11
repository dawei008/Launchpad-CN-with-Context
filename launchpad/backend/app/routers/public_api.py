"""Public /v1 API — the entrance for programs.

Same invoke chain as the Chat playground (services.chat / services.invoke). The caller is
always a PERSON: `Authorization: Bearer lpat_…`, an access credential
(`services/api_access.py`). The call is that account's, in the environment the credential
was confirmed for: the principal is the user, the agents are the ones that person sees,
the chat session is theirs — and so are the memory partition the turn reads and writes
(`_turn`: nothing in the request names it) and the only conversations it may continue —
and an Agent's call to COA carries their own token
(`services/coa_delegation.py`). Valid calls are limited per person. There is no key that
stands for nobody in particular:
a call without a person has no entrance here.

No `X-Workspace` header is involved here: the credential itself names the environment it
was made for, so it both authenticates the caller and scopes what it can reach. Targeting
stays the agent row's business (`invoke._agent_workspace`) — the two agree because a caller
only ever resolves agents from its own workspace.
"""

import dataclasses
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from pydantic import ConfigDict
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.models.ledger import Agent
from app.schemas.attachments import AttachmentRequest
from app.services import agent_access, api_access, channels, creators, login_guard, visibility
from app.services.agentcore.runtime import new_session_id
from app.services.attachments import attachment_capability, prepare_attachments
from app.services.chat import chat_stream, sse_encode
from app.services.chat_ledger import (
    SOURCE_FEISHU,
    SOURCE_PUBLIC_API,
    claim_session,
    record_stream,
    record_turn,
    require_session_open,
    turn_actor,
)
from app.services.invoke import invoke_agent_text, own_session, validate_session_id
from app.services.memory_backend import scoped_actor
from app.services.policy_entities import Principal
from app.services.runtime_discovery import invoke_capability, require_invoke_capability
from app.services.workspace import get_workspace_row

router = APIRouter(prefix="/v1", tags=["public-v1"])

CODE_MISSING = "auth.missing_token"


@dataclass(frozen=True)
class Caller:
    """Who a `/v1` request is from: the person behind an access credential."""

    workspace_id: str
    access: api_access.Access

    def source(self) -> str:
        """How the conversation is ledgered: a chat channel's turn names the channel.
        Decided by what the credential was confirmed for, never by the request."""
        return SOURCE_FEISHU if self.access.via is not None else SOURCE_PUBLIC_API

    def principal(self) -> Principal:
        """The policy principal — the user — and the account whose token an Agent's call
        to COA carries (`Principal.credential` names the kept sign-in)."""
        return Principal.from_api_access(self.access)

    def viewer(self, db: Session) -> visibility.Viewer:
        """Whose eyes the agents are listed and resolved with: the person's own current
        visibility."""
        return visibility.viewer_for_account(
            db, get_workspace_row(db, self.workspace_id), self.access.user_id)

    def creator(self) -> creators.Creator:
        """Whom a `/v1` chat session belongs to (members list their own sessions)."""
        return creators.Creator(user_id=self.access.user_id, name=self.access.username)


def _bearer(authorization: str | None) -> str | None:
    """The credential of an `Authorization: Bearer …` header; None without one."""
    scheme, _, value = (authorization or "").strip().partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


def require_caller(
    request: Request,
    authorization: str | None = Header(default=None),
    channel_key: str | None = Header(default=None, alias="X-Launchpad-Channel"),
    channel_subject: str | None = Header(default=None, alias="X-Launchpad-Channel-Subject"),
    db: Session = Depends(get_db),
) -> Caller:
    """The caller behind this request — and with it, the workspace it is scoped to.

    `Authorization: Bearer` carries a person's access credential and nothing else is
    read. The lookup is deliberately global: it is the only way to learn which workspace
    the caller is in, since /v1 carries no header. Everything after it filters on
    `Caller.workspace_id`.

    A credential that stopped working — its seven days, three idle days, a sign-out, the
    provider's notice, a disabled or expired account — is deleted where it is refused:
    /v1 never says why, the answer is one 401.

    Every 401 from this dependency is counted against the caller's source address
    (`auth_api_credential_ip_limit` per `auth_api_credential_ip_window_seconds`) for the
    journal only — one WARNING when the window fills. It is never turned into a 429:
    behind nginx / the NLB every caller shares one peer address, and a program whose
    credential ended must be told so (401: pair again), whoever else is sending rubbish.
    A PERSON's valid calls have their own limit, per account (`api_access.admit_call`,
    429 `api.rate_limited`).
    """
    peer = login_guard.peer_address(request)
    bearer = _bearer(authorization)
    try:
        if bearer is None:
            raise AppError(
                CODE_MISSING, "Authorization: Bearer <access credential> required",
                status_code=401, headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            access = api_access.resolve(db, bearer)
        except api_access.Invalid:
            raise AppError(
                api_access.CODE_INVALID, "invalid or expired access credential",
                status_code=401, headers={"WWW-Authenticate": "Bearer"},
            ) from None
        # a credential confirmed for a chat channel works only with that channel's key
        # (sent from the host itself) and for the sender it was confirmed for; a channel
        # key goes with no other credential (`services/channels.admit`)
        via = channels.admit(db, access, channel_key, channel_subject, request)
        if via is not None:
            access = dataclasses.replace(access, via=via)
    except AppError:
        login_guard.note_invalid_credential(peer)
        raise
    api_access.admit_call(access)
    return Caller(workspace_id=access.workspace_id, access=access)


class InvokeV1Request(AttachmentRequest):
    # exactly {prompt, attachments?, session_id?}, as the console's chat route: an unknown
    # key is 422 `validation.invalid_request` naming it — `actor_id` included:
    # a call's memory partition is the caller's, see `_turn`
    model_config = ConfigDict(extra="forbid")

    session_id: str | None = None


def _turn(
    db: Session, caller: Caller, agent_id: str, session_id: str | None,
) -> tuple[Agent, str]:
    """The agent this caller may invoke, and the bare actor the turn runs under and is
    ledgered with — resolved before anything is sent or written.

    An agent from another workspace — or one the person cannot see under workspace
    isolation (`Caller.viewer`) — reads exactly like a missing one: the caller's scope
    must not be probeable. A `session_id` continues a conversation only when it is the
    caller's own, or the caller is an administrator (`invoke.own_session`): another
    person's is `404 chat.session_not_found` — before the agent's status, as on the
    console's chat route, so nothing about a conversation that is not theirs is learned
    and no turn is ever appended to it.

    The memory partition is never the request's to name: it is the caller's own
    (`scoped_actor(agent, <username>)`), and a turn that continues a conversation keeps
    that conversation's (`chat_ledger.turn_actor`)."""
    agent = agent_access.agent_in(
        db, caller.workspace_id, agent_id, viewer=caller.viewer(db)
    )
    # a chat channel's credential reaches the channel's own Agent and no other
    if caller.access.via is not None and agent_id != caller.access.via.agent_id:
        agent = None
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    session = own_session(agent, session_id, caller.principal())
    require_invoke_capability(agent)
    # an ENDED session id is 409 chat.session_ended as a plain response — before
    # attachments are prepared and before a stream opens; the shared chain applies the
    # same gate again for every entrance
    require_session_open(session)
    return agent, turn_actor(session, caller.access.username)


@router.get("/me", summary="Who this credential is")
def v1_me(caller: Caller = Depends(require_caller)) -> dict[str, Any]:
    """Whom the caller's credential stands for and when it ends — what a program shows
    its user after pairing, and how it finds out that it must pair again (401)."""
    access = caller.access
    return {
        "kind": "user",
        "username": access.username,
        "role": access.role,
        "workspace_id": access.workspace_id,
        "credential_id": access.credential_id,
        "expires_at": access.expires_at.isoformat(),
        "idle_expires_at": access.idle_expires_at.isoformat(),
    }


@router.post("/auth/logout", summary="End the access credential this request carries")
def v1_logout(db: Session = Depends(get_db),
              caller: Caller = Depends(require_caller)) -> dict[str, Any]:
    """A program gives its credential back: the row is deleted, the same string is a 401
    from the next request on. Only ever the credential the request carries — a program
    cannot end another one, nor the person's console session."""
    api_access.delete_credential(
        db, caller.access.credential_id, user_id=caller.access.user_id, is_admin=False,
        # through a chat channel this is the sender's "unbind": the record keeps it apart
        # from a credential its owner revoked in the console
        why=channels.WHY_UNBOUND if caller.access.via is not None else None)
    return {"ended": True}


@router.get("/agents", summary="List active agents")
def v1_list_agents(
    db: Session = Depends(get_db), caller: Caller = Depends(require_caller)
) -> dict[str, Any]:
    agents = [
        agent
        for agent in db.query(Agent)
        .filter(
            Agent.status == "active",
            Agent.workspace_id == caller.workspace_id,
            # the person's CURRENT visibility (workspace isolation)
            agent_access.agent_clause(caller.viewer(db)),
        )
        .all()
        if invoke_capability(agent)["eligible"]
        and (caller.access.via is None or agent.id == caller.access.via.agent_id)
    ]
    return {
        "agents": [
            {"id": a.id, "name": a.name, "method": a.method, "version": a.version,
             "attachment_capability": attachment_capability(a)}
            for a in agents
        ]
    }


@router.post("/agents/{agent_id}/invoke", summary="Invoke an agent (sync)")
def v1_invoke(
    agent_id: str,
    req: InvokeV1Request,
    db: Session = Depends(get_db),
    caller: Caller = Depends(require_caller),
) -> dict[str, Any]:
    validate_session_id(req.session_id)  # 422 before the gate and any AWS call
    agent, actor = _turn(db, caller, agent_id, req.session_id)
    prepared = prepare_attachments(
        agent, req.attachments, prompt=req.prompt, session_id=req.session_id,
    )
    extra = {"attachments": prepared} if prepared else {}
    started = time.monotonic()
    # No console page behind a /v1 call (a person's credential included): an as_user
    # tool's consent could never complete here, so the invoke layer answers such an ask
    # with 409 identity.as_user_requires_console instead of a dead-end consent URL.
    # the caller is the policy principal — the person (Launchpad::User); a
    # `forbid … invoke` naming them answers 403 policy.denied before any AWS call.
    # the conversation is its sender's before the turn is sent, not once it has answered
    session_id = req.session_id or new_session_id()
    workspace_id = agent.workspace_id or caller.workspace_id or ""
    # — and stays theirs when the turn fails: it may have reached the runtime
    claim_session(workspace_id, agent.id, session_id, actor,
                  runtime_version=agent.version, source=caller.source(),
                  creator=caller.creator())
    result = invoke_agent_text(
        agent, req.prompt, session_id=session_id,
        actor_id=scoped_actor(agent.id, actor),
        console_user=False,
        principal=caller.principal(),
        **extra,
    )
    # the console lists only sessions with a transcript, so the /v1
    # turn is ledgered like a console turn, marked `source: public_api`. The
    # ledger keeps the bare actor (the person's username), as the console does.
    # latency is the agent's answer time, not the ledger writes that follow
    latency_ms = int((time.monotonic() - started) * 1000)
    if result.get("session_id"):
        record_turn(
            agent.workspace_id or caller.workspace_id or "", agent.id, result["session_id"],
            actor, req.prompt, result.get("text") or "",
            runtime_version=agent.version,
            attachments=prepared.metadata if prepared else None,
            source=caller.source(),
            truncated=bool(result.get("truncated")),  # the ledger row too
            creator=caller.creator(),
        )
    body = {
        "agent": agent.name,
        "text": result["text"],
        "session_id": result["session_id"],
        "latency_ms": latency_ms,
    }
    if result.get("truncated"):
        body["truncated"] = True  # additive; absent on a complete answer
    return body


@router.post("/agents/{agent_id}/invoke-stream", summary="Invoke an agent (SSE stream)")
def v1_invoke_stream(
    agent_id: str,
    req: InvokeV1Request,
    db: Session = Depends(get_db),
    caller: Caller = Depends(require_caller),
) -> StreamingResponse:
    validate_session_id(req.session_id)  # 422 before the stream opens
    # whose conversation, the agent's status and an ENDED id are plain responses, before
    # the stream opens — the shared chain asks again inside `chat_stream`
    agent, actor = _turn(db, caller, agent_id, req.session_id)
    prepared = prepare_attachments(
        agent, req.attachments, prompt=req.prompt, session_id=req.session_id,
    )
    extra = {"attachments": prepared} if prepared else {}
    mem_actor = scoped_actor(agent.id, actor)
    principal = caller.principal()  # resolved before the stream opens

    workspace_id = agent.workspace_id or caller.workspace_id or ""
    creator = caller.creator()  # resolved before the stream outlives the request

    def generate():
        # console_user=False: an as_user consent ask ends the stream with an
        # `error` event (identity.as_user_requires_console) — see v1_invoke.
        # record_stream persists the transcript in event order.
        events = chat_stream(
            agent, req.prompt, session_id=req.session_id, actor_id=mem_actor,
            console_user=False, principal=principal, **extra,
        )
        for event in record_stream(
            events, workspace_id=workspace_id, agent_id=agent.id, actor_id=actor,
            prompt=req.prompt, runtime_version=agent.version,
            attachments=prepared.metadata if prepared else None, source=caller.source(),
            creator=creator,
        ):
            yield sse_encode(event)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
