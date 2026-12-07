# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""JWT claims extraction for authenticated requests.

Two inbound modes, selected by ``AGENTCORE_INBOUND_AUTH`` (unset means ``jwt``):

``jwt`` (stock): AgentCore validates the JWT (signature, expiry, client_id) before
the entrypoint runs. This module only decodes the payload to extract user
identity, no cryptographic verification needed. Requires
`requestHeaderAllowlist: ["Authorization"]` on the AgentCore Runtime so the
original Bearer token is forwarded via context.request_headers.

``iam``: AgentCore authenticates the *caller's AWS identity* (the entry service, the
data-layer Lambda, the MCP runtime) and knows nothing about the user. The caller
forwards the user's ID token in ``coa_common.agentcore_inbound.FORWARDED_TOKEN_HEADER``. Anyone allowed to invoke
the runtime can put anything in that header, so the token is verified here
(signature, issuer, audience, expiry) before a single claim is used, and a request
without a valid token is refused. Requires the header on the runtime's allow-list.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache

import jwt
import structlog
from coa_common.agentcore_inbound import (
    INBOUND_AUTH_ENV,
    forwarded_token,
    has_forwarded_token_header,
)
from coa_common.agentcore_inbound import inbound_auth_mode as _configured_inbound_auth_mode
from coa_common.auth import TokenAuthorizer, build_token_authorizer, resolve_oidc_ca_bundle
from coa_common.auth.token_authorizer import extract_groups_claim

logger = structlog.get_logger(__name__)

# IdP group claim name (mirrors the control-plane authorizer's GROUP_CLAIM_NAME).
_GROUP_CLAIM_NAME = os.environ.get("GROUP_CLAIM_NAME", "groups")

# The audience of a user's access token handed on by another application through a
# service runtime of the MCP endpoint (docs/cn/interfaces/mcp-service-identity.md section 3a).
# Set by the serve stack together with that audience in JWT_CLIENT_ID; unset, no token
# is ever taken for a delegated one.
DELEGATED_AUDIENCE_ENV = "COA_DELEGATED_AUDIENCE"


def _is_delegated(claims: dict) -> bool:
    """Whether verified ``claims`` are those of a delegated token: its ``aud`` names the delegated audience.

    Only a service runtime of the MCP endpoint accepts and forwards such a token (no other
    verifier of the deployment lists the audience), so this says how the request came in,
    from the token itself and not from anything the caller wrote in the payload.
    """
    audience = os.environ.get(DELEGATED_AUDIENCE_ENV, "").strip()
    if not audience:
        return False
    named = claims.get("aud")
    return audience in ([named] if isinstance(named, str) else named if isinstance(named, list) else [])


class InboundIdentityError(Exception):
    """IAM inbound: the request carries no valid forwarded user token. The message is safe to show a caller."""


def inbound_auth_mode() -> str:
    """``"jwt"`` or ``"iam"`` (``coa_common.agentcore_inbound``); an unclear configuration is refused, not guessed."""
    try:
        return _configured_inbound_auth_mode()
    except ValueError as exc:
        raise InboundIdentityError(f"Unauthorized: {INBOUND_AUTH_ENV} is not configured correctly") from exc


@lru_cache(maxsize=1)
def _get_authorizer() -> TokenAuthorizer:
    """Verifier for forwarded tokens, built once per container. Missing configuration raises: fail closed.

    ``KeyError`` for an absent setting; ``ValueError`` for an unusable one - a JWKS URL the shared library
    refuses (plain http to a host that is not internal) or a CA bundle variable that does not hold a
    certificate (docs/cn/interfaces/idp.md section 6).
    """
    audiences = [part.strip() for part in os.environ["JWT_CLIENT_ID"].split(",") if part.strip()]
    if not audiences:
        raise KeyError("JWT_CLIENT_ID")
    return build_token_authorizer(
        issuer=os.environ["JWT_ISSUER_URL"],
        client_id=audiences,
        jwks_uri=os.environ.get("JWT_JWKS_URI") or None,
        group_claim_name=_GROUP_CLAIM_NAME,
        ca_bundle=resolve_oidc_ca_bundle(),
    )


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """Normalized identity claims extracted from a validated JWT."""

    user_id: str  # OIDC 'sub' claim — unique across all IdPs
    email: str = ""  # 'email' claim when present (principal id for grants)
    groups: list[str] = field(default_factory=list)  # IdP group memberships (Cedar input)
    # A user's token handed on by another application through a service MCP runtime (IAM inbound only).
    delegated: bool = False

    @classmethod
    def from_request_context(cls, context) -> TokenClaims | None:
        """Extract claims from the AgentCore HTTP request context.

        AgentCore passes allowlisted headers via context.request_headers (dict).

        Returns None if no Authorization header or missing 'sub' claim.
        """
        if inbound_auth_mode() == "iam":
            return cls._from_forwarded_token(context)
        if context is None:
            return None
        headers = getattr(context, "request_headers", None)
        if not isinstance(headers, dict):
            return None
        if has_forwarded_token_header(headers):
            # AgentCore delivers this header only if the runtime's allow-list names it, which is done together
            # with IAM inbound. Seeing it here means the runtime was switched to IAM inbound without
            # AGENTCORE_INBOUND_AUTH=iam: AgentCore has verified no user, so nothing below may be trusted.
            logger.error("forwarded_token_in_jwt_mode")
            raise InboundIdentityError("Unauthorized: inbound authentication is misconfigured")
        auth_header = headers.get("authorization", "") or headers.get("Authorization", "")
        return cls._from_auth_header(auth_header) if auth_header else None

    @classmethod
    def _from_forwarded_token(cls, context) -> TokenClaims:
        """IAM inbound: verify the forwarded token and return its identity, or raise ``InboundIdentityError``.

        Never returns ``None``: with IAM inbound an unidentified request must not continue, because the
        fallbacks that exist for the stock mode would take the identity from the request body.
        """
        headers = getattr(context, "request_headers", None) if context is not None else None
        token = forwarded_token(headers) if isinstance(headers, dict) else None
        if not token:
            logger.warning("forwarded_token_missing")
            raise InboundIdentityError("Unauthorized: a verified user token is required")
        try:
            authorizer = _get_authorizer()
        except KeyError as exc:
            # Verifier settings absent: refuse every request rather than trust an unverified header.
            logger.error("forwarded_token_verifier_not_configured", missing=str(exc))
            raise InboundIdentityError("Unauthorized: token verification is not configured") from exc
        except ValueError as exc:
            # Verifier settings unusable (JWKS URL or CA bundle refused by the shared library). The reason
            # names configuration, so it goes to the log only.
            logger.error("forwarded_token_verifier_misconfigured", error=str(exc))
            raise InboundIdentityError("Unauthorized: token verification is not configured") from exc
        try:
            claims = authorizer.verify_claims(f"Bearer {token}")
        except ValueError as exc:
            logger.warning("forwarded_token_rejected", error=str(exc))
            raise InboundIdentityError("Unauthorized: the user token was rejected") from exc
        except Exception as exc:
            # Typically the identity provider's keys could not be fetched. The cause can name internal
            # addresses, so it goes to the log and not into the message a caller sees.
            logger.error("forwarded_token_unverifiable", error=str(exc), error_type=type(exc).__name__)
            raise InboundIdentityError("Unauthorized: the user token could not be verified") from exc

        sub = claims.get("sub")
        if not sub:
            logger.warning("jwt_missing_sub", present_claims=sorted(claims.keys()))
            raise InboundIdentityError("Unauthorized: the user token has no subject")
        groups = extract_groups_claim(claims, _GROUP_CLAIM_NAME)
        return cls(user_id=sub, email=str(claims.get("email", "")), groups=groups, delegated=_is_delegated(claims))

    @classmethod
    def _from_auth_header(cls, auth_header: str) -> TokenClaims | None:
        """Parse a Bearer token from an Authorization header value."""
        if not auth_header.startswith("Bearer "):
            return None

        token = auth_header[7:]
        # Skip signature validation — AgentCore already verified the token.
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.DecodeError:
            logger.warning("jwt_decode_failed", exc_info=True)
            return None

        sub = claims.get("sub")
        if not sub:
            # Log only the claim NAMES present (not values) — the decoded JWT
            # can contain email/phone/name/custom IdP attrs (PII). Names preserve
            # diagnostics without leaking PII into logs.
            logger.warning("jwt_missing_sub", present_claims=sorted(claims.keys()))
            return None

        # groups feed Cedar namespace authorization.
        groups = extract_groups_claim(claims, _GROUP_CLAIM_NAME)

        return cls(user_id=sub, email=str(claims.get("email", "")), groups=groups)
