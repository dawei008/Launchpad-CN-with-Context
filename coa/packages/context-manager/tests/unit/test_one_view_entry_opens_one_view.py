# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""One view entry opens the view it names, and no other.

Stored grant, real resolver, real firewall, a registry stand-in. Each test asserts
the safe outcome ("the other view stays closed"). Opening a view by any entry that
"covers" its name is the reading that is right for a denial (wide) and wrong for
an opening: a view is opened only by an entry that names it as it is registered
(``registered_relations.entry_names_view``).
"""

from __future__ import annotations

import pytest

from .test_not_a_data_query import NS
from .test_restricted_callers_read_registered_relations import BY_CASE, _firewall, _registered, _relation
from .test_view_entry_reaches_the_firewall import _merged, _stored

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

CUSTOMERS = {"customers": ["ssn"]}


def _decide(sql, profile, domain, rule=BY_CASE):
    return _firewall().evaluate(sql, profile, NS, identifier_comparison=rule, registered_relations=domain)


def test_a_bare_entry_opens_the_view_of_that_name_in_another_schema():
    """An administrator means ``sales.orders_v`` and writes the bare name; ``hr.orders_v`` is another view."""
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "orders_v", view=True),
        _relation("ds-1", "hr", "orders_v", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, "orders_v": []}))
    assert _decide("SELECT a FROM hr.orders_v", profile, domain).denied, "bare entry opened hr.orders_v too"
    # A bare entry opens neither: the view has to be named with its schema.
    assert _decide("SELECT a FROM sales.orders_v", profile, domain).denied
    named = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.orders_v": []}))
    assert not _decide("SELECT a FROM sales.orders_v", named, domain).denied
    assert _decide("SELECT a FROM hr.orders_v", named, domain).denied


def test_a_table_entry_that_denies_columns_opens_a_view_of_the_same_name_elsewhere():
    """{"customers": ["ssn"]} is written for the table sales.customers; reporting.customers is a registered VIEW."""
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "reporting", "customers", view=True),
    )
    profile = _merged(_stored(columnDenylist=CUSTOMERS))
    decision = _decide("SELECT tax_code FROM reporting.customers", profile, domain)
    assert decision.denied, "the table's denial entry opened the view reporting.customers (ssn as tax_code)"


def test_a_qualified_entry_opens_the_same_schema_and_view_of_another_source():
    """Console writes `database.view`; two sources each hold sales.orders_v. The entry cannot name one of them."""
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "orders_v", view=True),
        _relation("ds-2", "sales", "orders_v", catalog="pgcat", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, "awsdatacatalog.sales.orders_v": []}))
    assert not _decide("SELECT a FROM awsdatacatalog.sales.orders_v", profile, domain).denied  # intended
    other = _decide("SELECT a FROM pgcat.sales.orders_v", profile, domain)
    assert other.denied, "entry naming awsdatacatalog.sales.orders_v opened pgcat.sales.orders_v"


def test_a_qualified_entry_opens_the_view_in_a_schema_named_schema__suffix():
    """`sales.orders_v` also covers a registered schema whose real name is `sales__eu` (logical-token rule)."""
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "orders_v", view=True),
        _relation("ds-1", "sales__eu", "orders_v", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.orders_v": []}))
    other = _decide("SELECT a FROM sales__eu.orders_v", profile, domain)
    assert other.denied, "entry sales.orders_v opened sales__eu.orders_v"


def test_an_entry_opens_the_case_twin_view_on_a_direct_database():
    """PostgreSQL: "Sales"."Orders_V" and sales.orders_v are two views; the entry is read without case."""
    domain = _registered(
        _relation("pg", "sales", "customers", catalog="pgcat"),
        _relation("pg", "sales", "orders_v", catalog="pgcat", view=True),
        _relation("pg", "Sales", "Orders_V", catalog="pgcat", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.orders_v": []}))
    twin = _decide('SELECT a FROM "Sales"."Orders_V"', profile, domain)
    assert twin.denied, 'entry sales.orders_v opened the twin "Sales"."Orders_V"'


def test_an_entry_opens_a_view_whose_name_only_folds_to_it():
    """BY_CASE engines hold `resumes_v` and `résumés_v` as two relations; the entry is also compared folded."""
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "resumes_v", view=True),
        _relation("ds-1", "sales", "résumés_v", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, "sales.résumés_v": []}))
    other = _decide("SELECT a FROM sales.resumes_v", profile, domain)
    assert other.denied, "entry sales.résumés_v opened sales.resumes_v"


@pytest.mark.parametrize(
    "key",
    [
        '"sales"."orders_v"',
        " sales . orders_v ",
        "[orders_v]",
        ".orders_v",
        "ＳＡＬＥＳ.ＯＲＤＥＲＳ_Ｖ",
        "x.sales.orders_v",
    ],
)
def test_key_spellings_the_console_shows_as_closed(key):
    """Console `deniedOnView` compares lower-cased text only: for these keys it says "Closed to this principal".

    (x.sales.orders_v is the one spelling of this list the console shows as open; kept as a control.)
    """
    domain = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "orders_v", view=True),
    )
    profile = _merged(_stored(columnDenylist={**CUSTOMERS, key: []}))
    assert _decide("SELECT a FROM sales.orders_v", profile, domain).denied, f"{key!r} opens sales.orders_v"
