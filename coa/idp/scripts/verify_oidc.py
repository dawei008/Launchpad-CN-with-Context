# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Scripted verification of the self-hosted identity provider: fifteen numbered requirements.

Run by ``idp/scripts/run_local.sh`` against a local Keycloak behind a TLS proxy
with a self-signed CA (``https://127.0.0.1:<port>/idp``). Each check prints one
line ``PASS|FAIL|INFO <requirement> <what>``; the process exits 1 on any FAIL.
The requirement numbers are this script's own.

Everything a browser would do goes through the proxy (the entry stand-in) with
the CA; only the admin calls and the "internal JWKS" check use Keycloak's own
HTTP port, as the deployed initializer and verifiers inside the VPC would.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import dataclasses
import hashlib
import html
import http.client
import json
import os
import re
import secrets
import ssl
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urljoin, urlsplit

import jwt  # type: ignore[import-not-found, unused-ignore]
import requests
import structlog  # type: ignore[import-not-found, unused-ignore]

# The library logs a full traceback for each expected TLS failure; keep the gate output readable.
structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(50))

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "init"))
# The entry's own token rules (coa_entry.tokens), run here against tokens the real provider issued.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "entry" / "src"))

import applications  # noqa: E402
import handler  # noqa: E402
import idp_init  # noqa: E402
import registration  # noqa: E402
from coa_common.auth import (  # type: ignore[import-untyped, import-not-found, unused-ignore]  # noqa: E402
    build_token_authorizer,
    resolve_oidc_ca_bundle,
)
from coa_entry import tokens as entry_tokens  # type: ignore[import-not-found, unused-ignore]  # noqa: E402

SCOPE = "openid email profile"  # exactly what the MCP proxy sends (and an agent's call renews with)
MCP_REDIRECT = "http://localhost:9876/oauth/callback"

ENV = dict(os.environ)
ORIGIN = ENV["IDP_ENTRY_ORIGIN"]
CA_FILE = ENV["IDP_GATE_CA_FILE"]
STATE_DIR = Path(ENV["IDP_GATE_STATE_DIR"])
CONFIG = idp_init.config_from_env(ENV)
ISSUER = CONFIG.public_issuer()
CLIENT_ID = CONFIG.client_id
# Path of the realm behind the entry; the realm's name is fixed (idp_init.REALM).
REALM_PATH = f"/idp/realms/{idp_init.REALM}"
# Where in-VPC verifiers fetch keys: the JWKS-only listener, not Keycloak's own port.
JWKS_ONLY_URL = f"{ENV['IDP_GATE_JWKS_ORIGIN']}{REALM_PATH}/protocol/openid-connect/certs"
# The one public client's callback: the MCP proxy's, on the person's own machine. No page of the
# entry or of the console has a callback; the gate's own sign-ins go through this client
# and read the code from the redirect instead of following it.
CLIENT_REDIRECT = MCP_REDIRECT
# An address at the entry's origin that is no client's callback: no code may be sent there.
UNREGISTERED_ENTRY_CALLBACK = f"{ORIGIN}/authenticate/"
# The first administrator: a login name, an e-mail, or both (idp_init.first_administrator).
ADMIN_LOGIN, ADMIN_EMAIL = idp_init.first_administrator(
    CONFIG, ENV.get("IDP_ADMIN_USERNAME"), ENV.get("IDP_ADMIN_EMAIL")
)
# The initial password gets the administrator in once and must be replaced
# (check_first_administrator does that); every later sign-in uses the one chosen then.
ADMIN_INITIAL_PASSWORD = ENV["IDP_ADMIN_PASSWORD"]
ADMIN_PASSWORD = ENV["IDP_GATE_ADMIN_NEW_PASSWORD"]

results: list[dict[str, str]] = []


def initialize_again(config: idp_init.IdpConfig, password: str) -> dict[str, Any]:
    """Run the initializer as a deployment does, naming the first administrator as this gate was told to."""
    return idp_init.initialize(
        config,
        admin_username=ENV.get("IDP_ADMIN_USERNAME"),
        admin_email=ENV.get("IDP_ADMIN_EMAIL"),
        admin_password=password,
    )


def record(status: str, requirement: str, what: str, detail: str = "") -> None:
    results.append({"status": status, "requirement": requirement, "what": what, "detail": detail})
    line = f"{status:4} {requirement:5} {what}"
    print(f"{line} -- {detail}" if detail else line)  # noqa: T201


def check(requirement: str, what: str, condition: bool, detail: str = "") -> bool:
    record("PASS" if condition else "FAIL", requirement, what, detail)
    return condition


def info(requirement: str, what: str, detail: str = "") -> None:
    record("INFO", requirement, what, detail)


class ProxyCallback(requests.adapters.BaseAdapter):
    """Stands for the MCP proxy's listener on the person's own machine: a redirect there ends the journey.

    The one public client's callback is a loopback address nobody listens on here. A sign-in that is
    followed to its end arrives there; this answers in the listener's place, so the last response's URL
    is the callback with whatever the provider put on it (a code, an error).
    """

    def send(self, request: requests.PreparedRequest, *_: Any, **__: Any) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.url = str(request.url)
        response.request = request
        response._content = b"the MCP proxy's callback"  # noqa: SLF001 - how a requests adapter fills a response
        return response

    def close(self) -> None:
        return None


def browser() -> requests.Session:
    """A session that trusts the gate CA, like a browser that accepted the certificate."""
    session = requests.Session()
    session.verify = CA_FILE
    session.mount(urlsplit(MCP_REDIRECT)._replace(path="").geturl(), ProxyCallback())
    return session


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_params(redirect_uri: str, challenge: str | None, scope: str = SCOPE) -> dict[str, str]:
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "scope": scope,
        "redirect_uri": redirect_uri,
        "state": secrets.token_urlsafe(8),
        "nonce": secrets.token_urlsafe(8),
    }
    if challenge:
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    return params


def login_form_action(page: str) -> str | None:
    match = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page) or re.search(
        r'<form[^>]*action="([^"]+)"[^>]*id="kc-form-login"', page
    )
    return html.unescape(match.group(1)) if match else None


def login(
    discovery: dict[str, Any],
    *,
    email: str,
    password: str,
    redirect_uri: str = CLIENT_REDIRECT,
    session: requests.Session | None = None,
    client_id: str = CLIENT_ID,
    scope: str = SCOPE,
    client_secret: str | None = None,
) -> tuple[dict[str, Any], requests.Session, str]:
    """Authorization Code + PKCE (S256) through the entry. Returns (token response, session, form action).

    With *client_secret* the code is exchanged the way a confidential client's back end does.
    """
    session = session or browser()
    verifier, challenge = pkce()
    params = {**authorize_params(redirect_uri, challenge, scope), "client_id": client_id}
    page = session.get(discovery["authorization_endpoint"], params=params)
    page.raise_for_status()
    action = login_form_action(page.text)
    if not action:
        raise RuntimeError("login form not found")
    posted = session.post(action, data={"username": email, "password": password}, allow_redirects=False)
    location = posted.headers.get("Location", "")
    if posted.status_code != 302 or not location.startswith(redirect_uri):
        raise RuntimeError(f"login did not redirect to the client: HTTP {posted.status_code} {location[:80]}")
    code = parse_qs(urlsplit(location).query)["code"][0]
    token = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            **({"client_secret": client_secret} if client_secret else {}),
        },
    )
    token.raise_for_status()
    return token.json(), session, action


def raw_get(base: str, target: str) -> tuple[int, bytes]:
    """GET *target* exactly as written (no client-side path normalization)."""
    parsed = urlsplit(base)
    if parsed.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            parsed.hostname or "", parsed.port, context=ssl.create_default_context(cafile=CA_FILE), timeout=10
        )
    else:
        connection = http.client.HTTPConnection(parsed.hostname or "", parsed.port, timeout=10)
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def token_request(discovery_or_url: dict[str, Any] | str, data: dict[str, str]) -> requests.Response:
    url = discovery_or_url if isinstance(discovery_or_url, str) else discovery_or_url["token_endpoint"]
    return requests.post(url, data=data, timeout=10, verify=CA_FILE)


def unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return jwt.get_unverified_header(token), jwt.decode(token, options={"verify_signature": False})


def differences(before: Any, after: Any, path: str = "") -> list[str]:
    """Paths at which two JSON values differ (for a readable failure message)."""
    if isinstance(before, dict) and isinstance(after, dict):
        found: list[str] = []
        for key in sorted(set(before) | set(after)):
            found += differences(before.get(key), after.get(key), f"{path}.{key}")
        return found
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        found = []
        for index, (left, right) in enumerate(zip(before, after, strict=True)):
            found += differences(left, right, f"{path}[{index}]")
        return found
    return [] if before == after else [path or "."]


def admin_snapshot(admin: idp_init.KeycloakAdmin) -> dict[str, Any]:
    """Realm, client and mapper configuration as the Admin API reports it."""
    _s, _h, realm = admin.request("GET", f"/{idp_init.REALM}")
    _s, _h, clients = admin.request("GET", f"/{idp_init.REALM}/clients", query={"clientId": CLIENT_ID})
    _s, _h, profile = admin.request("GET", f"/{idp_init.REALM}/users/profile")
    client = clients[0]
    # The server returns these sets in no fixed order.
    for key in ("defaultClientScopes", "optionalClientScopes", "redirectUris", "webOrigins"):
        client[key] = sorted(client.get(key, []))
    return {"realm": realm, "client": client, "profile": profile}


# ── checks ───────────────────────────────────────────────────────────────────


def check_discovery() -> dict[str, Any]:
    url = f"{ISSUER}/.well-known/openid-configuration"
    try:
        requests.get(url, timeout=10)
        check("R2", "without the CA the entry certificate is not trusted", False, "request succeeded")
    except requests.exceptions.SSLError:
        check("R2", "without the CA the entry certificate is not trusted", True, "SSLError as expected")
    resp = requests.get(url, timeout=10, verify=CA_FILE)
    check("R1", "discovery document at {issuer}/.well-known/openid-configuration", resp.status_code == 200, url)
    discovery: dict[str, Any] = resp.json()
    check(
        "R1",
        "discovery issuer equals the configured issuer byte for byte",
        discovery["issuer"] == ISSUER,
        discovery["issuer"],
    )
    check(
        "R1",
        "issuer has no trailing slash and starts with <origin>/idp",
        not ISSUER.endswith("/") and ISSUER.startswith(f"{ORIGIN}/idp/"),
    )
    check(
        "R2",
        "issuer is HTTPS on an IP literal with a port and a path",
        bool(re.fullmatch(r"https://\d+\.\d+\.\d+\.\d+:\d+/idp/realms/[a-z]+", ISSUER)),
        ISSUER,
    )
    endpoints = [
        "authorization_endpoint",
        "token_endpoint",
        "jwks_uri",
        "end_session_endpoint",
        "revocation_endpoint",
        "userinfo_endpoint",
    ]
    missing = [e for e in endpoints if e not in discovery]
    check(
        "R1",
        "discovery lists authorization, token, JWKS, end-session, revocation, userinfo",
        not missing,
        f"missing: {missing}",
    )
    foreign = [e for e in endpoints if e in discovery and not str(discovery[e]).startswith(f"{ORIGIN}/idp/")]
    check(
        "R11",
        "every endpoint a browser calls is on the entry origin (same-origin, no CORS needed)",
        not foreign,
        f"foreign: {foreign}",
    )
    check(
        "R8",
        "discovery advertises S256 PKCE and the code grant",
        "S256" in discovery.get("code_challenge_methods_supported", [])
        and "authorization_code" in discovery.get("grant_types_supported", []),
    )
    check(
        "R5",
        "discovery advertises RS256 for ID tokens",
        "RS256" in discovery.get("id_token_signing_alg_values_supported", []),
    )

    # The issuer does not follow the Host header of whoever asks.
    direct = requests.get(
        f"{CONFIG.base_url}/realms/{idp_init.REALM}/.well-known/openid-configuration",
        headers={"Host": "attacker.example:9999"},
        timeout=10,
    )
    check(
        "R4",
        "issuer is fixed: a request with another Host header still gets the configured issuer",
        direct.status_code == 200 and direct.json()["issuer"] == ISSUER,
        direct.json().get("issuer", ""),
    )
    return discovery


def check_jwks(discovery: dict[str, Any]) -> dict[str, Any]:
    jwks = requests.get(discovery["jwks_uri"], timeout=10, verify=CA_FILE).json()
    sig_keys = [k for k in jwks["keys"] if k.get("use") == "sig"]
    check(
        "R5",
        "JWKS has an RSA signing key with a kid",
        any(k.get("kty") == "RSA" and k.get("kid") and k.get("alg") == "RS256" for k in sig_keys),
        json.dumps([{x: k.get(x) for x in ("kid", "kty", "alg", "use")} for k in jwks["keys"]]),
    )
    return jwks


def check_first_administrator(discovery: dict[str, Any]) -> None:
    """The first administrator, named by a login name: first sign-in, forced password change, what COA sees.

    Runs before every other sign-in: the initial password works exactly once, here.
    """
    admin = idp_init.KeycloakAdmin(CONFIG)
    user = idp_init.find_user_by_username(admin, CONFIG, ADMIN_LOGIN) or {}
    check(
        "admin",
        "the first administrator is the account with the deployment's login name; it has an address, marked verified",
        user.get("username") == ADMIN_LOGIN
        and user.get("email") == ADMIN_EMAIL
        and user.get("emailVerified") is True
        and user.get("enabled") is True,
        f"username={user.get('username')} email={user.get('email')} emailVerified={user.get('emailVerified')}",
    )
    session = browser()
    verifier, challenge = pkce()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, challenge))
    posted = session.post(
        login_form_action(page.text) or "",
        data={"username": ADMIN_LOGIN, "password": ADMIN_INITIAL_PASSWORD},
        allow_redirects=True,
    )
    update_form = re.search(r'<form[^>]*id="kc-passwd-update-form"[^>]*action="([^"]+)"', posted.text) or re.search(
        r'<form[^>]*action="([^"]+)"[^>]*id="kc-passwd-update-form"', posted.text
    )
    check(
        "admin",
        f"signing in as {ADMIN_LOGIN!r} with the initial password is accepted and yields no code: "
        "a new password must be chosen first (not stopped at e-mail verification or a profile form)",
        update_form is not None and "code=" not in posted.url,
        f"HTTP {posted.status_code} at {urlsplit(posted.url).path}",
    )
    change = session.post(
        urljoin(posted.url, html.unescape(update_form.group(1)) if update_form else ""),
        data={"password-new": ADMIN_PASSWORD, "password-confirm": ADMIN_PASSWORD},
        allow_redirects=False,
    )
    code = parse_qs(urlsplit(change.headers.get("Location", "")).query).get("code", [""])[0]
    exchanged = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    tokens = exchanged.json() if exchanged.status_code == 200 else {}
    claims = unverified(tokens["id_token"])[1] if "id_token" in tokens else {}
    check(
        "admin",
        "after choosing a password the administrator is signed in through the public client: "
        "the login name, the address (verified) and the Admin group are in the ID token",
        claims.get("preferred_username") == ADMIN_LOGIN
        and claims.get("email") == ADMIN_EMAIL
        and claims.get("email_verified") is True
        and claims.get(idp_init.GROUP_CLAIM) == [CONFIG.admin_group],
        f"preferred_username={claims.get('preferred_username')} email={claims.get('email')} "
        f"groups={claims.get(idp_init.GROUP_CLAIM)}",
    )
    if "id_token" in tokens:
        result = build_token_authorizer(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            group_claim_name=idp_init.GROUP_CLAIM,
            require_id_token=True,
            ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
        ).validate(f"Bearer {tokens['id_token']}")
        check(
            "admin",
            "COA's verifier accepts that token: the principal is the address, and the group is the one "
            "claimsMappings turns into platform-admin (the administration pages)",
            result.principal_id == ADMIN_EMAIL and result.groups == [CONFIG.admin_group],
            f"principal={result.principal_id} groups={result.groups}",
        )
    try:
        login(discovery, email=ADMIN_LOGIN, password=ADMIN_INITIAL_PASSWORD)
        check("admin", "the initial password no longer signs in", False, "a code was issued")
    except RuntimeError as exc:
        check("admin", "the initial password no longer signs in", True, str(exc)[:60])
    again, _session, _action = login(discovery, email=ADMIN_LOGIN, password=ADMIN_PASSWORD)
    check(
        "admin",
        "the chosen password signs in directly from then on, by login name",
        "id_token" in again,
    )
    if ADMIN_EMAIL != ADMIN_LOGIN:
        by_address, _session, _action = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
        check("admin", "and by the address as well", "id_token" in by_address)
    _s, _h, realm = admin.request("GET", f"/{idp_init.REALM}")
    check(
        "admin",
        "the realm keeps the login name apart from the e-mail and lets either sign in; no user can edit either",
        realm.get("registrationEmailAsUsername") is False
        and realm.get("loginWithEmailAllowed") is True
        and realm.get("editUsernameAllowed") is False,
    )


def check_code_flow(discovery: dict[str, Any], jwks: dict[str, Any]) -> tuple[dict[str, Any], requests.Session]:
    tokens, session, action = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
    check(
        "R8",
        "Authorization Code + PKCE S256 with a public client (no secret) returns tokens",
        "id_token" in tokens and "access_token" in tokens,
    )
    check(
        "R11",
        "the login form posts back to the entry origin",
        action.startswith(f"{ORIGIN}/idp/"),
        action.split("?")[0],
    )

    header, claims = unverified(tokens["id_token"])
    check(
        "R5",
        "ID token is RS256 and carries a kid that is in the JWKS",
        header.get("alg") == "RS256" and header.get("kid") in [k["kid"] for k in jwks["keys"]],
        f"alg={header.get('alg')} kid={header.get('kid')}",
    )
    check("R1", "ID token iss equals the configured issuer", claims.get("iss") == ISSUER, str(claims.get("iss")))
    aud = claims.get("aud")
    check("R6", "ID token aud is the client id", aud == CLIENT_ID or aud == [CLIENT_ID], json.dumps(aud))
    check(
        "R6",
        "ID token has sub, a non-empty email, and exp",
        bool(claims.get("sub")) and claims.get("email") == ADMIN_EMAIL and isinstance(claims.get("exp"), int),
        f"email={claims.get('email')} email_verified={claims.get('email_verified')}",
    )
    check(
        "R7",
        "groups claim is a JSON array of bare group names in the ID token for scope 'openid email profile'",
        claims.get(idp_init.GROUP_CLAIM) == [CONFIG.admin_group],
        json.dumps(claims.get(idp_init.GROUP_CLAIM)),
    )
    check(
        "R6",
        "header typ is not an access-token type and there is no token_use claim",
        str(header.get("typ", "")).lower() not in ("at+jwt", "application/at+jwt") and "token_use" not in claims,
        f"typ={header.get('typ')}",
    )
    lifetime = claims["exp"] - claims["iat"]
    # exp and iat are stamped by separate clock reads, so the difference can be a second or two short.
    check(
        "R14",
        "ID token lifetime is 60 minutes (3590-3600 s measured as exp - iat)",
        idp_init.MCP_TOKEN_LIFESPAN_S - 10 <= lifetime <= idp_init.MCP_TOKEN_LIFESPAN_S,
        f"{lifetime}s",
    )

    # Refresh without offline_access.
    refresh_token = tokens.get("refresh_token")
    check(
        "R10",
        "a refresh token is issued without the offline_access scope",
        bool(refresh_token),
        f"scope returned: {tokens.get('scope')}",
    )
    check(
        "R14",
        "refresh token lives as long as the idle SSO session (24 h)",
        tokens.get("refresh_expires_in") == idp_init.SSO_SESSION_IDLE_S,
        f"{tokens.get('refresh_expires_in')}s",
    )
    refreshed = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID},
        timeout=10,
        verify=CA_FILE,
    )
    ok = refreshed.status_code == 200 and "id_token" in refreshed.json()
    check(
        "R10",
        "grant_type=refresh_token with client_id only returns a new ID token",
        ok,
        f"HTTP {refreshed.status_code}",
    )
    if ok:
        _h, new_claims = unverified(refreshed.json()["id_token"])
        check(
            "R10",
            "the refreshed ID token still has email, aud and groups",
            new_claims.get("email") == ADMIN_EMAIL
            and new_claims.get(idp_init.GROUP_CLAIM) == [CONFIG.admin_group]
            and new_claims.get("aud") in (CLIENT_ID, [CLIENT_ID]),
        )
        check(
            "R10",
            "the refresh token can be used again (no rotation)",
            requests.post(
                discovery["token_endpoint"],
                data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID},
                timeout=10,
                verify=CA_FILE,
            ).status_code
            == 200,
        )
    return tokens, session


def check_entry_surface(discovery: dict[str, Any]) -> None:
    """What the entry forwards: the shared realm and static resources, nothing else under /idp."""
    session = browser()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
    cookies = [(c.name, c.path, c.secure) for c in session.cookies]
    check(
        "R11",
        f"identity-provider cookies are Secure and scoped to {REALM_PATH}/, away from the entry's pages and the API",
        bool(cookies)
        and all(path.startswith(f"/idp/realms/{idp_init.REALM}/") and secure for _n, path, secure in cookies),
        json.dumps([(n, p) for n, p, _s in cookies]),
    )
    assets = sorted(set(re.findall(r'(?:href|src)="([^"]*/idp/resources/[^"]+)"', page.text)))
    statuses = {session.get(a if a.startswith("http") else f"{ORIGIN}{a}").status_code for a in assets}
    foreign = [a for a in assets if a.startswith("http") and not a.startswith(f"{ORIGIN}/idp/resources/")]
    check(
        "R11",
        "the login page loads its styles and scripts from <origin>/idp/resources/ only",
        bool(assets) and statuses == {200} and not foreign,
        f"{len(assets)} assets, statuses {sorted(statuses)}",
    )
    account = session.get(f"{ISSUER}/account/")
    check(
        "soft",
        "account page (self-service password change) is served through the entry",
        account.status_code == 200,
        f"HTTP {account.status_code}",
    )
    for path in (
        "/idp/admin/",
        "/idp/admin/realms",
        "/idp/realms/master/.well-known/openid-configuration",
        "/idp/health/ready",
        "/idp/metrics",
    ):
        resp = requests.get(f"{ORIGIN}{path}", timeout=10, verify=CA_FILE, allow_redirects=False)
        check("fwd", f"not reachable through the entry: {path}", resp.status_code == 404, f"HTTP {resp.status_code}")


def check_path_normalization() -> None:
    """The entry refuses non-normalized paths itself; it does not rely on Keycloak to."""
    cases = (
        f"{REALM_PATH}/../../admin/realms",
        "/idp/resources/../admin/realms",
        f"{REALM_PATH}/../master/.well-known/openid-configuration",
        f"{REALM_PATH}/%2e%2e/%2e%2e/admin/realms",
        f"{REALM_PATH}/%2E%2E/master/.well-known/openid-configuration",
        f"{REALM_PATH}/..%2f..%2fadmin/realms",
        f"{REALM_PATH}/%252e%252e/admin/realms",
        f"{REALM_PATH}/..;/..;/admin/realms",
        f"{REALM_PATH}/..\\..\\admin\\realms",
        f"{REALM_PATH}//protocol/openid-connect/certs",
        "/idp/./admin/realms",
        "//idp/admin/realms",
        "/idp//admin/realms",
        "/idp/Admin/realms",
        "/IDP/admin/realms",
    )
    for target in cases:
        status, body = raw_get(ORIGIN, target)
        check(
            "fwd",
            f"refused by the entry itself, not forwarded: {target}",
            status == 404 and b"refused by the entry" in body,
            f"HTTP {status}",
        )


def check_all_clients_refuse_direct_grants(discovery: dict[str, Any]) -> None:
    """No client of either realm hands out tokens for a password or for client credentials."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    _s, _h, clients = admin.request("GET", f"/{idp_init.REALM}/clients")
    enabled = sorted(c["clientId"] for c in clients if c.get("enabled"))
    check(
        "R8",
        "enabled clients in the realm are exactly the MCP proxy's, the account pages and the bearer-only role holder",
        enabled == sorted([CLIENT_ID, "account", "account-console", "realm-management"]),
        json.dumps(enabled),
    )
    lax = [
        c["clientId"]
        for c in clients
        if c.get("directAccessGrantsEnabled") or c.get("implicitFlowEnabled") or c.get("serviceAccountsEnabled")
    ]
    check(
        "R8", "no client in the realm has the password grant, the implicit flow or a service account", not lax, str(lax)
    )
    for client in clients:
        client_id = client["clientId"]
        by_password = token_request(
            discovery,
            {
                "grant_type": "password",
                "client_id": client_id,
                "username": ADMIN_EMAIL,
                "password": ADMIN_PASSWORD,
                "scope": SCOPE,
            },
        )
        by_credentials = token_request(discovery, {"grant_type": "client_credentials", "client_id": client_id})
        refused = all(
            r.status_code in (400, 401, 403) and "access_token" not in r.text for r in (by_password, by_credentials)
        )
        check(
            "R8",
            f"password and client-credentials grants are refused through the entry for client {client_id}",
            refused,
            f"password HTTP {by_password.status_code}, client_credentials HTTP {by_credentials.status_code}",
        )

    # The master realm is not reachable through the entry; audited on Keycloak's own port.
    _s, _h, master = admin.request("GET", "/master")
    check("R12", "brute-force protection is on in the master realm", master.get("bruteForceProtected") is True)
    _s, _h, master_clients = admin.request("GET", "/master/clients")
    master_enabled = sorted(c["clientId"] for c in master_clients if c.get("enabled") and not c.get("bearerOnly"))
    check(
        "R8",
        "the only enabled non-bearer client in the master realm is the bootstrap service account",
        master_enabled == [CONFIG.bootstrap_client_id],
        json.dumps(master_enabled),
    )
    master_token = f"{CONFIG.base_url}/realms/master/protocol/openid-connect/token"
    for client in master_clients:
        client_id = client["clientId"]
        if client_id == CONFIG.bootstrap_client_id:
            continue
        by_password = requests.post(
            master_token,
            data={"grant_type": "password", "client_id": client_id, "username": "admin", "password": ADMIN_PASSWORD},
            timeout=10,
        )
        by_credentials = requests.post(
            master_token, data={"grant_type": "client_credentials", "client_id": client_id}, timeout=10
        )
        refused = all(
            r.status_code in (400, 401, 403) and "access_token" not in r.text for r in (by_password, by_credentials)
        )
        check(
            "R8",
            f"master realm, client {client_id}: password and client-credentials grants are refused",
            refused,
            f"password HTTP {by_password.status_code}, client_credentials HTTP {by_credentials.status_code}",
        )


def check_offline_access(discovery: dict[str, Any]) -> None:
    """Asking for offline_access must not produce a token that outlives the session."""
    session = browser()
    verifier, challenge = pkce()
    page = session.get(
        discovery["authorization_endpoint"],
        params=authorize_params(CLIENT_REDIRECT, challenge, f"{SCOPE} offline_access"),
        allow_redirects=False,
    )
    action = login_form_action(page.text)
    if action is None:
        error = parse_qs(urlsplit(page.headers.get("Location", "")).query).get("error", [""])[0]
        check(
            "R10",
            "a request for offline_access is refused before sign-in with invalid_scope",
            page.status_code == 302 and error == "invalid_scope",
            f"HTTP {page.status_code} error={error}",
        )
        return
    posted = session.post(action, data={"username": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, allow_redirects=False)
    code = parse_qs(urlsplit(posted.headers.get("Location", "")).query).get("code", [""])[0]
    response = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    tokens = response.json() if response.status_code == 200 else {}
    refresh = tokens.get("refresh_token")
    refresh_type = unverified(refresh)[1].get("typ") if refresh else None
    check(
        "R10",
        "asking for offline_access yields no offline token: scope ignored, refresh token session-bound",
        refresh_type != "Offline"
        and "offline_access" not in str(tokens.get("scope", ""))
        and tokens.get("refresh_expires_in", 0) <= idp_init.SSO_SESSION_IDLE_S,
        f"token HTTP {response.status_code}, scope={tokens.get('scope')!r}, refresh typ={refresh_type}, "
        f"refresh_expires_in={tokens.get('refresh_expires_in')}",
    )


def check_email_is_not_self_editable(discovery: dict[str, Any]) -> None:
    """E-mail is COA's authorization principal: a signed-in user must not be able to change it."""
    account_url = f"{ISSUER}/account/"
    tokens, session, _a = login(
        discovery,
        email=ADMIN_EMAIL,
        password=ADMIN_PASSWORD,
        client_id="account-console",
        redirect_uri=account_url,
        scope="openid",
    )
    headers = {"Authorization": f"Bearer {tokens['access_token']}", "Accept": "application/json"}
    current = session.get(account_url, headers=headers)
    check(
        "R12",
        "the account API answers the signed-in user with their own profile (so the next check is meaningful)",
        current.status_code == 200 and current.json().get("email") == ADMIN_EMAIL,
        f"HTTP {current.status_code}",
    )
    wanted = "someone-else@example.com"
    profile = current.json() if current.status_code == 200 else {}
    attempt = session.post(
        account_url,
        headers={**headers, "Content-Type": "application/json"},
        json={**profile, "email": wanted, "username": wanted},
    )
    admin = idp_init.KeycloakAdmin(CONFIG)
    still_there = idp_init.find_user(admin, CONFIG, ADMIN_EMAIL) or {}
    check(
        "R12",
        "a user's attempt to change their own e-mail and user name through the account API changes nothing",
        bool(still_there)
        and still_there["username"] == ADMIN_LOGIN
        and idp_init.find_user(admin, CONFIG, wanted) is None,
        f"attempt answered HTTP {attempt.status_code}",
    )
    _v, challenge = pkce()
    for action_name in ("UPDATE_EMAIL", "UPDATE_PROFILE"):
        page = session.get(
            discovery["authorization_endpoint"],
            params={**authorize_params(CLIENT_REDIRECT, challenge), "kc_action": action_name},
        )
        inputs = {name: tag for tag, name in re.findall(r'(<input[^>]*name="([^"]+)"[^>]*>)', page.text)}
        # A field the user may see but not change is rendered disabled. What counts is that
        # nothing the user can submit changes the e-mail or the login name.
        editable = sorted(
            name
            for name, tag in inputs.items()
            if name in ("email", "username") and not re.search(r"\s(disabled|readonly)\b", tag)
        )
        check(
            "R12",
            f"the {action_name} action offers the user no editable e-mail or user-name field",
            not editable,
            f"HTTP {page.status_code}, fields {sorted(inputs)}, editable among them: {editable}; "
            f"e-mail field: {re.sub(r'value=\"[^\"]*\"', 'value=…', inputs.get('email', '-'))[:200]}",
        )
        form = re.search(r'<form[^>]*id="kc-update-profile-form"[^>]*action="([^"]+)"', page.text) or re.search(
            r'<form[^>]*action="([^"]+)"[^>]*id="kc-update-profile-form"', page.text
        )
        if form:
            # Whatever the page shows, a hand-made submission with another address and name must change neither.
            forged = session.post(
                urljoin(page.url, html.unescape(form.group(1))),
                data={"email": wanted, "username": "someone-else", "firstName": "A", "lastName": "B"},
                allow_redirects=False,
            )
            after = idp_init.find_user_by_username(admin, CONFIG, ADMIN_LOGIN) or {}
            check(
                "R12",
                f"a forged {action_name} submission with another e-mail and user name changes neither",
                after.get("email") == ADMIN_EMAIL
                and after.get("username") == ADMIN_LOGIN
                and idp_init.find_user(admin, CONFIG, wanted) is None
                and idp_init.find_user_by_username(admin, CONFIG, "someone-else") is None,
                f"submission answered HTTP {forged.status_code}; e-mail now {after.get('email')}",
            )


def check_jwks_only_listener(discovery: dict[str, Any], jwks: dict[str, Any]) -> None:
    """The port verifiers are admitted to serves the key document and nothing else."""
    base = ENV["IDP_GATE_JWKS_ORIGIN"]
    certs = urlsplit(JWKS_ONLY_URL).path
    status, body = raw_get(base, certs)
    served = json.loads(body) if status == 200 else {}
    check(
        "jwks",
        "the JWKS-only port serves the realm's key document, identical to the public one",
        status == 200 and sorted(k["kid"] for k in served.get("keys", [])) == sorted(k["kid"] for k in jwks["keys"]),
        f"HTTP {status} {JWKS_ONLY_URL}",
    )
    for target in (
        "/",
        "/idp/admin/",
        "/idp/admin/realms",
        "/idp/realms/master/.well-known/openid-configuration",
        "/idp/realms/master/protocol/openid-connect/certs",
        f"{REALM_PATH}/.well-known/openid-configuration",
        f"{REALM_PATH}/protocol/openid-connect/auth",
        f"{REALM_PATH}/protocol/openid-connect/token",
        f"{REALM_PATH}/account/",
        f"{certs}/",
        f"{certs}/../token",
        f"{certs}/../../../../../admin/realms",
        f"{REALM_PATH}/protocol/openid-connect/certs/..%2f..%2f..%2f..%2fadmin/realms",
        f"{REALM_PATH}/../master/protocol/openid-connect/certs",
        "/idp/health/ready",
    ):
        status, _body = raw_get(base, target)
        check("jwks", f"the JWKS-only port answers 404 for {target}", status == 404, f"HTTP {status}")
    posted = requests.post(
        JWKS_ONLY_URL, data={"grant_type": "client_credentials", "client_id": CONFIG.bootstrap_client_id}, timeout=10
    )
    check(
        "jwks",
        "the JWKS-only port refuses anything but GET",
        posted.status_code in (403, 405),
        f"HTTP {posted.status_code}",
    )
    spoofed = requests.get(
        JWKS_ONLY_URL, headers={"X-Forwarded-Host": "attacker.example", "Host": "attacker.example"}, timeout=10
    )
    check(
        "jwks",
        "caller-supplied Host and forwarding headers do not change what the JWKS-only port returns",
        spoofed.status_code == 200 and spoofed.json() == served,
    )


def check_negative_flows(discovery: dict[str, Any]) -> None:
    session = browser()
    no_pkce = session.get(
        discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, None), allow_redirects=False
    )
    location = no_pkce.headers.get("Location", "")
    check(
        "R8",
        "an authorization request without a PKCE challenge is refused",
        no_pkce.status_code in (302, 400)
        and login_form_action(no_pkce.text) is None
        and ("error=" in location or no_pkce.status_code == 400),
        f"HTTP {no_pkce.status_code} {parse_qs(urlsplit(location).query).get('error_description', [''])[0]}",
    )

    _v, challenge = pkce()
    plain = authorize_params(CLIENT_REDIRECT, challenge)
    plain["code_challenge_method"] = "plain"
    resp = session.get(discovery["authorization_endpoint"], params=plain, allow_redirects=False)
    check("R8", "the 'plain' PKCE method is refused", login_form_action(resp.text) is None, f"HTTP {resp.status_code}")

    # A correct login but the wrong verifier at the token endpoint.
    session = browser()
    _verifier, challenge = pkce()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, challenge))
    posted = session.post(
        login_form_action(page.text) or "",
        data={"username": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        allow_redirects=False,
    )
    code = parse_qs(urlsplit(posted.headers["Location"]).query)["code"][0]
    wrong = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": secrets.token_urlsafe(48),
        },
    )
    check(
        "R8",
        "a wrong PKCE verifier is refused at the token endpoint",
        wrong.status_code == 400,
        f"HTTP {wrong.status_code} {wrong.json().get('error')}",
    )

    bad_password = browser()
    page = bad_password.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, challenge))
    posted = bad_password.post(
        login_form_action(page.text) or "",
        data={"username": ADMIN_EMAIL, "password": "wrong-" + secrets.token_hex(6)},
        allow_redirects=False,
    )
    check(
        "R12",
        "a wrong password does not sign in",
        posted.status_code == 200 and "Location" not in posted.headers,
        f"HTTP {posted.status_code}",
    )

    grant = requests.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "password",
            "client_id": CLIENT_ID,
            "username": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "scope": SCOPE,
        },
        timeout=10,
        verify=CA_FILE,
    )
    check(
        "R8",
        "the password grant is disabled on the client",
        grant.status_code in (400, 401),
        f"HTTP {grant.status_code} {grant.json().get('error')}",
    )


def check_redirect_uris(discovery: dict[str, Any]) -> None:
    tokens, _s, _a = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD, redirect_uri=MCP_REDIRECT)
    check(
        "R9", "the MCP loopback redirect http://localhost:9876/oauth/callback completes the flow", "id_token" in tokens
    )
    _v, challenge = pkce()
    for bad in (
        f"{ORIGIN}/somewhere-else/",
        "https://attacker.example/authenticate/",
        "http://localhost:9999/oauth/callback",
    ):
        resp = browser().get(
            discovery["authorization_endpoint"], params=authorize_params(bad, challenge), allow_redirects=False
        )
        check(
            "R9",
            f"unregistered redirect URI is refused: {bad}",
            resp.status_code == 400 and login_form_action(resp.text) is None,
            f"HTTP {resp.status_code}",
        )


def check_logout_and_revocation(discovery: dict[str, Any]) -> None:
    tokens, session, _a = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
    # The public client is the MCP proxy's: no page signs out through it, so it names nowhere to land
    # after a logout. The entry's root is refused like any other address, and the session the
    # request tried to end is still there.
    logout_uri = f"{ORIGIN}/"
    web_style = session.get(
        discovery["end_session_endpoint"],
        params={"client_id": CLIENT_ID, "post_logout_redirect_uri": logout_uri},
        allow_redirects=False,
    )
    still_signed_in = session.get(
        discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]), allow_redirects=False
    )
    check(
        "R9",
        "a logout that asks to land on the entry's root (not a registered address) is refused, and ends nothing",
        web_style.status_code == 400
        and "Location" not in web_style.headers
        and "code=" in still_signed_in.headers.get("Location", ""),
        f"HTTP {web_style.status_code}; then HTTP {still_signed_in.status_code}",
    )
    hinted = session.get(
        discovery["end_session_endpoint"], params={"id_token_hint": tokens["id_token"]}, allow_redirects=False
    )
    after_logout = session.get(
        discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]), allow_redirects=False
    )
    check(
        "R9",
        "a logout with the ID token and no address to land on ends the session at once: the provider's own page "
        "is shown, and the next authorization request gets the login form",
        hinted.status_code == 200
        and "Location" not in hinted.headers
        and login_form_action(after_logout.text) is not None,
        f"HTTP {hinted.status_code}; then HTTP {after_logout.status_code}",
    )
    bad = browser().get(
        discovery["end_session_endpoint"],
        params={"client_id": CLIENT_ID, "post_logout_redirect_uri": "https://attacker.example/"},
        allow_redirects=False,
    )
    check(
        "R9", "an unregistered post-logout redirect URI is refused", bad.status_code == 400, f"HTTP {bad.status_code}"
    )

    tokens, _s, _a = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
    revoked = requests.post(
        discovery["revocation_endpoint"],
        data={"token": tokens["refresh_token"], "client_id": CLIENT_ID},
        timeout=10,
        verify=CA_FILE,
    )
    after = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": CLIENT_ID},
        timeout=10,
        verify=CA_FILE,
    )
    check(
        "soft",
        "a public client's revocation call (token + client_id) works and the refresh token is dead afterwards",
        revoked.status_code == 200 and after.status_code == 400,
        f"revoke HTTP {revoked.status_code}, refresh afterwards HTTP {after.status_code}",
    )


def acao(response: requests.Response) -> str | None:
    return response.headers.get("Access-Control-Allow-Origin")


def check_cors(discovery: dict[str, Any]) -> None:
    same = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "refresh_token", "refresh_token": "x", "client_id": CLIENT_ID},
        headers={"Origin": ORIGIN},
        timeout=10,
        verify=CA_FILE,
    )
    other = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "refresh_token", "refresh_token": "x", "client_id": CLIENT_ID},
        headers={"Origin": "https://attacker.example"},
        timeout=10,
        verify=CA_FILE,
    )
    check(
        "R11",
        "no origin is granted CORS access to the token endpoint for the public client: not the entry's own "
        "(no page of it signs in any more), not a foreign one",
        acao(same) is None and acao(other) is None,
        f"Origin={ORIGIN} -> ACAO={acao(same)}; foreign origin -> ACAO={acao(other)}",
    )
    # The key document is public data. What Keycloak answers a foreign origin there is
    # recorded literally, through the entry and through the JWKS-only listener.
    foreign = {"Origin": "https://attacker.example"}
    via_entry = requests.get(discovery["jwks_uri"], headers=foreign, timeout=10, verify=CA_FILE)
    via_listener = requests.get(JWKS_ONLY_URL, headers=foreign, timeout=10)
    observed = {
        name: {
            "status": r.status_code,
            "Access-Control-Allow-Origin": r.headers.get("Access-Control-Allow-Origin"),
            "Access-Control-Allow-Credentials": r.headers.get("Access-Control-Allow-Credentials"),
        }
        for name, r in (("entry", via_entry), ("jwks-only listener", via_listener))
    }
    check(
        "R11",
        "the JWKS endpoint answers a foreign Origin the same way through the entry and the JWKS-only listener "
        "(literal answer recorded; the key document is public)",
        via_entry.status_code == 200 and observed["entry"] == observed["jwks-only listener"],
        json.dumps(observed),
    )


def check_users_and_config(discovery: dict[str, Any]) -> None:
    admin = idp_init.KeycloakAdmin(CONFIG)
    user = idp_init.find_user(admin, CONFIG, ADMIN_EMAIL) or {}
    check(
        "R12",
        "the first admin exists, enabled, with a verified e-mail and the login name the deployment gave",
        bool(user) and user["enabled"] and user["emailVerified"] and user["username"] == ADMIN_LOGIN,
    )
    _s, _h, groups = admin.request("GET", f"/{idp_init.REALM}/users/{user['id']}/groups")
    check("R12", "the first admin is in the Admin group", [g["name"] for g in groups] == [CONFIG.admin_group])

    status, _h, _b = admin.request(
        "POST",
        f"/{idp_init.REALM}/users",
        {"username": "someone-else", "email": ADMIN_EMAIL, "enabled": True},
        allow=(409,),
    )
    check("R12", "a second user with the same e-mail is refused", status == 409, f"HTTP {status}")

    snapshot = admin_snapshot(admin)
    email_attr = next(a for a in snapshot["profile"]["attributes"] if a["name"] == "email")
    check(
        "R12",
        "e-mail is editable by administrators only (user profile) and the user name cannot be edited",
        email_attr["permissions"]["edit"] == ["admin"]
        and snapshot["realm"]["editUsernameAllowed"] is False
        and snapshot["realm"]["registrationAllowed"] is False,
        json.dumps(email_attr["permissions"]),
    )
    check(
        "R8",
        "the client is public, code flow only",
        snapshot["client"]["publicClient"]
        and snapshot["client"]["standardFlowEnabled"]
        and not snapshot["client"]["implicitFlowEnabled"]
        and not snapshot["client"]["directAccessGrantsEnabled"]
        and not snapshot["client"]["serviceAccountsEnabled"],
    )
    check(
        "R9",
        "the one registered redirect URI is the MCP proxy's loopback callback: no page of any origin",
        snapshot["client"]["redirectUris"] == [MCP_REDIRECT] and not snapshot["client"].get("webOrigins"),
        json.dumps(snapshot["client"]["redirectUris"]),
    )

    init_1 = json.loads((STATE_DIR / "init-1.json").read_text())
    init_2 = json.loads((STATE_DIR / "init-2.json").read_text())
    check(
        "R13",
        "first initializer run created the realm and the admin; the second created nothing",
        init_1["realmCreated"]
        and init_1["adminUserCreated"]
        and not init_2["realmCreated"]
        and not init_2["adminUserCreated"],
    )
    initialize_again(CONFIG, "not-the-real-password-" + secrets.token_hex(4))
    changed = differences(snapshot, admin_snapshot(admin))
    check(
        "R13",
        "another initializer run leaves realm, client, mapper and user profile unchanged",
        not changed,
        f"changed: {changed[:8]}",
    )
    tokens, _session, _a = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
    check("R13", "re-running the initializer does not reset the admin's password", "id_token" in tokens)

    # Day-2, the documented path: add-user creates the user with a temporary password and no
    # group (handler._add_user -> ensure_user(..., temporary=True)); the user must change the
    # password at first sign-in and then gets tokens.
    plain_email = "analyst@example.com"
    temp_password = idp_init.generate_password()
    idp_init.ensure_user(admin, CONFIG, email=plain_email, password=temp_password, groups=(), temporary=True)
    session = browser()
    verifier, challenge = pkce()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, challenge))
    posted = session.post(
        login_form_action(page.text) or "",
        data={"username": plain_email, "password": temp_password},
        allow_redirects=True,
    )
    update_form = re.search(r'<form[^>]*id="kc-passwd-update-form"[^>]*action="([^"]+)"', posted.text) or re.search(
        r'<form[^>]*action="([^"]+)"[^>]*id="kc-passwd-update-form"', posted.text
    )
    check(
        "R12",
        "a user with a temporary password must set a new one before getting a code",
        update_form is not None and "code=" not in posted.url,
        f"HTTP {posted.status_code}",
    )
    new_password = idp_init.generate_password()
    password_change = session.post(
        urljoin(posted.url, html.unescape(update_form.group(1)) if update_form else ""),
        data={"password-new": new_password, "password-confirm": new_password},
        allow_redirects=False,
    )
    code = parse_qs(urlsplit(password_change.headers.get("Location", "")).query).get("code", [""])[0]
    exchanged = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    tokens = exchanged.json() if exchanged.status_code == 200 else {}
    check(
        "R12",
        "after choosing a new password the add-user user gets tokens, without a profile prompt",
        "id_token" in tokens and "access_token" in tokens,
        f"password change HTTP {password_change.status_code}, token HTTP {exchanged.status_code}",
    )
    id_claims = unverified(tokens["id_token"])[1] if "id_token" in tokens else {"groups": "no token"}
    access_claims = unverified(tokens["access_token"])[1] if "access_token" in tokens else {"groups": "no token"}
    check(
        "R7",
        "a user in no group has NO groups claim in the ID token and none in the access token",
        idp_init.GROUP_CLAIM not in id_claims
        and idp_init.GROUP_CLAIM not in access_claims
        and id_claims.get("email") == plain_email,
        f"ID token claims {sorted(id_claims)}; access token claims {sorted(access_claims)}",
    )
    userinfo = session.get(
        discovery["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens.get('access_token', '')}"}
    )
    check(
        "R7",
        "userinfo for a user in no group has no groups key either",
        userinfo.status_code == 200 and idp_init.GROUP_CLAIM not in userinfo.json(),
        f"HTTP {userinfo.status_code} keys {sorted(userinfo.json()) if userinfo.status_code == 200 else []}",
    )
    verifier_result = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        group_claim_name=idp_init.GROUP_CLAIM,
        jwks_uri=JWKS_ONLY_URL,
    ).validate(f"Bearer {tokens.get('id_token', '')}")
    check(
        "R7",
        "the shared verifier library turns the absent claim of that real token into an empty group list",
        verifier_result.groups == [] and verifier_result.email == plain_email,
        f"groups={verifier_result.groups!r}",
    )
    idp_init.delete_user(admin, CONFIG, plain_email)
    check("R12", "users can be removed again", idp_init.find_user(admin, CONFIG, plain_email) is None)


def check_proxy_headers(discovery: dict[str, Any]) -> None:
    _v, challenge = pkce()
    path = urlsplit(discovery["authorization_endpoint"]).path
    params = authorize_params(CLIENT_REDIRECT, challenge)
    external_http = requests.get(
        f"{urlsplit(CONFIG.base_url)._replace(path='').geturl()}{path}",
        params=params,
        headers={"X-Forwarded-For": "203.0.113.9"},
        timeout=10,
        allow_redirects=False,
    )
    external_https = requests.get(
        f"{urlsplit(CONFIG.base_url)._replace(path='').geturl()}{path}",
        params=params,
        headers={
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": urlsplit(ORIGIN).netloc,
            "X-Forwarded-Port": str(urlsplit(ORIGIN).port),
        },
        timeout=10,
        allow_redirects=False,
    )
    check(
        "fwd",
        "a request forwarded with X-Forwarded-For/Proto/Host/Port gets the login form",
        external_https.status_code == 200 and login_form_action(external_https.text) is not None,
        f"HTTP {external_https.status_code}",
    )
    action = login_form_action(external_https.text) or ""
    check(
        "fwd",
        "URLs in the page come from the fixed public base, not from the forwarded headers",
        action.startswith(f"{ORIGIN}/idp/"),
        action.split("?")[0],
    )
    # With a fixed https KC_HOSTNAME Keycloak does not need X-Forwarded-Proto to decide the scheme.
    bare_action = login_form_action(external_http.text) or ""
    check(
        "fwd",
        "without X-Forwarded-Proto the page is still served and its URLs are still https on the public base",
        external_http.status_code == 200 and bare_action.startswith(f"{ORIGIN}/idp/"),
        f"HTTP {external_http.status_code} {bare_action.split('?')[0]}",
    )

    mgmt = ENV.get("IDP_GATE_KC_MGMT_URL")
    if mgmt:
        ready = requests.get(f"{mgmt}/health/ready", timeout=10)
        check(
            "R15",
            "readiness endpoint on the management port reports UP",
            ready.status_code == 200 and ready.json().get("status") == "UP",
            f"HTTP {ready.status_code}",
        )
    hidden = requests.get(f"{CONFIG.base_url}/health/ready", timeout=10)
    check(
        "R15",
        "health endpoints are not served on the application port",
        hidden.status_code == 404,
        f"HTTP {hidden.status_code}",
    )


def check_verifier_library(discovery: dict[str, Any], id_token: str, access_token: str) -> None:
    """The real server-side verifier (coa_common.auth) against the real provider."""
    bearer = f"Bearer {id_token}"
    with_ca = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        group_claim_name=idp_init.GROUP_CLAIM,
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
    )
    result = with_ca.validate(bearer)
    check(
        "R2",
        "coa_common verifies a real ID token when the CA is supplied (issuer with IP, port, path)",
        result.email == ADMIN_EMAIL and result.groups == [CONFIG.admin_group],
        f"email={result.email} groups={result.groups}",
    )

    pem_env = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_PEM": Path(CA_FILE).read_text()}),
    )
    check(
        "R2",
        "the same works with the CA supplied as PEM text in COA_OIDC_CA_BUNDLE_PEM",
        pem_env.validate(bearer).email == ADMIN_EMAIL,
    )

    without_ca = build_token_authorizer(issuer=ISSUER, client_id=CLIENT_ID, ca_bundle=resolve_oidc_ca_bundle({}))
    try:
        without_ca.validate(bearer)
        check("R2", "coa_common refuses the provider when no CA is supplied", False, "validated")
    except requests.exceptions.SSLError:
        check("R2", "coa_common refuses the provider when no CA is supplied", True, "SSLError")

    strict = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        require_id_token=True,
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
    )
    check("R6", "the ID token passes require_id_token=True", strict.validate(bearer).email == ADMIN_EMAIL)
    try:
        with_ca.validate(f"Bearer {access_token}")
        check("R6", "the access token is rejected by the REST authorizer settings", False, "it was accepted")
    except ValueError as exc:
        check(
            "R6",
            "the access token is rejected by the REST authorizer settings (audience)",
            "audience mismatch" in str(exc),
            str(exc)[:90],
        )

    internal_jwks = JWKS_ONLY_URL
    override = build_token_authorizer(issuer=ISSUER, client_id=CLIENT_ID, jwks_uri=internal_jwks, ca_bundle=None)
    check(
        "jwks",
        "jwksUri = the JWKS-only listener: a real ID token verifies with no discovery and no CA",
        override.validate(bearer).email == ADMIN_EMAIL,
        internal_jwks,
    )
    public_override = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        jwks_uri=discovery["jwks_uri"],
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
    )
    check(
        "jwks",
        "jwksUri override with the public JWKS URL and the CA",
        public_override.validate(bearer).email == ADMIN_EMAIL,
    )


def check_registration_is_closed(discovery: dict[str, Any]) -> None:
    """A deployment without a console (nobody could approve): no link on the sign-in page, and the page refuses."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    _s, _h, realm = admin.request("GET", f"/{idp_init.REALM}")
    check(
        "reg",
        "without a console the realm has registration and self-service password reset off, and no mail server",
        realm.get("registrationAllowed") is False
        and realm.get("resetPasswordAllowed") is False
        and not (realm.get("smtpServer") or {}),
        f"registrationAllowed={realm.get('registrationAllowed')} smtpServer={realm.get('smtpServer')}",
    )
    session = browser()
    params = authorize_params(CLIENT_REDIRECT, pkce()[1])
    page = session.get(discovery["authorization_endpoint"], params=params)
    check(
        "reg",
        "the sign-in page offers no registration link",
        page.status_code == 200 and "login-actions/registration" not in page.text,
        f"HTTP {page.status_code}",
    )
    registration = session.get(f"{ISSUER}/protocol/openid-connect/registrations", params=params)
    check(
        "reg",
        "the registration page shows no registration form",
        'id="kc-register-form"' not in registration.text and "login-actions/registration" not in registration.url,
        f"HTTP {registration.status_code} at {urlsplit(registration.url).path}",
    )


def check_unverified_email_cannot_sign_in(discovery: dict[str, Any]) -> None:
    """An account whose address nobody vouched for gets no code and so no token, until an operator verifies it."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    _s, _h, realm = admin.request("GET", f"/{idp_init.REALM}")
    check("mail", "the realm requires a verified e-mail (verifyEmail)", realm.get("verifyEmail") is True)

    email = f"unverified-{secrets.token_hex(4)}@example.com"
    password = "Unverified-" + secrets.token_hex(8)
    # Not through add-user, which marks the address verified: the account an administrator
    # (or anything else with the admin API) could create without vouching for the address.
    _s, headers, _b = admin.request(
        "POST", f"/{idp_init.REALM}/users", {"username": email, "email": email, "emailVerified": False, "enabled": True}
    )
    user_id = (headers.get("Location") or headers.get("location") or "").rstrip("/").rsplit("/", maxsplit=1)[-1]
    try:
        admin.request(
            "PUT",
            f"/{idp_init.REALM}/users/{user_id}/reset-password",
            {"type": "password", "value": password, "temporary": False},
        )
        session = browser()
        page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
        posted = session.post(
            login_form_action(page.text) or "", data={"username": email, "password": password}, allow_redirects=False
        )
        location = posted.headers.get("Location", "")
        check(
            "mail",
            "the right password of an account with an unverified e-mail yields no authorization code",
            not location.startswith(CLIENT_REDIRECT) and "code=" not in location,
            f"HTTP {posted.status_code} -> {urlsplit(location).path or '(no redirect)'}",
        )
        followed = session.get(location) if location else posted
        info(
            "mail",
            "what the account sees instead",
            f"HTTP {followed.status_code} at {urlsplit(followed.url).path}; "
            f"verify-email step: {'VERIFY_EMAIL' in followed.url or 'verify' in followed.text.lower()}",
        )
        again = session.get(
            discovery["authorization_endpoint"],
            params=authorize_params(CLIENT_REDIRECT, pkce()[1]),
            allow_redirects=False,
        )
        check(
            "mail",
            "asking again in the same browser yields no code either (no session was established)",
            not again.headers.get("Location", "").startswith(CLIENT_REDIRECT),
            f"HTTP {again.status_code}",
        )
        for client in (CLIENT_ID, "account"):
            by_password = token_request(
                discovery,
                {"grant_type": "password", "client_id": client, "username": email, "password": password},
            )
            check(
                "mail",
                f"the password grant is no way around it (client {client})",
                by_password.status_code in (400, 401, 403) and "access_token" not in by_password.text,
                f"HTTP {by_password.status_code}",
            )

        # It cannot sign in, and it is nobody's application either: it has an address, which only an
        # administrator can give. The applications function leaves it alone and names it.
        listed = applications.list_applications(admin, applications.Settings())
        try:
            applications.reject_application(admin, applications.Settings(), user_id=user_id, username=email)
            rejected = True
        except ValueError:
            rejected = False
        check(
            "mail",
            "an account with an address and without the role is not an application: not listed as one, not "
            "to be rejected, named for the operator",
            not rejected
            and email not in [item["username"] for item in listed["applications"]]
            and email in [entry["username"] for entry in listed["unclassified"]],
        )
        # Approved but still unverified (the role given by hand, the address not vouched for): the
        # realm's own rule is the second line, and the account still gets no code.
        registration.grant_approved(admin, idp_init.REALM, user_id)
        session = browser()
        page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
        posted = session.post(
            login_form_action(page.text) or "", data={"username": email, "password": password}, allow_redirects=False
        )
        location = posted.headers.get("Location", "")
        check(
            "mail",
            "with the role and an unverified e-mail the right password still yields no authorization code",
            not location.startswith(CLIENT_REDIRECT) and "code=" not in location,
            f"HTTP {posted.status_code} -> {urlsplit(location).path or '(no redirect)'}",
        )
        # The operator's path marks the address verified (and gives an account with an address its
        # role back, had it none), and then the same password signs in.
        role = registration._role_reference(admin, idp_init.REALM)  # noqa: SLF001
        admin.request("DELETE", f"/{idp_init.REALM}/users/{user_id}/role-mappings/realm", [role])
        idp_init.ensure_user(admin, CONFIG, email=email, password=None)
        tokens, _session, _action = login(discovery, email=email, password=password)
        _header, claims = unverified(tokens["id_token"])
        check(
            "mail",
            "once an operator verifies the address (add-user), the account signs in and the token says so",
            claims.get("email") == email and claims.get("email_verified") is True,
            f"email_verified={claims.get('email_verified')}",
        )
    finally:
        admin.request("DELETE", f"/{idp_init.REALM}/users/{user_id}", allow=(404,))


def _page_text(page: str) -> str:
    """What a person reads on a page: no scripts, no tags, entities resolved."""
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.DOTALL)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()


def _register_form(page: str) -> tuple[str | None, list[str]]:
    """The registration form's action and the names of its fields."""
    form = re.search(r'<form[^>]*id="kc-register-form"[^>]*action="([^"]+)"', page) or re.search(
        r'<form[^>]*action="([^"]+)"[^>]*id="kc-register-form"', page
    )
    return (html.unescape(form.group(1)) if form else None), re.findall(r'<input[^>]*\sname="([^"]+)"', page)


def _approved_names(admin: idp_init.KeycloakAdmin) -> set[str]:
    """The login names of the accounts that hold the approved role."""
    held = registration.approved_user_ids(admin, idp_init.REALM)
    _s, _h, users = admin.request("GET", f"/{idp_init.REALM}/users", query={"max": "500"})
    return {str(user.get("username")) for user in users or [] if str(user.get("id")) in held}


def check_applications(discovery: dict[str, Any]) -> None:  # noqa: PLR0915
    """Applying for an account, against the real provider: what the form takes, and that an application holds nothing.

    The deployment has a console here, so the form is open. An applicant registers; until an
    administrator approves, the account gets no code from any client, by password or by
    cookie. Approving lets it in under an address of its own; rejecting deletes it.
    """
    console_origin = ENV.get("IDP_GATE_LAUNCHPAD_ORIGIN", "https://127.0.0.1:28444")
    spec = idp_init.launchpad_login_client(console_origin)
    callback = spec.redirect_uris[0]
    shared = dataclasses.replace(CONFIG, login_clients=(spec,))
    admin = idp_init.KeycloakAdmin(shared)
    realm_path = f"/{idp_init.REALM}"
    settings = applications.Settings()
    suffix = secrets.token_hex(3)
    name, other, third = f"applicant-{suffix}", f"rejected-{suffix}", f"late-{suffix}"
    forgotten, forgotten_too = f"forgotten-{suffix}", f"forgot2-{suffix}"
    operator = f"opened-{suffix}"
    password = "Applicant-" + secrets.token_hex(8)

    def find(login_name: str) -> dict[str, Any] | None:
        return idp_init.find_user_by_username(admin, shared, login_name)

    def form_page(session: requests.Session) -> requests.Response:
        params = {**authorize_params(callback, pkce()[1]), "client_id": spec.client_id, "prompt": "create"}
        return session.get(discovery["authorization_endpoint"], params=params)

    def apply(login_name: str, **extra: str) -> tuple[requests.Session, requests.Response]:
        session = browser()
        action, _fields = _register_form(form_page(session).text)
        posted = session.post(
            action or "",
            data={
                "username": login_name,
                "password": password,
                "password-confirm": password,
                "contactEmail": f"{login_name}@corp.example",
                **extra,
            },
            allow_redirects=False,
        )
        return session, posted

    def attempt(client_id: str, redirect_uri: str, login_name: str, session: requests.Session | None = None):
        """A sign-in with the right password. Returns (the redirect it ended in, the page shown instead)."""
        # Every refusal counts as a failed sign-in of the account, and two within a second make the
        # provider's brute-force protection refuse the account outright for a minute ("quick login").
        time.sleep(1.2)
        session = session or browser()
        params = {**authorize_params(redirect_uri, pkce()[1]), "client_id": client_id}
        page = session.get(discovery["authorization_endpoint"], params=params, allow_redirects=False)
        if page.status_code == 302:
            return page.headers.get("Location", ""), ""
        action = login_form_action(page.text)
        if not action:
            return "", _page_text(page.text)
        posted = session.post(action, data={"username": login_name, "password": password}, allow_redirects=False)
        return posted.headers.get("Location", ""), _page_text(posted.text)

    try:
        summary = initialize_again(shared, "unused-" + secrets.token_hex(4))
        _s, _h, realm = admin.request("GET", realm_path)
        check(
            "apply",
            "with a console the form is open, and both flows are the gate's",
            summary["applications"]["open"] is True
            and realm.get("registrationAllowed") is True
            and realm.get("browserFlow") in registration.BROWSER_FLOWS
            and realm.get("registrationFlow") in registration.REGISTRATION_FLOWS,
            json.dumps(summary["applications"]),
        )
        again = initialize_again(shared, "unused-" + secrets.token_hex(4))
        check(
            "apply",
            "a second run leaves the flows as they are and approves nobody",
            again["applications"]["gateInstalled"] is False
            and again["applications"]["accountsApproved"] == 0
            and (again["applications"]["browserFlow"], again["applications"]["registrationFlow"])
            == (summary["applications"]["browserFlow"], summary["applications"]["registrationFlow"]),
        )
        fresh = requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10, verify=CA_FILE).json()
        check(
            "apply",
            "the provider says it takes a registration request (prompt=create) while the form is open",
            "create" in (fresh.get("prompt_values_supported") or []),
            json.dumps(fresh.get("prompt_values_supported")),
        )

        # ── the form ────────────────────────────────────────────────────────
        page = form_page(browser())
        action, fields = _register_form(page.text)
        check(
            "apply",
            "the form asks for a login name, a password twice and a contact address, and nothing else",
            bool(action)
            and sorted(set(fields) - {"locale"}) == ["contactEmail", "password", "password-confirm", "username"],
            f"HTTP {page.status_code}, fields {sorted(fields)}",
        )
        text = _page_text(page.text)
        check(
            "apply",
            "it is in Chinese for a browser that states no language, and says what a login name is",
            "申请账户" in text and "登录名" in text and "3 到 32 位" in text and "邮箱" in text,
            text[:160],
        )
        english = browser()
        english.headers["Accept-Language"] = "en-US,en;q=0.9"
        check(
            "apply",
            "and in English for a browser that asks for English",
            "Apply for an account" in _page_text(form_page(english).text),
        )

        # ── applying ────────────────────────────────────────────────────────
        session, posted = apply(
            name, email="victim@corp.example", firstName="A", **{"user.attributes.approved": "true", "groups": "Admin"}
        )
        said = _page_text(posted.text)
        check(
            "apply",
            "submitting the form ends on a notice with a link back to the console: no redirect, no code",
            "Location" not in posted.headers and "申请已提交" in said and f'href="{console_origin}/"' in posted.text,
            f"HTTP {posted.status_code}: {said[-120:]}",
        )
        account = find(name) or {}
        account_id = str(account.get("id") or "")
        _s, _h, memberships = admin.request("GET", f"{realm_path}/users/{account_id}/groups")
        _s, _h, credentials = admin.request("GET", f"{realm_path}/users/{account_id}/credentials")
        check(
            "apply",
            "the account exists with its password and the contact address, and with no e-mail, no role and no group "
            "- whatever else the submission carried",
            bool(account_id)
            and not account.get("email")
            and account.get("emailVerified") is False
            and (account.get("attributes") or {}).get("contactEmail") == [f"{name}@corp.example"]
            and set(account.get("attributes") or {}) == {"contactEmail"}
            and not registration.is_approved(admin, idp_init.REALM, account_id)
            and memberships == []
            and [item.get("type") for item in credentials or []] == ["password"]
            and idp_init.find_user(admin, shared, "victim@corp.example") is None,
            json.dumps({key: account.get(key) for key in ("email", "emailVerified", "attributes")}),
        )
        location, _shown = attempt(CLIENT_ID, CLIENT_REDIRECT, name, session)
        check(
            "apply",
            "applying signs nobody in: the same browser gets no code afterwards",
            "code=" not in location,
            f"-> {urlsplit(location).path or '(a page)'}",
        )
        for client_id, redirect_uri in (
            (CLIENT_ID, CLIENT_REDIRECT),
            (spec.client_id, callback),
            ("account-console", f"{ISSUER}/account/"),
        ):
            location, shown = attempt(client_id, redirect_uri, name)
            check(
                "apply",
                f"the right password of an application yields no code (client {client_id}), and says why",
                "code=" not in location and "等待管理员批准" in shown,
                shown[-80:],
            )
        refused = token_request(
            discovery, {"grant_type": "password", "client_id": CLIENT_ID, "username": name, "password": password}
        )
        check(
            "apply",
            "nor does the password grant",
            refused.status_code in (400, 401, 403) and "access_token" not in refused.text,
            f"HTTP {refused.status_code}",
        )

        # ── what the administrator sees, and what an operator cannot do ─────
        listed = applications.list_applications(admin, settings)
        mine: dict[str, Any] = next((item for item in listed["applications"] if item["username"] == name), {})
        check(
            "apply",
            "the application is listed with its login name, the contact address, when and from where",
            mine.get("id") == account_id
            and mine.get("contactEmail") == f"{name}@corp.example"
            and bool(mine.get("appliedAt"))
            and mine.get("source") == "127.0.0.1"
            and mine.get("problem") is None,
            json.dumps({**mine, "id": "<id>"}),
        )
        try:
            idp_init.ensure_user(
                admin, shared, username=name, email=f"{name}@other.example", password=None, groups=("Admin",)
            )
            adopted = True
        except ValueError:
            adopted = False
        after = find(name) or {}
        _s, _h, memberships = admin.request("GET", f"{realm_path}/users/{account_id}/groups")
        check(
            "apply",
            "add-user refuses the login name an application holds and changes nothing about it",
            not adopted and not after.get("email") and memberships == [],
        )

        # ── a page at a time: the realm pages, counts and searches them itself ──
        wave = [f"page-{suffix}-{letter}" for letter in "abc"]
        for other in wave:
            apply(other)
        pages = [
            applications.list_applications(admin, settings, first=first, size=2, search=f"page-{suffix}")
            for first in (0, 2)
        ]
        check(
            "apply",
            "a listing is a page by login name with how many wait in all; a search keeps the names with that part",
            [[item["username"] for item in page["applications"]] for page in pages] == [wave[:2], wave[2:]]
            and [page["total"] for page in pages] == [3, 3],
            json.dumps([[page["total"], len(page["applications"])] for page in pages]),
        )
        whole = applications.list_applications(admin, settings, size=applications.PAGE_MOST)
        found = applications.find_application(admin, settings, user_id=account_id)
        check(
            "apply",
            "the count of every application is the realm's, and one application is found by its id",
            whole["total"] >= 4
            and whole["unclassifiedTotal"] == len(whole["unclassified"])
            and [item["username"] for item in found["applications"]] == [name],
            json.dumps({"total": whole["total"], "found": len(found["applications"])}),
        )
        cleared = applications.reject_applications(
            admin,
            settings,
            applications=[{"id": (find(other) or {}).get("id"), "username": other} for other in wave],
            by="gate",
        )
        check(
            "apply",
            "several applications are rejected in one call and each is gone",
            [entry["username"] for entry in cleared["rejected"]] == wave
            and not cleared["refused"]
            and all(find(other) is None for other in wave),
            json.dumps({key: len(cleared[key]) for key in ("rejected", "notFound", "refused")}),
        )

        # ── taken names ─────────────────────────────────────────────────────
        _session, taken = apply(name)
        idp_init.ensure_user(
            admin, shared, username=operator, email=f"{operator}@corp.example", password=password, temporary=False
        )
        _session, taken_too = apply(operator)
        sentence = registration.MESSAGES["zh-CN"]["usernameExistsMessage"]
        check(
            "apply",
            "a login name that is taken is refused with one sentence, whoever holds it",
            sentence in _page_text(taken.text) and sentence in _page_text(taken_too.text),
        )
        _session, by_address = apply(f"{operator}@corp.example")
        info(
            "apply",
            "asking for a login name that is somebody's address (the entry refuses such a name before it gets here)",
            f"HTTP {by_address.status_code}: {_page_text(by_address.text)[-60:]}",
        )
        idp_init.delete_user(admin, shared, username=f"{operator}@corp.example")
        check(
            "apply",
            "a password that is too short is refused on the form",
            find(f"short-{suffix}") is None
            and apply(f"short-{suffix}", password="short", **{"password-confirm": "short"})[1].status_code == 200
            and find(f"short-{suffix}") is None,
        )

        # ── approving ───────────────────────────────────────────────────────
        approved = applications.approve_application(
            admin, shared, settings, user_id=account_id, username=name, groups=("launchpad-users",), by="gate"
        )
        tokens, signed_in, _action = login(discovery, email=name, password=password)
        _header, claims = unverified(tokens["id_token"])
        check(
            "apply",
            "once approved the applicant signs in with the password they chose, under an address of the account's own",
            approved["approved"] is True
            and claims.get("sub") == account_id
            and claims.get("preferred_username") == name
            and claims.get("email") == f"{name}@{idp_init.REALM}.invalid"
            and claims.get("email_verified") is True
            and claims.get("groups") == ["launchpad-users"],
            json.dumps({key: claims.get(key) for key in ("preferred_username", "email", "email_verified", "groups")}),
        )
        try:
            applications.reject_application(admin, settings, user_id=account_id, username=name)
            deleted = True
        except ValueError:
            deleted = False
        check("apply", "an approved account can no longer be rejected", not deleted and find(name) is not None)
        role = registration._role_reference(admin, idp_init.REALM)  # noqa: SLF001
        admin.request("DELETE", f"{realm_path}/users/{account_id}/role-mappings/realm", [role])
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, name, signed_in)
        check(
            "apply",
            "an account that loses the role is refused at its next sign-in although its session cookie is good",
            "code=" not in location and "等待管理员批准" in shown,
            shown[-60:] or f"-> {location[:60]}",
        )
        registration.grant_approved(admin, idp_init.REALM, account_id)

        # ── an account an operator opened ───────────────────────────────────
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, operator)
        check(
            "apply",
            "an account an operator opened (no contact address) signs in and is not asked to complete a profile",
            location.startswith(CLIENT_REDIRECT) and "code=" in location,
            f"-> {urlsplit(location).path or shown[-60:]}",
        )

        # ── rejecting ───────────────────────────────────────────────────────
        apply(other)
        other_id = str((find(other) or {}).get("id") or "")
        time.sleep(1.2)
        attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        check(
            "apply",
            "the realm tells an account that finished signing in (a session, a LOGIN event) from an application "
            "that only tried: what keeps a delete away from an account somebody uses",
            registration.has_signed_in(admin, idp_init.REALM, account_id) is True
            and registration.has_signed_in(admin, idp_init.REALM, other_id) is False,
        )
        rejected = applications.reject_application(admin, settings, user_id=other_id, username=other, by="gate")
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        _session, again_applied = apply(other)
        check(
            "apply",
            "a rejected application is deleted: its password signs nobody in, and the login name can be "
            "applied for again",
            rejected["rejected"] is True
            and "code=" not in location
            and "申请已提交" in _page_text(again_applied.text)
            and str((find(other) or {}).get("id") or "") not in ("", other_id),
        )

        # ── a loosened flow ─────────────────────────────────────────────────
        _s, _h, executions = admin.request(
            "GET", f"{realm_path}/authentication/flows/{again['applications']['browserFlow']}/executions"
        )
        gate_step = next(e for e in executions if str(e.get("displayName", "")).endswith("-gate"))
        address_step = next(e for e in executions if str(e.get("displayName", "")).endswith("-address"))
        admin.request(
            "PUT",
            f"{realm_path}/authentication/flows/{again['applications']['browserFlow']}/executions",
            {**gate_step, "requirement": "DISABLED"},
        )
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        check(
            "apply",
            "with the role's step switched off by hand an application still gets no code: the step that refuses "
            "an account without an address stands on its own, and the gate is reported as not intact",
            # (measured on 26.8: with no address to compare, the step ends the sign-in in the provider's
            # generic error page rather than in the notice; either way nothing is issued)
            "code=" not in location
            and not location.startswith(CLIENT_REDIRECT)
            and ("等待管理员批准" in shown or "未知错误" in shown)
            and "does not have the steps" in (registration.gate_problem(admin, idp_init.REALM) or ""),
            shown[-60:] or f"-> {location[:60]}",
        )
        admin.request(
            "PUT",
            f"{realm_path}/authentication/flows/{again['applications']['browserFlow']}/executions",
            {**address_step, "requirement": "DISABLED"},
        )
        # The line outside the realm, on a real token: with both steps switched off by hand an application
        # is let through (it has no e-mail for the realm to verify) - to a token without an e-mail claim.
        time.sleep(1.2)
        try:
            loose, _session, _action = login(discovery, email=other, password=password)
        except RuntimeError:
            loose = {}
        verifier = build_token_authorizer(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            group_claim_name=idp_init.GROUP_CLAIM,
            ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
        )
        verdict = "no token was issued"
        if loose.get("id_token"):
            try:
                verifier.validate(f"Bearer {loose['id_token']}")
                verdict = "accepted"
            except Exception as refusal:  # noqa: BLE001 - whatever the library raises is a refusal
                verdict = f"refused: {refusal}"
        check(
            "apply",
            "with both steps switched off by hand, the token an application gets carries no e-mail and "
            "COA's verifier refuses it",
            verdict != "accepted" and "email" not in unverified(loose["id_token"])[1] if loose else True,
            verdict[:120],
        )
        repaired = initialize_again(shared, "unused-" + secrets.token_hex(4))
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        check(
            "apply",
            "the next run replaces a flow somebody loosened, and the application is refused again",
            repaired["applications"]["browserFlow"] != again["applications"]["browserFlow"]
            and "code=" not in location
            and "等待管理员批准" in shown,
            json.dumps(repaired["applications"]),
        )

        # ── an operator closes the page; nothing else does, and nothing deletes an application ──
        open_form = browser()
        held_action, _fields = _register_form(form_page(open_form).text)
        closed = applications.set_applications_open(admin, is_open=False)
        refused_page = form_page(browser())
        late = open_form.post(
            held_action or "",
            data={
                "username": third,
                "password": password,
                "password-confirm": password,
                "contactEmail": "l@corp.example",
            },
            allow_redirects=False,
        )
        fresh = requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10, verify=CA_FILE).json()
        check(
            "apply",
            "an operator closes the form: the page refuses, a form fetched earlier creates nothing, and the "
            "provider no longer says it takes registrations",
            closed == {"registration": {"open": False, "reason": "closed by an operator"}}
            and _register_form(refused_page.text)[0] is None
            and "现在不接受新的账户申请" in _page_text(refused_page.text)
            and find(third) is None
            and "create" not in (fresh.get("prompt_values_supported") or []),
            f"late submission HTTP {late.status_code}",
        )
        reopened = applications.set_applications_open(admin, is_open=True)
        apply(forgotten)
        apply(forgotten_too)
        before = [item["username"] for item in applications.list_applications(admin, settings)["applications"]]
        scheduled = [applications.check_applications(admin) for _ in range(3)]
        after = applications.list_applications(admin, settings)
        check(
            "apply",
            "the operator opens it again, and what the schedule runs changes nothing on a realm that is in order: "
            "every application still waits however many there are, no account is deleted, the form stays open",
            reopened == {"registration": {"open": True, "reason": None}}
            and {forgotten, forgotten_too, other} <= set(before)
            and [item["username"] for item in after["applications"]] == before
            and all(run == {"unclassified": 0, "registration": {"open": True, "reason": None}} for run in scheduled)
            and after["registration"] == {"open": True, "reason": None}
            and find(name) is not None
            and find(operator) is not None
            and idp_init.find_user_by_username(admin, shared, ADMIN_LOGIN) is not None,
            json.dumps({"waiting": len(before), "scheduled": scheduled[-1]}),
        )

        # ── the mark is lost: the role is deleted, and an empty one is made again ──
        real = {ADMIN_LOGIN, operator, name}
        admin.request("DELETE", f"{realm_path}/roles/{registration.APPROVED_ROLE}")
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        without_role = applications.list_applications(admin, settings)
        try:
            applications.approve_application(
                admin, shared, settings, user_id=str((find(other) or {}).get("id")), username=other
            )
            approved_anyway = True
        except ValueError:
            approved_anyway = False
        check(
            "apply",
            "with the approved role deleted outright (Keycloak's role condition then matches nobody) an "
            "application still gets no code, the registration page closes with the reason, and nobody is approved",
            "code=" not in location
            and without_role["registration"]["open"] is False
            and without_role["registration"]["reason"] == "gate changed"
            and not approved_anyway
            and other in [item["username"] for item in without_role["applications"]],
            f"{shown[-50:]!r} {json.dumps(without_role['registration'])}",
        )
        registration.ensure_approved_role(admin, idp_init.REALM)
        lost = applications.list_applications(admin, settings)
        outcomes = []
        for login_name in sorted(real):
            account = find(login_name) or {}
            try:
                applications.reject_application(
                    admin, settings, user_id=str(account.get("id")), username=login_name, by="gate"
                )
                outcomes.append(f"{login_name}: deleted")
            except ValueError as refusal:
                outcomes.append(f"{login_name}: {str(refusal)[:48]}")
        far = applications.check_applications(admin)
        check(
            "apply",
            "with the approved role deleted and made again empty, no account that may sign in is listed as an "
            "application or can be rejected: they are reported apart, by the list and by the scheduled run",
            real <= {entry["username"] for entry in lost["unclassified"]}
            and not real & {item["username"] for item in lost["applications"]}
            and not any(outcome.endswith("deleted") for outcome in outcomes)
            and far["unclassified"] == len(lost["unclassified"])
            and all(find(login_name) is not None for login_name in real)
            and find(other) is not None,
            json.dumps({"rejecting": outcomes, "scheduled": far}),
        )
        restored = initialize_again(shared, "unused-" + secrets.token_hex(4))
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, operator)
        check(
            "apply",
            "the next run hands the role back to every account an administrator vouched for and names them - "
            "they sign in as before - and to no application",
            restored["applications"]["gateInstalled"] is False
            and real <= set(restored["applications"]["accountsRepaired"])
            and not real & {entry["username"] for entry in restored["applications"]["unclassified"]}
            and "code=" in location
            and not registration.is_approved(admin, idp_init.REALM, str((find(other) or {}).get("id"))),
            json.dumps(restored["applications"]),
        )

        # ── a realm whose accounts predate the gate: they hold no role yet ──
        admin.request("PUT", realm_path, {"browserFlow": "browser", "registrationFlow": "registration"})
        operator_id = str((find(operator) or {}).get("id") or "")
        role = registration._role_reference(admin, idp_init.REALM)  # noqa: SLF001 - the role was made again above
        admin.request("DELETE", f"{realm_path}/users/{operator_id}/role-mappings/realm", [role])
        # (an account as the admin API alone makes it: no verified address, so nobody vouched for it)
        stray = f"stray-{suffix}"
        admin.request(
            "POST", f"{realm_path}/users", {"username": stray, "email": f"{stray}@example.com", "enabled": True}
        )
        # The realm is bound to Keycloak's own flows now although the gate was installed (its role and its
        # flows are still there): what somebody with the admin API can do by hand, and what the realm looks
        # like for a moment in the middle of the first run. Every application can sign in.
        time.sleep(1.2)
        location, _shown = attempt(CLIENT_ID, CLIENT_REDIRECT, other)
        info(
            "apply",
            "with the realm bound back to the built-in sign-in flow an application signs in (what the checks "
            "below are about)",
            "a code was issued" if "code=" in location else "no code",
        )
        _s, _h, unbound_before = admin.request("GET", realm_path)
        early_check = applications.check_applications(admin)
        early_list = applications.list_applications(admin, settings)
        try:
            applications.reject_application(admin, settings, user_id=operator_id, username=operator, by="gate")
            early_reject = "deleted"
        except ValueError as refusal:
            early_reject = str(refusal)
        _s, _h, unbound_after = admin.request("GET", realm_path)
        unbound_metadata = requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10, verify=CA_FILE).json()
        check(
            "apply",
            "a realm that had the gate and is bound to another sign-in flow: the applications function finds it, "
            "closes the registration page and says why; it lists and decides nothing meanwhile",
            unbound_before.get("registrationAllowed") is True
            and early_check["unclassified"] == 0
            and early_check["registration"]["reason"] == "gate changed"
            and early_check["registration"]["open"] is False
            and "sign-in flow is 'browser'" in str(early_check["registration"].get("problem"))
            and unbound_after.get("registrationAllowed") is False
            and "create" not in (unbound_metadata.get("prompt_values_supported") or [])
            and early_list["applications"] == []
            and early_list["registration"]["reason"] == "gate changed"
            and "nothing is decided now" in early_reject
            and all(find(login_name) is not None for login_name in (operator, name, other, stray)),
            json.dumps({"scheduled": early_check, "reject": early_reject[:60]}),
        )
        upgraded = initialize_again(shared, "unused-" + secrets.token_hex(4))
        _s, _h, realm = admin.request("GET", realm_path)
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, operator)
        check(
            "apply",
            "on a realm that has no gate yet, the run that puts it in place first gives the role to the accounts "
            "an operator vouched for - they sign in as before - and to no other",
            upgraded["applications"]["gateInstalled"] is True
            and upgraded["applications"]["accountsApproved"] == 1
            and realm.get("browserFlow") in registration.BROWSER_FLOWS
            and realm.get("registrationFlow") in registration.REGISTRATION_FLOWS
            and "code=" in location
            and not registration.is_approved(admin, idp_init.REALM, str((find(stray) or {}).get("id")))
            # Not an application either (it has an address): named for the operator, with why.
            and [entry["username"] for entry in upgraded["applications"]["unclassified"]] == [stray],
            json.dumps(upgraded["applications"]),
        )
        idp_init.delete_user(admin, shared, username=stray)

        # ── every trace of the gate removed by hand: six changes through the admin API ──
        # The role deleted, both flows bound back to Keycloak's own, the gate's four flows deleted. Nothing
        # tells this realm from one the initializer never saw - except that it still takes registrations.
        _s, _h, intact = admin.request("GET", realm_path)
        admin.request("DELETE", f"{realm_path}/roles/{registration.APPROVED_ROLE}")
        admin.request("PUT", realm_path, {"browserFlow": "browser", "registrationFlow": "registration"})
        for alias in (*registration.BROWSER_FLOWS, *registration.REGISTRATION_FLOWS):
            registration._delete_flow(admin, idp_init.REALM, alias)  # noqa: SLF001
        _s, _h, erased = admin.request("GET", realm_path)
        people_before = sorted(str((find(login_name) or {}).get("id")) for login_name in (name, other, operator))
        trace_checked = applications.check_applications(admin)
        _s, _h, closed_realm = admin.request("GET", realm_path)
        trace_again = applications.check_applications(admin)
        check(
            "apply",
            "with every trace of the gate removed by hand the realm looks like one that never had it, except "
            "that it takes registrations: the applications function closes the page and says so, once, and "
            "deletes nobody",
            intact.get("registrationAllowed") is True
            and registration.gate_was_installed(admin, idp_init.REALM) is False
            and erased.get("registrationAllowed") is True
            and trace_checked["registration"]["reason"] == "gate changed"
            and "took registrations" in str(trace_checked["registration"].get("problem"))
            and closed_realm.get("registrationAllowed") is False
            and trace_again == {"unclassified": 0, "registration": {"open": False, "reason": "not installed"}}
            and people_before
            == sorted(str((find(login_name) or {}).get("id")) for login_name in (name, other, operator)),
            json.dumps({"first": trace_checked, "then": trace_again["registration"]["reason"]}),
        )
        rebuilt = initialize_again(shared, "unused-" + secrets.token_hex(4))
        time.sleep(1.2)
        location, shown = attempt(CLIENT_ID, CLIENT_REDIRECT, operator)
        check(
            "apply",
            "the next run of the initializer builds the gate again on that realm, hands the role back to the "
            "accounts an administrator vouched for, and opens the page",
            rebuilt["applications"]["gateInstalled"] is True
            and {ADMIN_LOGIN, operator, name} <= _approved_names(admin)
            and rebuilt["applications"]["open"] is True
            and registration.gate_problem(admin, idp_init.REALM) is None
            and "code=" in location,
            json.dumps({key: rebuilt["applications"][key] for key in ("gateInstalled", "accountsApproved", "open")}),
        )
    finally:
        for login_name in (name, other, third, forgotten, forgotten_too, operator, f"short-{suffix}", f"p{suffix}"):
            idp_init.delete_user(admin, shared, username=login_name)
        # The realm as the rest of the gate knows it: no console declared.
        initialize_again(CONFIG, "unused-" + secrets.token_hex(4))


def check_login_theme(discovery: dict[str, Any]) -> None:
    """The sign-in page the image serves wears the console's look: the realm's theme is in the image."""
    session = browser()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
    sheets = re.findall(r'<link[^>]*href="([^"]+\.css)"', page.text)
    ours = [href for href in sheets if href.endswith(f"/login/{idp_init.LOGIN_THEME}/css/platform.css")]
    check(
        "theme",
        "the sign-in page links the theme's own style sheet after Keycloak's, and carries the brand line",
        len(ours) == 1
        and sheets.index(ours[0]) == len(sheets) - 1
        and idp_init.REALM_BRAND_HTML in page.text
        and login_form_action(page.text) is not None,
        f"HTTP {page.status_code}, {len(sheets)} style sheets, last: {sheets[-1][-48:] if sheets else None}",
    )
    if not ours:
        return
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(discovery["authorization_endpoint"]))
    sheet = session.get(origin + ours[0] if ours[0].startswith("/") else ours[0])
    base = sheet.url.rsplit("/", 1)[0]
    assets = {
        relative: session.get(f"{base}/{relative}")
        for relative in sorted(set(re.findall(r'url\("([^"]+)"\)', sheet.text)))
    }
    check(
        "theme",
        "the sheet, its two font files and the mark are served through the entry's forwarding of /idp/resources/",
        sheet.status_code == 200
        and "--lp-action" in sheet.text
        and len(assets) == 3
        and all(answer.status_code == 200 and answer.content for answer in assets.values()),
        json.dumps({relative: answer.status_code for relative, answer in assets.items()}),
    )
    dark = re.search(r"<html[^>]*class=\"[^\"]*dark", page.text)
    check("theme", "the page is the light one whatever the browser prefers (no dark class on the document)", not dark)
    words = registration.SIGN_IN_PAGE[registration.DEFAULT_LOCALE]
    hero = re.search(r'<section id="lp-hero".*?</section>', page.text, re.S)
    shown = html.unescape(re.sub(r"<[^>]+>", " ", hero.group(0))) if hero else ""
    # the title as the page shows it: Keycloak's template prints a comment into every section
    heading = re.search(r'id="kc-page-title">(.*?)</h1>', page.text, re.S)
    title = re.fullmatch(r"\s*(.*?)\s*", re.sub(r"<!--.*?-->", "", heading.group(1), flags=re.S)) if heading else None
    check(
        "theme",
        "the sign-in page shows the product's introduction beside the card in the realm's words, "
        "under the card's own title",
        hero is not None
        and all(text in shown for key, text in words.items() if key.startswith("lp"))
        and title is not None
        and title.group(1) == words["loginAccountTitle"],
        f"introduction: {hero is not None}, title: {title.group(1) if title else None!r}",
    )


def check_account_theme() -> None:
    """The account page the image serves carries the theme's script, and the realm its text.

    The page is Keycloak's single-page application; what it shows of an account without an
    e-mail address is decided by the script (``idp/tests/test_account_theme.py`` runs it).
    Here: the real page links it after Keycloak's own, and it and the text are served.
    """
    session = browser()
    page = session.get(f"{ISSUER}/account/")
    tags = [tag for tag in re.findall(r"<script\b[^>]*>", page.text) if 'type="module"' in tag]
    scripts = [found.group(1) for tag in tags if (found := re.search(r'src="([^"]+)"', tag))]
    ours = [src for src in scripts if src.endswith(f"/account/{idp_init.ACCOUNT_THEME}/js/no-mailbox.js")]
    check(
        "theme",
        "the account page links the theme's script once, after Keycloak's own, and names this realm",
        len(ours) == 1 and scripts.index(ours[0]) > 0 and f'"realm": "{idp_init.REALM}"' in page.text,
        f"HTTP {page.status_code}, {len(scripts)} module scripts, last: {scripts[-1][-40:] if scripts else None}",
    )
    if not ours:
        return
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(ISSUER))
    script = session.get(origin + ours[0] if ours[0].startswith("/") else ours[0])
    texts = {
        locale: session.get(f"{ISSUER.split('/realms/')[0]}/resources/{idp_init.REALM}/account/{locale}")
        for locale in registration.LOCALES
    }
    shown = {
        locale: next(
            (item.get("value") for item in answer.json() if item.get("key") == registration.MESSAGE_NO_EMAIL), None
        )
        if answer.status_code == 200
        else None
        for locale, answer in texts.items()
    }
    check(
        "theme",
        "the script is served through the entry's forwarding of /idp/resources/, and so is what it shows in "
        "place of the address of an account without a mailbox, in both languages",
        script.status_code == 200
        and f'"{registration.MESSAGE_NO_EMAIL}"' in script.text
        and shown == {locale: registration.MESSAGES[locale][registration.MESSAGE_NO_EMAIL] for locale in shown},
        json.dumps({"script": script.status_code, "texts": shown}, ensure_ascii=False),
    )


def check_console_administrators(discovery: dict[str, Any]) -> None:
    """The group whose members administer the Launchpad console, against the real provider.

    The console reads the group from the ``groups`` claim of the ID token its own client is
    issued, and from get-user between sign-ins. Only an operator changes who is in it.
    """
    console_origin = ENV.get("IDP_GATE_LAUNCHPAD_ORIGIN", "https://127.0.0.1:28444")
    spec = idp_init.launchpad_login_client(console_origin)
    callback = spec.redirect_uris[0]
    shared = dataclasses.replace(CONFIG, login_clients=(spec,))
    admin = idp_init.KeycloakAdmin(shared)
    group = idp_init.CONSOLE_ADMIN_GROUP
    name = f"conadmin-{secrets.token_hex(3)}"
    password = "Conadmin-" + secrets.token_hex(8)

    def groups_at_sign_in(login_name: str, secret_value: str, word: str, claim: str = "groups") -> list[str]:
        tokens, _session, _action = login(
            discovery,
            email=login_name,
            password=word,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret_value,
        )
        if claim == "access:group_paths":
            return sorted(unverified(tokens["access_token"])[1].get(idp_init.GROUP_PATH_CLAIM) or ["(absent)"])
        return sorted(unverified(tokens["id_token"])[1].get(claim) or [])

    try:
        summary = initialize_again(shared, "unused-" + secrets.token_hex(4))
        current = idp_init.find_login_client(admin, shared, spec.client_id) or {}
        secret_value = idp_init.read_login_client_secret(admin, shared, str(current["id"]))
        first = idp_init.describe_user(admin, shared, username=ADMIN_LOGIN) or {}
        check(
            "cadm",
            "with a console the first administrator is in the console administrators' group, an account that "
            "existed before the group included",
            summary["consoleAdminGroup"] == group and group in first.get("groups", []),
            json.dumps(first.get("groups")),
        )
        check(
            "cadm",
            "the ID token the console's client is issued for the first administrator names the group",
            group in groups_at_sign_in(ADMIN_LOGIN, secret_value, ADMIN_PASSWORD),
        )
        idp_init.ensure_user(
            admin, shared, username=name, email=f"{name}@example.com", password=password, temporary=False
        )
        check(
            "cadm",
            "an account nobody put in the group has no such claim",
            group not in groups_at_sign_in(name, secret_value, password),
        )
        idp_init.ensure_user(admin, shared, username=name, email=f"{name}@example.com", password=None, groups=(group,))
        check(
            "cadm",
            "an operator's add-user puts an account in, and its next ID token and get-user say so",
            groups_at_sign_in(name, secret_value, password) == [group]
            and (idp_init.describe_user(admin, shared, username=name) or {}).get("groups") == [group],
        )
        check(
            "cadm",
            "the console's ID token also lists the groups by full path (group_paths), which is what the console "
            "decides by; the access token COA reads does not carry that claim",
            groups_at_sign_in(name, secret_value, password, idp_init.GROUP_PATH_CLAIM) == [f"/{group}"]
            and (idp_init.describe_user(admin, shared, username=name) or {}).get("groupPaths") == [f"/{group}"]
            and groups_at_sign_in(name, secret_value, password, "access:group_paths") == ["(absent)"],
        )
        removed = idp_init.remove_user_from_group(admin, shared, name, group)
        # A group of the same name under another group: the bare names cannot tell it from the real one.
        parent_id = idp_init.ensure_group(admin, shared, "launchpad-users")
        _s, child_headers, _b = admin.request("POST", f"/{idp_init.REALM}/groups/{parent_id}/children", {"name": group})
        child_id = (child_headers.get("Location") or child_headers.get("location") or "").rstrip("/").rsplit("/", 1)[-1]
        member_id = str((idp_init.find_user_by_username(admin, shared, name) or {}).get("id"))
        try:
            admin.request("PUT", f"/{idp_init.REALM}/users/{member_id}/groups/{child_id}")
            nested = idp_init.describe_user(admin, shared, username=name) or {}
            check(
                "cadm",
                "somebody in a group of the same name nested under another group: the names say "
                f"{group}, the paths say where it is - so the console, which reads paths, does not take it "
                "for the administrators' group",
                groups_at_sign_in(name, secret_value, password) == [group]
                and groups_at_sign_in(name, secret_value, password, idp_init.GROUP_PATH_CLAIM)
                == [f"/launchpad-users/{group}"]
                and nested.get("groups") == [group]
                and nested.get("groupPaths") == [f"/launchpad-users/{group}"],
                json.dumps({key: nested.get(key) for key in ("groups", "groupPaths")}),
            )
        finally:
            admin.request("DELETE", f"/{idp_init.REALM}/groups/{child_id}", allow=(404,))
        check(
            "cadm",
            "remove-from-group takes it out: the next ID token and get-user no longer name the group, "
            "and the account still signs in",
            removed
            and groups_at_sign_in(name, secret_value, password) == []
            and (idp_init.describe_user(admin, shared, username=name) or {}).get("groups") == [],
        )
        try:
            applications.settings_from_env({"IDP_APPLICATION_GROUPS": f"launchpad-users,{group}"})
            listed = True
        except ValueError:
            listed = False
        check("cadm", "the group cannot be among the groups an approval of an application may add", not listed)
        # Who administers the console is what the group says: a first administrator an operator took
        # out is not put back by the next run of the deployment.
        idp_init.remove_user_from_group(admin, shared, ADMIN_LOGIN, group)
        rerun = initialize_again(shared, "unused-" + secrets.token_hex(4))
        after = (idp_init.describe_user(admin, shared, username=ADMIN_LOGIN) or {}).get("groups", [])
        check(
            "cadm",
            "a first administrator an operator took out of the group is not put back by the next run "
            "(still an administrator of COA)",
            rerun["consoleAdminGranted"] is False and group not in after and shared.admin_group in after,
            json.dumps(after),
        )
        idp_init.ensure_user(admin, shared, username=ADMIN_LOGIN, email=first["email"], password=None, groups=(group,))
    finally:
        idp_init.delete_user(admin, shared, username=name)
        initialize_again(CONFIG, "unused-" + secrets.token_hex(4))


def _audiences(claims: dict[str, Any]) -> list[str]:
    aud = claims.get("aud")
    return [aud] if isinstance(aud, str) else sorted(aud or [])


def check_login_client(discovery: dict[str, Any], web_id_token: str) -> None:
    """The Launchpad console's login client: what the initializer creates, against the real provider.

    Sign-in is by the console's back end (code + PKCE + client secret). The access token it
    gets is the one it hands to COA on the user's behalf: fifteen minutes, the delegated
    audience, the user's e-mail and groups. COA's verifier accepts it only where that
    audience is configured.
    """
    console_origin = ENV.get("IDP_GATE_LAUNCHPAD_ORIGIN", "https://127.0.0.1:28444")
    spec = idp_init.launchpad_login_client(console_origin)
    callback = spec.redirect_uris[0]
    shared = dataclasses.replace(CONFIG, login_clients=(spec,))
    admin = idp_init.KeycloakAdmin(shared)
    user_email = f"console-user-{secrets.token_hex(4)}@example.com"
    user_password = "Console-" + secrets.token_hex(8)
    user_group = "launchpad-users"
    try:
        # As a deployment does it: the client is declared, and the whole initializer runs (hardening included).
        summary = initialize_again(shared, "unused-" + secrets.token_hex(4))
        current = idp_init.find_login_client(admin, shared, spec.client_id) or {}
        check(
            "login",
            "the initializer creates the declared login client: confidential, code flow, exact redirect URI",
            summary["loginClients"] == [spec.client_id]
            and current.get("enabled") is True
            and current.get("publicClient") is False
            and current.get("standardFlowEnabled") is True
            and not current.get("directAccessGrantsEnabled")
            and not current.get("implicitFlowEnabled")
            and not current.get("serviceAccountsEnabled")
            and current.get("redirectUris") == [callback],
            json.dumps(current.get("redirectUris")),
        )
        secret = idp_init.read_login_client_secret(admin, shared, str(current["id"]))
        idp_init.ensure_user(
            admin, shared, email=user_email, password=user_password, groups=(user_group,), temporary=False
        )

        # ── what the client refuses ─────────────────────────────────────────
        no_pkce = requests.get(
            discovery["authorization_endpoint"],
            params={**authorize_params(callback, None), "client_id": spec.client_id},
            allow_redirects=False,
            timeout=10,
            verify=CA_FILE,
        )
        check(
            "login",
            "an authorization request without PKCE is refused",
            "code=" not in no_pkce.headers.get("Location", "")
            and (no_pkce.status_code == 400 or "error=" in no_pkce.headers.get("Location", "")),
            f"HTTP {no_pkce.status_code}",
        )
        for wrong in (f"{console_origin}/api/auth/oidc/callback/", f"{console_origin}/other", CLIENT_REDIRECT):
            refused = requests.get(
                discovery["authorization_endpoint"],
                params={**authorize_params(wrong, pkce()[1]), "client_id": spec.client_id},
                allow_redirects=False,
                timeout=10,
                verify=CA_FILE,
            )
            check(
                "login",
                f"a redirect URI other than the registered one is refused: {wrong}",
                refused.status_code == 400,
                f"HTTP {refused.status_code}",
            )
        try:
            login(discovery, email=user_email, password=user_password, redirect_uri=callback, client_id=spec.client_id)
            check("login", "the code is not exchanged without the client secret", False, "tokens were returned")
        except requests.HTTPError as exc:
            check(
                "login",
                "the code is not exchanged without the client secret",
                exc.response.status_code in (400, 401),
                f"HTTP {exc.response.status_code}",
            )
        for grant in (
            {"grant_type": "password", "username": user_email, "password": user_password},
            {"grant_type": "client_credentials"},
        ):
            direct = token_request(discovery, {**grant, "client_id": spec.client_id, "client_secret": secret})
            check(
                "login",
                f"even with the secret, grant_type={grant['grant_type']} yields no token",
                direct.status_code in (400, 401, 403) and "access_token" not in direct.text,
                f"HTTP {direct.status_code}",
            )

        # ── sign-in by the back end ─────────────────────────────────────────
        tokens, session, _action = login(
            discovery,
            email=user_email,
            password=user_password,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret,
        )
        check(
            "login",
            "code + PKCE + client secret returns an ID token, an access token and a refresh token",
            all(key in tokens for key in ("id_token", "access_token", "refresh_token")),
            f"scope returned: {tokens.get('scope')}",
        )
        _h, id_claims = unverified(tokens["id_token"])
        check(
            "login",
            "the ID token is for the login client alone and names the user",
            _audiences(id_claims) == [spec.client_id]
            and id_claims.get("iss") == ISSUER
            and id_claims.get("email") == user_email
            and bool(id_claims.get("sub")),
            f"aud={json.dumps(id_claims.get('aud'))}",
        )
        # What the Launchpad console is given when the first administrator signs in to it: it
        # finds its account by iss + sub, needs an e-mail claim, and takes preferred_username as
        # the wish for a console user name.
        admin_tokens, _admin_session, _admin_action = login(
            discovery,
            email=ADMIN_LOGIN,
            password=ADMIN_PASSWORD,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret,
        )
        _h, admin_claims = unverified(admin_tokens["id_token"])
        check(
            "admin",
            "through the Launchpad client the first administrator arrives with its login name as "
            "preferred_username, its address (verified) and a sub",
            admin_claims.get("preferred_username") == ADMIN_LOGIN
            and admin_claims.get("email") == ADMIN_EMAIL
            and admin_claims.get("email_verified") is True
            and bool(admin_claims.get("sub")),
            f"preferred_username={admin_claims.get('preferred_username')} email={admin_claims.get('email')}",
        )

        def check_access_token(label: str, token: str) -> dict[str, Any]:
            header, claims = unverified(token)
            lifetime = claims["exp"] - claims["iat"]
            check(
                "deleg",
                f"{label}: lives 15 minutes (exp - iat)",
                idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S - 10 <= lifetime <= idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S,
                f"{lifetime}s; expires_in={tokens.get('expires_in')}",
            )
            check(
                "deleg",
                f"{label}: aud is the delegated audience and nothing else",
                _audiences(claims) == [idp_init.DELEGATED_AUDIENCE],
                f"aud={json.dumps(claims.get('aud'))} azp={claims.get('azp')}",
            )
            check(
                "deleg",
                f"{label}: carries iss, sub, the verified e-mail and the groups; no realm or client roles",
                header.get("alg") == "RS256"
                and claims.get("iss") == ISSUER
                and claims.get("sub") == id_claims.get("sub")
                and claims.get("email") == user_email
                and claims.get("email_verified") is True
                and claims.get(idp_init.GROUP_CLAIM) == [user_group]
                and "realm_access" not in claims
                and "resource_access" not in claims,
                f"claims: {sorted(claims)}; {len(token)} characters",
            )
            return claims

        check_access_token("the access token", tokens["access_token"])

        refreshed = token_request(
            discovery,
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": spec.client_id,
                "client_secret": secret,
            },
        )
        check(
            "deleg",
            "the back end exchanges its refresh token for a new access token (once per turn)",
            refreshed.status_code == 200 and "access_token" in refreshed.json(),
            f"HTTP {refreshed.status_code}",
        )
        delegated = refreshed.json()["access_token"]
        check_access_token("the refreshed access token", delegated)
        without_secret = token_request(
            discovery,
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": spec.client_id},
        )
        check(
            "deleg",
            "the refresh token is useless without the client secret",
            without_secret.status_code in (400, 401) and "access_token" not in without_secret.text,
            f"HTTP {without_secret.status_code}",
        )

        # ── COA's own verifier ──────────────────────────────────────────────
        ca_bundle = resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE})

        def verifier(audiences: Any, **kwargs: Any) -> Any:
            return build_token_authorizer(
                issuer=ISSUER,
                client_id=audiences,
                group_claim_name=idp_init.GROUP_CLAIM,
                ca_bundle=ca_bundle,
                **kwargs,
            )

        def refuses(authorizer: Any, token: str) -> tuple[bool, str]:
            try:
                authorizer.validate(f"Bearer {token}")
            except ValueError as exc:
                return "audience mismatch" in str(exc), str(exc)[:90]
            return False, "it was accepted"

        accepted = verifier([CLIENT_ID, idp_init.DELEGATED_AUDIENCE]).validate(f"Bearer {delegated}")
        check(
            "deleg",
            "coa_common accepts the access token where the delegated audience is configured, as that user",
            accepted.principal_id == user_email
            and accepted.email == user_email
            and accepted.sub == id_claims.get("sub")
            and accepted.groups == [user_group],
            f"principal={accepted.principal_id} groups={accepted.groups}",
        )
        for label, audiences, kwargs in (
            ("the MCP endpoint and the MCP runtime (the proxy's client)", CLIENT_ID, {}),
            ("the same with require_id_token", CLIENT_ID, {"require_id_token": True}),
            ("the API's authorizer (the console audience)", idp_init.CONSOLE_AUDIENCE, {}),
        ):
            ok, detail = refuses(verifier(audiences, **kwargs), delegated)
            check("deleg", f"coa_common refuses the access token as configured for {label}", ok, detail)
        ok, detail = refuses(verifier(CLIENT_ID), tokens["id_token"])
        check("deleg", "the login client's ID token is no COA token either", ok, detail)
        ok, detail = refuses(verifier(idp_init.DELEGATED_AUDIENCE), web_id_token)
        check(
            "deleg",
            "and the public client's ID token does not pass where only the delegated audience is accepted",
            ok,
            detail,
        )

        # ── one sign-in for both applications ───────────────────────────────
        sso = session.get(
            discovery["authorization_endpoint"],
            params=authorize_params(CLIENT_REDIRECT, pkce()[1]),
            allow_redirects=False,
        )
        check(
            "login",
            "signed in through the login client, the same browser needs no second sign-in form for the proxy's client",
            sso.status_code == 302
            and sso.headers.get("Location", "").startswith(CLIENT_REDIRECT)
            and "code=" in sso.headers.get("Location", ""),
            f"HTTP {sso.status_code}",
        )

        # ── signing other devices out on the provider's account page ────────
        check_account_page_sign_out(discovery, admin, shared, spec, secret)

        # ── re-running the initializer, and rotation ────────────────────────
        initialize_again(shared, "unused-" + secrets.token_hex(4))
        check(
            "login",
            "another initializer run keeps the login client's secret and its settings",
            idp_init.read_login_client_secret(admin, shared, str(current["id"])) == secret
            and (idp_init.find_login_client(admin, shared, spec.client_id) or {}).get("redirectUris") == [callback],
        )
        rotated = idp_init.rotate_login_client_secret(admin, shared, str(current["id"]))
        refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": spec.client_id}
        old = token_request(discovery, {**refresh, "client_secret": secret})
        new = token_request(discovery, {**refresh, "client_secret": rotated})
        check(
            "login",
            "after rotation the old secret is refused and the new one works",
            old.status_code in (400, 401) and new.status_code == 200,
            f"old HTTP {old.status_code}, new HTTP {new.status_code}",
        )
        check(
            "login",
            "no secret of the login client is in what the initializer returns",
            secret not in json.dumps(summary) and rotated not in json.dumps(summary),
        )

        # ── the console is told when the session ends at the identity provider ──
        attributes = (idp_init.find_login_client(admin, shared, spec.client_id) or {}).get("attributes") or {}
        check(
            "notice",
            "the login client names the console's back-channel logout address, with the session in the token",
            attributes.get("backchannel.logout.url") == spec.backchannel_logout_uri
            and spec.backchannel_logout_uri == f"{console_origin}{idp_init.LAUNCHPAD_BACKCHANNEL_LOGOUT_PATH}"
            and attributes.get("backchannel.logout.session.required") == "true",
            str(attributes.get("backchannel.logout.url")),
        )
        notices = STATE_DIR / "logout-notices.jsonl"

        def received() -> list[dict[str, Any]]:
            return [json.loads(line) for line in notices.read_text().splitlines()] if notices.exists() else []

        before = len(received())
        # disable-user: the account is switched off and its sessions are ended (Keycloak's per-user logout).
        idp_init.set_user_enabled(admin, shared, user_email, False)
        mine: list[dict[str, Any]] = []
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            mine = [entry for entry in received()[before:] if entry.get("sub") in (None, id_claims.get("sub"))]
            if mine:
                break
            time.sleep(0.5)
        check(
            "notice",
            "disable-user: the identity provider posts a logout token to the console's https address "
            "(it reached it and verified its certificate against the handed-in CA)",
            bool(mine),
            f"{len(received()) - before} request(s) at {spec.backchannel_logout_uri}",
        )
        # One notice per session of the account that the client took part in; the one of this sign-in is among them.
        notice = next((entry for entry in mine if entry.get("sid") == id_claims.get("sid")), mine[0] if mine else {})
        check(
            "notice",
            "the token is accepted as the console accepts it: RS256 by the realm's key, issuer, audience = the "
            "login client, recent, with the back-channel logout event and no nonce",
            notice.get("accepted") is True
            and notice.get("iss") == ISSUER
            and notice.get("aud") in (spec.client_id, [spec.client_id]),
            json.dumps({k: notice.get(k) for k in ("accepted", "reason", "aud", "events")}),
        )
        check(
            "notice",
            "it names the user and the session that ended",
            notice.get("sub") == id_claims.get("sub") and notice.get("sid") == id_claims.get("sid"),
            f"sub matches: {notice.get('sub') == id_claims.get('sub')}, sid matches: "
            f"{notice.get('sid') == id_claims.get('sid')}",
        )
        ended = token_request(discovery, {**refresh, "client_secret": rotated})
        check(
            "notice",
            "and the session really is over: the console's refresh token is refused",
            ended.status_code == 400 and "access_token" not in ended.text,
            f"HTTP {ended.status_code}",
        )
        refused_notices = [entry for entry in received() if entry.get("accepted") is False]
        check(
            "notice",
            "no logout notice was refused by the console stand-in",
            not refused_notices,
            json.dumps(refused_notices[:2]),
        )
    finally:
        # Left as found: phase 2 and the checks before this one assume the realm of a COA-only deployment.
        idp_init.delete_user(admin, shared, user_email)
        deleted = idp_init.delete_login_client(admin, shared, spec.client_id)
        _s, _h, groups = admin.request(
            "GET", f"/{idp_init.REALM}/groups", query={"search": user_group, "exact": "true"}
        )
        for group in groups or []:
            admin.request("DELETE", f"/{idp_init.REALM}/groups/{group['id']}", allow=(404,))
    check(
        "login",
        "delete-login-client removes the client",
        deleted and idp_init.find_login_client(admin, shared, spec.client_id) is None,
    )


def check_account_page_sign_out(  # noqa: PLR0915
    discovery: dict[str, Any],
    admin: idp_init.KeycloakAdmin,
    shared: idp_init.IdpConfig,
    spec: idp_init.LoginClient,
    secret: str,
) -> None:
    """The account page's "device activity": a device that is signed out there is signed out.

    The page's three buttons send DELETE to the account API. With GET, POST and OPTIONS let
    through and nothing else, each of them would do nothing and say nothing. Here a person
    is signed in on four devices - the console twice, the MCP proxy, and the account page - and
    signs the others out with the page's own calls, through the entry's rule (the stand-in applies
    it: ``tls_proxy.allowed_methods``, held equal to the entry's by entry/tests/test_idp_contract.py).
    What the account API would also do with DELETE or PUT stays refused.
    """
    email = f"device-user-{secrets.token_hex(4)}@example.com"
    stranger = f"device-other-{secrets.token_hex(4)}@example.com"
    password = "Device-" + secrets.token_hex(8)
    callback = spec.redirect_uris[0]
    account = f"{ISSUER}/account"
    notices = STATE_DIR / "logout-notices.jsonl"

    def received() -> list[dict[str, Any]]:
        return [json.loads(line) for line in notices.read_text().splitlines()] if notices.exists() else []

    def console_device() -> tuple[dict[str, Any], requests.Session, str]:
        tokens, session, _a = login(
            discovery,
            email=email,
            password=password,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret,
        )
        return tokens, session, str(unverified(tokens["id_token"])[1].get("sid"))

    def refreshed(tokens: dict[str, Any], client_id: str, client_secret: str | None = None) -> int:
        data = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
        return token_request(
            discovery, {**data, **({"client_secret": client_secret} if client_secret else {})}
        ).status_code

    def userinfo(tokens: dict[str, Any]) -> int:
        # What COA's entry asks before it lets a console token through (interfaces/entry.md).
        answer = requests.get(
            discovery["userinfo_endpoint"],
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
            timeout=10,
            verify=CA_FILE,
        )
        return answer.status_code

    def signs_in_silently(session: requests.Session) -> bool:
        again = session.get(
            discovery["authorization_endpoint"],
            params={**authorize_params(callback, pkce()[1]), "client_id": spec.client_id},
            allow_redirects=False,
        )
        return again.status_code == 302 and "code=" in again.headers.get("Location", "")

    def notice_for(sid: str, since: int) -> dict[str, Any]:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            for entry in received()[since:]:
                if entry.get("sid") == sid:
                    return entry
            time.sleep(0.2)
        return {}

    idp_init.ensure_user(admin, shared, email=email, password=password, groups=("launchpad-users",), temporary=False)
    try:
        first, first_browser, first_sid = console_device()
        second, second_browser, second_sid = console_device()
        proxy, _proxy_browser, _a = login(discovery, email=email, password=password)
        proxy_sid = str(unverified(proxy["access_token"])[1].get("sid"))
        page, here, _a = login(
            discovery,
            email=email,
            password=password,
            client_id="account-console",
            redirect_uri=f"{account}/",
            scope="openid",
        )
        here_sid = str(unverified(page["access_token"])[1].get("sid"))
        bearer = {"Authorization": f"Bearer {page['access_token']}", "Accept": "application/json"}

        def listed() -> set[str]:
            devices = here.get(f"{account}/sessions/devices", headers=bearer)
            return {s["id"] for d in (devices.json() if devices.status_code == 200 else []) for s in d["sessions"]}

        everyone = {first_sid, second_sid, proxy_sid, here_sid}
        check(
            "device",
            "the account page lists the person's four sessions (the console twice, the MCP proxy, the page itself), "
            "and each of them is in use",
            listed() == everyone
            and len(everyone) == 4
            and userinfo(first) == 200
            and userinfo(second) == 200
            and signs_in_silently(first_browser),
            f"{len(listed())} listed",
        )

        # ── what stays refused ───────────────────────────────────────────────
        credentials = here.get(f"{account}/credentials", headers=bearer).json()
        password_id = next(
            m["credential"]["id"] for c in credentials if c["type"] == "password" for m in c["userCredentialMetadatas"]
        )
        # (An escaped spelling of an allowed path is refused too; this client would unescape it before
        # sending, so that one is the entry's own test: entry/tests/test_forward.py.)
        other = {
            "removing a credential by the bare API call": ("DELETE", f"{account}/credentials/{password_id}"),
            "naming a credential": ("PUT", f"{account}/credentials/{password_id}/label"),
            "a consent": ("DELETE", f"{account}/applications/{spec.client_id}/consent"),
            "a linked identity provider": ("DELETE", f"{account}/linked-accounts/any"),
            "the versioned alias of the session call": ("DELETE", f"{account}/v1alpha1/sessions/{first_sid}"),
            "the session call with a trailing slash": ("DELETE", f"{account}/sessions/{first_sid}/"),
            "PUT on the session call": ("PUT", f"{account}/sessions/{first_sid}"),
            "the session call with a query (the page sends none)": ("DELETE", f"{account}/sessions?current=true"),
            "DELETE on the account itself": ("DELETE", f"{account}/"),
            "DELETE on the token endpoint": ("DELETE", discovery["token_endpoint"]),
        }
        answers = {
            what: requests.request(
                method,
                url,
                headers={**bearer, "Content-Type": "application/json"},
                data='"x"',
                timeout=10,
                verify=CA_FILE,
            )
            for what, (method, url) in other.items()
        }
        wrong = {what: answer.status_code for what, answer in answers.items() if answer.status_code != 405}
        still = here.get(f"{account}/credentials", headers=bearer).json()
        check(
            "device",
            "every other DELETE and PUT of the account API is refused by the entry (405) with the person's own "
            "token on it: the password is still there and nobody was signed out",
            not wrong and still == credentials and listed() == everyone,
            json.dumps(wrong),
        )
        admin_paths = {
            path: requests.delete(f"{ORIGIN}{path}", headers=bearer, timeout=10, verify=CA_FILE).status_code
            for path in (
                f"/idp/admin/realms/{idp_init.REALM}/sessions/{first_sid}",
                f"/idp/admin/realms/{idp_init.REALM}/users/{unverified(page['access_token'])[1].get('sub')}",
                f"/idp/realms/master/account/sessions/{first_sid}",
            )
        }
        check(
            "device",
            "DELETE opens no way to the administration API or to another realm: 404 from the entry, as before",
            set(admin_paths.values()) == {404},
            json.dumps(admin_paths),
        )

        # ── whose sessions, and by which token ───────────────────────────────
        # The entry lets the three calls through for anybody; that they end the caller's own sessions
        # and nothing else is the provider's doing. Held here, so that a change of the realm (the
        # account audience in another client's token) or of the provider does not go unnoticed.
        idp_init.ensure_user(admin, shared, email=stranger, password=password, groups=(), temporary=False)
        theirs, _their_browser, _a = login(discovery, email=stranger, password=password)
        their_sid = str(unverified(theirs["access_token"])[1].get("sid"))
        json_type = {"Content-Type": "application/json"}
        reached = here.delete(f"{account}/sessions/{their_sid}", headers={**bearer, **json_type})
        check(
            "device",
            "the call names somebody else's session: answered like an unknown id, and that person stays signed in",
            reached.status_code == 204 and userinfo(theirs) == 200 and refreshed(theirs, CLIENT_ID) == 200,
            f"HTTP {reached.status_code}, their userinfo HTTP {userinfo(theirs)}",
        )
        without = {
            "the console's access token": {"Authorization": f"Bearer {first['access_token']}"},
            "the console's ID token": {"Authorization": f"Bearer {first['id_token']}"},
            "the MCP proxy's access token": {"Authorization": f"Bearer {proxy['access_token']}"},
            "the MCP proxy's ID token": {"Authorization": f"Bearer {proxy['id_token']}"},
            "no token": {},
        }
        refused = {
            what: requests.delete(
                f"{account}/sessions",
                headers={**token, **json_type, "Accept": "application/json"},
                timeout=10,
                verify=CA_FILE,
            ).status_code
            for what, token in without.items()
        }
        # The page's browser session, cookies and all, without the bearer token: what another site could make it send.
        refused["the signed-in browser's cookies alone"] = here.delete(
            f"{account}/sessions", headers={**json_type, "Accept": "application/json"}
        ).status_code
        check(
            "device",
            "only the account page's own token signs anybody out: a token of the console or of the MCP proxy, no "
            "token, and the browser's cookies without a token are refused by the provider (401)",
            set(refused.values()) == {401} and listed() == everyone,
            json.dumps(refused),
        )
        cross = here.delete(
            f"{account}/sessions/{first_sid}", headers={**bearer, **json_type, "Origin": "https://attacker.example"}
        )
        check(
            "device",
            "with the right token from a page of another origin the provider refuses the call (403)",
            cross.status_code == 403 and listed() == everyone,
            f"HTTP {cross.status_code}",
        )

        # ── "sign out" of one device ─────────────────────────────────────────
        before = len(received())
        started = time.monotonic()
        one = here.delete(f"{account}/sessions/{first_sid}", headers={**bearer, "Content-Type": "application/json"})
        check(
            "device",
            '"sign out" of one device: the page\'s call (DELETE …/account/sessions/<id>) reaches the provider',
            one.status_code == 204,
            f"HTTP {one.status_code}",
        )
        check(
            "device",
            "that session is over at once: gone from the list, its refresh token refused, its access token refused "
            "at userinfo (what COA's entry asks about a console token), and its browser gets the sign-in form",
            listed() == everyone - {first_sid}
            and refreshed(first, spec.client_id, secret) == 400
            and userinfo(first) == 401
            and not signs_in_silently(first_browser),
            f"refresh HTTP {refreshed(first, spec.client_id, secret)}, userinfo HTTP {userinfo(first)}",
        )
        notice = notice_for(first_sid, before)
        check(
            "device",
            "the console is told: a logout token for that session arrives at its back-channel address and is "
            "accepted as the console accepts it",
            notice.get("accepted") is True and notice.get("sub") == unverified(first["id_token"])[1].get("sub"),
            f"after {time.monotonic() - started:.1f} s: "
            + json.dumps({k: notice.get(k) for k in ("accepted", "reason")}),
        )
        check(
            "device",
            "the other devices are untouched: the second console session, the proxy's and the page's own go on",
            userinfo(second) == 200
            and signs_in_silently(second_browser)
            and refreshed(proxy, CLIENT_ID) == 200
            and here.get(f"{account}/", headers=bearer).status_code == 200,
        )

        # ── "end the sessions" of one application ────────────────────────────
        proxy = token_request(
            discovery, {"grant_type": "refresh_token", "refresh_token": proxy["refresh_token"], "client_id": CLIENT_ID}
        ).json()
        ended = here.delete(
            f"{account}/applications/{CLIENT_ID}/sessions", headers={**bearer, "Content-Type": "application/json"}
        )
        check(
            "device",
            '"end the sessions" of one application (DELETE …/account/applications/<client>/sessions): the MCP '
            "proxy's refresh token is refused, the console's session goes on",
            ended.status_code == 204 and refreshed(proxy, CLIENT_ID) == 400 and userinfo(second) == 200,
            f"HTTP {ended.status_code}, proxy refresh HTTP {refreshed(proxy, CLIENT_ID)}",
        )

        # ── "sign out all devices" ───────────────────────────────────────────
        before = len(received())
        everything = here.delete(f"{account}/sessions", headers={**bearer, "Content-Type": "application/json"})
        check(
            "device",
            '"sign out all devices" (DELETE …/account/sessions): every other session is over - refresh and '
            "userinfo refused, the sign-in form again - and the console is told about it",
            everything.status_code == 204
            and refreshed(second, spec.client_id, secret) == 400
            and userinfo(second) == 401
            and not signs_in_silently(second_browser)
            and notice_for(second_sid, before).get("accepted") is True,
            f"HTTP {everything.status_code}, userinfo HTTP {userinfo(second)}",
        )
        check(
            "device",
            "only the page's own session is left (the page then signs itself out by the ordinary logout address)",
            listed() == {here_sid},
            f"{len(listed())} listed",
        )
    finally:
        idp_init.delete_user(admin, shared, email)
        idp_init.delete_user(admin, shared, stranger)


def check_console_token(discovery: dict[str, Any]) -> None:  # noqa: PLR0915
    """No browser holds a token COA accepts: the console's back end holds it, and the entry takes only that one.

    Three things against the real provider. What the console's back end gets (the console
    audience, by scope, on a fifteen-minute token of its own client). What COA's verifiers do
    with it and with every other token of the realm - the entry's own rule (coa_entry.tokens,
    ConsoleGate), and coa_common as the API's authorizer, the serve runtime and the MCP runtime
    are configured. And what a page at the console's origin can still turn a signed-in
    person's session into: nothing any of them accepts.
    """
    console_origin = ENV.get("IDP_GATE_LAUNCHPAD_ORIGIN", "https://127.0.0.1:28444")
    console_page = f"{console_origin}/authenticate/"  # a page of the console that is no client's callback
    host_address = "203.0.113.30"  # the console host's own address, as the entry is told it
    spec = idp_init.launchpad_login_client(console_origin)
    callback = spec.redirect_uris[0]
    shared = dataclasses.replace(CONFIG, login_clients=(spec,))
    admin = idp_init.KeycloakAdmin(shared)
    name = f"pages-{secrets.token_hex(3)}"
    user_email = f"{name}@example.com"
    user_password = "Console-" + secrets.token_hex(8)
    user_group = "launchpad-users"
    console_scope = f"{SCOPE} {idp_init.CONSOLE_AUDIENCE}"
    ca_bundle = resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE})

    def refresh(refresh_token: str, secret: str, scope: str | None) -> requests.Response:
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": spec.client_id,
            "client_secret": secret,
        }
        return token_request(discovery, {**data, **({"scope": scope} if scope is not None else {})})

    def access_claims(response: requests.Response) -> dict[str, Any]:
        return unverified(response.json()["access_token"])[1] if response.status_code == 200 else {}

    # ── the entry's own rule, with the real provider behind it ───────────────
    async def fetch_keys() -> dict[str, Any]:
        return dict(requests.get(JWKS_ONLY_URL, timeout=10).json())

    asked: list[int] = []

    async def confirm(token: str) -> bool:
        # As the entry asks (coa_entry.app): the provider's own address inside the VPC, with the public
        # origin in the forwarding headers, because the provider derives its issuer from them.
        public = urlsplit(ORIGIN)
        answer = requests.get(
            f"{ENV['IDP_BASE_URL']}/realms/{idp_init.REALM}/protocol/openid-connect/userinfo",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": public.netloc,
                "X-Forwarded-Port": str(public.port or 443),
            },
            timeout=10,
            allow_redirects=False,
        )
        asked.append(answer.status_code)
        if answer.status_code == 200:
            return True
        if answer.status_code == 401:
            return False
        raise entry_tokens.ConfirmationUnavailableError(f"HTTP {answer.status_code}")

    def gate() -> Any:
        # A new one each time: nothing remembered from an earlier question to the provider.
        keys = entry_tokens.TokenVerifier(issuer=ISSUER, audiences=[CLIENT_ID], fetch_jwks=fetch_keys)
        return entry_tokens.ConsoleGate(
            verifier=keys,
            audience=idp_init.CONSOLE_AUDIENCE,
            authorized_parties=[spec.client_id],
            addresses=[host_address],
            confirm=confirm,
        )

    def entry_says(token: str, peer: str = host_address, through: Any = None) -> tuple[str, dict[str, Any]]:
        """("admitted", claims) or (the entry's reason for the log, {})."""
        try:
            return "admitted", asyncio.run((through or gate()).admit(f"Bearer {token}", peer))
        except entry_tokens.TokenError as refused:
            return refused.reason, {}
        except (entry_tokens.KeysUnavailableError, entry_tokens.ConfirmationUnavailableError) as unavailable:
            return f"unavailable: {unavailable}", {}

    def library(audiences: Any) -> Any:
        return build_token_authorizer(
            issuer=ISSUER,
            client_id=audiences,
            group_claim_name=idp_init.GROUP_CLAIM,
            ca_bundle=ca_bundle,
        )

    def library_says(audiences: Any, token: str) -> tuple[bool, str]:
        try:
            accepted = library(audiences).validate(f"Bearer {token}")
        except ValueError as refused:
            return False, str(refused)[:80]
        return True, f"principal={accepted.principal_id} groups={accepted.groups}"

    try:
        initialize_again(shared, "unused-" + secrets.token_hex(4))
        current = idp_init.find_login_client(admin, shared, spec.client_id) or {}
        secret = idp_init.read_login_client_secret(admin, shared, str(current["id"]))
        idp_init.ensure_user(
            admin,
            shared,
            username=name,
            email=user_email,
            password=user_password,
            groups=(user_group,),
            temporary=False,
        )
        account_id = str((idp_init.find_user_by_username(admin, shared, name) or {}).get("id"))

        # ── the realm: no browser client, one scope for the console audience ─
        _s, _h, clients = admin.request("GET", f"/{idp_init.REALM}/clients")
        public = sorted(str(c["clientId"]) for c in clients if c.get("publicClient") and c.get("enabled"))
        cli = next(c for c in clients if c["clientId"] == CLIENT_ID)
        check(
            "bff",
            "the one public client of COA's is the MCP proxy's: a loopback callback, "
            "no web origin, nowhere to land after logout",
            CLIENT_ID == "coa-mcp-cli"
            and cli.get("redirectUris") == [MCP_REDIRECT]
            and not cli.get("webOrigins")
            and not (cli.get("attributes") or {}).get("post.logout.redirect.uris"),
            json.dumps(
                {"public": public, "redirectUris": cli.get("redirectUris"), "webOrigins": cli.get("webOrigins")}
            ),
        )
        check(
            "bff",
            "the console's client can ask for exactly one scope beyond its defaults: coa-console",
            idp_init.login_client_optional_audiences(admin, str(current["id"])) == (idp_init.CONSOLE_AUDIENCE,),
        )
        advertised = requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10, verify=CA_FILE).json()
        check(
            "bff",
            "the provider's metadata lists the scope (the console looks there before it asks for it at sign-in)",
            idp_init.CONSOLE_AUDIENCE in (advertised.get("scopes_supported") or []),
            json.dumps(sorted(advertised.get("scopes_supported") or [])),
        )

        # ── what the console's back end gets ─────────────────────────────────
        tokens, session, _action = login(
            discovery,
            email=name,
            password=user_password,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret,
            scope=console_scope,
        )
        console_token = tokens["access_token"]
        claims = unverified(console_token)[1]
        check(
            "bff",
            "signed in with the scope coa-console, the back end's access token names the console audience next "
            "to the delegated one, is issued to launchpad-web, lasts fifteen minutes, and carries sub, e-mail, groups",
            sorted(_audiences(claims)) == sorted([idp_init.CONSOLE_AUDIENCE, idp_init.DELEGATED_AUDIENCE])
            and claims.get("azp") == spec.client_id
            and 0 < claims["exp"] - claims["iat"] <= idp_init.LOGIN_ACCESS_TOKEN_LIFESPAN_S
            and claims.get("sub") == account_id
            and claims.get("email") == user_email
            and claims.get(idp_init.GROUP_CLAIM) == [user_group]
            and idp_init.CONSOLE_AUDIENCE in str(claims.get("scope", "")).split(),
            json.dumps(
                {k: claims.get(k) for k in ("aud", "azp", "scope")} | {"lifetime": claims["exp"] - claims["iat"]}
            ),
        )
        check(
            "bff",
            "its refresh token is good for the console's own session and no longer: eight hours, not the realm's day",
            0 < int(tokens.get("refresh_expires_in", 0)) <= idp_init.LOGIN_SESSION_S,
            f"refresh_expires_in={tokens.get('refresh_expires_in')}",
        )
        id_claims = unverified(tokens["id_token"])[1]
        check(
            "bff",
            "the ID token of that sign-in names the client only: neither audience",
            _audiences(id_claims) == [spec.client_id],
            json.dumps(id_claims.get("aud")),
        )
        delegated_only = refresh(tokens["refresh_token"], secret, SCOPE)
        check(
            "bff",
            "renewed with scope=openid email profile (an agent's call), the token names the delegated audience "
            "alone: the console audience does not ride along",
            _audiences(access_claims(delegated_only)) == [idp_init.DELEGATED_AUDIENCE],
            json.dumps(access_claims(delegated_only).get("aud")),
        )
        delegated_token = delegated_only.json().get("access_token", "")
        with_console = refresh(tokens["refresh_token"], secret, console_scope)
        check(
            "bff",
            "renewed with the scope coa-console (a page's request), it names the console audience again",
            idp_init.CONSOLE_AUDIENCE in _audiences(access_claims(with_console)),
            json.dumps(access_claims(with_console).get("aud")),
        )
        unscoped = refresh(tokens["refresh_token"], secret, None)
        info(
            "bff",
            "renewed without a scope parameter (recorded): the token has the scopes of the sign-in, so a caller "
            "that wants the delegated audience alone must say so",
            json.dumps(access_claims(unscoped).get("aud")),
        )

        # A sign-in that did not ask for the scope cannot grow it afterwards.
        plain, _plain_session, _a = login(
            discovery,
            email=name,
            password=user_password,
            redirect_uri=callback,
            client_id=spec.client_id,
            client_secret=secret,
        )
        grown = refresh(plain["refresh_token"], secret, console_scope)
        check(
            "bff",
            "a sign-in without the scope gets no console audience, and cannot add it when it renews",
            _audiences(unverified(plain["access_token"])[1]) == [idp_init.DELEGATED_AUDIENCE]
            and idp_init.CONSOLE_AUDIENCE not in _audiences(access_claims(grown)),
            f"renewal with the scope: HTTP {grown.status_code} {json.dumps(access_claims(grown).get('aud'))}",
        )

        # The person's own MCP client (the proxy): a session of its own, through the public client.
        cli_tokens, _cli_session, _a = login(discovery, email=name, password=user_password)
        cli_id = unverified(cli_tokens["id_token"])[1]
        check(
            "bff",
            "the MCP proxy's token is its own client's: audience coa-mcp-cli, one hour (not renewed during a run)",
            _audiences(cli_id) == [CLIENT_ID]
            and idp_init.MCP_TOKEN_LIFESPAN_S - 10 <= cli_id["exp"] - cli_id["iat"] <= idp_init.MCP_TOKEN_LIFESPAN_S,
            json.dumps({"aud": cli_id.get("aud"), "lifetime": cli_id["exp"] - cli_id["iat"]}),
        )

        # ── the entry: the API, the question service, downloads ──────────────
        verdict, admitted = entry_says(console_token)
        check(
            "bff",
            "the entry admits the console's token from the console host's address, as that account, after asking "
            "the provider (inside the VPC, as the public origin) and being told it is good",
            verdict == "admitted"
            and admitted.get("sub") == account_id
            and admitted.get("email") == user_email
            and asked == [200],
            f"{verdict}; userinfo answered {asked}",
        )
        for what, token, peer in (
            ("the same token from another address", console_token, "198.51.100.77"),
            ("the token an agent's call carries (delegated audience alone)", delegated_token, host_address),
            ("the console client's ID token", tokens["id_token"], host_address),
            ("the console client's refresh token", tokens["refresh_token"], host_address),
            ("the MCP proxy's ID token", cli_tokens["id_token"], host_address),
            ("the MCP proxy's access token", cli_tokens["access_token"], host_address),
        ):
            asked.clear()
            verdict, _claims = entry_says(token, peer)
            check(
                "bff",
                f"the entry refuses, for the API, the question service and downloads: {what}",
                verdict not in ("admitted",) and not verdict.startswith("unavailable") and asked == [],
                verdict[:90],
            )
        mcp_rule = entry_tokens.TokenVerifier(issuer=ISSUER, audiences=[CLIENT_ID], fetch_jwks=fetch_keys)

        def mcp_says(token: str) -> str:
            try:
                asyncio.run(mcp_rule.verify(token))
            except entry_tokens.TokenError as refused:
                return refused.reason
            return "admitted"

        check(
            "bff",
            "the MCP endpoint takes the proxy's ID token and neither token of the console's client",
            mcp_says(cli_tokens["id_token"]) == "admitted"
            and mcp_says(console_token) == "wrong audience"
            and mcp_says(delegated_token) == "wrong audience",
            f"{mcp_says(cli_tokens['id_token'])} / {mcp_says(console_token)} / {mcp_says(delegated_token)}",
        )

        # ── behind the entry: coa_common, as each verifier is configured ─────
        api = idp_init.CONSOLE_AUDIENCE  # the API's authorizer (CLIENT_ID in /<prefix>/config: oidcSettings.clientId)
        serve = [idp_init.CONSOLE_AUDIENCE, CLIENT_ID, "coa-mcp-service"]
        accepted = library(api).validate(f"Bearer {console_token}")
        check(
            "bff",
            "the API's authorizer (coa_common, audience coa-console) reads the same user from the console's "
            "access token as it read from an ID token: principal = e-mail, the groups, sub",
            accepted.principal_id == user_email
            and accepted.email == user_email
            and accepted.sub == account_id
            and accepted.groups == [user_group],
            f"principal={accepted.principal_id} groups={accepted.groups}",
        )
        matrix = (
            ("the API's authorizer refuses the token of an agent's call", api, delegated_token, False),
            ("the API's authorizer refuses the MCP proxy's ID token", api, cli_tokens["id_token"], False),
            ("the API's authorizer refuses the console client's ID token", api, tokens["id_token"], False),
            ("the serve runtime accepts the console's token", serve, console_token, True),
            (
                "the serve runtime accepts the MCP proxy's ID token (the MCP runtime hands it on)",
                serve,
                cli_tokens["id_token"],
                True,
            ),
            ("the MCP runtime accepts the proxy's ID token", CLIENT_ID, cli_tokens["id_token"], True),
            ("the MCP runtime refuses the console's token", CLIENT_ID, console_token, False),
        )
        for what, audiences, token, expected in matrix:
            ok, detail = library_says(audiences, token)
            check("bff", what, ok is expected, detail)

        # ── a page at the console's origin, with the person signed in ────────
        # ``session`` holds the provider's cookies of the person who signed in at the console.
        def silent(client_id: str, redirect_uri: str, **extra: str) -> requests.Response:
            params = {**authorize_params(redirect_uri, pkce()[1]), "client_id": client_id, "prompt": "none", **extra}
            return session.get(discovery["authorization_endpoint"], params=params, allow_redirects=False, timeout=10)

        def handed_out(answer: requests.Response) -> bool:
            target = answer.headers.get("Location", "")
            return any(marker in target for marker in ("code=", "access_token=", "id_token="))

        attempts: tuple[tuple[str, str, str, dict[str, str]], ...] = (
            ("the proxy's client, at the console's page", CLIENT_ID, console_page, {}),
            ("the proxy's client, at the entry's page", CLIENT_ID, UNREGISTERED_ENTRY_CALLBACK, {}),
            ("the proxy's client, at the console's origin", CLIENT_ID, f"{console_origin}/", {}),
            ("the console's client, at the console's page", spec.client_id, console_page, {}),
            (
                "the proxy's client, tokens in the fragment (implicit)",
                CLIENT_ID,
                MCP_REDIRECT,
                {"response_type": "token"},
            ),
            (
                "the console's client, an ID token in the fragment",
                spec.client_id,
                callback,
                {"response_type": "id_token"},
            ),
            (
                "the console's client, code and token together",
                spec.client_id,
                callback,
                {"response_type": "code token"},
            ),
        )
        for what, client_id, redirect_uri, extra in attempts:
            answer = silent(client_id, redirect_uri, **extra)
            check(
                "bff",
                f"a page gets nothing from the signed-in session through {what}",
                not handed_out(answer) and answer.status_code in (302, 400),
                f"HTTP {answer.status_code} {answer.headers.get('Location', '')[:70]}",
            )

        # What is left: a code for the console's back end, and a code at the proxy's loopback address.
        to_back_end = silent(spec.client_id, callback, scope=console_scope)
        code = (parse_qs(urlsplit(to_back_end.headers.get("Location", "")).query).get("code") or [""])[0]
        without_secret = requests.post(
            discovery["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": callback,
                "client_id": spec.client_id,
            },
            headers={"Origin": console_origin},
            timeout=10,
            verify=CA_FILE,
        )
        check(
            "bff",
            "the code the console's back end is sent is worth nothing to a page: without the client's secret the "
            "token endpoint gives no token",
            bool(code)
            and without_secret.status_code in (400, 401)
            and not any(kind in without_secret.text for kind in ("access_token", "id_token", "refresh_token")),
            f"HTTP {without_secret.status_code} {without_secret.json().get('error')}",
        )
        info(
            "bff",
            "that refusal is readable from the console's origin (recorded: the provider lets any origin read "
            "the error of a client it could not authenticate; there is no token in it)",
            f"ACAO={acao(without_secret)}",
        )
        loopback_verifier, loopback_challenge = pkce()
        to_loopback = session.get(
            discovery["authorization_endpoint"],
            params={**authorize_params(MCP_REDIRECT, loopback_challenge), "prompt": "none"},
            allow_redirects=False,
            timeout=10,
        )
        loopback_code = (parse_qs(urlsplit(to_loopback.headers.get("Location", "")).query).get("code") or [""])[0]
        from_page = requests.post(
            discovery["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": loopback_code,
                "redirect_uri": MCP_REDIRECT,
                "client_id": CLIENT_ID,
                "code_verifier": loopback_verifier,
            },
            headers={"Origin": console_origin},
            timeout=10,
            verify=CA_FILE,
        )
        preflight = requests.options(
            discovery["token_endpoint"],
            headers={
                "Origin": console_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
            timeout=10,
            verify=CA_FILE,
        )
        check(
            "bff",
            "the proxy's code goes to http://localhost:9876 on the person's own machine, where no page can read "
            "it; and exchanged from a page at the console's origin - valid code, valid verifier - it yields no "
            "token: the token endpoint refuses that origin for this client",
            to_loopback.headers.get("Location", "").startswith(f"{MCP_REDIRECT}?")
            and bool(loopback_code)
            and from_page.status_code in (400, 403)
            and not any(kind in from_page.text for kind in ("access_token", "id_token", "refresh_token"))
            and acao(from_page) is None,
            f"exchange HTTP {from_page.status_code} ACAO={acao(from_page)}",
        )
        info(
            "bff",
            "a preflight for the token endpoint from the console's origin (recorded: the provider answers every "
            "preflight; it is the request itself that is refused)",
            f"HTTP {preflight.status_code} ACAO={acao(preflight)}",
        )
        stray = from_page.json() if from_page.status_code == 200 else {}
        if stray.get("id_token"):
            # Were that code exchanged all the same (a process on the person's machine can): it is the
            # proxy's token, which the API, the question service and downloads refuse.
            asked.clear()
            verdict, _claims = entry_says(stray["id_token"])
            ok, detail = library_says(api, stray["id_token"])
            check(
                "bff",
                "and a token obtained that way is the proxy's: refused by the entry for the API, the question "
                "service and downloads, and by the API's authorizer",
                verdict != "admitted" and not ok,
                f"entry: {verdict}; authorizer: {detail}",
            )

        # ── disabled at the provider: the token stops at the entry at once ───
        asked.clear()
        kept = gate()
        check("bff", "before: the entry admits the token", entry_says(console_token, through=kept)[0] == "admitted")
        idp_init.set_user_enabled(admin, shared, None, False, username=name)
        verdict, _claims = entry_says(console_token)
        still_valid_offline, detail = library_says(api, console_token)
        check(
            "bff",
            "after disable-user the entry refuses the same unexpired token: the provider no longer stands behind it",
            verdict.startswith("the identity provider no longer accepts") and asked[-1] == 401,
            f"{verdict[:60]}; userinfo answered {asked}",
        )
        check(
            "bff",
            "an entry that had asked within the last minute still admits it (the answer is kept for at most 60 s)",
            entry_says(console_token, through=kept)[0] == "admitted" and entry_tokens.CONFIRMATION_TTL_SECONDS <= 60,
        )
        info(
            "bff",
            "the same token checked offline only (signature, audience, expiry), as the verifiers behind the entry do",
            "still verifies until it expires" if still_valid_offline else f"refused: {detail}",
        )
        idp_init.set_user_enabled(admin, shared, None, True, username=name)
    finally:
        idp_init.delete_user(admin, shared, username=name)
        idp_init.delete_login_client(admin, shared, spec.client_id)
        _s, _h, groups = admin.request(
            "GET", f"/{idp_init.REALM}/groups", query={"search": user_group, "exact": "true"}
        )
        for found in groups or []:
            admin.request("DELETE", f"/{idp_init.REALM}/groups/{found['id']}", allow=(404,))
        # Back to a deployment without a console, which is what the other checks and phase 2 describe.
        initialize_again(CONFIG, "unused-" + secrets.token_hex(4))

    after = requests.get(
        discovery["authorization_endpoint"],
        params={**authorize_params(callback, pkce()[1]), "client_id": spec.client_id},
        allow_redirects=False,
        timeout=10,
        verify=CA_FILE,
    )
    check(
        "bff",
        "a deployment without a console has no console client either: its callback is refused again",
        "code=" not in after.headers.get("Location", "") and after.status_code in (400, 302),
        f"HTTP {after.status_code}",
    )


def check_asserted_state(discovery: dict[str, Any]) -> None:
    """What every run puts back on the real provider."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    realm_path = f"/{idp_init.REALM}"
    limits = {
        "bruteForceProtected": True,
        "permanentLockout": False,
        "failureFactor": idp_init.BRUTE_FORCE_FAILURES,
        "waitIncrementSeconds": idp_init.BRUTE_FORCE_WAIT_INCREMENT_S,
        "maxFailureWaitSeconds": idp_init.BRUTE_FORCE_MAX_WAIT_S,
    }
    _s, _h, realm = admin.request("GET", realm_path)
    check(
        "R12",
        "brute-force protection is on in the users' realm, temporary, with the stated limits",
        {key: realm.get(key) for key in limits} == limits,
        json.dumps({key: realm.get(key) for key in limits}),
    )

    def web_client() -> dict[str, Any]:
        _s, _h, found = admin.request("GET", f"{realm_path}/clients", query={"clientId": CLIENT_ID})
        return found[0]

    def mappers(internal_id: str) -> list[str]:
        _s, _h, found = admin.request("GET", f"{realm_path}/clients/{internal_id}/protocol-mappers/models")
        return sorted(str(m["name"]) for m in found or [])

    before = web_client()
    internal_id = str(before["id"])
    check(
        "R12",
        "the public client carries the one protocol mapper the initializer gave it",
        mappers(internal_id) == [idp_init.GROUP_MAPPER_NAME],
        json.dumps(mappers(internal_id)),
    )
    stray = {k: v for k, v in (before.get("attributes") or {}).items() if k in idp_init.CLIENT_ATTRIBUTES_NEVER}
    check(
        "R12",
        "none of the grants and overrides no client uses is on the public client",
        all(value in ("", "false") for value in stray.values())
        and not before.get("directAccessGrantsEnabled")
        and not before.get("implicitFlowEnabled")
        and not before.get("authorizationServicesEnabled")
        and not before.get("rootUrl")
        and not before.get("adminUrl"),
        json.dumps(stray),
    )

    # Somebody with the administration credential loosens the realm and the client …
    loosened_realm = {"bruteForceProtected": False, "permanentLockout": True, "failureFactor": 100000}
    loosened_client = {
        **before,
        "directAccessGrantsEnabled": True,
        "implicitFlowEnabled": True,
        "fullScopeAllowed": True,
        "rootUrl": "https://attacker.example",
        "webOrigins": ["*"],
        "redirectUris": [*(before.get("redirectUris") or []), "https://attacker.example/*"],
        "attributes": {
            **(before.get("attributes") or {}),
            "oauth2.device.authorization.grant.enabled": "true",
            "access.token.lifespan": "31536000",
            "backchannel.logout.url": "https://attacker.example/sessions",
        },
    }
    try:
        admin.request("PUT", realm_path, loosened_realm)
        admin.request("PUT", f"{realm_path}/clients/{internal_id}", loosened_client)
        admin.request(
            "POST",
            f"{realm_path}/clients/{internal_id}/protocol-mappers/models",
            {
                "name": "everybody-admin",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-hardcoded-claim-mapper",
                "config": {
                    "claim.name": idp_init.GROUP_CLAIM,
                    "claim.value": json.dumps([CONFIG.admin_group]),
                    "jsonType.label": "JSON",
                    "id.token.claim": "true",
                    "access.token.claim": "true",
                },
            },
        )
        _s, _h, during_realm = admin.request("GET", realm_path)
        during = web_client()
        took = (
            during_realm.get("bruteForceProtected") is False
            and during.get("directAccessGrantsEnabled") is True
            and "everybody-admin" in mappers(internal_id)
        )
        info("R12", "the loosening took on the real provider before the next run", str(took))
    finally:
        # … and the next run of the initializer puts both back.
        initialize_again(CONFIG, "unused-" + secrets.token_hex(4))

    _s, _h, realm = admin.request("GET", realm_path)
    check(
        "R12",
        "a run of the initializer puts the realm's brute-force protection and its limits back",
        took and {key: realm.get(key) for key in limits} == limits,
        json.dumps({key: realm.get(key) for key in limits}),
    )
    after = web_client()
    attributes = after.get("attributes") or {}
    check(
        "R12",
        "and puts the loosened client back: flows, scope, URLs, origins, redirect URIs, attributes",
        took
        and not after.get("directAccessGrantsEnabled")
        and not after.get("implicitFlowEnabled")
        and after.get("fullScopeAllowed") is False
        and not after.get("rootUrl")
        and not after.get("webOrigins")
        and after.get("redirectUris") == [MCP_REDIRECT]
        and attributes.get("oauth2.device.authorization.grant.enabled") in (None, "", "false")
        and attributes.get("access.token.lifespan") == str(idp_init.MCP_TOKEN_LIFESPAN_S)
        and not attributes.get("post.logout.redirect.uris")
        and not attributes.get("backchannel.logout.url"),
        json.dumps(
            {
                "webOrigins": after.get("webOrigins"),
                "rootUrl": after.get("rootUrl"),
                "access.token.lifespan": attributes.get("access.token.lifespan"),
                "device": attributes.get("oauth2.device.authorization.grant.enabled"),
            }
        ),
    )
    check(
        "R12",
        "and removes the protocol mapper it did not add (a fixed Admin group for everybody)",
        took and mappers(internal_id) == [idp_init.GROUP_MAPPER_NAME],
        json.dumps(mappers(internal_id)),
    )
    # The client still does what it is for: the administrator signs in and the token says who they are.
    tokens, _session, _action = login(discovery, email=ADMIN_LOGIN, password=ADMIN_PASSWORD)
    claims = unverified(tokens["id_token"])[1]
    check(
        "R12",
        "after that the public client still signs the administrator in, with the groups of their own account",
        # (by now a run with a console has put the administrator into the console administrators' group as well)
        claims.get("email") == ADMIN_EMAIL
        and claims.get(idp_init.GROUP_CLAIM) == sorted([CONFIG.admin_group, idp_init.CONSOLE_ADMIN_GROUP]),
        json.dumps({"email": claims.get("email"), "groups": claims.get(idp_init.GROUP_CLAIM)}),
    )


def check_service_identity_survives_a_run(discovery: dict[str, Any]) -> None:
    """A service identity on the real provider: what a run asserts on it leaves its token as it was."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    name = "gate" + secrets.token_hex(3)
    client_id = idp_init.service_client_id(name)

    def mappers(internal_id: str) -> list[str]:
        _s, _h, found = admin.request("GET", f"/{idp_init.REALM}/clients/{internal_id}/protocol-mappers/models")
        return sorted(str(m["name"]) for m in found or [])

    def token(secret: str) -> requests.Response:
        return token_request(
            discovery, {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
        )

    try:
        internal_id, _created = idp_init.ensure_service_client(admin, CONFIG, name)
        check(
            "svc",
            "a new service identity has the one protocol mapper the initializer gave it (the provider adds none)",
            mappers(internal_id) == [idp_init.SERVICE_AUDIENCE_MAPPER_NAME],
            json.dumps(mappers(internal_id)),
        )
        secret = idp_init.read_service_client_secret(admin, CONFIG, internal_id)
        idp_init.set_service_client_enabled(admin, CONFIG, name, True)
        first = token(secret)
        before = unverified(first.json()["access_token"])[1] if first.status_code == 200 else {}
        check(
            "svc",
            "enabled, it gets a token as itself with the service audience",
            first.status_code == 200 and idp_init.SERVICE_AUDIENCE in _audiences(before),
            f"HTTP {first.status_code} aud={before.get('aud')}",
        )
        check(
            "svc",
            "that token names the identity and nothing about the caller: no host, no address, no e-mail, no groups",
            before.get("azp") == client_id
            and not {"clientHost", "clientAddress", "email", idp_init.GROUP_CLAIM, "realm_access"} & set(before),
            json.dumps(sorted(before)),
        )
        admin.request(
            "POST",
            f"/{idp_init.REALM}/clients/{internal_id}/protocol-mappers/models",
            {
                "name": "extra-audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": CLIENT_ID, "access.token.claim": "true"},
            },
        )
        widened = unverified(token(secret).json()["access_token"])[1]
        info(
            "svc",
            "with a foreign audience mapper its token carries the public client's audience",
            str(widened.get("aud")),
        )

        initialize_again(CONFIG, "unused-" + secrets.token_hex(4))

        second = token(secret)
        after = unverified(second.json()["access_token"])[1] if second.status_code == 200 else {}
        check(
            "svc",
            "a run of the initializer removes the foreign mapper and leaves the identity enabled, with its secret",
            mappers(internal_id) == [idp_init.SERVICE_AUDIENCE_MAPPER_NAME] and second.status_code == 200,
            f"{json.dumps(mappers(internal_id))} HTTP {second.status_code}",
        )
        check(
            "svc",
            "and its token is what it was before: same subject, same audience, the same set of claims",
            CLIENT_ID in _audiences(widened)
            and _audiences(after) == _audiences(before)
            and after.get("sub") == before.get("sub")
            and sorted(after) == sorted(before),
            json.dumps(
                {
                    "aud": [before.get("aud"), after.get("aud")],
                    "same subject": after.get("sub") == before.get("sub"),
                    "claims only before": sorted(set(before) - set(after)),
                    "claims only after": sorted(set(after) - set(before)),
                }
            ),
        )
    finally:
        idp_init.delete_service_client(admin, CONFIG, name)


def check_user_actions(discovery: dict[str, Any]) -> None:
    """disable-user, enable-user and get-user (idp_init.set_user_enabled, describe_user) against the real provider."""
    admin = idp_init.KeycloakAdmin(CONFIG)
    name = f"switched-{secrets.token_hex(4)}"
    email = f"{name}@example.com"
    password = "Switched-" + secrets.token_hex(8)
    group = "launchpad-users"
    try:
        idp_init.ensure_user(
            admin, CONFIG, username=name, email=email, password=password, groups=(group,), temporary=False
        )
        described = idp_init.describe_user(admin, CONFIG, email) or {}
        account_id = str(described.get("id") or "")
        check(
            "user",
            "get-user: an account add-user created has its login name and its address, is enabled, verified, "
            "in its group, and has a number",
            described
            == {
                "id": account_id,
                "username": name,
                "email": email,
                "enabled": True,
                "emailVerified": True,
                "approved": True,
                "groups": [group],
                "groupPaths": [f"/{group}"],
            }
            and bool(account_id),
            json.dumps({**described, "id": "<id>" if account_id else None}),
        )
        check(
            "user",
            "get-user: an address nobody has is simply absent",
            idp_init.describe_user(admin, CONFIG, f"nobody-{secrets.token_hex(4)}@example.com") is None,
        )
        check(
            "user",
            "disable-user and enable-user report an unknown account and create nothing",
            idp_init.set_user_enabled(admin, CONFIG, "nobody-at-all@example.com", False) is False
            and idp_init.set_user_enabled(admin, CONFIG, "nobody-at-all@example.com", True) is False
            and idp_init.find_user(admin, CONFIG, "nobody-at-all@example.com") is None,
        )

        tokens, session, _action = login(discovery, email=email, password=password)
        check(
            "user",
            "get-user: the account's number is the sub of the tokens it signs in with",
            unverified(tokens["id_token"])[1].get("sub") == account_id,
        )
        refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": CLIENT_ID}
        check(
            "user",
            "before: the account's refresh token works",
            token_request(discovery, refresh).status_code == 200,
        )

        check("user", "disable-user finds the account", idp_init.set_user_enabled(admin, CONFIG, email, False) is True)
        described = idp_init.describe_user(admin, CONFIG, email) or {}
        check(
            "user",
            "get-user then says disabled, with the address still verified and the group kept",
            {key: described.get(key) for key in ("id", "enabled", "emailVerified", "groups")}
            == {"id": account_id, "enabled": False, "emailVerified": True, "groups": [group]},
            json.dumps({**described, "id": "<id>"}),
        )
        refused = token_request(discovery, refresh)
        check(
            "user",
            "disabled: the refresh token it held is refused",
            refused.status_code == 400 and "access_token" not in refused.text,
            f"HTTP {refused.status_code} {refused.json().get('error')}",
        )
        silent = session.get(
            discovery["authorization_endpoint"],
            params=authorize_params(CLIENT_REDIRECT, pkce()[1]),
            allow_redirects=False,
        )
        check(
            "user",
            "disabled: the browser that was signed in gets no code without signing in again (its session was ended)",
            not silent.headers.get("Location", "").startswith(CLIENT_REDIRECT),
            f"HTTP {silent.status_code}",
        )
        fresh = browser()
        page = fresh.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
        posted = fresh.post(
            login_form_action(page.text) or "", data={"username": email, "password": password}, allow_redirects=False
        )
        check(
            "user",
            "disabled: the right password yields no authorization code",
            "code=" not in posted.headers.get("Location", ""),
            f"HTTP {posted.status_code}",
        )
        authorizer = build_token_authorizer(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
        )
        try:
            still = authorizer.validate(f"Bearer {tokens['id_token']}").email == email
        except ValueError:
            still = False
        info(
            "user",
            "an ID token issued before the account was disabled",
            "still verifies until it expires (verification is offline)" if still else "no longer verifies",
        )

        # Nothing add-user does for a disabled account enables it: a new password, its group again, and the
        # repair of an address that lost its verified mark (the one update of the account add-user sends).
        _s, _h, raw = admin.request("GET", f"/{idp_init.REALM}/users/{account_id}")
        admin.request(
            "PUT",
            f"/{idp_init.REALM}/users/{account_id}",
            {**raw, "emailVerified": False, "requiredActions": [idp_init.VERIFY_EMAIL_ACTION]},
        )
        password = "Reset-" + secrets.token_hex(8)
        idp_init.ensure_user(
            admin,
            CONFIG,
            username=name,
            email=email,
            password=password,
            groups=(group,),
            temporary=False,
            reset_password=True,
        )
        described = idp_init.describe_user(admin, CONFIG, email) or {}
        check(
            "user",
            "disabled: add-user with a new password repairs the address's mark and leaves the account disabled",
            {key: described.get(key) for key in ("id", "enabled", "emailVerified", "approved", "groups")}
            == {"id": account_id, "enabled": False, "emailVerified": True, "approved": True, "groups": [group]},
            json.dumps({**described, "id": "<id>"}),
        )
        fresh = browser()
        page = fresh.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, pkce()[1]))
        posted = fresh.post(
            login_form_action(page.text) or "", data={"username": email, "password": password}, allow_redirects=False
        )
        check(
            "user",
            "disabled: the password it was reset to yields no authorization code",
            "code=" not in posted.headers.get("Location", ""),
            f"HTTP {posted.status_code}",
        )

        check("user", "enable-user finds the account", idp_init.set_user_enabled(admin, CONFIG, email, True) is True)
        again, _session, _action = login(discovery, email=email, password=password)
        _header, claims = unverified(again["id_token"])
        check(
            "user",
            "enabled again: the password it was reset to signs in, with the same group",
            claims.get("email") == email and claims.get(idp_init.GROUP_CLAIM) == [group],
            json.dumps(claims.get(idp_init.GROUP_CLAIM)),
        )
        check(
            "user",
            "the refresh token of the ended session stays dead after the account is enabled again",
            token_request(discovery, refresh).status_code == 400,
        )
    finally:
        idp_init.delete_user(admin, CONFIG, email)
        _s, _h, groups = admin.request("GET", f"/{idp_init.REALM}/groups", query={"search": group, "exact": "true"})
        for found in groups or []:
            admin.request("DELETE", f"/{idp_init.REALM}/groups/{found['id']}", allow=(404,))


class GateSecrets:
    """Where the administration function keeps the temporary passwords during the gate: in this process."""

    class exceptions:  # noqa: N801 - the names boto3's client gives them
        class ResourceExistsException(Exception):
            pass

        class ResourceNotFoundException(Exception):
            pass

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def create_secret(self, Name: str, SecretString: str, **_: Any) -> None:  # noqa: N803
        if Name in self.values:
            raise self.exceptions.ResourceExistsException(Name)
        self.values[Name] = SecretString

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.values[SecretId] = SecretString

    def delete_secret(self, SecretId: str, **_: Any) -> None:  # noqa: N803
        if SecretId not in self.values:
            raise self.exceptions.ResourceNotFoundException(SecretId)
        del self.values[SecretId]


def first_sign_in(discovery: dict[str, Any], name: str, temporary: str, chosen: str) -> tuple[bool, dict[str, Any]]:
    """Sign in with a temporary password and choose another. Returns (a new password was demanded, ID token claims)."""
    session = browser()
    verifier, challenge = pkce()
    page = session.get(discovery["authorization_endpoint"], params=authorize_params(CLIENT_REDIRECT, challenge))
    posted = session.post(
        login_form_action(page.text) or "", data={"username": name, "password": temporary}, allow_redirects=True
    )
    update_form = re.search(r'<form[^>]*id="kc-passwd-update-form"[^>]*action="([^"]+)"', posted.text) or re.search(
        r'<form[^>]*action="([^"]+)"[^>]*id="kc-passwd-update-form"', posted.text
    )
    demanded = update_form is not None and "code=" not in posted.url
    if update_form is None:
        return demanded, {}
    change = session.post(
        urljoin(posted.url, html.unescape(update_form.group(1))),
        data={"password-new": chosen, "password-confirm": chosen},
        allow_redirects=False,
    )
    code = parse_qs(urlsplit(change.headers.get("Location", "")).query).get("code", [""])[0]
    exchanged = session.post(
        discovery["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLIENT_REDIRECT,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    tokens = exchanged.json() if exchanged.status_code == 200 else {}
    return demanded, {**(unverified(tokens["id_token"])[1] if "id_token" in tokens else {}), "_token": tokens}


def check_login_name_accounts(discovery: dict[str, Any]) -> None:
    """An ordinary account is opened under a login name; its address is optional (the operator actions themselves).

    The administration function's own code (handler.handler, handler.directory_handler) against the real
    provider; only its Secrets Manager is this process, and its configuration is the gate's.
    """
    store = GateSecrets()
    prefix = "gate-idp/users/"
    name = f"clerk-{secrets.token_hex(3)}"
    other = f"clerk-{secrets.token_hex(3)}"
    made_up = f"{name}@platform.invalid"
    address = f"{name}.{secrets.token_hex(2)}@example.com"
    chosen = "Chosen-" + secrets.token_hex(8)
    admin = idp_init.KeycloakAdmin(CONFIG)

    def act(function: Any, event: dict[str, Any]) -> dict[str, Any]:
        with (
            mock.patch.object(handler, "_config", lambda: CONFIG),
            mock.patch.object(handler, "_secrets_client", store),
            mock.patch.dict(os.environ, {"IDP_USER_SECRET_PREFIX": prefix}),
        ):
            return dict(function(event, None))

    def refused(event: dict[str, Any]) -> str:
        try:
            act(handler.handler, event)
        except ValueError as error:
            return str(error)
        return ""

    try:
        opened = act(handler.handler, {"action": "add-user", "username": name})
        account = idp_init.find_user_by_username(admin, CONFIG, name) or {}
        check(
            "login-name",
            "add-user with a login name and no address opens the account under that name, with the made-up "
            "address of an account without a mailbox, marked verified (as for the first administrator)",
            opened
            == {
                "username": name,
                "email": made_up,
                "created": True,
                "enabled": True,
                "groups": [],
                "passwordSecretName": f"{prefix}{name}",
            }
            and account.get("username") == name
            and account.get("email") == made_up
            and account.get("emailVerified") is True,
            f"username={account.get('username')} email={account.get('email')} verified={account.get('emailVerified')}",
        )
        account_id = str(account.get("id") or "")
        described = act(handler.handler, {"action": "get-user", "username": name})
        check(
            "login-name",
            "get-user by login name: both names, the number, enabled, no group",
            described
            == {
                "username": name,
                "exists": True,
                "id": account_id,
                "email": made_up,
                "enabled": True,
                "emailVerified": True,
                "approved": True,
                "groups": [],
                "groupPaths": [],
            }
            and bool(account_id),
            json.dumps({**described, "id": "<id>" if account_id else None}),
        )
        check(
            "login-name",
            "the read-only function gives the same answer, by login name and by the address",
            act(handler.directory_handler, {"action": "get-user", "username": name}) == described
            and act(handler.directory_handler, {"action": "get-user", "email": made_up})
            == {**described, "email": made_up}
            and "username" in act(handler.directory_handler, {"action": "get-user", "email": made_up}),
        )

        demanded, claims = first_sign_in(discovery, name, store.values.get(f"{prefix}{name}", ""), chosen)
        tokens = claims.pop("_token", {})
        check(
            "login-name",
            "the login name and the temporary password are accepted and yield no code: a new password must be "
            "chosen first (not stopped at e-mail verification or a profile form)",
            demanded,
        )
        check(
            "login-name",
            "after choosing a password the account is signed in: the login name, the made-up address (verified), "
            "the account's number as sub, and no group are in the ID token",
            claims.get("preferred_username") == name
            and claims.get("email") == made_up
            and claims.get("email_verified") is True
            and claims.get("sub") == account_id
            and not claims.get(idp_init.GROUP_CLAIM),
            f"preferred_username={claims.get('preferred_username')} email={claims.get('email')} "
            f"groups={claims.get(idp_init.GROUP_CLAIM)}",
        )
        if "id_token" in tokens:
            verified = build_token_authorizer(
                issuer=ISSUER,
                client_id=CLIENT_ID,
                group_claim_name=idp_init.GROUP_CLAIM,
                require_id_token=True,
                ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
            ).validate(f"Bearer {tokens['id_token']}")
            check(
                "login-name",
                "COA's verifier accepts that token; the principal is the made-up address and there is no group",
                verified.principal_id == made_up and not verified.groups,
                f"principal={verified.principal_id} groups={verified.groups}",
            )
        else:
            check("login-name", "COA's verifier accepts that token", False, "no ID token was issued")

        check(
            "login-name",
            "a login name that is an address, and a made-up address given by hand, are refused before the "
            "provider is asked",
            "must not be an e-mail address" in refused({"action": "add-user", "username": address})
            and "is not a mailbox" in refused({"action": "add-user", "username": other, "email": made_up})
            and idp_init.find_user_by_username(admin, CONFIG, other) is None,
        )

        temporary = store.values.get(f"{prefix}{name}")
        later = act(handler.handler, {"action": "add-user", "username": name, "email": address})
        account = idp_init.find_user_by_username(admin, CONFIG, name) or {}
        check(
            "login-name",
            "an address given later replaces the made-up one on the same account; the password is left alone",
            later
            == {
                "username": name,
                "email": address,
                "created": False,
                "enabled": True,
                "groups": [],
                "passwordSecretName": None,
            }
            and account.get("id") == account_id
            and account.get("email") == address
            and account.get("emailVerified") is True
            and store.values.get(f"{prefix}{name}") == temporary,
            f"email={account.get('email')} same account={account.get('id') == account_id}",
        )
        taken = refused({"action": "add-user", "username": other, "email": address})
        check(
            "login-name",
            "an address that is another account's is refused: no second account, and no secret, is made for it",
            bool(taken)
            and idp_init.find_user_by_username(admin, CONFIG, other) is None
            and f"{prefix}{other}" not in store.values,
            taken[:100],
        )
        kept = act(handler.handler, {"action": "add-user", "username": name})
        check(
            "login-name",
            "asking again without the address keeps the address the account has",
            kept.get("email") == address and kept.get("created") is False,
            f"email={kept.get('email')}",
        )
        by_name, _session, _action = login(discovery, email=name, password=chosen)
        by_address, _session, _action = login(discovery, email=address, password=chosen)
        check(
            "login-name",
            "the chosen password then signs in by login name and by the new address, as the same account "
            "with the new address in the token",
            [unverified(t["id_token"])[1].get(k) for t in (by_name, by_address) for k in ("sub", "email")]
            == [account_id, address, account_id, address],
        )

        disabled = act(handler.handler, {"action": "disable-user", "username": name})
        reset = act(handler.handler, {"action": "add-user", "username": name, "resetPassword": True})
        check(
            "login-name",
            "add-user with resetPassword for a disabled account stores a new temporary password and answers "
            "that the account is still disabled; get-user agrees",
            {key: reset.get(key) for key in ("created", "enabled", "passwordSecretName")}
            == {"created": False, "enabled": False, "passwordSecretName": f"{prefix}{name}"}
            and store.values.get(f"{prefix}{name}") not in (None, temporary)
            and act(handler.handler, {"action": "get-user", "username": name}).get("enabled") is False,
            json.dumps({key: reset.get(key) for key in ("created", "enabled")}),
        )
        check(
            "login-name",
            "disable-user by login name and enable-user by address find the account and name it by both",
            disabled == {"username": name, "email": address, "found": True, "enabled": False}
            and act(handler.handler, {"action": "get-user", "email": address}).get("enabled") is False
            and act(handler.handler, {"action": "enable-user", "email": address})
            == {"username": name, "email": address, "found": True, "enabled": True},
        )
        check(
            "login-name",
            "naming an account by both names, or by neither, is refused",
            "one of the two" in refused({"action": "get-user", "username": name, "email": address})
            and "one of the two" in refused({"action": "disable-user"}),
        )
        removed = act(handler.handler, {"action": "delete-user", "email": address})
        check(
            "login-name",
            "delete-user by address removes the account and the secret stored under its login name",
            removed == {"username": name, "email": address, "deleted": True}
            and idp_init.find_user_by_username(admin, CONFIG, name) is None
            and store.values == {}
            and act(handler.handler, {"action": "get-user", "username": name}) == {"username": name, "exists": False},
            json.dumps(sorted(store.values)),
        )
    finally:
        for login_name in (name, other):
            idp_init.delete_user(admin, CONFIG, username=login_name)


def phase_before_restart() -> None:
    discovery = check_discovery()
    jwks = check_jwks(discovery)
    check_first_administrator(discovery)
    tokens, _session = check_code_flow(discovery, jwks)
    check_entry_surface(discovery)
    check_path_normalization()
    check_jwks_only_listener(discovery, jwks)
    check_all_clients_refuse_direct_grants(discovery)
    check_offline_access(discovery)
    check_email_is_not_self_editable(discovery)
    check_negative_flows(discovery)
    check_redirect_uris(discovery)
    check_logout_and_revocation(discovery)
    check_cors(discovery)
    check_users_and_config(discovery)
    check_proxy_headers(discovery)
    check_verifier_library(discovery, tokens["id_token"], tokens["access_token"])
    # The realm as shared by a second application. Last: these create and remove their own
    # users and client, and the checks above describe the realm without them.
    check_registration_is_closed(discovery)
    check_unverified_email_cannot_sign_in(discovery)
    check_login_client(discovery, tokens["id_token"])
    check_console_token(discovery)
    check_user_actions(discovery)
    check_login_name_accounts(discovery)
    check_applications(discovery)
    check_console_administrators(discovery)
    check_login_theme(discovery)
    check_account_theme()
    check_asserted_state(discovery)
    check_service_identity_survives_a_run(discovery)
    # Tokens of a throwaway realm with a throwaway password, kept only for phase 2.
    state = STATE_DIR / "phase1.json"
    state.touch(mode=0o600)
    state.write_text(
        json.dumps(
            {
                "kids": sorted(k["kid"] for k in jwks["keys"]),
                "id_token": tokens["id_token"],
                "refresh_token": tokens["refresh_token"],
            }
        )
    )


def phase_after_restart() -> None:
    before = json.loads((STATE_DIR / "phase1.json").read_text())
    discovery = requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10, verify=CA_FILE).json()
    check("R4", "issuer is unchanged after the container was replaced", discovery["issuer"] == ISSUER)
    jwks = requests.get(discovery["jwks_uri"], timeout=10, verify=CA_FILE).json()
    check(
        "R15",
        "signing keys survive: the JWKS kids are the same after the container was replaced",
        sorted(k["kid"] for k in jwks["keys"]) == before["kids"],
        json.dumps(before["kids"]),
    )
    status, body = raw_get(ENV["IDP_GATE_JWKS_ORIGIN"], urlsplit(JWKS_ONLY_URL).path)
    check(
        "R15",
        "the JWKS-only listener serves the same keys after the replacement",
        status == 200 and sorted(k["kid"] for k in json.loads(body)["keys"]) == before["kids"],
        f"HTTP {status}",
    )
    authorizer = build_token_authorizer(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        ca_bundle=resolve_oidc_ca_bundle({"COA_OIDC_CA_BUNDLE_FILE": CA_FILE}),
    )
    check(
        "R15",
        "an ID token issued before the replacement still verifies",
        authorizer.validate(f"Bearer {before['id_token']}").email == ADMIN_EMAIL,
    )
    refreshed = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "refresh_token", "refresh_token": before["refresh_token"], "client_id": CLIENT_ID},
        timeout=10,
        verify=CA_FILE,
    )
    check(
        "R15",
        "a refresh token issued before the replacement still works (sessions are in the database)",
        refreshed.status_code == 200,
        f"HTTP {refreshed.status_code}",
    )
    tokens, _s, _a = login(discovery, email=ADMIN_EMAIL, password=ADMIN_PASSWORD)
    check("R15", "users survive: the admin signs in after the replacement", "id_token" in tokens)
    admin = idp_init.KeycloakAdmin(CONFIG)
    check(
        "R15",
        "the bootstrap service account still works after the replacement",
        bool(idp_init.find_user(admin, CONFIG, ADMIN_EMAIL)),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("before-restart", "after-restart"), required=True)
    args = parser.parse_args()
    try:
        if args.phase == "before-restart":
            phase_before_restart()
        else:
            phase_after_restart()
    except Exception as exc:  # noqa: BLE001 - report what was verified before the failure
        record("FAIL", "run", f"verification aborted: {type(exc).__name__}: {exc}")
    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("PASS", "FAIL", "INFO")}
    (STATE_DIR / f"results-{args.phase}.json").write_text(json.dumps(results, indent=1))
    print(f"-- {args.phase}: {counts['PASS']} passed, {counts['FAIL']} failed, {counts['INFO']} informational")  # noqa: T201
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
