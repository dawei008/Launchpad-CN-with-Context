"""SigV4 signing of an AgentCore data-plane request with the task role's credentials."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import ReadOnlyCredentials

AGENTCORE_SIGNING_NAME = "bedrock-agentcore"

# botocore logs, at DEBUG, the canonical request it signs: every signed header with its value. The entry signs
# users' tokens (the forwarded token for AgentCore, X-Coa-User-Authorization for the API), so these loggers never
# go below INFO, whatever log level the entry itself is given.
for _name in ("botocore", "boto3", "urllib3", "s3transfer"):
    logging.getLogger(_name).setLevel(logging.INFO)


class CredentialSource(Protocol):
    """Anything that can produce current credentials (botocore's refreshable credentials do)."""

    def get_frozen_credentials(self) -> ReadOnlyCredentials:
        """Return a consistent snapshot of access key, secret key and session token."""
        ...


def sign_request(
    *,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    credentials: ReadOnlyCredentials,
    region: str,
    service: str = AGENTCORE_SIGNING_NAME,
    query: Sequence[tuple[str, str]] | None = None,
) -> dict[str, str]:
    """Return ``headers`` plus the SigV4 headers for this exact request.

    Every header passed in is part of the signature (botocore signs all but a few transport headers), so the
    forwarded user token cannot be replaced in transit without invalidating the request.

    ``query``: the request's query parameters as decoded ``(name, value)`` pairs, when ``url`` is given without
    its query string. The signer then builds the canonical query string itself (each name and value
    percent-encoded once, sorted), which is what a verifier computes from whatever spelling travels on the wire.
    """
    params: Any = list(query or [])  # botocore accepts pairs here; its annotation says Mapping
    request = AWSRequest(method=method, url=url, data=body, headers=dict(headers), params=params)
    SigV4Auth(credentials, service, region).add_auth(request)
    return {name: str(value) for name, value in request.headers.items()}


def default_agentcore_endpoint(region: str) -> str:
    """The AgentCore data-plane endpoint of ``region``, from botocore's endpoint rules (partition-aware)."""
    import botocore.session

    session = botocore.session.get_session()
    client = session.create_client(
        AGENTCORE_SIGNING_NAME,
        region_name=region,
        aws_access_key_id="unused",
        aws_secret_access_key="unused",  # noqa: S106 - endpoint resolution only, nothing is signed with it
    )
    return client.meta.endpoint_url.rstrip("/")


def default_credential_source() -> CredentialSource:
    """Credentials from the container's task role (botocore's default chain); they refresh themselves."""
    import botocore.session

    credentials = botocore.session.get_session().get_credentials()
    if credentials is None:
        raise RuntimeError("no AWS credentials available for signing")
    return credentials
