# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""How the data-layer Lambda authenticates to the Context Manager runtime in each AgentCore inbound mode.

Mode parsing and header building are tested with ``coa_common.agentcore_inbound``; here the handler's own
request is checked on the wire.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, ReadOnlyCredentials
from coa_common import agentcore_inbound
from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER

# The handler module reads env vars at import time (same values as the other test files, so whichever file
# imports it first leaves it in the same state).
with patch.dict(
    "os.environ",
    {
        "AGENTCORE_RUNTIME_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
        "AWS_REGION": "us-east-1",
        "ALLOWED_ORIGIN": "https://app.example.com",
        "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
    },
):
    from coa_data_layer import handler as handler_module

pytestmark = pytest.mark.unit

REGION = "cn-northwest-1"
ACCESS_KEY, SECRET_KEY, SESSION_TOKEN = "AKIDEXAMPLEDATALAYER", "data-layer-test-secret", "data-layer-session"  # noqa: S105
URL = (
    "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/"
    "arn%3Aaws-cn%3Abedrock-agentcore%3Acn-northwest-1%3A111122223333%3Aruntime%2Fcoa_dev_context_manager-Ab12"
    "/invocations?qualifier=DEFAULT"
)
_AUTH_RE = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/\d{8}/(?P<region>[\w-]+)/(?P<service>[\w-]+)/aws4_request, "
    r"SignedHeaders=(?P<signed>[\w;-]+), Signature=(?P<signature>[0-9a-f]{64})"
)


@pytest.fixture
def iam(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
    monkeypatch.setattr(
        agentcore_inbound, "current_credentials", lambda: ReadOnlyCredentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN)
    )


def _signature_problem(method: str, url: str, headers: dict[str, str], body: bytes) -> str | None:
    """Recompute the SigV4 signature of a request from what was sent."""
    lowered = {name.lower(): value for name, value in headers.items()}
    match = _AUTH_RE.fullmatch(lowered.get("authorization", ""))
    if match is None:
        return "not a SigV4 Authorization header"
    if (match["key"], match["region"], match["service"]) != (ACCESS_KEY, REGION, "bedrock-agentcore"):
        return "wrong credential scope"
    signed = match["signed"].split(";")
    for required in ("host", "x-amz-date", "x-amz-security-token", "content-type", FORWARDED_TOKEN_HEADER.lower()):
        if required not in signed:
            return f"{required} is not signed"
    rebuilt = AWSRequest(
        method=method, url=url, data=body, headers={name: lowered[name] for name in signed if name != "host"}
    )
    rebuilt.context["timestamp"] = lowered["x-amz-date"]
    auth = SigV4Auth(Credentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN), "bedrock-agentcore", REGION)
    expected = auth.signature(auth.string_to_sign(rebuilt, auth.canonical_request(rebuilt)), rebuilt)
    return None if expected == match["signature"] else "signature mismatch"


class _Runtime(BaseHTTPRequestHandler):
    """A local stand-in for the AgentCore data plane: answers only requests whose SigV4 signature verifies."""

    received: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = {name: value for name, value in self.headers.items()}
        url = f"http://{self.headers['Host']}{self.path}"
        problem = _signature_problem("POST", url, headers, body)
        type(self).received.append({"path": self.path, "headers": headers, "body": body, "problem": problem})
        status = 403 if problem else 200
        answer = {"message": problem} if problem else {"statusCode": 200, "result": {"answer": "42"}}
        payload = b"data: " + json.dumps(answer).encode() + b"\n\n"
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args) -> None:
        return


@pytest.fixture
def runtime():
    _Runtime.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Runtime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_the_request_urllib_actually_sends_verifies_at_the_receiver(iam: None, runtime) -> None:
    """End to end through ``_invoke_context_manager``: the bytes on the wire carry a valid signature."""
    port = runtime.server_address[1]
    path = handler_module.INVOKE_URL.split("/runtimes/", 1)[1]
    url = f"http://127.0.0.1:{port}/runtimes/{path}"
    with patch.object(handler_module, "INVOKE_URL", url), patch.object(handler_module, "REGION", REGION):
        result = handler_module._invoke_context_manager({"query": "hello", "namespace": "ns-1"}, "user.id.token")
    assert result == {"statusCode": 200, "result": {"answer": "42"}}
    (seen,) = _Runtime.received
    assert seen["problem"] is None
    assert seen["path"].endswith("/invocations?qualifier=DEFAULT") and "%3A" in seen["path"]
    lowered = {name.lower(): value for name, value in seen["headers"].items()}
    assert lowered[FORWARDED_TOKEN_HEADER.lower()] == "user.id.token"
    assert not lowered["authorization"].startswith("Bearer")
    assert json.loads(seen["body"]) == {"query": "hello", "namespace": "ns-1"}


def test_handler_forwards_the_callers_token_from_the_api_event(iam: None, runtime) -> None:
    port = runtime.server_address[1]
    path = handler_module.INVOKE_URL.split("/runtimes/", 1)[1]
    event = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/query",
        "path": "/namespaces/ns-1/query",
        "pathParameters": {"namespaceId": "22222222-2222-4222-8222-222222222222"},
        "headers": {"Authorization": "Bearer callers.id.token"},
        "requestContext": {"authorizer": {"principalId": "user-1", "email": "a@example.com", "groups": "Admin"}},
        "body": json.dumps({"query": "hello"}),
    }
    with (
        patch.object(handler_module, "INVOKE_URL", f"http://127.0.0.1:{port}/runtimes/{path}"),
        patch.object(handler_module, "REGION", REGION),
    ):
        response = handler_module.handler(event, None)
    assert response["statusCode"] == 200, response["body"]
    (seen,) = _Runtime.received
    lowered = {name.lower(): value for name, value in seen["headers"].items()}
    assert seen["problem"] is None
    assert lowered[FORWARDED_TOKEN_HEADER.lower()] == "callers.id.token"


@pytest.mark.parametrize("value", [None, "jwt"])
def test_stock_mode_sends_the_bearer_token_unsigned(monkeypatch, runtime, value) -> None:
    if value is None:
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
    else:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", value)
    port = runtime.server_address[1]
    path = handler_module.INVOKE_URL.split("/runtimes/", 1)[1]
    # The stand-in refuses unsigned requests; only what was sent matters here.
    url = f"http://127.0.0.1:{port}/runtimes/{path}"
    with patch.object(handler_module, "INVOKE_URL", url), contextlib.suppress(Exception):
        handler_module._invoke_context_manager({"query": "hello"}, "user.id.token")
    (seen,) = _Runtime.received
    lowered = {name.lower(): value for name, value in seen["headers"].items()}
    assert lowered["authorization"] == "Bearer user.id.token"
    assert FORWARDED_TOKEN_HEADER.lower() not in lowered and "x-amz-date" not in lowered
    assert lowered["content-type"] == "application/json"
