"""OpenID Connect relying party for the console sign-in.

This backend is the relying party and the browser never holds a token: the browser is sent
to the provider's authorization endpoint with a PKCE challenge, this process exchanges the
returned code at the token endpoint (client secret + PKCE verifier), validates the ID token
and hands the claims to `routers.auth`, which issues the console's ordinary session cookie.
Nothing here knows about roles, validity or workspaces — those stay in the `users` table.

Network: the discovery document, the token endpoint and the JWKS are fetched by this
process over HTTPS. `Settings.oidc_ca_bundle` names the CA the provider's certificate
chains to (the CA the two products share); it is trusted for these calls only, never
process-wide.

Caches (in-process, one uvicorn worker): the discovery document for an hour, the JWKS for
five minutes. A refresh that fails keeps serving the previous copy, so a provider outage
does not take sign-out or the back-channel endpoint down with it — but only for a bounded
time (`_DISCOVERY_MAX_AGE_S`, `_JWKS_MAX_AGE_S`): keys the provider may have withdrawn are
not trusted indefinitely.

Two routes that need no session make this process call the provider (the start of a
sign-in, the back-channel logout), so every outbound call is rationed, or anonymous
requests could hold the worker threads in ten-second connection attempts:

* a discovery document fetched within the last `_FRESH_FOR_S` seconds is fresh enough even
  for the start of a sign-in (one fetch per window however many sign-ins start);
* after a fetch failed, the same address is not tried again for `_RETRY_AFTER_FAILURE_S`
  seconds — the failure is answered from memory;
* a signing key that is not in the cached JWKS triggers one refetch, at most once every
  `_JWKS_MIN_REFRESH_S` (a forged token must not buy a fetch per request).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

import jwt

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.services import identity_provider

logger = logging.getLogger("launchpad.oidc")

LOGIN_PATH = "/api/auth/oidc/login"
CALLBACK_PATH = "/api/auth/oidc/callback"
BACKCHANNEL_LOGOUT_PATH = "/api/auth/oidc/backchannel-logout"
# Where the sign-in page sends somebody who has no account: on to the provider's own
# registration page (`routers/account_applications.py`).
APPLY_PATH = "/api/auth/oidc/apply"
SCOPES = identity_provider.SCOPES


def sign_in_scopes(settings: Settings, found: Provider) -> str:
    """What a sign-in asks for: the console's own scopes and whatever the provider's
    adapter adds to them (`services/identity_provider.py`)."""
    return identity_provider.current(settings).sign_in_scopes(settings, found)


BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
TRANSACTION_TTL_S = 600

_HTTP_TIMEOUT_S = 10
# The refresh grant is asked on a worker thread of a request that waits for it (a data
# request, a turn): a provider that accepts the connection and says nothing may hold that
# thread this long and no longer.
_REFRESH_TIMEOUT_S = 3
_MAX_RESPONSE_BYTES = 1_000_000
_DISCOVERY_TTL_S = 3600
_JWKS_TTL_S = 300
_JWKS_MIN_REFRESH_S = 30
# How old a cached copy may get while the provider cannot be asked for a new one.
_DISCOVERY_MAX_AGE_S = 2 * 3600
_JWKS_MAX_AGE_S = 3600
_FRESH_FOR_S = 5
_RETRY_AFTER_FAILURE_S = 10
_ALGORITHMS = ["RS256"]
_CLOCK_LEEWAY_S = 30
# A logout token is a one-off notification, not a credential that lives for a while.
_LOGOUT_TOKEN_MAX_AGE_S = 300

# Error codes; the console shows copy per code (`frontend/src/auth/AuthGate.tsx`).
CODE_DISABLED = "auth.oidc_disabled"
CODE_UNAVAILABLE = "auth.oidc_unavailable"
CODE_MISCONFIGURED = "auth.oidc_misconfigured"
CODE_EXCHANGE_FAILED = "auth.oidc_exchange_failed"
CODE_INVALID_TOKEN = "auth.oidc_invalid_token"
CODE_DENIED = "auth.oidc_denied"
CODE_STATE_MISMATCH = "auth.oidc_state_mismatch"
#: the provider answered a request to authenticate AGAIN with an authentication it already had
CODE_NOT_REAUTHENTICATED = "auth.oidc_not_reauthenticated"


class OidcError(AppError):
    """A sign-in that failed at the provider leg; `code` is what the console shows."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=401)


@dataclass(frozen=True)
class Provider:
    issuer: str
    authorization_endpoint: str  # the browser goes here
    end_session_endpoint: str | None  # the browser goes here
    token_endpoint: str  # this backend calls it
    jwks_uri: str  # this backend calls it
    scopes_supported: frozenset[str] = frozenset()  # as the provider's metadata lists them
    backchannel_logout_supported: bool = False  # it sends OIDC Back-Channel Logout tokens
    revocation_endpoint: str | None = None  # RFC 7009; this backend calls it
    # `prompt` values it takes; "create" = it shows a registration page when asked
    # ("Initiating User Registration via OpenID Connect"). The bundled provider lists it
    # only while its registration page is open.
    prompt_values_supported: frozenset[str] = frozenset()


_LOCK = threading.Lock()
# keyed by (issuer, ca bundle): a settings change never serves another provider's copy
_PROVIDERS: dict[tuple[str, str], tuple[float, Provider]] = {}
_JWKS: dict[str, tuple[float, dict[str, Any]]] = {}
# address -> (when, error code, message) of the last fetch that failed
_FAILURES: dict[str, tuple[float, str, str]] = {}


def enabled(settings: Settings | None = None) -> bool:
    return bool((settings or get_settings()).oidc_issuer)


def redirect_uri(settings: Settings) -> str:
    return f"{settings.public_base_url.rstrip('/')}{CALLBACK_PATH}"


def post_logout_redirect_uri(settings: Settings) -> str:
    return f"{settings.public_base_url.rstrip('/')}/"


def reset_cache() -> None:
    """Forget the discovery document and the JWKS (tests, an operator rotating keys)."""
    with _LOCK:
        _PROVIDERS.clear()
        _JWKS.clear()
        _FAILURES.clear()


# --- HTTP ----------------------------------------------------------------------------


def _ssl_context(settings: Settings) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=settings.oidc_ca_bundle or None)


def _fetch(settings: Settings, url: str, form: dict[str, str] | None = None) -> dict[str, Any]:
    """GET `url` (or POST `form`) and return the JSON object it answers.

    Raises `auth.oidc_unavailable` when the provider cannot be reached, answers a 5xx
    (an entry in front of a provider that is down answers 502) or does not answer JSON;
    `auth.oidc_exchange_failed` when it refuses with a 4xx. Query strings, the
    code verifier, the client secret and tokens never reach the log.
    """
    if not url.startswith("https://"):
        logger.error("oidc: refusing a provider address that is not https: %s", _redacted(url))
        raise OidcError(CODE_MISCONFIGURED, "The identity provider address is not https")
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    request = urllib.request.Request(  # noqa: S310 — https only, checked above
        url,
        data=data,
        method="POST" if form is not None else "GET",
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(  # noqa: S310
            request, timeout=_HTTP_TIMEOUT_S, context=_ssl_context(settings)
        ) as response:
            document = json.loads(response.read(_MAX_RESPONSE_BYTES))
    except urllib.error.HTTPError as exc:
        # the provider's error body names the error (`invalid_grant`, …), never a secret
        body = exc.read(300).decode("utf-8", errors="replace")
        logger.warning("oidc: %s answered HTTP %s %s", _redacted(url), exc.code, body)
        if exc.code >= 500:
            # the provider (or the entry in front of it: 502 / 503 / 504 while the
            # provider is down or restarting) is not answering — an outage, not a refusal
            raise OidcError(
                CODE_UNAVAILABLE, "The identity provider is not answering"
            ) from exc
        raise OidcError(CODE_EXCHANGE_FAILED, "The identity provider refused the request") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        # includes a certificate this backend does not trust (`oidc_ca_bundle`)
        logger.warning("oidc: cannot reach %s: %s", _redacted(url), exc)
        raise OidcError(CODE_UNAVAILABLE, "The identity provider cannot be reached") from exc
    if not isinstance(document, dict):
        logger.warning("oidc: %s did not answer a JSON object", _redacted(url))
        raise OidcError(CODE_UNAVAILABLE, "The identity provider answered something unexpected")
    return document


def _redacted(url: str) -> str:
    return url.split("?", 1)[0]


def _rationed_fetch(settings: Settings, url: str) -> dict[str, Any]:
    """`_fetch(url)`, unless the same address failed within `_RETRY_AFTER_FAILURE_S`: then
    that failure is raised again without touching the network."""
    now = time.time()
    with _LOCK:
        failed = _FAILURES.get(url)
    if failed is not None and now - failed[0] < _RETRY_AFTER_FAILURE_S:
        raise OidcError(failed[1], failed[2])
    try:
        document = _fetch(settings, url)
    except OidcError as exc:
        with _LOCK:
            _FAILURES[url] = (now, exc.code, exc.message)
        raise
    with _LOCK:
        _FAILURES.pop(url, None)
    return document


# --- discovery -----------------------------------------------------------------------


def _discover(settings: Settings) -> Provider:
    issuer = settings.oidc_issuer
    document = _rationed_fetch(settings, f"{issuer}/.well-known/openid-configuration")
    if document.get("issuer") != issuer:
        logger.error("oidc: discovery issuer %r != configured %r", document.get("issuer"), issuer)
        raise OidcError(CODE_MISCONFIGURED, "The identity provider's issuer does not match")
    endpoints: dict[str, str | None] = {}
    for name, required in (
        ("authorization_endpoint", True),
        ("token_endpoint", True),
        ("jwks_uri", True),
        ("end_session_endpoint", False),
    ):
        value = document.get(name)
        if value is None and not required:
            endpoints[name] = None
            continue
        if not isinstance(value, str) or not value.startswith("https://"):
            logger.error("oidc: discovery %s is missing or not https", name)
            raise OidcError(CODE_MISCONFIGURED, f"The identity provider's {name} is unusable")
        endpoints[name] = value
    listed = document.get("scopes_supported")
    listed = listed if isinstance(listed, list) else []
    # optional and best effort (`services/token_revocation.py`): one that is not an https
    # address counts as absent — it is no reason to refuse people their sign-in
    revocation = document.get("revocation_endpoint")
    if not isinstance(revocation, str) or not revocation.startswith("https://"):
        revocation = None
    prompts = document.get("prompt_values_supported")
    prompts = prompts if isinstance(prompts, list) else []
    return Provider(
        issuer=issuer,
        authorization_endpoint=str(endpoints["authorization_endpoint"]),
        end_session_endpoint=endpoints["end_session_endpoint"],
        token_endpoint=str(endpoints["token_endpoint"]),
        jwks_uri=str(endpoints["jwks_uri"]),
        scopes_supported=frozenset(scope for scope in listed if isinstance(scope, str)),
        backchannel_logout_supported=document.get("backchannel_logout_supported") is True,
        revocation_endpoint=revocation,
        prompt_values_supported=frozenset(value for value in prompts if isinstance(value, str)),
    )


def known_provider(settings: Settings | None = None) -> Provider | None:
    """What the provider last said about itself, without asking it: None when this process
    has not heard from it yet. For a public route that must not make the backend call the
    provider (`GET /api/auth/status`). "Last" is the start of a sign-in or, where the
    console offers applications, the periodic pass of `services/idp_applications.OfferWatch`."""
    current = settings or get_settings()
    with _LOCK:
        cached = _PROVIDERS.get((current.oidc_issuer, current.oidc_ca_bundle))
    return cached[1] if cached is not None else None


def reread_provider(settings: Settings | None = None) -> Provider | None:
    """Ask the provider about itself now and keep the answer as what it last said. None —
    and what was known stays as it is — when it cannot be asked or answers something
    unusable. For the periodic pass that keeps `known_provider` current
    (`services/idp_applications.OfferWatch`); a request never calls this."""
    current = settings or get_settings()
    now = time.time()
    try:
        found = _discover(current)
    except OidcError:
        return None
    with _LOCK:
        _PROVIDERS[(current.oidc_issuer, current.oidc_ca_bundle)] = (now, found)
    return found


def provider(settings: Settings | None = None, *, fresh: bool = False) -> Provider:
    """The provider's endpoints.

    `fresh=True` (the start of a sign-in) asks the provider unless it answered within the
    last `_FRESH_FOR_S` seconds, so an outage is told to the user on the console's own page
    instead of the browser being sent to an address that does not answer. Otherwise the
    cached copy is used for `_DISCOVERY_TTL_S`, and past that — while the provider cannot
    be reached — until it is `_DISCOVERY_MAX_AGE_S` old.
    """
    current = settings or get_settings()
    key = (current.oidc_issuer, current.oidc_ca_bundle)
    now = time.time()
    with _LOCK:
        cached = _PROVIDERS.get(key)
    age = now - cached[0] if cached is not None else None
    if age is not None and age < (_FRESH_FOR_S if fresh else _DISCOVERY_TTL_S):
        return cached[1]
    try:
        found = _discover(current)
    except OidcError:
        if age is not None and not fresh and age < _DISCOVERY_MAX_AGE_S:
            return cached[1]
        raise
    with _LOCK:
        _PROVIDERS[key] = (now, found)
    return found


# --- the browser leg -----------------------------------------------------------------


@dataclass(frozen=True)
class Transaction:
    """What the callback needs back from the start of the sign-in.

    Travels in a short-lived cookie that `routers.auth` encrypts: the PKCE verifier in
    it is the secret half of the code exchange.
    """

    state: str
    nonce: str
    verifier: str
    next_path: str


def new_transaction(next_path: str | None) -> Transaction:
    return Transaction(
        state=secrets.token_urlsafe(24),
        nonce=secrets.token_urlsafe(24),
        verifier=secrets.token_urlsafe(48),  # 64 characters; RFC 7636 allows 43..128
        next_path=safe_next_path(next_path),
    )


def safe_next_path(value: str | None) -> str:
    """A same-origin console path to land on after sign-in; anything else becomes `/`."""
    path = (value or "").strip()
    if not path.startswith("/") or path.startswith("//") or len(path) > 1024:
        return "/"
    if any(char in path for char in ("\\", "\n", "\r", "\t")):
        return "/"
    # a JSON endpoint is not a page to land on
    if path.split("?", 1)[0].rstrip("/") in ("/api", "/v1") or path.startswith(("/api/", "/v1/")):
        return "/"
    return path


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def authorization_url(
    settings: Settings, tx: Transaction, extra: dict[str, str] | None = None, *,
    reauthenticate: bool = False,
) -> str:
    """Where the browser goes to sign in. `extra` adds parameters to the request (the
    provider's registration page is asked for with one, `routers/account_applications.py`);
    it cannot replace one of the request's own. `reauthenticate`: the person must enter
    their password NOW whatever session the provider already has for them (`prompt=login`
    and `max_age=0`) — what confirming a `/v1` access credential asks for
    (`routers/api_access.py`). The two parameters travel through the browser, which can
    drop them: what holds is the check of the answer, `require_new_authentication`."""
    found = provider(settings, fresh=True)
    identity_provider.announce(settings, found)
    query = {
        "response_type": "code",
        "client_id": settings.oidc_client_id,
        "redirect_uri": redirect_uri(settings),
        # A confirmation's refresh token is kept for a `/v1` access credential, whose only
        # use is the token an Agent's call to COA carries: it is asked for with the
        # console's own scopes and nothing a sign-in adds for the data pages — a refresh
        # never yields a scope its sign-in did not have, so that token cannot be traded
        # for one COA's entry accepts.
        "scope": SCOPES if reauthenticate else sign_in_scopes(settings, found),
        "state": tx.state,
        "nonce": tx.nonce,
        "code_challenge": code_challenge(tx.verifier),
        "code_challenge_method": "S256",
        # the provider's own session may live for weeks: ask it to make the user enter the
        # password again once the last time is older than a console session may be
        "max_age": str(max_auth_age_seconds(settings)),
    }
    query = {**(extra or {}), **query}
    if reauthenticate:
        query["max_age"] = "0"
        query["prompt"] = "login"
    return f"{found.authorization_endpoint}?{urllib.parse.urlencode(query)}"


def max_auth_age_seconds(settings: Settings) -> int:
    """How long ago the user may have last entered their password at the provider: the
    console session's own lifetime, so "eight hours" also bounds signing in again without
    a password."""
    return int(settings.auth_session_ttl_seconds)


def logout_url(settings: Settings, id_token: str) -> str | None:
    """Where the browser ends the provider's session after the console's own sign-out.

    With the session's ID token as the hint the provider does not ask for confirmation
    and redirects straight back. None when the provider publishes no end-session endpoint.
    """
    endpoint = provider(settings).end_session_endpoint
    if not endpoint:
        return None
    query = {
        "client_id": settings.oidc_client_id,
        "post_logout_redirect_uri": post_logout_redirect_uri(settings),
        "id_token_hint": id_token,
    }
    return f"{endpoint}?{urllib.parse.urlencode(query)}"


# --- the backend leg -----------------------------------------------------------------


@dataclass(frozen=True)
class CodeGrant:
    """What the provider hands back for an authorization code."""

    id_token: str
    # Kept server-side only (`oidc_sessions`): what a later turn trades for the access
    # token the console's back end hands to COA on the user's behalf. None when the
    # provider issued none.
    refresh_token: str | None = None


def exchange_code(settings: Settings, code: str, tx: Transaction) -> CodeGrant:
    """Trade the authorization code for tokens: the raw ID token and the refresh token."""
    secret = settings.oidc_client_secret
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(settings),
        "client_id": settings.oidc_client_id,
        "client_secret": secret.get_secret_value() if secret is not None else "",
        "code_verifier": tx.verifier,
    }
    payload = _fetch(settings, provider(settings).token_endpoint, form)
    id_token = payload.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise OidcError(CODE_EXCHANGE_FAILED, "The identity provider returned no ID token")
    refresh_token = payload.get("refresh_token")
    return CodeGrant(
        id_token=id_token,
        refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
    )


# --- the user's access token for another service (refresh grant) ---------------------


class RefreshRefused(Exception):
    """The provider answered `invalid_grant`: the session behind the refresh token is
    over (signed out, ended by an administrator) or the account may not sign in any more
    — a statement about the USER, never the same thing as an outage — or, `lapsed`, only
    this one token ran out there (unused too long, or its sign-in past the provider's
    maximum): the provider's adapter tells the two apart
    (`identity_provider.token_lapsed`), and what it cannot tell is about the user."""

    def __init__(self, code: str = "invalid_grant", *, lapsed: bool = False):
        super().__init__(code)
        self.lapsed = lapsed


class RefreshUnavailable(Exception):
    """No answer about the user could be had: the provider is unreachable, answers a
    5xx, or answers something that is not a token."""


def _require_this_client(settings: Settings, claims: dict[str, Any]) -> None:
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise OidcError(CODE_INVALID_TOKEN, "The token names no subject")
    audience = claims.get("aud")
    azp = claims.get("azp")
    if (isinstance(audience, list) and len(audience) > 1 and azp is None) or (
        azp is not None and azp != settings.oidc_client_id
    ):
        raise OidcError(CODE_INVALID_TOKEN, "The token was issued to another client")


def refreshed_claims(
    settings: Settings, grant: AccessGrant, *, subject: str | None
) -> dict[str, Any] | None:
    """The claims of the ID token a refresh was answered with, for the account whose
    refresh token was traded — or None when they cannot be relied on: the answer carries
    no ID token, it does not verify (signature, `iss`, `aud`, `exp`, `iat`, `azp`), or it
    names another subject. There is no nonce and no `auth_time` to check: nobody
    authenticated, the provider restates what it knows about the person NOW (measured on
    Keycloak: the groups of that moment). None says nothing about the person."""
    if not grant.id_token or not subject:
        return None
    try:
        claims = _decode(settings, grant.id_token, ("exp", "iat", "iss", "aud", "sub"))
        _require_this_client(settings, claims)
    except OidcError:
        logger.warning("oidc: the ID token of a refresh answer was not accepted; ignored")
        return None
    if claims["sub"] != subject:
        logger.warning("oidc: the ID token of a refresh answer names another subject; ignored")
        return None
    return claims


class RefreshMisconfigured(Exception):
    """The provider refused THIS CLIENT (`invalid_client`, `unauthorized_client`, …): a
    deployment problem, not a statement about the user."""


@dataclass(frozen=True)
class AccessGrant:
    """One refresh: the access token, its lifetime as the provider states it, and the
    refresh token to keep from now on (the provider may hand out a new one)."""

    access_token: str
    expires_in: int
    refresh_token: str | None = None
    # the ID token the provider answered the refresh with, unverified (`refreshed_claims`)
    id_token: str | None = None


def refresh_access_token(
    settings: Settings, refresh_token: str, *, scope: str | None = None
) -> AccessGrant:
    """Trade the kept refresh token for a new access token of the signed-in user.

    The grant is the confidential client's own (`launchpad-web` with its secret); the
    access token carries whatever audience the provider's client registration puts in
    for the scopes asked for. `scope` narrows the token to those scopes (a subset of what
    the sign-in was granted) — each use of this function names its own, so a token meant
    for one service never carries what another use's scope adds; None = the sign-in's.
    Nothing of the request or the answer reaches the log but the provider's error CODE.
    """
    if not enabled(settings):
        raise RefreshMisconfigured("oidc_disabled")
    try:
        endpoint = provider(settings).token_endpoint
    except OidcError as exc:
        if exc.code == CODE_UNAVAILABLE:
            raise RefreshUnavailable("discovery") from None
        raise RefreshMisconfigured("discovery") from None
    if not endpoint.startswith("https://"):
        raise RefreshMisconfigured("token_endpoint_not_https")
    secret = settings.oidc_client_secret
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.oidc_client_id,
        "client_secret": secret.get_secret_value() if secret is not None else "",
    }
    if scope:
        form["scope"] = scope
    try:
        status, document = _token_post(settings, endpoint, form)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("oidc: refresh cannot reach the provider: %s", type(exc).__name__)
        raise RefreshUnavailable(type(exc).__name__) from None
    if status >= 400:
        code = document.get("error") if isinstance(document, dict) else None
        code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) else ""
        logger.warning("oidc: refresh answered HTTP %s %s", status, code)
        if status >= 500:
            raise RefreshUnavailable(f"http_{status}")
        if code == "invalid_grant":
            said = document.get("error_description") if isinstance(document, dict) else None
            raise RefreshRefused(code, lapsed=identity_provider.current(settings).token_lapsed(
                said if isinstance(said, str) else None))
        raise RefreshMisconfigured(code or f"http_{status}")
    token = document.get("access_token") if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        raise RefreshUnavailable("no_access_token")
    expires_in = document.get("expires_in")
    renewed = document.get("refresh_token")
    identity = document.get("id_token")
    return AccessGrant(
        access_token=token,
        expires_in=int(expires_in) if isinstance(expires_in, int | float) else 0,
        refresh_token=renewed if isinstance(renewed, str) and renewed else None,
        id_token=identity if isinstance(identity, str) and identity else None,
    )


def revoke_refresh_token(settings: Settings, refresh_token: str) -> bool | None:
    """Tell the provider that `refresh_token` is not to be honoured any more (RFC 7009), as
    the confidential client it was issued to. True = the provider confirmed; False = it has
    no revocation endpoint or refused the request; None = it could not be asked. Never
    raises. Nothing of the request reaches the log but the HTTP status."""
    try:
        endpoint = provider(settings).revocation_endpoint
    except OidcError:
        return None
    if not endpoint:
        return False
    secret = settings.oidc_client_secret
    form = {
        "token": refresh_token,
        "token_type_hint": "refresh_token",
        "client_id": settings.oidc_client_id,
        "client_secret": secret.get_secret_value() if secret is not None else "",
    }
    try:
        status, _document = _token_post(settings, endpoint, form)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("oidc: revocation cannot reach the provider: %s", type(exc).__name__)
        return None
    if status >= 500:
        logger.warning("oidc: revocation answered HTTP %s", status)
        return None
    if status != 200:
        logger.warning("oidc: revocation answered HTTP %s", status)
        return False
    return True


def _token_post(settings: Settings, url: str, form: dict[str, str]) -> tuple[int, Any]:
    """POST `form` to the token endpoint: `(HTTP status, the JSON it answered or None)`.

    Unlike `_fetch` it hands a refusal's body back instead of raising: the caller must
    tell `invalid_grant` (the user's session is over) from every other 4xx. Raises the
    transport's own errors when no HTTP answer was had. Logs nothing.
    """
    request = urllib.request.Request(  # noqa: S310 — https only, checked by the caller
        url, data=urllib.parse.urlencode(form).encode(), method="POST",
        headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(  # noqa: S310
            request, timeout=_REFRESH_TIMEOUT_S, context=_ssl_context(settings)
        ) as response:
            status, raw = response.status, response.read(_MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(2000)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def _jwks(settings: Settings, *, refresh: bool = False) -> dict[str, Any]:
    uri = provider(settings).jwks_uri
    now = time.time()
    with _LOCK:
        cached = _JWKS.get(uri)
    age = now - cached[0] if cached is not None else None
    if age is not None and age < (_JWKS_MIN_REFRESH_S if refresh else _JWKS_TTL_S):
        return cached[1]
    try:
        document = _rationed_fetch(settings, uri)
    except OidcError:
        # the previous keys stand in during an outage, but not for ever: a key the
        # provider withdrew must stop verifying tokens within `_JWKS_MAX_AGE_S`
        if age is not None and age < _JWKS_MAX_AGE_S:
            return cached[1]
        raise
    with _LOCK:
        _JWKS[uri] = (now, document)
    return document


def _signing_key(settings: Settings, token: str) -> Any:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise OidcError(CODE_INVALID_TOKEN, "The identity provider's token is malformed") from exc
    kid = header.get("kid")
    for refresh in (False, True):  # an unknown kid is looked up once more (key rotation)
        keys = _jwks(settings, refresh=refresh).get("keys")
        for key in keys if isinstance(keys, list) else []:
            if (
                isinstance(key, dict)
                and key.get("kid") == kid
                and key.get("kty") == "RSA"
                and key.get("use", "sig") == "sig"
            ):
                try:
                    return jwt.PyJWK(key, algorithm="RS256").key
                except jwt.PyJWTError as exc:
                    raise OidcError(
                        CODE_INVALID_TOKEN, "The provider's signing key is unusable"
                    ) from exc
    raise OidcError(CODE_INVALID_TOKEN, "The token's signing key is not published")


def _decode(settings: Settings, token: str, require: tuple[str, ...]) -> dict[str, Any]:
    key = _signing_key(settings, token)
    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=_ALGORITHMS,  # never the token's own choice: no `none`, no HS256
            audience=settings.oidc_client_id,
            issuer=settings.oidc_issuer,
            leeway=_CLOCK_LEEWAY_S,
            options={"require": list(require)},
        )
    except jwt.PyJWTError as exc:
        logger.warning("oidc: token rejected: %s", type(exc).__name__)
        raise OidcError(CODE_INVALID_TOKEN, "The identity provider's token was rejected") from exc
    return claims


def validate_id_token(settings: Settings, token: str, nonce: str) -> dict[str, Any]:
    """The claims of an ID token issued to THIS client for THIS sign-in.

    Signature (RS256, a key the provider publishes), `iss`, `aud`, `exp`, `iat`, a
    non-empty `sub`, `azp` when the token names one or has several audiences, the
    `nonce` of the transaction, and — for a provider whose adapter says it honours
    `max_age` (`identity_provider.requires_auth_time`) — an `auth_time` no older than
    that: the provider was asked for it; a token that does not say when the password was
    entered, or says longer ago than that, is not accepted on trust.
    """
    reauthenticates = identity_provider.current(settings).requires_auth_time
    required = ("exp", "iat", "iss", "aud", "sub", *(("auth_time",) if reauthenticates else ()))
    claims = _decode(settings, token, required)
    auth_time = claims.get("auth_time")
    if reauthenticates and (
        not isinstance(auth_time, (int, float))
        or time.time() - auth_time > max_auth_age_seconds(settings) + _CLOCK_LEEWAY_S
    ):
        raise OidcError(CODE_INVALID_TOKEN, "The user's last authentication is too old")
    _require_this_client(settings, claims)
    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not secrets.compare_digest(
        token_nonce.encode("utf-8"), nonce.encode("utf-8")
    ):
        raise OidcError(CODE_INVALID_TOKEN, "The token does not belong to this sign-in")
    return claims


#: `iat` and `auth_time` are whole seconds: the age of an authentication read off a token
#: is exact to within one second
_AUTH_AGE_ROUNDING_S = 1.0
#: How far the provider's clock may be behind the console's in the one comparison below
#: that sets a time of one against a time of the other. It is a backstop, not the check:
#: the two checks before it compare the provider's clock with itself.
REAUTH_CLOCK_LEEWAY_S = 5.0


def authenticated_at(settings: Settings, claims: dict[str, Any]) -> int | None:
    """When the person entered their password, by the provider's clock (`auth_time` of a
    validated ID token) — `None` when the token does not say (a provider whose adapter
    does not promise the claim)."""
    auth_time = claims.get("auth_time")
    if isinstance(auth_time, bool) or not isinstance(auth_time, (int, float)):
        return None
    return int(auth_time)


def require_new_authentication(settings: Settings, claims: dict[str, Any], *,
                               asked_at: float, claim: Any,
                               now: float | None = None) -> int | None:
    """The answer to a request made with `reauthenticate` really is the person entering
    their password for THAT request. `claims` are a validated ID token's, `asked_at` the
    moment (this host's clock, fractions kept) the request was made, `claim(auth_time)`
    the caller's atomic "is this authentication later than every one of this account the
    console has seen, and if so it is taken" (`users.claim_authentication`).

    `prompt=login` and `max_age=0` only ASK: a browser that drops them from the address is
    answered with the provider's existing authentication, no password page. So the answer
    is checked, three ways, the first two without comparing two machines' clocks:

    1. **Later than every authentication already seen** (provider's clock against itself,
       strictly): the sign-in of this console session and any earlier confirmation each
       recorded their `auth_time`; an answer that carries one of them again is that old
       authentication, however recent.
    2. **No older than the request**: when the provider issued this token (`iat`) the
       authentication was `iat - auth_time` old by ITS clock; the request is
       `now - asked_at` old by OURS. An authentication older than the request it answers
       was not made for it. Durations, so no allowance for the two clocks differing — only
       for whole-second claims. This is what stands against an authentication the console
       never saw (the person signing in to another application of the provider).
    3. `auth_time` not before `asked_at` less `REAUTH_CLOCK_LEEWAY_S` — a backstop
       for the two before it.

    Returns the `auth_time`, now recorded as the account's latest. A provider whose adapter
    does not promise `auth_time` (`generic`) is believed when the claim is absent — the
    capability `reauthentication` it lacks, said once in the log — and `None` is returned.
    Raises `OidcError(CODE_NOT_REAUTHENTICATED)`.
    """
    refused = OidcError(CODE_NOT_REAUTHENTICATED, "The password was not entered again for this")
    if claims.get("auth_time") is None:
        if identity_provider.current(settings).requires_auth_time:
            raise refused
        return None
    auth_time = authenticated_at(settings, claims)
    if auth_time is None:  # there, and not a time
        raise refused
    issued = claims.get("iat")
    if isinstance(issued, bool) or not isinstance(issued, (int, float)):
        raise refused
    elapsed = (time.time() if now is None else now) - asked_at
    if (
        elapsed < 0
        or issued - auth_time >= elapsed + _AUTH_AGE_ROUNDING_S
        or auth_time < asked_at - REAUTH_CLOCK_LEEWAY_S
    ):
        logger.info("oidc: an authentication older than the request it answers "
                    "(age at issue %ss, request %.1fs old)", int(issued - auth_time), elapsed)
        raise refused
    if not claim(auth_time):
        logger.info("oidc: an authentication the console had already seen was offered "
                    "as a new one")
        raise refused
    return auth_time


def validate_logout_token(settings: Settings, token: str) -> dict[str, Any]:
    """The claims of an OIDC Back-Channel Logout 1.0 logout token (§2.4, §2.6).

    Signature, `iss`, `aud`, a recent `iat`, a `jti`, the back-channel logout event, a
    `sub` or a `sid`, and no `nonce` (which is what tells it from an ID token).
    """
    claims = _decode(settings, token, ("iat", "iss", "aud", "jti"))
    events = claims.get("events")
    if not isinstance(events, dict) or BACKCHANNEL_LOGOUT_EVENT not in events:
        raise OidcError(CODE_INVALID_TOKEN, "Not a back-channel logout token")
    if "nonce" in claims:
        raise OidcError(CODE_INVALID_TOKEN, "Not a back-channel logout token")
    subject, session = claims.get("sub"), claims.get("sid")
    if not (isinstance(subject, str) and subject) and not (isinstance(session, str) and session):
        raise OidcError(CODE_INVALID_TOKEN, "The logout token names no subject and no session")
    issued_at = claims.get("iat")
    if not isinstance(issued_at, (int, float)) or (
        time.time() - issued_at > _LOGOUT_TOKEN_MAX_AGE_S + _CLOCK_LEEWAY_S
    ):
        raise OidcError(CODE_INVALID_TOKEN, "The logout token is too old")
    return claims
