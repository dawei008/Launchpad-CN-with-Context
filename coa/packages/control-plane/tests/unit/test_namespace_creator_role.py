# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ``namespace-creator`` role, decided by the real code from the grant to the answer.

A platform administrator can let somebody create and run their own namespaces
without handing them everybody's: the role permits creating a namespace and
nothing else, its holder becomes the owner of what they create, and what they
may do there is the owner's role, on that namespace only.

Each request here travels the way the deployment sends it:

1. the real authorizer handler decides it: the roles are read from the grants
   table (the grants themselves were written by the real grant handlers), the
   policies from the roles table as the deployment seeds it (the on-disk seed
   files), and Cedar evaluates them;
2. only an allowed request reaches a handler, with the authorizer's context as
   API Gateway hands it over;
3. the real handler reads and writes DynamoDB (moto evaluates the conditions).

Stand-ins: who the caller is (token validation), the metadata store's project,
and AWS itself.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import boto3
import pytest
from coa_authorization.policy_evaluator import load_seed_policy
from coa_common.auth import TokenType, TokenValidationResult
from coa_common.authnz_types import DEFAULT_MAX_CREATED_NAMESPACES
from coa_common.metadata_store.base import ProjectResult
from moto import mock_aws

pytestmark = pytest.mark.unit

_H = "coa_control_plane.authorization.handler"
_REGION = "us-east-1"
_NAMESPACES = "test-namespaces"
_ROLES = "test-roles"
_MAPPINGS = "test-mappings"

ADMIN = "admin@example.com"
ALICE = "alice@example.com"  # is given the creator role
BOB = "bob@example.com"  # owns a namespace an administrator created for him
CAROL = "carol@example.com"  # holds no role at all

# The roles table as the authnz stack seeds it: (partition, role id) -> seed file.
_SEEDED = {
    ("GLOBAL", "default"): "default",
    ("GLOBAL", "platform-admin"): "global_admin",
    ("GLOBAL", "platform-viewer"): "global_viewer",
    ("GLOBAL", "namespace-creator"): "global_namespace_creator",
    ("NAMESPACE_TEMPLATE", "namespace-owner"): "namespace_owner",
    ("NAMESPACE_TEMPLATE", "namespace-maintainer"): "namespace_maintainer",
    ("NAMESPACE_TEMPLATE", "data-steward"): "namespace_data_steward",
    ("NAMESPACE_TEMPLATE", "data-analyst"): "namespace_data_analyst",
    ("NAMESPACE_TEMPLATE", "ontology-analyst"): "namespace_ontology_analyst",
}

_DENIED_BY_GATEWAY = {"Message": "User is not authorized to access this resource with an explicit deny"}


def _table(client, name: str, indexes: dict[str, tuple[str, str | None]]) -> None:
    attributes = {"PK", "SK"}
    for hash_key, range_key in indexes.values():
        attributes.add(hash_key)
        if range_key:
            attributes.add(range_key)
    arguments: dict[str, Any] = {
        "TableName": name,
        "KeySchema": [{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        "AttributeDefinitions": [{"AttributeName": a, "AttributeType": "S"} for a in sorted(attributes)],
        "BillingMode": "PAY_PER_REQUEST",
    }
    if indexes:
        arguments["GlobalSecondaryIndexes"] = [
            {
                "IndexName": index,
                "KeySchema": [
                    {"AttributeName": hash_key, "KeyType": "HASH"},
                    *([{"AttributeName": range_key, "KeyType": "RANGE"}] if range_key else []),
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
            for index, (hash_key, range_key) in indexes.items()
        ]
    client.create_table(**arguments)


class _Projects:
    """The metadata store: every namespace gets a project; how many were made is counted."""

    def __init__(self) -> None:
        self.created: list[str] = []
        self.fail_next = False

    def create_project(self, *, name: str, description: str) -> ProjectResult:  # noqa: ARG002
        if self.fail_next:
            from coa_common.metadata_store import MetadataStoreError

            self.fail_next = False
            raise MetadataStoreError("no project")
        self.created.append(name)
        return ProjectResult(project_id=f"project-{len(self.created)}", name=name)


class World:
    """The deployment in small: three tables, the seeded roles, and the request path."""

    def __init__(self, client, projects: _Projects) -> None:
        self.client = client
        self.projects = projects
        self.groups: dict[str, list[str]] = {}
        # Whose token it is: a person's, unless a test says an agent's.
        self.token_type = TokenType.JWT
        # False: the authorizer keeps what it resolved, as a warm function does
        # (test_authorizer_grant_freshness).
        self.forgets_roles = True

    # ── the request path ────────────────────────────────────────────────────────────

    def decide(self, who: str, method: str, resource: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        """The real authorizer's answer. Grants made a moment ago count: the role cache is dropped, as the
        grants table's stream does in the deployment."""
        import coa_control_plane.authorization.handler as authorizer

        if self.forgets_roles:
            authorizer._roles_cache.clear()
            authorizer._column_restricted_cache.clear()
        person = TokenValidationResult(
            principal_id=who,
            sub=f"sub-{who}",
            email=who,
            groups=list(self.groups.get(who, [])),
            token_type=self.token_type,
            claims={"sub": f"sub-{who}", "email": who},
        )
        event = {
            "methodArn": f"arn:aws:execute-api:{_REGION}:123456789012:api/stage/{method}{resource}",
            "headers": {"Authorization": "Bearer a-token"},
            "httpMethod": method,
            "resource": resource,
            "pathParameters": params or {},
        }
        with patch(f"{_H}._get_token_authorizer") as tokens:
            tokens.return_value.validate.return_value = person
            return authorizer.handler(event, None)

    def allowed(self, who: str, method: str, resource: str, params: dict[str, str] | None = None) -> bool:
        return self.decide(who, method, resource, params)["policyDocument"]["Statement"][0]["Effect"] == "Allow"

    def call(
        self,
        who: str,
        method: str,
        resource: str,
        params: dict[str, str] | None = None,
        body: Any = None,
        query: dict[str, str] | None = None,
        decided: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """The request, decided and then handled. A refusal by the authorizer is the gateway's 403.

        ``decided`` is an answer the authorizer gave earlier, for a test of what the handler
        does when the grants changed since (the authorizer keeps resolved roles for a while).
        """
        from coa_control_plane.grants import grants_handler
        from coa_control_plane.namespace import namespace_api_handler

        answer = decided or self.decide(who, method, resource, params)
        if answer["policyDocument"]["Statement"][0]["Effect"] != "Allow":
            return 403, dict(_DENIED_BY_GATEWAY)
        router = grants_handler.handler if "grants" in resource else namespace_api_handler.handler
        response = router(
            {
                "httpMethod": method,
                "resource": resource,
                "path": resource,
                "pathParameters": params or {},
                "queryStringParameters": query,
                "headers": {},
                "body": None if body is None else json.dumps(body),
                "requestContext": {"authorizer": answer["context"]},
            },
            None,
        )
        return response["statusCode"], json.loads(response["body"])

    # ── what the tests do through it ────────────────────────────────────────────────

    def grant_platform_role(self, to: str, role: str, *, by: str = ADMIN, **extra: Any) -> tuple[int, dict[str, Any]]:
        return self.call(
            by, "POST", "/grants", body={"principalType": "User", "principalId": to, "role": role, **extra}
        )

    def create(self, who: str, name: str, *, owner: str | None = None) -> tuple[int, dict[str, Any]]:
        return self.call(who, "POST", "/namespaces", body={"name": name, "owner": owner or who})

    def created(self, who: str, name: str, *, owner: str | None = None) -> str:
        status, body = self.create(who, name, owner=owner)
        assert status == 201, body
        return body["namespace"]["namespaceId"]

    def listed(self, who: str) -> list[str]:
        status, body = self.call(who, "GET", "/namespaces")
        assert status == 200, body
        return sorted(namespace["name"] for namespace in body["namespaces"])

    def forget(self, namespace_id: str) -> None:
        """What the deletion pipeline's last step does: the namespace record is gone."""
        self.client.delete_item(TableName=_NAMESPACES, Key={"PK": {"S": f"NS#{namespace_id}"}, "SK": {"S": "METADATA"}})

    def slots(self, who: str) -> list[dict[str, Any]]:
        return self.client.query(
            TableName=_NAMESPACES,
            KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": f"NS_CREATOR#{who}"}},
            ConsistentRead=True,
        )["Items"]


@pytest.fixture()
def world(monkeypatch):
    """The tables, the seeded roles, one administrator; every cached client of the handlers dropped."""
    import coa_control_plane.authorization.handler as authorizer
    from coa_control_plane.namespace import (
        create_handler,
        delete_handler,
        get_handler,
        update_handler,
        update_status_handler,
    )

    for name, value in {
        "AWS_REGION": _REGION,
        "AWS_DEFAULT_REGION": _REGION,
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "JWKS_ISSUER": "https://login.example.com",
        "NAMESPACES_TABLE": _NAMESPACES,
        "ROLES_TABLE": _ROLES,
        "RESOURCE_ROLE_MAPPINGS_TABLE": _MAPPINGS,
        "NAMESPACES_TABLE_NAME": _NAMESPACES,
        "ROLES_TABLE_NAME": _ROLES,
        "RESOURCE_ROLE_MAPPINGS_TABLE_NAME": _MAPPINGS,
        "RESOURCE_PREFIX": "coa-test-",
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("ALLOW_WITHOUT_ROLES", "CACHE_INVALIDATION_TABLE_NAME", "ATHENA_RESULTS_BUCKET_SSM"):
        monkeypatch.delenv(name, raising=False)

    def forget_clients() -> None:
        authorizer._token_authorizer = None
        authorizer._namespaces_dao = None
        authorizer._cache_invalidation_dao = None
        authorizer._roles_cache.clear()
        authorizer._column_restricted_cache.clear()
        create_handler._service = None
        for module in (delete_handler, get_handler, update_handler, update_status_handler):
            module._ns_dao = None

    projects = _Projects()
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        _table(client, _NAMESPACES, {"NameByIndex": ("name", None)})
        _table(client, _ROLES, {})
        _table(
            client,
            _MAPPINGS,
            {
                "PrincipalIndex": ("principalKey", "resourceRoleKey"),
                "NamespaceGrantsIndex": ("namespaceKey", "principalRoleKey"),
            },
        )
        for (partition, role_id), seed in _SEEDED.items():
            client.put_item(
                TableName=_ROLES,
                Item={
                    "PK": {"S": partition},
                    "SK": {"S": f"ROLE#{role_id}"},
                    "name": {"S": role_id},
                    "isBuiltIn": {"BOOL": True},
                    "scope": {"S": "GLOBAL" if partition == "GLOBAL" else "NAMESPACE"},
                    "cedarPolicy": {"S": load_seed_policy(seed)},
                },
            )
        # The first administrator, as the deployment's seed writes a platform grant.
        client.put_item(
            TableName=_MAPPINGS,
            Item={
                "PK": {"S": f"Platform::GLOBAL#User::{ADMIN}"},
                "SK": {"S": "ROLE#platform-admin"},
                "resourceType": {"S": "Platform"},
                "resourceId": {"S": "GLOBAL"},
                "principalType": {"S": "User"},
                "principalId": {"S": ADMIN},
                "role": {"S": "platform-admin"},
                "principalKey": {"S": f"User::{ADMIN}"},
                "resourceRoleKey": {"S": "Platform::GLOBAL#ROLE#platform-admin"},
                "namespaceKey": {"S": "NS#GLOBAL"},
                "principalRoleKey": {"S": f"User::{ADMIN}#ROLE#platform-admin"},
                "grantedBy": {"S": "system"},
                "grantedAt": {"S": "2026-01-01T00:00:00+00:00"},
            },
        )
        forget_clients()
        with patch("coa_control_plane.namespace.create_handler.build_metadata_store_client", return_value=projects):
            yield World(client, projects)
        forget_clients()


@pytest.fixture()
def settled(world: World) -> World:
    """Alice holds the creator role; Bob owns ``finance``, which the administrator created for him."""
    assert world.grant_platform_role(ALICE, "namespace-creator")[0] == 201
    world.bobs = world.created(ADMIN, "finance", owner=BOB)  # type: ignore[attr-defined]
    return world


# ── with the role: create, and be the owner ─────────────────────────────────────────────


def test_a_creator_creates_a_namespace_and_is_its_owner(settled: World):
    status, body = settled.create(ALICE, "sales")
    assert status == 201, body
    namespace_id = body["namespace"]["namespaceId"]
    assert body["namespace"]["owner"] == ALICE

    # The owner's grant is the one thing that gives her anything there.
    status, grants = settled.call(ALICE, "GET", "/principals/{principalId}/grants", {"principalId": "me"})
    assert status == 200, grants
    held = {(grant.get("namespaceId"), grant["role"]) for grant in grants["grants"]}
    assert (namespace_id, "namespace-owner") in held
    record = settled.client.get_item(
        TableName=_NAMESPACES, Key={"PK": {"S": f"NS#{namespace_id}"}, "SK": {"S": "METADATA"}}
    )["Item"]
    assert record["createdBy"]["S"] == ALICE


@pytest.mark.parametrize(
    ("method", "resource", "body"),
    [
        ("GET", "/namespaces/{namespaceId}", None),
        ("PUT", "/namespaces/{namespaceId}", {"description": "Sales, kept by Alice"}),
        (
            "POST",
            "/namespaces/{namespaceId}/grants",
            {"principalType": "User", "principalId": CAROL, "role": "data-analyst"},
        ),
        ("PATCH", "/namespaces/{namespaceId}/status", {"status": "ARCHIVED"}),
    ],
)
def test_a_creator_does_in_their_own_namespace_what_an_owner_does(settled: World, method, resource, body):
    own = settled.created(ALICE, "sales")
    status, answer = settled.call(ALICE, method, resource, {"namespaceId": own}, body)
    assert status in (200, 201), answer


@pytest.mark.parametrize(
    ("method", "resource"),
    [
        ("DELETE", "/namespaces/{namespaceId}"),
        ("PUT", "/namespaces/{namespaceId}/agent-access"),
        ("POST", "/namespaces/{namespaceId}/query"),
        ("POST", "/namespaces/{namespaceId}/sources"),
        ("POST", "/namespaces/{namespaceId}/metrics"),
        ("POST", "/namespaces/{namespaceId}/induce"),
        ("DELETE", "/namespaces/{namespaceId}/grants/{grantId}"),
    ],
)
def test_the_rest_of_an_owners_actions_are_allowed_there_too(settled: World, method, resource):
    """The routes whose handlers live in other services: the decision is the authorizer's, asked for real."""
    own = settled.created(ALICE, "sales")
    assert settled.allowed(ALICE, method, resource, {"namespaceId": own}) is True


# ── with the role: nothing of anybody else's ────────────────────────────────────────────


def test_the_list_shows_a_creator_their_own_namespaces_and_no_one_elses(settled: World):
    assert settled.listed(ALICE) == []  # the role alone opens the (empty) list: no refusal, nothing of Bob's
    settled.created(ALICE, "sales")
    assert settled.listed(ALICE) == ["sales"]
    assert settled.listed(BOB) == ["finance"]
    assert settled.listed(ADMIN) == ["finance", "sales"]


def test_a_creator_cannot_read_another_persons_namespace_by_its_id(settled: World):
    assert settled.call(ALICE, "GET", "/namespaces/{namespaceId}", {"namespaceId": settled.bobs}) == (
        403,
        _DENIED_BY_GATEWAY,
    )


def test_a_creator_cannot_change_another_persons_namespace(settled: World):
    status, _ = settled.call(
        ALICE, "PUT", "/namespaces/{namespaceId}", {"namespaceId": settled.bobs}, {"description": "mine now"}
    )
    assert status == 403
    assert (
        settled.call(BOB, "GET", "/namespaces/{namespaceId}", {"namespaceId": settled.bobs})[1]["namespace"].get(
            "description"
        )
        != "mine now"
    )


def test_a_creator_cannot_archive_or_delete_another_persons_namespace(settled: World):
    target = {"namespaceId": settled.bobs}
    assert settled.call(ALICE, "PATCH", "/namespaces/{namespaceId}/status", target, {"status": "ARCHIVED"})[0] == 403
    assert settled.call(ALICE, "DELETE", "/namespaces/{namespaceId}", target)[0] == 403
    assert settled.call(BOB, "GET", "/namespaces/{namespaceId}", target)[1]["namespace"]["status"] == "ACTIVE"


def test_a_creator_cannot_grant_or_list_access_in_another_persons_namespace(settled: World):
    target = {"namespaceId": settled.bobs}
    status, _ = settled.call(
        ALICE,
        "POST",
        "/namespaces/{namespaceId}/grants",
        target,
        {"principalType": "User", "principalId": ALICE, "role": "namespace-owner"},
    )
    assert status == 403
    assert settled.call(ALICE, "GET", "/namespaces/{namespaceId}/grants", target)[0] == 403
    status, grants = settled.call(BOB, "GET", "/namespaces/{namespaceId}/grants", target)
    assert status == 200 and [grant["principalId"] for grant in grants["grants"]] == [BOB]


def test_a_creator_cannot_open_another_persons_namespace_to_agents(settled: World):
    target = {"namespaceId": settled.bobs}
    for method in ("GET", "PUT", "DELETE"):
        assert settled.allowed(ALICE, method, "/namespaces/{namespaceId}/agent-access", target) is False, method
    assert settled.allowed(BOB, "PUT", "/namespaces/{namespaceId}/agent-access", target) is True


@pytest.mark.parametrize(
    "resource",
    [
        "/namespaces/{namespaceId}/query",
        "/namespaces/{namespaceId}/translate",
        "/namespaces/{namespaceId}/kb/search",
        "/namespaces/{namespaceId}/graph/traverse",
    ],
)
def test_a_creator_cannot_query_another_persons_namespace(settled: World, resource: str):
    target = {"namespaceId": settled.bobs}
    assert settled.allowed(ALICE, "POST", resource, target) is False
    assert settled.allowed(BOB, "POST", resource, target) is True


def test_no_mapped_route_on_another_persons_namespace_is_allowed_to_a_creator(settled: World):
    """Every route of the API that names a namespace, asked for Bob's: none is Alice's, each is Bob's or the admin's."""
    from coa_control_plane.authorization.handler import _PATH_MAPPING

    settled.created(ALICE, "sales")
    asked = 0
    for resource, methods in _PATH_MAPPING.items():
        if "{namespaceId}" not in resource:
            continue
        for method in methods:
            asked += 1
            assert settled.allowed(ALICE, method, resource, {"namespaceId": settled.bobs}) is False, (method, resource)
            assert settled.allowed(ADMIN, method, resource, {"namespaceId": settled.bobs}) is True, (method, resource)
    assert asked > 70


# ── with the role: nothing of the platform's ────────────────────────────────────────────


def test_a_creator_cannot_grant_or_revoke_a_platform_role_or_read_the_members(settled: World):
    for role in ("platform-admin", "platform-viewer", "namespace-creator"):
        assert settled.grant_platform_role(CAROL, role, by=ALICE)[0] == 403, role
        assert settled.grant_platform_role(ALICE, role, by=ALICE)[0] == 403, role
    assert settled.call(ALICE, "GET", "/grants")[0] == 403

    status, members = settled.call(ADMIN, "GET", "/grants")
    assert status == 200
    alices = next(grant for grant in members["grants"] if grant["principalId"] == ALICE)
    assert settled.call(ALICE, "DELETE", "/grants/{grantId}", {"grantId": alices["grantId"]})[0] == 403


def test_the_role_is_not_a_namespace_role_an_owner_could_hand_out(settled: World):
    own = settled.created(ALICE, "sales")
    status, body = settled.call(
        ALICE,
        "POST",
        "/namespaces/{namespaceId}/grants",
        {"namespaceId": own},
        {"principalType": "User", "principalId": CAROL, "role": "namespace-creator"},
    )
    assert (status, body["message"]) == (404, "Role not found in namespace")
    assert settled.create(CAROL, "carols")[0] == 403


def test_a_creator_creates_for_themselves_only(settled: World):
    status, body = settled.create(ALICE, "planted", owner=BOB)
    assert status == 403
    assert body["code"] == "namespace.owner_must_be_creator"
    assert settled.listed(BOB) == ["finance"]
    assert settled.projects.created == [settled.projects.created[0]]  # only Bob's own, made by the administrator
    assert settled.slots(ALICE) == []
    # The same account written another way is still her.
    assert settled.create(ALICE, "sales", owner="Alice@Example.com")[0] == 201


# ── without the role ────────────────────────────────────────────────────────────────────


def test_somebody_without_any_role_cannot_create_a_namespace(settled: World):
    assert settled.create(CAROL, "carols") == (403, _DENIED_BY_GATEWAY)
    assert settled.projects.created == [settled.projects.created[0]]


def test_an_owner_without_the_role_cannot_create_another_namespace(settled: World):
    """Owning a namespace is not the role: Bob runs ``finance`` and still cannot create."""
    assert settled.create(BOB, "bobs-second") == (403, _DENIED_BY_GATEWAY)


def test_a_platform_viewer_cannot_create_a_namespace(settled: World):
    assert settled.grant_platform_role(CAROL, "platform-viewer")[0] == 201
    assert settled.listed(CAROL) == ["finance"]
    assert settled.create(CAROL, "carols") == (403, _DENIED_BY_GATEWAY)


def test_after_the_role_is_revoked_the_owner_keeps_the_namespace_and_creates_no_more(settled: World):
    own = settled.created(ALICE, "sales")
    members = settled.call(ADMIN, "GET", "/grants")[1]["grants"]
    grant_id = next(grant["grantId"] for grant in members if grant["principalId"] == ALICE)
    assert settled.call(ADMIN, "DELETE", "/grants/{grantId}", {"grantId": grant_id})[0] == 200

    assert settled.create(ALICE, "second") == (403, _DENIED_BY_GATEWAY)
    assert settled.call(ALICE, "GET", "/namespaces/{namespaceId}", {"namespaceId": own})[0] == 200
    assert settled.listed(ALICE) == ["sales"]


# ── the platform administrator ──────────────────────────────────────────────────────────


def test_a_platform_administrator_creates_for_anybody_and_without_a_limit(world: World):
    for index in range(DEFAULT_MAX_CREATED_NAMESPACES + 2):
        world.created(ADMIN, f"team-{index}", owner=BOB if index % 2 else ADMIN)
    assert len(world.listed(ADMIN)) == DEFAULT_MAX_CREATED_NAMESPACES + 2
    assert world.slots(ADMIN) == [] and world.slots(BOB) == []
    # ...and still reads and changes what is not theirs.
    bobs = world.call(BOB, "GET", "/namespaces")[1]["namespaces"][0]["namespaceId"]
    assert world.call(ADMIN, "PUT", "/namespaces/{namespaceId}", {"namespaceId": bobs}, {"description": "x"})[0] == 200


def test_an_administrator_who_also_holds_the_role_is_still_an_administrator(world: World):
    assert world.grant_platform_role(ADMIN, "namespace-creator", maxNamespaces=1)[0] == 201
    world.created(ADMIN, "one")
    world.created(ADMIN, "two", owner=BOB)
    assert world.slots(ADMIN) == []


# ── how many ────────────────────────────────────────────────────────────────────────────


def test_a_grant_without_a_number_allows_the_default(settled: World):
    for index in range(DEFAULT_MAX_CREATED_NAMESPACES):
        settled.created(ALICE, f"mine-{index}")
    status, body = settled.create(ALICE, "one-too-many")
    assert status == 403
    assert body["code"] == "namespace.creation_limit_reached"
    assert (body["limit"], body["created"]) == (DEFAULT_MAX_CREATED_NAMESPACES, DEFAULT_MAX_CREATED_NAMESPACES)
    assert len(settled.listed(ALICE)) == DEFAULT_MAX_CREATED_NAMESPACES
    # Nothing was made for the refused one: no project, and its name is free.
    assert len(settled.projects.created) == 1 + DEFAULT_MAX_CREATED_NAMESPACES
    assert settled.created(ADMIN, "one-too-many")


def test_the_number_is_the_grants_and_an_administrator_changes_it(world: World):
    status, body = world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)
    assert (status, body["grant"]["maxNamespaces"]) == (201, 1)
    world.created(ALICE, "first")
    assert world.create(ALICE, "second")[1]["code"] == "namespace.creation_limit_reached"

    status, body = world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=2)
    assert (status, body["grant"]["maxNamespaces"]) == (200, 2)
    world.created(ALICE, "second")
    assert world.create(ALICE, "third")[1]["limit"] == 2

    members = world.call(ADMIN, "GET", "/grants")[1]["grants"]
    assert [g["maxNamespaces"] for g in members if g["role"] == "namespace-creator"] == [2]
    assert all("maxNamespaces" not in g for g in members if g["role"] != "namespace-creator")
    # Lowering it below what she has takes nothing away and allows nothing new.
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 200
    assert world.listed(ALICE) == ["first", "second"]
    assert world.create(ALICE, "third")[1]["created"] == 2


def test_granting_the_role_again_without_a_number_changes_nothing(settled: World):
    assert settled.grant_platform_role(ALICE, "namespace-creator")[0] == 409


@pytest.mark.parametrize("stated", [0, -1, 101, 2.5, "3", True, [3]])
def test_a_number_outside_the_range_is_refused(world: World, stated):
    status, body = world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=stated)
    assert status == 400, body
    assert world.create(ALICE, "sales") == (403, _DENIED_BY_GATEWAY)


def test_a_number_on_another_role_is_refused(world: World):
    status, body = world.grant_platform_role(CAROL, "platform-viewer", maxNamespaces=3)
    assert status == 400 and "namespace-creator" in body["message"]
    assert world.call(CAROL, "GET", "/namespaces")[0] == 403


def test_a_deleted_namespace_gives_its_place_back(world: World):
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=2)[0] == 201
    first = world.created(ALICE, "first")
    world.created(ALICE, "second")
    assert world.create(ALICE, "third")[0] == 403

    world.forget(first)
    world.created(ALICE, "third")
    assert world.create(ALICE, "fourth")[0] == 403
    assert len(world.slots(ALICE)) == 2


def test_an_archived_namespace_still_counts(world: World):
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 201
    own = world.created(ALICE, "first")
    assert (
        world.call(ALICE, "PATCH", "/namespaces/{namespaceId}/status", {"namespaceId": own}, {"status": "ARCHIVED"})[0]
        == 200
    )
    assert world.create(ALICE, "second")[1]["code"] == "namespace.creation_limit_reached"


def test_giving_the_ownership_away_does_not_give_the_place_back(world: World):
    """She created it: handing it to Bob and leaving does not make room for another."""
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 201
    own = {"namespaceId": world.created(ALICE, "first")}
    grant = {"principalType": "User", "principalId": BOB, "role": "namespace-owner"}
    assert world.call(ALICE, "POST", "/namespaces/{namespaceId}/grants", own, grant)[0] == 201
    hers = next(
        g["grantId"]
        for g in world.call(ALICE, "GET", "/namespaces/{namespaceId}/grants", own)[1]["grants"]
        if g["principalId"] == ALICE
    )
    assert world.call(ALICE, "DELETE", "/namespaces/{namespaceId}/grants/{grantId}", {**own, "grantId": hers})[0] == 200
    assert world.listed(ALICE) == []
    assert world.create(ALICE, "second")[1]["code"] == "namespace.creation_limit_reached"


def test_a_creation_that_failed_takes_no_place(world: World):
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 201
    world.projects.fail_next = True
    assert world.create(ALICE, "first")[0] == 500
    assert world.slots(ALICE) == []
    world.created(ALICE, "first")


def test_a_taken_name_takes_no_place(settled: World):
    assert settled.create(ALICE, "finance")[0] == 409
    assert settled.slots(ALICE) == []


def test_the_role_through_a_group_gives_each_member_their_own_count(world: World):
    status, _ = world.call(
        ADMIN,
        "POST",
        "/grants",
        body={
            "principalType": "Group",
            "principalId": "data-builders",
            "role": "namespace-creator",
            "maxNamespaces": 1,
        },
    )
    assert status == 201
    world.groups = {ALICE: ["data-builders"], BOB: ["data-builders"]}
    world.created(ALICE, "alices")
    world.created(BOB, "bobs")
    assert world.create(ALICE, "alices-second")[1]["code"] == "namespace.creation_limit_reached"
    assert world.create(CAROL, "carols") == (403, _DENIED_BY_GATEWAY)
    # Her own grant with a larger number is the one that counts.
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=2)[0] == 201
    world.created(ALICE, "alices-second")
    assert world.create(BOB, "bobs-second")[1]["limit"] == 1


# ── nothing is allowed on what could not be found out ─────────────────────────────────────────


def _revoke_creator(world: World, who: str) -> None:
    members = world.call(ADMIN, "GET", "/grants")[1]["grants"]
    grant_id = next(g["grantId"] for g in members if g["principalId"] == who and g["role"] == "namespace-creator")
    assert world.call(ADMIN, "DELETE", "/grants/{grantId}", {"grantId": grant_id})[0] == 200


def test_a_holder_whose_grant_was_just_revoked_creates_nothing_on_a_default(world: World):
    """The authorizer keeps resolved roles for up to a minute. Its answer from before the
    revocation reaches the handler, which reads the grants itself and finds none: refused,
    not counted against the default five."""
    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 201
    world.created(ALICE, "first")
    still_allowed = world.decide(ALICE, "POST", "/namespaces")
    _revoke_creator(world, ALICE)

    status, body = world.call(
        ALICE, "POST", "/namespaces", body={"name": "second", "owner": ALICE}, decided=still_allowed
    )
    assert (status, body["code"]) == (403, "namespace.creator_role_missing")
    assert world.listed(ALICE) == ["first"]
    assert len(world.projects.created) == 1


def test_a_group_whose_name_the_handler_cannot_read_back_gives_no_default(world: World):
    """The authorizer hands groups over joined by commas. A group named with one is not found
    again by the handler, so its number is not known: its members are refused, not given five."""
    status, _ = world.call(
        ADMIN,
        "POST",
        "/grants",
        body={"principalType": "Group", "principalId": "sales,east", "role": "namespace-creator", "maxNamespaces": 1},
    )
    assert status == 201
    world.groups = {ALICE: ["sales,east"]}
    status, body = world.create(ALICE, "alices")
    assert (status, body["code"]) == (403, "namespace.creator_role_missing")
    assert world.projects.created == [] and world.slots(ALICE) == []


def test_at_the_limit_a_holder_is_not_told_whether_a_name_is_taken(settled: World):
    assert settled.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 200
    settled.created(ALICE, "sales")
    taken = settled.create(ALICE, "finance")  # Bob's
    free = settled.create(ALICE, "nobody-has-this")
    assert taken[0] == free[0] == 403
    assert taken[1]["code"] == free[1]["code"] == "namespace.creation_limit_reached"


def test_whether_a_namespace_still_exists_is_asked_of_the_tables_leader(world: World, monkeypatch):
    """A read that lags or comes back short must not free the place of a namespace that is there:
    each one is read by itself, consistently, never in a batch."""
    from coa_common.dao import DynamoDBDAO

    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=1)[0] == 201
    own = world.created(ALICE, "first")

    asked: list[tuple[str, bool]] = []
    real_get = DynamoDBDAO.get

    def get(self, key, *, projection=None, consistent_read=False):
        if str(key.get("PK", "")).startswith("NS#"):
            asked.append((key["PK"], consistent_read))
        return real_get(self, key, projection=projection, consistent_read=consistent_read)

    def no_batches(self, keys, **_):
        raise AssertionError("the existence of a slot's namespace is not read in a batch")

    monkeypatch.setattr(DynamoDBDAO, "get", get)
    monkeypatch.setattr(DynamoDBDAO, "batch_get", no_batches)
    assert world.create(ALICE, "second")[1]["code"] == "namespace.creation_limit_reached"
    assert (f"NS#{own}", True) in asked


def test_an_existence_read_that_fails_creates_nothing(world: World, monkeypatch):
    from coa_common.dao import DynamoDBDAO

    assert world.grant_platform_role(ALICE, "namespace-creator", maxNamespaces=2)[0] == 201
    world.created(ALICE, "first")
    real_get = DynamoDBDAO.get

    def get(self, key, *, projection=None, consistent_read=False):
        if str(key.get("PK", "")).startswith("NS#") and key.get("SK") == "METADATA" and projection == ["PK"]:
            raise RuntimeError("the table did not answer")
        return real_get(self, key, projection=projection, consistent_read=consistent_read)

    monkeypatch.setattr(DynamoDBDAO, "get", get)
    assert world.create(ALICE, "second")[0] == 500
    monkeypatch.setattr(DynamoDBDAO, "get", real_get)
    assert world.listed(ALICE) == ["first"] and len(world.slots(ALICE)) == 1


def test_an_agents_token_of_a_holder_creates_nothing(settled: World):
    """The role is given to a person. A token that is not a person's creates only as an administrator."""
    settled.token_type = TokenType.AGENT_ACCESS_TOKEN
    status, body = settled.create(ALICE, "by-an-agent")
    assert (status, body["code"]) == (403, "namespace.creator_not_a_person")
    assert settled.slots(ALICE) == []
    # A platform administrator's agent token still creates.
    assert settled.create(ADMIN, "by-the-admins-agent")[0] == 201


# ── the places: unit level ──────────────────────────────────────────────────────────────


def _caller(principal: str = ALICE):
    from coa_control_plane.namespace.creation import Caller

    return Caller(principal=principal, groups=(), platform_admin=False)


def _dao():
    from coa_common.dao import DynamoDBDAO

    return DynamoDBDAO(_NAMESPACES, region=_REGION)


def _record(world: World, namespace_id: str) -> None:
    world.client.put_item(
        TableName=_NAMESPACES,
        Item={"PK": {"S": f"NS#{namespace_id}"}, "SK": {"S": "METADATA"}, "namespaceId": {"S": namespace_id}},
    )


def test_two_requests_cannot_both_take_the_last_place(world: World):
    """Both looked while one place was free; the write of the second finds it taken."""
    from coa_control_plane.namespace import creation

    dao = _dao()
    real_query = dao.query_all
    raced: list[int] = []

    def query_then_lose_the_race(params):
        items = real_query(params)
        if not raced:
            raced.append(1)
            creation.take_slot(_caller(), "ns-other-request", limit=1, namespaces_dao=_dao(), now=1000.0)
        return items

    dao.query_all = query_then_lose_the_race  # type: ignore[method-assign]
    with pytest.raises(creation.CreationRefused) as refused:
        creation.take_slot(_caller(), "ns-this-request", limit=1, namespaces_dao=dao, now=1000.0)
    assert refused.value.code == creation.CODE_BUSY
    assert [slot["namespaceId"]["S"] for slot in world.slots(ALICE)] == ["ns-other-request"]


def test_a_place_whose_namespace_was_never_written_is_free_once_the_creation_cannot_be_running(world: World):
    from coa_control_plane.namespace import creation

    creation.take_slot(_caller(), "ns-died", limit=1, namespaces_dao=_dao(), now=1000.0)
    with pytest.raises(creation.CreationRefused):
        creation.take_slot(
            _caller(), "ns-next", limit=1, namespaces_dao=_dao(), now=1000.0 + creation.PENDING_SECONDS - 1
        )
    creation.take_slot(_caller(), "ns-next", limit=1, namespaces_dao=_dao(), now=1000.0 + creation.PENDING_SECONDS)
    assert [slot["namespaceId"]["S"] for slot in world.slots(ALICE)] == ["ns-next"]


def test_places_above_a_lowered_limit_still_count(world: World):
    from coa_control_plane.namespace import creation

    for index in range(3):
        creation.take_slot(_caller(), f"ns-{index}", limit=3, namespaces_dao=_dao(), now=1000.0)
        _record(world, f"ns-{index}")
    world.forget("ns-0")
    world.forget("ns-1")  # she keeps the one in the third place; the limit is now 2
    later = 1000.0 + creation.PENDING_SECONDS
    creation.take_slot(_caller(), "ns-3", limit=2, namespaces_dao=_dao(), now=later)
    _record(world, "ns-3")
    with pytest.raises(creation.CreationRefused) as refused:
        creation.take_slot(_caller(), "ns-4", limit=2, namespaces_dao=_dao(), now=later)
    assert refused.value.code == creation.CODE_LIMIT_REACHED


def test_two_requests_cannot_both_take_a_place_beside_one_kept_above_a_lowered_limit(world: World):
    """The limit was 3 and is 2; she keeps one namespace, in the third place. Two requests look at
    once: each sees room for one. Only one place may be offered to them, or both would take one."""
    from coa_control_plane.namespace import creation

    for index in range(3):
        creation.take_slot(_caller(), f"ns-{index}", limit=3, namespaces_dao=_dao(), now=1000.0)
        _record(world, f"ns-{index}")
    world.forget("ns-0")
    world.forget("ns-1")
    later = 1000.0 + creation.PENDING_SECONDS

    dao = _dao()
    real_query = dao.query_all
    raced: list[int] = []

    def query_then_lose_the_race(params):
        items = real_query(params)
        if not raced:
            raced.append(1)
            creation.take_slot(_caller(), "ns-other-request", limit=2, namespaces_dao=_dao(), now=later)
            _record(world, "ns-other-request")
        return items

    dao.query_all = query_then_lose_the_race  # type: ignore[method-assign]
    with pytest.raises(creation.CreationRefused) as refused:
        creation.take_slot(_caller(), "ns-this-request", limit=2, namespaces_dao=dao, now=later)
    assert refused.value.code == creation.CODE_BUSY
    held = sorted(slot["namespaceId"]["S"] for slot in world.slots(ALICE))
    assert "ns-this-request" not in held and "ns-2" in held and "ns-other-request" in held


def test_one_persons_places_are_not_anothers(world: World):
    from coa_control_plane.namespace import creation

    creation.take_slot(_caller(ALICE), "ns-a", limit=1, namespaces_dao=_dao(), now=1000.0)
    creation.take_slot(_caller(BOB), "ns-b", limit=1, namespaces_dao=_dao(), now=1000.0)
    assert len(world.slots(ALICE)) == len(world.slots(BOB)) == 1


@pytest.mark.parametrize(
    ("stored", "allowed"),
    [
        (None, DEFAULT_MAX_CREATED_NAMESPACES),
        (3, 3),
        (100, 100),
        (1000, 100),
        (0, 0),
        (-2, 0),
        ("7", 0),
        (2.5, 0),
        (True, 0),
    ],
)
def test_a_stored_number_that_cannot_be_read_allows_nothing(stored, allowed):
    from coa_control_plane.namespace.creation import _stated_limit

    assert _stated_limit({} if stored is None else {"maxNamespaces": stored}) == allowed


def test_a_request_without_a_caller_creates_nothing(world: World):
    """Not reachable through the gateway; a direct invocation of the function is still nobody's."""
    from coa_control_plane.namespace import create_handler

    for context in ({}, {"authorizer": {}}, {"authorizer": {"userId": "  ", "globalRoles": "platform-admin"}}):
        response = create_handler.handler(
            {
                "httpMethod": "POST",
                "path": "/namespaces",
                "headers": {},
                "body": json.dumps({"name": "sales", "owner": ALICE}),
                "requestContext": context,
            },
            None,
        )
        assert response["statusCode"] == 403, context
        assert json.loads(response["body"])["code"] == "namespace.creator_unknown"
    assert world.projects.created == []
