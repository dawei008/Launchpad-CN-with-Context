# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A built-in namespace role seeded after a namespace was created (``ontology-analyst``) is
offered and grantable there, read from the template; nothing else changes for older namespaces."""

from __future__ import annotations

import json
import os
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.dao import PaginatedResult

os.environ.update(
    {
        "ROLES_TABLE": "test-roles",
        "RESOURCE_ROLE_MAPPINGS_TABLE": "test-mappings",
        "AWS_REGION": "us-east-1",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
)

from coa_control_plane.grants.create_handler import handler as create_grant  # noqa: E402
from coa_control_plane.roles import late_templates  # noqa: E402
from coa_control_plane.roles.namespace_roles_handler import handler as roles  # noqa: E402

pytestmark = pytest.mark.unit

OLD_NS = "550e8400-e29b-41d4-a716-446655440000"  # created before the template was seeded
NEW_NS = "660e8400-e29b-41d4-a716-446655440000"  # created after: has its own copy
NO_NS = "770e8400-e29b-41d4-a716-446655440000"  # no such namespace
ROLE = "ontology-analyst"
POLICY = 'permit (principal, action == SCL::Action::"viewOntology", resource);'
SERVICE_ROLE = "mcp-service-reader"
SERVICE_POLICY = 'permit (principal, action == SCL::Action::"query", resource);'


def _role(pk: str, role_id: str, **more: Any) -> dict[str, Any]:
    return {"PK": pk, "SK": f"ROLE#{role_id}", "name": role_id, "isBuiltIn": True, "scope": "NAMESPACE", **more}


class Roles:
    """The Roles table: templates (one of them only where a service identity is configured), a
    namespace older than ``ontology-analyst`` and one that got its copy at creation."""

    def __init__(self) -> None:
        template = _role(
            "NAMESPACE_TEMPLATE", ROLE, name="Ontology Analyst", description="the template's", cedarPolicy=POLICY
        )
        items = [
            template,
            _role("NAMESPACE_TEMPLATE", "data-analyst"),
            _role("NAMESPACE_TEMPLATE", "namespace-owner"),
            _role(
                "NAMESPACE_TEMPLATE",
                SERVICE_ROLE,
                name="MCP Service Reader",
                description="the template's",
                cedarPolicy=SERVICE_POLICY,
            ),
            _role(f"NS#{OLD_NS}", "data-analyst"),
            _role(f"NS#{OLD_NS}", "namespace-owner"),
            _role(f"NS#{NEW_NS}", "data-analyst"),
            _role(f"NS#{NEW_NS}", "namespace-owner"),
            _role(f"NS#{NEW_NS}", ROLE, name="Ontology Analyst", description="the namespace's own", cedarPolicy=POLICY),
            _role(f"NS#{NEW_NS}", SERVICE_ROLE, description="the namespace's own", cedarPolicy=SERVICE_POLICY),
        ]
        self.items = {(item["PK"], item["SK"]): item for item in items}
        self.put = MagicMock()

    def get(self, key: dict[str, str]) -> dict[str, Any] | None:
        return self.items.get((key["PK"], key["SK"]))

    def query(self, params: Any) -> PaginatedResult:
        pk = params.expression_values[":pk"]
        found = sorted((item for (item_pk, _), item in self.items.items() if item_pk == pk), key=lambda i: i["SK"])
        return PaginatedResult(items=found, last_evaluated_key=None)


def _list(namespace: str, table: Roles) -> list[dict[str, Any]]:
    with patch("coa_control_plane.roles.namespace_roles_handler.DynamoDBDAO", return_value=table):
        response = roles({"httpMethod": "GET", "pathParameters": {"namespaceId": namespace}}, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])["roles"]


def _detail(namespace: str, role_id: str, table: Roles) -> dict[str, Any]:
    with patch("coa_control_plane.roles.namespace_roles_handler.DynamoDBDAO", return_value=table):
        return roles({"httpMethod": "GET", "pathParameters": {"namespaceId": namespace, "roleId": role_id}}, None)


def _grant(namespace: str, role_id: str, table: Roles) -> tuple[dict[str, Any], MagicMock]:
    mappings = MagicMock()
    event = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/grants",
        "pathParameters": {"namespaceId": namespace},
        "requestContext": {"authorizer": {"claims": {"email": "owner@example.com"}}},
        "body": json.dumps({"principalType": "Group", "principalId": "launchpad-users", "role": role_id}),
    }
    with patch("coa_control_plane.grants.create_handler.DynamoDBDAO", side_effect=[table, mappings]):
        return create_grant(event, None), mappings


class TestAnOlderNamespaceOffersTheRole:
    def test_the_listing_has_it_from_the_template_in_role_id_order(self) -> None:
        listed = _list(OLD_NS, Roles())
        assert [role["roleId"] for role in listed] == ["data-analyst", SERVICE_ROLE, "namespace-owner", ROLE]
        added = listed[-1]
        assert (added["name"], added["description"], added["isBuiltIn"], added["scope"]) == (
            "Ontology Analyst",
            "the template's",
            True,
            "NAMESPACE",
        )

    def test_its_detail_is_the_templates_policy(self) -> None:
        response = _detail(OLD_NS, ROLE, Roles())
        assert response["statusCode"] == 200
        role = json.loads(response["body"])["role"]
        assert (role["roleId"], role["cedarPolicy"], role["scope"]) == (ROLE, POLICY, "NAMESPACE")

    def test_it_can_be_granted_and_the_grant_is_an_ordinary_one(self) -> None:
        table = Roles()
        response, mappings = _grant(OLD_NS, ROLE, table)
        assert response["statusCode"] == 201
        (item,), _ = mappings.put.call_args
        assert (item["PK"], item["SK"], item["role"]) == (
            f"Namespace::{OLD_NS}#Group::launchpad-users",
            f"ROLE#{ROLE}",
            ROLE,
        )
        # Nothing is written to the Roles table: the template stands in, no copy is made.
        table.put.assert_not_called()


class TestNothingElseChanges:
    def test_a_namespace_with_its_own_copy_shows_that_copy_once(self) -> None:
        listed = _list(NEW_NS, Roles())
        assert [role["roleId"] for role in listed] == ["data-analyst", SERVICE_ROLE, "namespace-owner", ROLE]
        assert [listed[1]["description"], listed[-1]["description"]] == ["the namespace's own"] * 2

    def test_a_namespace_that_does_not_exist_is_not_offered_the_services_role_either(self) -> None:
        table = Roles()
        assert _detail(NO_NS, SERVICE_ROLE, table)["statusCode"] == 404
        response, mappings = _grant(NO_NS, SERVICE_ROLE, table)
        assert (response["statusCode"], json.loads(response["body"])["message"]) == (404, "Role not found in namespace")
        mappings.put.assert_not_called()

    def test_a_namespace_that_does_not_exist_offers_nothing_and_refuses_the_grant(self) -> None:
        table = Roles()
        assert _list(NO_NS, table) == []
        assert _detail(NO_NS, ROLE, table)["statusCode"] == 404
        response, mappings = _grant(NO_NS, ROLE, table)
        assert response["statusCode"] == 404
        mappings.put.assert_not_called()

    def test_an_unknown_role_is_still_not_found(self) -> None:
        response, mappings = _grant(OLD_NS, "no-such-role", Roles())
        assert response["statusCode"] == 404
        mappings.put.assert_not_called()

    def test_without_the_template_the_role_is_not_offered(self) -> None:
        """A deployment whose authnz stack has not seeded it: the role is not listed and cannot be granted."""
        table = Roles()
        del table.items[("NAMESPACE_TEMPLATE", f"ROLE#{ROLE}")]
        assert ROLE not in [role["roleId"] for role in _list(OLD_NS, table)]
        assert _grant(OLD_NS, ROLE, table)[0]["statusCode"] == 404


class TestTheServicesRole:
    """``mcp-service-reader``: which namespaces a service runtime serves is set after the deployment
    (its pin), so the namespace whose owner grants the role may be older than the role's template."""

    def test_an_older_namespace_offers_it_from_the_template_and_its_owner_can_grant_it(self) -> None:
        table = Roles()
        assert SERVICE_ROLE in [role["roleId"] for role in _list(OLD_NS, table)]
        detail = _detail(OLD_NS, SERVICE_ROLE, table)
        assert detail["statusCode"] == 200
        assert json.loads(detail["body"])["role"]["cedarPolicy"] == SERVICE_POLICY
        response, mappings = _grant(OLD_NS, SERVICE_ROLE, table)
        assert response["statusCode"] == 201
        (item,), _ = mappings.put.call_args
        assert (item["PK"], item["SK"], item["role"]) == (
            f"Namespace::{OLD_NS}#Group::launchpad-users",
            f"ROLE#{SERVICE_ROLE}",
            SERVICE_ROLE,
        )
        # No copy is written into the namespace: the template stands in.
        table.put.assert_not_called()

    def test_a_deployment_without_a_service_identity_has_no_template_and_offers_the_role_nowhere(self) -> None:
        """The authnz stack seeds the template only with ``mcp_service_identities``: no role to grant by mistake."""
        table = Roles()
        del table.items[("NAMESPACE_TEMPLATE", f"ROLE#{SERVICE_ROLE}")]
        assert SERVICE_ROLE not in [role["roleId"] for role in _list(OLD_NS, table)]
        assert _detail(OLD_NS, SERVICE_ROLE, table)["statusCode"] == 404
        response, mappings = _grant(OLD_NS, SERVICE_ROLE, table)
        assert (response["statusCode"], json.loads(response["body"])["message"]) == (404, "Role not found in namespace")
        mappings.put.assert_not_called()

    def test_a_namespaces_own_copy_of_the_role_wins_over_the_template(self) -> None:
        """A namespace that holds its own copy of the role keeps it: the copy wins over the template."""
        table = Roles()
        table.items[(f"NS#{OLD_NS}", f"ROLE#{SERVICE_ROLE}")] = _role(
            f"NS#{OLD_NS}", SERVICE_ROLE, description="the namespace's own copy", cedarPolicy=SERVICE_POLICY
        )
        listed = {role["roleId"]: role for role in _list(OLD_NS, table)}
        assert listed[SERVICE_ROLE]["description"] == "the namespace's own copy"
        assert _grant(OLD_NS, SERVICE_ROLE, table)[0]["statusCode"] == 201


class TestWhichRolesAreTreatedThisWay:
    def test_the_ontology_analyst_and_the_services_role_and_no_other(self) -> None:
        assert {ROLE, SERVICE_ROLE} == late_templates.OFFERED_IN_EVERY_NAMESPACE

    def test_the_copy_has_the_shape_namespace_creation_gives(self) -> None:
        copy = late_templates.namespace_role(Roles(), OLD_NS, ROLE)  # type: ignore[arg-type]
        assert copy == {
            "PK": f"NS#{OLD_NS}",
            "SK": f"ROLE#{ROLE}",
            "name": "Ontology Analyst",
            "description": "the template's",
            "isBuiltIn": True,
            "scope": "NAMESPACE",
            "cedarPolicy": POLICY,
        }
