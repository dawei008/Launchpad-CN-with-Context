#!/usr/bin/env python3
"""The signed-in user's identity on an Agent's calls to COA: both products' code, end to end
on one machine.

Contract: launchpad/docs/cn/interfaces/coa-delegation.md and amendments 17
and 18 of launchpad/docs/cn/interfaces/policy-principal-contracts.md; the operations are in
coa-delegation.md §7. `env.sh up` gives a real Keycloak (realm
and `launchpad-web` created by the platform's own initializer) and this checkout's Launchpad
backend behind the product's nginx. This script adds what a deployed environment has behind
the backend and walks real turns through all of it — on the SEALED path: the
person's COA token travels inside the hub's principal token, sealed, and the gateway's
interceptor puts it on the call.

    console user ──sign-in──▶ Keycloak            real; HTTP walk of its pages
    console ──turn──▶ backend                     real process: routes, refresh grant, the
                                                   seal, the renewal of a long turn
    backend ──▶ S3, KMS                            loopback (`aws_local.py`, `Kms` below): the
                                                   artifacts bucket with the gateway's seal
                                                   key and bundle, the hub's signing key
    the attach command                             REAL: `backend/scripts/
                                                   attach_policy_interceptor.py --apply` (and
                                                   `--detach`), against a loopback control
                                                   plane and IAM; it writes the seal key, the
                                                   bundle and — after its read-back — the
                                                   ledger row from which the hub seals
    backend ──InvokeAgentRuntime──▶ runtime        loopback endpoint that speaks the API
                                                   (`AWS_ENDPOINT_URL_BEDROCK_AGENTCORE`) and
                                                   runs, per runtime session, the carrier and
                                                   the SigV4 Gateway transport the deployer
                                                   renders for that agent (the self-built
                                                   Harness, the DeepSeek Harness, the plain
                                                   `zip_runtime` template), signing as the
                                                   agent's own execution role
    runtime ──MCP──▶ gateway                       loopback; names the caller by its IAM role
                                                   and, while the control plane says the
                                                   function is attached, runs the interceptor
                                                   Lambda's OWN code on the request and on the
                                                   response (`handler.handle`, its bundle
                                                   reader over S3), then routes by target
    gateway ──▶ COA's dedicated MCP service        REAL: `coa_service.py`, a second process on
                                                   COA's interpreter — `coa_mcp` (verifier,
                                                   grant resolver with the seed policies,
                                                   audit line) and serve's own token check and
                                                   trace recorder; what stands in there is
                                                   listed in that file
    gateway ──▶ another target                     records what reached it

What is walked, each once:

* the ordinary path — a Harness (both templates) and the platform's `zip_runtime` template
  read data as the person who asked, and the runtime holds nothing of that person's token;
* the situations an honest console cannot produce — an expired token, a
  wrong audience, a wrong signature, a swapped algorithm, a token that is not the user the
  caller's reference names — made ON THE WIRE BETWEEN GATEWAY AND COA
  (`Gateway.coa_wire`): COA is shown what the interceptor wrote for a real turn with the one
  thing changed. COA verifies whatever reaches it; the gateway does not do that for it;
* what the sealed path adds, made on the wire between runtime and gateway
  (`Gateway.runtime_wire`) — what an agent's code could do: a token of its own under the
  two keys (discarded), one person's sealed claim put into another person's principal token
  and a seal key id the gateway's bundle does not name (both signed with the hub's key: the
  loopback KMS holds it), and a call without the principal token;
* a user without a grant, the built-in administrator, the identity provider down, a user
  disabled at the provider, a turn that outlives its token (the client's access tokens are
  set to 60 seconds for it);
* a gateway WITHOUT its interceptor reads no data for anybody and says why: the interceptor
  is detached with the product's command, one Harness turn and one `zip_runtime` turn are
  walked — the hub hands neither a token, the call reaches COA with the reason
  `interceptor_missing` and is refused although the service identity holds a grant — and it
  is attached again.

NOT covered: the real AgentCore Runtime and Gateway — in particular whether
an invocation of a runtime session reaches the process that is in the middle of a turn, and
whether what the function writes reaches the target unchanged —, the Lambda service, a
policy engine on the gateway (the bundle says `attachment: null`), IAM, the bucket policy
of the seal keys, and serve's query engine.

    (cd ../../../../coa && uv sync --frozen --all-packages)   # once; needs smithy-generated/
    ./env.sh up
    ../../../backend/.venv/bin/python delegation.py                      # about six minutes
    ../../../backend/.venv/bin/python delegation.py --full-length-turn   # 17 minutes more
    ./env.sh down

`--full-length-turn` adds one turn of 990 seconds on the real 15-minute lifetimes: the
hub's principal token is renewed about twelve minutes in with a freshly traded COA token
sealed into it, and the call made after the first token has expired is accepted by the
interceptor and by COA.

Exit status 0 when every check passes. Results: `<state>/delegation/results.json`.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import dataclasses
import hashlib
import hmac
import http.server
import json
import os
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
ENV_SH = str(HERE / "env.sh")
COA_DIR = Path(os.environ.get("OIDC_E2E_COA_SRC") or REPO / "coa")
REGION = "cn-northwest-1"
ACCOUNT = "000000000000"
ENV = "e2e"
TARGET = "coa"
# what a bootstrap would have left in the environment's resource map
GATEWAY_ID = "gw-e2e"
GATEWAY_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{GATEWAY_ID}"
BUCKET = f"launchpad-artifacts-{ENV}"
FUNCTION_ARN = f"arn:aws-cn:lambda:{REGION}:{ACCOUNT}:function:launchpad-policy-interceptor-{ENV}"
GATEWAY_ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{ENV}"
# the console host's own role, and the access key id its requests are signed with here
HUB_ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-cn-ops-{REGION}-{ENV}"
HUB_KEY = "e2e-none"
PRINCIPAL_KEY = "launchpad/principal"
AUDIENCE = "coa-mcp-delegated"
CLIENT = "launchpad-web"
NAMESPACE = "1111aaaa-2222-4333-8444-555555555555"  # the data domain the service is pinned to
TOKEN_KEY, CALLER_KEY = "coa/user-token", "coa/caller-ref"
LITELLM_MODEL = "litellm.deepseek-v3.2"
SHORT_LIFESPAN_S = 60  # the shortest the initializer lets a login client's tokens be
LONG_TURN_S = 95  # past the first token's expiry (60 s) and COA's 30-second tolerance

sys.dont_write_bytecode = True
sys.path.insert(0, str(REPO / "integration" / "acceptance"))
sys.path.insert(0, str(REPO / "launchpad" / "backend"))
sys.path.insert(0, str(COA_DIR / "idp" / "init"))
sys.path.insert(0, str(HERE))

from aws_local import Aws  # noqa: E402 — the loopback S3, IAM and AgentCore control plane

RESULTS: list[dict[str, Any]] = []


def check(name: str, ok: bool, observed: Any = None) -> bool:
    RESULTS.append({"check": name, "ok": bool(ok), "observed": observed})
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f"   observed: {observed!r}"),
          flush=True)
    return bool(ok)


def env_vars() -> dict[str, str]:
    out = subprocess.run([ENV_SH, "vars"], check=True, capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def serve(handler: type[http.server.BaseHTTPRequestHandler]) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def port_of(server: http.server.ThreadingHTTPServer) -> int:
    return int(server.server_address[1])


def http_json(url: str, document: Any = None, *, headers: dict[str, str] | None = None,
              timeout: float = 60) -> tuple[int, str]:
    """A loopback request (no proxy): `(status, body text)`."""
    data = None if document is None else json.dumps(document).encode()
    request = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    def part(segment: str) -> dict[str, Any]:
        return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))

    head, payload = token.split(".")[:2]
    return part(head), part(payload)


# ── KMS: the hub's principal-token key ─────────────────────────────────────────


class Kms:
    """`DescribeKey` / `Sign` / `GetPublicKey` on loopback (`AWS_ENDPOINT_URL_KMS`) over a
    P-256 key made for this run: the backend mints its principal tokens with it, and the
    Gateway below verifies them with its public half, as the interceptor does."""

    KEY_ID = "11111111-2222-4333-8444-555555555555"

    def __init__(self) -> None:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils

        key = ec.generate_private_key(ec.SECP256R1())
        self._digest_signer = lambda digest: key.sign(
            digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        self.public_key = key.public_key()
        spki = self.public_key.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        kms = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                action = self.headers.get("X-Amz-Target", "").rsplit(".", 1)[-1]
                if action == "DescribeKey":
                    answer: dict[str, Any] = {"KeyMetadata": {
                        "KeyId": kms.KEY_ID, "KeySpec": "ECC_NIST_P256",
                        "KeyUsage": "SIGN_VERIFY", "Enabled": True}}
                elif action == "Sign":
                    signature = key.sign(base64.b64decode(body["Message"]),
                                         ec.ECDSA(utils.Prehashed(hashes.SHA256())))
                    answer = {"KeyId": kms.KEY_ID, "SigningAlgorithm": "ECDSA_SHA_256",
                              "Signature": base64.b64encode(signature).decode()}
                elif action == "GetPublicKey":
                    answer = {"KeyId": kms.KEY_ID, "PublicKey": base64.b64encode(spki).decode()}
                else:
                    answer = {"__type": "UnsupportedOperationException"}
                raw = json.dumps(answer).encode()
                self.send_response(400 if "__type" in answer else 200)
                self.send_header("Content-Type", "application/x-amz-json-1.1")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = serve(Handler)
        self.endpoint = f"http://127.0.0.1:{port_of(self.server)}"

    def signed(self, claims: dict[str, Any]) -> str:
        """A principal token of `claims` under the hub's key, framed by the product's own
        codec — what nobody but the hub can make. The walk uses it to show that a token the
        interceptor accepts as the hub's still opens only the sealed value made for it."""
        from app.policy.contracts import codec

        return codec.encode_token(claims, kid=self.KEY_ID, signer=self._digest_signer)


# ── COA's dedicated MCP service: the real one, in its own process ──────────────


class CoaService:
    """`coa_service.py` on COA's interpreter; reached over HTTP as the Gateway reaches it."""

    def __init__(self, v: dict[str, str], state: Path, out_dir: Path) -> None:
        python = COA_DIR / ".venv" / "bin" / "python"
        if not python.exists():
            raise SystemExit(f"{python} is missing: run `uv sync --frozen --all-packages` in {COA_DIR}")
        ready = out_dir / "coa-ready.json"
        ready.unlink(missing_ok=True)
        self.log_file = out_dir / "coa-service.log"
        self.log_file.unlink(missing_ok=True)
        self._out = open(out_dir / "coa-service.out", "w")  # noqa: SIM115
        self.process = subprocess.Popen(  # noqa: S603
            [str(python), str(HERE / "coa_service.py"), "--coa", str(COA_DIR),
             "--issuer", v["ISSUER"], "--ca-file", str(state / "certs" / "ca.pem"),
             "--keycloak-internal", v["KC_INTERNAL"], "--entry-origin", v["KC_ORIGIN"],
             "--realm", v["REALM"], "--bootstrap-secret-file", str(state / "secrets" / "kc-bootstrap"),
             "--namespace", NAMESPACE, "--ready-file", str(ready), "--log-file", str(self.log_file)],
            cwd=COA_DIR, stdout=self._out, stderr=subprocess.STDOUT,
            env={k: v_ for k, v_ in os.environ.items() if not k.startswith(("LAUNCHPAD_", "AWS_"))})
        deadline = time.time() + 120
        while not ready.exists() or not ready.read_text():
            if self.process.poll() is not None or time.time() > deadline:
                raise SystemExit("COA's service did not start; see " + str(out_dir / "coa-service.out"))
            time.sleep(0.3)
        info = json.loads(ready.read_text())
        self.mcp, self.control, self.principal = info["mcp"], info["control"], info["principal"]
        self._id = 0

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(15)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self._out.close()

    def forward(self, body: dict[str, Any]) -> dict[str, Any]:
        """One JSON-RPC request as the Gateway hands it to the runtime's `/mcp`."""
        _status, text = http_json(self.mcp, body, headers={
            "Accept": "application/json, text/event-stream"})
        data = next((line for line in text.splitlines() if line.startswith("data: ")), None)
        document = json.loads(data.removeprefix("data: ") if data else text)
        if "result" in document:
            return document["result"]
        return {"isError": True, "content": [{"type": "text", "text": json.dumps(document)}]}

    def state(self) -> dict[str, Any]:
        return json.loads(http_json(self.control + "/state")[1])

    def grants(self, grants: dict[str, Any]) -> None:
        http_json(self.control + "/grants", grants)


# ── the interceptor: the Lambda's own code, as the function runs it ───────────────


class Interceptor:
    """`launchpad-policy-interceptor-e2e`: the function's entry (`handler.handle`), its
    decision code and its bundle reader, assembled the way `handler.deps` assembles them —
    the bundle source over S3 with the function's own client settings and defaults, the
    engine client factory — with one difference: the lines the function writes to its log
    are kept in `lines` instead of going to this process's output.

    It reads what the hub published for the gateway: the bundle (the hub's public key, the
    agents' roles, `attachment: null` — no policy engine here) and the seal keys the bundle
    names. Nothing of it is written by this walk."""

    def __init__(self, aws: Aws) -> None:
        # where the function's ambient S3 client goes, and the one variable of its
        # environment its decision code reads (the policy-interceptor bootstrap stage sets
        # it); its bucket and gateway are handed to the bundle source below
        os.environ.update({**aws.env(), "LAUNCHPAD_COA_GATEWAY_TARGET": TARGET})
        from app.policy.interceptor import core, handler
        from app.policy.interceptor.bundle import BundleSource

        self.handler = handler
        self.lines: list[dict[str, Any]] = []
        self._deps: Any = None
        self._build = lambda: core.Deps(
            source=BundleSource(bucket=BUCKET, gateway_id=GATEWAY_ID, fetch=handler._s3_fetch(),
                                ttl_s=30, max_stale_s=120, on_refresh=self.lines.append),
            engine=handler._engine, audit=self.lines.append)
        self._lock = threading.Lock()

    def invoke(self, event: dict[str, Any], request_id: str) -> dict[str, Any]:
        with self._lock:
            if self._deps is None:  # the first invocation of a new container
                self._deps = self._build()
        context = SimpleNamespace(aws_request_id=request_id, client_context=SimpleNamespace(
            custom={"GATEWAY_ARN": GATEWAY_ARN, "GATEWAY_ACCOUNT_ID": ACCOUNT,
                    "REQUEST_ID": request_id}))
        return self.handler.handle(event, context, self._deps)["mcp"]

    def decisions(self, since: int = 0) -> list[dict[str, Any]]:
        """The decision lines (contract I7) written since `since`."""
        return [line["launchpad.policy.decision"] for line in self.lines[since:]
                if "launchpad.policy.decision" in line]


# ── the Gateway: who is calling, the interceptor while it is attached, routing by target ──


class Gateway:
    """One request: the caller is named by the IAM role its SigV4 access key belongs to
    (`principals` — what a real gateway learns by verifying the signature); if the control
    plane says the gateway carries the interceptor, the function sees the REQUEST and may
    answer it itself, and sees the RESPONSE; a gateway without one sends the request on as
    it came."""

    def __init__(self, coa: CoaService, kms: Kms, aws: Aws) -> None:
        self.function = Interceptor(aws)
        from app.policy.interceptor import codec  # the code the interceptor Lambda runs

        self.codec = codec
        self.coa = coa
        self.kms = kms
        self.aws = aws
        self.principals: dict[str, str] = {HUB_KEY: HUB_ROLE}  # access key id -> role ARN
        # one entry per request: what the caller sent, who it was, what left for a target
        # (`forwarded`, as the interceptor made it) or what the function answered (`denied`)
        self.received: list[dict[str, Any]] = []
        self.other_targets: list[dict[str, Any]] = []  # what reached a target that is not COA
        # A fault made on the wire, applied once to the next COA call:
        # `runtime_wire` — between the runtime and the gateway, BEFORE the interceptor: what
        #   an agent's code could send;
        # `coa_wire` — between the gateway and COA, AFTER the interceptor: the situations an
        #   honest console cannot produce, shown to COA's own verification
        self.runtime_wire: Callable[[dict[str, Any]], None] | None = None
        self.coa_wire: Callable[[dict[str, Any]], None] | None = None
        gateway = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                answer = json.dumps(gateway.handle(json.loads(raw), {
                    k.lower(): v for k, v in self.headers.items()})).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = serve(Handler)
        self.url = f"http://127.0.0.1:{port_of(self.server)}/mcp"
        aws.gateway["gatewayUrl"] = self.url

    def verified(self, token: str, at: float | None = None) -> dict[str, Any]:
        """The principal token's claims as the interceptor verifies them — signature with the
        hub key's public half, validity at `at` — or `{"refused": code}`."""
        try:
            claims = self.codec.decode_unverified(token)[1]
            return self.codec.verify_token(
                token, {self.kms.KEY_ID: self.kms.public_key},
                now=time.time() if at is None else at, workspace_id="default", env=ENV,
                agent_id=str(claims.get("agt"))).claims
        except self.codec.PrincipalTokenError as exc:
            return {"refused": exc.code}

    def principal_of(self, body: dict[str, Any]) -> dict[str, Any] | None:
        token = meta_of(body).get(PRINCIPAL_KEY)
        return {"token": token, **self.verified(token)} if isinstance(token, str) else None

    @staticmethod
    def to_coa(body: dict[str, Any]) -> bool:
        name = str((body.get("params") or {}).get("name") or "")
        return body.get("method") == "tools/call" and name.startswith(f"{TARGET}___")

    def handle(self, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        authorization = str(headers.get("authorization", ""))
        signed = authorization.startswith("AWS4-HMAC-SHA256")
        key = authorization.partition("Credential=")[2].partition("/")[0]
        entry: dict[str, Any] = {
            "body": copy.deepcopy(body), "at": time.time(), "signed": signed,
            "principal": self.principal_of(body), "headers": headers,
            "caller": self.principals.get(key, ""), "forwarded": None, "denied": None}
        self.received.append(entry)
        to_coa = self.to_coa(body)
        if to_coa and self.runtime_wire is not None:
            tamper, self.runtime_wire = self.runtime_wire, None
            tamper(body)
        request_id = uuid.uuid4().hex
        attached = self.aws.interceptor() is not None
        event: dict[str, Any] = {"interceptorInputVersion": "1.0", "mcp": {
            "gatewayRequest": {"path": "/mcp", "httpMethod": "POST", "headers": {},
                               "body": body,
                               "context": {"identity": {"awsPrincipalArn": entry["caller"]}}},
            "gatewayResponse": None}}
        passed = body
        if attached:
            out = self.function.invoke(event, request_id)
            if "transformedGatewayResponse" in out:  # the function answered it itself
                answer = out["transformedGatewayResponse"]["body"]
                entry["denied"] = answer.get("error")
                return self._response(event, answer, request_id)
            passed = out["transformedGatewayRequest"]["body"]
        entry["forwarded"] = copy.deepcopy(passed)
        if to_coa and self.coa_wire is not None:
            tamper, self.coa_wire = self.coa_wire, None
            tamper(passed)
        answer = {"jsonrpc": "2.0", "id": passed.get("id"), "result": self.target(passed)}
        return self._response(event, answer, request_id) if attached else answer

    def _response(self, event: dict[str, Any], answer: dict[str, Any],
                  request_id: str) -> dict[str, Any]:
        """The function's RESPONSE invocation, which follows every request it saw."""
        event = {**event, "mcp": {**event["mcp"], "gatewayResponse": {
            "path": "/mcp", "httpMethod": "POST", "headers": {}, "body": answer,
            "statusCode": 200, "isStreamingResponse": False}}}
        return self.function.invoke(event, request_id)["transformedGatewayResponse"]["body"]

    def target(self, passed: dict[str, Any]) -> dict[str, Any]:
        if passed.get("method") == "tools/list":
            self.other_targets.append(passed)
            return {"tools": [{"name": f"{TARGET}___query", "inputSchema": {"type": "object"}},
                              {"name": "hr-database___list_departments",
                               "inputSchema": {"type": "object"}}]}
        if self.to_coa(passed):
            name = str(passed["params"]["name"])
            return self.coa.forward({**passed, "params": {**passed["params"],
                                                          "name": name[len(TARGET) + 3:]}})
        self.other_targets.append(passed)
        return {"content": [{"type": "text", "text": "3 departments"}]}

    def coa_calls(self, since: int = 0) -> list[dict[str, Any]]:
        """The entries of the COA `tools/call` requests callers sent since `since`."""
        return [m for m in self.received[since:] if self.to_coa(m["body"])]

    def shown_to_coa(self, since: int = 0) -> list[dict[str, Any]]:
        """`_meta` of every COA call as it left the gateway for COA since `since`."""
        return [meta_of(m["forwarded"]) for m in self.coa_calls(since)
                if m["forwarded"] is not None]


def meta_of(body: Any) -> dict[str, Any]:
    params = body.get("params") if isinstance(body, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


# ── the Agent runtime: the rendered carrier and Gateway transport of each template ──


class Runtime:
    """`InvokeAgentRuntime` on loopback. One process state per runtime session (as one
    microVM per session), requests handled concurrently: a turn runs inside the rendered
    entrypoint's `launchpad_principal_turn` and calls the Gateway through the rendered SigV4
    transport, signing with the credentials of the agent's own execution role; a renewal the
    hub sends into a running turn goes through the same entry and is answered by the carrier.

    What a turn does is its prompt: `long:<seconds>` asks COA, waits, asks again; anything
    else lists the tools, asks COA once and calls a tool of another target."""

    def __init__(self, gateway_url: str) -> None:
        self.gateway_url = gateway_url
        self.templates: dict[str, str] = {}  # runtime ARN -> launchpad | deepseek | zip
        self.keys: dict[str, str] = {}  # runtime ARN -> its execution role's access key id
        self.sources: dict[str, tuple[str, str]] = {}
        self.processes: dict[str, dict[str, Any]] = {}
        self.turns: list[dict[str, Any]] = []
        self.renewals: list[dict[str, Any]] = []
        # prompt -> what happens right before that turn's COA call (once)
        self.before_coa: dict[str, Callable[[], None]] = {}
        self.lock = threading.Lock()
        runtime = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                arn = urllib.parse.unquote(self.path.split("/runtimes/", 1)[1].split("/", 1)[0])
                session = self.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Session-Id", "")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("X-Amzn-Bedrock-AgentCore-Runtime-Session-Id", session)
                self.send_header("Connection", "close")
                self.end_headers()
                headers = {k.lower(): v for k, v in self.headers.items()}
                for event in runtime.invocation(arn, session, raw, headers):
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                    self.wfile.flush()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = serve(Handler)

    def rendered(self, template: str) -> tuple[str, str]:
        """`(the carrier module, the SigV4 transport)` the deployer renders for an agent of
        this template with the principal carrier on — and the proof that they are in what it
        would ship."""
        if template in self.sources:
            return self.sources[template]
        from app.schemas.agent import AgentSpec
        from app.templates import gateway_support, principal_support

        transport = gateway_support.render_sigv4_transport(principal_carrier=True)
        if template == "zip":  # the platform's plain Strands template: one generated main.py
            from app.templates.strands_agent import render_main_py

            main = render_main_py(AgentSpec(**agent_spec("e2e-zip", None)),
                                  principal_carrier=True)
            start = main.index(principal_support.CARRIER_START)
            end = main.index(principal_support.CARRIER_END) + len(principal_support.CARRIER_END)
            carrier = main[start:end]
            # the entrypoint wraps its turn in the carrier and answers a renewal with it,
            # as `invocation` below does
            assert principal_support.CAPTURE_SNIPPET in main, "the entrypoint has no capture"
            assert "_launchpad_renewed = launchpad_renew(payload)" in main, "no renewal"
            assert transport.strip() in main, "the entrypoint does not hold this transport"
        else:
            from app.deployer import harness_local
            from app.services import harness_convert as hc
            from app.services.workspace import WorkspaceContext

            workspace = WorkspaceContext(account_id=ACCOUNT, region=REGION, resources={
                "gateway_url": self.gateway_url, "gateway_id": GATEWAY_ID,
                "artifacts_bucket": BUCKET, "memory_id": "mem-e2e"})
            bundle = harness_local.render_harness_bundle(
                AgentSpec(**agent_spec(f"e2e-{template}", template)), workspace,
                principal_carrier=True)
            carrier = bundle.files[f"{hc.PRINCIPAL_MODULE_NAME}.py"]
            assert transport.strip() in bundle.files["mcp_client/client.py"], \
                "the bundle's client does not hold this transport"
        self.sources[template] = (carrier, transport)
        return self.sources[template]

    def process(self, arn: str, session: str) -> dict[str, Any]:
        """The carrier module and the transport of the agent's code, loaded once per session."""
        with self.lock:
            if session in self.processes:
                return self.processes[session]
            import boto3
            import httpx
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest

            carrier, transport = self.rendered(self.templates[arn])
            scope: dict[str, Any] = {}
            exec(compile(carrier, "carrier.py", "exec"), scope)  # noqa: S102
            captured: dict[str, Any] = {}
            # a runtime's ambient credentials are its execution role's: `boto3.Session()`
            # in the transport finds them
            key = self.keys[arn]
            role = SimpleNamespace(Session=lambda: boto3.Session(
                aws_access_key_id=key, aws_secret_access_key="e2e-none"))  # noqa: S106
            scope.update(boto3=role, httpx=httpx, SigV4Auth=SigV4Auth, AWSRequest=AWSRequest,
                         streamablehttp_client=lambda url, auth: captured.update(url=url, auth=auth))
            exec(transport, scope)  # noqa: S102
            scope["_launchpad_sigv4_streamablehttp"](self.gateway_url, REGION)
            scope["__auth__"] = captured["auth"]
            self.processes[session] = scope
            return scope

    def _calls(self, auth: Any, payload: dict[str, Any], record: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """The turn's own work, as the agent loop would do it: MCP calls through the Gateway."""
        import httpx

        prompt = str(payload.get("prompt") or "")
        record["payload_seen_by_the_turn"] = json.dumps(payload)

        def rpc(client: Any, method: str, params: dict[str, Any] | None = None) -> Any:
            message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
            if params is not None:
                message["params"] = params
            return client.post(self.gateway_url, json=message).json()

        def ask(client: Any) -> dict[str, Any]:
            answer = rpc(client, "tools/call", {
                "name": f"{TARGET}___query", "arguments": {"query": prompt[:200] or "q"}})
            record.setdefault("coa_answers", []).append(answer)
            # a tool's result, or — the gateway refused the call — the error an MCP client
            # hands the agent's model, which retells it
            text = (answer["result"]["content"][0]["text"] if "result" in answer
                    else str(answer["error"]["message"]))
            return {"event": "delta", "text": text + "\n"}

        with httpx.Client(auth=auth, timeout=60, trust_env=False) as client:
            hook = self.before_coa.pop(prompt, None)
            if hook is not None:
                hook()
            if prompt.startswith("long:"):
                yield ask(client)
                end = time.time() + float(prompt.split(":", 1)[1])
                while time.time() < end:
                    time.sleep(min(5.0, max(end - time.time(), 0)))
                    yield {"event": "heartbeat"}
                yield ask(client)
            else:
                rpc(client, "tools/list")
                yield ask(client)
                rpc(client, "tools/call", {"name": "hr-database___list_departments", "arguments": {}})

    def invocation(self, arn: str, session: str, raw: bytes,
                   headers: dict[str, str]) -> Iterator[dict[str, Any]]:
        payload = json.loads(raw)
        template = self.templates[arn]
        if "renew" in (payload.get("launchpad") or {}):
            record: dict[str, Any] = {"session": session, "at": time.time()}
            self.renewals.append(record)
        else:
            record = {"arn": arn, "session": session, "template": template, "headers": headers,
                      "raw": raw.decode()}
            self.turns.append(record)
        scope = self.process(arn, session)

        async def body(turn_payload: dict[str, Any]):
            for event in self._calls(scope["__auth__"], turn_payload, record):
                yield event
            yield {"event": "complete", "result": "done"}

        loop = asyncio.new_event_loop()
        events = scope["launchpad_principal_turn"](payload, body(payload))
        try:
            while True:
                try:
                    event = loop.run_until_complete(events.__anext__())
                except StopAsyncIteration:
                    break
                if "launchpad_renewed" in event:
                    record["answer"] = event
                yield event
        finally:
            loop.run_until_complete(events.aclose())
            loop.close()


def agent_spec(name: str, template: str | None) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": name, "method": "harness" if template else "zip_runtime",
        "system_prompt": "Answer with the company's data.", "model_id": LITELLM_MODEL,
        "tools": [{"type": "gateway", "name": TARGET,
                   "config": {"tools": [f"{TARGET}___query", f"{TARGET}___list_metrics"]}},
                  {"type": "gateway", "name": "hr-database", "config": {}}]}
    if template:
        spec["harness_template"] = template
    return spec


def publish_model() -> None:
    """An OpenAI-compatible chat row in THIS process's catalog (the deployer renders the
    DeepSeek Harness template only for such a model)."""
    from app.schemas import model_catalog

    # built from nothing: a catalog has no model of its own to copy since the models all
    # come from registered providers
    row = model_catalog.model_row_from_legacy({
        "model_id": LITELLM_MODEL, "provider": "litellm",
        "kind": model_catalog.PROVIDER_OPENAI_COMPATIBLE, "label": "deepseek-v3.2 (litellm)",
        "api_model_name": "deepseek-v3.2", "base_url": "https://litellm.example/v1",
        "credential_provider": "launchpad-litellm"})
    model_catalog.publish(
        model_catalog.extended(model_catalog.current(), models={row.model_id: row}))


def backend_settings(kms: Kms, aws: Aws, gateway: Gateway, runtime: Runtime) -> dict[str, str]:
    """What a deployed console host has in its environment and this one lacks: the switches
    of the principal carrier and the interceptor, what the bundle writer needs, the resource
    map a bootstrap would have written, and where its AWS clients go."""
    return {
        "LAUNCHPAD_POLICY_GATEWAY_INTERCEPTOR": "true",  # the deployed setting: the carrier
        "LAUNCHPAD_POLICY_PRINCIPAL_KMS_KEY_ID": Kms.KEY_ID,
        "LAUNCHPAD_COA_GATEWAY_TARGET": TARGET,
        "LAUNCHPAD_ACCOUNT_ID": ACCOUNT,
        # the bundle is written once both are set; no policy engine is behind the endpoints
        # (nothing is attached to one here, so the function never calls them)
        "LAUNCHPAD_POLICY_ENGINE_ENDPOINTS": json.dumps(["127.0.0.1:7443", "127.0.0.1:7444"]),
        "LAUNCHPAD_POLICY_HUB_ROLE_ARN": HUB_ROLE,
        "LAUNCHPAD_RESOURCES": json.dumps({
            "gateway_id": GATEWAY_ID, "gateway_arn": GATEWAY_ARN, "gateway_url": gateway.url,
            "gateway_name": aws.gateway["name"], "artifacts_bucket": BUCKET,
            "policy_interceptor_function_arn": FUNCTION_ARN}),
        "AWS_ENDPOINT_URL_BEDROCK_AGENTCORE": f"http://127.0.0.1:{port_of(runtime.server)}",
        "AWS_ENDPOINT_URL_KMS": kms.endpoint,
        **aws.env(),
    }


def interceptor_command(state: Path, settings: dict[str, str], *options: str) -> dict[str, Any]:
    """The product's own command (`backend/scripts/attach_policy_interceptor.py`), run as on
    the console host: the backend's interpreter, its settings, its ledger. Returns the
    report the command prints; a failure ends the walk with what it said."""
    backend = REPO / "launchpad" / "backend"
    done = subprocess.run(  # noqa: S603
        [str(backend / ".venv" / "bin" / "python"), "scripts/attach_policy_interceptor.py",
         *options], cwd=backend, capture_output=True, text=True, env={
            **{k: v for k, v in os.environ.items() if not k.startswith("LAUNCHPAD_")},
            **settings, "LAUNCHPAD_ENV_NAME": ENV, "NO_PROXY": "*", "no_proxy": "*",
            "LAUNCHPAD_DATABASE_URL": f"sqlite:///{state / 'launchpad.db'}"})
    if done.returncode != 0:
        raise SystemExit(f"attach_policy_interceptor.py {' '.join(options)} failed "
                         f"({done.returncode}): {done.stderr[-2000:]}")
    return json.loads(done.stdout)


def seed(db_file: Path, runtime: Runtime, gateway: Gateway) -> dict[str, str]:
    """The agents a deploy would have left in the backend's ledger — written straight into
    it: there is no AgentCore to deploy to — and, for each, what its deploy would have left
    in AWS: a runtime of its template and an execution role, whose credentials the runtime
    signs with and by which the gateway knows the caller. An agent already there is kept
    (its id is in its role's name, which the gateway bundle lists)."""
    from app.services import agent_iam

    agents: dict[str, str] = {}
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    with sqlite3.connect(db_file, timeout=30) as db:
        for key, template in (("launchpad", "launchpad"), ("deepseek", "deepseek"),
                              ("zip", None)):
            name = f"e2e-coa-{key}"
            arn = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/e2e_{key}-AbCdEf1234"
            spec = agent_spec(name, template)
            row = db.execute("SELECT id FROM agents WHERE name = ?", (name,)).fetchone()
            agent_id = row[0] if row else uuid.uuid4().hex
            if row is None:
                db.execute(
                    "INSERT INTO agents (id, workspace_id, name, method, status, arn, "
                    "resource_id, spec, version, created_at, updated_at) VALUES (?, 'default', "
                    "?, ?, 'active', ?, ?, ?, '1', ?, ?)",
                    (agent_id, name, spec["method"], arn, f"e2e_{key}-AbCdEf1234",
                     json.dumps(spec), now, now))
            agents[key] = agent_id
            runtime.templates[arn] = template or "zip"
            runtime.keys[arn] = f"e2e-role-{key}"
            gateway.principals[runtime.keys[arn]] = (
                f"arn:aws-cn:iam::{ACCOUNT}:role/{agent_iam.role_name_for(name, agent_id, ENV)}")
    return agents


def sse_text(text: str) -> str:
    """The concatenated `delta` texts of a chat stream."""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("text"), str):
                out.append(data["text"])
    return "".join(out)


def interceptor_stage(aws: Aws) -> None:
    """What the policy-interceptor bootstrap stage leaves in the bucket — before the console
    host's service starts and long before anything is attached: the engine key object (the
    function reads one whenever it loads a bundle) and the gateway's first seal key, each
    made by the function the stage calls for it."""
    import boto3
    from app.services import coa_seal, policy_interceptor

    s3 = boto3.client("s3", endpoint_url=aws.s3_endpoint, region_name=REGION)
    policy_interceptor.ensure_engine_key(s3, BUCKET, GATEWAY_ID)
    coa_seal.ensure(SimpleNamespace(client=lambda _service: s3), BUCKET, GATEWAY_ID)


def ledger_says_attached(state: Path) -> bool:
    with sqlite3.connect(state / "launchpad.db", timeout=30) as db:
        row = db.execute("SELECT attached FROM policy_gateway_attachments WHERE gateway_id = ?",
                         (GATEWAY_ID,)).fetchone()
    return bool(row and row[0])


def seal_keys(aws: Aws) -> dict[str, bytes]:
    """The gateway's seal keys in the bucket, by key id."""
    prefix = f"policy/gateway/{GATEWAY_ID}/seal-keys/"
    return {name[len(prefix):]: held["body"] for name, held in aws.objects.items()
            if name.startswith(prefix)}


def live_bundle(aws: Aws) -> dict[str, Any]:
    """The bundle the gateway's pointer names now (what the hub published)."""
    pointer = aws.object(f"policy/gateway/{GATEWAY_ID}/current.json")
    return json.loads(aws.object(json.loads(pointer)["key"]) or b"{}") if pointer else {}


def behind_the_backend(coa: CoaService) -> tuple[Kms, Aws, Gateway, Runtime, dict[str, str]]:
    """Everything this walk puts behind the backend — as a bootstrap leaves it: the keys in
    the bucket, nothing attached — and the settings that point the backend there."""
    kms = Kms()
    aws = Aws(account=ACCOUNT, region=REGION, bucket=BUCKET, gateway_id=GATEWAY_ID,
              gateway_name=f"launchpad-gw-{ENV}", gateway_role=GATEWAY_ROLE)
    gateway = Gateway(coa, kms, aws)
    runtime = Runtime(gateway.url)
    interceptor_stage(aws)
    return kms, aws, gateway, runtime, backend_settings(kms, aws, gateway, runtime)


def backend_environment(settings: dict[str, str]) -> dict[str, str]:
    """The environment `env.sh backend` is started with: this process's and the deployed
    settings, without what env.sh sets itself."""
    env = {**os.environ, **settings}
    for name in ("NO_PROXY", "no_proxy", "LAUNCHPAD_DATABASE_URL"):
        env.pop(name, None)
    return env


def main() -> int:  # noqa: PLR0915 — one walk, read top to bottom
    v = env_vars()
    state = Path(v["STATE"])
    ca_file = str(state / "certs" / "ca.pem")
    out_dir = state / "delegation"
    out_dir.mkdir(exist_ok=True)
    secret = lambda name: (state / "secrets" / name).read_text().strip()  # noqa: E731
    users = json.loads((state / "users.json").read_text())
    sub = {email: users[email]["sub"] for email in users}

    # this process renders bundles with the backend's own code and runs the interceptor's;
    # it never touches the ledger through the ORM and nothing here can reach AWS
    os.environ.update({
        "LAUNCHPAD_ENV_NAME": ENV, "LAUNCHPAD_DATABASE_URL": f"sqlite:///{out_dir}/driver.db",
        "LAUNCHPAD_COA_GATEWAY_TARGET": TARGET, "AWS_ACCESS_KEY_ID": HUB_KEY,
        "AWS_SECRET_ACCESS_KEY": "e2e-none", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_DEFAULT_REGION": REGION, "NO_PROXY": "*", "no_proxy": "*"})
    publish_model()

    coa = CoaService(v, state, out_dir)
    try:
        return walk(v, state, out_dir, ca_file, secret, users, sub, coa,
                    full_length="--full-length-turn" in sys.argv[1:])
    finally:
        coa.stop()


def walk(v: dict[str, str], state: Path, out_dir: Path, ca_file: str,  # noqa: PLR0915, PLR0913
         secret: Callable[[str], str], users: dict[str, Any], sub: dict[str, str],
         coa: CoaService, *, full_length: bool = False) -> int:
    kms, aws, gateway, runtime, settings = behind_the_backend(coa)
    function = gateway.function
    subprocess.run([ENV_SH, "backend"], check=True, env=backend_environment(settings),
                   capture_output=True)
    agents = seed(state / "launchpad.db", runtime, gateway)

    # 0 ── the interceptor is attached by a command ────────────────────────────────────
    planned = interceptor_command(state, settings)  # a dry run
    after_plan = (list(aws.updates), live_bundle(aws), ledger_says_attached(state),
                  aws.interceptor())
    attached = interceptor_command(state, settings, "--apply")
    update = aws.updates[-1] if aws.updates else {}
    check("the interceptor is attached by the product's own command: a dry run changes "
          "nothing; --apply publishes the bundle that names the gateway's seal key and "
          "every agent's role, updates the gateway with every field it had plus the "
          "function, reads it back, and only then the hub's ledger says attached",
          planned.get("action") == "would_update" and after_plan == ([], {}, False, None)
          and attached.get("action") == "updated"
          and attached.get("unchanged_fields_verified") is True
          and len(aws.updates) == 1 and all(update.get(name) == value for name, value in (
              ("name", f"launchpad-gw-{ENV}"), ("roleArn", GATEWAY_ROLE), ("protocolType", "MCP"),
              ("authorizerType", "AWS_IAM"), ("description", "the local end-to-end gateway")))
          and aws.interceptor() == FUNCTION_ARN and ledger_says_attached(state)
          and len(seal_keys(aws)) == 1
          and (live_bundle(aws).get("seal") or {}).get("keys") == list(seal_keys(aws))
          and live_bundle(aws).get("attachment") is None
          and {entry["agent_id"] for entry in live_bundle(aws)["role_map"].values()}
          == set(agents.values()),
          {"planned": planned.get("action"), "after_plan": [len(after_plan[0]),
                                                           sorted(after_plan[1]), *after_plan[2:]],
           "attached": {k: attached.get(k) for k in ("action", "unchanged_fields_verified")},
           "updates": len(aws.updates), "seal_keys": len(seal_keys(aws))})
    seal_kid = next(iter(seal_keys(aws)), "")

    import idp_init
    from lpcoa_acceptance import idp
    from lpcoa_acceptance.console import Console
    from lpcoa_acceptance.http import Agent, UrllibTransport

    config = idp_init.config_from_env({
        "IDP_BASE_URL": v["KC_INTERNAL"], "IDP_ENTRY_ORIGIN": v["KC_ORIGIN"],
        "IDP_REALM": v["REALM"], "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap",
        "IDP_BOOTSTRAP_CLIENT_SECRET": secret("kc-bootstrap")})
    keycloak = idp_init.KeycloakAdmin(config)
    login_client = idp_init.launchpad_login_client(v["LP_ORIGIN"])

    def set_enabled(email: str, enabled: bool) -> None:
        person = idp_init.find_user(keycloak, config, email)
        keycloak.request("PUT", f"/{idp_init.REALM}/users/{person['id']}", {**person, "enabled": enabled})

    def console() -> Console:
        return Console(Agent(UrllibTransport(ca_file)), v["LP_ORIGIN"], "default")

    admin = console()
    assert admin.login_local("local-admin", secret("launchpad-admin-password")).status == 200

    def sign_in(email: str) -> Console:
        session = console()
        account = idp.Account(email, users[email]["password"])
        result = session.sso_sign_in(account, v["ISSUER"])
        if result.kind == "pending":
            row = admin.find_user(email)
            admin.patch_user(row["id"], {"status": "active", "workspace_ids": ["default"]})
            result = session.sso_sign_in(account, v["ISSUER"])
        assert result.kind == "console", result.brief()
        return session

    def invoke(session: Console, agent: str, prompt: str, session_id: str | None = None,
               timeout: float = 120) -> Any:
        body: dict[str, Any] = {"prompt": prompt}
        if session_id:
            body["session_id"] = session_id
        return session.call("POST", f"/api/agents/{agents[agent]}/invoke", body, timeout=timeout)

    def text_of(response: Any) -> str:
        return str((response.json() or {}).get("text") or response.text)

    def last(items: list[dict[str, Any]]) -> dict[str, Any]:
        return items[-1] if items else {}

    class Mark:
        """Where the records stood before a step; `new()` is what the step added at COA,
        `calls()` the COA calls the gateway received, `shown()` what the LAST of them
        carried when it left the gateway for COA, `decisions()` the function's decision
        lines."""

        def __init__(self) -> None:
            self.before = coa.state()
            self.sent = len(gateway.received)
            self.lines = len(function.lines)

        def new(self) -> dict[str, Any]:
            now = coa.state()
            return {**{key: now[key][len(self.before[key]):]
                       for key in ("audit", "serve", "traces")},
                    "gate": now["gate_calls"] - self.before["gate_calls"]}

        def calls(self) -> list[dict[str, Any]]:
            return gateway.coa_calls(self.sent)

        def shown(self) -> dict[str, Any]:
            return last(gateway.shown_to_coa(self.sent))

        def decisions(self) -> list[dict[str, Any]]:
            return function.decisions(self.lines)

    def refused_with(code: str, reason: str, response: Any, mark: Mark, what: str) -> None:
        """The contract's refusal BY COA: the stable code to the caller, the reason in the
        audit line, and serve never reached."""
        new = mark.new()
        audit = last(new["audit"])
        check(what,
              f"coa.identity.{code}: " in text_of(response)
              and (audit.get("outcome"), audit.get("reason")) == ("refused", reason)
              and new["serve"] == [] and new["traces"] == [],
              {"text": text_of(response)[:160], "outcome": audit.get("outcome"),
               "reason": audit.get("reason"), "serve": len(new["serve"])})

    def refused_at_the_gateway(word: str, why: str, response: Any, mark: Mark, what: str) -> None:
        """Amendments 17 and 18: the INTERCEPTOR refuses the call — the fixed sentence with
        the reason's word to the caller, `coa_identity_required` as the reason code, its own
        decision line — and the call never reaches COA: no audit line there, not counted by
        its gate, serve not asked. The turn itself still answers."""
        new = mark.new()
        denied = [m["denied"] for m in mark.calls() if m["denied"]]
        line = last(mark.decisions())
        check(what,
              response.status == 200
              and f"coa_identity_required: no data was read (reason: {word})." in text_of(response)
              and len(mark.calls()) == len(denied) == 1
              and (denied[0].get("data") or {}).get("reason_code") == "coa_identity_required"
              and (line.get("decision"), line.get("reason"), line.get("action"))
              == ("deny", f"coa_identity_required:{why}", f"{TARGET}___query")
              and new["audit"] == [] and new["serve"] == [] and new["traces"] == []
              and new["gate"] == 0,
              {"status": response.status, "text": text_of(response)[:200],
               "line": {k: line.get(k) for k in ("decision", "reason")},
               "coa": {"audit": len(new["audit"]), "gate": new["gate"]}})

    alice, bob = sign_in("alice@example.com"), sign_in("bob@example.com")
    analyst = {"resource_roles": [{"role": "data-analyst", "resourceUID": NAMESPACE}]}
    reader = {"resource_roles": [{"role": "mcp-service-reader", "resourceUID": NAMESPACE}]}
    grants = {"email:alice@example.com": analyst, "email:alice@example.org": analyst,
              "group:Admin": analyst}
    coa.grants(grants)

    # 1 ── a valid token: the self-built Harness template ─────────────────────────────
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    new = mark.new()
    audit, seen = last(new["audit"]), last(new["serve"])
    calls = mark.calls()
    meta = mark.shown()
    reference = meta.get(CALLER_KEY) or {}
    token = str(meta.get(TOKEN_KEY) or "")
    claims = unverified(token)[1] if token else {}
    turn_record = runtime.turns[-1]
    check("valid token, launchpad template: the turn succeeds and COA answers for the user",
          response.status == 200 and "alice@example.com" in text_of(response)
          and len(calls) == 1, response.text[:300])
    check("the token COA accepted is what the contract describes: alice's, audience "
          "coa-mcp-delegated only, azp launchpad-web, 900 s, scopes named by the hub",
          claims.get("sub") == sub["alice@example.com"] and claims.get("aud") == AUDIENCE
          and claims.get("azp") == CLIENT and claims.get("exp", 0) - claims.get("iat", 0) == 900
          and set(str(claims.get("scope")).split()) == {"openid", "email", "profile"},
          {k: claims.get(k) for k in ("aud", "azp", "scope")})
    check("COA's audit line: identity user, the end user and e-mail, the service identity, "
          "and the caller's reference as the gateway wrote it",
          (audit.get("identity"), audit.get("end_user"), audit.get("end_user_email"),
           audit.get("outcome")) == ("user", sub["alice@example.com"], "alice@example.com", "ok")
          and audit.get("principal") == coa.principal
          and (audit.get("caller_agent_id"), audit.get("caller_session_id"),
               audit.get("caller_turn")) == (agents["launchpad"],
                                             (response.json() or {}).get("session_id"),
                                             reference.get("turn"))
          and audit.get("no_user_reason") is None,
          {k: audit.get(k) for k in ("identity", "outcome", "reason", "caller_agent_id",
                                     "caller_session_id", "caller_turn")})
    check("serve verifies the same token itself and sees the same user, delegated; the "
          "caller's reference arrives without the stated subject",
          seen.get("subject") == sub["alice@example.com"] and seen.get("email") == "alice@example.com"
          and seen.get("delegated") is True
          and seen.get("callerRef") == {k: reference.get(k) for k in ("agentId", "sessionId", "turn")},
          {k: seen.get(k) for k in ("delegated", "callerRef", "refused")})
    trace = last(new["traces"])
    check("the query trace record serve stores: under the end user (label: the e-mail), entry "
          "mcp-service, with the caller's reference",
          trace.get("principal") == sub["alice@example.com"]
          and trace.get("principalLabel") == "alice@example.com"
          and trace.get("entry") == "mcp-service"
          and trace.get("callerRef") == {k: reference.get(k) for k in ("agentId", "sessionId", "turn")}
          and "userSub" not in json.dumps(trace) and token not in json.dumps(trace),
          {k: trace.get(k) for k in ("principal", "principalLabel", "entry", "callerRef")})
    check("caller reference, written by the gateway: the agent it knows the caller's role as, "
          "the conversation as the user knows it (not the runtime session), a turn id, the "
          "entrance, userSub = the account's subject",
          reference.get("agentId") == agents["launchpad"]
          and reference.get("sessionId") == (response.json() or {}).get("session_id")
          and reference.get("sessionId") != turn_record["session"]
          and 1 <= len(str(reference.get("turn"))) <= 64 and reference.get("entry") == "console"
          and reference.get("userSub") == sub["alice@example.com"]
          and "noUserReason" not in reference, reference)
    all_sent = gateway.received[mark.sent:]
    others = [m for m in all_sent if not gateway.to_coa(m["body"])]
    handed = json.loads(turn_record["raw"])["launchpad"]
    as_sent = json.dumps([m["body"] for m in all_sent])
    check("the runtime holds nothing of the user's token: it was handed the principal token "
          "and no COA delegation, none of its requests carries either COA key, and the token "
          "is in no header, no tool argument and not in the payload the turn's own code sees; "
          "every request is SigV4-signed as the agent's own role; the GATEWAY put the token on "
          "the COA call only (not another target's call, not tools/list)",
          len(calls) == 1 and len(others) == 2 and bool(token)
          and isinstance(handed.get("principal"), str) and "coa" not in handed
          and token not in turn_record["raw"]
          and token not in turn_record["payload_seen_by_the_turn"]
          # … and the carrier took the principal token out of the payload before the
          # turn's own code ran: that code is handed no credential at all
          and handed["principal"] in turn_record["raw"]
          and handed["principal"] not in turn_record["payload_seen_by_the_turn"]
          and "principal" not in json.loads(
              turn_record["payload_seen_by_the_turn"]).get("launchpad", {})
          and TOKEN_KEY not in as_sent and CALLER_KEY not in as_sent and token not in as_sent
          and all(m["signed"] and m["caller"].endswith(f"-{agents['launchpad'][:8]}-{ENV}")
                  for m in all_sent)
          and all(token not in value for m in all_sent for value in m["headers"].values())
          and calls[0]["forwarded"]["params"]["arguments"] == {"query": "revenue by region"}
          and all(TOKEN_KEY not in json.dumps(m["forwarded"])
                  and CALLER_KEY not in json.dumps(m["forwarded"]) for m in others),
          {"handed": sorted(handed), "sent": [sorted(meta_of(m["body"])) for m in all_sent],
           "forwarded": [sorted(meta_of(m["forwarded"])) for m in all_sent]})
    carried = [m["principal"] for m in all_sent]
    check("the hub's principal token rides on every Gateway request of the turn, verifies "
          "with the hub's key as the interceptor verifies it, and is stripped before any target",
          all(p and "refused" not in p for p in carried)
          and {p["agt"] for p in carried} == {agents["launchpad"]}
          and {p["sid"] for p in carried} == {turn_record["session"]}
          and all(p["p"]["kind"] == "user" for p in carried)
          and PRINCIPAL_KEY not in json.dumps([m["forwarded"] for m in all_sent]),
          [(p or {}).get("refused") for p in carried])
    sealed = (carried[0] or {}).get("coa") or {}
    check("the user's token travels sealed inside that principal token: the claim names the "
          "person's subject as the ledger holds it and the gateway's seal key, carries the "
          "display fields of the reference, and nothing of the token can be read in it",
          sealed.get("sub") == sub["alice@example.com"] and sealed.get("k") == seal_kid
          and bool(sealed.get("v")) and set(sealed) == {"sub", "k", "v", "ref"}
          and sealed["ref"] == {k: reference.get(k) for k in ("sessionId", "turn", "entry")}
          and not any(part in str(carried[0]["token"]) or part in sealed["v"]
                      for part in token.split(".")),
          {"claim": sorted(sealed), "k": sealed.get("k") == seal_kid})
    first_token, first_turn, conversation = token, reference.get("turn"), reference.get("sessionId")

    # 2 ── the next turn; the other templates; two users, a conversation each ───────────
    mark = Mark()
    invoke(alice, "launchpad", "and last month?", conversation)
    meta = mark.shown()
    check("the next turn of the same conversation carries a NEW token and a new turn id",
          meta.get(TOKEN_KEY) not in (None, first_token)
          and (meta.get(CALLER_KEY) or {}).get("turn") not in (None, first_turn)
          and (meta.get(CALLER_KEY) or {}).get("sessionId") == conversation
          and last(mark.new()["audit"]).get("identity") == "user", None)
    sid = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    mark = Mark()
    stream = alice.call("POST", f"/api/chat/{agents['deepseek']}",
                        {"prompt": "top customers", "session_id": sid}, timeout=120)
    new = mark.new()
    audit = last(new["audit"])
    token = str(mark.shown().get(TOKEN_KEY) or "..")
    check("valid token, deepseek template (chat stream): COA runs it as the user, the audit "
          "line and the trace record name this agent and this conversation",
          stream.status == 200 and "alice@example.com" in sse_text(stream.text)
          and (audit.get("identity"), audit.get("caller_agent_id"), audit.get("caller_session_id"))
          == ("user", agents["deepseek"], sid)
          and last(new["traces"]).get("callerRef", {}).get("sessionId") == sid
          and runtime.turns[-1]["template"] == "deepseek", stream.text[:300])
    check("the chat stream and the stored history hold nothing of the token",
          token.split(".")[2] not in stream.text and token.split(".")[2] not in alice.call(
              "GET", f"/api/chat/{agents['deepseek']}/history?session_id={sid}").text, None)
    mark = Mark()
    zipped = invoke(alice, "zip", "orders by month")
    new = mark.new()
    audit, meta = last(new["audit"]), mark.shown()
    zip_turn = runtime.turns[-1]
    handed = json.loads(zip_turn["raw"])["launchpad"]
    check("valid token, the platform's zip_runtime template: the hub seals for it as for a "
          "Harness and hands the runtime the principal token alone; COA answers for the "
          "user, and the audit line names this agent",
          zipped.status == 200 and "alice@example.com" in text_of(zipped)
          and zip_turn["template"] == "zip" and "coa" not in handed
          and str(meta.get(TOKEN_KEY)) not in zip_turn["raw"]
          and TOKEN_KEY not in json.dumps([m["body"] for m in gateway.received[mark.sent:]])
          and (audit.get("identity"), audit.get("end_user"), audit.get("caller_agent_id"),
               audit.get("outcome")) == ("user", sub["alice@example.com"], agents["zip"], "ok")
          and (meta.get(CALLER_KEY) or {}).get("userSub") == sub["alice@example.com"]
          and len(new["serve"]) == 1,
          {"status": zipped.status, "handed": sorted(handed), "text": text_of(zipped)[:200],
           "audit": {k: audit.get(k) for k in ("identity", "outcome", "reason")}})
    shared = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    carol = sign_in("carol@example.com")
    mark, turns = Mark(), len(runtime.turns)
    invoke(alice, "launchpad", "q1", shared)
    # a conversation is its sender's (`invoke.own_session`): the other person's turn on it is
    # refused before anything runs, so there is no token of hers and no call for COA to judge
    refused = invoke(carol, "launchpad", "q2", shared)
    after_refusal = mark.new()["audit"]
    check("another person cannot continue the user's conversation: 404, no turn ran, and COA "
          "received nothing of hers (the only call on that conversation is the user's own)",
          refused.status == 404 and "chat.session_not_found" in refused.text
          and len(runtime.turns) == turns + 1
          and [a.get("end_user") for a in after_refusal] == [sub["alice@example.com"]],
          [refused.status, refused.text[:200], [a.get("end_user") for a in after_refusal]])
    invoke(carol, "launchpad", "q2", uuid.uuid4().hex + uuid.uuid4().hex[:8])
    one, two = ([{}, {}] + mark.new()["audit"])[-2:]
    check("two users, a conversation each: COA records each call under its own user (the "
          "second by her group's grant), each in a runtime session of its own",
          (one.get("end_user"), two.get("end_user")) == (sub["alice@example.com"],
                                                        sub["carol@example.com"])
          and one.get("outcome") == two.get("outcome") == "ok"
          and len(runtime.turns) == turns + 2
          and runtime.turns[-1]["session"] != runtime.turns[-2]["session"],
          [one.get("outcome"), two.get("outcome"), two.get("reason")])

    # 3 ── a turn that outlives its token ─────────────────────────────────────────────
    idp_init.ensure_login_client(
        keycloak, config, dataclasses.replace(login_client, access_token_lifespan_s=SHORT_LIFESPAN_S))
    try:
        mark, renewals = Mark(), len(runtime.renewals)
        long_sid = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        print(f"...   a turn of {LONG_TURN_S} s on {SHORT_LIFESPAN_S}-second tokens", flush=True)
        stream = alice.call("POST", f"/api/chat/{agents['launchpad']}",
                            {"prompt": f"long:{LONG_TURN_S}", "session_id": long_sid}, timeout=300)
        new = mark.new()
        early, late = ([{}, {}] + gateway.shown_to_coa(mark.sent))[-2:]
        early_token, late_token = str(early.get(TOKEN_KEY) or ".."), str(late.get(TOKEN_KEY) or "..")
        early_claims, late_claims = unverified(early_token)[1], unverified(late_token)[1]
        principals = [m["principal"] or {} for m in mark.calls()]
        taken = [r for r in runtime.renewals[renewals:] if (r.get("answer") or {}).get(
            "launchpad_renewed") is True]
    finally:
        idp_init.ensure_login_client(keycloak, config, login_client)
    check(f"a turn longer than its token ({SHORT_LIFESPAN_S} s): the hub renewed — a new "
          "principal token with a freshly traded token sealed into it —, the running turn took "
          "it, and the COA call made after the first token's expiry ran as the user",
          stream.status == 200 and len(new["audit"]) == 2
          and [a.get("outcome") for a in new["audit"]] == ["ok", "ok"]
          and [a.get("identity") for a in new["audit"]] == ["user", "user"]
          and early_claims.get("exp", 0) - early_claims.get("iat", 0) == SHORT_LIFESPAN_S
          and late_token != early_token and late_claims["iat"] > early_claims["iat"]
          and late_claims["sub"] == early_claims["sub"] and len(taken) >= 1
          and len(principals) == 2 and principals[0].get("jti") != principals[1].get("jti")
          and all("refused" not in p for p in principals),
          {"outcomes": [(a.get("outcome"), a.get("reason")) for a in new["audit"]],
           "renewals_taken": len(taken), "same_token": late_token == early_token})
    check("the renewal went into the running turn's own runtime session, and both calls carry "
          "the same turn id and conversation",
          all(r["session"] == runtime.turns[-1]["session"] for r in taken)
          and early.get(CALLER_KEY) == late.get(CALLER_KEY) and bool(early.get(CALLER_KEY))
          and len([t for t in runtime.turns if t["session"] == runtime.turns[-1]["session"]]) == 1,
          len(taken))
    expired_token = early_token  # a real token of alice, now past its expiry and the tolerance

    # 4 ── the situations made on the wire between the gateway and COA ──────────────────
    # The interceptor does not verify the user's token: COA does, whatever
    # reaches it. So each fault is made AFTER the interceptor wrote the two keys.
    def with_token(make: Callable[[str], str]) -> Callable[[dict[str, Any]], None]:
        def tamper(body: dict[str, Any]) -> None:
            body["params"]["_meta"][TOKEN_KEY] = make(body["params"]["_meta"][TOKEN_KEY])
        return tamper

    def before_coa(what: str, code: str, reason: str, tamper: Callable[[dict[str, Any]], None]) -> None:
        mark = Mark()
        gateway.coa_wire = tamper
        response = invoke(alice, "launchpad", "q")
        refused_with(code, reason, response, mark, what)
        assert gateway.coa_wire is None, "the fault was never applied"

    wait = unverified(expired_token)[1]["exp"] + 31 - time.time()
    if wait > 0:
        time.sleep(wait)
    before_coa("expired token (a real one of the same user, replayed after its expiry and the "
               "30-second tolerance): refused", "token_expired", "user_token_expired",
               with_token(lambda _t: expired_token))
    with sqlite3.connect(state / "launchpad.db", timeout=30) as db:
        id_token = db.execute(
            "SELECT s.id_token FROM oidc_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE u.idp_subject = ? ORDER BY s.created_at DESC", (sub["alice@example.com"],)
        ).fetchone()[0]
    check("(the wrong-audience token is the same user's ID token of the console's own client)",
          unverified(id_token)[1].get("aud") == CLIENT
          and unverified(id_token)[1].get("sub") == sub["alice@example.com"], None)
    before_coa("wrong audience (the same user's ID token for launchpad-web): refused",
               "token_audience", "user_token_audience", with_token(lambda _t: id_token))

    def resigned_wrong(token: str) -> str:
        head, payload, signature = token.split(".")
        return f"{head}.{payload}.{signature[:-8]}AAAAAAAA"

    before_coa("wrong signature: refused", "token_invalid", "user_token_invalid",
               with_token(resigned_wrong))

    def as_administrator(token: str) -> str:
        head, payload, signature = token.split(".")
        forged = {**unverified(token)[1], "email": "admin@example.com", "groups": ["Admin"]}
        return f"{head}.{b64(json.dumps(forged).encode())}.{signature}"

    before_coa("claims changed to an administrator's under the real signature: refused",
               "token_invalid", "user_token_invalid", with_token(as_administrator))

    def unsigned(token: str) -> str:
        head, payload = unverified(token)[0], token.split(".")[1]
        return f"{b64(json.dumps({'alg': 'none', 'typ': 'JWT', 'kid': head['kid']}).encode())}.{payload}."

    before_coa("algorithm swapped to none: refused", "token_invalid", "user_token_invalid",
               with_token(unsigned))

    def confused(token: str) -> str:
        from cryptography.hazmat.primitives import serialization
        from jwt.algorithms import RSAAlgorithm

        kid, payload = unverified(token)[0]["kid"], token.split(".")[1]
        context = ssl.create_default_context(cafile=ca_file)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        with opener.open(f"{v['ISSUER']}/protocol/openid-connect/certs", timeout=10) as r:
            keys = json.loads(r.read())["keys"]
        public = RSAAlgorithm.from_jwk(json.dumps(next(k for k in keys if k["kid"] == kid)))
        pem = public.public_bytes(serialization.Encoding.PEM,
                                  serialization.PublicFormat.SubjectPublicKeyInfo)
        head = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
        mac = hmac.new(pem, f"{head}.{payload}".encode(), hashlib.sha256).digest()
        return f"{head}.{payload}.{b64(mac)}"

    before_coa("algorithm swapped to HS256 with the realm's public key as the secret: refused",
               "token_invalid", "user_token_invalid", with_token(confused))

    def other_subject(body: dict[str, Any]) -> None:
        body["params"]["_meta"][CALLER_KEY]["userSub"] = sub["bob@example.com"]

    before_coa("the token's user is not the one the caller's reference names: refused",
               "caller_ref_mismatch", "caller_ref_mismatch", other_subject)
    mark = Mark()
    invoke(bob, "launchpad", "q")  # bob has no grant; his token is real and valid
    bobs_token = str(mark.shown().get(TOKEN_KEY))
    before_coa("another user's valid token put on this user's turn: refused",
               "caller_ref_mismatch", "caller_ref_mismatch", with_token(lambda _t: bobs_token))

    def dropped_reference(body: dict[str, Any]) -> None:
        del body["params"]["_meta"][CALLER_KEY]

    before_coa("a token without the caller's reference: refused", "caller_ref_mismatch",
               "caller_ref_mismatch", dropped_reference)

    # 4b ── what an agent's code could send: made between the runtime and the gateway ───
    mark = Mark()
    invoke(carol, "launchpad", "q")  # carol holds a grant (her group's); a fresh, valid token
    carols_token = str(mark.shown().get(TOKEN_KEY))

    def own_keys(body: dict[str, Any]) -> None:
        body["params"].setdefault("_meta", {}).update({
            TOKEN_KEY: carols_token,
            CALLER_KEY: {"agentId": "somebody-elses-agent", "sessionId": "made-up",
                         "turn": "made-up", "userSub": sub["carol@example.com"]}})

    mark = Mark()
    gateway.runtime_wire = own_keys
    response = invoke(bob, "launchpad", "q")
    new = mark.new()
    audit, call = last(new["audit"]), last(mark.calls())
    meta, left = mark.shown(), json.dumps(call.get("forwarded"))
    check("a runtime that writes the two keys itself — another person's valid token, who "
          "holds a grant, and a reference that names her — buys nothing: the gateway discards "
          "both and writes the asking user's own; COA judges the call as the asking user, who "
          "has no grant, and refuses it",
          gateway.runtime_wire is None and carols_token.count(".") == 2
          and meta.get(TOKEN_KEY) not in (None, carols_token)
          and unverified(str(meta.get(TOKEN_KEY)))[1].get("sub") == sub["bob@example.com"]
          and meta.get(CALLER_KEY, {}).get("userSub") == sub["bob@example.com"]
          and meta.get(CALLER_KEY, {}).get("agentId") == agents["launchpad"]
          and carols_token not in left and "made-up" not in left
          and sub["carol@example.com"] not in left
          and "coa.identity.not_authorized: " in text_of(response)
          and (audit.get("identity"), audit.get("outcome"), audit.get("reason"),
               audit.get("end_user")) == ("user", "refused", "no_grant", sub["bob@example.com"])
          and new["serve"] == [],
          {"text": text_of(response)[:160], "audit": {k: audit.get(k) for k in (
              "identity", "outcome", "reason")}, "kept": carols_token in left})
    mark = Mark()
    gateway.runtime_wire = own_keys
    refused_at_the_gateway(
        "builtin_admin", "no_user_token", invoke(admin, "launchpad", "q"), mark,
        "… and on a turn the hub sealed no token for (the built-in administrator's) the same "
        "two keys do not make it a person's call: refused at the gateway, COA is not reached")
    assert gateway.runtime_wire is None, "the fault was never applied"

    mark = Mark()
    invoke(alice, "launchpad", "q")
    alices = last(mark.calls()).get("principal") or {}  # her verified claims, this minute's

    def with_principal(change: Callable[[dict[str, Any]], dict[str, Any]]
                       ) -> Callable[[dict[str, Any]], None]:
        """The call's principal token replaced by one of changed claims SIGNED WITH THE
        HUB'S KEY: it verifies, so what refuses it is the seal and nothing before it."""
        def tamper(body: dict[str, Any]) -> None:
            meta = body["params"]["_meta"]
            own = gateway.codec.decode_unverified(meta[PRINCIPAL_KEY])[1]
            meta[PRINCIPAL_KEY] = kms.signed(change(own))
        return tamper

    mark = Mark()
    gateway.runtime_wire = with_principal(lambda own: {**own, "coa": alices["coa"]})
    refused_at_the_gateway(
        "sealed_token_unreadable", "sealed_token_unreadable", invoke(bob, "launchpad", "q"), mark,
        "one person's sealed claim moved into another person's principal token (signed with "
        "the hub's key, so the token itself verifies) does not open there: refused at the "
        "gateway, COA is not reached, nobody reads as the first person")
    assert gateway.runtime_wire is None and "v" in (alices.get("coa") or {}), \
        "the fault was never applied"
    mark = Mark()
    gateway.runtime_wire = with_principal(lambda own: {**own, "coa": {
        **own["coa"], "k": f"s{int(time.time()) - 3600}-{uuid.uuid4().hex[:8]}"}})
    refused_at_the_gateway(
        "sealed_token_unreadable", "sealed_token_unreadable", invoke(alice, "launchpad", "q"),
        mark, "a sealed claim that names a seal key the gateway's bundle does not list: the "
        "function does not hold it and refuses; COA is not reached")
    assert gateway.runtime_wire is None, "the fault was never applied"

    def without_principal(body: dict[str, Any]) -> None:
        body["params"].pop("_meta", None)

    mark = Mark()
    gateway.runtime_wire = without_principal
    refused_at_the_gateway(
        "no_principal", "no_principal", invoke(alice, "launchpad", "q"), mark,
        "a call that does not carry the principal token (code that does not carry the "
        "caller's identity): refused at the gateway although the turn is a signed-in user's "
        "and the agent's role is known; COA is not reached")
    assert gateway.runtime_wire is None, "the fault was never applied"

    # 5 ── a user without a grant ─────────────────────────────────────────────────────
    coa.grants({**grants, f"sub:{coa.principal}": reader})  # the service identity may read
    mark = Mark()
    response = invoke(bob, "launchpad", "q")
    new = mark.new()
    audit = last(new["audit"])
    check("a user without a grant: refused as that user, although the service identity holds "
          "a grant (no downgrade)",
          "coa.identity.not_authorized: " in text_of(response)
          and (audit.get("identity"), audit.get("outcome"), audit.get("reason"),
               audit.get("end_user")) == ("user", "refused", "no_grant", sub["bob@example.com"])
          and new["serve"] == [],
          {"text": text_of(response)[:160], "audit": {k: audit.get(k) for k in (
              "identity", "outcome", "reason")}})

    # 6 ── no token to seal ───────────────────────────────────────────────────────────
    # Where the hub has no token of the person, the reason
    # is in the principal token and the INTERCEPTOR refuses first — the call does not reach
    # COA, whatever COA's service identity holds (it holds a grant here).
    mark = Mark()
    refused_at_the_gateway(
        "builtin_admin", "no_user_token", invoke(admin, "launchpad", "q"), mark,
        "the built-in administrator: the hub has no token to seal and says why; the gateway "
        "refuses the call with that reason although COA's service identity holds a grant, "
        "and COA is not reached")
    # a person through `/v1` (an access credential) is the positive case of `api_access.py`
    coa.grants(grants)  # the service identity's grant is withdrawn again
    mark = Mark()
    refused_at_the_gateway(
        "builtin_admin", "no_user_token", invoke(admin, "launchpad", "q"), mark,
        "no token and no grant for the service identity: the same refusal")

    # 7 ── the console's own call of a COA tool ───────────────────────────────────────
    # "try a tool" can change things behind a gateway target, so it takes the `agents.deploy`
    # permission, which a newly approved member does not have
    mark = Mark()
    tried = alice.call("POST", "/api/tools/call",
                       {"name": f"{TARGET}___query", "arguments": {"query": "revenue"}})
    check("a member without the agents.deploy permission cannot try a tool at all (403, "
          "nothing reaches COA)", tried.status == 403 and mark.new()["audit"] == [], tried.status)
    admin.patch_user(admin.find_user("alice@example.com")["id"],
                     {"permissions": {"agents.deploy": True}})
    mark = Mark()
    tried = alice.call("POST", "/api/tools/call",
                       {"name": f"{TARGET}___query", "arguments": {"query": "revenue"}})
    audit, call = last(mark.new()["audit"]), last(mark.calls())
    check("trying a COA tool in the console: the hub's own call is sealed like an agent's and "
          "signed as the console host's role; COA runs it as the user, caller agent hub",
          tried.status == 200 and (audit.get("identity"), audit.get("end_user"),
                                   audit.get("caller_agent_id"), audit.get("outcome"))
          == ("user", sub["alice@example.com"], "hub", "ok")
          and call.get("caller") == HUB_ROLE and TOKEN_KEY not in json.dumps(call.get("body"))
          and (call.get("principal") or {}).get("agt") == "hub",
          {"status": tried.status, "audit": {k: audit.get(k) for k in (
              "identity", "outcome", "reason", "caller_agent_id", "tool")}})

    # 8 ── the provider is down ───────────────────────────────────────────────────────
    coa.grants({**grants, f"sub:{coa.principal}": reader})
    subprocess.run(["docker", "stop", v["KC_NAME"]], check=True, capture_output=True)
    try:
        mark = Mark()
        refused_at_the_gateway(
            "token_unavailable", "no_user_token", invoke(alice, "launchpad", "q"), mark,
            "identity provider down: the turn starts without a token and says so; the gateway "
            "refuses the call with that reason although COA's service identity holds a grant, "
            "and COA is not reached")
    finally:
        subprocess.run(["docker", "start", v["KC_NAME"]], check=True, capture_output=True)
        context = ssl.create_default_context(cafile=ca_file)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                with opener.open(f"{v['ISSUER']}/.well-known/openid-configuration", timeout=5):
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(2)
    coa.grants(grants)
    mark = Mark()
    after = invoke(alice, "launchpad", "q")
    check("after the provider is back the same sign-in yields a token again",
          after.status == 200 and last(mark.new()["audit"]).get("identity") == "user",
          after.text[:200])

    # 9 ── disabled at the provider ───────────────────────────────────────────────────
    leaver_email = "alice@example.org"
    leaver = sign_in(leaver_email)
    mark = Mark()
    before = invoke(leaver, "launchpad", "before")
    check("(the leaver's turn works while her account is enabled)",
          before.status == 200 and last(mark.new()["audit"]).get("outcome") == "ok", None)
    runtime.before_coa["while disabled"] = lambda: set_enabled(leaver_email, False)
    mark = Mark()
    response = invoke(leaver, "launchpad", "while disabled")
    refused_with("user_inactive", "user_inactive", response, mark,
                 "a user disabled at the provider after her turn got its token: the gateway "
                 "still opens what the hub sealed, COA asks the provider and refuses the call")
    turns_before = len(runtime.turns)
    mark = Mark()
    refused = invoke(leaver, "launchpad", "one more")
    check("… and her next turn gets no token: 401 auth.sign_in_again, neither the runtime nor "
          "COA is reached, her console session is over",
          refused.status == 401 and (refused.json() or {}).get("code") == "auth.sign_in_again"
          and len(runtime.turns) == turns_before and mark.new()["audit"] == []
          and leaver.auth_status().get("authenticated") is False,
          {"status": refused.status, "body": refused.text[:200]})
    mark = Mark()
    check("… while another user's turn is untouched",
          invoke(alice, "launchpad", "q").status == 200
          and last(mark.new()["audit"]).get("identity") == "user")
    set_enabled(leaver_email, True)

    # 9b ── a full-length turn: the credentials at their real 15 minutes ──────────────
    if full_length:
        seconds = 990  # past the first principal token's 900 s and the interceptor's 60 s skew
        mark, renewals = Mark(), len(runtime.renewals)
        print(f"...   a turn of {seconds} s on 15-minute credentials", flush=True)
        stream = alice.call("POST", f"/api/chat/{agents['deepseek']}",
                            {"prompt": f"long:{seconds}",
                             "session_id": uuid.uuid4().hex + uuid.uuid4().hex[:8]},
                            timeout=seconds + 300)
        new = mark.new()
        calls = mark.calls()
        early, late = (calls or [{}])[0], (calls or [{}])[-1]
        shown = ([{}, {}] + gateway.shown_to_coa(mark.sent))[-2:]
        taken = [r for r in runtime.renewals[renewals:]
                 if (r.get("answer") or {}).get("launchpad_renewed") is True]
        check("a 16-minute turn (deepseek template): both COA calls run as the user, the late "
              "one on a user token the hub traded anew and sealed into the renewed principal "
              "token",
              stream.status == 200 and [a.get("outcome") for a in new["audit"]] == ["ok", "ok"]
              and [a.get("identity") for a in new["audit"]] == ["user", "user"]
              and shown[1].get(TOKEN_KEY) not in (None, shown[0].get(TOKEN_KEY))
              and len(taken) >= 1,
              {"audit": [(a.get("outcome"), a.get("reason")) for a in new["audit"]],
               "taken": len(taken), "status": stream.status})
        first, final_ = early.get("principal") or {}, late.get("principal") or {}
        unchanged = [k for k in first if k not in ("token", "jti", "iat", "exp", "coa")]
        check("… and the late call's principal token is a renewed one the interceptor accepts: "
              "same policy session and principal, `sst` = the first token's issue; the first "
              "token itself is expired by then",
              "refused" not in first and "refused" not in final_
              and final_["token"] != first["token"] and final_.get("sst") == first["iat"]
              and all(final_.get(k) == first[k] for k in unchanged)
              and final_["exp"] - final_["iat"] == first["exp"] - first["iat"] == 900
              and gateway.verified(first["token"], late["at"]) == {"refused": "expired"},
              {"first": first.get("refused"), "last": final_.get("refused"),
               "sst": final_.get("sst"),
               "first_at_late_call": gateway.verified(first.get("token", ""), late["at"])})

    # 10 ── a gateway WITHOUT its interceptor: nobody reads data, and the person reads why ─
    # The interceptor is what puts a person's token on a data call. Without it the hub
    # trades no token and hands the runtime a caller reference with the reason; COA refuses
    # the call and its refusal names that reason — whatever the agent's template.
    detached = interceptor_command(state, settings, "--detach", "--apply")
    coa.grants({**grants, f"sub:{coa.principal}": reader})  # the service identity may read
    without: dict[str, dict[str, Any]] = {}
    for template in ("launchpad", "zip"):
        mark = Mark()
        response = invoke(alice, template, "without the interceptor")
        audit, call = last(mark.new()["audit"]), last(mark.calls())
        turn_record = runtime.turns[-1]
        handed = json.loads(turn_record["raw"])["launchpad"]
        sent_coa = handed.get("coa") or {}
        without[template] = {
            "status": response.status, "handed": sorted(handed), "sent": sorted(sent_coa),
            "caller": sent_coa.get("caller"), "meta": sorted(meta_of(call.get("body"))),
            "audit": {k: audit.get(k) for k in (
                "identity", "outcome", "reason", "no_user_reason")},
            "text": text_of(response)[:200],
            "ok": response.status == 200 and set(sent_coa) == {"tools", "gateway", "caller"}
            and (sent_coa.get("caller") or {}).get("noUserReason") == "interceptor_missing"
            and "userSub" not in (sent_coa.get("caller") or {})
            # no token anywhere in what the runtime was handed or what its code saw …
            and "coa" not in json.loads(turn_record["payload_seen_by_the_turn"]).get(
                "launchpad", {})
            and ((call.get("principal") or {}).get("coa") or {}) == {
                "why": "interceptor_missing"}
            # … and none on the call: the gateway sends it on as it came, COA refuses it
            and TOKEN_KEY not in meta_of(call.get("body"))
            and meta_of(call.get("body")).get(CALLER_KEY, {}).get("noUserReason")
            == "interceptor_missing"
            and call.get("forwarded") == call.get("body") and call.get("denied") is None
            and (audit.get("identity"), audit.get("outcome"), audit.get("reason"),
                 audit.get("no_user_reason"))
            == (None, "refused", "user_token_missing", "interceptor_missing")
            and "coa.identity.no_user: no data was read (reason: interceptor_missing). "
            in text_of(response)}
    check("the interceptor detached with the product's command: no agent reads data — the "
          "hub hands the Harness runtime and the zip_runtime alike a caller reference with "
          "the reason interceptor_missing and NO token, the call reaches COA without one and "
          "is refused although the service identity holds a grant (no fallback); COA's "
          "refusal names the reason and its audit line records it",
          detached.get("action") == "updated" and aws.interceptor() is None
          and not ledger_says_attached(state)
          and all(found["ok"] for found in without.values()),
          {"detached": detached.get("action"),
           **{t: {k: v for k, v in found.items() if k != "ok"} for t, found in without.items()}})
    coa.grants(grants)
    again = interceptor_command(state, settings, "--apply")
    mark = Mark()
    response = invoke(alice, "launchpad", "sealed again")
    audit, call = last(mark.new()["audit"]), last(mark.calls())
    handed = json.loads(runtime.turns[-1]["raw"])["launchpad"]
    check("… and attached again with the same command, the very next turn is sealed again: "
          "the runtime is handed no token and COA answers for the user",
          again.get("action") == "updated" and aws.interceptor() == FUNCTION_ARN
          and ledger_says_attached(state) and response.status == 200 and "coa" not in handed
          and TOKEN_KEY not in json.dumps(call.get("body"))
          and "v" in ((call.get("principal") or {}).get("coa") or {})
          and (audit.get("identity"), audit.get("end_user"), audit.get("outcome"))
          == ("user", sub["alice@example.com"], "ok"),
          {"again": again.get("action"), "handed": sorted(handed),
           "audit": {k: audit.get(k) for k in ("identity", "outcome", "reason")}})

    # 11 ── nothing of a token, a sealed value or a seal key is written anywhere ────────
    user_tokens = {meta[TOKEN_KEY] for meta in gateway.shown_to_coa() if TOKEN_KEY in meta}
    tokens = user_tokens | {expired_token, id_token, carols_token}
    tokens |= {m["principal"]["token"] for m in gateway.received if m["principal"]}
    parts = {part for token in tokens for part in token.split(".")[1:] if len(part) > 20}
    sealed_values = {m["principal"]["coa"]["v"] for m in gateway.received
                     if "v" in ((m["principal"] or {}).get("coa") or {})}
    key_forms = {form for material in seal_keys(aws).values() for form in (
        material.hex(), base64.b64encode(material).decode(), b64(material))}
    secrets_ = parts | sealed_values | key_forms
    log = Path(v["BACKEND_LOG"]).read_text(errors="replace")
    ledger = (state / "launchpad.db").read_bytes()
    for suffix in ("-wal", "-shm"):
        extra = state / f"launchpad.db{suffix}"
        ledger += extra.read_bytes() if extra.exists() else b""
    # the kept ID token is in the ledger by design (the provider's logout wants it back)
    in_ledger = {p for p in secrets_ if p.encode() in ledger} - set(id_token.split("."))
    nginx_logs = "".join(p.read_text(errors="replace") for p in (state / "nginx").rglob("*.log"))
    final = coa.state()
    coa_log = coa.log_file.read_text(errors="replace") + json.dumps(final["log"]) + json.dumps(
        final["traces"])
    function_log = json.dumps(function.lines)
    published = "".join(held["body"].decode(errors="replace") for name, held in aws.objects.items()
                        if name.endswith(".json"))
    check(f"none of the {len(tokens)} tokens of this walk (nor their claims / signature parts), "
          f"none of the {len(sealed_values)} sealed values and nothing of the seal key is in the "
          "backend log, the ledger, the nginx logs, COA's log lines or its trace records, the "
          "interceptor's own log lines or the bundles in the bucket",
          len(tokens) >= 12 and len(sealed_values) >= 12 and len(key_forms) == 3
          and not in_ledger
          and not any(p in log or p in nginx_logs or p in coa_log or p in function_log
                      or p in published for p in secrets_),
          {"tokens": len(tokens), "sealed": len(sealed_values), "in_ledger": len(in_ledger)})
    check("neither the backend log, COA's log nor the interceptor's holds a JWT at all",
          "eyJ" not in log and "eyJ" not in coa_log and "eyJ" not in function_log,
          [log.count("eyJ"), coa_log.count("eyJ"), function_log.count("eyJ")])
    with sqlite3.connect(state / "launchpad.db", timeout=30) as db:
        stored = [row[0] for row in db.execute(
            "SELECT refresh_token FROM oidc_sessions WHERE refresh_token IS NOT NULL")]
    # sealed = one Fernet token (url-safe base64, no dots); a JWT has two dots
    check("refresh tokens are in the ledger only sealed (no JWT in the column)",
          bool(stored) and all(value.startswith("gAAAA") and "." not in value
                               for value in stored), len(stored))
    check("the backend logs the delegation and the renewal by identifiers and reasons only, "
          "and says which way each turn's token travelled",
          "coa delegation: agent" in log and "token_unavailable" in log
          and "(sealed for the gateway)" in log
          and "(the gateway has no interceptor: nobody reads data through it)" in log
          and "carries a renewed principal token" in log, None)
    check("every call that reached COA was counted by its gate before anything else",
          final["gate_calls"] >= len(final["audit"]) - 1, [final["gate_calls"], len(final["audit"])])

    failed = [r for r in RESULTS if not r["ok"]]
    (out_dir / "results.json").write_text(json.dumps({
        "checks": RESULTS, "coa_audit": final["audit"], "coa_traces": final["traces"],
        "interceptor_decisions": function.decisions(),
        "runtime_turns": [{k: t[k] for k in ("arn", "session", "template")} for t in runtime.turns],
        "renewals": [{k: r.get(k) for k in ("session", "answer")} for r in runtime.renewals],
    }, indent=2, default=str))
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed; "
          f"results: {out_dir / 'results.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
