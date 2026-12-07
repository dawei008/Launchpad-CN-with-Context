"""Local stand-ins for everything the entry talks to. Nothing here touches AWS."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import jwt
from aiohttp import web
from aiohttp.test_utils import TestServer
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, ReadOnlyCredentials
from coa_entry import FORWARDED_TOKEN_HEADER
from cryptography.hazmat.primitives.asymmetric import rsa

REGION = "cn-northwest-1"
ACCOUNT = "111122223333"
ISSUER = "https://203.0.113.10:8443/idp/realms/platform"
# The public client of the MCP command-line proxy: the audience of the ID token a person's own MCP client presents.
CLIENT_ID = "coa-mcp-cli"
# What the Launchpad console's back end puts on the requests of COA's pages: an access token of its login
# client, with the console audience next to the one every token of that client carries.
CONSOLE_AUDIENCE = "coa-console"
CONSOLE_PARTY = "launchpad-web"
DELEGATED_AUDIENCE = "coa-mcp-delegated"
SERVE_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa_dev_serve-AbCdEf1234"
MCP_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa_dev_mcp-ZyXwVu9876"
ACCESS_KEY = "AKIDEXAMPLEENTRYTEST"
SECRET_KEY = "entry-test-secret-key"  # noqa: S105 - a made-up value for the fake signer
SESSION_TOKEN = "entry-test-session-token"  # noqa: S105

_AUTH_RE = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/(?P<date>\d{8})/(?P<region>[\w-]+)/(?P<service>[\w-]+)/aws4_request, "
    r"SignedHeaders=(?P<signed>[\w;-]+), Signature=(?P<signature>[0-9a-f]{64})"
)


class SigningKey:
    """An RSA key the fake identity provider signs with, and its JWK."""

    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwk(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key()))
        return {**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}


def make_token(key: SigningKey, **overrides: Any) -> str:
    """The console's token for a user, as the identity provider issues it to the console's back end.

    An access token of ``launchpad-web`` asked for with the scope ``coa-console``: fifteen minutes, both
    audiences. ``overrides`` replace or (with ``None``) remove claims.
    """
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": [DELEGATED_AUDIENCE, CONSOLE_AUDIENCE],
        "azp": CONSOLE_PARTY,
        "typ": "Bearer",
        "scope": "openid email profile coa-console",
        "sub": "5f0c0f6e-user",
        "email": "analyst@example.com",
        "groups": ["Admin"],
        "iat": now,
        "exp": now + 900,
    }
    return _signed(key, claims, overrides)


def make_mcp_token(key: SigningKey, **overrides: Any) -> str:
    """The ID token of the MCP proxy's client, as a person's own MCP client presents it to the MCP endpoint."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "azp": CLIENT_ID,
        "typ": "ID",
        "sub": "5f0c0f6e-user",
        "email": "analyst@example.com",
        "groups": ["Admin"],
        "iat": now,
        "exp": now + 3600,
    }
    return _signed(key, claims, overrides)


def token_for(path: str, key: SigningKey, **overrides: Any) -> str:
    """The token the caller of ``path`` presents: an MCP client's on the MCP endpoint, the console's elsewhere."""
    return (make_mcp_token if path.startswith("/agentcore/mcp") else make_token)(key, **overrides)


def _signed(key: SigningKey, claims: dict[str, Any], overrides: dict[str, Any]) -> str:
    headers = {"kid": key.kid}
    algorithm = overrides.pop("_alg", "RS256")
    signing_key: Any = overrides.pop("_key", key.private_key)
    if "_kid" in overrides:
        kid = overrides.pop("_kid")
        headers = {"kid": kid} if kid is not None else {}
    for name, value in overrides.items():
        if value is None:
            claims.pop(name, None)
        else:
            claims[name] = value
    return jwt.encode(claims, signing_key, algorithm=algorithm, headers=headers)


def fixed_credentials() -> ReadOnlyCredentials:
    return ReadOnlyCredentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN)


class StaticCredentials:
    def get_frozen_credentials(self) -> ReadOnlyCredentials:
        return fixed_credentials()


def sigv4_problem(request: web.Request, body: bytes) -> str | None:
    """Recompute the request's SigV4 signature with the known secret; return what is wrong, or ``None``."""
    match = _AUTH_RE.fullmatch(request.headers.get("Authorization", ""))
    if match is None:
        return "Authorization is not a SigV4 header"
    if match["key"] != ACCESS_KEY or match["region"] != REGION or match["service"] != "bedrock-agentcore":
        return "wrong credential scope"
    if request.headers.get("X-Amz-Security-Token") != SESSION_TOKEN:
        return "missing session token"
    signed = match["signed"].split(";")
    for required in ("host", "x-amz-date", "x-amz-security-token", FORWARDED_TOKEN_HEADER.lower()):
        if required not in signed:
            return f"{required} is not a signed header"
    rebuilt = AWSRequest(
        method=request.method,
        url=f"http://{request.headers['Host']}{request.raw_path}",
        data=body,
        headers={name: request.headers[name] for name in signed if name != "host"},
    )
    rebuilt.context["timestamp"] = request.headers["X-Amz-Date"]
    auth = SigV4Auth(Credentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN), "bedrock-agentcore", REGION)
    expected = auth.signature(auth.string_to_sign(rebuilt, auth.canonical_request(rebuilt)), rebuilt)
    return None if expected == match["signature"] else "signature mismatch"


@dataclass
class Recorded:
    method: str
    raw_path: str
    headers: dict[str, list[str]]
    body: bytes

    def header(self, name: str) -> str | None:
        values = self.headers.get(name.lower())
        return values[0] if values else None


def _record(request: web.Request, body: bytes) -> Recorded:
    headers: dict[str, list[str]] = {}
    for name, value in request.headers.items():
        headers.setdefault(name.lower(), []).append(value)
    return Recorded(request.method, request.raw_path, headers, body)


@dataclass
class FakeAgentCore:
    """The AgentCore data plane: checks the signature shape, then streams what the request body asks for."""

    requests: list[Recorded] = field(default_factory=list)
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    first_chunk_sent: asyncio.Event = field(default_factory=asyncio.Event)
    client_gone: asyncio.Event = field(default_factory=asyncio.Event)
    conflicts: dict[bytes, int] = field(default_factory=dict)  # retryable conflicts served, by request body
    scripted: dict[bytes, int] = field(default_factory=dict)  # calls seen of a scripted request, by request body
    # A test's own platform: called for every signed, well-addressed invocation; what it returns is the answer,
    # ``None`` leaves the request to the modes below.
    platform: Callable[[web.Request, bytes], Awaitable[web.StreamResponse | None]] | None = None
    server: TestServer | None = None

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return str(self.server.make_url("")).rstrip("/")

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.close()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        self.requests.append(_record(request, body))
        problem = sigv4_problem(request, body)
        if problem is not None:
            return web.json_response(
                {"message": f"{problem}; caller arn:aws-cn:sts::{ACCOUNT}:assumed-role/entry-task/x"},
                status=403,
                headers={"x-amzn-ErrorType": "InvalidSignatureException", "x-amzn-RequestId": "aws-req-denied"},
            )
        if not re.fullmatch(r"/runtimes/arn%3Aaws-cn%3A[^/?]+/invocations\?qualifier=DEFAULT", request.raw_path):
            return web.json_response({"message": "Invalid api path"}, status=404)

        try:
            mode = json.loads(body or b"{}").get("mode", "echo")
        except (ValueError, AttributeError):
            mode = "echo"
        common = {
            "x-amzn-RequestId": "aws-req-" + uuid.uuid4().hex[:8],
            "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": request.headers.get(
                "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id", "generated-session-id-0123456789abcdef"
            ),
        }
        if self.platform is not None:
            answer = await self.platform(request, body)
            if answer is not None:
                return answer
        if mode == "script":
            # One behaviour per call of this request body, in order (the last one for every call after it).
            # Besides the modes below: what AgentCore does while it replaces a session's environment -
            #   "empty": the answer has begun (200, an event stream) and ends without a byte;
            #   "breaks": the same, but the connection breaks off instead of ending;
            #   "no-runtime": 424, "Received error (502) from runtime";
            #   "conflict": the retryable conflict, once.
            asked = json.loads(body)
            seen = self.scripted.get(body, 0)
            self.scripted[body] = seen + 1
            mode = asked["steps"][min(seen, len(asked["steps"]) - 1)]
            if mode in ("empty", "breaks"):
                response = web.StreamResponse(headers={**common, "Content-Type": "text/event-stream"})
                await response.prepare(request)
                if mode == "breaks":
                    assert request.transport is not None
                    request.transport.close()
                    return response
                await response.write_eof()
                return response
            if mode == "no-runtime":
                return web.json_response(
                    {
                        "message": "Received error (502) from runtime. "
                        "Please check your CloudWatch logs for more information."
                    },
                    status=424,
                    headers={**common, "x-amzn-ErrorType": "RuntimeClientError:http://internal.amazon.com/coral/"},
                )
            if mode == "conflict":
                return web.json_response(
                    {"message": "Session operation in progress, please retry"},
                    status=409,
                    headers={
                        **common,
                        "x-amzn-ErrorType": "RetryableConflictException:http://internal.amazon.com/coral/",
                    },
                )
            # What AgentCore answers for a runtime of the MCP protocol (protocol versions up to 2025-11-25):
            # its own errors as JSON-RPC errors in a 200 that is NOT an event stream.
            #   "mcp-no-runtime": RuntimeClientError (the 424 above);
            #   "mcp-conflict": the retryable conflict; "mcp-plain-conflict": the other one, same code;
            #   "mcp-tool-error": RuntimeClientError with the documented generic message;
            #   "mcp-internal": any other error of the service.
            jsonrpc_errors = {
                "mcp-no-runtime": (
                    -32010,
                    "Received error (502) from runtime. Please check your CloudWatch logs for more information.",
                ),
                "mcp-conflict": (-32005, "Session operation in progress, please retry"),
                "mcp-plain-conflict": (-32005, "Resource conflict - Resource already exists"),
                "mcp-tool-error": (
                    -32010,
                    "Tool execution error - Please check your CloudWatch logs for more information",
                ),
                "mcp-internal": (-32603, f"Internal error for account {ACCOUNT}"),
            }
            if mode in jsonrpc_errors:
                code, message = jsonrpc_errors[mode]
                return web.json_response(
                    {"jsonrpc": "2.0", "id": asked.get("id"), "error": {"code": code, "message": message}},
                    headers=common,
                )
            if mode == "runtime-500":
                # The same 424 when the runtime's own code answered 500: the call ran.
                return web.json_response(
                    {
                        "message": "Received error (500) from runtime. "
                        "Please check your CloudWatch logs for more information."
                    },
                    status=424,
                    headers={**common, "x-amzn-ErrorType": "RuntimeClientError:http://internal.amazon.com/coral/"},
                )
            if mode == "big-json":
                # A JSON answer of the runtime itself, larger than anything the entry looks into.
                return web.json_response(
                    {"jsonrpc": "2.0", "id": asked.get("id"), "result": {"text": "x" * 6000}}, headers=common
                )
        if mode == "aws-error":
            return web.json_response(
                {"message": f"User: arn:aws-cn:sts::{ACCOUNT}:assumed-role/entry-task/x is not authorized"},
                status=403,
                headers={**common, "x-amzn-ErrorType": "AccessDeniedException:http://internal/"},
            )
        if mode == "bare-forbidden":
            # A refusal without the AWS error-type header (for example from a layer in front of the service).
            return web.json_response(
                {"message": f"User: arn:aws-cn:sts::{ACCOUNT}:assumed-role/entry-task/x is not authorized"},
                status=403,
                headers=common,
            )
        if mode in ("conflict", "plain-conflict"):
            # "conflict": AgentCore's retryable conflict for the first ``times`` calls of this request body,
            # then whatever ``then`` asks for. "plain-conflict": the other 409, which is not retryable.
            asked = json.loads(body)
            seen = self.conflicts.get(body, 0)
            if mode == "plain-conflict" or seen < int(asked.get("times", 1)):
                self.conflicts[body] = seen + 1
                kind = "RetryableConflictException" if mode == "conflict" else "ConflictException"
                return web.json_response(
                    {"message": "Session operation in progress, please retry"},
                    status=409,
                    headers={**common, "x-amzn-ErrorType": f"{kind}:http://internal.amazon.com/coral/"},
                )
            mode = asked.get("then", "echo")
        if mode == "throttle":
            return web.json_response(
                {"message": f"Rate exceeded for account {ACCOUNT}"},
                status=429,
                headers={**common, "x-amzn-ErrorType": "ThrottlingException"},
            )
        if mode in ("leaky-404", "leaky-500"):
            # Service-side failures that do not carry the AWS error-type header.
            return web.json_response(
                {"message": f"arn:aws-cn:iam::{ACCOUNT}:role/entry-task cannot find the runtime"},
                status=int(mode[-3:]),
                headers=common,
            )
        if mode == "accepted":
            # What a notification gets: accepted, and no body at all (not an event stream).
            return web.Response(status=202, headers=common)
        if mode == "never":
            await asyncio.sleep(3600)  # accepted, and then not a byte of an answer
        if mode == "redirect":
            return web.Response(status=307, headers={**common, "Location": "https://elsewhere.example/steal"})
        if mode == "runtime-error":
            return web.json_response({"error": "ValidationError", "statusCode": 400}, status=400, headers=common)
        if mode == "json":
            headers = dict(common)
            if "Mcp-Session-Id" in request.headers:
                headers["Mcp-Session-Id"] = request.headers["Mcp-Session-Id"]
            return web.json_response({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}, headers=headers)

        with contextlib.suppress(ValueError, AttributeError, TypeError):
            # A new environment has to start before the runtime says anything: no headers until then.
            await asyncio.sleep(float(json.loads(body or b"{}").get("starts_after_seconds", 0)))
        response = web.StreamResponse(headers={**common, "Content-Type": "text/event-stream"})
        await response.prepare(request)
        echo = {
            "forwardedToken": request.headers.get(FORWARDED_TOKEN_HEADER),
            "authorizationScheme": request.headers.get("Authorization", "").split(" ", 1)[0],
            "session": request.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"),
            "payload": body.decode(),
        }
        await response.write(b"data: " + json.dumps(echo).encode() + b"\n\n")
        self.first_chunk_sent.set()
        if mode == "gated":
            # The rest is sent only after the test has seen the first event arrive through the entry.
            await self.gate.wait()
            await response.write(b'data: {"type": "token", "text": "second"}\n\n')
            await response.write(b'data: {"type": "done"}\n\n')
        elif mode == "flood":
            # Far more than socket buffers hold: a client that does not read blocks the relay.
            for _ in range(256):
                await response.write(b"data: " + b"x" * 65536 + b"\n\n")
            await response.write(b'data: {"type": "done"}\n\n')
        elif mode == "silent":
            # One more event, then nothing for a long time: what a stalled runtime looks like to the entry.
            await response.write(b'data: {"type": "token", "text": "partial')
            await asyncio.sleep(3600)
        elif mode == "hang":
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.client_gone.set()
                raise
        elif mode == "cut":
            assert request.transport is not None
            request.transport.close()
            return response
        await response.write_eof()
        return response


@dataclass
class FakeUpstream:
    """Echoing HTTP server used as the private API and as the identity provider."""

    jwks: dict[str, Any] | None = None
    jwks_status: int = 200
    requests: list[Recorded] = field(default_factory=list)
    jwks_fetches: int = 0
    # The identity provider's word on a token (its userinfo endpoint): 200 good, 401 not; anything else is no answer.
    userinfo_status: int = 200
    userinfo_requests: list[Recorded] = field(default_factory=list)
    # Where a provider that is not the bundled one publishes its keys and answers for a token (exact paths).
    other_jwks_path: str = "/keys"
    other_userinfo_path: str = "/connect/userinfo"
    server: TestServer | None = None

    async def start(self) -> str:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return str(self.server.make_url("")).rstrip("/")

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.close()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        path = request.raw_path.partition("?")[0]
        if path.endswith("/protocol/openid-connect/certs") or path == self.other_jwks_path:
            self.jwks_fetches += 1
            if self.jwks_status != 200:
                return web.Response(status=self.jwks_status)
            return web.json_response(self.jwks)
        ours = path.endswith("/protocol/openid-connect/userinfo") or path == self.other_userinfo_path
        if ours and request.headers.get("Accept") == "application/json":
            # The entry's own question (a browser's userinfo call is forwarded like any other and recorded below).
            self.userinfo_requests.append(_record(request, body))
            if self.userinfo_status != 200:
                return web.json_response({"error": "invalid_token"}, status=self.userinfo_status)
            return web.json_response({"sub": "5f0c0f6e-user"})
        self.requests.append(_record(request, body))
        if path.endswith("/redirect"):
            response = web.Response(
                status=302, headers={"Location": "https://203.0.113.10:8443/authenticate/?code=abc"}
            )
            response.headers.add("Set-Cookie", "AUTH_SESSION_ID=one; Path=/idp/realms/platform/; Secure; HttpOnly")
            response.headers.add("Set-Cookie", "KC_RESTART=two; Path=/idp/realms/platform/; Secure; HttpOnly")
            return response
        if path.endswith("/slow"):
            await asyncio.sleep(3600)
        if path.endswith("/gzip"):
            import gzip

            return web.Response(
                body=gzip.compress(b'{"compressed": true}'),
                headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
            )
        return web.json_response(
            {"path": request.raw_path, "method": request.method, "bodyBytes": len(body)},
            headers={
                "Access-Control-Allow-Origin": "*",
                "X-Upstream": "yes",
                "Server": "Keycloak/26 (internal)",
                "X-Powered-By": "Quarkus",
            },
        )
