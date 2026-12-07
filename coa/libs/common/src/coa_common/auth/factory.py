# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Token authorizer construction.

Single implementation shared by every caller that needs to verify a bearer JWT
against an OIDC issuer supplied via configuration.
"""

from __future__ import annotations

from collections.abc import Collection

from coa_common.auth.oidc_authorizer import OIDCTokenAuthorizer
from coa_common.auth.token_authorizer import TokenAuthorizer


def build_token_authorizer(
    *,
    issuer: str,
    client_id: str | Collection[str] | None = None,
    jwks_uri: str | None = None,
    group_claim_name: str = "groups",
    require_id_token: bool = False,
    ca_bundle: str | None = None,
) -> TokenAuthorizer:
    """Construct the ``TokenAuthorizer`` for *issuer*.

    Args:
        issuer: The expected ``iss`` claim value (an OIDC issuer URL).
        client_id: Optional audience/client ID, or a collection of accepted
            IDs (any one matches), for ``aud``/``client_id`` validation.
        jwks_uri: Explicit JWKS endpoint. Falls back to OIDC discovery
            (``/.well-known/openid-configuration``) if unset.
        group_claim_name: JWT claim holding group memberships. Defaults to
            ``"groups"`` — override for an IdP using another claim name.
        require_id_token: Accept only ID tokens (see ``TokenAuthorizer``).
        ca_bundle: CA bundle path for an IdP whose certificate is signed by a
            private CA; pass ``resolve_oidc_ca_bundle()``. Applied to the
            discovery and JWKS requests only. ``None`` keeps the default trust
            store.
    """
    return OIDCTokenAuthorizer(
        issuer=issuer,
        audience=client_id,
        jwks_uri=jwks_uri,
        group_claim_name=group_claim_name,
        require_id_token=require_id_token,
        ca_bundle=ca_bundle,
    )
