"""The entry and the shared verifier against a real OpenID Connect provider that is not Keycloak.

Not part of the ordinary run: it needs a provider on this machine. ``idp/scripts/run_other_provider.sh`` starts
one (Dex, in a container on a loopback port), runs this file against it and removes it again. Without
``OTHER_IDP_ISSUER`` every test here is skipped.

What it shows is that the rule for tokens is OpenID Connect's and the names are configuration: the issuer, the
key address and the address that answers for a token are read from the provider's own discovery document; the
two audiences and the client are the names that provider was given. What this provider cannot do is listed
at the end as facts, with what the product does instead.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
import requests
from coa_common.auth import TokenRejectedError, build_token_authorizer

from .conftest import World, WorldFactory
from .fakes import SigningKey, make_mcp_token, make_token

ISSUER = os.environ.get("OTHER_IDP_ISSUER", "")
pytestmark = pytest.mark.skipif(not ISSUER, reason="needs a provider: run idp/scripts/run_other_provider.sh")

# The names the provider's administrator gave (idp/scripts/other_provider.yaml): none is the bundled provider's.
MCP_CLIENT = "mcp-cli-7"
MCP_REDIRECT = "http://localhost:9876/oauth/callback"
CONSOLE_CLIENT = "console-backend"
CONSOLE_REDIRECT = "https://console.example.test/api/auth/oidc/callback"
CONSOLE_AUDIENCE = "urn-coa-console"
CONSOLE_SECRET = os.environ.get("OTHER_IDP_CONSOLE_SECRET", "")
# The one group the provider's test connector puts its user in.
GROUP = "authors"
SITE = {"index.html": b"x"}


def claims_of(token: str) -> dict[str, Any]:
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def sign_in(
    discovery: dict[str, Any], client_id: str, redirect_uri: str, scope: str, secret: str = ""
) -> dict[str, Any]:
    """Authorization code with PKCE, as a browser would: follow the provider to the redirect URI, exchange the code."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    browser = requests.Session()
    response = browser.get(
        discovery["authorization_endpoint"],
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": "state-1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        allow_redirects=False,
        timeout=10,
    )
    for _ in range(8):
        assert response.status_code in (302, 303), (response.status_code, response.text[:300])
        location = urljoin(response.url, response.headers["Location"])
        if location.startswith(redirect_uri):
            break
        response = browser.get(location, allow_redirects=False, timeout=10)
    else:
        raise AssertionError("the provider never came back to the redirect URI")
    form = {
        "grant_type": "authorization_code",
        "code": parse_qs(urlsplit(location).query)["code"][0],
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "client_id": client_id,
        **({"client_secret": secret} if secret else {}),
    }
    answer = requests.post(discovery["token_endpoint"], data=form, timeout=10)
    assert answer.status_code == 200, answer.text[:300]
    return answer.json()


@pytest.fixture(scope="module")
def discovery() -> dict[str, Any]:
    return requests.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10).json()


@pytest.fixture(scope="module")
def mcp_token(discovery: dict[str, Any]) -> str:
    """What a person's own MCP client presents: the ID token of the MCP proxy's public client."""
    return sign_in(discovery, MCP_CLIENT, MCP_REDIRECT, "openid email profile groups")["id_token"]


@pytest.fixture(scope="module")
def console_token(discovery: dict[str, Any]) -> str:
    """What the console's back end would forward: an access token of its client for the console audience."""
    scope = f"openid email groups audience:server:client_id:{CONSOLE_AUDIENCE}"
    return sign_in(discovery, CONSOLE_CLIENT, CONSOLE_REDIRECT, scope, CONSOLE_SECRET)["access_token"]


def settings(discovery: dict[str, Any], **changes: str) -> dict[str, str]:
    """The entry's variables for this provider: every address from its discovery document, every name its own."""
    return {
        "ENTRY_IDP_ORIGIN": "",
        "ENTRY_OIDC_ISSUER": discovery["issuer"],
        "ENTRY_OIDC_JWKS_URI": discovery["jwks_uri"],
        "ENTRY_OIDC_USERINFO_URL": discovery["userinfo_endpoint"],
        "ENTRY_OIDC_MCP_AUDIENCES": MCP_CLIENT,
        "ENTRY_OIDC_CONSOLE_AUDIENCE": CONSOLE_AUDIENCE,
        "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": CONSOLE_CLIENT,
        **changes,
    }


async def post(world: World, path: str, token: str) -> int:
    response = await world.client.post(path, json={}, headers={"Authorization": f"Bearer {token}"})
    return response.status


# ── what the provider publishes ──────────────────────────────────────────────────────────────────────


def test_the_discovery_document_names_every_address_a_verifier_needs(discovery: dict[str, Any]) -> None:
    assert discovery["issuer"] == ISSUER
    for name in ("jwks_uri", "userinfo_endpoint", "token_endpoint", "authorization_endpoint"):
        assert discovery[name].startswith("http"), name
    # Nothing of the bundled provider's shape: the addresses could not have been built from the issuer by its rule.
    assert "/realms/" not in json.dumps(discovery) and "openid-connect" not in json.dumps(discovery)
    assert "RS256" in discovery["id_token_signing_alg_values_supported"]


def test_its_tokens_carry_what_the_rules_read(mcp_token: str, console_token: str) -> None:
    mcp, console = claims_of(mcp_token), claims_of(console_token)
    assert (mcp["iss"], mcp["aud"]) == (ISSUER, MCP_CLIENT)
    assert mcp["groups"] == [GROUP] and mcp["email"] and mcp["sub"]
    # The console's token: the audience asked for, issued to the console's client, fifteen minutes.
    assert CONSOLE_AUDIENCE in console["aud"] and console["azp"] == CONSOLE_CLIENT
    assert console["exp"] - console["iat"] == 900
    assert console["sub"] == mcp["sub"] and console["email"] == mcp["email"]


# ── the entry ────────────────────────────────────────────────────────────────────────────────────────


async def test_the_mcp_endpoint_takes_the_other_providers_id_token(
    make_world: WorldFactory, discovery: dict[str, Any], mcp_token: str, console_token: str, signing_key: SigningKey
) -> None:
    world = await make_world(env=settings(discovery), site=SITE)
    assert await post(world, "/agentcore/mcp/", mcp_token) == 200
    assert len(world.agentcore.requests) == 1
    # The console's token is not an MCP client's; a token with the right claims and somebody else's key is nobody's.
    assert await post(world, "/agentcore/mcp/", console_token) == 401
    forged = make_mcp_token(signing_key, iss=ISSUER, aud=MCP_CLIENT, azp=MCP_CLIENT)
    assert await post(world, "/agentcore/mcp/", forged) == 401
    assert len(world.agentcore.requests) == 1
    # With another client's name in the configuration the same token is refused: the name is the setting.
    other = await make_world(env=settings(discovery, ENTRY_OIDC_MCP_AUDIENCES="another-cli"), site=SITE)
    assert await post(other, "/agentcore/mcp/", mcp_token) == 401


async def test_the_question_service_takes_its_console_token_and_asks_it_whether_the_token_is_good(
    make_world: WorldFactory, discovery: dict[str, Any], mcp_token: str, console_token: str, signing_key: SigningKey
) -> None:
    world = await make_world(env=settings(discovery), site=SITE)
    assert await post(world, "/agentcore/serve/", console_token) == 200
    assert await post(world, "/agentcore/serve/", mcp_token) == 401
    forged = make_token(signing_key, iss=ISSUER, aud=[CONSOLE_AUDIENCE], azp=CONSOLE_CLIENT)
    assert await post(world, "/agentcore/serve/", forged) == 401
    # The names are the configuration's: another audience, or another client, and the same token is refused.
    for change in (
        {"ENTRY_OIDC_CONSOLE_AUDIENCE": "coa-console"},
        {"ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": "launchpad-web"},
    ):
        renamed = await make_world(env=settings(discovery, **change), site=SITE)
        assert await post(renamed, "/agentcore/serve/", console_token) == 401, change
    # The provider is asked, at the address given: an address of it that answers nothing useful is "no answer".
    astray = await make_world(
        env=settings(discovery, ENTRY_OIDC_USERINFO_URL=discovery["userinfo_endpoint"] + "-not-there"), site=SITE
    )
    assert await post(astray, "/agentcore/serve/", console_token) == 503
    assert astray.agentcore.requests == []


async def test_with_the_online_check_off_the_entry_does_not_ask_this_provider(
    make_world: WorldFactory, discovery: dict[str, Any], console_token: str
) -> None:
    world = await make_world(
        env=settings(discovery, ENTRY_OIDC_USERINFO_URL="", ENTRY_OIDC_ONLINE_CHECK="off"), site=SITE
    )
    assert await post(world, "/agentcore/serve/", console_token) == 200


async def test_nothing_of_this_provider_is_reached_through_the_entry(
    make_world: WorldFactory, discovery: dict[str, Any]
) -> None:
    world = await make_world(env=settings(discovery), site=SITE)
    for path in ("/idp/realms/platform/.well-known/openid-configuration", "/idp/resources/x.css"):
        assert (await world.client.get(path)).status == 404, path
    # Its own paths are nothing to the entry either: like any unknown path they are not found, never its keys.
    assert (await world.client.get(urlsplit(discovery["jwks_uri"]).path)).status == 404


# ── the shared verifier (the API's authorizer, the serve and MCP runtimes) ────────────────────────────


def verifier(
    discovery: dict[str, Any], *, audience: str = MCP_CLIENT, group_claim: str = "groups", issuer: str = ""
) -> Any:
    return build_token_authorizer(
        issuer=issuer or discovery["issuer"],
        client_id=[audience],
        jwks_uri=discovery["jwks_uri"],
        group_claim_name=group_claim,
    )


def test_the_shared_verifier_accepts_its_token_by_configuration_alone(
    discovery: dict[str, Any], mcp_token: str
) -> None:
    result = verifier(discovery).validate(f"Bearer {mcp_token}")
    assert result.groups == [GROUP]
    assert result.email == claims_of(mcp_token)["email"]
    with pytest.raises(TokenRejectedError):
        verifier(discovery, audience="coa-mcp-cli").validate(f"Bearer {mcp_token}")
    with pytest.raises(TokenRejectedError):
        verifier(discovery, issuer="https://203.0.113.10:8443/idp/realms/platform").validate(f"Bearer {mcp_token}")


def test_the_group_claim_and_the_administrators_group_are_configuration(
    discovery: dict[str, Any], mcp_token: str
) -> None:
    # The claim's name is a setting: under another name this token carries no group at all.
    assert verifier(discovery, group_claim="roles").validate(f"Bearer {mcp_token}").groups == []
    # The deployment config maps the provider's own group to the administrators' role (the row the
    # authorizer looks a user's groups up in is seeded from it), and nothing of the bundled provider's.
    script = Path(__file__).resolve().parents[2] / "scripts" / "cn_deploy_config.py"
    spec = importlib.util.spec_from_file_location("cn_deploy_config_live", script)
    assert spec is not None and spec.loader is not None
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)
    provider = {
        "issuerUrl": "https://login.example.com/dex",
        "consoleAudience": CONSOLE_AUDIENCE,
        "mcpClientId": MCP_CLIENT,
        "consoleClientId": CONSOLE_CLIENT,
        "groupClaim": "groups",
        "adminGroup": GROUP,
    }
    # The same document at a public address, as a deployment would read it (this one is on loopback).
    public = {
        key: value.replace(ISSUER, provider["issuerUrl"]) if isinstance(value, str) else value
        for key, value in discovery.items()
    }
    built = config.build_external_config(provider, public, existing={}, models={})
    assert built["claimsMappings"] == [{"groupValue": GROUP, "mappedRoles": ["platform-admin"]}]
    assert built["oidcSettings"]["groupClaim"] == "groups"
    assert built["oidcSettings"]["userinfoUrl"] == "https://login.example.com/dex/userinfo"
    assert built["oidcSettings"]["jwksUri"] == "https://login.example.com/dex/keys"
    assert GROUP in verifier(discovery).validate(f"Bearer {mcp_token}").groups


# ── what this provider cannot do, and what the product does instead ──────────────────────────────────


def test_what_this_provider_lacks_is_what_the_design_degrades(discovery: dict[str, Any], console_token: str) -> None:
    facts: dict[str, Any] = {}
    # No client-credentials grant: no service identity, so no dedicated MCP service (the synthesis refuses
    # mcp_service_identities with an external provider).
    grant = requests.post(
        discovery["token_endpoint"],
        data={"grant_type": "client_credentials", "client_id": CONSOLE_CLIENT, "client_secret": CONSOLE_SECRET},
        timeout=10,
    )
    facts["client_credentials"] = (grant.status_code, grant.json().get("error"))
    assert "client_credentials" not in discovery.get("grant_types_supported", [])
    assert facts["client_credentials"] == (400, "unsupported_grant_type")
    # No sign-out at the provider and no notice of one: how the console then learns of a sign-out is the
    # console's side (docs/cn/interfaces/external-idp.md).
    facts["end_session_endpoint"] = discovery.get("end_session_endpoint")
    facts["backchannel_logout_supported"] = discovery.get("backchannel_logout_supported")
    assert facts["end_session_endpoint"] is None and not facts["backchannel_logout_supported"]
    # Its userinfo vouches for any token it signed until the token expires: it has no account to disable and
    # no session to end, so asking it adds nothing. A deployment says so (onlineCheck false); a disabled
    # person's token is then good for at most its fifteen minutes.
    asked = requests.get(
        discovery["userinfo_endpoint"], headers={"Authorization": f"Bearer {console_token}"}, timeout=10
    )
    facts["userinfo"] = asked.status_code
    assert asked.status_code == 200 and asked.json()["sub"] == claims_of(console_token)["sub"]
    # And a token it does not know is 403 here, not 401: for the entry that is "no answer" (503), never "good".
    unknown = requests.get(discovery["userinfo_endpoint"], headers={"Authorization": "Bearer x.y.z"}, timeout=10)
    facts["userinfo_unknown_token"] = unknown.status_code
    assert unknown.status_code not in (200,)
    assert "auth_time" not in claims_of(console_token)
    print("FACTS " + json.dumps(facts, sort_keys=True))
