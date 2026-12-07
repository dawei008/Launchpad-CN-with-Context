# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""JWT claims extraction with independent signature verification.

Verifies the JWT signature here as defense in depth, in case the AgentCore
authorizer is misconfigured or bypassed. Reuses ``coa_common.auth``; the issuer
comes from ``JWT_ISSUER_URL``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

import structlog
from coa_common.agentcore_inbound import INBOUND_AUTH_IAM, inbound_auth_mode
from coa_common.auth import TokenAuthorizer, build_token_authorizer, resolve_oidc_ca_bundle

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class CallerIdentity:
    """Extracted identity from the JWT claims."""

    user_id: str
    agent_id: str | None
    namespaces: list[str]
    roles: list[str]
    raw_claims: dict
    email: str = ""


class ClaimsExtractionError(Exception):
    """Raised when the token is missing, invalid, or lacks required claims."""


@lru_cache(maxsize=1)
def _get_authorizer() -> TokenAuthorizer:
    """Build the token authorizer once per container.

    Missing configuration raises on first call: fail closed, never skip verification.
    """
    issuer = os.environ["JWT_ISSUER_URL"]
    configured = os.environ.get("JWT_CLIENT_ID")
    client_id: str | list[str] | None = configured
    if inbound_auth_mode() == INBOUND_AUTH_IAM:
        # Behind the JWT authorizer AgentCore's allowedAudience backs this check. With IAM inbound this is the
        # only audience check there is, so it cannot be optional: without it any token the identity provider
        # issued for another client would be accepted.
        audiences = [part.strip() for part in (configured or "").split(",") if part.strip()]
        if not audiences:
            raise ValueError("JWT_CLIENT_ID must name the accepted audience when AGENTCORE_INBOUND_AUTH=iam")
        client_id = audiences
    return build_token_authorizer(
        issuer=issuer,
        client_id=client_id,
        jwks_uri=os.environ.get("JWT_JWKS_URI") or None,
        group_claim_name=os.environ.get("GROUP_CLAIM_NAME", "groups"),
        # None unless a private CA is configured (docs/cn/interfaces/idp.md section 6).
        ca_bundle=resolve_oidc_ca_bundle(),
    )


def extract_caller_identity(authorization_header: str | None) -> CallerIdentity:
    """Verify the JWT's signature and extract the delegating user's identity.

    Raises:
        ClaimsExtractionError: If the header is missing, malformed, the
            signature/issuer/audience/expiry check fails, or required claims
            are absent.
    """
    if not authorization_header:
        raise ClaimsExtractionError("Missing Authorization header")

    try:
        authorizer = _get_authorizer()
    except ValueError as e:
        # An unreadable AGENTCORE_INBOUND_AUTH, no audience under IAM inbound, a JWKS URL the shared library
        # refuses, or a CA bundle variable that holds no certificate: refuse rather than verify under a guess.
        # The reason names hosts, variables and file paths of the deployment, and this message travels to the
        # MCP client as the tool error: the detail goes to the log only.
        logger.error("token_verifier_misconfigured", error=str(e))
        raise ClaimsExtractionError(
            "Inbound authentication is misconfigured: token verification is not configured"
        ) from e
    try:
        # verify_claims does the crypto verification (signature/issuer/audience/
        # expiry) but skips validate()'s email requirement — MCP callers are
        # keyed by "sub"/"username", never carry email.
        claims = authorizer.verify_claims(authorization_header)
    except ValueError as e:
        logger.warning("jwt_verification_failed", error=str(e))
        raise ClaimsExtractionError(f"JWT verification failed: {e}") from e

    user_id = claims.get("sub") or claims.get("user_id") or claims.get("username")
    if not user_id:
        raise ClaimsExtractionError("JWT lacks required 'sub' / 'user_id' claim for delegating user")
    if inbound_auth_mode() == INBOUND_AUTH_IAM:
        # IAM inbound is the deployment whose identity provider is ours (or one that states the address):
        # a person is known by the address there, and at the bundled provider an account without one is an
        # application for an account that nobody approved. The provider's sign-in flow refuses such an
        # account and the entry refuses its token; this is the same refusal for one that got past both.
        # (A service identity never comes this way: server.py resolves it before any token is read here.)
        email = claims.get("email")
        if not isinstance(email, str) or not email.strip():
            logger.warning("jwt_without_email_refused")
            raise ClaimsExtractionError("JWT verification failed: the token names no e-mail address")
        if claims.get("email_verified") is False:
            logger.warning("jwt_with_unverified_email_refused")
            raise ClaimsExtractionError("JWT verification failed: the token's e-mail address is not verified")

    agent_id = claims.get("agent_id") or claims.get("client_id") or claims.get("azp")

    namespaces = _extract_list_claim(claims, "namespaces", "custom:namespaces", "scl_namespaces")

    roles = authorizer.extract_groups(claims)

    logger.info(
        "caller_identity_extracted",
        user_id=user_id,
        agent_id=agent_id,
        namespace_count=len(namespaces),
    )

    return CallerIdentity(
        user_id=user_id,
        agent_id=agent_id,
        namespaces=namespaces,
        roles=roles,
        raw_claims=claims,
        email=claims.get("email", "") or "",
    )


def _extract_list_claim(claims: dict, *keys: str) -> list[str]:
    """Try multiple claim keys, return the first non-empty list found."""
    for key in keys:
        value = claims.get(key)
        if isinstance(value, list):
            return [str(v) for v in value]
        if isinstance(value, str) and value:
            return [v.strip() for v in value.split(",") if v.strip()]
    return []
