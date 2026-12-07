"""The console shows and acts on this environment's gateways, not the account's.

A cloud account can hold the MCP gateways of several environments. A 工具与网关 page
that lists the account's gateways shows a member other environments' gateways, each with
its detail page and a 纳管 button; and a "managed" tag on the cloud resource, which every
environment of the account would write and read alike, counts another environment's
gateway as managed.

The rule (`services/gateway_ownership.py`, the memory page's rule for gateways):

* a gateway is this environment's when its bootstrap recorded it (`resources.gateway_id`)
  or a `managed_gateways` ledger row names it — written only when an ADMINISTRATOR adopts
  it. The account is not the boundary, and no tag is read or written;
* a member sees, by list and by id, the environment's gateways only: another gateway is
  absent from the list and answers the route's 404 — the account is not even listed for
  them; rate limits, target synchronization, the Registry import, a policy engine's
  attachment and an agent's gateway tools take an environment gateway only;
* an administrator is also shown the account's other gateways, apart
  (`unmanaged_gateways`), and may adopt one or release it again.
"""

from types import SimpleNamespace
from typing import Any

import pytest

import app.routers.agents as agents_router
import app.routers.governance as governance_router
import app.services.agentcore.client as agentcore_client
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import ManagedGateway
from app.services import governance, registry_console
from tests import accounts
from tests import test_visibility as tv
from tests.conftest import set_default_resources
from tests.test_conversation_privacy import _person

app, admin = tv.app, tv.admin

REGION, ACCOUNT = "cn-northwest-1", "111122223333"
OWN, OTHER, THIRD = "gw-own-0000000001", "gw-other-0000000002", "gw-third-0000000003"
NAMES = {OWN: "launchpad-gw-t1", OTHER: "launchpad-gw-zz", THIRD: "partner-tools"}
TARGET = "TARGET0001"


def _url(gateway_id: str) -> str:
    return f"https://{gateway_id}.gateway.bedrock-agentcore.{REGION}.amazonaws.com.cn/mcp"


def _gateway(gateway_id: str) -> dict[str, Any]:
    return {
        "gatewayId": gateway_id,
        "gatewayArn": f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{gateway_id}",
        "gatewayUrl": _url(gateway_id), "name": NAMES[gateway_id], "status": "READY",
        "protocolType": "MCP", "authorizerType": "AWS_IAM",
        "roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/gateway",
    }


class _NotFound(Exception):
    pass


class Control:
    """The AgentCore control plane of an account that holds three gateways. Every call is
    recorded; a method the console is not expected to use does not exist."""

    exceptions = SimpleNamespace(ResourceNotFoundException=_NotFound)

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def _note(self, operation: str, gateway_id: str = "") -> None:
        self.calls.append((operation, gateway_id))

    def touched(self, gateway_id: str) -> list[str]:
        return [op for op, gid in self.calls if gid == gateway_id]

    def list_gateways(self, **_kw: Any) -> dict[str, Any]:
        self._note("list_gateways")
        return {"items": [{"gatewayId": g, "name": NAMES[g], "protocolType": "MCP",
                           "status": "READY"} for g in NAMES]}

    def get_gateway(self, gatewayIdentifier: str) -> dict[str, Any]:
        self._note("get_gateway", gatewayIdentifier)
        if gatewayIdentifier not in NAMES:
            raise _NotFound(gatewayIdentifier)
        return _gateway(gatewayIdentifier)

    def list_gateway_targets(self, gatewayIdentifier: str, **_kw: Any) -> dict[str, Any]:
        self._note("list_gateway_targets", gatewayIdentifier)
        return {"items": [{"targetId": TARGET, "name": "orders", "status": "READY"}]}

    def get_gateway_target(self, gatewayIdentifier: str, targetId: str) -> dict[str, Any]:
        self._note("get_gateway_target", gatewayIdentifier)
        return {"targetId": targetId, "name": "orders", "status": "READY",
                "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": "https://x.test"}}}}

    def list_gateway_rate_limits(self, gatewayIdentifier: str, **_kw: Any) -> dict[str, Any]:
        self._note("list_gateway_rate_limits", gatewayIdentifier)
        return {"rateLimits": []}

    def get_gateway_rate_limit(self, gatewayIdentifier: str, rateLimitId: str) -> dict[str, Any]:
        self._note("get_gateway_rate_limit", gatewayIdentifier)
        return {"rateLimitId": rateLimitId, "dimensionKeys": ["targetName"]}

    def create_gateway_rate_limit(self, **kw: Any) -> dict[str, Any]:
        self._note("create_gateway_rate_limit", kw["gatewayIdentifier"])
        return {"rateLimitId": "rl-1", "gatewayIdentifier": kw["gatewayIdentifier"],
                "dimensionKeys": kw["dimensionKeys"], "entries": kw["entries"],
                "status": "CREATING"}

    def update_gateway_rate_limit(self, **kw: Any) -> dict[str, Any]:
        self._note("update_gateway_rate_limit", kw["gatewayIdentifier"])
        return {"rateLimitId": kw["rateLimitId"], "status": "UPDATING"}

    def delete_gateway_rate_limit(self, **kw: Any) -> dict[str, Any]:
        self._note("delete_gateway_rate_limit", kw["gatewayIdentifier"])
        return {"rateLimitId": kw["rateLimitId"], "status": "DELETING"}

    def synchronize_gateway_targets(self, **kw: Any) -> dict[str, Any]:
        self._note("synchronize_gateway_targets", kw["gatewayIdentifier"])
        return {"targets": [{"targetId": kw["targetIdList"][0], "status": "SYNCHRONIZING"}]}


RATE_LIMIT = {"dimension_keys": ["targetName"],
              "entries": [{"dimensions": {"targetName": "*"},
                           "requests": [{"rate": 60, "period": "minute"}]}]}


@pytest.fixture
def world(monkeypatch, app, admin):
    """ida builds agents and holds every member permission (`identity.manage` among them,
    which is not enough to 纳管); bob is a business user; carol an administrator."""
    _ida_id, ida = _person(app, "ida", permissions=accounts.BUILDER)
    _bob_id, bob = _person(app, "bob")
    _carol_id, carol = _person(app, "carol", role="admin")
    set_default_resources({"gateway_id": OWN, "gateway_url": _url(OWN),
                           "artifacts_bucket": "bucket"})
    control = Control()
    monkeypatch.setattr(governance_router, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(agentcore_client, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(registry_console, "control_client", lambda _ws=None: control)
    governance.invalidate_gateway_cache()
    yield SimpleNamespace(control=control, ida=ida, bob=bob, carol=carol, admin=admin)
    governance.invalidate_gateway_cache()


def _rows() -> set[str]:
    db = SessionLocal()
    try:
        return {row.gateway_id for row in db.query(ManagedGateway).filter(
            ManagedGateway.workspace_id == DEFAULT_WORKSPACE_ID)}
    finally:
        db.close()


def _gateway_routes(gateway_id: str) -> dict[str, tuple]:
    base = f"/api/governance/gateways/{gateway_id}"
    return {
        "detail": ("GET", base),
        "rate limits": ("GET", f"{base}/rate-limits"),
        "create a rate limit": ("POST", f"{base}/rate-limits", RATE_LIMIT),
        "update a rate limit": ("PUT", f"{base}/rate-limits/rl-1",
                                {"entries": RATE_LIMIT["entries"]}),
        "delete a rate limit": ("DELETE", f"{base}/rate-limits/rl-1"),
        "synchronize a target": ("POST", f"{base}/targets/{TARGET}/synchronize"),
        "its policy engine": ("GET", f"{base}/policy-engine"),
    }


def _ask(client, call: tuple):
    method, url, *body = call
    return client.request(method, url, json=body[0] if body else None)


# ── a member ─────────────────────────────────────────────────────────────────────────


def test_a_member_lists_the_environments_gateway_only(world):
    for client in (world.ida, world.bob):
        response = client.get("/api/governance/gateways?refresh=true")
        assert response.status_code == 200, response.text
        body = response.json()
        assert [g["id"] for g in body["gateways"]] == [OWN]
        assert body["gateways"][0]["managed"] is True
        assert body["unmanaged_gateways"] == []
        for foreign in (OTHER, THIRD):
            assert foreign not in response.text and NAMES[foreign] not in response.text
    # the account was not listed for them, and no other gateway was read
    assert ("list_gateways", "") not in world.control.calls
    assert world.control.touched(OTHER) == world.control.touched(THIRD) == []


def test_another_gateway_of_the_account_is_not_found_for_a_member(world):
    for name, call in _gateway_routes(OTHER).items():
        response = _ask(world.ida, call)
        assert response.status_code == 404, (name, response.status_code, response.text)
        assert response.json()["code"] in {"governance.gateway_not_found", "gateway.not_found"}
        assert NAMES[OTHER] not in response.text, name
    assert world.control.touched(OTHER) == [], "refused before the cloud was asked"
    # the same routes answer about the environment's own gateway
    for name in ("detail", "rate limits", "create a rate limit", "synchronize a target"):
        response = _ask(world.ida, _gateway_routes(OWN)[name])
        assert response.status_code in {200, 201, 202}, (name, response.text)


def test_adopting_a_gateway_is_an_administrators(world):
    for client in (world.ida, world.bob):
        for method in ("POST", "DELETE"):
            for gateway_id in (OTHER, OWN):
                response = client.request(
                    method, f"/api/governance/gateways/{gateway_id}/manage")
                assert response.status_code == 403, (method, gateway_id, response.text)
                assert response.json()["code"] == "auth.forbidden", response.text
    assert _rows() == set() and world.control.calls == []


def test_a_members_agent_cannot_be_given_another_gateway(world, monkeypatch):
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda _job_id: None)
    spec = {"name": "reaches-out", "method": "zip_runtime", "system_prompt": "p",
            "tools": [{"type": "gateway", "name": "orders",
                       "config": {"gateway_id": OTHER}}]}
    response = world.ida.post("/api/agents", json=spec)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "agent.gateway_tool_unbound", response.text
    assert response.json()["detail"]["reason"] == "foreign", response.text
    assert world.control.touched(OTHER) == []
    # once an administrator has adopted it, the same spec is accepted
    assert world.carol.post(f"/api/governance/gateways/{OTHER}/manage").status_code == 200
    accepted = world.ida.post("/api/agents", json=spec)
    assert accepted.status_code == 202, accepted.text


def test_the_registry_import_offers_and_takes_the_environments_gateways_only(world):
    preview = world.ida.get("/api/registry/import-gateway/preview")
    assert preview.status_code == 200, preview.text
    assert [g["gateway_id"] for g in preview.json()["gateways"]] == [OWN]
    assert NAMES[OTHER] not in preview.text
    refused = world.ida.post("/api/registry/import-gateway", json={"gateway_id": OTHER})
    assert refused.status_code == 404, refused.text
    assert refused.json()["code"] == "governance.gateway_not_found"
    assert world.control.touched(OTHER) == []


# ── an administrator ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_an_administrator_is_shown_the_accounts_other_gateways_apart(world, who):
    body = getattr(world, who).get("/api/governance/gateways?refresh=true").json()
    assert [g["id"] for g in body["gateways"]] == [OWN]
    others = {g["id"]: g for g in body["unmanaged_gateways"]}
    assert set(others) == {OTHER, THIRD}
    assert all(g["managed"] is False for g in others.values())
    assert others[OTHER]["name"] == NAMES[OTHER]
    # listed, not opened: nothing of another gateway is read until it is adopted
    assert world.control.touched(OTHER) == world.control.touched(THIRD) == []


def test_an_administrator_adopts_a_gateway_and_releases_it(world):
    adopted = world.carol.post(f"/api/governance/gateways/{OTHER}/manage")
    assert adopted.status_code == 200 and adopted.json() == {
        "gateway_id": OTHER, "managed": True}, adopted.text
    assert _rows() == {OTHER}
    # a ledger record, never a write on the cloud resource
    assert set(world.control.touched(OTHER)) == {"get_gateway"}
    listed = world.ida.get("/api/governance/gateways?refresh=true").json()
    assert {g["id"] for g in listed["gateways"]} == {OWN, OTHER}
    for name in ("detail", "rate limits", "create a rate limit", "synchronize a target"):
        response = _ask(world.ida, _gateway_routes(OTHER)[name])
        assert response.status_code in {200, 201, 202}, (name, response.text)
    preview = world.ida.get("/api/registry/import-gateway/preview").json()
    assert {g["gateway_id"] for g in preview["gateways"]} == {OWN, OTHER}
    # adopting twice records it once; a gateway that does not exist is not adopted
    assert world.carol.post(f"/api/governance/gateways/{OTHER}/manage").status_code == 200
    assert _rows() == {OTHER}
    missing = world.carol.post("/api/governance/gateways/gw-missing-0000000001/manage")
    assert missing.status_code == 404 and _rows() == {OTHER}, missing.text

    released = world.carol.delete(f"/api/governance/gateways/{OTHER}/manage")
    assert released.status_code == 200 and released.json() == {
        "gateway_id": OTHER, "managed": False}, released.text
    assert _rows() == set()
    assert world.ida.get(f"/api/governance/gateways/{OTHER}").status_code == 404
    still = world.carol.get("/api/governance/gateways?refresh=true").json()
    assert {g["id"] for g in still["unmanaged_gateways"]} == {OTHER, THIRD}


def test_the_environments_own_gateway_cannot_be_released(world):
    response = world.carol.delete(f"/api/governance/gateways/{OWN}/manage")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "governance.gateway_platform"
    body = world.ida.get("/api/governance/gateways?refresh=true").json()
    assert [g["id"] for g in body["gateways"]] == [OWN]


def test_an_administrator_opens_another_gateway_only_to_decide_on_it(world):
    """Its detail, so that adopting is an informed act — nothing else before it is adopted."""
    detail = world.carol.get(f"/api/governance/gateways/{OTHER}")
    assert detail.status_code == 200 and detail.json()["managed"] is False, detail.text
    for name in ("rate limits", "create a rate limit", "update a rate limit",
                 "delete a rate limit", "synchronize a target"):
        response = _ask(world.carol, _gateway_routes(OTHER)[name])
        assert response.status_code == 404, (name, response.text)
    mutations = {"create_gateway_rate_limit", "update_gateway_rate_limit",
                 "delete_gateway_rate_limit", "synchronize_gateway_targets"}
    assert not mutations & set(world.control.touched(OTHER))
    attach = world.carol.put(f"/api/governance/gateways/{OTHER}/policy-engine",
                             json={"engine_id": "pe-none", "mode": "LOG_ONLY"})
    assert attach.status_code == 404, attach.text
    assert attach.json()["code"] == "gateway.not_found", attach.text
