# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""What the deploy tooling knows of the identity provider that is deployed with the product (Keycloak).

Only this module of ``scripts/`` names its realm, its paths and its ports. A deployment that signs in at an
OpenID Connect provider somebody else runs (``SCL_IDENTITY_PROVIDER=external``, ``cn_external_idp.py``) uses
nothing of it: its issuer, addresses and names are that provider's and are given, not derived.
"""

from __future__ import annotations

from typing import Any

# What a user's token names (infra: constructs/cn/idp/oidc-settings.ts, a test keeps them equal).
# ``clientId`` is not a client: it is the audience of the token the Launchpad console's back end puts
# on the requests of COA's pages it forwards - what the API's authorizer and the serve runtime accept.
# ``mcpClientId`` is the MCP command-line proxy's own client - what the MCP endpoint accepts. A
# browser's client (``coa-web``) is accepted nowhere.
CLIENT_ID = "coa-console"
MCP_CLIENT_ID = "coa-mcp-cli"
GROUP_CLAIM = "groups"
# The group the first administrator is in, and the role it is mapped to.
ADMIN_GROUP = "Admin"
JWKS_PORT = ":8081/"
# The one realm of the identity provider (idp/init/idp_init.py REALM): fixed, not a setting.
REALM = "platform"


def oidc_settings(outputs: dict[str, str]) -> dict[str, Any]:
    """``oidcSettings`` from the identity stack's outputs, refused unless they have the bundled provider's shape."""
    issuer = (outputs.get("IssuerUrl") or "").strip()
    jwks_uri = (outputs.get("InternalJwksUri") or "").strip()
    if not issuer:
        raise ValueError("the identity stack has no IssuerUrl output")
    if not jwks_uri:
        raise ValueError("the identity stack has no InternalJwksUri output")
    # The realm is part of both addresses, and there is one: both must be that realm's.
    realm = REALM
    if not issuer.startswith("https://") or not issuer.endswith(f"/idp/realms/{realm}"):
        raise ValueError(
            f"IssuerUrl must be the public issuer, https://<address>:<port>/idp/realms/{realm}, got {issuer}"
        )
    entry_origin = (outputs.get("EntryOrigin") or "").strip()
    if entry_origin and issuer != f"{entry_origin}/idp/realms/{realm}":
        raise ValueError(f"IssuerUrl must be {entry_origin}/idp/realms/{realm} (EntryOrigin), got {issuer}")
    if not jwks_uri.startswith("http://") or JWKS_PORT not in jwks_uri:
        raise ValueError(f"InternalJwksUri must be the JWKS-only listener inside the VPC (port 8081), got {jwks_uri}")
    if f"/idp/realms/{realm}/" not in jwks_uri:
        raise ValueError(f"InternalJwksUri must be the key address of the realm {realm}, got {jwks_uri}")
    return {
        "issuerUrl": issuer,
        "clientId": CLIENT_ID,
        "mcpClientId": MCP_CLIENT_ID,
        "groupClaim": GROUP_CLAIM,
        "jwksUri": jwks_uri,
    }


def stored_problems(oidc: dict[str, Any], outputs: dict[str, str] | None, *, entry_address: str) -> list[str]:
    """Why stored ``oidcSettings`` do not fit the bundled provider as deployed; empty when they do.

    ``outputs`` are the deployed identity stack's outputs, ``None`` when there is no such stack.
    ``entry_address`` is the entry's address this deploy is given, empty when it is given none; it is
    what the issuer can be compared with while there is no stack.
    """
    issuer = str(oidc.get("issuerUrl") or "")
    if outputs is None:
        if not entry_address:
            return [
                f"the stored issuer is {issuer}, but there is no identity stack and this deploy names no entry "
                "address (SCL_ENTRY_EIP_ALLOCATION_ID / SCL_ENTRY_IP_ADDRESS) to compare it with"
            ]
        if f"//{entry_address}:" not in issuer:
            return [f"the stored issuer is {issuer}, but this deploy puts the entry on {entry_address}"]
        return []

    problems: list[str] = []
    # A stored parameter can name a browser's client, which does not exist: every verifier would
    # be deployed to accept an audience nobody is issued.
    for key, wanted in (("clientId", CLIENT_ID), ("mcpClientId", MCP_CLIENT_ID)):
        if oidc.get(key) != wanted:
            problems.append(f"the stored {key} is {oidc.get(key)!r}, it must be {wanted!r}")
    deployed_issuer = (outputs.get("IssuerUrl") or "").strip()
    if deployed_issuer != issuer:
        problems.append(
            f"the stored issuer is {issuer}, the identity stack's is {deployed_issuer or '(no IssuerUrl output)'}"
        )
    deployed_jwks = (outputs.get("InternalJwksUri") or "").strip()
    if deployed_jwks != str(oidc.get("jwksUri") or ""):
        problems.append(
            f"the stored jwksUri is {oidc.get('jwksUri')}, the identity stack's is "
            f"{deployed_jwks or '(no InternalJwksUri output)'}"
        )
    return problems
