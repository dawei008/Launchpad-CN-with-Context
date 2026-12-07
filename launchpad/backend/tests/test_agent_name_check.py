"""Is an agent name free? (Without the check a taken name goes through the whole wizard
and is refused only by "create and deploy".)

``GET /api/agents/name-check?name=`` answers what ``POST /api/agents`` would say about the
name alone, with the same two rules and nothing written: a live agent of this workspace
holds it (a deleted agent's name is free again; a hidden holder is not named), or it belongs
to a system preset's family. The create route still decides — this only lets the form say it
while the name is typed.
"""

from __future__ import annotations

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.route_policy import PERM_AGENT_DELETE, PERM_AGENT_DEPLOY, ROUTE_POLICY, any_of
from app.models.ledger import Agent
from app.system_agents import presets
from tests.test_agents_api import SPEC


def _agent(name: str, status: str = "active", workspace: str = DEFAULT_WORKSPACE_ID) -> str:
    db = SessionLocal()
    try:
        row = Agent(workspace_id=workspace, name=name, method="zip_runtime", status=status,
                    spec={"name": name})
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def test_a_free_name_is_available(client):
    res = client.get("/api/agents/name-check", params={"name": "brand-new"})
    assert res.status_code == 200, res.text
    assert res.json() == {"name": "brand-new", "available": True, "reason": None,
                          "agent_id": None}


def test_a_live_agents_name_is_taken_and_names_its_holder(client):
    agent_id = _agent("taken-name")
    res = client.get("/api/agents/name-check", params={"name": "taken-name"})
    assert res.status_code == 200, res.text
    assert res.json() == {"name": "taken-name", "available": False, "reason": "exists",
                          "agent_id": agent_id}
    # … exactly when the create would refuse it
    create = client.post("/api/agents", json={**SPEC, "name": "taken-name"})
    assert create.status_code == 409 and create.json()["code"] == "agent.name_exists"


def test_a_deploying_or_failed_agent_still_holds_its_name_a_deleted_one_does_not(client):
    _agent("being-deployed", status="deploying")
    _agent("did-not-deploy", status="failed")
    _agent("was-deleted", status="deleted")
    for name, available in (("being-deployed", False), ("did-not-deploy", False),
                            ("was-deleted", True)):
        body = client.get("/api/agents/name-check", params={"name": name}).json()
        assert body["available"] is available, name


def test_another_workspaces_agent_does_not_take_the_name_here(client):
    _agent("elsewhere", workspace="ws-other")
    assert client.get("/api/agents/name-check",
                      params={"name": "elsewhere"}).json()["available"] is True


def test_a_presets_name_family_is_reserved(client):
    preset = next(iter(presets.PRESETS.values()))
    name = presets.family_base(preset)
    assert presets.reserved_for(name) is not None
    body = client.get("/api/agents/name-check", params={"name": name}).json()
    assert body == {"name": name, "available": False, "reason": "reserved", "agent_id": None}


def test_the_check_takes_one_name_and_writes_nothing(client):
    assert client.get("/api/agents/name-check").status_code == 422
    assert client.get("/api/agents/name-check", params={"name": ""}).status_code == 422
    assert client.get("/api/agents/name-check", params={"name": "x" * 200}).status_code == 422
    client.get("/api/agents/name-check", params={"name": "probe-only"})
    db = SessionLocal()
    try:
        assert db.query(Agent).filter(Agent.name == "probe-only").count() == 0
    finally:
        db.close()
    # still free for the create that follows
    assert client.get("/api/agents/name-check",
                      params={"name": "probe-only"}).json()["available"] is True


def test_the_check_is_for_the_people_the_agents_page_is_listed_for():
    """Not every member: it says whether a name is taken, a hidden agent's included."""
    assert ROUTE_POLICY[("GET", "/api/agents/name-check")] == any_of(
        PERM_AGENT_DEPLOY, PERM_AGENT_DELETE)
