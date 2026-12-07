# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A stored grant's entry for a view opens the view to its holder, whatever the entry denies.

A caller with a ``columnDenylist`` reads a registered view only when the grant
has an entry that names the view as it is registered (``schema.view``); an entry
with no column is the grantor's statement that nothing is denied on it. The firewall is handed what the role resolver
merged from the stored grants, so the path that matters is: the grant item as
the API stores it, the real resolver, the real firewall. A resolver that drops
every entry that denies no column would keep such an entry from arriving, and the
view would stay closed.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_serve import role_resolver
from coa_serve.tier2.identifier_rules import restricts_data

from .test_not_a_data_query import NS, _profile
from .test_restricted_callers_read_registered_relations import (
    BY_CASE,
    _firewall,
    _registered,
    _relation,
)
from .test_role_resolver import _mock_dao

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

USER = "analyst@example.com"
CUSTOMERS = {"customers": ["ssn", "income"]}
# ``customers_v`` returns ``ssn`` as ``tax_code``; ``orders_v`` is a second registered view.
DOMAIN = _registered(
    _relation("ds-1", "sales", "customers"),
    _relation("ds-1", "sales", "orders"),
    _relation("ds-1", "sales", "customers_v", view=True),
    _relation("ds-1", "sales", "orders_v", view=True),
)
THROUGH_THE_VIEW = "SELECT tax_code FROM customers_v LIMIT 3"


def _stored(role: str = "data-analyst", **overrides) -> dict:
    return {"role": role, "resourceId": NS, **overrides}


def _merged(*grants: dict, group_grants: tuple[dict, ...] = ()) -> dict:
    """What the firewall is handed for a caller who holds ``grants`` (and ``group_grants`` through a group)."""
    stored = {f"User::{USER}": list(grants), "Group::analysts": list(group_grants)}
    with (
        patch.object(role_resolver, "_RRM_TABLE", "rrm"),
        patch.object(role_resolver, "DynamoDBDAO", return_value=_mock_dao(stored)),
    ):
        resolved = role_resolver.resolve_profile(USER, ["analysts"], namespace=NS)
    profile = _profile("namespace-owner")
    for key in ("tableAllowlist", "columnDenylist"):
        profile.pop(key, None)
    resolved.inject_into(profile)
    return profile


def _decide(sql: str, profile: dict):
    return _firewall().evaluate(sql, profile, NS, identifier_comparison=BY_CASE, registered_relations=DOMAIN)


class TestAnEntryThatDeniesNothing:
    def test_the_view_is_closed_without_an_entry(self):
        refused = _decide(THROUGH_THE_VIEW, _merged(_stored(columnDenylist=CUSTOMERS)))

        assert refused.denied
        assert "'sales.customers_v' is a view, and the column restriction has no entry for it" in refused.reason

    def test_it_opens_the_view(self):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.customers_v": []}))

        assert profile["columnDenylist"] == {"customers": ["income", "ssn"], "sales.customers_v": []}
        assert not _decide(THROUGH_THE_VIEW, profile).denied

    def test_the_table_beside_it_keeps_its_denied_columns(self):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.customers_v": []}))

        assert _decide("SELECT ssn FROM customers", profile).denied
        assert not _decide("SELECT name FROM customers", profile).denied

    def test_it_opens_that_view_and_no_other(self):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.customers_v": []}))

        assert _decide("SELECT total FROM orders_v", profile).denied

    @pytest.mark.parametrize("columns", [[], (), set(), frozenset()], ids=repr)
    def test_however_the_store_hands_back_an_empty_list(self, columns):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.customers_v": columns}))

        assert not _decide(THROUGH_THE_VIEW, profile).denied

    def test_an_entry_in_a_grant_of_a_group_counts(self):
        of_the_group = _stored("reviewer", columnDenylist={"sales.customers_v": []})
        profile = _merged(_stored(columnDenylist=CUSTOMERS), group_grants=(of_the_group,))

        assert not _decide(THROUGH_THE_VIEW, profile).denied


class TestDenyWinsOnTheView:
    def test_a_column_another_grant_denies_on_the_view_stays_denied(self):
        """One grant names the view and denies nothing, another denies the column: the union denies it."""
        profile = _merged(
            _stored(columnDenylist={**CUSTOMERS, "sales.customers_v": []}),
            _stored("reviewer", columnDenylist={"sales.customers_v": ["tax_code"]}),
        )

        assert profile["columnDenylist"]["sales.customers_v"] == ["tax_code"]
        assert _decide(THROUGH_THE_VIEW, profile).denied
        assert not _decide("SELECT id FROM customers_v", profile).denied

    def test_in_either_order(self):
        profile = _merged(
            _stored("reviewer", columnDenylist={"sales.customers_v": ["tax_code"]}),
            _stored(columnDenylist={**CUSTOMERS, "sales.customers_v": []}),
        )

        assert _decide(THROUGH_THE_VIEW, profile).denied

    def test_an_entry_does_not_lift_a_table_list(self):
        """A table list names what may be read at all; an entry of the column restriction adds nothing to it."""
        profile = _merged(
            _stored(tableAllowlist=["customers"]), _stored("reviewer", columnDenylist={"sales.customers_v": []})
        )

        assert _decide(THROUGH_THE_VIEW, profile).denied

    def test_an_entry_that_cannot_be_read_closes_everything(self):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.customers_v": "tax_code"}))

        assert _decide("SELECT name FROM customers", profile).denied
        assert _decide("SELECT id FROM customers_v", profile).denied


class TestAGrantWhoseOnlyEntryDeniesNothing:
    """Any entry makes its holder a restricted caller, as the firewall reads a grant handed to it."""

    def test_its_holder_is_restricted(self):
        profile = _merged(_stored(columnDenylist={"sales.customers_v": []}))

        assert profile["columnDenylist"] == {"sales.customers_v": []}
        assert restricts_data(profile)

    def test_and_reads_registered_relations_only(self):
        profile = _merged(_stored(columnDenylist={"sales.customers_v": []}))

        assert not _decide(THROUGH_THE_VIEW, profile).denied
        assert not _decide("SELECT ssn FROM customers", profile).denied
        assert _decide("SELECT x FROM never_scanned", profile).denied
        assert _decide("SELECT total FROM orders_v", profile).denied

    def test_a_denylist_without_an_entry_is_no_restriction(self):
        profile = _merged(_stored(columnDenylist={}))

        assert "columnDenylist" not in profile
        assert not restricts_data(profile)


class TestAnEntryOpensTheViewItNames:
    """Two schemas of one source hold a view of the same name; a name written without a schema may read either."""

    TWO_SCHEMAS = _registered(
        _relation("ds-pg", "sales", "customers_v", catalog="pg", view=True),
        _relation("ds-pg", "hr", "customers_v", catalog="pg", view=True),
        _relation("ds-pg", "sales", "customers", catalog="pg"),
    )

    def _decide(self, sql: str, denylist: dict):
        profile = _merged(_stored(columnDenylist={**CUSTOMERS, **denylist}))
        return _firewall().evaluate(
            sql, profile, NS, identifier_comparison=BY_CASE, registered_relations=self.TWO_SCHEMAS
        )

    def test_an_entry_for_one_schema_s_view_does_not_open_a_name_that_may_read_the_other(self):
        """``customers_v`` resolves in whichever schema the engine finds first: ``hr.customers_v`` has no entry."""
        refused = self._decide("SELECT id FROM customers_v", {"sales.customers_v": []})

        assert refused.denied
        assert "'hr.customers_v' is a view" in refused.reason

    def test_it_opens_the_view_written_with_its_schema(self):
        assert not self._decide("SELECT id FROM sales.customers_v", {"sales.customers_v": []}).denied
        assert self._decide("SELECT id FROM hr.customers_v", {"sales.customers_v": []}).denied

    def test_an_entry_for_each_opens_the_bare_name(self):
        both = {"sales.customers_v": [], "hr.customers_v": []}

        assert not self._decide("SELECT id FROM customers_v", both).denied

    def test_a_bare_entry_opens_no_view(self):
        """A bare name denies on every relation of that name, and names no view: it may be a table's entry."""
        refused = self._decide("SELECT id FROM sales.customers_v", {"customers_v": []})

        assert refused.denied
        assert "add an entry named 'sales.customers_v'" in refused.reason
        assert self._decide("SELECT id FROM customers_v", {"customers_v": []}).denied

    def test_what_one_entry_denies_is_denied_on_the_bare_name(self):
        both = {"sales.customers_v": ["tax_code"], "hr.customers_v": []}

        assert self._decide("SELECT tax_code FROM customers_v", both).denied
