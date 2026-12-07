"""Verification of the caller's token before the entry spends its own AWS credentials on the caller's behalf.

Two kinds of caller, two rules (docs/cn/interfaces/entry.md, section 6):

* The MCP endpoint is called by a person's own MCP client with the ID token of the command-line proxy's client.
  ``TokenVerifier``: RS256 only, ``kid`` required, exact issuer, audience contains an allowed client id, expiry
  with 30 s leeway - the rules of ``coa_common.auth``. The runtime verifies the forwarded token again.
* The API, the question service and downloads are called by the Launchpad console's host, which forwards the
  requests of COA's pages and puts on each the signed-in user's access token
  (docs/cn/interfaces/entry.md). No browser holds such a token. ``ConsoleGate`` adds what a token that is accepted
  without its user present must satisfy: the console audience in ``aud`` itself, issued to the console's client,
  no longer-lived than the identity provider is set to issue, presented from the console host's address, and
  still good at the identity provider (asked there, remembered for at most a minute).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Protocol, TypeGuard

import jwt
from jwt import PyJWK

ALLOWED_ALGORITHMS = ("RS256",)
CLOCK_SKEW_LEEWAY_SECONDS = 30
JWKS_TTL_SECONDS = 300.0
JWKS_STALE_LIMIT_SECONDS = 3600.0
JWKS_MIN_REFETCH_INTERVAL_SECONDS = 10.0
MAX_TOKEN_CHARS = 8192  # AgentCore refuses forwarded header values above 10 KB

# A console token: the lifetime the console's client is set to issue (idp/init/idp_init.py,
# LOGIN_ACCESS_TOKEN_LIFESPAN_S); a longer-lived token was not issued under that configuration.
CONSOLE_TOKEN_MAX_LIFETIME_SECONDS = 900
# How long "the identity provider says this token is good" is believed. A disabled account, or a session that
# ended, stops working here within this time, whatever the token's own expiry. "Not good" is never remembered.
CONFIRMATION_TTL_SECONDS = 60.0
CONFIRMATION_CACHE_ENTRIES = 4096

JwksFetcher = Callable[[], Awaitable[Mapping[str, Any]]]
# Asks the identity provider whether a token is still good: True, False, or ``ConfirmationUnavailableError``.
Confirmer = Callable[[str], Awaitable[bool]]


class TokenError(Exception):
    """The token is absent, malformed, or fails a check. ``reason`` is for logs, never for the response."""

    def __init__(self, reason: str) -> None:
        """Record the reason."""
        super().__init__(reason)
        self.reason = reason


class KeysUnavailableError(Exception):
    """No signing keys could be obtained from the identity provider (and none are cached)."""


class ConfirmationUnavailableError(Exception):
    """The identity provider could not be asked whether a token is still good. Never taken for "good"."""


class UserGate(Protocol):
    """What admits the user of a request that the console's host forwarded."""

    async def admit(self, authorization: str | None, peer: str) -> dict[str, Any]:
        """The verified claims; ``TokenError``, ``KeysUnavailableError`` or ``ConfirmationUnavailableError``."""
        ...


def require_address(claims: dict[str, Any]) -> None:
    """Refuse a verified token that names no e-mail address, or one its issuer says is not verified.

    COA knows a person by the address, and at the bundled identity provider an account
    without one is an application for an account that nobody approved yet: its sign-in flow
    refuses such an account, and this is the same refusal for a token issued all the same.
    ``email_verified`` is refused only when the issuer says ``false``; one that does not say
    is another issuer's way of saying nothing.

    Raises:
        TokenError: The token has no address, or says it is not verified.
    """
    email = claims.get("email")
    if not isinstance(email, str) or not email.strip():
        raise TokenError("token has no email")
    if claims.get("email_verified") is False:
        raise TokenError("token's email is not verified")


def bearer_token(authorization: str | None) -> str:
    """The token of an ``Authorization: Bearer <token>`` header; raise ``TokenError`` otherwise."""
    if not authorization:
        raise TokenError("missing Authorization header")
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        raise TokenError("Authorization header is not a bearer token")
    if len(token) > MAX_TOKEN_CHARS:
        raise TokenError("token too long")
    return token


class TokenVerifier:
    """Verifies ID tokens against the identity provider's JWKS, fetched from its address inside the VPC."""

    def __init__(
        self,
        *,
        issuer: str,
        audiences: Sequence[str],
        fetch_jwks: JwksFetcher,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a verifier for one issuer and its accepted audiences."""
        if not issuer or not audiences:
            raise ValueError("issuer and at least one audience are required")
        self._issuer = issuer
        self._audiences = list(audiences)
        self._fetch_jwks = fetch_jwks
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._last_attempt_at: float | None = None
        self._lock = asyncio.Lock()

    async def verify(self, token: str, *, audiences: Sequence[str] | None = None) -> dict[str, Any]:
        """Return the verified claims; raise ``TokenError`` (caller's fault) or ``KeysUnavailableError`` (ours).

        ``audiences`` replaces the verifier's own for this one token (the console gate shares the key set of
        the MCP endpoint's verifier and accepts another audience). ``aud`` itself must name one of them.
        """
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise TokenError("token is not a JWT") from exc
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise TokenError("signing algorithm not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenError("token header has no kid")

        key = await self._key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=list(ALLOWED_ALGORITHMS),
                issuer=self._issuer,
                audience=list(audiences) if audiences is not None else self._audiences,
                leeway=CLOCK_SKEW_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenError("token expired") from exc
        except jwt.InvalidIssuerError as exc:
            raise TokenError("wrong issuer") from exc
        except jwt.InvalidAudienceError as exc:
            raise TokenError("wrong audience") from exc
        except jwt.InvalidSignatureError as exc:
            raise TokenError("bad signature") from exc
        except jwt.PyJWTError as exc:
            raise TokenError(f"invalid token ({type(exc).__name__})") from exc
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise TokenError("token has no sub")
        return claims

    async def _key_for(self, kid: str) -> Any:
        now = self._clock()
        fresh = self._fetched_at is not None and now - self._fetched_at < JWKS_TTL_SECONDS
        if fresh and kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            now = self._clock()
            fresh = self._fetched_at is not None and now - self._fetched_at < JWKS_TTL_SECONDS
            # An unknown kid may be a rotated key: look again, but not more often than the minimum interval, so
            # that tokens with invented kids cannot make the entry hammer the identity provider.
            recently_tried = (
                self._last_attempt_at is not None and now - self._last_attempt_at < JWKS_MIN_REFETCH_INTERVAL_SECONDS
            )
            if not (fresh and kid in self._keys) and not recently_tried:
                await self._refresh(now)
        if kid in self._keys:
            return self._keys[kid]
        if self._fetched_at is None:
            raise KeysUnavailableError("identity provider keys are not available")
        raise TokenError("unknown signing key")

    async def _refresh(self, now: float) -> None:
        self._last_attempt_at = now
        try:
            document = await self._fetch_jwks()
            keys = _parse_jwks(document)
        except Exception as exc:  # noqa: BLE001 - any failure to get keys is handled the same way
            stale_ok = (
                self._fetched_at is not None and now - self._fetched_at < JWKS_TTL_SECONDS + JWKS_STALE_LIMIT_SECONDS
            )
            if not stale_ok:
                self._keys = {}
                self._fetched_at = None
                raise KeysUnavailableError(f"cannot fetch signing keys: {type(exc).__name__}") from exc
            return
        self._keys = keys
        self._fetched_at = now


def _parse_jwks(document: Mapping[str, Any]) -> dict[str, Any]:
    entries = document.get("keys") if isinstance(document, Mapping) else None
    if not isinstance(entries, list):
        raise ValueError("JWKS document has no keys array")
    keys: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("kty") != "RSA":
            continue
        if entry.get("use") not in (None, "sig"):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        try:
            keys[kid] = PyJWK.from_dict(dict(entry), algorithm="RS256").key
        except jwt.PyJWTError:
            continue
    if not keys:
        raise ValueError("JWKS document has no usable RSA signing key")
    return keys


class ConsoleGate:
    """Admits the access token the Launchpad console's back end puts on a forwarded request of COA's pages."""

    def __init__(
        self,
        *,
        verifier: TokenVerifier,
        audience: str,
        authorized_parties: Collection[str],
        addresses: Collection[str],
        confirm: Confirmer | None,
        wall_clock: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``verifier`` is built for the identity provider's issuer.

        ``confirm`` is ``None`` when the deployment says the provider cannot be asked: a token is then good
        until it expires.
        """
        if not audience or not [party for party in authorized_parties if party]:
            raise ValueError("a console gate needs an audience and at least one authorized party")
        self._verifier = verifier
        self._audience = audience
        self._parties = frozenset(authorized_parties)
        self._addresses = frozenset(addresses)
        self._confirm = confirm
        self._wall_clock = wall_clock
        self._clock = clock
        # token digest -> until when (monotonic) the identity provider's "good" is believed.
        self._confirmed: OrderedDict[bytes, float] = OrderedDict()

    async def admit(self, authorization: str | None, peer: str) -> dict[str, Any]:
        """The verified claims of the console's token on a request from ``peer``.

        Raises:
            TokenError: Refused. ``reason`` is for the log.
            KeysUnavailableError: The signing keys could not be had; the token was not examined.
            ConfirmationUnavailableError: The identity provider could not be asked; the token is not accepted.
        """
        token = bearer_token(authorization)
        # Where it comes from, before any work is spent on it: the console's host forwards every request of
        # the pages, so a console token arriving from anywhere else was taken from that host. An entry that was
        # not told the host's address accepts none.
        if peer not in self._addresses:
            raise TokenError(
                "console token from an address that is not the console host's"
                if self._addresses
                else "no console host address is configured (ENTRY_OIDC_CONSOLE_ADDRESSES)"
            )
        # ``aud`` itself must name the console audience, whatever else it names.
        claims = await self._verifier.verify(token, audiences=[self._audience])
        party = claims.get("azp")
        if not isinstance(party, str) or party not in self._parties:
            raise TokenError("token was not issued to the console's client")
        issued_at, expires_at = claims.get("iat"), claims.get("exp")
        if not _is_whole_number(issued_at) or not _is_whole_number(expires_at):
            raise TokenError("token lacks iat or exp")
        if not 0 < expires_at - issued_at <= CONSOLE_TOKEN_MAX_LIFETIME_SECONDS:
            raise TokenError("token lifetime is not a console token's")
        require_address(claims)

        # Past its expiry (within the leeway) the identity provider would only say "expired": not asked.
        if self._confirm is not None and expires_at > self._wall_clock():
            await self._confirm_still_good(token, self._confirm)
        return claims

    async def _confirm_still_good(self, token: str, confirm: Confirmer) -> None:
        digest = hashlib.sha256(token.encode("ascii", "replace")).digest()
        now = self._clock()
        until = self._confirmed.get(digest)
        if until is not None and now < until:
            return
        self._confirmed.pop(digest, None)
        if not await confirm(token):
            raise TokenError("the identity provider no longer accepts this token (disabled, or the session ended)")
        self._confirmed[digest] = now + CONFIRMATION_TTL_SECONDS
        while len(self._confirmed) > CONFIRMATION_CACHE_ENTRIES:
            self._confirmed.popitem(last=False)


def _is_whole_number(value: object) -> TypeGuard[int]:
    """An ``int`` that is not a ``bool``; the return type tells a type checker so, for what follows the check."""
    return isinstance(value, int) and not isinstance(value, bool)
