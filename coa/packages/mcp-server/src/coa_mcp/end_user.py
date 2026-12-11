# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The end user of a call on a service runtime (see ``coa_mcp.service_mode``).

The service identity is the credential of the channel: it decides who may call, and the
kill switch, the limits, the option allow-list and the namespace pin stay with it. It
is not an identity that reads data: every tool call says **for whom** it is made, by
carrying that user's access token in the MCP request's ``params._meta``:

* ``coa/user-token`` - the access token the calling application obtained for the user
  at the shared identity provider (audience ``coa-mcp-delegated``) - encrypted for this
  runtime (``coa_mcp.sealed_token``: an envelope only this runtime's role can have KMS
  decrypt) or, until the service identity's control item says ``sealed``, as it is;
* ``coa/caller-ref`` - what the calling application says about its own side of the
  call: the agent, the conversation, the turn, the entrance, and whom it believes the
  turn is for.

``_meta`` is whatever the calling side put there (a key the calling gateway's
interceptor does not remove reaches the container unchanged), so the carrier proves
nothing. This module verifies the token itself - signature, algorithm, issuer,
audience, authorized party, lifetime, required claims - asks the identity provider
whether it is still good (the account not disabled, the session not ended), and only
then lets the call run as that user. The rules:

* no ``coa/user-token`` key: the call is refused (``coa.identity.no_user``). There is no
  fallback to the service principal (such a call
  would run with whatever the service principal had been granted, which would let anybody who could
  reach the calling gateway read it). What the caller states about why it has no user
  (``noUserReason``) chooses the sentence it is told and is written to the audit line;
  no value of it lets a call through;
* a key that does not hold a valid token: the call is refused - an envelope that does not
  open (not for this agent, past its time, not decrypted by this runtime's key) included,
  and a clear token once the control item takes sealed ones only;
* a valid token: the call runs with that user's grants, inside the pin.

Contract with the calling side: ``docs/cn/interfaces/mcp-service-identity.md`` section 3a.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog
from coa_common.auth import (
    DelegatedTokenPolicy,
    TokenAuthorizer,
    TokenRejectedError,
    build_token_authorizer,
    resolve_oidc_ca_bundle,
    verify_delegated_token,
)

from . import sealed_token
from .service_mode import ServiceConfig, ServiceRefusal, entry_tls_context, no_redirect_opener

logger = structlog.get_logger(__name__)

USER_TOKEN_META_KEY = "coa/user-token"
CALLER_REF_META_KEY = "coa/caller-ref"

# Longer than any access token of the bundled identity provider (about 1,100 characters): refused unparsed.
MAX_TOKEN_CHARS = 8192
# How long "the identity provider says this token is good" is believed.
ACTIVE_CACHE_S = 60.0
_ACTIVE_CACHE_ENTRIES = 1024
# Short: the request is made while the call holds one of the instance's few places.
_USERINFO_TIMEOUT_S = 5
_HTTP_OK = 200
_HTTP_UNAUTHORIZED = 401

# What the caller is shown: ``coa.identity.<code>`` is the stable part the calling
# application matches on; the sentence after it is for a person.
CODE_PREFIX = "coa.identity."
_MESSAGES = {
    "user_token_malformed": ("token_malformed", "the user token is not a token"),
    "user_token_invalid": ("token_invalid", "the user token could not be verified"),
    "user_token_expired": ("token_expired", "the user token has expired"),
    "user_token_audience": ("token_audience", "the user token was not issued for this endpoint"),
    "user_token_claims": ("token_claims", "the user token lacks what this endpoint requires"),
    "user_inactive": ("user_inactive", "the user's sign-in is no longer valid"),
    "user_check_unavailable": ("unavailable", "the user's identity cannot be confirmed right now"),
    "caller_ref_mismatch": ("caller_ref_mismatch", "the call names another user than its token"),
    # A token sealed for this runtime (coa_mcp.sealed_token). The caller is shown the codes it
    # already knows; the audit reason says which check it was.
    "user_token_not_sealed": ("token_malformed", "the user token is not sealed for this endpoint"),
    "user_token_sealed_malformed": ("token_malformed", "the sealed user token is not one this endpoint knows"),
    "user_token_sealed_expired": ("token_expired", "the sealed user token has expired"),
    "user_token_sealed_binding": ("caller_ref_mismatch", "the sealed user token was made for another agent or user"),
    "user_token_sealed_invalid": ("token_invalid", "the sealed user token could not be opened"),
    "user_token_sealed_unavailable": ("unavailable", "the sealed user token cannot be opened right now"),
}

# How the token of an accepted call arrived, for the audit line.
TOKEN_FORM_SEALED = "sealed"
TOKEN_FORM_CLEAR = "clear"
NOT_AUTHORIZED_CODE = f"{CODE_PREFIX}not_authorized"
NO_USER_CODE = f"{CODE_PREFIX}no_user"

# A call without ``coa/user-token``: the audit reason, and what the caller is told —
# ``coa.identity.no_user: no data was read (reason: <word>). <sentences>``. The word is the
# reason the calling side stated for having no user, when it is one of the words below
# (anything else is ``not_stated``; what the caller wrote is never repeated). That reason is
# self-reported: it picks the sentences, it is logged, and that is all it does.
#
# The sentences are read twice. The calling agent's model retells them to the person who
# asked — so each says what happened, whether asking again helps and who can change it
# ("this call names no user" alone is retold as "try again in an authorised session").
# And the Launchpad console finds a sentence in its own language by
# the word, which therefore comes first (the console keeps 256 characters of a tool's
# result). Launchpad's Gateway interceptor refuses the same call with the same words
# (``policy/interceptor/core.py`` ``COA_REASON_SENTENCES``).
NO_USER_REASON = "user_token_missing"
NO_USER_REASON_NOT_STATED = "not_stated"
_NOT_AGAIN = "Asking again will not help"
_NO_USER_HINTS = {
    "builtin_admin": "The built-in administrator is not a person the identity provider knows, and data is read "
    f"only as a person. {_NOT_AGAIN}: sign in with a personal account and ask there.",
    "unsupported_runtime": "The way this agent is published cannot carry the identity of the person asking, so "
    "it reads no data for anyone. Asking again or opening another conversation will not help: the agent's "
    "owner has to publish it from a platform template, as a Harness agent or as a Strands agent.",
    "interceptor_missing": "This environment's gateway does not have its interceptor attached, and a person's "
    "identity reaches the data service only through it, so agents here read no data for anyone. "
    f"{_NOT_AGAIN}: tell an administrator, who attaches it with the deployment tool.",
    "token_unavailable": "The identity provider could not be reached for this person's token just now. Ask "
    "again in a few minutes.",
    "provider_unsupported": "This environment's identity provider cannot issue the token the data service "
    f"needs, so agents here read no data. {_NOT_AGAIN}: tell an administrator.",
    "agent_to_agent": "This agent was called by another agent, and an agent called by another agent reads no "
    f"data for that agent's user. {_NOT_AGAIN}: put the question to the agent that has the data tools directly.",
    "system_task": "This call was made for nobody, and data is read only as a person.",
    NO_USER_REASON_NOT_STATED: "The call did not carry the identity of the person it is made for. If asking "
    "again in a few minutes does not help, tell the agent's owner or an administrator.",
}

# The library's rejection codes as this endpoint's audit reasons.
_REJECTION_REASONS = {
    "malformed": "user_token_malformed",
    "invalid": "user_token_invalid",
    "expired": "user_token_expired",
    "audience": "user_token_audience",
    "claims": "user_token_claims",
}

_REF_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_REF_TURN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_REF_TURN_MAX = 1_000_000
_NO_USER_REASON = re.compile(r"[a-z][a-z0-9_]{0,31}")
_REF_ENTRY = re.compile(r"[a-z][a-z0-9_]{0,31}")


def identity_refusal(reason: str) -> ServiceRefusal:
    """The refusal for ``reason``, with the stable code in the text the caller sees."""
    code, sentence = _MESSAGES[reason]
    return ServiceRefusal(reason, f"{CODE_PREFIX}{code}: {sentence}")


def no_user_refusal(stated: str | None = None) -> ServiceRefusal:
    """The refusal of a call that carries no user token. ``stated`` is the caller's own reason, if any.

    Only a word and sentences from ``_NO_USER_HINTS`` are ever sent back: what the caller wrote is never
    echoed, and a reason this endpoint does not know reads as ``not_stated``.
    """
    reason = stated if stated in _NO_USER_HINTS else NO_USER_REASON_NOT_STATED
    return ServiceRefusal(
        NO_USER_REASON, f"{NO_USER_CODE}: no data was read (reason: {reason}). {_NO_USER_HINTS[reason]}"
    )


@dataclass(frozen=True)
class CallerRef:
    """The calling application's own reference for a call. Self-reported.

    ``agent_id``, ``session_id`` and ``turn`` are labels for the audit line and the
    query trace record; ``entry`` (which entrance of the calling application the turn
    came through: ``console``, ``api``, ``replay``) is a label for the audit line. No
    decision reads them. ``user_sub`` is whom the calling side believes the turn is for:
    it must equal the token's subject, and it can only ever cause a refusal.
    ``no_user_reason`` says why a call carries no token; such a call is refused whatever
    it says.
    """

    agent_id: str | None = None
    session_id: str | None = None
    turn: str | int | None = None
    user_sub: str | None = None
    no_user_reason: str | None = None
    entry: str | None = None

    def labels(self) -> dict[str, Any] | None:
        """The display fields as serve stores them (``callerRef`` of a query), or ``None`` when there is none."""
        ref = {"agentId": self.agent_id, "sessionId": self.session_id, "turn": self.turn}
        kept = {name: value for name, value in ref.items() if value is not None}
        return kept or None


def caller_ref_of(raw: Any) -> CallerRef:
    """The caller reference in ``raw``. Never raises: what is not as documented is left out."""
    if not isinstance(raw, Mapping):
        return CallerRef()

    def text(name: str, pattern: re.Pattern[str]) -> str | None:
        value = raw.get(name)
        return value if isinstance(value, str) and pattern.fullmatch(value) else None

    turn: str | int | None = text("turn", _REF_TURN)
    raw_turn = raw.get("turn")
    if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) and 0 <= raw_turn <= _REF_TURN_MAX:
        turn = raw_turn
    user_sub = raw.get("userSub")
    return CallerRef(
        agent_id=text("agentId", _REF_ID),
        session_id=text("sessionId", _REF_ID),
        turn=turn,
        # Compared, never stored or logged: kept as sent, so that anything but the exact subject differs.
        user_sub=user_sub if isinstance(user_sub, str) else None,
        no_user_reason=text("noUserReason", _NO_USER_REASON),
        entry=text("entry", _REF_ENTRY),
    )


def request_meta(ctx: Any) -> Mapping[str, Any]:
    """The ``params._meta`` of the MCP request behind ``ctx``; empty when the request has none.

    The MCP library hands a tool the request's ``_meta`` as a model that keeps unknown
    keys as extras. An absent ``_meta``, an empty one and one without our keys are the
    same thing here (a gateway interceptor that removes ``_meta`` leaves an empty object).
    """
    try:
        meta = ctx.request_context.meta
    except (AttributeError, ValueError, LookupError):
        return {}
    if isinstance(meta, Mapping):
        return meta
    extra = getattr(meta, "model_extra", None)
    return extra if isinstance(extra, Mapping) else {}


# ── The verified user ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class EndUser:
    """A user whose token this runtime verified for the call in hand."""

    sub: str
    email: str
    groups: tuple[str, ...]
    authorized_party: str
    # The token itself, forwarded to serve, which verifies it again. Never logged.
    token: str = field(repr=False)
    claims: Mapping[str, Any] = field(repr=False, default_factory=dict)


@dataclass(frozen=True)
class CallIdentity:
    """For whom a call on a service runtime is carried out: always a verified user."""

    user: EndUser
    caller_ref: CallerRef
    # How this call's token arrived: ``sealed`` (an envelope this runtime had KMS decrypt) or
    # ``clear``. Of THIS call - the verifier is shared by every call and remembers nothing of one.
    token_form: str = TOKEN_FORM_CLEAR

    @property
    def kind(self) -> str:
        """``user``, for the audit line."""
        return "user"


# The identity of the tool call being served by this task. Set by the service tool
# around the stock tool; the stock tool's helpers read it instead of the request.
current_call_identity: contextvars.ContextVar[CallIdentity | None] = contextvars.ContextVar(
    "coa_mcp_call_identity", default=None
)


class EndUserVerifier:
    """Decides for whom a call is carried out, from the request's ``_meta``.

    The token is verified offline with the shared library against the issuer's keys, then
    confirmed with the identity provider's ``userinfo`` endpoint, which answers 401 once
    the account is disabled or the session it was issued in has ended. A confirmation is
    remembered for ``ACTIVE_CACHE_S`` (never past the token's ``exp``), so a disabled
    user is cut off within that time instead of at the end of the token's life. A token
    past its ``exp`` but inside the verifier's clock tolerance is not confirmed again:
    the identity provider would only say "expired".

    Fail-closed throughout: a call without a token is refused, and so are keys that
    cannot be fetched and a ``userinfo`` request that cannot be made or answers anything
    but 200 or 401 (``user_check_unavailable``). Nothing turns a call into one of the
    service principal.
    """

    def __init__(
        self,
        config: ServiceConfig,
        *,
        authorizer: TokenAuthorizer | None = None,
        ssm_client: Any | None = None,
        opener_factory: Callable[[Any], Any] | None = None,
        clock: Callable[[], float] = time.time,
        token_opener: Callable[[bytes, Mapping[str, str]], bytes] | None = None,
    ) -> None:
        """Nothing is fetched here; ``authorizer``, the client, the openers and the clock exist for tests."""
        self._config = config
        # How a sealed token is decrypted: KMS, with the keys of the configuration and no other.
        self._token_opener = token_opener or sealed_token.KmsOpener(lambda: self._config.user_token_keys)
        self._policy = DelegatedTokenPolicy(
            audience=config.user_audience, authorized_parties=frozenset(config.user_authorized_parties)
        )
        self._authorizer = authorizer
        self._ssm_client = ssm_client
        self._opener_factory = opener_factory or no_redirect_opener
        self._clock = clock
        self._lock = threading.Lock()
        # digest of a token -> until when the identity provider's "good" is believed.
        self._active: dict[str, float] = {}

    def _verifier(self) -> TokenAuthorizer:
        with self._lock:
            if self._authorizer is None:
                self._authorizer = build_token_authorizer(
                    issuer=self._config.user_issuer,
                    # The delegated audience and no other: a token for the web app or for a
                    # service identity is not a user's delegation to this endpoint.
                    client_id=[self._config.user_audience],
                    jwks_uri=self._config.user_jwks_uri,
                    group_claim_name=os.environ.get("GROUP_CLAIM_NAME", "groups"),
                    ca_bundle=resolve_oidc_ca_bundle(),
                )
            return self._authorizer

    def identify(self, meta: Mapping[str, Any], *, sealed_only: bool = False) -> CallIdentity:
        """The identity of a call with this ``_meta``, or :class:`ServiceRefusal`.

        ``sealed_only`` is what the control item this call read says (``ServiceControl``): a
        clear token is then refused unread. A sealed one is opened first - the agent it was
        made for, its time, KMS - and what comes out goes through every check a clear token
        goes through; nothing is skipped for having been sealed.
        """
        caller_ref = caller_ref_of(meta.get(CALLER_REF_META_KEY))
        if USER_TOKEN_META_KEY not in meta:
            # Nobody is named: refused, whatever the caller states about why.
            logger.warning("end_user_token_missing", stated=caller_ref.no_user_reason or NO_USER_REASON_NOT_STATED)
            raise no_user_refusal(caller_ref.no_user_reason)
        token = meta[USER_TOKEN_META_KEY]
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS or token != token.strip():
            raise identity_refusal("user_token_malformed")
        sealed_context: dict[str, str] | None = None
        if sealed_token.is_sealed(token):
            try:
                token, sealed_context = sealed_token.open_sealed(
                    token, decrypt=self._token_opener, now=self._clock(), agent_id=caller_ref.agent_id
                )
            except sealed_token.SealedTokenError as exc:
                logger.warning("end_user_sealed_token_rejected", reason=exc.reason)
                raise identity_refusal(exc.reason) from None
        elif sealed_only:
            logger.warning("end_user_sealed_token_rejected", reason="user_token_not_sealed")
            raise identity_refusal("user_token_not_sealed")
        try:
            claims = verify_delegated_token(self._verifier(), token, self._policy)
        except TokenRejectedError as exc:
            logger.warning("end_user_token_rejected", reason=exc.reason)
            raise identity_refusal(_REJECTION_REASONS.get(exc.reason, "user_token_invalid")) from None
        except Exception as exc:
            # The issuer's keys could not be fetched, or the verifier is misconfigured. The
            # cause can name hosts and paths of the deployment: its type goes to the log.
            logger.error("end_user_token_unverifiable", error_type=type(exc).__name__)
            raise identity_refusal("user_check_unavailable") from None
        subject = str(claims["sub"])
        if caller_ref.user_sub != subject:
            logger.warning("end_user_caller_ref_mismatch", stated=caller_ref.user_sub is not None)
            raise identity_refusal("caller_ref_mismatch")
        if sealed_context is not None and sealed_context["lp:sub"] != sealed_token.subject_digest(subject):
            # The calling console sealed one person's token under another person's digest.
            logger.warning("end_user_sealed_token_rejected", reason="user_token_sealed_binding")
            raise identity_refusal("user_token_sealed_binding")
        self._confirm_active(token, subject, float(claims["exp"]))
        groups = self._verifier().extract_groups(claims)
        return CallIdentity(
            user=EndUser(
                sub=subject,
                email=str(claims["email"]),
                groups=tuple(groups),
                authorized_party=str(claims["azp"]),
                token=token,
                claims=claims,
            ),
            caller_ref=caller_ref,
            token_form=TOKEN_FORM_CLEAR if sealed_context is None else TOKEN_FORM_SEALED,
        )

    def _confirm_active(self, token: str, subject: str, expires_at: float) -> None:
        now = self._clock()
        if now >= expires_at:
            return
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            if now < self._active.get(digest, 0.0):
                return
        self._ask_identity_provider(token, subject)
        with self._lock:
            if len(self._active) >= _ACTIVE_CACHE_ENTRIES:
                self._active = {key: until for key, until in self._active.items() if until > now}
                if len(self._active) >= _ACTIVE_CACHE_ENTRIES:
                    self._active.clear()
            self._active[digest] = min(now + ACTIVE_CACHE_S, expires_at)

    def _ask_identity_provider(self, token: str, subject: str) -> None:
        """Return when ``userinfo`` answers 200 for ``subject``; refuse otherwise."""
        request = urllib.request.Request(  # noqa: S310 - https only, checked in load_service_config
            self._config.userinfo_url,
            method="GET",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            opener = self._opener_factory(entry_tls_context(self._ssm_client, self._config.ca_parameter))
            with opener.open(request, timeout=_USERINFO_TIMEOUT_S) as response:
                status = response.status
                document = json.loads(response.read()) if status == _HTTP_OK else None
        except urllib.error.HTTPError as exc:
            if exc.code == _HTTP_UNAUTHORIZED:
                # The identity provider no longer stands behind this token: the account was
                # disabled, or the session it was issued in has ended.
                logger.warning("end_user_inactive")
                raise identity_refusal("user_inactive") from None
            logger.error("end_user_check_failed", status=exc.code)
            raise identity_refusal("user_check_unavailable") from None
        except Exception as exc:
            logger.error("end_user_check_failed", error_type=type(exc).__name__)
            raise identity_refusal("user_check_unavailable") from None
        if not isinstance(document, dict) or document.get("sub") != subject:
            logger.error("end_user_check_failed", status=status, subject_matches=False)
            raise identity_refusal("user_check_unavailable")
