"""An externally-owned agent row: invocation capability, detach-only delete, dispatch."""

from unittest.mock import MagicMock

import pytest

import app.routers.agents as agents_router
import app.services.chat as chat_service
import app.services.invoke as invoke_service
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from app.services.agentcore.runtime import list_runtimes
from app.services.runtime_discovery import invoke_capability
from tests import accounts


def test_list_runtimes_follows_all_pages():
    control = MagicMock()
    control.list_agent_runtimes.side_effect = [
        {"agentRuntimes": [{"agentRuntimeId": "one"}], "nextToken": "page-2"},
        {"agentRuntimes": [{"agentRuntimeId": "two"}]},
    ]

    assert [row["agentRuntimeId"] for row in list_runtimes(control)] == ["one", "two"]
    assert control.list_agent_runtimes.call_args_list[0].kwargs == {"maxResults": 100}
    assert control.list_agent_runtimes.call_args_list[1].kwargs == {
        "maxResults": 100,
        "nextToken": "page-2",
    }


def test_stale_imported_harness_backing_runtime_is_not_invokable():
    agent = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="stale-harness-import",
        method="discovered_runtime",
        status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:111:runtime/harness_stale-abcdefghij",
        spec={
            "protocol": "http",
            "discovery": {
                "aws_status": "READY",
                "authorizer_type": "none",
                "artifact_type": "harness",
            },
        },
    )

    capability = invoke_capability(agent)

    assert capability["eligible"] is False
    assert capability["reason_code"] == "harness-managed"


def test_discovered_delete_is_detach_only_and_republish_is_rejected(client, monkeypatch):
    db = SessionLocal()
    row = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="external",
        method="discovered_runtime",
        status="active",
        resource_id="external-abcdefghij",
        arn="arn:aws:bedrock-agentcore:us-west-2:111:runtime/external-abcdefghij",
        spec={
            "protocol": "http",
            "discovery": {
                "aws_status": "READY",
                "authorizer_type": "none",
            },
        },
    )
    db.add(row)
    db.commit()
    agent_id = row.id
    db.close()
    runtime_delete = MagicMock()
    monkeypatch.setattr(agents_router.zip_method, "delete_agent_resources", runtime_delete)

    redeploy = client.post(
        f"/api/agents/{agent_id}/redeploy",
        json={"name": "external", "method": "harness", "system_prompt": "x"},
    )
    assert redeploy.status_code == 400
    assert redeploy.json()["code"] == "agent.redeploy_external"

    deleted = client.delete(f"/api/agents/{agent_id}")
    assert deleted.status_code == 200
    assert deleted.json()["aws_resource_deleted"] is False
    runtime_delete.assert_not_called()

    db = SessionLocal()
    detached = db.get(Agent, agent_id)
    assert detached.status == "deleted"
    assert invoke_capability(detached) == {
        "eligible": False,
        "reason_code": "not-active",
        "reason": "The agent is not active.",
    }
    db.close()

    key = accounts.api_credential()
    headers = accounts.bearer(key)
    assert agent_id not in {
        agent["id"] for agent in client.get("/v1/agents", headers=headers).json()["agents"]
    }
    # a detached (deleted) row reads as missing on the console entrances too — the
    # same 404 the /v1 route below gives
    for response in (
        client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "hello"}),
        client.post(f"/api/chat/{agent_id}", json={"prompt": "hello"}),
    ):
        assert response.status_code == 404
        assert response.json()["code"] == "agent.not_found"
    v1_invoke = client.post(
        f"/v1/agents/{agent_id}/invoke",
        headers=headers,
        json={"prompt": "hello"},
    )
    assert v1_invoke.status_code == 404
    assert v1_invoke.json()["code"] == "agent.not_found"


def test_ineligible_discovered_runtime_is_hidden_and_rejected_by_all_invoke_surfaces(
    client,
):
    db = SessionLocal()
    eligible = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="external-http",
        method="discovered_runtime",
        status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:111:runtime/external-http",
        spec={
            "protocol": "http",
            "discovery": {"aws_status": "READY", "authorizer_type": "none"},
        },
    )
    protected = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="external-jwt",
        method="discovered_runtime",
        status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:111:runtime/external-jwt",
        spec={
            "protocol": "http",
            "discovery": {"aws_status": "READY", "authorizer_type": "custom_jwt"},
        },
    )
    db.add_all([eligible, protected])
    db.commit()
    eligible_id, protected_id = eligible.id, protected.id
    db.close()
    key = accounts.api_credential()
    headers = accounts.bearer(key)

    listed = client.get("/v1/agents", headers=headers).json()["agents"]
    assert [agent["id"] for agent in listed] == [eligible_id]
    for response in (
        client.post(f"/api/agents/{protected_id}/invoke", json={"prompt": "hello"}),
        client.post(f"/api/chat/{protected_id}", json={"prompt": "hello"}),
        client.post(
            f"/v1/agents/{protected_id}/invoke",
            headers=headers,
            json={"prompt": "hello"},
        ),
    ):
        assert response.status_code == 409
        assert response.json()["code"] == "agent.invoke_not_supported"
        assert response.json()["detail"]["reason_code"] == "external-authorizer"


@pytest.mark.parametrize(
    ("protocol", "custom_jwt", "status", "eligible", "reason_code"),
    [
        ("HTTP", False, "READY", True, None),
        ("A2A", False, "READY", True, None),
        ("MCP", False, "READY", False, "not-agent-protocol"),
        ("HTTP", True, "READY", False, "external-authorizer"),
        ("HTTP", False, "UPDATING", False, "runtime-not-ready"),
    ],
)
def test_discovered_invoke_capability(
    protocol, custom_jwt, status, eligible, reason_code
):
    agent = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="capability",
        method="discovered_runtime",
        status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/capability-abcdefghij",
        spec={
            "protocol": protocol.lower(),
            "discovery": {
                "aws_status": status,
                "authorizer_type": "custom_jwt" if custom_jwt else "none",
            },
        },
    )

    capability = invoke_capability(agent)

    assert capability["eligible"] is eligible
    assert capability["reason_code"] == reason_code


@pytest.mark.parametrize(("protocol", "invoke_name"), [("http", "runtime"), ("a2a", "a2a")])
def test_discovered_http_and_a2a_use_shared_runtime_dispatch(
    monkeypatch, protocol, invoke_name
):
    agent = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name=f"external-{protocol}",
        method="discovered_runtime",
        status="active",
        arn=f"arn:aws:bedrock-agentcore:us-west-2:111:runtime/{protocol}",
        spec={
            "protocol": protocol,
            "discovery": {"aws_status": "READY", "authorizer_type": "none"},
        },
    )
    runtime_invoke = MagicMock(return_value={"text": "ok", "session_id": "s" * 40})
    a2a_invoke = MagicMock(return_value={"text": "ok", "session_id": "s" * 40})
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: object())
    monkeypatch.setattr(invoke_service.rt, "invoke_runtime_text", runtime_invoke)
    monkeypatch.setattr(invoke_service.rt, "invoke_a2a_text", a2a_invoke)

    result = invoke_service.invoke_agent_text(agent, "hello", actor_id="default")

    assert result["text"] == "ok"
    assert runtime_invoke.called is (invoke_name == "runtime")
    assert a2a_invoke.called is (invoke_name == "a2a")


# --- managed Harness discovery / import -----------------------------------


def _imported_harness_agent(name: str = "external-harness", **discovery) -> Agent:
    return Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name=name,
        method="discovered_runtime",
        status="active",
        resource_id=f"{name}-1234567890",
        arn=f"arn:aws:bedrock-agentcore:us-west-2:111122223333:harness/{name}-1234567890",
        spec={
            "protocol": "harness",
            "discovery": {
                "resource_type": "harness",
                "harness_name": name,
                "aws_status": "READY",
                "authorizer_type": "none",
                **discovery,
            },
        },
    )


@pytest.mark.parametrize(
    ("status", "authorizer_type", "eligible", "reason_code"),
    [
        ("READY", "none", True, None),
        ("CREATING", "none", False, "harness-not-ready"),
        ("CREATE_FAILED", "none", False, "harness-not-ready"),
        ("READY", "custom_jwt", False, "external-authorizer"),
    ],
)
def test_discovered_harness_invoke_capability(
    status, authorizer_type, eligible, reason_code
):
    agent = _imported_harness_agent(
        aws_status=status, authorizer_type=authorizer_type
    )

    capability = invoke_capability(agent)

    assert capability["eligible"] is eligible
    assert capability["reason_code"] == reason_code


def test_imported_harness_delete_is_detach_only(client, monkeypatch):
    db = SessionLocal()
    row = _imported_harness_agent(name="alien_harness")
    db.add(row)
    db.commit()
    agent_id = row.id
    db.close()
    control = MagicMock()
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: control)
    role_teardown = MagicMock()
    monkeypatch.setattr(agents_router.teardown.agent_iam, "delete_execution_role_outcome",
                        role_teardown)

    response = client.delete(f"/api/agents/{agent_id}")

    assert response.status_code == 200
    assert response.json()["aws_resource_deleted"] is False
    role_teardown.assert_not_called()
    control.delete_harness.assert_not_called()
    db = SessionLocal()
    assert db.get(Agent, agent_id).status == "deleted"
    db.close()


def test_discovered_runtime_chat_keeps_the_buffered_runtime_path(monkeypatch):
    """The harness gate must not capture a discovered RUNTIME (no resource_type)."""
    agent = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="external-http",
        method="discovered_runtime",
        status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/http-abcdefghij",
        spec={
            "protocol": "http",
            "discovery": {"aws_status": "READY", "authorizer_type": "none"},
        },
    )
    data = MagicMock()
    monkeypatch.setattr(invoke_service, "data_client", lambda _ws=None: data)
    monkeypatch.setattr(
        invoke_service.rt,
        "invoke_runtime_text",
        MagicMock(return_value={"text": "runtime answer", "session_id": "s" * 40}),
    )

    events = list(chat_service.chat_stream(agent, "hello", session_id="s" * 40, actor_id="river"))

    assert events[0]["data"]["mode"] == "buffered"
    assert "".join(
        event["data"]["text"] for event in events if event["event"] == "delta"
    ) == "runtime answer"
    data.invoke_harness.assert_not_called()


def test_imported_harness_is_offered_by_the_public_api(client):
    db = SessionLocal()
    db.add(_imported_harness_agent(name="public_harness"))
    db.commit()
    agent_id = db.query(Agent).filter(Agent.name == "public_harness").first().id
    db.close()
    key = accounts.api_credential()

    listed = client.get("/v1/agents", headers=accounts.bearer(key)).json()["agents"]

    assert agent_id in {agent["id"] for agent in listed}
