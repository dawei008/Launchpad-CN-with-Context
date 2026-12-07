# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""More checks of the firewall's function rules.

The firewall refuses ``c.f`` (a function of the whole row written as a
field) in the PostgreSQL adapter, by asking the catalog for the table's columns.
Checked here with a stand-in catalog that answers as PostgreSQL 17 does:

* a field read through a schema-qualified name of a table that the FROM clause
  names without its schema (``SELECT public.customers.f FROM customers``) is valid
  PostgreSQL and binds to that table: the name resolution finds it and the adapter
  refuses it. The firewall's list of eighteen names stops the built-ins for a
  caller with a column denylist; a user-defined function of the row type is on no
  list;
* recorded as it behaves - two ordinary spellings the adapter refuses for
  everybody (a column alias list on a stored table; a column of the second table
  read through the alias of a parenthesized join);
* the lambda rule refuses in the safe direction only.
"""

from __future__ import annotations

import pytest
from coa_serve.clients.db_adapters.postgres import PostgresAdapter
from coa_serve.tier2.field_notation import stored_table_fields
from coa_serve.tier2.sql_firewall import UnsafeSQLError

from .test_firewall_function_rules import COLUMN_DENYLIST, _refused
from .test_whole_row_as_a_value import _database, _statements

pytestmark = pytest.mark.unit

# ``full_row`` stands for any function of the row type that is on no list:
# ``CREATE FUNCTION full_row(customers) RETURNS text``. PostgreSQL answers each of
# these with the content of the row (``name-1/SSN-1001``).
UNQUALIFIED_FROM = [
    "SELECT public.customers.full_row FROM customers WHERE id = 1",
    "SELECT postgres.public.customers.full_row FROM customers WHERE id = 1",
    "SELECT o.id, public.customers.full_row FROM orders o JOIN customers ON customers.id = o.customer_id",
]


class TestASchemaQualifiedFieldOfATableNamedWithoutItsSchema:
    def test_the_same_field_is_found_when_the_from_clause_names_the_schema(self):
        """Control: the FROM clause names the schema too."""
        found = stored_table_fields("SELECT public.customers.full_row FROM public.customers")
        assert found == {"public.customers": {"full_row"}}

    @pytest.mark.parametrize("sql", UNQUALIFIED_FROM)
    def test_the_field_is_found(self, sql):
        assert "full_row" in set().union(*stored_table_fields(sql).values())

    @pytest.mark.parametrize("sql", UNQUALIFIED_FROM)
    async def test_the_adapter_refuses_it(self, sql):
        engine, seen = _database()
        with pytest.raises(UnsafeSQLError, match="is not a column of"):
            await PostgresAdapter().run(engine, sql, None, 10, "public")
        assert _statements(seen) == []

    @pytest.mark.parametrize("sql", UNQUALIFIED_FROM)
    def test_the_firewall_does_not_know_a_function_that_is_on_no_list(self, sql):
        """Why the adapter has to: under a column denylist the firewall lets the name through."""
        assert not _refused(sql, COLUMN_DENYLIST)

    def test_the_firewalls_list_still_stops_a_built_in_written_this_way(self):
        assert _refused("SELECT public.customers.record_out FROM customers", COLUMN_DENYLIST)


class TestOrdinarySpellingsTheAdapterRefuses:
    """Recorded as it behaves, for everybody: the catalog check refuses both."""

    async def test_a_column_alias_list_on_a_stored_table(self):
        engine, seen = _database()
        with pytest.raises(UnsafeSQLError, match="a is not a column of customers"):
            await PostgresAdapter().run(
                engine, "SELECT c.a FROM customers AS c(a, b) WHERE c.a = 1", None, 10, "public"
            )
        assert _statements(seen) == []

    async def test_a_column_of_the_second_table_read_through_a_join_alias(self):
        engine, seen = _database()
        sql = "SELECT j.amount FROM (customers c JOIN orders o ON c.id = o.customer_id) j"
        with pytest.raises(UnsafeSQLError, match="amount is not a column of customers"):
            await PostgresAdapter().run(engine, sql, None, 10, "public")
        assert _statements(seen) == []


class TestTheLambdaRuleErrsOnTheSafeSide:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id, transform(ARRAY[1], x -> x + 1) FROM customers",
            "SELECT id, filter(ARRAY[1, 2], x -> x > 1) FROM customers",
            "SELECT id, reduce(ARRAY[1, 2], 0, (s, x) -> s + x, s -> s) FROM customers",
            "SELECT c.id, any_match(ARRAY['a'], t -> t = c.name) FROM customers c",
        ],
    )
    def test_a_real_lambda_still_runs_under_a_column_denylist(self, sql):
        assert not _refused(sql, COLUMN_DENYLIST)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id, transform(ARRAY[1], ssn -> ssn + 1) FROM customers",  # a parameter named like a denied column
            "SELECT id, transform(ARRAY[1], x -> ssn) FROM customers",  # the denied column in the body
            "SELECT c.id, transform(ARRAY[1], c -> c) FROM customers c",  # a parameter named like the table
        ],
    )
    def test_a_parameter_named_like_what_is_denied_is_refused_not_let_through(self, sql):
        assert _refused(sql, COLUMN_DENYLIST)
