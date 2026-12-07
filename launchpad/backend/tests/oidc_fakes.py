"""A fake OpenID Connect provider for the hermetic suite.

It stands where the network is: `install()` replaces `services.oidc._fetch`, the one
function through which the relying party reaches the provider (discovery, token, JWKS).
Everything above that seam is the real code — the routes, the transaction cookie, the code
exchange form, PyJWT's signature and claim checks against the published JWKS.

The provider behaves like the real one where the relying party depends on it: the token
endpoint refuses a wrong client secret, an unknown or reused code, a redirect URI that is
not the registered one and a PKCE verifier that does not hash to the challenge of the
authorization request.

The refresh grant (`services.oidc._token_post`, the seam of `refresh_access_token`) behaves
like Keycloak's for the `launchpad-web` client: every code exchange hands out a refresh
token bound to the identity and its provider session; trading it yields a 900-second access
token with the audience `coa-mcp-delegated` and a new refresh token (the old one keeps
working); a disabled account, an ended session and an unknown token are `invalid_grant`; a
wrong client secret is `unauthorized_client`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services import oidc

ISSUER = "https://idp.test/realms/test"
CLIENT_ID = "launchpad-web"
CLIENT_SECRET = "test-client-secret"
CONSOLE = "https://console.test"
REDIRECT_URI = f"{CONSOLE}/api/auth/oidc/callback"
DELEGATED_AUDIENCE = "coa-mcp-delegated"
ACCESS_TOKEN_LIFESPAN_S = 900
# a claim given this value is left out of the token
ABSENT = object()


@lru_cache(maxsize=4)
def _rsa_key(label: str) -> rsa.RSAPrivateKey:  # noqa: ARG001 — the cache key
    # generated once per process and label: 2048-bit generation is the slow part
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(number: int) -> str:
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def jwk_of(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
        "n": _b64(numbers.n), "e": _b64(numbers.e),
    }


@dataclass
class FakeProvider:
    issuer: str = ISSUER
    client_secret: str = CLIENT_SECRET
    kid: str = "key-1"
    key: rsa.RSAPrivateKey = field(default_factory=lambda: _rsa_key("provider"))
    down: bool = False  # every call fails as an unreachable provider
    discovery_overrides: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, str] | None]] = field(default_factory=list)
    last_authorization: dict[str, str] = field(default_factory=dict)
    _codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # the refresh grant
    disabled: set[str] = field(default_factory=set)  # `sub`s that may not sign in any more
    ended: set[str] = field(default_factory=set)  # provider sessions (`sid`) that are over
    # refresh tokens past their own life here (unused too long, or their sign-in past the
    # client's maximum): Keycloak answers these, and only these, "Token is not active" —
    # or "Client session not active" where the token's own expiry is still ahead
    lapsed: set[str] = field(default_factory=set)
    lapsed_says: str = "Token is not active"
    # What a refresh answer's ID token says of the person's groups NOW (`sub` -> full
    # paths): Keycloak restates them at every refresh and leaves the claim out for somebody
    # in no group. A `sub` not listed here keeps what its sign-in's claims said.
    groups_now: dict[str, list[str]] = field(default_factory=dict)
    refresh_id_tokens: bool = True  # off: the refresh answer carries no ID token
    refresh_status: int | None = None  # answer every refresh with this HTTP status
    issue_refresh_tokens: bool = True
    refreshes: list[dict[str, str]] = field(default_factory=list)  # the forms received
    # the revocation endpoint (RFC 7009): the forms received; a revoked refresh token is
    # refused at the refresh grant from then on
    revocations: list[dict[str, str]] = field(default_factory=list)
    revocation_status: int = 200
    # Keycloak, measured (`users.forget_kept`): revoking a refresh token ends the console's
    # part of its provider session — every token of that `sid` is refused from then on, the
    # access tokens already handed out included (`session_alive`). On = the fake does so.
    revocation_ends_session: bool = False
    access_tokens: list[str] = field(default_factory=list)  # every access token handed out
    # optional client scopes of `launchpad-web` that add an audience (scope name -> audience):
    # a refresh that names no scope gets the sign-in's, which includes them all
    scope_audiences: dict[str, str] = field(default_factory=dict)
    # Keycloak 26, measured: a refresh never
    # yields an optional scope the sign-in itself did not ask for — it answers 200 without
    # it. On = the fake does the same; off = every optional scope counts as granted.
    sign_in_scopes_matter: bool = False
    _granted: dict[str, list[str]] = field(default_factory=dict)  # refresh token -> scopes
    _refresh: dict[str, dict[str, Any]] = field(default_factory=dict)
    # when each person last entered their password here (`sub` -> the provider's clock)
    _authenticated: dict[str, int] = field(default_factory=dict)

    # --- the seam ------------------------------------------------------------------

    def install(self, monkeypatch) -> FakeProvider:
        monkeypatch.setattr(oidc, "_fetch", self.fetch)
        monkeypatch.setattr(oidc, "_token_post", self.token_post)
        oidc.reset_cache()
        return self

    def fetch(self, settings, url: str, form: dict[str, str] | None = None) -> dict[str, Any]:
        self.calls.append((url, form))
        if self.down:
            raise oidc.OidcError(oidc.CODE_UNAVAILABLE, "The identity provider cannot be reached")
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return self.discovery()
        if url == f"{self.issuer}/protocol/openid-connect/certs":
            return {"keys": [
                # an encryption key first, as Keycloak publishes one beside the signing key
                {**jwk_of(_rsa_key("enc"), "enc-1"), "use": "enc", "alg": "RSA-OAEP"},
                jwk_of(self.key, self.kid),
            ]}
        if url == f"{self.issuer}/protocol/openid-connect/token":
            return self._token(form or {})
        raise AssertionError(f"unexpected provider call: {url}")

    def fetched(self, suffix: str) -> int:
        return sum(1 for url, _ in self.calls if url.endswith(suffix))

    def discovery(self) -> dict[str, Any]:
        base = f"{self.issuer}/protocol/openid-connect"
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{base}/auth",
            "token_endpoint": f"{base}/token",
            "jwks_uri": f"{base}/certs",
            "end_session_endpoint": f"{base}/logout",
            "revocation_endpoint": f"{base}/revoke",
            "scopes_supported": [*oidc.SCOPES.split(), "offline_access", *self.scope_audiences],
            "prompt_values_supported": ["none", "login", "consent", "create"],
            **self.discovery_overrides,
        }

    # --- the user at the provider's sign-in page -------------------------------------

    def authorize(self, location: str, **claims: Any) -> dict[str, str]:
        """The user ENTERS THEIR PASSWORD at the authorization URL the console redirected
        to — a new authentication, later than the person's last one by this provider's
        clock (which, like a real one, never gives two authentications of a person the
        same second).

        Returns the query the provider redirects back to the callback with. `claims`
        are the identity (`sub`, `email`, `preferred_username`, `sid`, …) and any ID
        token claim to override.
        """
        sub = claims.get("sub", "sub-ada")
        moment = max(int(time.time()), self._authenticated.get(sub, 0) + 1)
        self._authenticated[sub] = moment
        return self._answer(location, {"auth_time": moment, **claims})

    def resume(self, location: str, **claims: Any) -> dict[str, str]:
        """The provider answers WITHOUT a password page, from the session the person's
        browser already has with it: the ID token carries the authentication of that
        session (`auth_time` of the last `authorize`). What Keycloak does for a request
        that carries neither `prompt=login` nor a `max_age` the session is too old for —
        so the request must not ask for a new authentication."""
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
        assert query.get("prompt") != "login" and query.get("max_age") != "0", (
            "a provider shows its password page for this request")
        sub = claims.get("sub", "sub-ada")
        return self._answer(location, {"auth_time": self._authenticated[sub], **claims})

    def _answer(self, location: str, claims: dict[str, Any]) -> dict[str, str]:
        url = urllib.parse.urlsplit(location)
        assert f"{url.scheme}://{url.netloc}{url.path}" == self.discovery()[
            "authorization_endpoint"
        ]
        query = dict(urllib.parse.parse_qsl(url.query))
        assert query["response_type"] == "code"
        assert query["client_id"] == CLIENT_ID
        assert query["redirect_uri"] == REDIRECT_URI
        assert query["code_challenge_method"] == "S256"
        assert "openid" in query["scope"].split()
        code = secrets.token_urlsafe(16)
        self._codes[code] = {
            "challenge": query["code_challenge"],
            "nonce": query["nonce"],
            "claims": claims,
            "scopes": query["scope"].split(),
        }
        self.last_authorization = query
        return {"code": code, "state": query["state"]}

    def _token(self, form: dict[str, str]) -> dict[str, Any]:
        grant = self._codes.pop(form.get("code", ""), None)  # a code is single-use
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        ).decode().rstrip("=")
        if (
            form.get("grant_type") != "authorization_code"
            or form.get("client_id") != CLIENT_ID
            or form.get("client_secret") != self.client_secret
            or form.get("redirect_uri") != REDIRECT_URI
            or grant is None
            or grant["challenge"] != challenge
        ):
            raise oidc.OidcError(oidc.CODE_EXCHANGE_FAILED, "The identity provider refused")
        token = self.id_token(**{"nonce": grant["nonce"], **grant["claims"]})
        answer = {"id_token": token, "access_token": "opaque", "token_type": "Bearer"}
        if self.issue_refresh_tokens:
            answer["refresh_token"] = self._new_refresh_token(grant["claims"], grant["scopes"])
        return answer

    # --- the refresh grant -----------------------------------------------------------

    def _new_refresh_token(self, identity: dict[str, Any], scopes: list[str]) -> str:
        token = f"refresh-{secrets.token_urlsafe(24)}"
        self._refresh[token] = identity
        self._granted[token] = scopes
        return token

    def refresh_tokens(self) -> list[str]:
        """Every refresh token this provider ever handed out (what a test searches for)."""
        return list(self._refresh)

    def token_post(self, settings, url: str, form: dict[str, str]) -> tuple[int, Any]:
        """`services.oidc._token_post`: `(HTTP status, JSON)` — or the transport's error."""
        if url == self.discovery().get("revocation_endpoint"):
            return self._revoke(form)
        assert url == self.discovery()["token_endpoint"], url
        self.refreshes.append(dict(form))
        if self.down:
            raise urllib.error.URLError("connection refused")
        if self.refresh_status is not None:
            return self.refresh_status, None
        if form.get("client_id") != CLIENT_ID or form.get("client_secret") != self.client_secret:
            return 401, {"error": "unauthorized_client",
                         "error_description": "Invalid client or Invalid client credentials"}
        identity = self._refresh.get(form.get("refresh_token", ""))
        if form.get("grant_type") != "refresh_token" or identity is None:
            return 400, {"error": "invalid_grant", "error_description": "Invalid refresh token"}
        if form["refresh_token"] in self.lapsed:
            return 400, {"error": "invalid_grant", "error_description": self.lapsed_says}
        sub = identity.get("sub", "sub-ada")
        if sub in self.disabled or identity.get("sid", "sid-1") in self.ended:
            return 400, {"error": "invalid_grant", "error_description": "Session not active"}
        asked = form.get("scope")
        scopes = asked.split() if asked else [*oidc.SCOPES.split(), *self.scope_audiences]
        signed_in_with = self._granted[form["refresh_token"]]
        if self.sign_in_scopes_matter:
            # the client's default scopes always; an optional one only if the sign-in had it
            scopes = [*oidc.SCOPES.split(), *(
                scope for scope in scopes
                if scope in self.scope_audiences and scope in signed_in_with)]
        extra = [aud for scope, aud in self.scope_audiences.items() if scope in scopes]
        audience = [DELEGATED_AUDIENCE, *extra] if extra else DELEGATED_AUDIENCE
        access = self.access_token(**{"aud": audience, "scope": " ".join(scopes), **identity})
        self.access_tokens.append(access)
        answer = {"access_token": access, "expires_in": ACCESS_TOKEN_LIFESPAN_S,
                  "token_type": "Bearer",
                  "refresh_token": self._new_refresh_token(identity, signed_in_with)}
        if self.refresh_id_tokens and "openid" in scopes:
            # no nonce: nobody authenticated; the groups are those of this moment
            said = {key: value for key, value in identity.items() if key != "group_paths"}
            paths = self.groups_now.get(sub, identity.get("group_paths"))
            if paths:
                said["group_paths"] = paths
            answer["id_token"] = self.id_token(**said)
        return 200, answer

    def _revoke(self, form: dict[str, str]) -> tuple[int, Any]:
        self.revocations.append(dict(form))
        if self.down:
            raise urllib.error.URLError("connection refused")
        if form.get("client_id") != CLIENT_ID or form.get("client_secret") != self.client_secret:
            return 401, {"error": "unauthorized_client"}
        if self.revocation_status == 200:
            identity = self._refresh.pop(form.get("token", ""), None)
            if identity is not None and self.revocation_ends_session:
                self.ended.add(identity.get("sid", "sid-1"))
        return self.revocation_status, None

    def session_alive(self, access_token: str) -> bool:
        """What a verifier that confirms a token here is told (COA's entry does, for every
        request): whether the person and the provider session the token belongs to are
        still good."""
        claims = jwt.decode(access_token, options={"verify_signature": False})
        return claims.get("sub") not in self.disabled and claims.get("sid") not in self.ended

    def access_token(self, *, drop: tuple[str, ...] = (), **overrides: Any) -> str:
        """An access token as `launchpad-web`'s registration shapes it."""
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": DELEGATED_AUDIENCE,
            "azp": CLIENT_ID,
            "typ": "Bearer",
            "sub": "sub-ada",
            "sid": "sid-1",
            "iat": now,
            "exp": now + ACCESS_TOKEN_LIFESPAN_S,
            "jti": secrets.token_urlsafe(8),
            "email": "ada@acme-corp.com",
            "preferred_username": "ada",
            "groups": ["launchpad-users"],
            **overrides,
        }
        for name in drop:
            claims.pop(name, None)
        return self.sign(claims)

    # --- tokens --------------------------------------------------------------------

    def sign(self, claims: dict[str, Any], **headers: Any) -> str:
        return jwt.encode(
            claims, self.key, algorithm="RS256", headers={"kid": self.kid, **headers}
        )

    def id_token(self, *, drop: tuple[str, ...] = (), **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "sub": "sub-ada",
            "exp": now + 300,
            "iat": now,
            "auth_time": now,
            "sid": "sid-1",
            "email": "ada@acme-corp.com",
            "email_verified": True,
            "preferred_username": "ada",
            **overrides,
        }
        entered = claims.get("auth_time")
        if "iat" not in overrides and isinstance(entered, int) and entered > now:
            claims["iat"] = entered  # a token is not issued before the authentication it reports
        for name in (*drop, *(name for name, value in claims.items() if value is ABSENT)):
            claims.pop(name, None)
        return self.sign(claims)

    def logout_token(self, *, drop: tuple[str, ...] = (), **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": "sub-ada",
            "sid": "sid-1",
            "iat": now,
            "exp": now + 120,
            "jti": secrets.token_urlsafe(8),
            "events": {oidc.BACKCHANNEL_LOGOUT_EVENT: {}},
            **overrides,
        }
        for name in drop:
            claims.pop(name, None)
        return self.sign(claims)


def unsigned(claims: dict[str, Any]) -> str:
    """An `alg: none` token — what a relying party must never accept."""
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none', 'typ': 'JWT', 'kid': 'key-1'})}.{part(claims)}."
