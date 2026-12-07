# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A user's access token handed on by another application (a "delegated" token).

Another application of the environment (the Launchpad console) signs its users in at the same
identity provider and, when one of its agents calls COA for a user, sends that user's
access token along. The token arrives in the request body, where the calling side can
put anything, so nothing about it is believed until it has been verified here.

``TokenAuthorizer.verify_claims`` checks the signature, the algorithm, the issuer, the
expiry and that one of the configured audiences is named. A delegated token must
satisfy more, because it is accepted without the user being present:

* ``aud`` itself must name the delegated audience. The base check also accepts a
  ``client_id`` claim in place of an absent ``aud`` (Cognito access tokens), which
  would let a client-credentials token of a client of that name through.
* ``azp`` must be an application this deployment expects such tokens from. The
  audience alone does not say so: an operator can give it to another login client.
* ``iat`` and ``exp`` must both be there and no further apart than the lifetime the
  identity provider is configured to issue. A longer-lived token was not issued under
  that configuration.
* ``sub`` and ``email`` must be there: grants are keyed by e-mail and group.

Contract: ``docs/cn/interfaces/mcp-service-identity.md`` section 3a.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from coa_common.auth.token_authorizer import TokenAuthorizer, TokenRejectedError

DELEGATED_MAX_LIFETIME_S = 900


@dataclass(frozen=True)
class DelegatedTokenPolicy:
    """What a delegated token must satisfy beyond signature, issuer and expiry."""

    audience: str
    authorized_parties: Collection[str]
    max_lifetime_s: int = DELEGATED_MAX_LIFETIME_S

    def __post_init__(self) -> None:
        """Refuse a policy that would accept anything."""
        if not self.audience:
            raise ValueError("a delegated-token policy needs an audience")
        if not [party for party in self.authorized_parties if party]:
            raise ValueError("a delegated-token policy needs at least one authorized party")
        if self.max_lifetime_s <= 0:
            raise ValueError("a delegated-token policy needs a positive maximum lifetime")


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def verify_delegated_token(authorizer: TokenAuthorizer, token: str, policy: DelegatedTokenPolicy) -> dict[str, Any]:
    """The verified claims of a delegated access token.

    ``authorizer`` must have been built for the identity provider's issuer with ``policy.audience``
    as its only audience.

    Raises:
        TokenRejectedError: The token is refused; ``reason`` is ``invalid``, ``expired``,
            ``audience`` or ``claims``.
        requests.RequestException: The identity provider's keys could not be fetched.
            The token was not examined; treat it as "cannot verify", never as valid.
    """
    claims = authorizer.verify_claims(f"Bearer {token}")

    audience = claims.get("aud")
    named = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
    if policy.audience not in named:
        raise TokenRejectedError("audience", "Token audience mismatch: aud does not name the delegated audience")
    party = claims.get("azp")
    if not isinstance(party, str) or party not in set(policy.authorized_parties):
        raise TokenRejectedError("audience", "Token was not issued to an application that may delegate")

    issued_at = _whole_number(claims.get("iat"))
    expires_at = _whole_number(claims.get("exp"))
    if issued_at is None or expires_at is None:
        raise TokenRejectedError("claims", "Token lacks iat or exp")
    if not 0 < expires_at - issued_at <= policy.max_lifetime_s:
        raise TokenRejectedError("claims", f"Token lifetime is not within {policy.max_lifetime_s} seconds")

    for name in ("sub", "email"):
        value = claims.get(name)
        if not isinstance(value, str) or not value.strip():
            raise TokenRejectedError("claims", f"Token lacks {name}")
    return claims
