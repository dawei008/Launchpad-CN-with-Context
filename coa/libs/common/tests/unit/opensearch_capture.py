# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Capture the signed HTTP requests an opensearch-py client would send.

Nothing leaves the process: ``requests.Session.send`` is replaced, the clock
botocore signs with is fixed, and the credentials are constants. A test then
holds the exact method, URL, headers and body of every request, and can check
the signature against botocore's own SigV4 implementation.

Shared by the vector-client tests here and the search-proxy Lambda tests in
``packages/context-manager``.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

FIXED_NOW = datetime.datetime(2026, 1, 2, 3, 4, 5)
TEST_CREDENTIALS = Credentials("TESTACCESSKEYID", "TESTSECRETACCESSKEY", "TESTSESSIONTOKEN")

_SCOPE = re.compile(r"Credential=[^/]+/(?P<date>\d{8})/(?P<region>[^/]+)/(?P<service>[^/]+)/aws4_request")


@dataclass(frozen=True)
class SentRequest:
    """One request as it would have gone on the wire."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes

    @property
    def host(self) -> str:
        return urlsplit(self.url).netloc

    @property
    def path(self) -> str:
        parts = urlsplit(self.url)
        return parts.path + (f"?{parts.query}" if parts.query else "")

    @property
    def authorization(self) -> str:
        return self.headers["Authorization"]

    @property
    def signing_service(self) -> str:
        """The service in the SigV4 credential scope (``aoss`` or ``es``)."""
        match = _SCOPE.search(self.authorization)
        assert match, f"no SigV4 credential scope in {self.authorization!r}"
        return match.group("service")

    @property
    def signing_region(self) -> str:
        match = _SCOPE.search(self.authorization)
        assert match, f"no SigV4 credential scope in {self.authorization!r}"
        return match.group("region")

    def json(self) -> dict:
        return json.loads(self.body)

    def summary(self) -> tuple[str, str]:
        return (self.method, self.path)


def expected_authorization(request: SentRequest, service: str, region: str) -> str:
    """The ``Authorization`` header botocore itself computes for ``request``.

    Signs the captured request again, from its unsigned parts, with botocore's
    SigV4 for ``service``. Equal to the captured header only if the client
    signed this exact method, URL, header set and body for that service.
    """
    headers = {k: v for k, v in request.headers.items() if k.lower() != "authorization"}
    aws_request = AWSRequest(method=request.method, url=request.url, data=request.body or None, headers=headers)
    with patch("botocore.auth.get_current_datetime", return_value=FIXED_NOW):
        SigV4Auth(TEST_CREDENTIALS, service, region).add_auth(aws_request)
    return aws_request.headers["Authorization"]


def default_responder(request: SentRequest) -> tuple[int, dict]:
    """Answer enough for the client helpers to proceed: a missing index, then success."""
    if request.method == "HEAD":
        return 404, {}
    if request.path.endswith("/_mapping"):
        index = request.path.split("/")[1]
        return 200, {index: {"mappings": {"properties": {"embedding": {"method": {"engine": "faiss"}}}}}}
    if request.path.startswith("/_bulk"):
        return 200, {"errors": False, "items": []}
    if request.path.endswith("/_search"):
        return 200, {"hits": {"total": {"value": 0}, "hits": []}}
    return 200, {"acknowledged": True}


@contextmanager
def capture_signed_requests(
    *boto3_modules: object,
    responder: Callable[[SentRequest], tuple[int, dict]] = default_responder,
) -> Iterator[list[SentRequest]]:
    """Run a block with the network replaced; yield the list of requests sent.

    ``boto3_modules`` are the ``boto3`` module objects the code under test
    imported (``client_mod.boto3``, ``index.boto3``); their ``Session`` is
    replaced so ``get_credentials()`` returns :data:`TEST_CREDENTIALS`.
    """
    sent: list[SentRequest] = []

    def _send(_session: requests.Session, prepared: requests.PreparedRequest, **_kwargs: object) -> requests.Response:
        body = prepared.body or b""
        if isinstance(body, str):
            body = body.encode("utf-8")
        record = SentRequest(
            method=prepared.method or "",
            url=prepared.url or "",
            headers=dict(prepared.headers),
            body=body,
        )
        sent.append(record)
        status, payload = responder(record)
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode("utf-8")
        response.headers["content-type"] = "application/json"
        response.url = record.url
        response.request = prepared
        return response

    session = MagicMock()
    session.get_credentials.return_value = TEST_CREDENTIALS
    patches = [
        patch.object(requests.Session, "send", _send),
        patch("botocore.auth.get_current_datetime", return_value=FIXED_NOW),
    ]
    patches.extend(patch.object(module, "Session", return_value=session) for module in boto3_modules)
    for p in patches:
        p.start()
    try:
        yield sent
    finally:
        for p in reversed(patches):
            p.stop()
