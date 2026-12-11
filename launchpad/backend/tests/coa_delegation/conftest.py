"""Fixtures of the COA delegation suite (docs/cn/interfaces/coa-delegation.md):
a console with unified sign-in against the fake provider, an AgentCore data plane that
records what a turn sends, the principal carrier switched on, and a Harness agent that
declares tools of the COA target."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import create_app
from app.models.ledger import Agent, OidcSession, User
from app.policy.interceptor import core, handler
from app.policy.interceptor.bundle import BundleSource, bundle_key, pointer, pointer_key
from app.services import (
    aws_clients,
    coa_seal,
    oidc,
    policy_bundle,
    policy_gateway_state,
    principal_mint,
    principal_token,
)
from app.services import invoke as invoke_service
from app.services.policy_entities import Principal
from tests import oidc_fakes
from tests.conftest import ws_ctx
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER
from tests.policy_fakes import FakeS3, publish_seal_keys
from tests.policy_principal.conftest import signer  # noqa: F401 — the hub token's test key
from tests.policy_principal.test_principal_token import StubKms

ADMIN = {"username": "operator", "password": "s3cret-pass"}
ADA = {"sub": "sub-ada", "email": "ada@acme-corp.com", "preferred_username": "ada", "sid": "sid-a"}
BOB = {"sub": "sub-bob", "email": "bob@acme-corp.com", "preferred_username": "bob", "sid": "sid-b"}
GATEWAY_URL = "https://gw-t1.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp"
ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/agent-abc"
COA_TOOLS = ["coa___query", "coa___list_metrics"]
COA_REF = {"type": "gateway", "name": "coa", "config": {"tools": COA_TOOLS}}
HR_REF = {"type": "gateway", "name": "hr-database", "config": {}}
SESSION = "s" * 40


def synthetic_jwt(subject: str, *, alg: str = "RS256", **claims) -> str:
    """Three base64url segments shaped like a token, assembled so the suite holds no
    literal that looks like a credential."""
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    signature = base64.urlsafe_b64encode(f"signature-of-{subject}".encode()).decode().rstrip("=")
    return f"{part({'alg': alg, 'kid': 'k1'})}.{part({'sub': subject, **claims})}.{signature}"


class Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class DataPlane:
    """``InvokeAgentRuntime`` as the invoke chain calls it: every request is kept."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def invoke_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"response": Body(b'{"result": "ok"}'), "contentType": "application/json"}

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(call["payload"]) for call in self.calls]

    def coa(self, index: int = -1) -> dict[str, Any] | None:
        return (self.payloads()[index].get("launchpad") or {}).get("coa")


@pytest.fixture
def provider(monkeypatch) -> oidc_fakes.FakeProvider:
    yield oidc_fakes.FakeProvider().install(monkeypatch)
    oidc.reset_cache()


@pytest.fixture
def app(monkeypatch, provider):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN["password"])
    monkeypatch.setenv("LAUNCHPAD_PUBLIC_BASE_URL", CONSOLE)
    monkeypatch.setenv("LAUNCHPAD_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("LAUNCHPAD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    get_settings.cache_clear()
    yield create_app()
    get_settings.cache_clear()


def console(app) -> TestClient:
    return TestClient(app, base_url=CONSOLE, follow_redirects=False)


@pytest.fixture
def browser(app):
    with console(app) as client:
        yield client


@pytest.fixture
def admin(app):
    with console(app) as client:
        assert client.post("/api/auth/login", json=ADMIN).status_code == 200
        yield client


def sso(client, provider, **claims):
    """One full sign-in at the provider; returns the callback's response."""
    start = client.get("/api/auth/oidc/login")
    assert start.status_code == 302, start.text
    return client.get("/api/auth/oidc/callback",
                      params=provider.authorize(start.headers["location"], **claims))


def user_of(sub: str) -> User:
    db = SessionLocal()
    try:
        row = db.query(User).filter(User.idp_subject == sub).one()
        db.expunge(row)
        return row
    finally:
        db.close()


def signed_in(client, provider, admin, claims=ADA) -> User:
    """`claims`' identity with an approved account and a live session on `client`."""
    assert sso(client, provider, **claims).status_code == 302
    user = user_of(claims["sub"])
    if user.status != "active":
        # the two permissions a replay is started with: its credential lasts only while its
        # initiator still holds the one it was started with (`eval_tokens.OWNER_PERMISSIONS`)
        body = {"status": "active", "workspace_ids": [DEFAULT_WORKSPACE_ID],
                "permissions": {"eval.run": True, "agents.deploy": True}}
        assert admin.patch(f"/api/users/{user.id}", json=body).status_code == 200
        assert sso(client, provider, **claims).headers["location"] == "/"
    return user_of(claims["sub"])


def principal_of(user: User) -> Principal:
    identity = type("I", (), {"username": user.username, "role": user.role,
                              "user_id": user.id})()
    return Principal.from_identity(identity)


def oidc_rows(user_id: str) -> list[OidcSession]:
    db = SessionLocal()
    try:
        rows = db.query(OidcSession).filter(OidcSession.user_id == user_id).order_by(
            OidcSession.created_at).all()
        for row in rows:
            db.expunge(row)
        return rows
    finally:
        db.close()


def make_agent(method: str = "harness", *, tools: list | None = None, name: str = "analyst",
               template: str | None = None, protocol: str = "http") -> Agent:
    spec: dict[str, Any] = {"protocol": protocol, "system_prompt": "hi",
                            "tools": [COA_REF] if tools is None else tools}
    if template:
        spec["harness_template"] = template
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=name, method=method,
                      status="active", arn=ARN, resource_id="agent-abc", spec=spec)
        db.add(agent)
        db.commit()
        db.refresh(agent)
        db.expunge(agent)
        return agent
    finally:
        db.close()


GW, BUCKET = "gw-t1", "launchpad-artifacts-t1"
GW_ARN = f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:gateway/{GW}"
FUNCTION = "arn:aws-cn:lambda:cn-northwest-1:111122223333:function:launchpad-policy-interceptor-t1"
WS = ws_ctx({"gateway_url": GATEWAY_URL, "gateway_id": GW, "artifacts_bucket": BUCKET},
            region="cn-northwest-1")


@pytest.fixture
def data(monkeypatch) -> DataPlane:
    plane = DataPlane()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: plane)
    return plane


@pytest.fixture
def carrier_on(signer, monkeypatch, app):  # noqa: F811 — the fixture, not the import
    """The principal carrier on for every workspace (the deployed setting), hub key stubbed."""
    stub = StubKms(signer)
    principal_mint.reset_signer()
    monkeypatch.setattr(principal_token, "hub_signer",
                        lambda: principal_token.KmsSigner(stub, "alias/launchpad-principal"))
    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", True)
    yield stub
    principal_mint.reset_signer()


def turn(agent: Agent, principal: Principal | None, *, session_id: str = SESSION, **kwargs):
    kwargs.setdefault("actor_id", "default")  # the chain takes no default actor
    return invoke_service.invoke_agent_text(agent, "hi", session_id=session_id,
                                            principal=principal, workspace=WS, **kwargs)


# ── a gateway with its interceptor: the hub seals, the function's own code opens ──────

@pytest.fixture
def s3(monkeypatch) -> FakeS3:
    fake = FakeS3()
    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **kw: fake)
    coa_seal.reset_cache()
    yield fake
    coa_seal.reset_cache()


@pytest.fixture
def attached(s3, app, coa_target):
    """The gateway's interceptor is verified attached (the ledger row the attach step
    writes), the gateway has its first seal key and a live bundle names it."""
    with SessionLocal() as db:
        policy_gateway_state.record_attach(db, GW, FUNCTION)
        db.commit()
    coa_seal.ensure(WS, BUCKET, GW)
    publish_seal_keys(WS, BUCKET, GW)
    return s3


class Interceptor:
    """The Lambda's own code over the bundle the hub would publish for this gateway: the
    hub's public key, the agent's role, the seal keys in the bucket."""

    def __init__(self, s3: FakeS3, kms, agent, *, mode: str | None = None) -> None:
        from app.services import agent_iam

        role = agent_iam.role_name_for(agent.name, agent.id, "t1")
        self.arn = f"arn:aws-cn:iam::111122223333:role/{role}"
        signer_ = principal_mint._signer()
        raw = policy_bundle.build_gateway_bundle(
            gateway_id=GW, gateway_arn=GW_ARN, version=1, env="t1",
            hub_role="launchpad-cn-ops-cn-northwest-1-t1",
            pubkeys={signer_.kid: signer_.public_spki_b64()},
            role_map={role: {"agent_id": agent.id, "ws": agent.workspace_id,
                             "method": agent.method, "system": False,
                             "byoc": False, "exempt": False}},
            attachment=None, endpoints=["10.0.0.1:7443"], shards=1,
            seal_keys=coa_seal.bundle_kids(WS, BUCKET, GW))
        objects = {bundle_key(GW, 1): json.dumps(raw).encode(),
                   pointer_key(GW): json.dumps(pointer(GW, 1, "t")).encode(),
                   raw["engine"]["key_s3_key"]: bytes(32)}
        self.lines: list[dict] = []

        def fetch(bucket: str, key: str) -> bytes:
            if key in objects:
                return objects[key]
            return s3.objects[(bucket, key)]

        self.deps = core.Deps(source=BundleSource(bucket=BUCKET, gateway_id=GW, fetch=fetch),
                              engine=lambda *_a, **_k: None, audit=self.lines.append)

    def call(self, principal_token: str | None, *, carried: dict | None = None,
             tool: str = "coa___query", arn: str | None = None) -> dict:
        meta = dict(carried or {})
        if principal_token is not None:
            meta["launchpad/principal"] = principal_token
        event = {"mcp": {"gatewayRequest": {
            "context": {"identity": {"awsPrincipalArn": arn or self.arn}},
            "body": {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": tool, "arguments": {"query": "revenue"},
                                "_meta": meta}}}}}
        context = SimpleNamespace(aws_request_id="r", client_context=SimpleNamespace(
            custom={"GATEWAY_ARN": GW_ARN, "REQUEST_ID": "r"}))
        return handler.handle(event, context, self.deps)["mcp"]


def principal_token_of(data: DataPlane, index: int = -1) -> str:
    return data.payloads()[index]["launchpad"]["principal"]


def at_gateway(data: DataPlane, agent: Agent, s3_: FakeS3, kms: Any, index: int = -1) -> dict:
    """``_meta`` of a COA call as COA would receive it: what the gateway's interceptor makes
    of the principal token of the turn's Runtime request."""
    out = Interceptor(s3_, kms, agent).call(principal_token_of(data, index))
    assert "transformedGatewayRequest" in out, out
    return out["transformedGatewayRequest"]["body"]["params"]["_meta"]


def why_of(data: DataPlane, index: int = -1) -> str | None:
    """The reason the turn's principal token states for sealing no token."""
    from app.policy.contracts import codec

    coa = codec.decode_unverified(principal_token_of(data, index))[1].get("coa") or {}
    return coa.get("why")


@pytest.fixture
def coa_target(monkeypatch):
    """The interceptor knows which target is the data service."""
    monkeypatch.setenv(core.COA_TARGET_ENV, "coa")


# ── the data service's key (amendment 20): the token encrypted for it before the seal ───

DATA_KEY = "arn:aws-cn:kms:cn-northwest-1:111122223333:key/11111111-2222-4333-8444-555555555555"


class DataKms:
    """The key service as the hub sees it (``Encrypt`` under a context, an answer that
    names the key) and — ``opened`` — as the data service does: ``Decrypt`` under the
    envelope's own context, then the unpacking. Its ciphertext is 214 bytes longer than its
    plaintext, as the real service's was measured to be. ``requests`` and ``blobs`` are
    what a leak walk searches for."""

    OVERHEAD = 214

    def __init__(self) -> None:
        import os

        self.material = os.urandom(32)
        self.requests: list[dict] = []
        self.blobs: list[bytes] = []
        self.fail: Exception | None = None
        self.answers_as: str | None = None

    def encrypt(self, **request):
        import os

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        nonce = os.urandom(12)
        aad = json.dumps(request["EncryptionContext"], sort_keys=True).encode()
        blob = bytes(self.OVERHEAD - 28) + nonce + AESGCM(self.material).encrypt(
            nonce, request["Plaintext"], aad)
        self.blobs.append(blob)
        return {"KeyId": self.answers_as or request["KeyId"], "CiphertextBlob": blob,
                "EncryptionAlgorithm": "SYMMETRIC_DEFAULT"}

    def opened(self, envelope: str) -> tuple[str, dict[str, str]]:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        from app.policy.contracts import codec

        prefix, head, blob = envelope.split(".")
        assert prefix == "lpe1"
        context = json.loads(codec.b64url_decode(head))
        raw = codec.b64url_decode(blob)[self.OVERHEAD - 28:]
        plaintext = AESGCM(self.material).decrypt(
            raw[:12], raw[12:], json.dumps(context, sort_keys=True).encode())
        return codec._unpack(plaintext), context


@pytest.fixture
def data_kms(monkeypatch) -> DataKms:
    from app.services import coa_data_seal

    fake = DataKms()
    monkeypatch.setattr(coa_data_seal, "_kms", lambda: fake)
    return fake


@pytest.fixture
def data_key(attached, data_kms) -> DataKms:
    """The attach step recorded the data service's key for the suite's gateway."""
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, GW, DATA_KEY)
    return data_kms
