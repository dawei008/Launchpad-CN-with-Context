# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""``oidcSettings`` of a deployment that signs in at an OpenID Connect provider somebody else runs.

``SCL_IDENTITY_PROVIDER=external``. Nothing here is derived from the entry's address or from a stack: the
provider's administrator gives the issuer and the names (the provider file, docs/cn/interfaces/external-idp.md),
and the two addresses - where the keys are, where the provider answers for a token - are read from the
provider's own discovery document, as OpenID Connect Discovery defines it.

The provider file, a JSON object:

    issuerUrl         the issuer, exactly as it stands in a token's ``iss``
    consoleAudience   the audience of the access token the console's back end forwards with COA's pages
    mcpClientId       the client id of the MCP command-line proxy (the audience of its ID token)
    groupClaim        the name of the claim that carries a user's groups
    adminGroup        the group whose members are COA administrators
    consoleClientId   optional: the client the console's token is issued to (``azp``). Without it the
                      entry accepts no console token: COA's pages in the console have no user.
    onlineCheck       optional, ``false``: the provider's ``userinfo`` says nothing about a disabled
                      account, so the entry does not ask. A disabled account's token is then good
                      until it expires (at most fifteen minutes).
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any
from urllib.parse import urlsplit

REQUIRED_KEYS = ("issuerUrl", "consoleAudience", "mcpClientId", "groupClaim", "adminGroup")
OPTIONAL_KEYS = ("consoleClientId", "onlineCheck")
DISCOVERY_PATH = "/.well-known/openid-configuration"
DISCOVERY_TIMEOUT_S = 10


def _public_https(url: str) -> bool:
    """``https`` on port 443 without credentials: the one way out the entry and the verifiers have."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and port in (None, 443) and not parts.username


def validate_provider(provider: Any) -> dict[str, Any]:
    """The provider file as written, refused unless every value is there and is what it says."""
    if not isinstance(provider, dict):
        raise ValueError("the provider file must hold a JSON object")
    unknown = sorted(set(provider) - set(REQUIRED_KEYS) - set(OPTIONAL_KEYS))
    if unknown:
        raise ValueError(
            f"the provider file may only hold {sorted(REQUIRED_KEYS + OPTIONAL_KEYS)}; it also has {unknown}"
        )
    missing = [key for key in REQUIRED_KEYS if not isinstance(provider.get(key), str) or not provider[key].strip()]
    if missing:
        raise ValueError(f"the provider file has no value for {missing}")
    issuer = provider["issuerUrl"]
    if issuer != issuer.strip() or issuer.endswith("/") or not _public_https(issuer):
        raise ValueError(
            "issuerUrl must be the provider's issuer exactly as it stands in a token's iss: https on port 443, "
            f"no trailing '/', got {issuer!r}"
        )
    for key in ("consoleAudience", "mcpClientId", "consoleClientId"):
        value = provider.get(key)
        if value is not None and (
            not isinstance(value, str) or not value or any(c.isspace() or c == "," for c in value)
        ):
            raise ValueError(f"{key} must be one name without a space or a comma, got {value!r}")
    if provider["consoleAudience"] == provider["mcpClientId"]:
        raise ValueError(
            "consoleAudience and mcpClientId are the same name: the MCP endpoint would accept the console's token "
            "and the API a person's own MCP client's"
        )
    if "onlineCheck" in provider and not isinstance(provider["onlineCheck"], bool):
        raise ValueError("onlineCheck must be true or false")
    return provider


def fetch_discovery(issuer: str) -> dict[str, Any]:
    """The provider's discovery document, from ``<issuer>/.well-known/openid-configuration``."""
    url = f"{issuer}{DISCOVERY_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=DISCOVERY_TIMEOUT_S) as response:  # noqa: S310 - https, checked above
            document = json.loads(response.read())
    except (OSError, ValueError) as error:
        raise RuntimeError(f"cannot read the provider's discovery document at {url}: {error}") from error
    if not isinstance(document, dict):
        raise RuntimeError(f"{url} does not hold a JSON object")
    return document


def oidc_settings(provider: dict[str, Any], discovery: dict[str, Any]) -> dict[str, Any]:
    """``oidcSettings`` from the provider file and the provider's own discovery document."""
    provider = validate_provider(provider)
    issuer = provider["issuerUrl"]
    if discovery.get("issuer") != issuer:
        raise ValueError(
            f"the discovery document names the issuer {discovery.get('issuer')!r}, the provider file {issuer!r}: "
            "tokens carry the first, and every verifier compares it to the letter"
        )
    jwks_uri = discovery.get("jwks_uri")
    if not isinstance(jwks_uri, str) or not _public_https(jwks_uri):
        raise ValueError(f"the discovery document's jwks_uri must be https on port 443, got {jwks_uri!r}")
    settings: dict[str, Any] = {
        "issuerUrl": issuer,
        "clientId": provider["consoleAudience"],
        "mcpClientId": provider["mcpClientId"],
        "groupClaim": provider["groupClaim"].strip(),
        "jwksUri": jwks_uri,
    }
    if provider.get("consoleClientId"):
        settings["consoleAuthorizedParty"] = provider["consoleClientId"]
    if provider.get("onlineCheck", True):
        userinfo = discovery.get("userinfo_endpoint")
        if not isinstance(userinfo, str) or not _public_https(userinfo):
            raise ValueError(
                f"the discovery document's userinfo_endpoint must be https on port 443, got {userinfo!r}. The entry "
                "asks there whether a console token is still good; for a provider that cannot be asked, say so "
                'with "onlineCheck": false in the provider file'
            )
        settings["userinfoUrl"] = userinfo
    return settings


def stored_problems(oidc: dict[str, Any], *, entry_address: str) -> list[str]:
    """Why stored ``oidcSettings`` are not an external provider's; empty when they are."""
    problems: list[str] = []
    issuer = str(oidc.get("issuerUrl") or "")
    if not _public_https(issuer) or issuer.endswith("/"):
        problems.append(f"the stored issuer is {issuer or '(none)'}, not an https address on port 443")
    elif entry_address and urlsplit(issuer).hostname == entry_address:
        problems.append(
            f"the stored issuer is {issuer}, on the entry's own address: those are the settings of the identity "
            "provider deployed with the product, and this deploy says the provider is external"
        )
    if not _public_https(str(oidc.get("jwksUri") or "")):
        problems.append(f"the stored jwksUri is {oidc.get('jwksUri')}, not an https address on port 443")
    for key in ("clientId", "mcpClientId", "groupClaim"):
        if not str(oidc.get(key) or "").strip():
            problems.append(f"the stored {key} is missing")
    return problems
