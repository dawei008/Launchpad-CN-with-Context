"""Just enough of SSM, Secrets Manager and S3 for the entry process to start against, over plain HTTP on loopback."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from xml.sax.saxutils import escape

from aiohttp import web
from aiohttp.test_utils import TestServer


@dataclass
class FakeAws:
    parameters: dict[str, str] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)
    bucket: str = "site-bucket"
    objects: dict[str, bytes] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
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
        target = request.headers.get("X-Amz-Target", "")
        if not request.headers.get("Authorization", "").startswith("AWS4-HMAC-SHA256"):
            return web.Response(status=403, text="unsigned")
        if target == "AmazonSSM.GetParameters":
            names = json.loads(await request.read())["Names"]
            self.calls.append("ssm:GetParameters")
            body = {
                "Parameters": [
                    {"Name": name, "Type": "String", "Value": self.parameters[name]}
                    for name in names
                    if name in self.parameters
                ],
                "InvalidParameters": [name for name in names if name not in self.parameters],
            }
            return web.Response(text=json.dumps(body), content_type="application/x-amz-json-1.1")
        if target == "secretsmanager.GetSecretValue":
            secret_id = json.loads(await request.read())["SecretId"]
            self.calls.append("secretsmanager:GetSecretValue")
            if secret_id not in self.secrets:
                return web.Response(
                    status=400,
                    text=json.dumps({"__type": "ResourceNotFoundException", "message": "not found"}),
                    content_type="application/x-amz-json-1.1",
                )
            body = {"ARN": secret_id, "Name": "entry-tls", "SecretString": self.secrets[secret_id]}
            return web.Response(text=json.dumps(body), content_type="application/x-amz-json-1.1")
        return self._s3(request)

    def _s3(self, request: web.Request) -> web.StreamResponse:
        parts = request.path.lstrip("/").split("/", 1)
        if parts[0] != self.bucket:
            return web.Response(
                status=404, text="<Error><Code>NoSuchBucket</Code></Error>", content_type="application/xml"
            )
        if len(parts) == 1 or not parts[1]:
            self.calls.append("s3:ListObjectsV2")
            prefix = request.query.get("prefix", "")
            contents = "".join(
                f"<Contents><Key>{escape(key)}</Key><ETag>&quot;{hashlib.md5(body).hexdigest()}&quot;</ETag>"  # noqa: S324
                f"<Size>{len(body)}</Size><LastModified>2026-11-27T00:00:00.000Z</LastModified></Contents>"
                for key, body in sorted(self.objects.items())
                if key.startswith(prefix)
            )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult>'
                f"<Name>{self.bucket}</Name><Prefix>{escape(prefix)}</Prefix><KeyCount>{len(self.objects)}</KeyCount>"
                f"<MaxKeys>1000</MaxKeys><IsTruncated>false</IsTruncated>{contents}</ListBucketResult>"
            )
            return web.Response(text=xml, content_type="application/xml")
        body = self.objects.get(parts[1])
        if body is None:
            return web.Response(
                status=404, text="<Error><Code>NoSuchKey</Code></Error>", content_type="application/xml"
            )
        self.calls.append(f"s3:{request.method}Object")
        headers = {"ETag": f'"{hashlib.md5(body).hexdigest()}"', "Last-Modified": "Fri, 27 Nov 2026 00:00:00 GMT"}  # noqa: S324
        if request.method == "HEAD":
            return web.Response(headers={**headers, "Content-Length": str(len(body))})
        return web.Response(body=body, headers=headers)
