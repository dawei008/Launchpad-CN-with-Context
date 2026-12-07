# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Sampled values of a registered view the column restriction has no entry for.

The firewall closes a registered view to a caller with a ``columnDenylist`` until
the grant names the view ("which columns of other tables a view returns is not
known"). The scan samples the categorical columns of a view like those of a table
(``JdbcConnector._safe_distinct_values`` runs for every kept relation), and the
class text of the view in the ontology index carries them. Cutting values by the
grant's entries alone would leave the view's ``grade`` (the denied
``customers.risk_grade`` under another name) with its values in the writer's and
the SQL agent's prompt, so ``SampledValues`` holds back the values of such a view.

Checked at the level the existing sampled-values tests use (``SampledValues.scope``
+ ``class_text``), with a class text shaped as the ingest writes it.
"""

from __future__ import annotations

import json

import pytest
from coa_common.constants import SAMPLED_VALUES_MARKER
from coa_serve.clients.base import VectorHit
from coa_serve.tier2.sampled_values import SampledValues, class_text

from .test_restricted_callers_read_registered_relations import BY_CASE, _decide, _registered, _relation

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANT = {"columnDenylist": {"customers": ["ssn", "income", "risk_grade"]}}
VIEW_TEXT = (
    "Table: customers_v | Columns: id:integer, grade:string allowed values: [VAL-7Q2-DENIED, silver], name:string"
)
LEAN = "Table: customers_v | Columns: id, grade, name"


def _view_hit() -> VectorHit:
    start = VIEW_TEXT.index(SAMPLED_VALUES_MARKER)
    end = VIEW_TEXT.index("]", start) + 1
    return VectorHit(
        id="customers_v",
        text=LEAN,
        score=0.9,
        metadata={
            "context_text": VIEW_TEXT,
            "context_value_spans": json.dumps([["grade", start, end, True]]),
            "data_source_id": "ds-1",
        },
    )


def test_control_the_firewall_closes_the_view_to_this_caller():
    registry = _registered(
        _relation("ds-1", "sales", "customers"), _relation("ds-1", "sales", "customers_v", view=True)
    )

    refused = _decide("SELECT grade FROM customers_v", registry, BY_CASE, GRANT)

    assert refused.denied and "is a view" in refused.reason


def test_the_views_sampled_values_are_not_shown_to_this_caller():
    (scoped,) = SampledValues.for_grant(GRANT).scope([_view_hit()])

    shown = class_text(scoped)

    assert "VAL-7Q2-DENIED" not in shown, shown


# ── with the registry asked (as the NL->SQL writer and the SQL agent's table tools ask it) ──


def _table_hit(table: str = "orders") -> VectorHit:
    text = f"Table: {table} | Columns: id:integer, status:string allowed values: [paid, refunded]"
    start = text.index(SAMPLED_VALUES_MARKER)
    return VectorHit(
        id=table,
        text=f"Table: {table} | Columns: id, status",
        score=0.9,
        metadata={
            "context_text": text,
            "context_value_spans": json.dumps([["status", start, text.index("]", start) + 1, True]]),
            "data_source_id": "ds-1",
        },
    )


def _teller(views, asked: list | None = None):
    async def may_be_views(names):
        if asked is not None:
            asked.append(set(names))
        return views

    return may_be_views


async def _shown(grant: dict, views, hit: VectorHit | None = None) -> str:
    (scoped,) = await SampledValues.for_grant(grant, views=_teller(views)).scoped([hit or _view_hit()])
    return class_text(scoped)


VIEW = _relation("ds-1", "sales", "customers_v", view=True)
# What `views_among` answers for the view's name: the registered views of that name.
ONE_VIEW = {"customers_v": (VIEW,)}


async def test_a_table_the_registry_calls_a_table_keeps_its_values():
    """Only a view is held back: a table the grant does not name is shown."""
    assert "paid, refunded" in await _shown(GRANT, ONE_VIEW, _table_hit())


async def test_a_view_the_registry_names_is_held_back():
    shown = await _shown(GRANT, ONE_VIEW)

    assert "VAL-7Q2-DENIED" not in shown and "customers_v" in shown


async def test_a_registry_that_cannot_be_read_holds_back_every_table():
    """Any of them may be a view, and no entry can be said to name one: the restricted table's own text too."""
    assert "paid" not in await _shown(GRANT, None, _table_hit())
    assert "paid" not in await _shown(GRANT, None, _table_hit("customers"))


async def test_an_entry_for_the_view_shows_what_it_does_not_deny():
    grant = {"columnDenylist": {**GRANT["columnDenylist"], "sales.customers_v": ["tax_code"]}}

    assert "VAL-7Q2-DENIED" in await _shown(grant, ONE_VIEW)

    denies_it = {"columnDenylist": {**GRANT["columnDenylist"], "sales.customers_v": ["grade"]}}
    assert "VAL-7Q2-DENIED" not in await _shown(denies_it, ONE_VIEW)

    says_nothing_is_denied = {"columnDenylist": {**GRANT["columnDenylist"], "sales.customers_v": []}}
    assert "VAL-7Q2-DENIED" in await _shown(says_nothing_is_denied, ONE_VIEW)


@pytest.mark.parametrize(
    "entry",
    ["customers_v", "Sales.customers_v", "sales.CUSTOMERS_V", '"sales"."customers_v"', "hr.customers_v", "customers"],
)
async def test_an_entry_that_does_not_name_the_view_as_it_is_registered_shows_nothing_of_it(entry):
    """As the firewall reads it: a bare name, another case or another schema names another relation."""
    grant = {"columnDenylist": {**GRANT["columnDenylist"], entry: []}}

    assert "VAL-7Q2-DENIED" not in await _shown(grant, ONE_VIEW)


async def test_a_name_two_schemas_hold_a_view_under_needs_an_entry_for_each():
    """The class text names the view without its schema: it may describe either."""
    two = {"customers_v": (VIEW, _relation("ds-1", "hr", "customers_v", view=True))}
    one_entry = {"columnDenylist": {**GRANT["columnDenylist"], "sales.customers_v": []}}
    both = {"columnDenylist": {**one_entry["columnDenylist"], "hr.customers_v": []}}

    assert "VAL-7Q2-DENIED" not in await _shown(one_entry, two)
    assert "VAL-7Q2-DENIED" in await _shown(both, two)


async def test_a_name_nothing_registered_is_held_back_whatever_the_entries():
    """`views_among` lists it without a relation: no entry can name a view the data domain never scanned."""
    grant = {"columnDenylist": {**GRANT["columnDenylist"], "sales.customers_v": [], "customers_v": []}}

    assert "VAL-7Q2-DENIED" not in await _shown(grant, {"customers_v": ()})


@pytest.mark.parametrize("grant", [{}, {"tableAllowlist": ["customers_v"]}, {"columnDenylist": {}}])
async def test_a_grant_without_a_column_restriction_does_not_ask(grant):
    asked: list = []

    (scoped,) = await SampledValues.for_grant(grant, views=_teller(ONE_VIEW, asked)).scoped([_view_hit()])

    assert asked == []
    assert "VAL-7Q2-DENIED" in class_text(scoped)


async def test_an_entry_that_denies_no_column_is_a_column_restriction():
    """The firewall closes the view to this caller, so its values go too."""
    grant = {"columnDenylist": {"customers": []}}
    asked: list = []

    (scoped,) = await SampledValues.for_grant(grant, views=_teller(ONE_VIEW, asked)).scoped([_view_hit()])

    assert asked == [{"customers_v"}]
    assert "VAL-7Q2-DENIED" not in class_text(scoped)
    assert not SampledValues.for_grant(grant).unrestricted


async def test_the_registry_is_asked_through_the_executor():
    """`views_among`: a registered view and a name nothing registered may be a view; a registered table is not."""
    from unittest.mock import AsyncMock

    from coa_serve.tier2.registered_relations import RegisteredRelations, views_among

    executor = AsyncMock()
    executor.registered_relations.return_value = _registered(
        _relation("ds-1", "sales", "orders"), VIEW, _relation("ds-1", "hr", "customers_v", view=True)
    )

    answer = await views_among(executor, "demo", {"orders", "customers_v", "never_scanned"})

    assert set(answer) == {"customers_v", "never_scanned"}
    assert {(view.database, view.table) for view in answer["customers_v"]} == {
        ("sales", "customers_v"),
        ("hr", "customers_v"),
    }
    assert answer["never_scanned"] == ()
    executor.registered_relations.return_value = RegisteredRelations.unknown()
    assert await views_among(executor, "demo", {"orders"}) is None
    assert await views_among(object(), "demo", {"orders"}) is None
