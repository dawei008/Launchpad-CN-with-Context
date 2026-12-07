# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Signing in is not an authorization: what a principal without any grant reaches.

With one identity provider for the whole console, every console user is an
authenticated principal of this API. These tests drive the authorizer handler
end to end (role resolution from the grants table, the seed policies, Cedar)
for three kinds of principal: one without any grant, ones with a grant (direct,
through a group, on one namespace, platform-wide), and the platform
administrator. Only the token check and DynamoDB are replaced.

The expectations are written out, not derived from the handler's own tables.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_authorization.policy_evaluator import load_seed_policy
from coa_common import sanitize_principal_key
from coa_common.auth import TokenType, TokenValidationResult

pytestmark = pytest.mark.unit

NS = "11111111-1111-1111-1111-111111111111"
OTHER_NS = "22222222-2222-2222-2222-222222222222"

GRANTS_TABLE = "test-resource-role-mappings"
ROLES_TABLE = "test-roles"
NAMESPACES_TABLE = "test-namespaces"
CACHE_TABLE = "test-cache-invalidation"

_SEED_OF_ROLE = {
    "default": "default",
    "platform-admin": "global_admin",
    "platform-viewer": "global_viewer",
    "namespace-owner": "namespace_owner",
    "namespace-maintainer": "namespace_maintainer",
    "data-steward": "namespace_data_steward",
    "data-analyst": "namespace_data_analyst",
    "mcp-service-reader": "namespace_mcp_service_reader",
}

# principal -> (groups in the token, grants held directly)
PRINCIPALS: dict[str, tuple[list[str], list[tuple[str, str]]]] = {
    # signed in, known to the identity provider, no grant of any kind
    "nobody@example.com": ([], []),
    # in a group, but the group holds no grant either
    "bystander@example.com": (["everyone"], []),
    "analyst@example.com": ([], [("data-analyst", NS)]),
    "steward@example.com": ([], [("data-steward", NS)]),
    "owner@example.com": ([], [("namespace-owner", NS)]),
    "service@example.com": ([], [("mcp-service-reader", NS)]),
    # no direct grant: the role comes from the group
    "member@example.com": (["data-team"], []),
    "viewer@example.com": ([], [("platform-viewer", "GLOBAL")]),
    "admin@example.com": ([], [("platform-admin", "GLOBAL")]),
}
GROUP_GRANTS: dict[str, list[tuple[str, str]]] = {"data-team": [("data-analyst", NS)]}

WITHOUT_ANY_GRANT = ["nobody@example.com", "bystander@example.com"]
WITH_A_GRANT = [
    "analyst@example.com",
    "steward@example.com",
    "owner@example.com",
    "service@example.com",
    "member@example.com",
    "viewer@example.com",
]
ADMIN = "admin@example.com"

# A principal's own grants are open to everyone signed in; the three platform-scope listings ask for a role.
OWN_GRANTS = ("GET", "/principals/{principalId}/grants")
PLATFORM_LISTINGS = [("GET", "/namespaces"), ("GET", "/roles"), ("GET", "/system-health")]


class _FakeTables:
    """The four tables the authorizer reads, by name. ``grants`` can be changed mid-test."""

    def __init__(self) -> None:
        self.grants: dict[str, list[tuple[str, str]]] = {}
        for principal, (_groups, held) in PRINCIPALS.items():
            self.grants[f"User::{sanitize_principal_key(principal)}"] = list(held)
        for group, held in GROUP_GRANTS.items():
            self.grants[f"Group::{sanitize_principal_key(group)}"] = list(held)
        self.cache_version = 0

    def dao(self, table: str, **_kwargs: Any) -> MagicMock:
        dao = MagicMock(name=table)
        if table == GRANTS_TABLE:
            dao.query_all.side_effect = self._grants
        elif table == ROLES_TABLE:
            dao.get.side_effect = self._role
        elif table == NAMESPACES_TABLE:
            dao.get.side_effect = lambda _key: {"status": "ACTIVE"}
        elif table == CACHE_TABLE:
            dao.get.side_effect = lambda _key, **_how: {"version": self.cache_version}
        else:  # pragma: no cover - a table the handler was not expected to open
            raise AssertionError(f"unexpected table {table}")
        return dao

    def _grants(self, params: Any) -> list[dict[str, str]]:
        """A principal's grants by the index, or one partition of the table (``<type>::<id>#<principal>``)."""
        wanted = params.expression_values[":pk"]
        partition = None if params.index_name else wanted
        principal = wanted if params.index_name else wanted.split("#", 1)[1]
        items = [
            {
                "PK": f"{'Platform' if resource_id == 'GLOBAL' else 'Namespace'}::{resource_id}#{principal}",
                "role": role,
                "resourceId": resource_id,
            }
            for role, resource_id in self.grants.get(principal, [])
        ]
        return [item for item in items if partition in (None, item["PK"])]

    @staticmethod
    def _role(key: dict[str, str]) -> dict[str, str] | None:
        seed = _SEED_OF_ROLE.get(key["SK"].removeprefix("ROLE#"))
        # Global roles live under GLOBAL, namespace roles under NAMESPACE_TEMPLATE; the
        # handler tries both, so answering either is enough.
        return {"cedarPolicy": load_seed_policy(seed)} if seed else None


@pytest.fixture()
def tables(monkeypatch: pytest.MonkeyPatch):
    """The real handler over fake tables: real role resolution, policy loading and Cedar."""
    import coa_control_plane.authorization.handler as h

    monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
    monkeypatch.setenv("RESOURCE_ROLE_MAPPINGS_TABLE_NAME", GRANTS_TABLE)
    monkeypatch.setenv("ROLES_TABLE_NAME", ROLES_TABLE)
    monkeypatch.setenv("NAMESPACES_TABLE_NAME", NAMESPACES_TABLE)
    monkeypatch.setenv("CACHE_INVALIDATION_TABLE_NAME", CACHE_TABLE)
    monkeypatch.delenv("ALLOW_WITHOUT_ROLES", raising=False)
    h._token_authorizer = None
    h._cache_invalidation_dao = None
    h._namespaces_dao = None
    h._roles_cache.clear()
    h._local_cache_version = 0
    fake = _FakeTables()
    with patch.object(h, "DynamoDBDAO", side_effect=fake.dao):
        yield fake
    h._roles_cache.clear()
    h._cache_invalidation_dao = None
    h._namespaces_dao = None
    h._local_cache_version = 0


def _decide(principal: str, method: str, resource: str, namespace: str = NS) -> str:
    """The authorizer's effect (``Allow`` / ``Deny``) for one request of ``principal``."""
    import coa_control_plane.authorization.handler as h

    groups, _held = PRINCIPALS[principal]
    token = TokenValidationResult(
        principal_id=principal,
        sub=f"sub-of-{principal}",
        email=principal,
        groups=groups,
        token_type=TokenType.JWT,
        claims={"email": principal},
    )
    params = {name: "x" for name in re.findall(r"{(\w+)}", resource)}
    if "namespaceId" in params:
        params["namespaceId"] = namespace
    if "principalId" in params:
        params["principalId"] = "me"
    event = {
        "type": "REQUEST",
        "methodArn": f"arn:aws-cn:execute-api:cn-northwest-1:123456789:api/stage/{method}{resource}",
        "headers": {"Authorization": "Bearer a-valid-token"},
        "httpMethod": method,
        "resource": resource,
        "pathParameters": params,
    }
    validator = MagicMock()
    validator.validate.return_value = token
    with patch.object(h, "_get_token_authorizer", return_value=validator):
        result = h.handler(event, None)
    assert result["principalId"] == principal
    (statement,) = result["policyDocument"]["Statement"]
    return statement["Effect"]


def _all_routes() -> list[tuple[str, str]]:
    from coa_control_plane.authorization.handler import _PATH_MAPPING

    return sorted((method, resource) for resource, methods in _PATH_MAPPING.items() for method in methods)


class TestTheFourRoutesThatAskedOnlyForAToken:
    """Each route, for each of the three kinds of principal. Written out in full."""

    @pytest.mark.parametrize("principal", WITHOUT_ANY_GRANT)
    @pytest.mark.parametrize(("method", "resource"), PLATFORM_LISTINGS)
    def test_a_principal_without_any_grant_is_refused(self, tables, principal, method, resource):
        assert _decide(principal, method, resource) == "Deny"

    @pytest.mark.parametrize("principal", WITH_A_GRANT)
    @pytest.mark.parametrize(("method", "resource"), PLATFORM_LISTINGS)
    def test_a_principal_with_a_grant_is_allowed(self, tables, principal, method, resource):
        assert _decide(principal, method, resource) == "Allow"

    @pytest.mark.parametrize(("method", "resource"), PLATFORM_LISTINGS)
    def test_the_platform_administrator_is_allowed(self, tables, method, resource):
        assert _decide(ADMIN, method, resource) == "Allow"

    @pytest.mark.parametrize("principal", sorted(PRINCIPALS))
    def test_everyone_signed_in_reads_their_own_grants(self, tables, principal):
        """The one exception: without it a principal could not be told that it has no grant."""
        assert _decide(principal, *OWN_GRANTS) == "Allow"


class TestEveryRoute:
    def test_the_route_table_is_the_whole_api(self):
        """Guards the sweeps below: they are only worth something over all routes."""
        routes = _all_routes()
        assert len(routes) >= 83
        assert OWN_GRANTS in routes
        assert all(route in routes for route in PLATFORM_LISTINGS)

    @pytest.mark.parametrize("principal", WITHOUT_ANY_GRANT)
    def test_a_principal_without_any_grant_reaches_its_own_grants_and_nothing_else(self, tables, principal):
        allowed = {route for route in _all_routes() if _decide(principal, *route) == "Allow"}
        assert allowed == {OWN_GRANTS}

    def test_the_platform_administrator_reaches_every_route(self, tables):
        refused = [route for route in _all_routes() if _decide(ADMIN, *route) != "Allow"]
        assert refused == []

    def test_a_grant_on_one_namespace_opens_nothing_in_another(self, tables):
        """What "holds a role" buys at platform scope stops there: the listings, not other namespaces."""
        elsewhere = {
            route
            for route in _all_routes()
            if "{namespaceId}" in route[1] and _decide("analyst@example.com", *route, namespace=OTHER_NS) == "Allow"
        }
        assert elsewhere == set()
        assert _decide("analyst@example.com", "GET", "/namespaces/{namespaceId}", namespace=NS) == "Allow"

    def test_an_analyst_still_reaches_no_platform_write_and_no_platform_grant_list(self, tables):
        platform = [route for route in _all_routes() if "{namespaceId}" not in route[1]]
        allowed = {route for route in platform if _decide("analyst@example.com", *route) == "Allow"}
        assert allowed == {OWN_GRANTS, *PLATFORM_LISTINGS}


class TestGrantAndRevoke:
    """The refusal follows the grants table, within the role cache's bounds."""

    def test_a_first_grant_opens_the_listings_once_the_cache_version_moves(self, tables):
        key = f"User::{sanitize_principal_key('nobody@example.com')}"
        assert _decide("nobody@example.com", "GET", "/system-health") == "Deny"

        tables.grants[key] = [("data-analyst", NS)]
        # still the cached "no roles" answer: the stream handler has not bumped the version yet
        assert _decide("nobody@example.com", "GET", "/system-health") == "Deny"

        tables.cache_version += 1
        assert _decide("nobody@example.com", "GET", "/system-health") == "Allow"
        assert _decide("nobody@example.com", "GET", "/namespaces") == "Allow"

    def test_revoking_the_last_grant_closes_them_again(self, tables):
        key = f"User::{sanitize_principal_key('analyst@example.com')}"
        assert _decide("analyst@example.com", "GET", "/roles") == "Allow"

        tables.grants[key] = []
        tables.cache_version += 1
        assert _decide("analyst@example.com", "GET", "/roles") == "Deny"
        assert _decide("analyst@example.com", "GET", "/namespaces") == "Deny"
        assert _decide("analyst@example.com", *OWN_GRANTS) == "Allow"

    def test_a_group_grant_counts_and_leaving_the_group_ends_it(self, tables):
        assert _decide("member@example.com", "GET", "/namespaces") == "Allow"
        with patch.dict(PRINCIPALS, {"member@example.com": ([], [])}):
            assert _decide("member@example.com", "GET", "/namespaces") == "Deny"


class TestTheRefusalIsReported:
    def test_a_refused_listing_is_counted_as_a_policy_deny(self, tables):
        with patch("coa_control_plane.authorization.handler.emit_authorization_deny") as emit:
            assert _decide("nobody@example.com", "GET", "/system-health") == "Deny"
        emit.assert_called_once_with(action="list", reason="cedar_deny")
