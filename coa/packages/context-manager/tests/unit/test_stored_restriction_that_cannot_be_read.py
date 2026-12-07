# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A restriction stored on a grant in a shape the resolver does not expect still restricts.

The grant API writes ``tableAllowlist`` and ``allowedMetrics`` as lists and
``columnDenylist`` as a mapping of lists. An item written another way (by hand,
by a script: a DynamoDB string set arrives as a Python ``set``) must not be
skipped by the merge: the profile handed to the firewall would carry no
restriction at all and every statement of that caller would be let through. The
authorizer reads such an item as restricting too.

Here the real resolver reads stand-in grant items, and the real firewall and the
sampled-value filter are asked with the profile it resolved.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_serve import role_resolver
from coa_serve.role_resolver import resolve_profile
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.sampled_values import SampledValues
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_not_a_data_query import NS
from .test_role_resolver import _mock_dao

pytestmark = pytest.mark.unit

READS_SSN = "SELECT ssn FROM customers"
READS_CUSTOMERS = "SELECT id FROM customers"
READS_ORDERS = "SELECT id FROM orders"


def _profile(*grants: dict) -> dict:
    """The profile the query path is given for a caller holding ``grants`` on the namespace."""
    items = [{"role": "namespace-owner", "resourceId": NS, **grant} for grant in grants]
    with (
        patch.object(role_resolver, "_RRM_TABLE", "rrm"),
        patch.object(role_resolver, "DynamoDBDAO", return_value=_mock_dao({"User::u": items})),
    ):
        resolved = resolve_profile("u", [], namespace=NS)
    profile: dict = {}
    resolved.inject_into(profile)
    return profile


def _denied(sql: str, profile: dict) -> bool:
    firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
    return firewall.evaluate(sql, profile, namespace=NS, identifier_comparison=IdentifierComparison.BY_CASE).denied


class TestTheColumnDenylist:
    def test_the_contrast_a_list_as_the_api_writes_it(self):
        profile = _profile({"columnDenylist": {"customers": ["ssn"]}})

        assert _denied(READS_SSN, profile)
        assert not _denied(READS_CUSTOMERS, profile)

    @pytest.mark.parametrize("columns", [{"ssn"}, ("ssn",), frozenset({"ssn"})], ids=["set", "tuple", "frozenset"])
    def test_columns_stored_as_another_collection_are_denied(self, columns):
        profile = _profile({"columnDenylist": {"customers": columns}})

        assert _denied(READS_SSN, profile)
        assert not _denied(READS_CUSTOMERS, profile)
        assert not SampledValues.for_grant(profile).unrestricted

    @pytest.mark.parametrize("columns", ["ssn", 7, {"ssn": True}, True], ids=repr)
    def test_columns_that_cannot_be_read_deny_every_statement(self, columns):
        """Which columns of the table are denied is not known: nothing of the data domain is given."""
        profile = _profile({"columnDenylist": {"customers": columns}})

        assert _denied(READS_SSN, profile)
        assert _denied(READS_CUSTOMERS, profile)
        assert _denied(READS_ORDERS, profile)
        assert not SampledValues.for_grant(profile).unrestricted

    @pytest.mark.parametrize("denylist", ["customers.ssn", ["ssn"], {"ssn"}, 7, True, 0, ""], ids=repr)
    def test_a_denylist_that_is_not_a_mapping_denies_every_statement(self, denylist):
        profile = _profile({"columnDenylist": denylist})

        assert _denied(READS_SSN, profile)
        assert _denied(READS_ORDERS, profile)
        assert not SampledValues.for_grant(profile).unrestricted

    def test_one_unreadable_grant_is_enough_beside_readable_ones(self):
        profile = _profile({"columnDenylist": {"orders": ["note"]}}, {"columnDenylist": "customers.ssn"}, {})

        assert _denied(READS_SSN, profile)
        assert _denied(READS_ORDERS, profile)


class TestTheTableAllowlist:
    def test_the_contrast_a_list_as_the_api_writes_it(self):
        profile = _profile({"tableAllowlist": ["orders"]})

        assert _denied(READS_CUSTOMERS, profile)
        assert not _denied(READS_ORDERS, profile)

    @pytest.mark.parametrize("tables", [{"orders"}, ("orders",), frozenset({"orders"})], ids=["set", "tuple", "frozen"])
    def test_a_list_stored_as_another_collection_holds(self, tables):
        profile = _profile({"tableAllowlist": tables})

        assert _denied(READS_CUSTOMERS, profile)
        assert not _denied(READS_ORDERS, profile)
        assert not SampledValues.for_grant(profile).unrestricted

    @pytest.mark.parametrize("tables", ["orders", 7, {"orders": True}, True, 0, ""], ids=repr)
    def test_a_list_that_cannot_be_read_lists_no_table(self, tables):
        """It is a declared list (the caller is restricted) whose members are not known."""
        profile = _profile({"tableAllowlist": tables})

        assert _denied(READS_CUSTOMERS, profile)
        assert _denied(READS_ORDERS, profile)
        assert not SampledValues.for_grant(profile).unrestricted

    def test_an_unreadable_list_adds_nothing_to_a_readable_one(self):
        profile = _profile({"tableAllowlist": ["orders"]}, {"tableAllowlist": "customers"})

        assert _denied(READS_CUSTOMERS, profile)
        assert not _denied(READS_ORDERS, profile)


class TestTheAllowedMetrics:
    def test_metrics_stored_as_a_set_hold(self):
        assert _profile({"allowedMetrics": {"revenue"}})["allowedMetrics"] == ["revenue"]

    @pytest.mark.parametrize("metrics", ["revenue", 7, {"revenue": True}, True, 0, ""], ids=repr)
    def test_a_list_that_cannot_be_read_allows_no_metric(self, metrics):
        """Not the stored text itself: ``"rev" in "revenue"`` is true of a string."""
        assert _profile({"allowedMetrics": metrics})["allowedMetrics"] == []

    def test_absent_is_still_no_restriction(self):
        profile = _profile({})

        assert "allowedMetrics" not in profile and "tableAllowlist" not in profile and "columnDenylist" not in profile
        assert SampledValues.for_grant(profile).unrestricted
