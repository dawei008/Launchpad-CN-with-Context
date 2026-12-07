"""A replay the platform runs is its INITIATOR's (; contract I9 v3
— amendment 16 in docs/cn/interfaces/policy-principal-contracts.md, which replaces the
evaluation half of the 2026-10-27 ruling "evaluation and system agents are exempt from
policy"; the system-agent half stands).

The evaluation worker sends an evaluation run's scenarios, a persona's turns, a canary's
traffic and an optimiser's rollouts to the tested agent's Runtime itself. Until this release
those turns carried a hub-signed ``System::"eval"`` / ``"canary"`` token, which the Gateway
interceptor passed without asking the policy engine, and no user token, so COA answered
under its service identity: a member holding ``eval.run`` could write the questions of a
dataset and have any agent they see call tools the policies forbid THEM, and read data COA
never granted THEM. Now a replay acts as the person who started it:

* **the principal token** names that person — ``p`` = the user, exactly as their own chat
  turn's, ``ch`` = ``eval`` (a run's or an optimiser's replay) or ``canary`` (a canary's
  traffic), ``sid`` = the job id (one policy session per job), audience = the tested agent
  and its declared A2A peers. The interceptor decides it like any user's call; its decision
  line says which channel and which job (``replay_job``).
* **the COA token** is that person's own — traded from one of their live console sign-ins
  (``coa_delegation.for_replay``; the one place a kept refresh token is traded stays
  ``coa_delegation.user_token``), for a target that can reach COA — and it rides INSIDE
  the principal token, sealed for the gateway's interceptor (contract amendment 18;
  ``principal_mint.with_coa``). The worker, and whoever else can read the job's file,
  holds a string it cannot open; the interceptor writes the token onto the agent's calls
  of the COA target. A target that reads data through COA on a gateway WITHOUT an
  interceptor is not replayed (``evaluation.replay_coa_interceptor_missing``): the token
  is never written to the file in the clear.

Both are short-lived (15 minutes; a BYOC target's principal token 5) and scoped by what the
verifiers check: the principal token to this workspace, environment and agent; the COA
token to the person. The job's credential is ONE file, ``s3://<artifacts>/evaluations/
<job_id>/tokens.json`` (schema ``…/3``: the principal token, or ``ended``), which only the
hub role writes and only the evaluation worker's role reads:

* ``prepare`` (before the job is dispatched) decides what the job's turns need
  (``spec["replay_identity"] = {"principal", "coa"}``), issues both, writes the file and
  the ``eval_token_files`` row (the claim set and the flags — never a token), and records
  every session the job will send turns in as the initiator's
  (``services/replay_sessions.py``: what the replay says is read by that person and an
  administrator, like a conversation they opened). **Anything
  that cannot be issued refuses the job** (``ReplayRefused``): no initiator, an initiator
  who may not act (gone, disabled, expired, no longer granted the workspace), no signature
  to be had, no COA token of that person. There is no token-less replay and no fallback to
  a system principal or to COA's service identity.
* ``tick`` (every poll of the job's watcher — 15 s for a run, 20 s for an optimiser's job,
  a canary's own poll) asks EVERY time whether the job may still be sent as its initiator
  (``standing``: one ledger read) and re-issues both parts once the file is ``refresh_s``
  old — the principal token with every claim as it was (``principal_token.renewed_claims``:
  the same policy session, the same person and role). The credential ENDS — the file is
  replaced by ``{"ended": {code, message}}`` and nothing is issued again — when the
  initiator may not act any more (gone, disabled, expired, another role or name, no longer
  granted the environment, or without the permission the replay was started with:
  ``eval.run``, a canary's ``agents.deploy``), when their last sign-in is over and the
  target needs COA, and when the tested agent was redeployed under the job and now needs a
  part the job was not issued (it gained a tool of the COA target, or its Gateway got a
  policy engine: those turns would name nobody at COA). The worker reads
  the file before EVERY turn (``strands_eval/principal_tokens.JobTokens.parts``: one
  object read, beside the cancel marker it already reads), so the turn after the file
  says ``ended`` is not sent. **How long a replay goes on after its initiator may not
  act: one watcher poll, plus the turn that was already in flight** (whose tool calls
  the token it started with covers until that token expires, 15 minutes at most) — and at
  most ``CONFIRM_GRACE_S`` more while the worker cannot read the bucket. A job that needs
  no part has a row too and is watched the same way (its file exists only once ended).
* ``discard`` / ``discard_jobs`` (terminal state, a stop, the watcher's ``finally``) and
  ``sweep_on_startup`` (an owner no watcher will poll again) delete the file — every
  version — and the row.

The credential does not depend on the initiator's browser being open: the principal token
is the hub's own signature. The COA token does depend on that person still having a sign-in
at the identity provider — it cannot be made without one, and keeping a copy of their
refresh token for the job would be a key to everything they may do, not to this job.

Bearer material: never logged (lines name the job and a code), never copied into results /
artefacts / spans; the bucket's ``EvalTokensReadersOnly`` Deny keeps every reader but the
eval worker and the hub role out. Signing goes through the hub signer behind the eval
path's failure circuit (``principal_mint.PATH_EVAL``, a KMS failure here never
makes an interactive turn token-less).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.secret_mask import clip
from app.models.ledger import Agent
from app.models.policy import EvalTokenFile
from app.policy import contracts
from app.services import coa_delegation, principal_mint, principal_token, replay_sessions
from app.services.policy_entities import Principal
from app.services.strands_eval import principal_tokens as worker_side
from app.services.strands_eval import replay_partition

logger = logging.getLogger("launchpad.policy")

SCHEMA = worker_side.SCHEMA
SPEC_FLAG = worker_side.SPEC_FLAG
# 4: the initiator's COA token is sealed into the job's principal token (contract amendment
# 18); a job issued by a release that wrote it into the file is not re-issued
ROW_VERSION = 4
OWNER_EVAL_RUN = "eval_run"
OWNER_CANARY = "canary"
OWNER_OPTIMIZE = "optimize"
CHANNEL_EVAL = "eval"
CHANNEL_CANARY = "canary"
CHANNELS = (CHANNEL_EVAL, CHANNEL_CANARY)

CODE_UNKNOWN = "evaluation.replay_initiator_unknown"
CODE_INACTIVE = "evaluation.replay_initiator_inactive"
CODE_UNAVAILABLE = worker_side.CODE_UNAVAILABLE
CODE_SUPERSEDED = "evaluation.replay_interrupted_by_upgrade"
CODE_UNPLANNED = "evaluation.replay_sessions_unplanned"
CODE_TARGET_CHANGED = "evaluation.replay_target_changed"

# the member permission a replay is started with, by the kind of thing that owns the job:
# while the job runs its initiator must keep it (an administrator holds every permission)
OWNER_PERMISSIONS = {OWNER_EVAL_RUN: "eval.run", OWNER_OPTIMIZE: "eval.run",
                     OWNER_CANARY: "agents.deploy"}


class ReplayRefused(AppError):
    """A replay that cannot be sent as its initiator. 409: nothing about the request is
    malformed — the job is refused as things stand, and the message says what to do."""

    def __init__(self, code: str, message: str, *, permanent: bool = True):
        super().__init__(code, message, status_code=409)
        # False: nothing is wrong with the job — what it needs could not be had just now
        self.permanent = permanent

    def __str__(self) -> str:
        # what a thread that only records `str(exc)` writes on its row: the code with it
        return f"{self.code}: {self.message}"


@dataclass(frozen=True)
class Initiator:
    """The person a replay acts as: who they were when they started it. Always derived on
    the server from the caller's session — no request model, job field or dataset names
    one. ``user_id`` is ``None`` for the built-in administrator (and the local operator
    while sign-in is off), who has no ``users`` row and no identity at the provider."""

    username: str
    role: str
    user_id: str | None = None

    @classmethod
    def of_identity(cls, identity: Any) -> Initiator:
        return cls(username=str(identity.username), role=str(identity.role),
                   user_id=getattr(identity, "user_id", None) or None)

    @classmethod
    def of_request(cls, request: Any) -> Initiator:
        from app.routers.auth import require_identity

        return cls.of_identity(require_identity(request))

    def token_principal(self) -> principal_token.TokenPrincipal:
        return principal_token.TokenPrincipal.user(
            self.username, role=self.role, user_id=self.user_id)

    def principal(self) -> Principal:
        """The policy principal a console session of the same person is."""
        return Principal.from_identity(self)


def tokens_key(job_id: str) -> str:
    return contracts.EVAL_TOKENS_KEY.format(job_id=job_id)


def refresh_s(method: str | None) -> int:
    """How old a file may get before the watcher rewrites it: I9's 300 s, and at most half a
    token's lifetime (a BYOC target's tokens live 300 s, D4)."""
    return min(int(contracts.EVAL_TOKENS_REFRESH_S), principal_token.ttl_for(method) // 2)


def runtime_user_id(agent_id: str, initiator: Initiator | None) -> str:
    """``runtimeUserId`` of a replay's turns: ``<agent>__<the initiator's user name>`` — the
    shape a person's ``/v1`` call and the console's test invoke send, so the workload token
    the Runtime injects is that person's on this agent and nobody shares one id. Not the
    bare user name a Chat turn sends: the third-party authorisations a person completed in
    Chat are bound to that one, and a replay nobody watches never spends them."""
    from app.services.memory_backend import scoped_actor

    if initiator is None or not initiator.username:
        raise ReplayRefused(
            CODE_UNKNOWN,
            "a replay is sent as the person who starts it, and this one names nobody")
    return scoped_actor(agent_id, initiator.username)


def _bucket(ws: Any) -> str:
    return str((ws.resources or {}).get("artifacts_bucket") or "")


def _entitled(db: Any, who: dict[str, Any], workspace_id: str, *,
              permission: str | None = None) -> bool:
    """Whether the person a job's token names may, right now, act in ``workspace_id`` as
    what the token says: the account exists, is active and unexpired, has the same role and
    — a member — is still granted the workspace and still holds ``permission`` (the one the
    replay was started with; taking ``eval.run`` away stops what that person
    has running). The built-in administrator has no row and nothing to have changed."""
    from sqlalchemy import select

    from app.models.ledger import User, UserWorkspace
    from app.services import users as users_service

    if who.get("kind") != "user":
        return False  # a system principal is nobody: never issued, never re-issued
    user_id = who.get("user_id")
    if not user_id:
        return who.get("role") == "admin"
    user = db.get(User, user_id)
    if (user is None or users_service.account_state(user) != users_service.STATUS_ACTIVE
            or user.role != who.get("role") or user.username != who.get("id")):
        return False
    if user.role == "admin":
        return True
    if permission and not users_service.effective_permissions(user).get(permission):
        return False
    return db.execute(select(UserWorkspace.workspace_id).where(
        UserWorkspace.user_id == user.id,
        UserWorkspace.workspace_id == workspace_id)).first() is not None


def _inactive() -> ReplayRefused:
    return ReplayRefused(
        CODE_INACTIVE,
        "the person who started this replay may not act any more (the account is gone, "
        "disabled or expired, its role changed, it is no longer granted this environment, "
        "or it lost the permission the replay was started with) — a replay is only ever "
        "sent as that person")


def _sign(claims: dict[str, Any], job_id: str) -> str:
    """The job's principal token. Behind the eval path's failure circuit for the workspace
: an open circuit signs nothing without a KMS call, a Sign failure here
    opens only that circuit. Raises ``PrincipalTokenUnavailable``."""
    try:
        return principal_mint._sign(claims, path=principal_mint.PATH_EVAL)
    except principal_token.PrincipalTokenUnavailable as exc:
        logger.warning("policy: replay job %s — no principal token (%s)", job_id, exc.code)
        raise


def _write(ws: Any, job_id: str, now: datetime, *, token: str | None = None,
           ended: tuple[str, str] | None = None) -> None:
    """The job's credential file: the hub's principal token (which carries the initiator's
    COA token SEALED for the gateway's interceptor, where the tested agent reads data
    through COA) or the word that it ended. Never a COA token in the clear
    (every evaluation worker of the environment can read this prefix)."""
    body: dict[str, Any] = {
        "schema": SCHEMA, "job_id": job_id,
        "written_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z")}
    if ended is not None:
        body["ended"] = {"code": ended[0], "message": clip(ended[1], 400)}
    else:
        if token:
            body["token"] = token
    # one PutObject replaces the object atomically; the bucket default encrypts it (SSE-S3)
    ws.client("s3").put_object(
        Bucket=_bucket(ws), Key=tokens_key(job_id), ContentType="application/json",
        Body=json.dumps(body, separators=(",", ":")).encode("utf-8"))


def _delete_object(ws: Any, job_id: str) -> None:
    """Delete the file AND its noncurrent versions (the artifacts bucket is versioned: a plain
    DELETE would leave every earlier tokens.json behind a delete marker)."""
    s3 = ws.client("s3")
    bucket, key = _bucket(ws), tokens_key(job_id)
    lister = getattr(s3, "list_object_versions", None)
    if lister is None:
        s3.delete_object(Bucket=bucket, Key=key)
        return
    page = lister(Bucket=bucket, Prefix=key)
    versions = [v for kind in ("Versions", "DeleteMarkers") for v in page.get(kind) or []
                if v.get("Key") == key]
    for version in versions:
        s3.delete_object(Bucket=bucket, Key=key, VersionId=version["VersionId"])
    if not versions:
        s3.delete_object(Bucket=bucket, Key=key)


def _coa(agent: Agent, initiator: Principal, ws: Any,
         job_id: str) -> coa_delegation.Delegation | None:
    try:
        return coa_delegation.for_replay(agent, initiator, workspace=ws, job_id=job_id)
    except coa_delegation.ReplayRefused as exc:
        raise ReplayRefused(exc.code, exc.message, permanent=exc.permanent) from None


def _no_carrier() -> ReplayRefused:
    """The tested agent reads data through COA and its turns carry no principal token (the
    platform switch is off): there is nothing to seal the initiator's token into."""
    return ReplayRefused(
        coa_delegation.REPLAY_NO_INTERCEPTOR,
        "this agent reads data through COA as the person who starts the replay, and that "
        "person's token travels sealed inside the token the Gateway's interceptor reads — "
        "which this environment does not issue (the policy interceptor is switched off)")


def _with_coa(claims: dict[str, Any],
              delegation: coa_delegation.Delegation | None) -> dict[str, Any]:
    """``claims`` as the job's token is signed: with the initiator's COA token sealed in,
    where the tested agent reads data through COA. A token that could not be sealed — the
    gateway's seal key cannot be had, or the sealed token does not fit — is a refusal of
    the replay: a person's own turn goes on with the reason in the claim and has its COA
    calls refused at the gateway, but a replay whose every data call is refused would be
    scored as if the agent had answered."""
    out = principal_mint.with_coa(claims, delegation)
    if delegation is None:
        return out
    coa = out.get("coa") or {}
    if "v" in coa:
        return out
    why = str(coa.get("why") or coa_delegation.REASON_SEAL_UNAVAILABLE)
    too_large = why == coa_delegation.REASON_TOKEN_TOO_LARGE
    raise ReplayRefused(
        coa_delegation.REPLAY_UNAVAILABLE,
        "the COA access token of the person who started the replay could not be sealed "
        f"for the Gateway's interceptor ({why}) — " + (
            "the token is too large to travel that way (the person is in very many "
            "groups); tell an administrator" if too_large else
            "the gateway's seal key cannot be read right now; try again shortly, and tell "
            "an administrator if it stays"), permanent=too_large)


def require_sendable(agent: Agent, ws: Any, initiator: Initiator | None) -> None:
    """Asked by every entrance that starts a replay, before it records anything: what can be
    told without a signature or the identity provider — somebody starts it, that person may
    act in the agent's environment, and (an agent that reaches COA) their identity can be
    carried there at all. Raises :class:`ReplayRefused` (409) for the request to answer.
    ``prepare`` asks again when the job is dispatched, and then issues."""
    if initiator is None or not initiator.username:
        raise ReplayRefused(
            CODE_UNKNOWN,
            "a replay is sent as the person who starts it, and this one names nobody")
    db = SessionLocal()
    try:
        entitled = _entitled(db, initiator.token_principal().claim(), agent.workspace_id)
    finally:
        db.close()
    if not entitled:
        raise _inactive()
    refusal = coa_delegation.replay_refusal(agent, initiator.principal(), workspace=ws)
    if refusal is not None:
        raise ReplayRefused(refusal.code, refusal.message)


def describe(agent: Agent, ws: Any, initiator: Initiator | None) -> dict[str, Any]:
    """What a person is told BEFORE they start a replay of ``agent`` (the console asks it
    for its notice): whether it can be sent as them at all and why not, which parts its
    turns will carry, and — for an agent that reads data through COA — until when their
    sign-in lasts, because the replay stops sending when it ends. Reads the ledger and the
    settings only: nothing is signed, nothing is asked of the identity provider."""
    refusal: ReplayRefused | None = None
    try:
        require_sendable(agent, ws, initiator)
    except ReplayRefused as exc:
        refusal = exc
    needs_coa = coa_delegation.reaches_coa(agent, ws)
    until = coa_delegation.sign_in_lasts_until(initiator.user_id) if (
        needs_coa and initiator is not None) else None
    if refusal is None and needs_coa and until is None:
        # told now instead of when the job is dispatched: no live sign-in to trade
        refusal = ReplayRefused(
            coa_delegation.REPLAY_SIGN_IN,
            "this agent reads data through COA as the person who starts the replay, and "
            "you have no sign-in at the identity provider that can be used for it — sign "
            "in again, then start it")
    return {
        "agent_id": agent.id,
        "initiator": initiator.username if initiator is not None else None,
        "sendable": refusal is None,
        "refusal": None if refusal is None else {"code": refusal.code,
                                                 "message": refusal.message},
        "needs": worker_side.marker(principal=principal_mint.carrier_on(agent),
                                    coa=needs_coa),
        # the COA half lasts as long as the initiator's sign-in does (at most the console
        # session's eight hours; signing out ends it at once)
        "sign_in_expires_at": until,
    }


def prepare(ws: Any, agent: Agent, job: Any, *, initiator: Initiator | None, channel: str,
            owner_kind: str, owner_id: str) -> dict[str, bool] | None:
    """Before a job that sends turns to ``agent`` is dispatched: decide what its turns must
    carry, issue it as ``initiator`` and mark the spec. Returns the marker (``None`` for a
    job that sends no turn — nothing is touched). Raises :class:`ReplayRefused` when the
    job cannot be sent as its initiator; an S3 write failure propagates (the job must not
    run blind). The job is NOT dispatched after either."""
    if channel not in CHANNELS:
        raise ValueError(f"a replay is minted on {CHANNELS}, not {channel!r}")
    if not replay_partition.sends_turns(job.job_type, job.spec):
        return None
    if initiator is None or not initiator.username:
        raise ReplayRefused(
            CODE_UNKNOWN,
            "a replay is sent as the person who starts it, and this one names nobody")
    try:
        # the sessions the turns are sent in: recorded for the initiator below, before the
        # job can run — what a replay says is that person's to read (`replay_sessions`)
        sessions = replay_sessions.planned_sessions(job.job_type, job.spec)
    except replay_sessions.UnplannedReplay as exc:
        raise AppError(CODE_UNPLANNED, str(exc), {"job_id": job.job_id},
                       status_code=500) from exc
    who = initiator.token_principal()
    db = SessionLocal()
    try:
        if not _entitled(db, who.claim(), agent.workspace_id,
                         permission=OWNER_PERMISSIONS.get(owner_kind)):
            raise _inactive()
    finally:
        db.close()
    needs_principal = principal_mint.carrier_on(agent)
    needs_coa = coa_delegation.reaches_coa(agent, ws)
    claims: dict[str, Any] | None = None
    token: str | None = None
    delegation: coa_delegation.Delegation | None = None
    if (needs_principal or needs_coa) and not _bucket(ws):
        raise ReplayRefused(
            CODE_UNAVAILABLE,
            "this environment has no artifacts bucket to hand the replay's credential to "
            "the evaluation worker through")
    if needs_coa:
        # the initiator's COA token first: it is sealed into the principal token below
        delegation = _coa(agent, initiator.principal(), ws, job.job_id)
        needs_coa = delegation is not None
        if needs_coa and not needs_principal:
            raise _no_carrier()
    if needs_principal:
        try:
            claims = principal_mint.claims_for_agent(
                agent, who, session_id=job.job_id, channel=channel)
            token = _sign(_with_coa(claims, delegation),
                          job.job_id) if claims is not None else None
        except principal_token.PrincipalTokenUnavailable as exc:
            raise ReplayRefused(
                CODE_UNAVAILABLE,
                "the console cannot sign the token that tells the Gateway whose replay "
                f"this is ({exc.code}) — try again shortly; nothing was sent",
                permanent=False) from None
        if token is None:
            # the interceptor was switched off between the two reads: nothing decides by a
            # principal, so nothing is needed
            needs_principal = False
            if needs_coa:
                raise _no_carrier()
    now = datetime.now(UTC)
    if needs_principal:
        _write(ws, job.job_id, now, token=token)
    # the worker carries ONE thing, the principal token: the COA half is inside it. (The
    # ledger row keeps `needs_coa` — the hub's own word that a re-issue trades and seals a
    # COA token — and the claims WITHOUT the sealed value: never a token in the ledger.)
    marker = worker_side.marker(principal=needs_principal, coa=False)
    job.spec[SPEC_FLAG] = marker
    job.spec.pop(worker_side.RETIRED_SPEC_FLAG, None)
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job.job_id) or EvalTokenFile(job_id=job.job_id)
        row.workspace_id, row.owner_kind, row.owner_id = agent.workspace_id, owner_kind, owner_id
        row.agent_id, row.method, row.channel = agent.id, agent.method, channel
        row.principal, row.session_ids = who.claim(), []  # one token per job
        row.tsv = int((claims or {}).get("tsv") or 0)
        row.version, row.claims, row.needs_coa, row.ended = ROW_VERSION, claims, needs_coa, None
        row.written_at = now
        db.add(row)
        replay_sessions.record(
            db, workspace_id=agent.workspace_id, agent_id=agent.id, job_id=job.job_id,
            owner_kind=owner_kind, owner_id=owner_id, created_by=initiator.user_id,
            created_by_name=initiator.username,
            # … and the sessions its declared A2A peers run in when it calls them from those
            session_ids=[*sessions,
                         *replay_sessions.peer_session_ids(agent.spec, sessions)])
        db.commit()
    finally:
        db.close()
    return marker


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def end(ws: Any, job_id: str, code: str, message: str, *, now: datetime | None = None) -> None:
    """The job's credential is over before the job is: the file says so (the worker refuses
    every further turn with this reason) and the row remembers it, so nothing is issued for
    the job again. Idempotent."""
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is None or row.ended:
            return
        if _bucket(ws):
            # (no bucket: no worker reads anything of this environment — a job needs the
            # bucket to be handed out at all; the row still remembers)
            _write(ws, job_id, now or datetime.now(UTC), ended=(code, message))
        row.ended = code[:96]
        db.commit()
        logger.warning("policy: replay job %s — credential ended (%s)", job_id, code)
    finally:
        db.close()


def ended(job_ids: list[str]) -> dict[str, str]:
    """``{job_id: code}`` for the jobs among ``job_ids`` whose credential the hub ended
    before the job was over (``end``) — why a replay stopped part-way, for whoever settles
    what the job belongs to. Asked right after ``tick`` by the job's watcher: a finished
    job's row is deleted on the next one."""
    if not job_ids:
        return {}
    db = SessionLocal()
    try:
        rows = db.query(EvalTokenFile).filter(EvalTokenFile.job_id.in_(job_ids)).all()
        return {row.job_id: str(row.ended) for row in rows if row.ended}
    finally:
        db.close()


def standing(ws: Any, job_id: str, *, now: datetime | None = None) -> bool:
    """Asked on EVERY poll of a running job: may the job still be sent
    as its initiator, with the parts it was issued? ``True`` = yes (or nothing of this
    release to watch). Otherwise the credential is ENDED here and ``False`` comes back:

    * the initiator may not act any more (``_entitled``, with the permission the replay was
      started with) — not left to the next re-issue, which is up to ``refresh_s`` away;
    * the tested agent now needs a part the job was not issued: it was redeployed under
      the job and reaches COA where it did not, or its turns now carry a principal token.
      The job's remaining turns would name nobody there — COA refuses them one by one
      (it reads data only as the person a call is made for); the job is told once instead.

    Ledger and settings only: nothing is signed, nothing is asked of the provider."""
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is None or int(row.version or 0) != ROW_VERSION:
            return True  # not a job of this release: nothing here to watch
        if row.ended:
            return False
        entitled = _entitled(db, dict(row.principal or {}), row.workspace_id,
                             permission=OWNER_PERMISSIONS.get(str(row.owner_kind)))
        had_principal, had_coa = row.claims is not None, bool(row.needs_coa)
        agent = db.get(Agent, row.agent_id)
        if agent is not None:
            db.expunge(agent)
    finally:
        db.close()
    if not entitled:
        refusal = _inactive()
        end(ws, job_id, refusal.code, refusal.message, now=now)
        return False
    if agent is None:
        return True  # purged under the job: its turns fail on their own, nothing to carry
    gained = [part for part, had, needs in (
        ("a tool of the COA target", had_coa, coa_delegation.reaches_coa(agent, ws)),
        ("a policy engine on its Gateway", had_principal, principal_mint.carrier_on(agent)),
    ) if needs and not had]
    if gained:
        end(ws, job_id, CODE_TARGET_CHANGED,
            "the tested agent changed while this replay was running — it now has "
            f"{' and '.join(gained)}, which the replay was not started with; the remaining "
            "turns were not sent. Start it again", now=now)
        return False
    return True


def refresh(ws: Any, job_id: str, *, now: datetime | None = None) -> bool:
    """Re-issue the job's credential and rewrite the file: the principal token with every
    claim as it was (``jti`` / ``iat`` / ``exp`` new, ``sst`` = the first one's ``iat`` —
    the job stays one policy session of one person), the COA token traded again. ``True``
    when a fresh file was written. An initiator who may not act any more, or who has no
    sign-in left while the target needs COA, ENDS the credential (:func:`end`); a signature
    or a provider that cannot be had right now leaves the old file (its tokens expire on
    their own) and the next poll tries again. Asks ``standing`` first: nothing is re-issued
    for a job that may not be sent as its initiator any more, or whose target changed."""
    now = now or datetime.now(UTC)
    if not standing(ws, job_id, now=now):
        return False
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is None or row.ended or int(row.version or 0) != ROW_VERSION:
            return False
        claims = dict(row.claims) if row.claims else None
        needs_coa = bool(row.needs_coa)
        if claims is None and not needs_coa:
            return False
        who = dict(row.principal or {})
        entitled = _entitled(db, who, row.workspace_id,
                             permission=OWNER_PERMISSIONS.get(str(row.owner_kind)))
        agent = db.get(Agent, row.agent_id) if needs_coa else None
        if agent is not None:
            db.expunge(agent)
    finally:
        db.close()
    if not entitled:
        refusal = _inactive()
        end(ws, job_id, refusal.code, refusal.message, now=now)
        return False
    token: str | None = None
    delegation: coa_delegation.Delegation | None = None
    if needs_coa:
        initiator = Initiator(username=str(who.get("id") or ""), role=str(who.get("role") or ""),
                              user_id=who.get("user_id") or None)
        try:
            delegation = _coa(agent, initiator.principal(), ws,
                              job_id) if agent is not None else None
        except ReplayRefused as exc:
            if exc.permanent:
                end(ws, job_id, exc.code, exc.message, now=now)
            return False
        if delegation is None:
            # the target no longer reaches COA (its spec or the settings changed under the
            # job): what the turns were promised cannot be given
            end(ws, job_id, coa_delegation.REPLAY_UNSUPPORTED,
                "the tested agent no longer reaches COA the way it did when this replay "
                "was started — start it again", now=now)
            return False
    if claims is not None:
        try:
            # every claim as it was, a new window — and the COA token traded just now
            # sealed for the new token (a sealed value is bound to the token it is in)
            token = _sign(_with_coa(principal_token.renewed_claims(claims), delegation),
                          job_id)
        except principal_token.PrincipalTokenUnavailable:
            return False
        except ReplayRefused as exc:
            # the freshly traded token could not be sealed: the file keeps the token it
            # has (still good for what is left of its window) and the next poll tries
            # again — unless it can never fit
            if exc.permanent:
                end(ws, job_id, exc.code, exc.message, now=now)
            return False
    _write(ws, job_id, now, token=token)
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is not None:
            row.written_at = now
            db.commit()
    finally:
        db.close()
    return True


def discard(ws: Any, job_id: str) -> None:
    """Delete the job's file and row (terminal state). Idempotent; a failed delete keeps the
    row, so the next sweep tries again."""
    db = SessionLocal()
    try:
        row = db.get(EvalTokenFile, job_id)
        if row is None:
            return
        if (int(row.version or 0) == ROW_VERSION and row.claims is None
                and not row.needs_coa and not row.ended):
            # a job that needed neither part and was never ended: no file was written for it
            db.delete(row)
            db.commit()
            return
        try:
            _delete_object(ws, job_id)
        except Exception as exc:  # noqa: BLE001 — the tokens expire within 900 s anyway
            logger.warning("policy: replay credential of job %s not deleted (%s)", job_id,
                           type(exc).__name__)
            return
        db.delete(row)
        db.commit()
    finally:
        db.close()


def discard_jobs(ws: Any, job_ids: list[str]) -> None:
    db = SessionLocal()
    try:
        known = [r[0] for r in db.query(EvalTokenFile.job_id)
                 .filter(EvalTokenFile.job_id.in_(job_ids)).all()] if job_ids else []
    finally:
        db.close()
    for job_id in known:
        discard(ws, job_id)


def tick(ws: Any, jobs: list[tuple[str, bool]], *, now: datetime | None = None) -> None:
    """One watcher poll: ``jobs`` = ``[(job_id, finished)]``. A finished job's file is
    deleted; a running one is asked whether it may still be sent as its initiator
    (``standing`` — every poll) and its credential is re-issued once it is ``refresh_s``
    old. Never raises — a failed check or refresh is retried on the next poll, and the
    worker holds the old credential until it expires (and then refuses the turn)."""
    if not jobs:
        return
    db = SessionLocal()
    try:
        rows = {r.job_id: (r.written_at, r.method) for r in db.query(EvalTokenFile)
                .filter(EvalTokenFile.job_id.in_([j for j, _ in jobs])).all()}
    finally:
        db.close()
    if not rows:
        return
    now = now or datetime.now(UTC)
    for job_id, finished in jobs:
        if job_id not in rows:
            continue
        try:
            if finished:
                discard(ws, job_id)
                continue
            written_at, method = rows[job_id]
            due = (now - _aware(written_at)).total_seconds() >= refresh_s(method)
            # every poll: may it still be sent as its initiator; when due: re-issue as well
            (refresh if due else standing)(ws, job_id, now=now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("policy: replay credential of job %s not refreshed (%s)", job_id,
                           type(exc).__name__)


def issued_by_this_release(job_ids: list[str]) -> bool:
    """Whether every one of ``job_ids`` was prepared by a hub that sends a replay as its
    initiator (a ``version`` 3 row). A job without one was dispatched before the rule — it
    carries a system token or none, and nothing here can make its turns somebody's."""
    if not job_ids:
        return False
    db = SessionLocal()
    try:
        found = {r[0] for r in db.query(EvalTokenFile.job_id).filter(
            EvalTokenFile.job_id.in_(job_ids), EvalTokenFile.version == ROW_VERSION).all()}
    finally:
        db.close()
    return found == set(job_ids)


def sweep_on_startup(*, owner_terminal: Any,
                     cancel: Callable[[Any, str], None] | None = None) -> list[str]:
    """At hub start: delete every file whose owner will not be watched again —
    ``owner_terminal(owner_kind, owner_id) -> bool`` (a canary's traffic and an optimiser's
    job are never resumed; an eval run is resumed by ``reconcile_run`` unless it is
    terminal) — and every file a hub before the initiator rule wrote, whoever owns it.
    ``cancel(workspace, job_id)`` is asked for each such job first: a worker nobody
    re-issues a credential for has nothing left to send. Returns the job ids deleted."""
    from app.services.workspace import context_for_workspace

    db = SessionLocal()
    try:
        rows = [(r.job_id, r.workspace_id, r.owner_kind, r.owner_id, int(r.version or 0))
                for r in db.query(EvalTokenFile).all()]
    finally:
        db.close()
    swept: list[str] = []
    for job_id, workspace_id, owner_kind, owner_id, version in rows:
        try:
            if version == ROW_VERSION and not owner_terminal(owner_kind, owner_id):
                continue
            ws = context_for_workspace(workspace_id)
            if cancel is not None:
                try:
                    cancel(ws, job_id)
                except Exception as exc:  # noqa: BLE001 — best effort; the file goes anyway
                    logger.warning("policy: replay job %s not cancelled at startup (%s)",
                                   job_id, type(exc).__name__)
            discard(ws, job_id)
            swept.append(job_id)
        except Exception as exc:  # noqa: BLE001 — a vanished workspace keeps its row
            logger.warning("policy: replay credential of job %s not swept (%s)", job_id,
                           type(exc).__name__)
    return swept
