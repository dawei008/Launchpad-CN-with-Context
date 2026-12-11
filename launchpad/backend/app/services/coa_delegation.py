"""The signed-in user's identity on an Agent's calls to COA.

Contract: ``docs/cn/interfaces/coa-delegation.md``.
COA's dedicated MCP service sits behind one Gateway target (``Settings.coa_gateway_target``,
tools ``<target>___<tool>``). A turn started by a signed-in console user carries

* ``params._meta["coa/user-token"]`` — a 15-minute access token of that user, audience
  ``coa-mcp-delegated``, which COA verifies itself and authorizes exactly as it authorizes
  the same person in its own web application;
* ``params._meta["coa/caller-ref"]`` — ``{agentId, sessionId, turn}`` for COA's audit rows
  and trace history, ``userSub`` (who the hub says the turn is for — COA refuses a token of
  somebody else) and, on a call without a token, ``noUserReason``.

**Where the token comes from.** The provider's client registration already puts the
audience into ``launchpad-web``'s access tokens and limits them to 900 seconds; token
exchange is switched off there. So the grant is the refresh grant: the refresh token of the
sign-in is kept server-side (``oidc_sessions.refresh_token``, encrypted with a key derived
from the session secret) and traded ONCE PER TURN, right before the turn's Runtime call, for
a fresh access token — a turn never starts on a partly used one, and the refresh token the
provider hands back replaces the stored one.

**Where the token goes.** ONE path: SEALED into the principal token of the turn
(``Delegation.claim``), for the interceptor of the turn's gateway, which opens it and writes
the two keys onto the call. No runtime ever holds it, and the hub hands it to nothing
else: never the Runtime request body, a ``_meta`` the hub writes, a tool argument, the
prompt, an environment variable, a ledger row or a log line (``coa_delegation/test_guard.py``).
The path exists where the gateway's interceptor is verified attached
(``coa_seal.for_workspace``). **On a gateway without it nobody reads data**: no token is
traded at all (``Delegation`` refuses to be built with one), and the turn carries only the
caller reference with the reason ``interceptor_missing`` — in ``payload["launchpad"]["coa"]``
of the ``InvokeAgentRuntime`` call, which a runtime rendered with the principal carrier
(``templates/principal_carrier.py.tmpl``) puts into ``_meta["coa/caller-ref"]`` of its calls
of the COA target, so COA's refusal says why.

**A turn longer than its token.** The runtime cannot ask the hub for anything, so the hub
pushes (``services/turn_credentials.py``): while the turn's Runtime call is open the
principal token is renewed before it expires — the refresh token traded again, the fresh
token sealed into the renewed principal token (``Delegation.refreshed``,
``principal_mint.renewable``) — and the SAME runtime session is invoked with
``payload["launchpad"]["renew"] = {turn, principal}``. The carrier swaps the token of that
running turn and starts none. A renewal the provider refuses ends the account's sessions as
at the start of a turn; the running turn keeps its old token, which COA stops accepting
within a minute (its own check with the provider).

**A person's ``/v1`` call.** A call that carries an access credential
(``services/api_access.py``) is that person's turn like a console turn, with one difference:
the token is traded for the CREDENTIAL's own refresh token (``Principal.credential`` names
it), never for a console sign-in of the same account — the credential is the sign-in the
program was given, and it must stop working when it ends whatever else the person has open.
A refusal of the provider ends that credential (401 ``auth.sign_in_again``) and leaves the
account's console sessions alone. ``coa/caller-ref`` says which entrance a turn came
through (``entry``: ``console`` | ``api``; display only).

**A replay the platform runs** — an evaluation run's scenarios, a canary's traffic, an
optimiser's rollouts — is its INITIATOR's turn: ``for_replay``
trades one of that person's live console sign-ins for the token the worker's turns carry,
again whenever the job's credential is re-issued (``services/eval_tokens.py``), and where
no token of that person can be had the replay is REFUSED (``ReplayRefused``) — an agent
that can reach COA is never replayed under the service identity, whatever the reason a
person's own turn would give for having no user (below).

**No user, or no token** (coa-delegation.md §4, ``noUserReason``): scheduled work
and every other call without a principal (``system_task``), the built-in
administrator (``builtin_admin``), an agent calling for nobody (``agent_to_agent``), a
gateway whose interceptor is not attached (``interceptor_missing``), a runtime that cannot
carry the principal token (``unsupported_runtime``, see ``_served``), a provider that cannot
be reached (``token_unavailable``) and a token that cannot be sealed for the gateway
(``seal_unavailable``, ``token_too_large``).
**COA refuses such a call** (``coa.identity.no_user``): there is no fallback to its
service identity, which would read whatever the data
domain's owner had granted that identity, for anybody who could reach the agent. The turn
itself is still sent: the agent answers, and its call of a COA tool comes back as the tool's
error, whose text says which of these it was. The reason stated here is what picks that
sentence and what COA's audit line records; it decides nothing. Where an interceptor is
attached to the Gateway it refuses the same call first (``policy/interceptor/core.py`` step
0: a call of the COA target is a person's, with that person's token, or it is not sent).

**A provider that REFUSES** (``invalid_grant``: the person was disabled, or every provider
session the console knows of is over) is not "no user": the turn is refused before any
Runtime call (401 ``auth.sign_in_again``), the account's console sessions end — as they do
when the provider's logout notification arrives — and the directory check for that account
runs at once (``services/idp_directory.py``).
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import OidcSession, User
from app.services import identity_provider, oidc

logger = logging.getLogger("launchpad.coa_delegation")

# coa-delegation.md §1: COA reads two `_meta` keys on `tools/call`. The hub writes this one,
# and only on a gateway without its interceptor; `coa/user-token` is written by the
# interceptor alone (`policy/interceptor/core.with_user_token`), never by the hub
META_CALLER_KEY = "coa/caller-ref"
# where the caller reference of a turn on a gateway WITHOUT its interceptor rides in the
# Runtime request body: payload["launchpad"]["coa"] — a reference and a reason, never a token
PAYLOAD_KEY = "coa"
TOOL_SEPARATOR = "___"
# coa-delegation.md §3: `agentId` of the console's own Gateway calls ("try a tool")
HUB_AGENT_ID = "hub"

ENTRY_CONSOLE = "console"
ENTRY_API = "api"
ENTRY_REPLAY = "replay"

REASON_SYSTEM_TASK = "system_task"
REASON_BUILTIN_ADMIN = "builtin_admin"
REASON_AGENT_TO_AGENT = "agent_to_agent"
REASON_UNSUPPORTED_RUNTIME = "unsupported_runtime"
# the gateway's interceptor is not (verified) attached: nothing would open a sealed token
# there, so none is traded and nobody reads data through this gateway until an
# administrator attaches it (`scripts/attach-interceptor.sh`)
REASON_INTERCEPTOR_MISSING = "interceptor_missing"
REASON_TOKEN_UNAVAILABLE = "token_unavailable"
# the identity provider's adapter has no way to issue a token for COA's dedicated service
# (`identity_provider.Capabilities.delegated_token`): the call goes without a user
REASON_PROVIDER_UNSUPPORTED = "provider_unsupported"
# contract amendment 18: the gateway's seal key could not be had, or the sealed token would
# not fit the principal token — the call is refused, with this reason; the token is never
# sent another way
REASON_SEAL_UNAVAILABLE = "seal_unavailable"
REASON_TOKEN_TOO_LARGE = "token_too_large"

CODE_SIGN_IN_AGAIN = "auth.sign_in_again"
CODE_MISCONFIGURED = "coa.delegation_misconfigured"
CODE_PROVIDER_UNSUPPORTED = "auth.provider_unsupported"


@dataclass(frozen=True)
class Delegation:
    """What one turn carries to the COA target. ``token`` never appears in a ``repr``, and
    there is none without a ``seal``: the one place the token goes is the principal token,
    sealed (``claim``) — a delegation that would hold it for anything else is not built."""

    caller: dict[str, Any]
    tools: str  # the tool-name prefix of the COA target, `<target>___`
    gateway: str  # the Gateway URL of the turn's COA calls
    token: str | None = field(default=None, repr=False)
    # for the renewal of a long turn: whose token it is, which kept sign-in it is traded
    # from (an access credential's id; None = the account's console sign-ins) and how
    # long the provider gave it
    user_id: str | None = None
    credential: str | None = None
    expires_in: int = 0
    # contract amendment 18: the gateway of this turn has its interceptor attached. The
    # token is sealed into the principal token (``claim``) and the interceptor alone opens
    # it. ``None``: no interceptor on the gateway — no token, a reason
    # (``interceptor_missing``) and the caller reference (``reference`` / ``meta``).
    seal: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.token and self.seal is None:
            raise ValueError("a person's COA token is held only to be sealed for a gateway's "
                             "interceptor: this gateway has none")

    @property
    def sealed(self) -> bool:
        return self.seal is not None

    def reference(self) -> dict[str, Any] | None:
        """The value of ``payload["launchpad"]["coa"]``: on a gateway WITHOUT its
        interceptor, where to send the caller reference (which names the reason nobody
        reads data there) — never a token. ``None`` where the interceptor is attached: it
        writes the reference itself and discards what a runtime sends."""
        if self.sealed:
            return None
        return {"tools": self.tools, "gateway": self.gateway, "caller": dict(self.caller)}

    def meta(self) -> dict[str, Any]:
        """The ``_meta`` entry of one ``tools/call`` of the hub's own Gateway client: the
        caller reference on a gateway without its interceptor (as ``reference``; never a
        token), nothing where it is attached."""
        if self.sealed:
            return {}
        return {META_CALLER_KEY: dict(self.caller)}

    def claim(self, claims: Mapping[str, Any]) -> dict[str, Any] | None:
        """The ``coa`` claim of the principal token made of ``claims`` (a PERSON's token
        only): the user's token sealed for exactly these claims with the person's subject
        as the ledger holds it and the display fields of the caller reference — or the
        reason there is no token to seal (also on a gateway whose interceptor the ledger
        does not know: should one be in the request path all the same, its refusal names
        the reason). ``None`` for a token that names nobody (a system principal reads no
        data)."""
        from app.services import coa_seal

        if (claims.get("p") or {}).get("kind") != "user":
            return None
        if not self.token or not self.sealed:
            return coa_seal.reason_claim(str(
                self.caller.get("noUserReason")
                or (REASON_TOKEN_UNAVAILABLE if self.sealed else REASON_INTERCEPTOR_MISSING)))
        try:
            return coa_seal.sealed_claim(dict(claims), token=self.token,
                                         sub=str(self.caller.get("userSub") or ""),
                                         ref=self.caller, key=self.seal.key(),
                                         data_key=getattr(self.seal, "data_key", None),
                                         data_key_required=bool(getattr(
                                             self.seal, "data_key_required", False)))
        except coa_seal.SealUnavailable as exc:
            logger.error("coa delegation: the person's token cannot be sealed for gateway "
                         "%s (%s)", self.seal.gateway_id, exc.code)
            # a token too long for KMS to encrypt is a token too large; everything else —
            # no seal key, KMS not answering or answering for another key — is "cannot
            # be sealed now". Neither hands the token on unsealed
            return coa_seal.reason_claim(
                REASON_TOKEN_TOO_LARGE if exc.code == REASON_TOKEN_TOO_LARGE
                else REASON_SEAL_UNAVAILABLE)

    def refreshed(self) -> Delegation:
        """A turn that outlives its 15 minutes: this delegation with a token
        traded now (the refresh grant again, for the same account). Raises ``user_token``'s
        refusals — the provider turned the person away; a provider that cannot be asked
        leaves a delegation without a token (``token_unavailable``)."""
        if not self.token or not self.user_id:
            return self
        granted = user_token(str(self.user_id), credential=self.credential)
        if granted is None:
            caller = {k: v for k, v in self.caller.items() if k != "userSub"}
            caller["noUserReason"] = REASON_TOKEN_UNAVAILABLE
            return replace(self, token=None, caller=caller, expires_in=0)
        return replace(self, token=granted.token, expires_in=granted.expires_in)


# ── the COA target ───────────────────────────────────────────────────────────


def tool_prefix(settings: Settings | None = None) -> str:
    """``<target>___`` — the names of the COA target's tools start with it; '' = no target."""
    target = (settings or get_settings()).coa_gateway_target
    return f"{target}{TOOL_SEPARATOR}" if target else ""


def is_coa_tool(name: Any, settings: Settings | None = None) -> bool:
    prefix = tool_prefix(settings)
    return bool(prefix) and isinstance(name, str) and name.startswith(prefix)


def declares_coa_tools(spec: Mapping[str, Any] | None, settings: Settings | None = None) -> bool:
    """Whether the stored spec lets the agent load a tool of the COA target: a ``gateway``
    ref's declared ``config.tools`` (exact names or fnmatch patterns), or — without them —
    the ref's own ``<name>___*`` (the rule of ``gateway_support.gateway_tool_patterns``)."""
    prefix = tool_prefix(settings)
    if not prefix:
        return False
    for tool in (spec or {}).get("tools") or []:
        if not isinstance(tool, Mapping) or tool.get("type") != "gateway":
            continue
        config = tool.get("config") if isinstance(tool.get("config"), Mapping) else {}
        declared = config.get("tools")
        patterns = declared if isinstance(declared, list) else \
            [f"{tool.get('name')}{TOOL_SEPARATOR}*"]
        for pattern in patterns:
            if isinstance(pattern, str) and (
                    pattern.startswith(prefix) or fnmatch.fnmatchcase(prefix + "x", pattern)):
                return True
    return False


# ── the refresh token at rest ────────────────────────────────────────────────


def _cipher(settings: Settings) -> Fernet:
    """Its own key, derived from the session secret under its own label: a copy of the
    ledger without ``data/session_secret`` holds no usable refresh token, and rotating the
    secret (which signs everybody out) forgets them all."""
    from app.routers.auth import session_secret  # lazy: routers import services

    material = f"agentcore-launchpad-coa-refresh:{session_secret(settings)}"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material.encode("utf-8")).digest()))


def seal(refresh_token: str | None, settings: Settings | None = None) -> str | None:
    """The stored form of a sign-in's refresh token (None stays None)."""
    if not refresh_token:
        return None
    return _cipher(settings or get_settings()).encrypt(
        refresh_token.encode("utf-8")).decode("ascii")


def unseal(sealed: str | None, settings: Settings | None = None) -> str | None:
    """The refresh token of a stored value; None when it was not sealed with this key."""
    if not sealed:
        return None
    try:
        return _cipher(settings or get_settings()).decrypt(sealed.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError):
        return None


# ── the user's token ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class UserToken:
    token: str = field(repr=False)
    subject: str
    expires_in: int
    # the row key of the sign-in (or `/v1` credential) whose refresh token it was traded
    # for: a caller that keeps the token keeps it no longer than that sign-in is kept
    # (`sign_in_kept`). Empty = not known, never to be kept.
    sign_in: str = ""


def _unverified_claims(token: str) -> dict[str, Any]:
    """The claims of an access token, read without trust: COA verifies the token; the hub
    only checks that the provider answered for the account, and the audience, it asked for."""
    try:
        segment = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (IndexError, ValueError, UnicodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _audiences(claims: Mapping[str, Any]) -> list[str]:
    audience = claims.get("aud")
    if isinstance(audience, str):
        return [audience]
    return [a for a in audience if isinstance(a, str)] if isinstance(audience, list) else []


def _sessions(user_id: str) -> tuple[str | None, list[tuple[str, str]]]:
    """``(the account's provider subject, [(row key, sealed refresh token)] newest first)``
    of the account's live sign-ins — read in one short transaction (the provider is asked
    afterwards, never while the ledger is held)."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user is None or not user.idp_subject:
            return None, []
        rows = db.execute(
            select(OidcSession.handle_hash, OidcSession.refresh_token)
            .where(OidcSession.user_id == user_id,
                   OidcSession.expires_at > datetime.now(UTC),
                   OidcSession.refresh_token.is_not(None))
            .order_by(OidcSession.created_at.desc())
        ).all()
        return user.idp_subject, [(row[0], row[1]) for row in rows]
    finally:
        db.close()


def sign_in_kept(user_id: str, handle_hash: str, db: Session | None = None) -> bool:
    """Whether the console sign-in a token was traded from (`UserToken.sign_in`) is still
    one of the account's that a token could be traded from NOW — the same reading as
    `_sessions`: the row is there, is the account's, has not run out and still keeps a
    refresh token.

    Every way a sign-in stops counting ends in one of two writes — the row is deleted
    (`users.forget_kept`: sign-out, ended sessions, a disabled or deleted account, a lapsed
    sign-in, an account that ran out) or its refresh token is dropped (`_store`: the
    provider refused it) — and both are followed by nothing the provider still honours. So
    a token kept in memory is asked this before every use instead of being told by each of
    those callers: one that is added later cannot forget to. (The key of a `/v1`
    credential is no console sign-in: False.)"""
    if not handle_hash:
        return False
    session = db or SessionLocal()
    try:
        return session.scalar(
            select(OidcSession.handle_hash)
            .where(OidcSession.handle_hash == handle_hash,
                   OidcSession.user_id == user_id,
                   OidcSession.expires_at > datetime.now(UTC),
                   OidcSession.refresh_token.is_not(None))
        ) is not None
    finally:
        if db is None:
            session.close()


def _store(handle_hash: str, sealed: str | None) -> None:
    """Replace (or, with None, forget) one sign-in's refresh token."""
    db = SessionLocal()
    try:
        row = db.get(OidcSession, handle_hash)
        if row is not None:
            row.refresh_token = sealed
            db.commit()
    finally:
        db.close()


def _turned_away(user_id: str, settings: Settings, *, person: bool) -> AppError:
    """No token of this account could be had, and not because of an outage: refuse the
    turn and ask the directory about the person now.

    ``person``: the provider refused a sign-in in words that are about the person's
    session (ended there, signed out, the account disabled — and anything the adapter
    cannot place): the account's console sessions end, and its ``/v1`` access credentials
    with them — what the provider's logout notification does. Otherwise only single
    tokens ran out at the provider (a sign-in past the provider's own maximum, or none
    left to ask with): those are forgotten and nothing else ends — the person signs in
    again for a new one; the other sign-ins and every credential are untouched."""
    from app.services import idp_directory
    from app.services import users as users_service

    if person:
        db = SessionLocal()
        try:
            user = db.get(User, user_id)
            if user is not None and user.idp_issuer and user.idp_subject:
                users_service.end_sessions_for_identity(db, user.idp_issuer, user.idp_subject)
        finally:
            db.close()
    idp_directory.reconcile_in_background(user_id, settings)
    return AppError(
        CODE_SIGN_IN_AGAIN,
        "Your sign-in at the identity provider has ended — sign in again to continue",
        status_code=401,
    )


class UnexpectedAudience(AppError):
    """503 ``coa.delegation_misconfigured``: the provider's token is not for the audience
    asked for. Carries what the token says it was granted (scope names, no secret), so a
    caller can tell a sign-in that predates its scope from a broken client registration."""

    def __init__(self, granted_scopes: frozenset[str]):
        super().__init__(
            CODE_MISCONFIGURED,
            "The console cannot obtain your COA access token: the identity provider "
            "issued it for an unexpected audience — tell an administrator",
            status_code=503,
        )
        self.granted_scopes = granted_scopes


class ProviderUnsupported(AppError):
    """503 ``auth.provider_unsupported``: the identity provider's adapter cannot issue a
    token of the signed-in user for this purpose. Callers ask ``supported`` first; this is
    what the others get."""

    def __init__(self, purpose: str):
        super().__init__(
            CODE_PROVIDER_UNSUPPORTED,
            f"The identity provider cannot issue a {purpose} token for the signed-in user",
            status_code=503,
        )


def supported(purpose: str, settings: Settings | None = None) -> bool:
    """Whether the provider's adapter can issue the user a token for ``purpose``."""
    current = settings or get_settings()
    return identity_provider.current(current).audience_request(purpose, current) is not None


def user_token(user_id: str, settings: Settings | None = None, *,
               purpose: str = identity_provider.PURPOSE_DELEGATED,
               credential: str | None = None) -> UserToken | None:
    """A fresh access token of the account for ``purpose`` — the audience COA's dedicated
    service accepts on an Agent's call (the default), or the one COA's entry accepts for
    the data pages — traded for the refresh token of one of its live sign-ins (newest
    first). How to ask, and which audience the answer must name (exactly it, plus the ones
    the adapter says may accompany it: a token that never leaves the console's own host may
    be accepted by a less powerful verifier as well), is the provider's adapter's
    (``identity_provider.IdentityProvider.audience_request``).
    ``None`` = the provider could not be asked (outage). Raises 401 ``auth.sign_in_again``
    when the provider refused every sign-in the console knows of (or there is none to ask
    with), 503 ``coa.delegation_misconfigured`` when it refused this console's client or
    answered with a token for another audience, 503 ``auth.provider_unsupported`` when the
    adapter has no such token. Never logs or returns a refresh token.

    ``credential`` names a ``/v1`` access credential (``services/api_access.py``): the
    token is then traded for THAT credential's kept refresh token and nothing else — a
    credential the provider refuses is over (it is deleted; 401 ``auth.sign_in_again``)
    even while the same person has a console session, and the console sessions stay.

    The one place the console obtains a token of the signed-in user for another service."""
    current = settings or get_settings()
    request = identity_provider.current(current).audience_request(purpose, current)
    if request is None:
        raise ProviderUnsupported(purpose)
    scope, audience, accompanying = request.scope, request.audience, request.accompanying
    if credential is None:
        subject, sessions = _sessions(user_id)
        store = _store
    else:
        from app.services import api_access  # lazy: it seals with this module's key

        subject, sessions = api_access.kept_token(credential)
        store = api_access.store_token
    person = False  # the provider said something about the person's session
    for handle_hash, sealed in sessions:
        refresh_token = unseal(sealed, current)
        if refresh_token is None:  # sealed under another session secret: unusable for good
            store(handle_hash, None)
            continue
        try:
            grant = oidc.refresh_access_token(current, refresh_token, scope=scope)
        except oidc.RefreshRefused as refusal:
            store(handle_hash, None)  # that token is of no use any more
            person = person or not refusal.lapsed
            continue
        except oidc.RefreshUnavailable as exc:
            logger.warning("coa delegation: the identity provider cannot be asked (%s)", exc)
            return None
        except oidc.RefreshMisconfigured as exc:
            logger.error("coa delegation: the identity provider refused this console's "
                         "client (%s)", exc)
            raise AppError(
                CODE_MISCONFIGURED,
                "The console cannot obtain your COA access token: the identity provider "
                "refused the console's client — tell an administrator",
                status_code=503,
            ) from None
        claims = _unverified_claims(grant.access_token)
        if claims.get("sub") != subject:
            # never hand COA a token the provider issued for somebody else
            logger.error("coa delegation: the provider's token is not this account's — "
                         "the sign-in's refresh token is dropped")
            store(handle_hash, None)
            person = True  # nothing this console can place: the cautious reading
            continue
        named = _audiences(claims)
        if audience not in named or set(named) - {audience} - accompanying:
            # a token another verifier accepts too, or one this service will refuse: a
            # change of the provider's client registration, not the user's doing
            logger.error("coa delegation: the provider's token names %d audience(s), not "
                         "exactly %s — the console's client registration changed",
                         len(named), audience)
            granted = claims.get("scope")
            raise UnexpectedAudience(
                frozenset(granted.split()) if isinstance(granted, str) else frozenset()
            )
        if credential is not None:
            # every trade is also the credential's keep-alive: the provider forgets a
            # refresh token some hours after it issued it — and its answer restates the
            # person's groups, which are heard as at a sign-in (an account the group no
            # longer names is a member again and this credential is over; a token and a
            # directory that disagree refuse the turn, `auth.oidc_misconfigured`)
            if not api_access.renewed(handle_hash, grant, refresh_token, current):
                raise api_access.provider_refused(credential, current)
        elif grant.refresh_token and grant.refresh_token != refresh_token:
            store(handle_hash, seal(grant.refresh_token, current))
        return UserToken(token=grant.access_token, subject=subject or "",
                         expires_in=grant.expires_in, sign_in=handle_hash)
    if credential is not None:
        from app.services import api_access

        raise api_access.provider_refused(credential, current)
    raise _turned_away(user_id, current, person=person)


# ── one turn ─────────────────────────────────────────────────────────────────


def _served(agent: Any) -> bool:
    """Whether a person's token can be sealed for a turn of this agent: every runtime whose
    entrypoint is the platform's own and renders the principal carrier — the self-built
    Harness and the plain ``zip_runtime`` template — because all it carries is the principal
    token, which it cannot read. Converted bundles, BYOC and A2A agents are not among them."""
    from app.services import principal_mint

    return principal_mint.carrier_on(agent) and principal_mint.turn_renewable(agent)


def no_user_reason(principal: Any | None, *, served: bool = True,
                   sealed: bool) -> str | None:
    """Why this caller has no user token — or None when it is a provider account whose
    token is to be fetched. ``sealed``: the gateway's interceptor is attached; without it
    no person's token is fetched, whoever asks and whatever the runtime (the reason that
    names what an administrator can change comes before the ones about the caller)."""
    kind = getattr(principal, "kind", None)
    if principal is None or kind == "system":
        return REASON_SYSTEM_TASK
    if kind != "user":
        return REASON_AGENT_TO_AGENT
    if not sealed:
        return REASON_INTERCEPTOR_MISSING
    if not (getattr(principal, "attrs", None) or {}).get("user_id"):
        return REASON_BUILTIN_ADMIN  # config-driven, not in the provider
    return None if served else REASON_UNSUPPORTED_RUNTIME


def entry_of(principal: Any | None) -> str | None:
    """Which entrance a caller came through, for ``coa/caller-ref`` (display
    only): ``api`` for the public ``/v1`` API, ``console`` for a console session."""
    kind = getattr(principal, "kind", None)
    if getattr(principal, "credential", None):
        # a chat channel's turn names the channel's kind (`feishu`); display only
        return getattr(principal, "channel", None) or ENTRY_API
    return ENTRY_CONSOLE if kind == "user" else None


def _resolve(caller: dict[str, Any], principal: Any | None, *, served: bool, sealed: bool,
             settings: Settings) -> tuple[UserToken | None, str | None]:
    """Completes ``caller`` (``entry``; ``userSub`` or ``noUserReason``); returns ``(the
    user's token, the account it was fetched for)`` — ``(None, None)`` without one. The
    provider is asked for a token only when ``sealed``: there is nowhere else to put it."""
    entry = entry_of(principal)
    if entry:
        caller["entry"] = entry
    reason = no_user_reason(principal, served=served, sealed=sealed)
    if reason is None and not supported(identity_provider.PURPOSE_DELEGATED, settings):
        reason = REASON_PROVIDER_UNSUPPORTED
    if reason is None:
        user_id = str(principal.attrs["user_id"])
        granted = user_token(user_id, settings,
                             credential=getattr(principal, "credential", None))
        if granted is not None:
            caller["userSub"] = granted.subject
            return granted, user_id
        reason = REASON_TOKEN_UNAVAILABLE
    caller["noUserReason"] = reason
    return None, None


def _outcome(caller: Mapping[str, Any]) -> str:
    """What a log line says about a resolved caller reference: never a credential."""
    return str(caller.get("noUserReason") or "user token")


def for_turn(agent: Any, principal: Any | None, *, session_id: str,
             workspace: Any, turn: str | None = None) -> Delegation | None:
    """What this turn carries to the COA target, or ``None`` when the agent cannot reach it
    (no COA target configured, no COA tool in its spec, no Gateway in its workspace).

    ``session_id`` is the conversation as the caller knows it (never the derived runtime
    session); ``turn`` is the hub's id of this turn (its renewals name it; one is made up
    when none is given). Raises ``user_token``'s refusals — before any Runtime call."""
    settings = get_settings()
    if not declares_coa_tools(getattr(agent, "spec", None), settings):
        return None
    gateway = str((getattr(workspace, "resources", None) or {}).get("gateway_url") or "")
    if not gateway:
        return None
    from app.services import coa_seal

    caller: dict[str, Any] = {"agentId": agent.id, "sessionId": session_id,
                              "turn": turn or uuid.uuid4().hex}
    seal = coa_seal.for_workspace(workspace)
    granted, user_id = _resolve(caller, principal, served=_served(agent),
                                sealed=seal is not None, settings=settings)
    logger.info("coa delegation: agent %s session %s turn %s — %s (%s)", agent.id,
                session_id, caller["turn"], _outcome(caller),
                "sealed for the gateway" if seal is not None
                else "the gateway has no interceptor: nobody reads data through it")
    return Delegation(
        caller=caller, tools=tool_prefix(settings), gateway=gateway,
        token=granted.token if granted else None, user_id=user_id,
        credential=getattr(principal, "credential", None) if granted else None,
        expires_in=granted.expires_in if granted else 0, seal=seal)


def for_hub_call(tool_name: str, principal: Any | None, *,
                 workspace: Any = None) -> Delegation | None:
    """The console's own ``tools/call`` of a COA tool ("try a tool"): the console user's
    token, ``agentId: "hub"``. ``None`` for every other tool. The token is sealed into the
    hub's own principal token like an agent's (``Delegation.claim``) — one rule at the
    gateway, no exception for the hub — and on a gateway without its interceptor the call
    carries the caller reference and its reason only, like an agent's."""
    from app.services import coa_seal

    settings = get_settings()
    if not is_coa_tool(tool_name, settings):
        return None
    caller: dict[str, Any] = {"agentId": HUB_AGENT_ID, "turn": uuid.uuid4().hex}
    seal = coa_seal.for_workspace(workspace) if workspace is not None else None
    granted, _user_id = _resolve(caller, principal, served=True, sealed=seal is not None,
                                 settings=settings)
    logger.info("coa delegation: console call of %s turn %s — %s", tool_name, caller["turn"],
                _outcome(caller))
    return Delegation(caller=caller, tools=tool_prefix(settings), gateway="",
                      token=granted.token if granted else None, seal=seal)


# ── a replay, sent as the person who started it ──────────────────────────────

REPLAY_NO_IDENTITY = "evaluation.replay_coa_no_identity"
REPLAY_UNSUPPORTED = "evaluation.replay_coa_unsupported"
REPLAY_SIGN_IN = "evaluation.replay_coa_sign_in"
REPLAY_UNAVAILABLE = "evaluation.replay_coa_unavailable"
# contract amendment 18: a replay's credential is a file the evaluation workers read, so it
# never holds a person's COA token in the clear — the token is sealed into the principal
# token, which only an interceptor on the agent's gateway opens. No interceptor there: the
# replay of an agent that reads data through COA is refused.
REPLAY_NO_INTERCEPTOR = "evaluation.replay_coa_interceptor_missing"


class ReplayRefused(Exception):
    """A replay of an agent that can reach COA cannot carry its initiator's token.
    ``permanent``: nothing a later try of the same job changes (the person has no identity
    at the provider, the runtime cannot carry one, the person's sign-in is over); otherwise
    the provider could not be asked just now."""

    def __init__(self, code: str, message: str, *, permanent: bool) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.permanent = permanent


def reaches_coa(agent: Any, workspace: Any) -> bool:
    """Whether a turn of ``agent`` may call a tool of the COA target: a COA target is
    configured, the stored spec lets the agent load one of its tools, and the workspace has
    a Gateway to call it through (the conditions under which ``for_turn`` is not ``None``)."""
    if not declares_coa_tools(getattr(agent, "spec", None), get_settings()):
        return False
    return bool(str((getattr(workspace, "resources", None) or {}).get("gateway_url") or ""))


def replay_refusal(agent: Any, principal: Any | None, *, workspace: Any) -> ReplayRefused | None:
    """Why a replay of ``agent`` started by ``principal`` could never carry that person's
    token to COA — told from the ledger and the settings alone, without asking the provider
    — or ``None`` (the agent cannot reach COA, or a token may be asked for)."""
    from app.services import coa_seal

    settings = get_settings()
    if not reaches_coa(agent, workspace):
        return None
    seal = coa_seal.for_workspace(workspace)
    if seal is None:
        return ReplayRefused(
            REPLAY_NO_INTERCEPTOR,
            "this agent reads data through COA as the person who starts the replay, and "
            "that person's token is handed to the evaluation worker only sealed for the "
            "Gateway's interceptor — which is not attached to this environment's Gateway. "
            "An administrator attaches it (scripts/attach_policy_interceptor.py, or the "
            "upgrade's one-time step); then start the replay again", permanent=True)
    reason = no_user_reason(principal, served=_served(agent), sealed=True)
    if reason is None and not supported(identity_provider.PURPOSE_DELEGATED, settings):
        reason = REASON_PROVIDER_UNSUPPORTED
    if reason == REASON_BUILTIN_ADMIN:
        return ReplayRefused(
            REPLAY_NO_IDENTITY,
            "this agent reads data through COA, which authorises a person the identity "
            "provider knows; the built-in administrator is not one. Start the evaluation "
            "from an account that signs in at the identity provider", permanent=True)
    if reason is not None:
        return ReplayRefused(
            REPLAY_UNSUPPORTED,
            "this agent reads data through COA, but its runtime cannot carry the identity "
            f"of the person who starts a replay to COA ({reason}); a replay is never run "
            "under COA's service identity", permanent=True)
    return None


def sign_in_lasts_until(user_id: str | None) -> datetime | None:
    """When the latest of the account's live console sign-ins that can still be traded for
    a user token ends (UTC) — how long a replay of an agent that reads data through COA can
    go on for this person; ``None`` when there is none (the replay would be refused,
    ``evaluation.replay_coa_sign_in``). Read from the ledger; the provider is not asked."""
    if not user_id:
        return None
    db = SessionLocal()
    try:
        latest = db.execute(
            select(OidcSession.expires_at)
            .where(OidcSession.user_id == user_id,
                   OidcSession.expires_at > datetime.now(UTC),
                   OidcSession.refresh_token.is_not(None))
            .order_by(OidcSession.expires_at.desc()).limit(1)
        ).scalar()
    finally:
        db.close()
    if latest is None:
        return None
    return latest if latest.tzinfo else latest.replace(tzinfo=UTC)


def replay_turn(job_id: str) -> str:
    """``coa/caller-ref.turn`` of a replay's calls: names the job, so COA's audit line and
    trace history say which replay a call belonged to."""
    safe = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in job_id)
    return f"replay:{safe}"[:64]


def for_replay(agent: Any, principal: Any | None, *, workspace: Any,
               job_id: str = "") -> Delegation | None:
    """What every turn of one replay job carries to the COA target — the INITIATOR's token
    (``principal`` is theirs, ``policy_entities.Principal``), SEALED into the job's
    principal token (``Delegation.claim``; contract amendment 18: the job's credential file
    never holds it in the clear), with the caller reference COA is shown (``entry``
    ``replay``, ``turn`` naming the job) — or ``None`` when the agent cannot reach COA.

    Unlike ``for_turn`` there is no "no user": where a person's own turn would go to COA
    without a token and have its data calls refused there — the built-in
    administrator, a runtime that does not hold a turn's credentials per principal, an
    identity provider whose adapter issues no such token, a provider that cannot be reached
    — the replay is refused (:class:`ReplayRefused`). Called again for every re-issue of the
    job's credential: the token is traded from a sign-in that is alive THEN."""
    settings = get_settings()
    if not reaches_coa(agent, workspace):
        return None
    refusal = replay_refusal(agent, principal, workspace=workspace)
    if refusal is not None:
        raise refusal
    user_id = str(principal.attrs["user_id"])
    try:
        granted = user_token(user_id, settings)
    except AppError as exc:
        if exc.code == CODE_SIGN_IN_AGAIN:
            raise ReplayRefused(
                REPLAY_SIGN_IN,
                "this agent reads data through COA as the person who started the replay, "
                "and that person has no sign-in left at the identity provider (signed out, "
                "or the eight-hour console session ended). Sign in and start it again",
                permanent=True) from None
        raise ReplayRefused(
            REPLAY_UNAVAILABLE,
            "the console could not obtain the COA access token of the person who started "
            f"the replay ({exc.code}) — tell an administrator", permanent=True) from None
    if granted is None:
        raise ReplayRefused(
            REPLAY_UNAVAILABLE,
            "the identity provider cannot be reached, so the COA access token of the "
            "person who started the replay cannot be had right now", permanent=False)
    from app.services import coa_seal

    caller = {"agentId": agent.id, "userSub": granted.subject, "entry": ENTRY_REPLAY}
    if job_id:
        caller["turn"] = replay_turn(job_id)
    logger.info("coa delegation: replay of agent %s — user token, sealed for the gateway",
                agent.id)
    return Delegation(caller=caller, tools=tool_prefix(settings),
                      gateway=str(workspace.resources.get("gateway_url") or ""),
                      token=granted.token, user_id=user_id, expires_in=granted.expires_in,
                      seal=coa_seal.for_workspace(workspace))
