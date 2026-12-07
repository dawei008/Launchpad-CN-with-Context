"""The real entry process (``python -m coa_entry``) behind TLS, started from environment variables only.

Everything it talks to is a local fake: SSM, Secrets Manager and S3 (through the SDK's endpoint overrides), the
identity provider's JWKS, the private API and the AgentCore data plane (which recomputes the SigV4 signature).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import ssl
import sys
from pathlib import Path

import aiohttp
import pytest
from coa_entry import FORWARDED_TOKEN_HEADER

from .certs import make_ca_and_leaf
from .fake_aws import FakeAws
from .fakes import (
    ACCESS_KEY,
    CLIENT_ID,
    CONSOLE_AUDIENCE,
    CONSOLE_PARTY,
    ISSUER,
    MCP_ARN,
    REGION,
    SECRET_KEY,
    SERVE_ARN,
    SESSION_TOKEN,
    FakeAgentCore,
    FakeUpstream,
    SigningKey,
    make_mcp_token,
    make_token,
)
from .rawhttp import get, raw_request

SRC = Path(__file__).resolve().parents[1] / "src"
TLS_SECRET = f"arn:aws-cn:secretsmanager:{REGION}:111122223333:secret:coa-dev-entry/tls-AbCdEf"
PREFIX = "/coa/dev/entry"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_until_healthy(session: aiohttp.ClientSession, base: str, process: asyncio.subprocess.Process) -> None:
    for _ in range(100):
        if process.returncode is not None:
            raise AssertionError(f"entry exited early with {process.returncode}")
        try:
            async with session.get(f"{base}/healthz") as response:
                if response.status == 200:
                    return
        except aiohttp.ClientError:
            await asyncio.sleep(0.1)
    raise AssertionError("entry did not become healthy")


async def test_entry_process_end_to_end(tmp_path: Path, signing_key: SigningKey) -> None:
    ca_pem, leaf_pem, leaf_key_pem = make_ca_and_leaf("127.0.0.1")
    api, idp, agentcore = FakeUpstream(), FakeUpstream(jwks={"keys": [signing_key.jwk()]}), FakeAgentCore()
    aws = FakeAws()
    api_url, idp_url, agentcore_url, aws_url = (
        await api.start(),
        await idp.start(),
        await agentcore.start(),
        await aws.start(),
    )
    aws.secrets[TLS_SECRET] = json.dumps({"certificate": leaf_pem, "privateKey": leaf_key_pem})
    aws.parameters = {f"{PREFIX}/ca-certificate": ca_pem}  # phase 1: no backend registered yet
    aws.objects = {}

    port = free_port()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(SRC),
        "PYTHONUNBUFFERED": "1",
        "AWS_REGION": REGION,
        # Made-up static credentials for the fakes; the default credential chain picks them up as it would the
        # task role's in ECS.
        "AWS_ACCESS_KEY_ID": ACCESS_KEY,
        "AWS_SECRET_ACCESS_KEY": SECRET_KEY,
        "AWS_SESSION_TOKEN": SESSION_TOKEN,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "AWS_ENDPOINT_URL_SSM": aws_url,
        "AWS_ENDPOINT_URL_SECRETS_MANAGER": aws_url,
        "AWS_ENDPOINT_URL_S3": aws_url,
        "ENTRY_PUBLIC_ORIGIN": f"https://127.0.0.1:{port}",
        "ENTRY_LISTEN_HOST": "127.0.0.1",
        "ENTRY_LISTEN_PORT": str(port),
        "ENTRY_TLS_SECRET_ARN": TLS_SECRET,
        "ENTRY_SSM_PREFIX": PREFIX,
        "ENTRY_CA_CERTIFICATE_PARAMETER": f"{PREFIX}/ca-certificate",
        "ENTRY_BACKEND_REFRESH_SECONDS": "1",
        "ENTRY_SITE_BUCKET": aws.bucket,
        "ENTRY_SITE_DIR": str(tmp_path / "site"),
        "ENTRY_SITE_REFRESH_SECONDS": "1",
        "ENTRY_IDP_ORIGIN": idp_url,
        "ENTRY_OIDC_ISSUER": ISSUER,
        "ENTRY_OIDC_MCP_AUDIENCES": CLIENT_ID,
        "ENTRY_OIDC_CONSOLE_AUDIENCE": CONSOLE_AUDIENCE,
        "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": CONSOLE_PARTY,
        "ENTRY_OIDC_CONSOLE_ADDRESSES": "127.0.0.1",
        "ENTRY_OIDC_JWKS_URI": f"{idp_url}/idp/realms/platform/protocol/openid-connect/certs",
        "ENTRY_OIDC_USERINFO_URL": f"{idp_url}/idp/realms/platform/protocol/openid-connect/userinfo",
        "ENTRY_AGENTCORE_ENDPOINT": agentcore_url,
        "ENTRY_ALLOW_INSECURE_BACKENDS": "true",  # the fakes speak plain HTTP on loopback
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "coa_entry", env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    trusted = ssl.create_default_context(cadata=ca_pem)
    base = f"https://127.0.0.1:{port}"
    token = make_token(signing_key)
    mcp_token = make_mcp_token(signing_key)
    output = b""
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=trusted)) as session:
            await wait_until_healthy(session, base, process)

            # --- Phase 1: identity provider reachable, nothing else registered -------------------------------
            async with session.get(f"{base}/idp/realms/platform/.well-known/openid-configuration") as response:
                assert response.status == 200
            async with session.get(f"{base}/api/namespaces") as response:
                assert response.status == 503 and "not been registered" in (await response.json())["message"]
            async with session.post(
                f"{base}/agentcore/serve/", json={}, headers={"Authorization": f"Bearer {token}"}
            ) as response:
                assert response.status == 503 and "not been registered" in (await response.json())["message"]
            # The root needs no bucket: it is the entry's own notice from the first request on.
            async with session.get(f"{base}/") as response:
                assert response.status == 200 and "这里是数据服务的入口" in await response.text()
            async with session.get(f"{base}/runtime-config.json") as response:
                assert response.status == 404
            async with session.get(f"{base}/downloads/coa-entry-ca.pem") as response:
                assert (await response.text()).strip() == ca_pem.strip()

            # --- Phase 2 writes the parameters and publishes the public files; the entry picks both up by itself
            aws.parameters.update(
                {
                    f"{PREFIX}/api-invoke-url": f"{api_url}/prod",
                    f"{PREFIX}/serve-runtime-arn": SERVE_ARN,
                    f"{PREFIX}/mcp-runtime-arn": MCP_ARN,
                }
            )
            questions = json.dumps({"questions": [{"question": f"question {n}?"} for n in range(120)]}).encode()
            aws.objects = {
                # A web application's page and script in the bucket: they stay there and are not served.
                "index.html": b"<!doctype html><title>COA</title>",
                "assets/app-1a2b3c.js": b"console.log(1);" * 200,
                "runtime-config.json": b'{"region": "cn-northwest-1"}',
                "questions/ns-1.json": questions,
                "downloads/coa-mcp-proxy-src.zip": b"PK\x03\x04",
            }
            for _ in range(100):
                async with session.get(f"{base}/runtime-config.json") as response:
                    site_ready = response.status == 200
                async with session.get(f"{base}/api/namespaces") as response:
                    api_ready = response.status == 200
                if site_ready and api_ready:
                    break
                await asyncio.sleep(0.1)
            assert site_ready and api_ready

            async with session.get(f"{base}/") as response:
                assert response.status == 200 and "<title>COA</title>" not in await response.text()
            for app_path in ("/some/app/route", "/namespaces", "/playground", "/assets/app-1a2b3c.js"):
                async with session.get(f"{base}{app_path}") as response:
                    assert response.status == 404, app_path
                    assert await response.json() == {"message": "Not found."}
            async with session.get(f"{base}/runtime-config.json") as response:
                assert await response.json() == {"region": "cn-northwest-1"}
                assert response.headers["Cache-Control"] == "no-store"
            async with session.get(f"{base}/questions/ns-1.json") as response:
                assert response.headers.get("Content-Encoding") == "gzip"
                assert await response.read() == questions
            async with session.get(f"{base}/downloads/coa-mcp-proxy-src.zip") as response:
                assert response.headers["Content-Disposition"] == "attachment"
                assert await response.read() == b"PK\x03\x04"

            async with session.get(
                f"{base}/api/namespaces?limit=1", headers={"Authorization": f"Bearer {token}"}
            ) as response:
                assert (await response.json())["path"] == "/prod/namespaces?limit=1"
            assert api.requests[-1].header("authorization") == f"Bearer {token}"

            # --- AgentCore: verified token, SigV4, unbuffered stream over TLS --------------------------------
            async with session.post(
                f"{base}/agentcore/serve/",
                json={"mode": "gated"},
                headers={"Authorization": f"Bearer {token}", FORWARDED_TOKEN_HEADER: "client.supplied.value"},
            ) as response:
                assert response.status == 200
                first = await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
                assert json.loads(first.removeprefix(b"data: "))["forwardedToken"] == token
                assert not agentcore.gate.is_set()
                agentcore.gate.set()
                assert (await asyncio.wait_for(response.content.read(), timeout=5)).endswith(b'{"type": "done"}\n\n')
            async with session.post(
                f"{base}/agentcore/mcp/",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "mode": "json"},
                headers={"Authorization": f"Bearer {mcp_token}", "Mcp-Session-Id": "s-1"},
            ) as response:
                assert response.status == 200 and response.headers["Mcp-Session-Id"] == "s-1"
            # Neither route takes the other's token: a person's MCP client cannot ask the question service or
            # call the API, and the console's token is not an MCP client's.
            for path, wrong in (("/agentcore/serve/", mcp_token), ("/agentcore/mcp/", token)):
                async with session.post(
                    f"{base}{path}", json={}, headers={"Authorization": f"Bearer {wrong}"}
                ) as response:
                    assert response.status == 401, path
            async with session.post(
                f"{base}/agentcore/serve/", json={}, headers={"Authorization": "Bearer forged.token.value"}
            ) as response:
                assert response.status == 401
            assert [sent.header(FORWARDED_TOKEN_HEADER) for sent in agentcore.requests].count(mcp_token) == 1
            assert all(sent.header(FORWARDED_TOKEN_HEADER) in (token, mcp_token) for sent in agentcore.requests)

            # --- The administration console is not reachable, by any spelling --------------------------------
            for target in ("/idp/admin/", "/idp/realms/master/x", "/idp/realms/platform/../../admin/", "/idp%2Fadmin/"):
                status, _, _ = await raw_request(port, get(target), ssl_context=trusted)
                assert status in (400, 404), target
            assert not [sent for sent in idp.requests if "admin" in sent.raw_path or "master" in sent.raw_path]

        # --- TLS: no trust without the CA; no plaintext listener ---------------------------------------------
        with pytest.raises(aiohttp.ClientConnectorCertificateError):
            async with aiohttp.ClientSession() as untrusting, untrusting.get(f"{base}/healthz"):
                pass
        status, _, _ = await raw_request(port, get("/healthz"))
        assert status != 200
    finally:
        if process.returncode is None:
            process.send_signal(signal.SIGTERM)
        output, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        for fake in (api, idp, agentcore, aws):
            await fake.stop()

    assert process.returncode == 0, output.decode(errors="replace")[-2000:]
    text = output.decode()
    lines = [json.loads(line) for line in text.splitlines()]  # every line is one JSON object
    events = {line["event"] for line in lines}
    assert {"entry_started", "backends_changed", "site_synced", "request", "entry_stopping"} <= events
    assert not [line for line in lines if line["logger"] == "aiohttp.access"]
    for secret in (token, token.rsplit(".", 1)[1], "PRIVATE KEY", SECRET_KEY, SESSION_TOKEN, "client.supplied.value"):
        assert secret not in text
    assert {"ssm:GetParameters", "secretsmanager:GetSecretValue", "s3:ListObjectsV2", "s3:GETObject"} <= set(aws.calls)
