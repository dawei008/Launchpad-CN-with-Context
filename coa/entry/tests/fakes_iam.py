"""Fakes for the IAM-authenticated API: the authorizer Lambda and an API Gateway that verifies what it receives.

Both verify the SigV4 signature with an implementation written here from the SigV4 specification - not with
botocore, which is what the entry signs with - so a signature the entry gets wrong is not confirmed by the same
code. The API fake then does what the real chain does next: it builds the Lambda proxy event API Gateway would
build (with its own, independent route matching) and runs the real wrapper of the backend half,
``coa_common.api_auth_wrapper.handler``, in front of an echoing handler. A request the wrapper would refuse is
refused here.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from unittest import mock
from urllib.parse import parse_qsl, quote, unquote

from aiohttp import web
from aiohttp.test_utils import TestServer

from .fakes import ACCESS_KEY, REGION, SECRET_KEY, SESSION_TOKEN

ACCOUNT = "111122223333"
PARTITION = "aws-cn"
API_ID = "a1b2c3d4e5"
STAGE = "prod"
API_HOST = f"{API_ID}.execute-api.{REGION}.amazonaws.com.cn"
AUTHORIZER_ARN = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function:coa-dev-authorizer"
ENTRY_ROLE_ARN = f"arn:{PARTITION}:iam::{ACCOUNT}:role/coa-dev-entry-task"
ENTRY_ROLE_ID = "AROAEXAMPLEENTRYROLE"
ENTRY_CALLER_ARN = f"arn:{PARTITION}:sts::{ACCOUNT}:assumed-role/coa-dev-entry-task/0123456789abcdef"

_AUTH_RE = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/(?P<date>\d{8})/(?P<region>[^/]+)/(?P<service>[^/]+)/aws4_request, "
    r"SignedHeaders=(?P<signed>[^,]+), Signature=(?P<signature>[0-9a-f]{64})"
)


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def independent_sigv4_problem(request: web.Request, body: bytes, *, service: str) -> str | None:
    """Verify the request's SigV4 signature from the specification; return what is wrong, or ``None``.

    "Create a canonical request" (AWS General Reference): method; the URI-encoded path, each segment encoded
    twice for every service but S3; the query parameters sorted by name, name and value each URI-encoded once;
    the signed headers lower-cased with trimmed values; their names; the SHA-256 of the body.
    """
    match = _AUTH_RE.fullmatch(request.headers.get("Authorization", ""))
    if match is None:
        return "Authorization is not a SigV4 header"
    if (match["key"], match["region"], match["service"]) != (ACCESS_KEY, REGION, service):
        return f"wrong credential scope: {match['key']}/{match['region']}/{match['service']}"
    if request.headers.get("X-Amz-Security-Token") != SESSION_TOKEN:
        return "missing or wrong session token"
    timestamp = request.headers.get("X-Amz-Date", "")
    if not re.fullmatch(r"\d{8}T\d{6}Z", timestamp) or timestamp[:8] != match["date"]:
        return "bad X-Amz-Date"
    signed = match["signed"].split(";")
    if signed != sorted(signed):
        return "signed headers are not sorted"
    for required in ("host", "x-amz-date", "x-amz-security-token"):
        if required not in signed:
            return f"{required} is not signed"

    raw_path, _, raw_query = request.raw_path.partition("?")
    canonical_uri = quote(raw_path, safe="/-_.~")  # the wire path, encoded once more
    pairs = []
    for pair in raw_query.split("&") if raw_query else []:
        name, _, value = pair.partition("=")
        pairs.append((quote(unquote(name), safe="-_.~"), quote(unquote(value), safe="-_.~")))
    canonical_query = "&".join(f"{name}={value}" for name, value in sorted(pairs))
    canonical_headers = ""
    for name in signed:
        values = request.headers.getall(name, [])
        if len(values) != 1:
            return f"signed header {name} occurs {len(values)} times"
        canonical_headers += f"{name}:{' '.join(values[0].split())}\n"
    canonical_request = "\n".join(
        [
            request.method,
            canonical_uri,
            canonical_query,
            canonical_headers,
            ";".join(signed),
            hashlib.sha256(body).hexdigest(),
        ]
    )
    scope = f"{match['date']}/{REGION}/{service}/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", timestamp, scope, hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()]
    )
    key = _hmac(
        _hmac(_hmac(_hmac(("AWS4" + SECRET_KEY).encode("utf-8"), match["date"]), REGION), service), "aws4_request"
    )
    expected = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return None if hmac.compare_digest(expected, match["signature"]) else "signature mismatch"


def allow(event: dict[str, Any], **context: str) -> dict[str, Any]:
    """An allow as the stock authorizer returns it."""
    return {
        "principalId": context.get("userId", "alice@example.com"),
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{"Action": "execute-api:Invoke", "Effect": "Allow", "Resource": event["methodArn"]}],
        },
        "context": {
            "userId": "alice@example.com",
            "sub": "sub-alice",
            "email": "alice@example.com",
            "groups": "analysts,stewards",
            "globalRoles": "",
            "tokenType": "jwt",
            **context,
        },
    }


def deny(event: dict[str, Any]) -> dict[str, Any]:
    """A deny as the stock authorizer returns it."""
    return {
        "principalId": "unauthorized",
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{"Action": "execute-api:Invoke", "Effect": "Deny", "Resource": event["methodArn"]}],
        },
    }


def by_token(event: dict[str, Any]) -> dict[str, Any]:
    """Default behaviour: ``Bearer alice`` and ``Bearer bob`` are users; anything else is denied."""
    token = event["headers"].get("Authorization", "")
    if token == "Bearer alice":
        return allow(event)
    if token == "Bearer bob":
        return allow(event, userId="bob@example.com", sub="sub-bob", email="bob@example.com", groups="")
    return deny(event)


@dataclass
class FakeAuthorizerLambda:
    """The Lambda service, holding one function: the authorizer."""

    decide: Callable[[dict[str, Any]], Any] = by_token
    events: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    function_error: bool = False
    status: int = 200
    raw_payload: bytes | None = None
    # Deliver the answer in pieces of these sizes (the rest last), ``piece_delay`` seconds apart, as a network
    # does with anything larger than a TLS record. ``chunked``: without a Content-Length.
    pieces: tuple[int, ...] = ()
    piece_delay: float = 0.02
    chunked: bool = False
    delay_seconds: float = 0.0  # how long the function takes to answer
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
        answer = await self._answer(request)
        if not self.pieces or answer.status != 200:
            return answer
        payload = answer.body
        assert isinstance(payload, bytes)
        headers = {"Content-Type": "application/json"}
        if "X-Amz-Function-Error" in answer.headers:
            headers["X-Amz-Function-Error"] = answer.headers["X-Amz-Function-Error"]
        if not self.chunked:
            headers["Content-Length"] = str(len(payload))
        response = web.StreamResponse(headers=headers)
        await response.prepare(request)
        start = 0
        for size in (*self.pieces, len(payload)):
            if start >= len(payload):
                break
            await response.write(payload[start : start + size])
            start += size
            await asyncio.sleep(self.piece_delay)
        await response.write_eof()
        return response

    async def _answer(self, request: web.Request) -> web.Response:
        body = await request.read()
        problem = independent_sigv4_problem(request, body, service="lambda")
        expected_path = f"/2015-03-31/functions/{quote(AUTHORIZER_ARN, safe='')}/invocations"
        if problem is None and (request.method, request.raw_path) != ("POST", expected_path):
            problem = f"not an Invoke of the authorizer: {request.method} {request.raw_path}"
        if problem is None and request.headers.get("X-Amz-Invocation-Type") != "RequestResponse":
            problem = "not a RequestResponse invocation"
        if problem is not None:
            self.problems.append(problem)
            return web.json_response({"Message": problem}, status=403)
        event = json.loads(body)
        self.events.append(event)
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.status != 200:
            return web.json_response({"Message": "Rate exceeded."}, status=self.status)
        if self.raw_payload is not None:
            return web.Response(body=self.raw_payload, content_type="application/json")
        if self.function_error:
            return web.json_response(
                {"errorMessage": f"boom while handling {event['headers']['Authorization']}", "errorType": "KeyError"},
                headers={"X-Amz-Function-Error": "Unhandled"},
            )
        return web.json_response(self.decide(event))


def _echo_handler(event: dict[str, Any], _context: object) -> dict[str, Any]:
    """Stands in for a stock handler: reports the event it was given."""
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json", "X-Handler": "echo"},
        "body": json.dumps(
            {
                "authorizer": event["requestContext"].get("authorizer"),
                "authorization": event["headers"].get("Authorization"),
                "headerNames": sorted(event["headers"]),
                "httpMethod": event["httpMethod"],
                "resource": event["resource"],
                "pathParameters": event["pathParameters"],
                "queryStringParameters": event["queryStringParameters"],
                "path": event["path"],
                "body": event["body"],
            }
        ),
    }


_TARGET_MODULE = "coa_entry_test_echo_target"
sys.modules.setdefault(_TARGET_MODULE, types.ModuleType(_TARGET_MODULE)).handler = _echo_handler  # type: ignore[attr-defined]

WRAPPER_ENVIRONMENT = {
    "COA_API_AUTH_MODE": "entry-iam",
    "COA_API_AUTH_TARGET_HANDLER": f"{_TARGET_MODULE}.handler",
    "COA_API_AUTH_ENTRY_ROLE_ARN": ENTRY_ROLE_ARN,
    "COA_API_AUTH_ENTRY_ROLE_ID": ENTRY_ROLE_ID,
}


def _gateway_match(templates: list[str], path: str) -> tuple[str, dict[str, str]] | None:
    """API Gateway's dispatch, written independently of the entry's matcher: most literal segments first."""
    segments = path.split("/")
    best: tuple[int, str, dict[str, str]] | None = None
    for template in templates:
        parts = template.split("/")
        if len(parts) != len(segments):
            continue
        parameters: dict[str, str] = {}
        literal = 0
        for position, (part, segment) in enumerate(zip(parts, segments, strict=True)):
            if part.startswith("{"):
                if not segment:
                    break
                parameters[part[1:-1]] = segment
            elif part != segment:
                break
            else:
                # An earlier literal outweighs any number of later ones.
                literal += 1 << (len(parts) - position)
        else:
            if best is None or literal > best[0]:
                best = (literal, template, parameters)
    return (best[1], best[2]) if best else None


@dataclass
class FakeIamApi:
    """A private REST API whose methods are AWS_IAM, with the backend half's wrapper in front of each handler."""

    routes: list[tuple[str, str]]
    requests: list[Any] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    server: TestServer | None = None
    caller_arn: str = ENTRY_CALLER_ARN
    delay_seconds: float = 0.0  # how long the integration takes
    in_flight: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> str:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return str(self.server.make_url("")).rstrip("/")

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.close()

    async def _handle(self, request: web.Request) -> web.Response:
        from .fakes import _record

        body = await request.read()
        self.requests.append(_record(request, body))
        problem = independent_sigv4_problem(request, body, service="execute-api")
        if problem is None and request.headers.get("Host") != API_HOST:
            problem = f"not built for the API's own host name: Host is {request.headers.get('Host')}"
        if problem is None and "x-apigw-api-id" in request.headers:
            problem = "x-apigw-api-id sent although the API is addressed by its own host name"
        if problem is not None:
            self.problems.append(problem)
            return web.json_response({"message": "Missing Authentication Token"}, status=403)
        raw_path, _, raw_query = request.raw_path.partition("?")
        if not raw_path.startswith(f"/{STAGE}/"):
            return web.json_response({"message": "Forbidden"}, status=403)
        path = raw_path[len(STAGE) + 1 :]
        templates = sorted({resource for method, resource in self.routes if method == request.method})
        matched = _gateway_match(templates, path)
        if matched is None:
            return web.json_response({"message": "Missing Authentication Token"}, status=403)
        resource, parameters = matched
        if request.method == "OPTIONS" or (request.method, resource) == ("GET", "/health"):
            return web.json_response({"status": "ok", "mock": True})  # mock integration: no Lambda
        headers = {name: request.headers[name] for name in request.headers if name.lower() != "authorization"}
        event = {
            "resource": resource,
            "path": path,
            "httpMethod": request.method,
            "headers": headers,
            "multiValueHeaders": {name: request.headers.getall(name) for name in headers},
            "queryStringParameters": dict(parse_qsl(raw_query, keep_blank_values=True)) or None,
            "pathParameters": parameters or None,
            "stageVariables": None,
            "requestContext": {
                "apiId": API_ID,
                "stage": STAGE,
                "resourcePath": resource,
                "httpMethod": request.method,
                "identity": {
                    "userArn": self.caller_arn,
                    "caller": f"{ENTRY_ROLE_ID}:0123456789abcdef",
                    "accountId": ACCOUNT,
                    "sourceIp": "10.0.3.9",
                },
            },
            "body": body.decode("utf-8") if body else None,
            "isBase64Encoded": False,
        }
        self.events.append(event)
        self.in_flight.set()
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        from coa_common import api_auth_wrapper

        with mock.patch.dict(os.environ, WRAPPER_ENVIRONMENT):
            answer = api_auth_wrapper.handler(event, None)
        return web.Response(
            status=answer["statusCode"], body=answer.get("body") or "", headers=answer.get("headers") or {}
        )
