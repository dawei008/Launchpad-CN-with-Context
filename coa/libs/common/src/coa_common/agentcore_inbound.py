# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""How callers authenticate to the AgentCore runtimes, and how a runtime learns who the user is.

``AGENTCORE_INBOUND_AUTH`` selects one of two modes for the whole deployment:

``jwt`` (stock; also when the variable is unset, except in ``aws-cn`` where it must be stated)
    Callers send ``Authorization: Bearer <ID token>``. AgentCore validates the token
    and hands the ``Authorization`` header to the runtime.

``iam``
    Callers sign the invocation with SigV4. AgentCore authenticates the calling AWS
    principal and knows nothing about the user; the caller puts the user's ID token
    in ``FORWARDED_TOKEN_HEADER``. Every principal allowed to invoke the runtime can
    put anything there, so a receiver must verify the token (signature, issuer,
    audience, expiry) before using a single claim, and must not fall back to identity
    fields in the request body.

This module holds what callers and receivers share: the mode, the header name, the
signing of an invocation. Verifying the token is the receiver's job
(``coa_common.auth``). Contract: ``docs/cn/interfaces/entry.md``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import ReadOnlyCredentials

from coa_common.partition import aws_partition

INBOUND_AUTH_ENV = "AGENTCORE_INBOUND_AUTH"
INBOUND_AUTH_JWT = "jwt"
INBOUND_AUTH_IAM = "iam"

# AgentCore passes a custom request header to the runtime only when the runtime's allow-list names it, refuses
# every x-amz-* / x-amzn-* name except this prefix, and exposes only this prefix (and Authorization) in
# ``context.request_headers``.
FORWARDED_TOKEN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token"

AGENTCORE_SIGNING_NAME = "bedrock-agentcore"

# Partitions where an absent mode is refused rather than read as "jwt" (see ``inbound_auth_mode``) and where a
# runtime never takes the user's identity from the request body (see ``requires_verified_identity``).
_PARTITIONS_REQUIRING_EXPLICIT_MODE = frozenset({"aws-cn"})

_session: botocore.session.Session | None = None


def inbound_auth_mode() -> str:
    """``"jwt"`` or ``"iam"``, from ``AGENTCORE_INBOUND_AUTH``.

    Raises ``ValueError`` instead of guessing in every unclear case: a value other
    than ``jwt`` / ``iam`` (a set-but-empty value included), and an unset variable in
    a partition whose default deployment cannot use JWT inbound.

    The variable may be absent only where absence is the stock configuration. In
    ``aws-cn`` the default deployment uses IAM inbound (no publicly trusted
    identity provider for AgentCore to validate against), so "unset" there can only
    be a wiring mistake, and treating it as ``jwt`` would leave a runtime behind an
    IAM authorizer trusting identity fields in the request body. This is a run-time
    safety check on the consistency of the configuration, not a deployment switch:
    it selects no behaviour (docs/cn/interfaces/switches.md still decides the mode),
    it only refuses to run without one.
    """
    raw = os.environ.get(INBOUND_AUTH_ENV)
    if raw is None:
        if aws_partition() in _PARTITIONS_REQUIRING_EXPLICIT_MODE:
            raise ValueError(f"{INBOUND_AUTH_ENV} must be set explicitly in this partition")
        return INBOUND_AUTH_JWT
    value = raw.strip().lower()
    if value == INBOUND_AUTH_JWT:
        return INBOUND_AUTH_JWT
    if value == INBOUND_AUTH_IAM:
        return INBOUND_AUTH_IAM
    raise ValueError(f"Unsupported {INBOUND_AUTH_ENV} value")


def requires_verified_identity() -> bool:
    """Whether a runtime in this partition must refuse a request that carries no verified user identity.

    In ``aws`` the stock runtimes fall back to identity fields of the request body when
    no token reaches them (upstream's behaviour, kept exactly: local runs depend on it). In
    ``aws-cn`` the default deployment puts the runtimes behind an IAM authorizer, where
    every principal allowed to invoke can write that body, so there the fallback is
    refused in every mode. Like the check in ``inbound_auth_mode`` this is a run-time
    consistency check, not a deployment switch: it selects no behaviour, it only refuses
    to act for a user nobody has verified.
    """
    return aws_partition() in _PARTITIONS_REQUIRING_EXPLICIT_MODE


def forwarded_token(headers: Mapping[str, object] | None) -> str | None:
    """The user token a caller forwarded, without a ``Bearer`` prefix, or ``None`` when there is none.

    The header name is matched case-insensitively (AgentCore hands custom headers
    over in lower case). The value is *unverified*.
    """
    if not headers:
        return None
    wanted = FORWARDED_TOKEN_HEADER.lower()
    for name, value in headers.items():
        if isinstance(name, str) and name.lower() == wanted:
            if not isinstance(value, str):
                return None
            token = value.strip()
            if token.lower() == "bearer":
                return None
            if token[:7].lower() == "bearer ":
                token = token[7:].strip()
            return token or None
    return None


def has_forwarded_token_header(headers: Mapping[str, object] | None) -> bool:
    """Whether the forwarded-token header is present at all, whatever its value."""
    if not headers:
        return False
    wanted = FORWARDED_TOKEN_HEADER.lower()
    return any(isinstance(name, str) and name.lower() == wanted for name in headers)


def current_credentials() -> ReadOnlyCredentials:
    """A snapshot of this process's AWS credentials (its role). May refresh them, which blocks."""
    global _session
    if _session is None:
        _session = botocore.session.get_session()
    credentials = _session.get_credentials()
    if credentials is None:
        raise RuntimeError("No AWS credentials available to sign the AgentCore invocation")
    return credentials.get_frozen_credentials()


def signed_invocation_headers(
    *,
    url: str,
    body: bytes,
    token: str,
    region: str,
    extra_headers: Mapping[str, str] | None = None,
    credentials: ReadOnlyCredentials | None = None,
) -> dict[str, str]:
    """Headers for a SigV4-signed ``POST url`` with exactly ``body``, carrying ``token`` for the receiver.

    The signature covers the body and every header returned here, including the
    forwarded token: none of them can be replaced in transit. ``extra_headers`` (for
    example the runtime session id) are signed as well.
    """
    request = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={"Content-Type": "application/json", **(extra_headers or {}), FORWARDED_TOKEN_HEADER: token},
    )
    SigV4Auth(credentials or current_credentials(), AGENTCORE_SIGNING_NAME, region).add_auth(request)
    return {name: str(value) for name, value in request.headers.items()}


def invocation_headers(
    *,
    url: str,
    body: bytes,
    token: str,
    region: str,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Headers to invoke a runtime on behalf of the user who presented ``token``, in the configured mode.

    ``jwt``: the stock bearer header. ``iam``: ``signed_invocation_headers``.
    """
    if inbound_auth_mode() == INBOUND_AUTH_JWT:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            **(extra_headers or {}),
        }
    return signed_invocation_headers(url=url, body=body, token=token, region=region, extra_headers=extra_headers)
