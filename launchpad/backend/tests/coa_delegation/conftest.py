"""Fixtures of the COA delegation suite (docs/cn/interfaces/coa-delegation.md):
a console with unified sign-in against the fake provider, an AgentCore data plane that
records what a turn sends, the principal carrier switched on, and a Harness agent that
declares tools of the COA target."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.main import create_app
from app.models.ledger import Agent, OidcSession, User
from app.services import invoke as invoke_service
from app.services import oidc, principal_mint, principal_token
from app.services.policy_entities import Principal
from tests import oidc_fakes
from tests.conftest import ws_ctx
from tests.oidc_fakes import CLIENT_SECRET, CONSOLE, ISSUER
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


WS = ws_ctx({"gateway_url": GATEWAY_URL, "gateway_id": "gw-t1"}, region="cn-northwest-1")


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
