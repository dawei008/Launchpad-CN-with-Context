#!/usr/bin/env python3
"""What stands in for AWS on the sealed path, for `delegation.py` and the walks that
borrow its runtime and gateway.

A person's COA token reaches COA only through the gateway's interceptor
(`launchpad/docs/cn/interfaces/coa-delegation.md`; contract amendment 18 in
`launchpad/docs/cn/interfaces/policy-principal-contracts.md`): the hub seals it into the
principal token with the gateway's seal key, and the function opens it. The key and the
gateway bundle that names it are objects of the artifacts bucket, and the hub seals only
once its ledger says the interceptor is attached — which the attach command writes after
it has read the gateway back. So the local environment needs the three AWS services that
command and the two readers of the bucket talk to, and the one it asks about the gateway's
logs. Each is a loopback endpoint the product's
own boto3 clients reach through botocore's `AWS_ENDPOINT_URL_<SERVICE>` variables:

    S3                         one bucket in memory: put (with `If-None-Match: *` and
                               `If-Match`, as the bundle writer and the key maker use them),
                               get, head, list, list versions, delete
    IAM                        `PutRolePolicy` — the gateway role's grant to invoke the function
    AgentCore control plane    `ListGateways`, `GetGateway`, `UpdateGateway` for ONE gateway.
                               An update REPLACES the configuration: a field the request does
                               not carry is gone at the next read, so the attach command's
                               read-back means here what it means on a real gateway
    CloudWatch Logs            `DescribeDeliverySources`, `DescribeDeliveries` — whether
                               AgentCore delivers the gateway's application logs, which the
                               attach command, its check and the gateway's page ask
                               (`deliveries`: none unless a walk puts one there)

Nothing is decided here: who may seal, what the bundle says and whether the gateway carries
the interceptor are the product's writes, read back by the product. What is NOT stood in for:
the bucket policy (who may read the key prefix), IAM's evaluation of the grant, the Lambda
service, and the time a real gateway takes to become READY again.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
import time
import urllib.parse
import uuid
from typing import Any
from xml.sax.saxutils import escape


def _serve(handler: type[http.server.BaseHTTPRequestHandler]) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _endpoint(server: http.server.ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # botocore sends `Expect: 100-continue` with a body

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def answer(self, status: int, payload: bytes = b"", content_type: str = "application/xml",
               **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("x-amzn-RequestId", uuid.uuid4().hex)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:
        pass


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))


class Aws:
    """The four endpoints, and what they hold. `gateway` is the live gateway as the control
    plane reports it; `objects` the bucket; `role_policies` the inline policies written."""

    def __init__(self, *, account: str, region: str, bucket: str, gateway_id: str,
                 gateway_name: str, gateway_role: str) -> None:
        self.bucket = bucket
        self.objects: dict[str, dict[str, Any]] = {}
        self.role_policies: dict[tuple[str, str], dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []  # every UpdateGateway request, as sent
        # CloudWatch Logs deliveries, as `(source, delivery)` pairs of the two list answers
        self.deliveries: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.gateway: dict[str, Any] = {
            "gatewayId": gateway_id, "name": gateway_name, "status": "READY",
            "gatewayArn": f"arn:aws-cn:bedrock-agentcore:{region}:{account}:gateway/{gateway_id}",
            "gatewayUrl": "", "roleArn": gateway_role, "protocolType": "MCP",
            "authorizerType": "AWS_IAM", "description": "the local end-to-end gateway",
        }
        self._lock = threading.Lock()
        self._servers = [_serve(self._s3()), _serve(self._iam()), _serve(self._control()),
                         _serve(self._logs())]
        self.s3_endpoint, self.iam_endpoint, self.control_endpoint, self.logs_endpoint = (
            _endpoint(server) for server in self._servers)

    def env(self) -> dict[str, str]:
        """What points a process's boto3 clients here."""
        return {"AWS_ENDPOINT_URL_S3": self.s3_endpoint, "AWS_ENDPOINT_URL_IAM": self.iam_endpoint,
                "AWS_ENDPOINT_URL_BEDROCK_AGENTCORE_CONTROL": self.control_endpoint,
                "AWS_ENDPOINT_URL_CLOUDWATCH_LOGS": self.logs_endpoint}

    def interceptor(self) -> str | None:
        """The function the live gateway invokes on a request, or None. A gateway whose role
        was not granted the invocation would answer every call with an error; here that is
        a setup fault, so it is raised."""
        with self._lock:
            entries = list(self.gateway.get("interceptorConfigurations") or [])
            granted = [statement.get("Resource") for policy in self.role_policies.values()
                       for statement in policy.get("Statement") or []
                       if statement.get("Action") == "lambda:InvokeFunction"]
        if not entries:
            return None
        function = str(((entries[0].get("interceptor") or {}).get("lambda") or {}).get("arn"))
        if function not in granted:
            raise RuntimeError("the gateway's role holds no grant to invoke " + function)
        return function

    def object(self, key: str) -> bytes | None:
        with self._lock:
            held = self.objects.get(key)
        return held["body"] if held else None

    # ── S3 ────────────────────────────────────────────────────────────────────────

    def _s3(self) -> type[_Handler]:
        aws = self

        def error(handler: _Handler, status: int, code: str) -> None:
            handler.answer(status, f"<Error><Code>{code}</Code><Message>{code}</Message>"
                                   "</Error>".encode())

        class S3(_Handler):
            def where(self) -> tuple[str, str, dict[str, list[str]]]:
                parsed = urllib.parse.urlsplit(self.path)
                bucket, _, key = urllib.parse.unquote(parsed.path).lstrip("/").partition("/")
                return bucket, key, urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

            def do_PUT(self) -> None:  # noqa: N802
                bucket, key, _query = self.where()
                body = self.body()
                if bucket != aws.bucket or not key or "x-amz-copy-source" in self.headers \
                        or "aws-chunked" in str(self.headers.get("Content-Encoding")):
                    return error(self, 501, "NotImplemented")
                with aws._lock:
                    held = aws.objects.get(key)
                    if self.headers.get("If-None-Match") == "*" and held is not None:
                        return error(self, 412, "PreconditionFailed")
                    wanted = self.headers.get("If-Match")
                    if wanted is not None and (held is None or held["etag"] != wanted):
                        return error(self, 412, "PreconditionFailed")
                    etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 — an ETag
                    aws.objects[key] = {"body": body, "etag": etag, "at": time.time(),
                                        "version": uuid.uuid4().hex}
                self.answer(200, ETag=etag)

            def do_GET(self) -> None:  # noqa: N802
                bucket, key, query = self.where()
                if bucket != aws.bucket:
                    return error(self, 404, "NoSuchBucket")
                if key:
                    with aws._lock:
                        held = aws.objects.get(key)
                    if held is None:
                        return error(self, 404, "NoSuchKey")
                    return self.answer(200, held["body"], "application/octet-stream",
                                       ETag=held["etag"], Last_Modified=time.strftime(
                                           "%a, %d %b %Y %H:%M:%S GMT", time.gmtime(held["at"])))
                prefix = (query.get("prefix") or [""])[0]
                with aws._lock:
                    found = sorted((name, held) for name, held in aws.objects.items()
                                   if name.startswith(prefix))
                if "versions" in query:
                    items = "".join(
                        f"<Version><Key>{escape(name)}</Key><VersionId>{held['version']}"
                        f"</VersionId><IsLatest>true</IsLatest><LastModified>"
                        f"{_stamp(held['at'])}</LastModified><ETag>{escape(held['etag'])}</ETag>"
                        f"<Size>{len(held['body'])}</Size></Version>" for name, held in found)
                    return self.answer(200, (
                        f"<ListVersionsResult><Name>{bucket}</Name><Prefix>{escape(prefix)}"
                        f"</Prefix><IsTruncated>false</IsTruncated>{items}"
                        "</ListVersionsResult>").encode())
                items = "".join(
                    f"<Contents><Key>{escape(name)}</Key><LastModified>{_stamp(held['at'])}"
                    f"</LastModified><ETag>{escape(held['etag'])}</ETag><Size>"
                    f"{len(held['body'])}</Size></Contents>" for name, held in found)
                self.answer(200, (
                    f"<ListBucketResult><Name>{bucket}</Name><Prefix>{escape(prefix)}</Prefix>"
                    f"<KeyCount>{len(found)}</KeyCount><IsTruncated>false</IsTruncated>{items}"
                    "</ListBucketResult>").encode())

            def do_HEAD(self) -> None:  # noqa: N802
                bucket, key, _query = self.where()
                with aws._lock:
                    held = aws.objects.get(key) if bucket == aws.bucket else None
                if held is None:
                    return self.answer(404)
                self.answer(200, held["body"], "application/octet-stream", ETag=held["etag"])

            def do_DELETE(self) -> None:  # noqa: N802
                bucket, key, query = self.where()
                version = (query.get("versionId") or [None])[0]
                with aws._lock:
                    held = aws.objects.get(key) if bucket == aws.bucket else None
                    if held is not None and version in (None, held["version"]):
                        del aws.objects[key]
                self.answer(204)

        return S3

    # ── IAM ───────────────────────────────────────────────────────────────────────

    def _iam(self) -> type[_Handler]:
        aws = self

        class Iam(_Handler):
            def do_POST(self) -> None:  # noqa: N802
                form = {name: values[0] for name, values in urllib.parse.parse_qs(
                    self.body().decode()).items()}
                if form.get("Action") != "PutRolePolicy":
                    return self.answer(400, (
                        "<ErrorResponse><Error><Type>Sender</Type><Code>InvalidAction</Code>"
                        "<Message>not stood in for</Message></Error></ErrorResponse>").encode(),
                        "text/xml")
                with aws._lock:
                    aws.role_policies[(form["RoleName"], form["PolicyName"])] = json.loads(
                        form["PolicyDocument"])
                self.answer(200, (
                    "<PutRolePolicyResponse><ResponseMetadata><RequestId>local</RequestId>"
                    "</ResponseMetadata></PutRolePolicyResponse>").encode(), "text/xml")

        return Iam

    # ── CloudWatch Logs ───────────────────────────────────────────────────────────

    def _logs(self) -> type[_Handler]:
        aws = self

        class Logs(_Handler):
            def do_POST(self) -> None:  # noqa: N802
                self.body()
                operation = str(self.headers.get("X-Amz-Target") or "").rpartition(".")[2]
                with aws._lock:
                    held = list(aws.deliveries)
                answers = {
                    "DescribeDeliverySources": {"deliverySources": [s for s, _ in held]},
                    "DescribeDeliveries": {"deliveries": [d for _, d in held]}}
                if operation not in answers:
                    return self.answer(400, json.dumps({
                        "__type": "UnknownOperationException",
                        "message": "not stood in for"}).encode(), "application/x-amz-json-1.1")
                self.answer(200, json.dumps(answers[operation]).encode(),
                            "application/x-amz-json-1.1")

        return Logs

    # ── the AgentCore control plane ───────────────────────────────────────────────

    def _control(self) -> type[_Handler]:
        aws = self

        class Control(_Handler):
            def json(self, status: int, document: dict[str, Any], **headers: str) -> None:
                self.answer(status, json.dumps(document).encode(), "application/json", **headers)

            def named(self) -> bool:
                parts = [part for part in urllib.parse.urlsplit(self.path).path.split("/") if part]
                if parts[:1] == ["gateways"] and parts[1:] == [aws.gateway["gatewayId"]]:
                    return True
                self.json(404, {"message": "no such gateway"},
                          x_amzn_ErrorType="ResourceNotFoundException")
                return False

            def do_GET(self) -> None:  # noqa: N802
                if urllib.parse.urlsplit(self.path).path.rstrip("/") == "/gateways":
                    with aws._lock:
                        item = {name: aws.gateway[name] for name in (
                            "gatewayId", "name", "status", "protocolType", "authorizerType")}
                    return self.json(200, {"items": [item]})
                if self.named():
                    with aws._lock:
                        self.json(200, dict(aws.gateway))

            def do_PUT(self) -> None:  # noqa: N802
                sent = json.loads(self.body() or b"{}")
                if not self.named():
                    return
                with aws._lock:
                    aws.updates.append(sent)
                    # the whole configuration is what this request says, and nothing else
                    kept = {name: aws.gateway[name] for name in (
                        "gatewayId", "gatewayArn", "gatewayUrl", "status")}
                    aws.gateway = {**kept, **sent}
                    self.json(202, dict(aws.gateway))

        return Control
