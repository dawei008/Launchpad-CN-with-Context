"""request bodies the console builds refuse unknown keys (422
``validation.invalid_request`` naming the key), while specs READ BACK from the ledger stay
tolerant — a stored row may carry a key that is not a field of the spec."""

import pytest
from pydantic import ValidationError

import app.routers.agents as agents_router
from app.schemas.agent import AgentSpec, AgentSpecRequest
from tests.test_chat_session_stop import make_agent

SPEC = {"name": "extra-check", "method": "zip_runtime", "system_prompt": "You help."}


@pytest.fixture
def no_real_deploy(monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda jid: launched.append(jid))
    return launched


def _extra_keys(body: dict) -> list[str]:
    return [e["loc"][-1] for e in body["detail"] if e["type"] == "extra_forbidden"]


def test_create_agent_refuses_an_unknown_top_level_key(client, no_real_deploy):
    res = client.post("/api/agents", json={**SPEC, "frobnicate": 1})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "validation.invalid_request"
    assert _extra_keys(body) == ["frobnicate"]
    assert no_real_deploy == []  # nothing was created
    assert client.get("/api/agents").json()["agents"] == []


def test_redeploy_refuses_an_unknown_top_level_key(client, no_real_deploy):
    created = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    res = client.post(f"/api/agents/{created}/redeploy", json={**SPEC, "frobnicate": 1})
    assert res.status_code == 422, res.text
    assert _extra_keys(res.json()) == ["frobnicate"]


def test_creator_fields_keep_their_own_message(client, no_real_deploy):
    """The server-set creator refusal (a before-validator) runs first, so
    its explanation is what the client reads — not a bare ``extra_forbidden``."""
    res = client.post("/api/agents", json={**SPEC, "created_by": "u1"})
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "validation.invalid_request"
    assert any("creator is recorded by the server" in e["msg"] for e in body["detail"])
    assert _extra_keys(body) == []


def test_chat_request_refuses_an_unknown_key(client):
    agent_id = make_agent(name="extra-chat-agent")
    res = client.post(f"/api/chat/{agent_id}", json={"prompt": "hi", "created_by": "admin"})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "validation.invalid_request"
    assert _extra_keys(body) == ["created_by"]
    assert client.get(f"/api/chat/{agent_id}/sessions").json()["sessions"] == []


def test_stored_spec_with_a_key_the_spec_has_no_field_for_loads():
    """The ledger boundary: ``AgentSpec(**row.spec)`` everywhere in the deployer / invoke
    path must parse a stored row that carries a key the spec has no field for."""
    stored = {**SPEC, "unknown_key": {"anything": True}}
    spec = AgentSpec(**stored)
    assert spec.name == "extra-check"
    assert "unknown_key" not in spec.model_dump()
    with pytest.raises(ValidationError, match="unknown_key"):
        AgentSpecRequest(**stored)


def test_a_stored_spec_dump_round_trips_as_a_request():
    """The architect proposal path dumps an ``AgentSpec`` the console posts back verbatim:
    every dumped key must be a field the request body accepts (harness and A2A shapes)."""
    harness = AgentSpec(name="proposal", method="harness", system_prompt="x",
                        tools=[{"type": "builtin", "name": "code-interpreter"}],
                        max_iterations=5, timeout_seconds=60)
    a2a = AgentSpec(name="peer", method="zip_runtime", system_prompt="x", protocol="a2a",
                    a2a_skills=[{"id": "faq", "name": "FAQ", "description": "d", "tags": []}])
    for spec in (harness, a2a):
        again = AgentSpecRequest.model_validate(spec.model_dump())
        assert again.model_dump() == spec.model_dump()


def test_a_request_naming_knowledge_bases_is_refused_and_a_stored_one_still_reads(
    client, no_real_deploy,
):
    """Knowledge bases are gone: a create or a re-publish that names the key — an empty
    list as well — is 422 naming it, nothing is created; a stored spec that still carries
    one (a spec snapshot of an earlier release) parses, the key ignored."""
    mounted = {**SPEC, "knowledge_bases": [{"kb_id": "KB1", "name": "n", "description": "d"}]}
    for body in (mounted, {**SPEC, "knowledge_bases": []}):
        res = client.post("/api/agents", json=body)
        assert res.status_code == 422, res.text
        assert _extra_keys(res.json()) == ["knowledge_bases"]
    assert no_real_deploy == []
    created = client.post("/api/agents", json=SPEC)
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=mounted)
    assert res.status_code == 422 and _extra_keys(res.json()) == ["knowledge_bases"], res.text
    assert "knowledge_bases" not in AgentSpec.model_validate(mounted).model_dump()
