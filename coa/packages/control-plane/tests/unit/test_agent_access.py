# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Opening and closing a namespace to agents: the decision path, end to end, with the real code.

Each test sends a request the way the deployment does:

1. the real authorizer handler decides it (real Cedar evaluation over the seed policies);
2. what the entry does with the answer is repeated here in a few lines (an Allow becomes the
   envelope: principal, context, the route that was decided);
3. the real API authentication wrapper checks the caller and the route and restores the context;
4. the real agent-access handler reads and writes a DynamoDB table (moto evaluates the
   condition expressions).

Nothing in the chain is replaced by a stand-in except the token validation (who the caller
is), the role lookup (which roles they hold) and AWS itself.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import boto3
import pytest
import structlog
from coa_authorization import agent_access as contract
from coa_authorization.policy_evaluator import evaluate, load_seed_policy
from coa_common import api_auth_wrapper
from coa_common.auth import TokenType, TokenValidationResult
from moto import mock_aws

pytestmark = pytest.mark.unit

_H = "coa_control_plane.authorization.handler"
_REGION = "us-east-1"
_CONTROL_TABLE = "test-mcp-service-calls"
_NAMESPACES_TABLE = "test-namespaces"
_PRINCIPAL = "5f0c1f2e-service-account"
_ENTRY_ROLE = "arn:aws:iam::123456789012:role/test-entry-task"
_ENTRY_SESSION = "arn:aws:sts::123456789012:assumed-role/test-entry-task/task-1"
_ENTRY_ROLE_ID = "AROAEXAMPLEENTRYROLE"

NS = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
ARCHIVED = "33333333-3333-4333-8333-333333333333"
MISSING = "44444444-4444-4444-8444-444444444444"

_ROLE_SEEDS = {
    "default": "default",
    "platform-admin": "global_admin",
    "platform-viewer": "global_viewer",
    "namespace-creator": "global_namespace_creator",
    "namespace-owner": "namespace_owner",
    "namespace-maintainer": "namespace_maintainer",
    "data-steward": "namespace_data_steward",
    "data-analyst": "namespace_data_analyst",
    "ontology-analyst": "namespace_ontology_analyst",
    "mcp-service-reader": "namespace_mcp_service_reader",
}
_SEED_DIR = Path(contract.__file__).parent / "seed"


class _SeedRoles:
    """The roles table as the deployment seeds it: each role's on-disk policy."""

    def get(self, key: dict) -> dict | None:
        seed = _ROLE_SEEDS.get(key.get("SK", "").removeprefix("ROLE#"))
        return None if seed is None else {"cedarPolicy": load_seed_policy(seed)}


def _person(email: str = "owner@example.com", sub: str = "sub-owner", token_type: TokenType = TokenType.JWT):
    return TokenValidationResult(
        principal_id=email,
        sub=sub,
        email=email,
        groups=[],
        token_type=token_type,
        claims={"sub": sub, "email": email},
    )


def _control_key() -> dict[str, Any]:
    return {"pk": {"S": f"SERVICE#{_PRINCIPAL}"}, "sk": {"S": "CONTROL"}}


@pytest.fixture()
def world(monkeypatch):
    """Two tables, an enabled control item, three namespaces; the handler and the wrapper configured as deployed."""
    import coa_control_plane.agent_access.handler as target
    import coa_control_plane.authorization.handler as authorizer

    for name, value in {
        "AWS_REGION": _REGION,
        "AWS_DEFAULT_REGION": _REGION,
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AGENT_ACCESS_TABLE": _CONTROL_TABLE,
        "AGENT_ACCESS_PRINCIPAL": _PRINCIPAL,
        "AGENT_ACCESS_IDENTITY": "launchpad",
        "NAMESPACES_TABLE": _NAMESPACES_TABLE,
        "ROLES_TABLE_NAME": "test-roles",
        "RESOURCE_ROLE_MAPPINGS_TABLE_NAME": "test-rrm",
        "CACHE_INVALIDATION_TABLE_NAME": "test-cache",
        "NAMESPACES_TABLE_NAME": _NAMESPACES_TABLE,
        api_auth_wrapper.MODE_ENV: api_auth_wrapper.MODE_ENTRY_IAM,
        api_auth_wrapper.TARGET_HANDLER_ENV: "coa_control_plane.agent_access.handler.handler",
        api_auth_wrapper.ENTRY_ROLE_ARN_ENV: _ENTRY_ROLE,
        api_auth_wrapper.ENTRY_ROLE_ID_ENV: _ENTRY_ROLE_ID,
        api_auth_wrapper.DIRECT_INVOKE_ENV: "deny",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ALLOW_WITHOUT_ROLES", raising=False)
    authorizer._token_authorizer = None
    authorizer._roles_cache.clear()
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        client.create_table(
            TableName=_CONTROL_TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        client.create_table(
            TableName=_NAMESPACES_TABLE,
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        client.put_item(
            TableName=_CONTROL_TABLE,
            Item={
                **_control_key(),
                "enabled": {"BOOL": True},
                "verifiedRuntimeArn": {"S": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/svc"},
                "callsPerMinute": {"N": "120"},
            },
        )
        for namespace_id, name, status in (
            (NS, "sales", "ACTIVE"),
            (OTHER, "finance", "ACTIVE"),
            (ARCHIVED, "old", "ARCHIVED"),
        ):
            client.put_item(
                TableName=_NAMESPACES_TABLE,
                Item={
                    "PK": {"S": f"NS#{namespace_id}"},
                    "SK": {"S": "METADATA"},
                    "namespaceId": {"S": namespace_id},
                    "name": {"S": name},
                    "displayName": {"S": name.title()},
                    "description": {"S": f"About {name}"},
                    "status": {"S": status},
                },
            )
        target._dynamodb_client = None
        api_auth_wrapper._reset_for_tests()
        yield client
        target._dynamodb_client = None
        api_auth_wrapper._reset_for_tests()


def _namespace(client, namespace_id: str, status: str = "ACTIVE") -> None:
    """A namespace record with ``status``: an id in the open set that names none is taken out at the next opening."""
    client.put_item(
        TableName=_NAMESPACES_TABLE,
        Item={
            "PK": {"S": f"NS#{namespace_id}"},
            "SK": {"S": "METADATA"},
            "namespaceId": {"S": namespace_id},
            "name": {"S": "other"},
            "status": {"S": status},
        },
    )


def _control(client) -> dict[str, Any]:
    return client.get_item(TableName=_CONTROL_TABLE, Key=_control_key(), ConsistentRead=True).get("Item") or {}


def _open_ids(client) -> list[str]:
    return sorted((_control(client).get("namespaces") or {}).get("SS", []))


def _decide(method: str, namespace_id: str, *, roles=(), global_roles=(), person=None) -> dict[str, Any]:
    """The real authorizer's answer for ``method`` on the agent-access resource of ``namespace_id``."""
    from coa_control_plane.authorization.handler import handler

    event = {
        "methodArn": f"arn:aws:execute-api:{_REGION}:123456789012:api/stage/{method}{contract.AGENT_ACCESS_RESOURCE}",
        "headers": {"Authorization": "Bearer a-token"},
        "httpMethod": method,
        "resource": contract.AGENT_ACCESS_RESOURCE,
        "pathParameters": {"namespaceId": namespace_id},
    }
    with (
        patch(f"{_H}._check_cache_version"),
        patch(f"{_H}._resolve_roles", return_value=(list(global_roles), [dict(role) for role in roles])),
        patch(f"{_H}.DynamoDBDAO", return_value=_SeedRoles()),
        patch(f"{_H}._get_token_authorizer") as authorizer,
    ):
        authorizer.return_value.validate.return_value = person or _person()
        return handler(event, None)


def _allowed(answer: dict[str, Any]) -> bool:
    return answer["policyDocument"]["Statement"][0]["Effect"] == "Allow"


def _through_gateway(
    method: str, namespace_id: str, answer: dict[str, Any], *, decided: tuple[str, str] | None = None, body: Any = None
) -> dict[str, Any]:
    """The request as API Gateway hands it to the function after the entry forwarded an allowed decision.

    ``decided`` is the method and namespace the envelope says were decided, when a test sends a
    decision made for another request.
    """
    decided_method, decided_namespace = decided or (method, namespace_id)
    envelope = {
        "principalId": answer["principalId"],
        "context": answer.get("context") or {},
        "route": {
            "httpMethod": decided_method,
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": decided_namespace},
        },
    }
    event = {
        "httpMethod": method,
        "resource": contract.AGENT_ACCESS_RESOURCE,
        "pathParameters": {"namespaceId": namespace_id},
        "requestContext": {
            "apiId": "api",
            "identity": {"userArn": _ENTRY_SESSION, "caller": f"{_ENTRY_ROLE_ID}:task-1"},
        },
        "headers": {
            api_auth_wrapper.CONTEXT_HEADER: api_auth_wrapper.encode_authorizer_context(envelope),
            api_auth_wrapper.USER_AUTHORIZATION_HEADER: "Bearer a-token",
        },
        "body": None if body is None else json.dumps(body),
    }
    return api_auth_wrapper.handler(event, None)


def _ask(method: str, namespace_id: str, **who: Any) -> tuple[int, dict[str, Any]]:
    """Send ``method`` for ``namespace_id`` through the whole chain: ``(status, body)``; 403 when denied."""
    answer = _decide(method, namespace_id, **who)
    if not _allowed(answer):
        return 403, {"message": "denied by the authorizer"}
    response = _through_gateway(method, namespace_id, answer)
    return response["statusCode"], json.loads(response["body"])


def _owner(namespace_id: str = NS) -> dict[str, Any]:
    return {"roles": [{"role": "namespace-owner", "resourceUID": namespace_id}]}


_ADMIN: dict[str, Any] = {"global_roles": ["platform-admin"]}


# ── Who may open and close ──────────────────────────────────────────────────


class TestWhoMayChange:
    @pytest.mark.parametrize(
        "who",
        [
            pytest.param({"roles": [{"role": "namespace-owner", "resourceUID": NS}]}, id="owner"),
            pytest.param({"roles": [{"role": "namespace-maintainer", "resourceUID": NS}]}, id="maintainer"),
            pytest.param({"global_roles": ["platform-admin"]}, id="platform-admin"),
        ],
    )
    def test_the_owner_the_maintainer_and_a_platform_administrator_open_and_close(self, world, who):
        status, body = _ask("PUT", NS, **who)
        assert status == 200, body
        assert body["agentAccess"]["open"] is True
        assert _open_ids(world) == [NS]

        status, body = _ask("DELETE", NS, **who)
        assert status == 200, body
        assert body["agentAccess"]["open"] is False
        assert "namespaces" not in _control(world)

    @pytest.mark.parametrize(
        "who",
        [
            pytest.param({"roles": [{"role": "data-steward", "resourceUID": NS}]}, id="data-steward"),
            pytest.param({"roles": [{"role": "data-analyst", "resourceUID": NS}]}, id="data-analyst"),
            pytest.param({"roles": [{"role": "ontology-analyst", "resourceUID": NS}]}, id="ontology-analyst"),
            pytest.param({"roles": [{"role": "mcp-service-reader", "resourceUID": NS}]}, id="mcp-service-reader"),
            pytest.param({"global_roles": ["platform-viewer"]}, id="platform-viewer"),
            pytest.param({}, id="no-role"),
            pytest.param({"roles": [{"role": "namespace-owner", "resourceUID": OTHER}]}, id="owner-of-another"),
            pytest.param(
                {"roles": [{"role": "namespace-maintainer", "resourceUID": OTHER}]}, id="maintainer-of-another"
            ),
        ],
    )
    @pytest.mark.parametrize("method", ["PUT", "DELETE"])
    def test_nobody_else_does(self, world, who, method):
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": {"SS": [OTHER]}},
        )
        before = _control(world)
        status, _body = _ask(method, NS if method == "PUT" else OTHER, **(who if method == "PUT" else _swap(who)))
        assert status == 403
        assert _control(world) == before

    def test_only_the_any_action_policies_permit_the_action(self):
        """Every seeded role, by its on-disk policy: the action is permitted to three of them and no other.

        The seed directory is listed, so a role added later is in this test without anybody remembering.
        """
        permitted = set()
        for path in sorted(_SEED_DIR.glob("*.cedar")):
            if path.stem == "default":
                continue
            role = next(role for role, seed in _ROLE_SEEDS.items() if seed == path.stem)
            is_global = path.stem.startswith("global_")
            result = evaluate(
                policies=load_seed_policy("default") + "\n" + load_seed_policy(path.stem),
                user_id="somebody@example.com",
                action=contract.MANAGE_AGENT_ACCESS_ACTION,
                resource_type="Namespace",
                resource_id=NS,
                global_roles=[role] if is_global else [],
                resource_roles=[] if is_global else [{"role": role, "resourceUID": NS}],
                resource_attrs={"namespace": NS},
            )
            if result.allowed:
                permitted.add(role)
        assert permitted == {"namespace-owner", "namespace-maintainer", "platform-admin"}
        assert {path.stem for path in _SEED_DIR.glob("*.cedar")} == set(_ROLE_SEEDS.values())

    def test_an_agents_token_is_refused_whatever_role_its_owner_holds(self, world):
        agent = _person(token_type=TokenType.AGENT_ACCESS_TOKEN)
        for method in ("PUT", "DELETE"):
            assert not _allowed(_decide(method, NS, person=agent, **_owner()))
            assert not _allowed(_decide(method, NS, person=agent, **_ADMIN))
        assert "namespaces" not in _control(world)


def _swap(who: dict[str, Any]) -> dict[str, Any]:
    """The same roles, held on the other namespace: for the ``DELETE`` half, which targets ``OTHER``."""
    swapped = {NS: OTHER, OTHER: NS}
    roles = [{**role, "resourceUID": swapped[role["resourceUID"]]} for role in who.get("roles", [])]
    return {**who, "roles": roles} if roles else dict(who)


# ── The write is the one the authorizer decided, and nothing else ───────────


class TestOnlyTheDecidedWrite:
    def test_the_authorizer_marks_an_allowed_write_with_its_method_and_namespace(self, world):
        put = _decide("PUT", NS, **_owner())
        assert put["context"][contract.DECISION_KEY] == f"PUT {NS}"
        assert contract.CAN_CHANGE_KEY not in put["context"]
        delete = _decide("DELETE", NS, **_owner())
        assert delete["context"][contract.DECISION_KEY] == f"DELETE {NS}"

    def test_a_decision_for_another_namespace_does_not_open_this_one(self, world):
        """The owner of OTHER was allowed OTHER; the request that reaches the function names NS."""
        answer = _decide("PUT", OTHER, **_owner(OTHER))
        assert _allowed(answer)
        # Sent with the envelope's own route: the wrapper sees a route that is not the one dispatched.
        assert _through_gateway("PUT", NS, answer, decided=("PUT", OTHER))["statusCode"] == 403
        # Sent with a route rewritten to match (what a faulty entry would do): the handler's own check.
        assert _through_gateway("PUT", NS, answer, decided=("PUT", NS))["statusCode"] == 403
        assert "namespaces" not in _control(world)

    def test_a_decision_to_read_or_to_close_does_not_open(self, world):
        read = _decide("GET", NS, **_owner())
        assert _allowed(read)
        assert _through_gateway("PUT", NS, read, decided=("PUT", NS))["statusCode"] == 403
        close = _decide("DELETE", NS, **_owner())
        assert _through_gateway("PUT", NS, close, decided=("PUT", NS))["statusCode"] == 403
        assert "namespaces" not in _control(world)

    def test_a_decision_to_open_does_not_close(self, world):
        assert _ask("PUT", NS, **_owner())[0] == 200
        opened = _decide("PUT", NS, **_owner())
        assert _through_gateway("DELETE", NS, opened, decided=("DELETE", NS))["statusCode"] == 403
        assert _open_ids(world) == [NS]

    def test_without_cedar_nothing_is_marked_and_nothing_is_written(self, world, monkeypatch):
        """The roles-table-less dev mode allows every authenticated request; it does not open namespaces."""
        monkeypatch.delenv("ROLES_TABLE_NAME")
        monkeypatch.setenv("ALLOW_WITHOUT_ROLES", "true")
        answer = _decide("PUT", NS)
        assert _allowed(answer)
        assert contract.DECISION_KEY not in answer["context"]
        assert _through_gateway("PUT", NS, answer)["statusCode"] == 403
        read = _decide("GET", NS)
        assert read["context"][contract.CAN_CHANGE_KEY] == "false"
        assert "namespaces" not in _control(world)

    @pytest.mark.parametrize(
        "context",
        [
            pytest.param({}, id="no-mark"),
            pytest.param({contract.DECISION_KEY: f"PUT {OTHER}"}, id="another-namespace"),
            pytest.param({contract.DECISION_KEY: f"DELETE {NS}"}, id="another-method"),
            pytest.param({contract.DECISION_KEY: NS}, id="no-method"),
            pytest.param({contract.DECISION_KEY: "true"}, id="a-flag"),
            pytest.param({contract.CAN_CHANGE_KEY: "true"}, id="the-read-flag"),
        ],
    )
    def test_the_handler_itself_refuses_a_write_without_the_exact_mark(self, world, context):
        from coa_control_plane.agent_access.handler import handler

        event = {
            "httpMethod": "PUT",
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": NS},
            "requestContext": {
                "authorizer": {"sub": "sub-owner", "email": "owner@example.com", "tokenType": "JWT", **context}
            },
        }
        assert handler(event, None)["statusCode"] == 403
        assert "namespaces" not in _control(world)

    @pytest.mark.parametrize(
        "identity",
        [
            pytest.param({"tokenType": "AGENT_ACCESS_TOKEN", "sub": "s", "email": "a@example.com"}, id="agent-token"),
            pytest.param({"sub": "s", "email": "a@example.com"}, id="no-token-type"),
            pytest.param({"tokenType": "JWT", "email": "a@example.com"}, id="no-sub"),
            pytest.param({"tokenType": "JWT", "sub": " ", "email": "a@example.com"}, id="blank-sub"),
            pytest.param({"tokenType": "JWT", "sub": "s"}, id="no-email"),
        ],
    )
    def test_the_handler_itself_refuses_a_write_that_names_no_person(self, world, identity):
        from coa_control_plane.agent_access.handler import handler

        event = {
            "httpMethod": "PUT",
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": NS},
            "requestContext": {"authorizer": {contract.DECISION_KEY: f"PUT {NS}", **identity}},
        }
        assert handler(event, None)["statusCode"] == 403
        assert "namespaces" not in _control(world)

    def test_a_direct_invocation_is_refused(self, world):
        """Not through API Gateway: no identity the gateway wrote. The wrapper is deployed with direct invoke denied."""
        event = {
            "httpMethod": "PUT",
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": NS},
            "requestContext": {
                "authorizer": {
                    contract.DECISION_KEY: f"PUT {NS}",
                    "sub": "s",
                    "email": "a@example.com",
                    "tokenType": "JWT",
                }
            },
        }
        assert api_auth_wrapper.handler(event, None)["statusCode"] == 403
        assert api_auth_wrapper.handler({**event, "requestContext": {}}, None)["statusCode"] == 403
        assert "namespaces" not in _control(world)

    def test_a_caller_other_than_the_entry_is_refused(self, world):
        answer = _decide("PUT", NS, **_owner())
        envelope = {
            "principalId": answer["principalId"],
            "context": answer["context"],
            "route": {
                "httpMethod": "PUT",
                "resource": contract.AGENT_ACCESS_RESOURCE,
                "pathParameters": {"namespaceId": NS},
            },
        }
        event = {
            "httpMethod": "PUT",
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": NS},
            "requestContext": {
                "apiId": "api",
                "identity": {
                    "userArn": "arn:aws:sts::123456789012:assumed-role/launchpad-cn-ops/i-0123",
                    "caller": "AROAOTHERROLE:i-0123",
                },
            },
            "headers": {
                api_auth_wrapper.CONTEXT_HEADER: api_auth_wrapper.encode_authorizer_context(envelope),
                api_auth_wrapper.USER_AUTHORIZATION_HEADER: "Bearer a-token",
            },
        }
        assert api_auth_wrapper.handler(event, None)["statusCode"] == 403
        assert "namespaces" not in _control(world)

    def test_the_namespace_comes_from_the_path_and_from_nowhere_else(self, world):
        answer = _decide("PUT", NS, **_owner())
        response = _through_gateway(
            "PUT", NS, answer, body={"namespaceId": OTHER, "namespaces": [OTHER], "expected": [], "by": "x"}
        )
        assert response["statusCode"] == 200
        assert _open_ids(world) == [NS]

    def test_only_the_three_methods_of_the_one_resource(self, world):
        from coa_control_plane.agent_access.handler import handler

        mark = {contract.DECISION_KEY: f"PUT {NS}", "sub": "s", "email": "a@example.com", "tokenType": "JWT"}
        base = {"pathParameters": {"namespaceId": NS}, "requestContext": {"authorizer": mark}}
        assert (
            handler({**base, "httpMethod": "POST", "resource": contract.AGENT_ACCESS_RESOURCE}, None)["statusCode"]
            == 405
        )
        assert (
            handler({**base, "httpMethod": "PATCH", "resource": contract.AGENT_ACCESS_RESOURCE}, None)["statusCode"]
            == 405
        )
        assert (
            handler({**base, "httpMethod": "PUT", "resource": "/namespaces/{namespaceId}"}, None)["statusCode"] == 404
        )
        for bad in ("", "not-a-uuid", "*", f"{NS},{OTHER}"):
            event = {**base, "httpMethod": "PUT", "resource": contract.AGENT_ACCESS_RESOURCE}
            event["pathParameters"] = {"namespaceId": bad}
            assert handler(event, None)["statusCode"] == 400
        assert "namespaces" not in _control(world)


# ── What opening and closing do to the control item ─────────────────────────


class TestTheControlItem:
    def test_only_the_open_set_and_its_record_are_written(self, world):
        before = _control(world)
        assert _ask("PUT", NS, **_owner())[0] == 200
        after = _control(world)
        assert set(after) - set(before) == {"namespaces", "namespacesSetAt", "namespacesSetBy", "namespaceOpenings"}
        for attribute in before:
            assert after[attribute] == before[attribute]
        assert after["namespacesSetBy"] == {"S": "console:sub-owner"}

        assert _ask("DELETE", NS, **_owner())[0] == 200
        closed = _control(world)
        assert "namespaces" not in closed
        assert closed["namespaceOpenings"] == {"M": {}}
        for attribute in before:
            assert closed[attribute] == before[attribute]

    def test_who_opened_it_is_the_person_the_authorizer_verified(self, world):
        person = _person(email="dana@example.com", sub="sub-dana")
        with structlog.testing.capture_logs() as lines:
            status, body = _ask("PUT", NS, person=person, **_owner())
        assert status == 200
        record = _control(world)["namespaceOpenings"]["M"][NS]["M"]
        assert record["by"] == {"S": "dana@example.com"}
        assert record["sub"] == {"S": "sub-dana"}
        assert record["name"] == {"S": "sales"}
        assert record["displayName"] == {"S": "Sales"}
        assert body["agentAccess"]["openedBy"] == "dana@example.com"
        assert body["agentAccess"]["openedVia"] == "CONSOLE"
        assert body["agentAccess"]["openedAt"].endswith("Z")
        changed = [line for line in lines if line["event"] == "agent_access_changed"]
        assert len(changed) == 1
        assert changed[0]["action"] == "open"
        assert changed[0]["namespace"] == NS
        assert changed[0]["by_sub"] == "sub-dana"
        assert changed[0]["by_email"] == "dana@example.com"
        assert changed[0]["previous"] == []
        assert changed[0]["namespaces"] == [NS]

    def test_a_refused_change_leaves_a_line_too(self, world):
        from coa_control_plane.agent_access.handler import handler

        event = {
            "httpMethod": "PUT",
            "resource": contract.AGENT_ACCESS_RESOURCE,
            "pathParameters": {"namespaceId": NS},
            "requestContext": {"authorizer": {"sub": "sub-x", "email": "x@example.com", "tokenType": "JWT"}},
        }
        with structlog.testing.capture_logs() as lines:
            assert handler(event, None)["statusCode"] == 403
        refused = [line for line in lines if line["event"] == "agent_access_refused"]
        assert len(refused) == 1
        assert refused[0]["reason"] == "no_decision"
        assert refused[0]["by_sub"] == "sub-x"
        assert refused[0]["namespace"] == NS

    def test_opening_twice_keeps_who_opened_it_first(self, world):
        assert _ask("PUT", NS, person=_person("first@example.com", "sub-1"), **_owner())[0] == 200
        first = _control(world)
        status, body = _ask("PUT", NS, person=_person("second@example.com", "sub-2"), **_ADMIN)
        assert status == 200
        assert _control(world) == first
        assert body["agentAccess"]["openedBy"] == "first@example.com"

    def test_closing_what_is_not_open_writes_nothing(self, world):
        before = _control(world)
        status, body = _ask("DELETE", NS, **_owner())
        assert status == 200
        assert body["agentAccess"]["open"] is False
        assert _control(world) == before

    def test_two_namespaces_and_closing_one(self, world):
        assert _ask("PUT", NS, **_owner())[0] == 200
        status, body = _ask("PUT", OTHER, **_owner(OTHER))
        assert status == 200
        assert body["agentAccess"]["openCount"] == 2
        assert _open_ids(world) == [NS, OTHER]
        assert _ask("DELETE", NS, **_owner())[0] == 200
        assert _open_ids(world) == [OTHER]
        assert set(_control(world)["namespaceOpenings"]["M"]) == {OTHER}

    def test_a_namespace_that_does_not_exist_or_is_not_active_is_not_opened(self, world):
        assert _ask("PUT", MISSING, **_ADMIN)[0] == 404
        assert _ask("PUT", ARCHIVED, **_ADMIN)[0] == 409
        assert "namespaces" not in _control(world)

    def test_closing_needs_neither(self, world):
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": {"SS": [ARCHIVED, MISSING]}},
        )
        assert _ask("DELETE", ARCHIVED, **_ADMIN)[0] == 200
        assert _ask("DELETE", MISSING, **_ADMIN)[0] == 200
        assert "namespaces" not in _control(world)

    def test_the_eleventh_is_refused(self, world):
        ten = [f"aaaaaaaa-aaaa-4aaa-8aaa-{index:012d}" for index in range(10)]
        for index, namespace_id in enumerate(ten):
            # Ten namespaces that exist; an archived one counts like an active one.
            _namespace(world, namespace_id, "ARCHIVED" if index == 9 else "ACTIVE")
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": {"SS": ten}},
        )
        status, body = _ask("PUT", NS, **_owner())
        assert status == 409
        assert "limit" in body["message"]
        assert _open_ids(world) == sorted(ten)
        # One below the limit, the tenth still opens.
        assert _ask("DELETE", ten[0], **_ADMIN)[0] == 200
        assert _ask("PUT", NS, **_owner())[0] == 200
        assert len(_open_ids(world)) == 10

    def test_no_control_item_is_never_made_into_one(self, world):
        world.delete_item(TableName=_CONTROL_TABLE, Key=_control_key())
        assert _ask("PUT", NS, **_owner())[0] == 503
        assert _ask("DELETE", NS, **_owner())[0] == 503
        assert _ask("GET", NS, **_owner())[0] == 503
        assert _control(world) == {}

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param({"S": NS}, id="a-string"),
            pytest.param({"L": [{"S": NS}]}, id="a-list"),
            pytest.param({"SS": ["*"]}, id="a-wildcard"),
            pytest.param({"SS": [f"x{index}" for index in range(11)]}, id="eleven"),
            pytest.param({"NS": ["1"]}, id="numbers"),
        ],
    )
    def test_a_set_the_runtime_would_refuse_is_not_built_on(self, world, value):
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n",
            ExpressionAttributeValues={":n": value},
        )
        before = _control(world)
        assert _ask("PUT", OTHER, **_owner(OTHER))[0] == 503
        assert _ask("DELETE", NS, **_owner())[0] == 503
        assert _ask("GET", NS, **_owner())[0] == 503
        assert _control(world) == before

    def test_a_table_that_cannot_be_read_is_not_reported_as_not_open(self, world, monkeypatch):
        monkeypatch.setenv("AGENT_ACCESS_TABLE", "no-such-table")
        status, body = _ask("GET", NS, **_owner())
        assert status == 503
        assert "agentAccess" not in body
        assert _ask("PUT", NS, **_owner())[0] == 503


class TestConcurrentChanges:
    """Somebody else changes the set between this call's read and its write."""

    @staticmethod
    def _interfere(world, times: int):
        import coa_control_plane.agent_access.handler as target

        real = target._read_control
        state = {"left": times, "round": 0}

        def read() -> dict[str, Any]:
            item = real()
            if state["left"] > 0:
                state["left"] -= 1
                state["round"] += 1
                # The other writer: the initializer's own kind of update, after this call has read.
                _namespace(world, f"bbbbbbbb-bbbb-4bbb-8bbb-{state['round']:012d}")
                world.update_item(
                    TableName=_CONTROL_TABLE,
                    Key=_control_key(),
                    UpdateExpression="SET namespaces = :n",
                    ExpressionAttributeValues={":n": {"SS": [f"bbbbbbbb-bbbb-4bbb-8bbb-{state['round']:012d}"]}},
                )
            return item

        return patch.object(target, "_read_control", side_effect=read)

    def test_a_change_made_in_between_is_kept_and_this_one_is_repeated(self, world):
        with self._interfere(world, 1):
            status, body = _ask("PUT", NS, **_owner())
        assert status == 200
        assert _open_ids(world) == sorted([NS, "bbbbbbbb-bbbb-4bbb-8bbb-000000000001"])
        assert body["agentAccess"]["openCount"] == 2

    def test_after_a_few_rounds_nothing_is_written_and_the_answer_says_so(self, world):
        with self._interfere(world, 99):
            status, body = _ask("PUT", NS, **_owner())
        assert status == 409
        assert "nothing was changed" in body["message"]
        assert NS not in _open_ids(world)

    def test_closing_does_not_drop_what_somebody_else_just_opened(self, world):
        assert _ask("PUT", NS, **_owner())[0] == 200
        import coa_control_plane.agent_access.handler as target

        real = target._read_control
        done = []

        def read() -> dict[str, Any]:
            item = real()
            if not done:
                done.append(True)
                world.update_item(
                    TableName=_CONTROL_TABLE,
                    Key=_control_key(),
                    UpdateExpression="SET namespaces = :n",
                    ExpressionAttributeValues={":n": {"SS": [NS, OTHER]}},
                )
            return item

        with patch.object(target, "_read_control", side_effect=read):
            assert _ask("DELETE", NS, **_owner())[0] == 200
        assert _open_ids(world) == [OTHER]


# ── Reading the state ───────────────────────────────────────────────────────


class TestReadingTheState:
    def test_whoever_may_see_the_namespace_reads_it_and_learns_whether_they_may_change_it(self, world):
        assert _ask("PUT", NS, **_owner())[0] == 200
        for who, can_change in (
            (_owner(), True),
            ({"roles": [{"role": "namespace-maintainer", "resourceUID": NS}]}, True),
            (_ADMIN, True),
            ({"roles": [{"role": "data-analyst", "resourceUID": NS}]}, False),
            ({"roles": [{"role": "data-steward", "resourceUID": NS}]}, False),
            ({"global_roles": ["platform-viewer"]}, False),
        ):
            status, body = _ask("GET", NS, **who)
            assert status == 200, who
            assert body["agentAccess"]["open"] is True
            assert body["agentAccess"]["canChange"] is can_change, who
            assert body["agentAccess"]["limit"] == 10

    def test_somebody_without_a_role_on_it_does_not(self, world):
        assert _ask("GET", NS)[0] == 403
        assert _ask("GET", NS, **_owner(OTHER))[0] == 403

    def test_an_agents_token_reads_but_is_told_it_may_not_change(self, world):
        agent = _person(token_type=TokenType.AGENT_ACCESS_TOKEN)
        status, body = _ask("GET", NS, person=agent, **_owner())
        assert status == 200
        assert body["agentAccess"]["canChange"] is False

    def test_a_namespace_opened_by_an_operator_says_so(self, world):
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n, namespacesSetAt = :at, namespacesSetBy = :by",
            ExpressionAttributeValues={
                ":n": {"SS": [NS]},
                ":at": {"N": "1767225600"},
                ":by": {"S": "arn:aws:sts::123456789012:assumed-role/Admin/operator"},
            },
        )
        status, body = _ask("GET", NS, **_owner())
        assert status == 200
        assert body["agentAccess"] == {
            "namespaceId": NS,
            "open": True,
            "openCount": 1,
            "limit": 10,
            "canChange": True,
            "openedVia": "OPERATOR",
            "openedBy": "arn:aws:sts::123456789012:assumed-role/Admin/operator",
            "openedAt": "2026-01-01T00:00:00Z",
        }

    def test_a_record_that_is_not_readable_is_only_a_missing_record(self, world):
        world.update_item(
            TableName=_CONTROL_TABLE,
            Key=_control_key(),
            UpdateExpression="SET namespaces = :n, namespaceOpenings = :o",
            ExpressionAttributeValues={":n": {"SS": [NS]}, ":o": {"S": "not a map"}},
        )
        status, body = _ask("GET", NS, **_owner())
        assert status == 200
        assert body["agentAccess"]["open"] is True
        assert body["agentAccess"]["openedVia"] == "OPERATOR"
        # And a write on top of it replaces the record with a readable one.
        assert _ask("PUT", OTHER, **_owner(OTHER))[0] == 200
        assert set(_control(world)["namespaceOpenings"]["M"]) == {OTHER}


class TestTheRouteMapping:
    def test_reading_is_a_namespace_read_and_changing_is_its_own_action(self):
        from coa_control_plane.authorization.handler import _MUTATING_ACTIONS, _map_request_to_cedar

        params = {"namespaceId": NS}
        assert _map_request_to_cedar("GET", contract.AGENT_ACCESS_RESOURCE, params) == (
            "viewNamespace",
            "Namespace",
            NS,
        )
        for method in ("PUT", "DELETE"):
            assert _map_request_to_cedar(method, contract.AGENT_ACCESS_RESOURCE, params) == (
                contract.MANAGE_AGENT_ACCESS_ACTION,
                "Namespace",
                NS,
            )
        for method in ("POST", "PATCH"):
            assert _map_request_to_cedar(method, contract.AGENT_ACCESS_RESOURCE, params)[0] == "denyAll"
        # Closing must stay possible on an archived namespace; the handler refuses to open one.
        assert contract.MANAGE_AGENT_ACCESS_ACTION not in _MUTATING_ACTIONS

    def test_the_contract_helpers_fail_closed(self):
        assert not contract.decided_for(None, "PUT", NS)
        assert not contract.decided_for({contract.DECISION_KEY: f"PUT {NS}"}, "GET", NS)
        assert not contract.decided_for({contract.DECISION_KEY: "PUT "}, "PUT", "")
        assert contract.decided_for({contract.DECISION_KEY: f"PUT {NS}"}, "PUT", NS)
        assert not contract.may_change(None)
        assert not contract.may_change({contract.CAN_CHANGE_KEY: "yes"})
        assert contract.may_change({contract.CAN_CHANGE_KEY: "True"})

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            ({"is_allowed": False}, "the request was not allowed"),
            ({"is_person": False}, "the token is not a person's"),
            ({"decided_by_cedar": False}, "Cedar did not decide it"),
            ({"namespace_id": ""}, "no namespace was named"),
            ({"namespace_id": "*"}, "the request is for every namespace"),
        ],
    )
    def test_the_authorizer_marks_a_write_only_when_every_condition_holds(self, change, why):
        """The mark is what the handler writes on: each of its conditions is checked on its
        own, without relying on an earlier refusal of the same request."""
        from coa_control_plane.authorization.handler import _agent_access_context

        base: dict[str, Any] = {
            "namespace_id": NS,
            "is_allowed": True,
            "decided_by_cedar": True,
            "is_person": True,
            "policies": "",
            "principal_id": "somebody",
            "global_roles": [],
            "resource_roles": [],
        }
        for method in ("PUT", "DELETE"):
            assert _agent_access_context(http_method=method, **base) == {contract.DECISION_KEY: f"{method} {NS}"}
            assert _agent_access_context(http_method=method, **{**base, **change}) == {}, why
