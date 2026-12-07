# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The authorizer tells the reads that return sampled column values whether the caller's grant restricts its data.

A scan samples the values of categorical columns; they ride on schema reads (a
table's ``distinctValues``, the ontology's Turtle, a property's value literals).
``viewSource`` / ``viewOntology`` are rights to see names. A grant's
``columnDenylist`` says which columns' data the caller may not see and its
``tableAllowlist`` which tables' data it may, whatever its role, and restrictions
accumulate over the grants of a namespace. So the handlers behind these reads
leave sampled values out unless ``columnRestricted`` is ``"false"``.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_authorization.schema_visibility import COLUMN_RESTRICTED, column_restricted
from coa_common.auth import TokenType, TokenValidationResult

from .test_authorizer_handler import _H, _NS, _archived_event

pytestmark = pytest.mark.unit

OTHER_NS = "22222222-2222-2222-2222-222222222222"
TABLE = "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}"
SAMPLED_VALUE_READS = [
    TABLE,
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download",
    "/namespaces/{namespaceId}/proposals/{proposalId}",
    "/namespaces/{namespaceId}/graph/datatype-property",
]


@pytest.fixture()
def deployed(monkeypatch):
    """The tables a deployed authorizer is configured with."""
    monkeypatch.setenv("JWKS_ISSUER", "https://login.corp.example")
    monkeypatch.setenv("JWKS_URI", "https://login.corp.example/.well-known/jwks.json")
    monkeypatch.setenv("CLIENT_ID", "my-client")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("RESOURCE_ROLE_MAPPINGS_TABLE_NAME", "coa-resource-role-mappings")
    monkeypatch.setenv("ROLES_TABLE_NAME", "coa-roles")
    monkeypatch.setenv("CACHE_INVALIDATION_TABLE_NAME", "coa-cache-invalidation")
    monkeypatch.setenv("NAMESPACES_TABLE_NAME", "coa-namespaces")


@pytest.fixture()
def caller() -> TokenValidationResult:
    return TokenValidationResult(
        principal_id="reader@example.com",
        sub="user-123",
        email="reader@example.com",
        groups=["Analysts"],
        token_type=TokenType.JWT,
        claims={"sub": "user-123", "email": "reader@example.com"},
    )


@pytest.fixture(autouse=True)
def _clean_caches():
    import coa_control_plane.authorization.handler as h

    h._roles_cache.clear()
    h._column_restricted_cache.clear()
    yield
    h._roles_cache.clear()
    h._column_restricted_cache.clear()


def _grant(role: str, namespace: str, **overrides) -> dict:
    return {"role": role, "resourceId": namespace, **overrides}


def _ask(
    resource: str,
    user_grants: list[dict],
    group_grants: list[dict],
    caller,
    *,
    method: str = "GET",
    subject_grants: list[dict] | None = None,
):
    """The real handler and the real role resolution over stand-in grant items; Cedar says yes.

    ``user_grants`` are stored under the caller's e-mail, ``subject_grants`` under the token's ``sub``.
    """
    from coa_control_plane.authorization.handler import handler

    by_key = {
        f"User::{caller.principal_id}": user_grants,
        f"User::{caller.sub}": subject_grants or [],
        **{f"Group::{group}": group_grants for group in caller.groups},
    }
    dao = MagicMock()
    dao.query_all.side_effect = lambda params: by_key.get(params.expression_values[":pk"], [])
    event = _archived_event(method, resource, {"namespaceId": _NS, "sourceId": "s", "tableId": "t"})
    with (
        patch(f"{_H}._check_cache_version"),
        patch(f"{_H}._evaluate_cedar", return_value=True),
        patch(f"{_H}._load_role_policies", return_value=""),
        patch(f"{_H}.DynamoDBDAO", return_value=dao),
        patch(f"{_H}._get_token_authorizer") as token,
    ):
        token.return_value.validate.return_value = caller
        result = handler(event, None)
    assert result["policyDocument"]["Statement"][0]["Effect"] == "Allow"
    return result["context"]


@pytest.mark.usefixtures("deployed")
class TestTheFlag:
    @pytest.mark.parametrize("resource", SAMPLED_VALUE_READS)
    def test_a_grant_with_a_denylist_on_the_namespace_restricts(self, resource, caller):
        grants = [_grant("data-analyst", _NS, columnDenylist={"customers": ["ssn"]})]

        assert _ask(resource, grants, [], caller)[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize("resource", SAMPLED_VALUE_READS)
    def test_grants_without_a_restriction_do_not(self, resource, caller):
        grants = [_grant("data-steward", _NS), _grant("data-analyst", _NS, allowedMetrics=["revenue"])]

        assert _ask(resource, grants, [], caller)[COLUMN_RESTRICTED] == "false"

    @pytest.mark.parametrize("resource", SAMPLED_VALUE_READS)
    def test_a_grant_with_a_table_list_on_the_namespace_restricts(self, resource, caller):
        """The sampled values of a table the list does not name are that table's data."""
        grants = [_grant("data-steward", _NS), _grant("data-analyst", _NS, tableAllowlist=["orders"])]

        assert _ask(resource, grants, [], caller)[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize("allowlist", [[], "orders", {"orders"}, ("orders",), {"orders": True}, 0, ""], ids=repr)
    def test_a_table_list_restricts_whatever_it_holds(self, allowlist, caller):
        """An empty list lists no table; one that cannot be read is still a declared list."""
        grants = [_grant("data-analyst", _NS, tableAllowlist=allowlist)]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "true"

    def test_a_table_list_of_a_group_restricts_beside_an_unrestricted_grant_of_the_user(self, caller):
        """As the serve runtime merges them: a grant that declares no list does not lift another's."""
        user = [_grant("namespace-owner", _NS)]
        group = [_grant("data-analyst", _NS, tableAllowlist=["orders"])]

        assert _ask(TABLE, user, group, caller)[COLUMN_RESTRICTED] == "true"

    def test_a_table_list_on_another_namespace_does_not_restrict_this_one(self, caller):
        grants = [_grant("data-steward", _NS), _grant("data-analyst", OTHER_NS, tableAllowlist=["orders"])]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "false"

    def test_one_restricted_grant_is_enough_whatever_else_the_caller_holds(self, caller):
        """Deny wins, as the serve runtime merges the grants: a role beside it does not lift it."""
        user = [_grant("namespace-owner", _NS), {"role": "platform-admin", "resourceId": "GLOBAL"}]
        group = [_grant("data-analyst", _NS, columnDenylist={"customers": ["ssn"]})]

        assert _ask(TABLE, user, group, caller)[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize(
        "restriction", [{"columnDenylist": {"customers": ["ssn"]}}, {"tableAllowlist": ["orders"]}], ids=str
    )
    def test_a_restriction_stored_under_the_subject_restricts(self, restriction, caller):
        """A grant may be stored under the token's ``sub``; the serve runtime reads it there and restricts.
        The role beside it comes from a group, so the request is allowed either way."""
        group = [_grant("data-steward", _NS)]
        under_the_subject = [_grant("data-analyst", _NS, **restriction)]

        context = _ask(TABLE, [], group, caller, subject_grants=under_the_subject)

        assert context[COLUMN_RESTRICTED] == "true"

    def test_a_grant_stored_under_the_subject_still_gives_no_role(self, caller):
        """Only its restrictions are read: which roles the authorizer resolves is unchanged."""
        from coa_control_plane.authorization import handler as h

        _ask(TABLE, [], [_grant("data-steward", _NS)], caller, subject_grants=[_grant("namespace-owner", _NS)])

        (_, global_roles, resource_roles) = next(iter(h._roles_cache.values()))
        assert global_roles == [] and resource_roles == [{"role": "data-steward", "resourceUID": _NS}]

    def test_a_restriction_on_another_namespace_does_not_restrict_this_one(self, caller):
        grants = [_grant("data-steward", _NS), _grant("data-analyst", OTHER_NS, columnDenylist={"t": ["c"]})]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "false"

    def test_a_denylist_without_an_entry_does_not_restrict(self, caller):
        grants = [_grant("data-analyst", _NS, columnDenylist={})]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "false"

    @pytest.mark.parametrize("columns", [[], (), set()], ids=repr)
    def test_an_entry_that_denies_no_column_restricts(self, columns, caller):
        """An entry for a view, written so that its holder may read the view. The serve runtime keeps the
        entry and holds the caller to registered relations: the same grant is a restriction here."""
        grants = [_grant("data-analyst", _NS, columnDenylist={"customers_v": columns})]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize("denylist", ["customers.ssn", ["ssn"], {"customers": "ssn"}, {"customers": 7}])
    def test_a_denylist_that_cannot_be_read_restricts(self, denylist, caller):
        grants = [_grant("data-analyst", _NS, columnDenylist=denylist)]

        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "true"

    def test_the_cached_roles_carry_it(self, caller):
        grants = [_grant("data-analyst", _NS, columnDenylist={"customers": ["ssn"]})]
        assert _ask(TABLE, grants, [], caller)[COLUMN_RESTRICTED] == "true"

        # Second request: the grant items are not read again (the stand-in has none left to give).
        assert _ask(TABLE, [], [], caller)[COLUMN_RESTRICTED] == "true"

    def test_roles_that_were_not_resolved_from_the_grant_items_withhold(self, caller):
        """Whatever fills the role cache without the grant items says nothing about restrictions."""
        from coa_control_plane.authorization.handler import handler

        event = _archived_event("GET", TABLE, {"namespaceId": _NS})
        with (
            patch(f"{_H}._check_cache_version"),
            patch(f"{_H}._evaluate_cedar", return_value=True),
            patch(f"{_H}._load_role_policies", return_value=""),
            patch(f"{_H}._resolve_roles", return_value=([], [{"role": "data-steward", "resourceUID": _NS}])),
            patch(f"{_H}.DynamoDBDAO"),
            patch(f"{_H}._get_token_authorizer") as token,
        ):
            token.return_value.validate.return_value = caller
            context = handler(event, None)["context"]

        assert context[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize(
        ("method", "resource"),
        [
            ("GET", "/namespaces/{namespaceId}"),
            ("GET", "/namespaces/{namespaceId}/grants"),
            ("POST", "/namespaces/{namespaceId}/metrics"),
            ("PUT", "/namespaces/{namespaceId}/metrics/{name}"),
            ("PUT", "/namespaces/{namespaceId}/sources/{sourceId}/metadata"),
        ],
    )
    def test_it_is_said_on_the_reads_of_sources_ontologies_and_metrics_only(self, method, resource, caller):
        grants = [_grant("namespace-owner", _NS, columnDenylist={"customers": ["ssn"]})]
        with (
            patch(f"{_H}._get_namespace_status", return_value="ACTIVE"),
            patch(f"{_H}.evaluate_batch", return_value=[]),
        ):
            context = _ask(resource, grants, [], caller, method=method)

        assert COLUMN_RESTRICTED not in context


METRIC_READS = [
    "/namespaces/{namespaceId}/metrics",
    "/namespaces/{namespaceId}/metrics/{name}",
    "/namespaces/{namespaceId}/export-osi",
    "/namespaces/{namespaceId}/import-jobs/{jobId}",
]


@pytest.mark.usefixtures("deployed")
class TestTheMetricReads:
    """A metric's expression is text a person wrote: it can hold a value of a denied column or an unlisted table.

    The metric service leaves the expression out unless the flag is ``"false"``.
    """

    @pytest.mark.parametrize("resource", METRIC_READS)
    @pytest.mark.parametrize(
        "restriction", [{"columnDenylist": {"customers": ["ssn"]}}, {"tableAllowlist": ["orders"]}], ids=str
    )
    def test_a_restricted_grant_is_said_on_every_read_of_a_metric(self, resource, restriction, caller):
        grants = [_grant("namespace-owner", _NS), _grant("data-analyst", _NS, **restriction)]

        assert self._ask(resource, grants, caller)[COLUMN_RESTRICTED] == "true"

    @pytest.mark.parametrize("resource", METRIC_READS)
    def test_grants_without_a_restriction_are_said_so(self, resource, caller):
        grants = [_grant("namespace-owner", _NS), _grant("data-analyst", _NS, allowedMetrics=["revenue"])]

        assert self._ask(resource, grants, caller)[COLUMN_RESTRICTED] == "false"

    @pytest.mark.parametrize("resource", METRIC_READS)
    def test_a_grant_whose_only_entry_opens_a_view_is_a_restricted_one(self, resource, caller):
        """One reading of "restricted" everywhere: the serve runtime holds this caller to registered relations."""
        grants = [_grant("data-analyst", _NS, columnDenylist={"customers_v": []})]

        assert self._ask(resource, grants, caller)[COLUMN_RESTRICTED] == "true"

    def test_it_rides_beside_the_schema_flags_of_a_metric_read(self, caller):
        grants = [_grant("data-analyst", _NS, columnDenylist={"customers": ["ssn"]})]

        context = self._ask("/namespaces/{namespaceId}/metrics", grants, caller)

        assert {"canViewSource", "canViewOntology", COLUMN_RESTRICTED} <= set(context)

    @staticmethod
    def _ask(resource: str, grants: list[dict], caller) -> dict:
        with (
            patch(f"{_H}._get_namespace_status", return_value="ACTIVE"),
            patch(f"{_H}.evaluate_batch", return_value=[]),
        ):
            return _ask(resource, grants, [], caller)


class TestReadingTheFlag:
    @pytest.mark.parametrize("ctx", [{"columnRestricted": "false"}, {"columnRestricted": "FALSE"}])
    def test_only_an_explicit_false_shows_sampled_values(self, ctx):
        assert column_restricted(ctx) is False

    @pytest.mark.parametrize(
        "ctx", [None, {}, {"columnRestricted": "true"}, {"columnRestricted": ""}, {"other": "false"}]
    )
    def test_anything_else_withholds(self, ctx):
        assert column_restricted(ctx) is True
