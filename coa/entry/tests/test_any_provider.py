"""The entry in front of an OpenID Connect provider that is not the one deployed with the product.

Nothing about the rule for tokens belongs to one provider: the issuer, the address of the keys, the address
that answers for a token and every name come from configuration. What does belong to the bundled provider (its
paths under ``/idp/``, the forwarding headers of a request made to it inside the VPC) is absent here.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from coa_entry import bundled_idp
from coa_entry.bundled_idp import in_vpc_headers
from coa_entry.config import load_config

from .conftest import World, WorldFactory
from .fakes import SigningKey, make_mcp_token, make_token

# Another provider's names: no "/idp", no Keycloak path, its own audience and client names.
ISSUER = "https://login.example.test/tenant-a"
AUDIENCE = "urn:coa:console"
PARTY = "console-backend"
MCP_CLIENT = "mcp-cli-7"
ELSEWHERE = {
    "ENTRY_IDP_ORIGIN": "",
    "ENTRY_OIDC_ISSUER": ISSUER,
    "ENTRY_OIDC_JWKS_URI": "{idp}/keys",
    "ENTRY_OIDC_USERINFO_URL": "{idp}/connect/userinfo",
    "ENTRY_OIDC_MCP_AUDIENCES": MCP_CLIENT,
    "ENTRY_OIDC_CONSOLE_AUDIENCE": AUDIENCE,
    "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": PARTY,
}
SITE = {"index.html": b"x"}


def token(key: SigningKey, **overrides: object) -> str:
    return make_token(key, **{"iss": ISSUER, "aud": AUDIENCE, "azp": PARTY, **overrides})


async def ask(world: World, bearer: str) -> int:
    response = await world.client.post("/agentcore/serve/", json={}, headers={"Authorization": f"Bearer {bearer}"})
    return response.status


async def test_another_providers_token_is_checked_by_configuration_alone(
    make_world: WorldFactory, signing_key: SigningKey
) -> None:
    world = await make_world(env=ELSEWHERE, site=SITE)
    assert await ask(world, token(signing_key)) == 200
    (asked,) = world.idp.userinfo_requests
    # Asked where the deployment says, as itself: the provider is told nothing about the entry's address.
    assert (asked.method, asked.raw_path) == ("GET", "/connect/userinfo")
    assert [asked.header(name) for name in ("x-forwarded-proto", "x-forwarded-host", "x-forwarded-port")] == [None] * 3
    # The bundled provider's names mean nothing here: its issuer, its audience, its client.
    for stranger in (
        make_token(signing_key),
        token(signing_key, aud="coa-console"),
        token(signing_key, azp="launchpad-web"),
    ):
        assert await ask(world, stranger) == 401
    assert len(world.idp.userinfo_requests) == 1
    # A person's own MCP client, by the name this provider gave it.
    mcp = make_mcp_token(signing_key, iss=ISSUER, aud=MCP_CLIENT, azp=MCP_CLIENT)
    response = await world.client.post("/agentcore/mcp/", json={}, headers={"Authorization": f"Bearer {mcp}"})
    assert response.status == 200


@pytest.mark.parametrize(("status", "expected"), [(401, 401), (500, 503)])
async def test_another_providers_no_is_a_no(
    make_world: WorldFactory, signing_key: SigningKey, status: int, expected: int
) -> None:
    world = await make_world(env=ELSEWHERE, site=SITE)
    world.idp.userinfo_status = status
    assert await ask(world, token(signing_key)) == expected
    assert world.agentcore.requests == []


async def test_a_deployment_without_a_bundled_provider_has_nothing_under_idp(make_world: WorldFactory) -> None:
    world = await make_world(env=ELSEWHERE, site=SITE)
    for path in ("/idp/realms/platform/.well-known/openid-configuration", "/idp/resources/x.css", "/idp/"):
        assert (await world.client.get(path)).status == 404, path
    assert world.idp.requests == []


async def test_with_the_online_check_off_the_provider_is_not_asked_and_the_entry_says_so(
    make_world: WorldFactory, signing_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="coa_entry.app"):
        world = await make_world(
            env={**ELSEWHERE, "ENTRY_OIDC_USERINFO_URL": "", "ENTRY_OIDC_ONLINE_CHECK": "off"}, site=SITE
        )
    world.idp.userinfo_status = 401  # what the provider would have said
    assert await ask(world, token(signing_key)) == 200
    assert world.idp.userinfo_requests == []
    # Everything a token says about itself is still checked.
    assert await ask(world, token(signing_key, azp="someone-else")) == 401
    (said,) = [record for record in caplog.records if record.getMessage() == "console_token_online_check_off"]
    assert "until it expires" in said.fields["consequence"]  # type: ignore[attr-defined]


async def test_the_check_is_on_unless_switched_off(
    make_world: WorldFactory, signing_key: SigningKey, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="coa_entry.app"):
        world = await make_world(env={**ELSEWHERE, "ENTRY_OIDC_ONLINE_CHECK": "on"}, site=SITE)
    world.idp.userinfo_status = 401
    assert await ask(world, token(signing_key)) == 401
    assert [r for r in caplog.records if r.getMessage() == "console_token_online_check_off"] == []
    base = {
        "ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443",
        "AWS_REGION": "cn-northwest-1",
        "ENTRY_ALLOW_PLAINTEXT": "true",
    }
    assert load_config(base).oidc_online_check is True
    assert load_config({**base, "ENTRY_OIDC_ONLINE_CHECK": " OFF "}).oidc_online_check is False


def test_forwarding_headers_go_to_the_bundled_providers_own_address_only() -> None:
    ours = "http://idp.coa-dev.local:8080"
    headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "203.0.113.10:8443", "X-Forwarded-Port": "8443"}

    def sent(url: str, origin: str | None) -> dict[str, str]:
        return in_vpc_headers(url, origin, public_host="203.0.113.10:8443", public_port=8443)

    assert sent(f"{ours}/idp/realms/platform/protocol/openid-connect/userinfo", ours) == headers
    assert sent(f"{ours}/idp/realms/platform/protocol/openid-connect/userinfo", ours + "/") == headers
    assert sent("https://login.example.test/userinfo", ours) == {}
    assert sent("https://login.example.test/userinfo", None) == {}
    assert sent("https://login.example.test/userinfo", "") == {}
    # A host that merely begins like ours is not ours.
    assert sent("http://idp.coa-dev.local:8080.example.test/userinfo", ours) == {}


def test_only_the_bundled_providers_module_names_its_paths() -> None:
    """The entry's code names a realm, a Keycloak path or a forwarding header for the provider in ONE module."""
    package = Path(bundled_idp.__file__).parent
    keycloak = re.compile(r"realm|openid-connect|keycloak|IDP_PATH_PREFIX", re.IGNORECASE)
    named = sorted(path.name for path in package.rglob("*.py") if keycloak.search(path.read_text()))
    assert named == ["bundled_idp.py"]


def test_the_other_verifiers_name_no_realm_and_no_path_of_one_provider() -> None:
    """The shared verifier and the MCP server take every address as a value; only the test provider has a shape."""
    coa = Path(__file__).resolve().parents[2]
    shape = re.compile(r"realm|openid-connect", re.IGNORECASE)
    verifiers = [coa / "libs" / "common" / "src" / "coa_common" / "auth", coa / "packages" / "mcp-server" / "src"]
    files = [path for directory in verifiers for path in directory.rglob("*.py")]
    assert len(files) > 20
    named = sorted(str(path.relative_to(coa)) for path in files if shape.search(path.read_text()))
    # The stand-in provider of the tests is built like the bundled one (and answers at a second address too).
    assert named == ["libs/common/src/coa_common/auth/testing.py"]
