#!/usr/bin/env python3
"""COA's dedicated MCP service for `delegation.py`: the real code, on loopback.

Run with COA's interpreter (`coa/.venv/bin/python`, after `uv sync --frozen --all-packages`
in `coa/`); `delegation.py` starts and stops it. It assembles the service runtime the way its
container does and the way COA's own gate does (`coa/idp/scripts/verify_end_user.py`, from
which the assembly below is taken), against the Keycloak `env.sh up` started.

Real: `coa_mcp` — FastMCP over its HTTP transport, the six service tools, the pin, the option
allow-list, `EndUserVerifier` (signature against this Keycloak's keys over TLS, issuer,
audience, authorized party, lifetime, `userSub`, the `userinfo` confirmation), the grant
resolver with the seed Cedar policies, the audit line; the service identity (a client the
platform's initializer creates here) and its client-credentials token; `coa_serve`'s own
verification of the token it is handed, its decision of the trace record's entry and subject
(`coa_serve.main._query_trace_recorder`) and the record it stores
(`QueryTraceStore` / `build_record`).

Stand-ins: the grants table (a dictionary the driver sets), serve's query engine (it answers
with who it verified the caller to be), the two DynamoDB tables (call gate, trace history),
and SSM (it returns this environment's values). Nothing here reaches AWS.

A token sealed for this runtime (mcp-service-identity.md, section 3a) is opened by the product's own
`KmsOpener` at the driver's loopback KMS (`--kms-endpoint`), as this runtime's role
(`--access-key`), with the keys of `--user-token-keys`; which form is taken is the control
item's `userTokenForm`, which the driver writes the way an operator would and the
product's own reader (`service_mode.sealed_only`) reads at every call.

Control (loopback, for the driver): `GET /state` (audit lines, serve's calls, stored trace
records, counters, every request body this runtime received — what AgentCore's application
log of it would hold as `request_payload` — and how often KMS was asked), `GET /needles`
(the tokens serve was handed: for the driver's leak search, never written), `POST /grants`,
`POST /clock` (move the verifier's clock forward), `POST /token-form` (the control item's
attribute as DynamoDB would hold it, or `null` for none), `POST /keys`.
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PARSER = argparse.ArgumentParser()
PARSER.add_argument("--coa", required=True, help="the coa/ directory of the checkout")
PARSER.add_argument("--issuer", required=True)
PARSER.add_argument("--ca-file", required=True)
PARSER.add_argument("--keycloak-internal", required=True)
PARSER.add_argument("--entry-origin", required=True)
PARSER.add_argument("--realm", required=True)
PARSER.add_argument("--bootstrap-secret-file", required=True)
PARSER.add_argument("--namespace", required=True)
PARSER.add_argument("--ready-file", required=True)
PARSER.add_argument("--log-file", required=True)
PARSER.add_argument("--kms-endpoint", default="")
PARSER.add_argument("--user-token-keys", default="")
PARSER.add_argument("--access-key", default="e2e-none")
ARGS = PARSER.parse_args()

JWKS = f"{ARGS.issuer}/protocol/openid-connect/certs"
DELEGATED = "coa-mcp-delegated"
SERVICE_AUDIENCE = "coa-mcp-service"
# The runtimes' settings, before their modules are imported (they read some at import).
os.environ.update({
    "AWS_REGION": "cn-northwest-1", "AWS_DEFAULT_REGION": "cn-northwest-1",
    "AWS_EC2_METADATA_DISABLED": "true", "AWS_ACCESS_KEY_ID": ARGS.access_key,
    "AWS_SECRET_ACCESS_KEY": "e2e-none", "NO_PROXY": "*", "no_proxy": "*",
    "ROLES_TABLE_NAME": "roles-table", "SCL_MCP_MODE": "true",
    # serve behind a service runtime: IAM inbound, its own verification of the forwarded token
    "AGENTCORE_INBOUND_AUTH": "iam", "JWT_ISSUER_URL": ARGS.issuer,
    "JWT_CLIENT_ID": f"coa-web,{SERVICE_AUDIENCE},{DELEGATED}", "JWT_JWKS_URI": JWKS,
    "COA_DELEGATED_AUDIENCE": DELEGATED,
    # the CA the two products share: for the keys and for serve's verifier
    "COA_OIDC_CA_BUNDLE_FILE": ARGS.ca_file,
})
os.environ.pop("COA_OIDC_CA_BUNDLE_PEM", None)
if ARGS.kms_endpoint:
    os.environ["AWS_ENDPOINT_URL_KMS"] = ARGS.kms_endpoint
os.environ.pop("MCP_SERVICE_PRINCIPAL", None)
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(ARGS.coa) / "idp" / "init"))

import coa_authorization  # noqa: E402
import idp_init  # noqa: E402
import structlog  # noqa: E402
import uvicorn  # noqa: E402
from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER  # noqa: E402
from coa_mcp import sealed_token, server, service_mode  # noqa: E402
from coa_mcp.auth import grant_resolver  # noqa: E402
from coa_mcp.end_user import EndUserVerifier  # noqa: E402
from coa_mcp.service_mode import ServiceConfig, ServiceControl  # noqa: E402
from coa_mcp.service_tools import TOOL_NAMES, ServiceFastMCP, register_service_tools  # noqa: E402
from coa_serve import auth as serve_auth  # noqa: E402
from coa_serve import main as serve_main  # noqa: E402
from coa_serve import query_trace_store  # noqa: E402
from coa_serve.role_resolver import ResolvedProfile  # noqa: E402

CA_PEM = Path(ARGS.ca_file).read_text()
POLICIES = "\n".join(
    path.read_text() for path in sorted((Path(coa_authorization.__file__).parent / "seed").glob("*.cedar")))
LOG_LINES: list[dict[str, Any]] = []
LOG_FILE = open(ARGS.log_file, "a", buffering=1)  # noqa: SIM115 — lives as long as the process


def _capture(_logger: Any, _name: str, event: dict[str, Any]) -> dict[str, Any]:
    LOG_LINES.append(json.loads(json.dumps(event, default=str)))
    return event


structlog.configure(
    processors=[structlog.contextvars.merge_contextvars, structlog.processors.add_log_level,
                _capture, structlog.processors.JSONRenderer()],
    logger_factory=structlog.PrintLoggerFactory(file=LOG_FILE), cache_logger_on_first_use=False)


class Ssm:
    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        return {"Parameter": {"Value": CA_PEM}}


class Clock:
    ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


class Table:
    """The trace-history table: what `QueryTraceStore` writes is kept as it was sent."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.items.append(json.loads(json.dumps(kwargs["Item"], default=str)))
        return {}


class State:
    grants: dict[str, dict[str, Any]] = {}
    serve_calls: list[dict[str, Any]] = []
    gate_calls = 0
    clock = Clock()
    traces = Table()
    principal = ""
    # the control item's `userTokenForm` as DynamoDB holds it (None: no such attribute), the
    # keys of the configuration, every request body received, the tokens serve was handed
    token_form: Any = None
    keys: list[str] = list(sealed_token.key_arns(ARGS.user_token_keys))
    payloads: list[str] = []
    serve_tokens: list[str] = []


def resolve_profile(user_id: str, groups: list[str], namespace: str = "", email: str = "") -> ResolvedProfile:
    keys = [f"sub:{user_id}", *([f"email:{email}"] if email else []), *(f"group:{g}" for g in groups)]
    found = [State.grants[key] for key in keys if key in State.grants]
    return ResolvedProfile(
        user_id=user_id, groups=groups, email=email,
        global_roles=[role for grant in found for role in grant.get("global_roles", [])],
        resource_roles=[role for grant in found for role in grant.get("resource_roles", [])],
    )


class Serve:
    """Serve's inbound side as deployed — its verification of the forwarded token, its trace
    recorder — in front of a query engine that says who is asking."""

    async def invoke(self, payload: dict, token: str, *, runtime_session_id: str | None = None) -> dict:
        State.serve_tokens.append(token)
        context = SimpleNamespace(request_headers={FORWARDED_TOKEN_HEADER.lower(): token})
        try:
            claims = serve_auth.TokenClaims._from_forwarded_token(context)
        except serve_auth.InboundIdentityError as exc:
            State.serve_calls.append({"refused": str(exc)})
            return {"error": "Unauthorized", "message": str(exc), "requestId": "r", "statusCode": 401}
        request_id = f"req-{len(State.serve_calls) + 1:04d}"
        seen: dict[str, Any] = {
            "subject": claims.user_id, "email": claims.email, "groups": claims.groups,
            "delegated": claims.delegated, "callerRef": payload.get("callerRef"),
            "runtime_session_id": runtime_session_id, "requestId": request_id,
            "action": payload.get("action"),
        }
        State.serve_calls.append(seen)
        if payload.get("action") is None and payload.get("namespace"):
            # a query: the record serve stores for it, decided and written by serve's own code
            profile = resolve_profile(claims.user_id, list(claims.groups), payload["namespace"],
                                      claims.email or "")
            request = serve_main.InvokeRequest(
                query=payload.get("query", ""), namespace=payload["namespace"],
                profile={"userId": claims.user_id, **({"email": claims.email} if claims.email else {})},
                options=payload.get("options", {}))
            recorder = serve_main._query_trace_recorder(
                payload, request, request_id, profile, claims.user_id, streaming=False,
                delegated=claims.delegated)
            if recorder is not None:
                trace = SimpleNamespace(steps_with_offsets=[])
                result = SimpleNamespace(tier=1, synthesized_answer="42", metadata={})
                await recorder.answered(trace, result, total_ms=5,
                                        asker_visibility=SimpleNamespace(source=True, ontology=True))
                seen["trace_written"] = True
        return {"result": {"askedBy": claims.email or claims.user_id}, "requestId": request_id}


class Gate:
    """The call gate's two steps, in place of the shared table. `control` is the read of the
    identity's control item at the start of a call — that item, not the deployment's
    configuration, says which namespace the service opens — and `admit` is the count."""

    def control(self) -> ServiceControl:
        item = {} if State.token_form is None else {
            service_mode.USER_TOKEN_FORM_ATTRIBUTE: State.token_form}
        return ServiceControl(
            namespaces=(ARGS.namespace,), calls_per_minute=600, calls_per_day=100000,
            sealed_only=service_mode.sealed_only(item))

    def admit(self, control: ServiceControl, now: float | None = None) -> None:
        State.gate_calls += 1


class CountedKms:
    """The runtime's own KMS client, counted: how often the key service was asked."""

    calls = 0

    def __init__(self) -> None:
        self._client: Any = None

    def decrypt(self, **request: Any) -> Any:
        import boto3
        from botocore.config import Config

        if self._client is None:
            self._client = boto3.client("kms", config=Config(
                connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1}))
        CountedKms.calls += 1
        return self._client.decrypt(**request)


# the product's own opener — it names the key in every request — over the keys the driver
# configures (two only while a key is being replaced)
OPENER = sealed_token.KmsOpener(lambda: State.keys, CountedKms())


class Recorded:
    """What reaches the runtime, kept as it came: the body of every request (ASGI)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks: list[bytes] = []

        async def kept() -> dict:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    State.payloads.append(b"".join(chunks).decode(errors="replace"))
            return message

        await self.app(scope, kept, send)


def build() -> Any:
    """The service identity as the initializer makes it, and the runtime around it."""
    config = idp_init.config_from_env({
        "IDP_BASE_URL": ARGS.keycloak_internal, "IDP_ENTRY_ORIGIN": ARGS.entry_origin,
        "IDP_REALM": ARGS.realm, "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap",
        "IDP_BOOTSTRAP_CLIENT_SECRET": Path(ARGS.bootstrap_secret_file).read_text().strip()})
    admin = idp_init.KeycloakAdmin(config)
    name = "lpe2e"
    internal_id, _created = idp_init.ensure_service_client(admin, config, name)
    idp_init.set_service_client_enabled(admin, config, name, True)
    State.principal = idp_init.service_account_subject(admin, config, internal_id)
    # What the serve stack writes from the deployment's `mcp_service_identities`: serve tells a
    # service identity from a person by this configuration (not by a role the principal holds),
    # and files its calls under the entry `mcp-service`.
    os.environ["QUERY_TRACE_SERVICE_LABELS"] = json.dumps({State.principal: name})
    service_config = ServiceConfig(
        principal=State.principal,
        table_name="local-e2e-calls", runtime_arn_parameter="/local/e2e/runtime-arn",
        runtime_name="local_e2e_mcp_svc_launchpad", ca_parameter="/local/e2e/entry/ca-certificate",
        user_issuer=ARGS.issuer, user_audience=DELEGATED,
        # Given, not derived: the MCP service builds no address of its own.
        user_userinfo_url=f"{ARGS.issuer}/protocol/openid-connect/userinfo",
        user_authorized_parties=(idp_init.LAUNCHPAD_CLIENT_ID,), user_jwks_uri=JWKS,
    )
    # the service runtime builds no token of its own (a call without a user token is
    # refused), so nothing here trades the service client's credentials

    import coa_serve.role_resolver as role_resolver

    role_resolver.resolve_profile = resolve_profile  # type: ignore[assignment]
    grant_resolver._load_policies = lambda *_: (POLICIES, {"default"})  # type: ignore[assignment]
    grant_resolver._ROLES_TABLE = "roles-table"
    serve_main._query_trace_store = query_trace_store.QueryTraceStore(
        "local-e2e-traces", write_table=State.traces, read_table=State.traces)
    # ... and, as the product's own factory does after building the store, the service
    # identities of the deployment: read from the variable set above
    serve_main._query_trace_store.service_labels = query_trace_store.service_labels_from_environment()
    serve_main._query_trace_store.service_subjects = query_trace_store.service_subjects_from_environment()
    server.service_config = service_config
    server._get_cm_client = lambda: Serve()  # type: ignore[assignment]
    mcp = ServiceFastMCP(service_config, name="coa", stateless_http=True)
    for tool in TOOL_NAMES:
        mcp.add_tool(getattr(server, tool), name=tool)
    register_service_tools(
        mcp, service_config, stock={tool: getattr(server, tool) for tool in TOOL_NAMES},
        gate=Gate(),  # type: ignore[arg-type]
        verifier=EndUserVerifier(service_config, ssm_client=Ssm(), clock=State.clock,
                                 token_opener=OPENER))
    return mcp


class Control(http.server.BaseHTTPRequestHandler):
    def _answer(self, document: Any) -> None:
        body = json.dumps(document, default=str).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._answer({
            "principal": State.principal, "gate_calls": State.gate_calls,
            "audit": [line for line in LOG_LINES if line.get("event") == "mcp_service_call"],
            "log": LOG_LINES, "serve": State.serve_calls, "traces": State.traces.items,
            "payloads": State.payloads, "kms_calls": CountedKms.calls,
            **({"serve_tokens": State.serve_tokens} if self.path == "/needles" else {})})

    def do_POST(self) -> None:  # noqa: N802
        document = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        if self.path == "/grants":
            State.grants = document
        elif self.path == "/clock":
            State.clock.ahead = float(document.get("ahead", 0.0))
        elif self.path == "/token-form":
            State.token_form = document.get("attribute")
        elif self.path == "/keys":
            State.keys[:] = sealed_token.key_arns(" ".join(document["keys"]))
        self._answer({"ok": True})

    def log_message(self, *args: Any) -> None:
        pass


def main() -> None:
    mcp = build()
    control = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Control)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    config = uvicorn.Config(Recorded(mcp.streamable_http_app()), host="127.0.0.1", port=0,
                            log_level="warning")
    service = uvicorn.Server(config)

    async def run() -> None:
        task = asyncio.create_task(service.serve())
        while not service.started:
            await asyncio.sleep(0.05)
        port = service.servers[0].sockets[0].getsockname()[1]
        Path(ARGS.ready_file).write_text(json.dumps({
            "mcp": f"http://127.0.0.1:{port}/mcp",
            "control": f"http://127.0.0.1:{control.server_address[1]}",
            "principal": State.principal, "pid": os.getpid()}))
        await task

    asyncio.run(run())


if __name__ == "__main__":
    main()
