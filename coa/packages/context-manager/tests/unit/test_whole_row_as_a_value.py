# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table, or its alias, used as a value reads every column of the row.

Under a column denylist that is a read of the denied columns, however it is
written. Two places refuse it, and neither looks at what a function is called:

* the firewall, for every form the statement itself shows: the alias handed to
  a function, ``t.*`` in a call or a cast, ``ROW(t.*)``, a cast or a comparison
  of the row, in a subquery, a CTE, ``LATERAL``, with a schema-qualified name;
* the PostgreSQL adapter, for the one form the statement does not show:
  ``c.f`` runs ``f(c)`` when ``f`` is not a column of ``c``, and only the
  database knows the table's columns. The adapter asks it before it runs the
  statement (``coa_serve.tier2.field_notation`` finds the names to ask about).

The firewall also knows the built-in names PostgreSQL reads a row through
(``ROW_FUNCTION_COLUMN_NAMES``): a second line, for a statement that never
reaches that adapter's check.

Each form behaves this way on PostgreSQL 16. The tests here use stand-ins.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.db_adapters.postgres import PostgresAdapter, RedshiftAdapter
from coa_serve.tier2.field_notation import stored_table_fields
from coa_serve.tier2.sql_firewall import UnsafeSQLError, statement_refusal

from .test_not_a_data_query import NS, _firewall, _profile

pytestmark = pytest.mark.unit

COLUMNS = {"columnDenylist": {"customers": ["ssn", "profile"]}}
BOTH = {"tableAllowlist": ["orders", "customers"], **COLUMNS}
RESTRICTED = pytest.mark.parametrize("grant", [COLUMNS, BOTH], ids=["columns", "both"])


def _evaluated(sql: str, grant: dict):
    return _firewall().evaluate(sql, _profile("data-analyst", **grant), namespace=NS)


def _denied(sql: str, grant: dict) -> bool:
    try:
        result = _evaluated(sql, grant)
    except UnsafeSQLError:
        return True
    return result.denied and statement_refusal(result) is None


# ── 1. The firewall: every form the statement shows ─────────────────────────

THE_ROW_AS_A_VALUE = [
    # handed to a function, whatever the function is called
    "SELECT to_json(c) FROM customers c",
    "SELECT any_function_at_all(c) FROM customers c",
    "SELECT any_function_at_all(customers) FROM customers",
    "SELECT max(c) FROM customers c",
    "SELECT count(DISTINCT c) FROM customers c",
    "SELECT coalesce(c, c) FROM customers c",
    "SELECT jsonb_agg(c) FILTER (WHERE true) FROM customers c",
    "SELECT first_value(c) OVER () FROM customers c",
    "SELECT string_agg(CAST(c AS varchar), ',') FROM customers c",
    # t.* in a call or a cast
    "SELECT any_function_at_all(c.*) FROM customers c",
    "SELECT count(c.*) FROM customers c",
    "SELECT CAST(c.* AS varchar) FROM customers c",
    "SELECT c.*::text FROM customers c",
    "SELECT (c.*)::text FROM customers c",
    # ROW(...)
    "SELECT ROW(c.*) FROM customers c",
    "SELECT ROW(c.*)::text FROM customers c",
    "SELECT ROW(c) FROM customers c",
    "SELECT ARRAY[c] FROM customers c",
    # the row cast, or turned into text
    "SELECT CAST(c AS varchar) FROM customers c",
    "SELECT c::text FROM customers c",
    "SELECT c || '' FROM customers c",
    # the row compared, sorted, grouped
    "SELECT id FROM customers c WHERE c = c",
    "SELECT a.id FROM customers a JOIN customers b ON a = b",
    "SELECT id FROM customers c WHERE (c.*) = (c.*)",
    "SELECT c = ROW(1, 'a', 'b', NULL) FROM customers c",
    "SELECT id FROM customers c WHERE c IS NOT NULL",
    "SELECT id FROM customers c WHERE (c) IS NOT NULL",
    "SELECT id FROM customers c WHERE c IN (SELECT c2 FROM customers c2)",
    "SELECT id FROM customers c ORDER BY c DESC",
    "SELECT id FROM customers c GROUP BY c, id",
    "SELECT DISTINCT ON (c) id FROM customers c",
    # the row itself, and a field of it
    "SELECT c FROM customers c",
    "SELECT (c).ssn FROM customers c",
    "SELECT (c).* FROM customers c",
    "SELECT (c.*).ssn FROM customers c",
    "SELECT (c).record_out FROM customers c",
    "SELECT (customers).ssn FROM customers",
]

ANOTHER_ROUND = [
    # through a subquery alias
    "SELECT x FROM (SELECT * FROM customers) x",
    "SELECT x.c FROM (SELECT c FROM customers c) x",
    "SELECT x.* FROM (SELECT c FROM customers c) x",
    "SELECT t FROM (customers) t",
    "SELECT id, (SELECT c) FROM customers c",
    "SELECT (SELECT c FROM customers c WHERE c.id = o.customer_id) FROM orders o",
    "SELECT ARRAY(SELECT c FROM customers c) FROM orders",
    "SELECT id, (SELECT x FROM (SELECT c) AS s(x)) FROM customers c",
    "SELECT id FROM orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c = c)",
    # through a CTE alias
    "WITH t AS (SELECT c FROM customers c) SELECT t.c FROM t",
    "WITH t AS (SELECT * FROM customers) SELECT to_json(t) FROM t",
    "WITH t AS (SELECT * FROM customers) SELECT id FROM t",
    "WITH t AS (SELECT c.* FROM customers c) SELECT t.id FROM t",
    "WITH t AS (SELECT c AS r FROM customers c) SELECT (t.r).ssn FROM t",
    # through LATERAL
    "SELECT o.id, j.x FROM customers c, orders o, LATERAL (SELECT to_json(c) AS x) j",
    "SELECT o.id, x.r FROM orders o JOIN LATERAL (SELECT c AS r FROM customers c WHERE c.id = o.customer_id) x ON true",
    "SELECT o.id, j FROM orders o, LATERAL (SELECT * FROM customers c WHERE c.id = o.customer_id) j",
    "SELECT u.v FROM customers c, LATERAL UNNEST(ARRAY[c]) AS u(v)",
    "SELECT f.v FROM customers c CROSS JOIN LATERAL (VALUES (c)) AS f(v)",
    # a schema-qualified table name used as the value
    "SELECT public.customers FROM public.customers",
    "SELECT c FROM public.customers c",
    "SELECT any_function_at_all(public.customers) FROM public.customers",
    "SELECT to_json(public.customers.*) FROM public.customers",
    "SELECT CAST(public.customers AS varchar) FROM public.customers",
    "SELECT (public.customers).ssn FROM public.customers",
    # a column alias list renames the row's columns by position
    "SELECT x.s FROM customers AS x(i, n, s, p)",
]

A_ROW_THE_STATEMENT_BUILT = [
    # The row of a derived table or a CTE holds the columns its SELECT named, and those were checked.
    "SELECT to_json(x) FROM (SELECT id, name FROM customers) x",
    "SELECT x.record_out FROM (SELECT id, name FROM customers) x",
    "WITH t AS (SELECT id, name FROM customers) SELECT t.to_json, to_json(t) FROM t",
    # A table without denied columns.
    "SELECT to_json(o) FROM orders o",
    "SELECT o.record_out FROM orders o",
    "SELECT count(*), count(c.id) FROM customers c",
]


class TestTheFirewall:
    @RESTRICTED
    @pytest.mark.parametrize("sql", THE_ROW_AS_A_VALUE)
    def test_the_row_as_a_value_is_refused_whatever_reads_it(self, sql, grant):
        assert _denied(sql, grant)

    @RESTRICTED
    @pytest.mark.parametrize("sql", ANOTHER_ROUND)
    def test_through_a_subquery_a_cte_lateral_or_a_schema_name_too(self, sql, grant):
        assert _denied(sql, grant)

    @pytest.mark.parametrize("sql", A_ROW_THE_STATEMENT_BUILT)
    def test_a_row_of_named_columns_is_not_the_stored_row(self, sql):
        result = _evaluated(sql, COLUMNS)
        assert not result.denied, result.reason

    @pytest.mark.parametrize("sql", ["SELECT to_json(c) FROM customers c", "SELECT c.record_out FROM customers c"])
    def test_a_caller_without_a_column_denylist_may_read_the_row(self, sql):
        assert not _evaluated(sql, {}).denied
        assert not _evaluated(sql, {"tableAllowlist": ["customers"]}).denied


# ── 2. ``c.f``: the form the statement does not show ────────────────────────

# Every pg_proc entry of PostgreSQL 15, 16 and 17 with one argument (or VARIADIC) of type
# record, anyelement, "any", anynonarray or anycompatible that hands back row content
# when run as ``SELECT c.<name> FROM customers c`` (40 candidates), plus the hstore
# extension. Kept apart from the list in coa_common on purpose.
READS_THE_ROW_ON_POSTGRESQL = [
    "any_value", "array_agg", "concat", "hash_record", "hstore", "json_agg", "json_agg_strict", "json_build_array",
    "jsonb_agg", "jsonb_agg_strict", "jsonb_build_array", "quote_literal", "quote_nullable", "record_out",
    "record_send", "row_to_json", "to_json", "to_jsonb",
]  # fmt: skip


class TestTheNamesTheFirewallKnows:
    """The second line: no catalog here, so only names. A user-defined function of a row is not among them."""

    @RESTRICTED
    @pytest.mark.parametrize("name", READS_THE_ROW_ON_POSTGRESQL)
    @pytest.mark.parametrize(
        "written",
        [
            "SELECT c.id, c.{name} FROM customers c",
            "SELECT C.{upper} FROM customers C",
            'SELECT c."{name}" FROM customers c',
            "SELECT customers.{name} FROM customers",
            "SELECT public.customers.{name} FROM public.customers",
            "SELECT o.id FROM orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.{name} IS NOT NULL)",
        ],
    )
    def test_a_built_in_that_reads_the_row_is_refused_as_a_field(self, written, name, grant):
        assert _denied(written.format(name=name, upper=name.upper()), grant)

    def test_a_function_the_firewall_has_never_heard_of_passes_it(self):
        """Why the list is only the second line: this is refused by the database's own column list."""
        assert not _evaluated("SELECT c.masked_profile FROM customers c", COLUMNS).denied


class TestWhichNamesAreReadThroughAStoredTable:
    """``stored_table_fields`` resolves names the way PostgreSQL does."""

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            ("SELECT c.id, c.record_out FROM customers c", {"customers": {"id", "record_out"}}),
            ("SELECT customers.record_out FROM customers", {"customers": {"record_out"}}),
            ("SELECT public.customers.record_out FROM public.customers", {"public.customers": {"record_out"}}),
            ("SELECT (c).record_out, (c.*).to_json FROM customers c", {"customers": {"record_out", "to_json"}}),
            ("SELECT (public.customers).to_json FROM public.customers", {"public.customers": {"to_json"}}),
            # Folded as PostgreSQL folds: unquoted to lower case, quoted kept.
            ('SELECT C.NAME, c."Record_Out" FROM customers C', {"customers": {"name", "Record_Out"}}),
            ('SELECT c.id FROM "Customers" c', {'"Customers"': {"id"}}),
            # An alias hides the table's own name; the nearest declaration decides.
            (
                "SELECT (SELECT c.record_out FROM orders c LIMIT 1), c.name FROM customers c",
                {"orders": {"record_out"}, "customers": {"name"}},
            ),
            (
                "SELECT a.id FROM customers a UNION ALL SELECT a.amount FROM orders a",
                {"customers": {"id"}, "orders": {"amount"}},
            ),
            # LATERAL and a correlated subquery see the outer FROM items.
            (
                "SELECT o.id, j.x FROM orders o JOIN customers c ON c.id = o.cid, LATERAL (SELECT c.to_json AS x) j",
                {"orders": {"id", "cid"}, "customers": {"id", "to_json"}},
            ),
            (
                "SELECT o.id FROM orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.any_value IS NOT NULL)",
                {"orders": {"id"}, "customers": {"any_value"}},
            ),
            # A derived table that is not LATERAL does not see the FROM items beside it: ``c`` in
            # the inner SELECT is the outer ``customers c``, not its sibling ``orders c``.
            (
                "SELECT (SELECT x.n FROM orders c, (SELECT c.name AS n) x LIMIT 1) FROM customers c",
                {"customers": {"name"}},
            ),
            # A parenthesized table is the stored table.
            ("SELECT c.id FROM (customers) c", {"customers": {"id"}}),
            # A field of a column is not a field of the table.
            ("SELECT c.profile -> 'a', (c.profile).x FROM customers c", {"customers": {"profile"}}),
        ],
    )
    def test_names_read_through_a_stored_table(self, sql, expected):
        assert stored_table_fields(sql) == expected

    @pytest.mark.parametrize(
        "sql",
        [
            # A bare name is never run as a function of a row.
            "SELECT id, name, record_out FROM customers WHERE ssn IS NULL",
            # A derived table, a CTE, a row generator: rows the statement built.
            "SELECT x.record_out FROM (SELECT id, name FROM customers) x",
            "WITH t AS (SELECT id FROM customers) SELECT t.record_out FROM t",
            "WITH Monthly AS (SELECT id FROM customers) SELECT m.total, monthly.x FROM monthly m, MONTHLY",
            "SELECT g.x FROM generate_series(1, 3) AS g(x)",
            "SELECT u.x FROM UNNEST(ARRAY[1]) AS u(x)",
        ],
    )
    def test_nothing_to_ask_the_catalog_about(self, sql):
        assert stored_table_fields(sql) == {}

    # A name with a schema: PostgreSQL binds it to a FROM item that is that relation and has
    # no alias, at any enclosing level, however the item itself is written. With
    # ``full_row(customers)`` defined on PostgreSQL 16: where the left column says
    # "the row", plain PostgreSQL hands the function the whole row of public.customers.
    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            # the row: the FROM item is written without its schema
            ("SELECT public.customers.full_row FROM customers", {"public.customers": {"full_row"}}),
            ("SELECT postgres.public.customers.full_row FROM customers", {"postgres.public.customers": {"full_row"}}),
            (
                "SELECT o.id, public.customers.full_row FROM orders o JOIN customers ON customers.id = o.customer_id",
                {"orders": {"id", "customer_id"}, "customers": {"id"}, "public.customers": {"full_row"}},
            ),
            # the row: case and quotes do not change the name
            ("SELECT PUBLIC.Customers.FULL_ROW FROM customers", {"public.customers": {"full_row"}}),
            ('SELECT "public"."customers"."full_row" FROM customers', {'"public"."customers"': {"full_row"}}),
            ("SELECT (public.customers.*).full_row FROM customers", {"public.customers": {"full_row"}}),
            # the row: the item is one level out, and a table of the same name in another schema is nearer
            (
                "SELECT (SELECT public.customers.full_row FROM sales.customers LIMIT 1) FROM customers",
                {"public.customers": {"full_row"}},
            ),
            (
                "SELECT (SELECT public.customers.full_row FROM orders LIMIT 1) FROM public.customers",
                {"public.customers": {"full_row"}},
            ),
            # the row: one side of the join names its schema, the other does not
            (
                "SELECT public.customers.full_row FROM sales.customers JOIN customers ON true",
                {"public.customers": {"full_row"}},
            ),
            (
                "SELECT public.customers.full_row FROM sales.customers JOIN public.customers ON true",
                {"public.customers": {"full_row"}},
            ),
            # The relation asked about is the one the reference names. With ``sales`` first on the
            # search path the inner ``customers`` is sales.customers, which does have a column
            # ``full_row``; PostgreSQL still binds the reference to the outer public.customers.
            (
                "SELECT (SELECT public.customers.full_row FROM customers LIMIT 1) FROM public.customers",
                {"public.customers": {"full_row"}},
            ),
            # an ordinary column written with its schema
            ("SELECT public.customers.name FROM customers", {"public.customers": {"name"}}),
            ('SELECT "Mixed".customers.name FROM "Mixed".customers', {'"Mixed".customers': {"name"}}),
        ],
    )
    def test_a_name_with_a_schema_is_asked_about_as_the_relation_it_names(self, sql, expected):
        assert stored_table_fields(sql) == expected

    @pytest.mark.parametrize(
        "sql",
        [
            # PostgreSQL rejects each of these itself ("invalid reference to FROM-clause entry"):
            # the item has an alias, is in another schema, or is a CTE.
            "SELECT public.customers.full_row FROM public.customers c",
            "SELECT public.customers.full_row FROM sales.customers",
            'SELECT mixed.customers.name FROM "Mixed".customers',
            "WITH customers AS (SELECT 1 AS id) SELECT public.customers.full_row FROM customers",
            "SELECT public.customers.full_row FROM orders",
        ],
    )
    def test_a_name_with_a_schema_that_no_from_item_can_be_is_left_to_postgresql(self, sql):
        assert stored_table_fields(sql) == {}

    def test_a_cte_that_differs_in_quoting_does_not_hide_the_stored_table(self):
        """PostgreSQL reads ``customers`` as the stored table here: ``"Customers"`` is another name."""
        sql = 'WITH "Customers" AS (SELECT 1 AS a) SELECT customers.record_out FROM customers'
        assert stored_table_fields(sql) == {"customers": {"record_out"}}


_CATALOG = {
    "customers": {"id", "name", "ssn", "profile", "ctid", "xmin", "tableoid"},
    "public.customers": {"id", "name", "ssn", "profile", "ctid", "xmin", "tableoid"},
    "postgres.public.customers": {"id", "name", "ssn", "profile", "ctid", "xmin", "tableoid"},
    "orders": {"id", "customer_id", "amount", "status", "created_at", "ctid", "xmin", "tableoid"},
}


def _database(catalog: dict[str, set[str]] | None = None):
    """A stand-in transaction: answers the adapter's column query from ``catalog``, records every statement."""
    catalog = _CATALOG if catalog is None else catalog
    seen: list[tuple[str, dict]] = []

    async def execute(statement, parameters=None, *_a, **_k):
        text = str(statement)
        seen.append((text, dict(parameters or {})))
        result = MagicMock()
        if "pg_attribute" in text:
            result.fetchall.return_value = [(name,) for name in sorted(catalog.get(parameters["relation"], set()))]
        else:
            result.fetchall.return_value = []
            result.keys.return_value = []
        return result

    db = AsyncMock()
    db.execute.side_effect = execute
    # The statement itself goes to the driver as it is (``send_as_it_is``).
    db.execution_options.return_value = db
    db.exec_driver_sql.side_effect = execute
    engine = MagicMock()
    begin = AsyncMock()
    begin.__aenter__.return_value = db
    begin.__aexit__.return_value = False
    engine.begin.return_value = begin
    return engine, seen


def _statements(seen) -> list[str]:
    return [text for text, _ in seen if "pg_attribute" not in text and not text.startswith("SET ")]


class TestThePostgresAdapterAsksTheCatalog:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT c.id, c.record_out FROM customers c",
            "SELECT c.to_json FROM customers c",
            "SELECT c.array_agg FROM customers c",
            # Not on any list: a user-defined function of the row, or next release's built-in.
            "SELECT c.masked_profile FROM customers c",
            "SELECT c.count FROM customers c",
            "SELECT customers.record_out FROM customers",
            "SELECT public.customers.record_out FROM public.customers",
            "SELECT (c).record_out FROM customers c",
            'SELECT c."record_out" FROM customers c',
            "SELECT C.RECORD_OUT FROM customers C",
            "SELECT o.id, j.x FROM orders o JOIN customers c ON c.id = o.id, LATERAL (SELECT c.to_json AS x) j",
            "SELECT o.id FROM orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.any_value IS NOT NULL)",
            "SELECT (SELECT c.record_out FROM customers c LIMIT 1) FROM orders c",
            # with a schema, over a FROM item written without one
            "SELECT public.customers.full_row FROM customers",
            "SELECT PUBLIC.Customers.FULL_ROW FROM customers",
            "SELECT (public.customers.*).full_row FROM customers",
            "SELECT (SELECT public.customers.full_row FROM orders LIMIT 1) FROM customers",
            "SELECT public.customers.full_row FROM orders JOIN customers ON true",
        ],
    )
    async def test_a_name_that_is_not_a_column_of_the_table_never_runs(self, sql):
        engine, seen = _database()

        with pytest.raises(UnsafeSQLError, match="is not a column of"):
            await PostgresAdapter().run(engine, sql, None, 10, "public")

        assert _statements(seen) == []

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT c.id, c.name FROM customers c ORDER BY c.id",
            "SELECT c.id, o.amount FROM customers c JOIN orders o ON o.customer_id = c.id",
            "SELECT c.ctid, c.tableoid FROM customers c",
            "SELECT c.profile -> 'tier', c.profile ->> 'tier' FROM customers c",
            "SELECT x.record_out FROM (SELECT id, name FROM customers) x",
            "WITH t AS (SELECT id, name FROM customers) SELECT t.record_out FROM t",
            "SELECT m.n FROM (SELECT count(*) AS n FROM orders) m",
            "SELECT public.customers.name, public.customers.id FROM customers",
            "SELECT public.customers.name FROM public.customers JOIN orders o ON o.customer_id = public.customers.id",
        ],
    )
    async def test_columns_and_rows_the_statement_built_run(self, sql):
        engine, seen = _database()

        await PostgresAdapter().run(engine, sql, None, 10, "public")

        assert _statements(seen) == [sql]

    async def test_the_catalog_is_asked_in_the_statements_own_transaction_before_it_runs(self):
        engine, seen = _database()
        sql = "SELECT c.id FROM customers c"

        await PostgresAdapter().run(engine, sql, None, 10, "public")

        kinds = ["catalog" if "pg_attribute" in text else text.split(" ")[0] for text, _ in seen]
        assert kinds == ["SET", "SET", "catalog", "SELECT"]
        assert seen[2][1] == {"relation": "customers"}
        assert engine.begin.call_count == 1

    async def test_a_statement_that_qualifies_no_column_asks_nothing(self):
        engine, seen = _database()

        await PostgresAdapter().run(engine, "SELECT id, name FROM customers", None, 10, "public")

        assert not any("pg_attribute" in text for text, _ in seen)

    async def test_a_table_that_cannot_be_described_is_refused(self):
        engine, seen = _database({})

        with pytest.raises(UnsafeSQLError, match="does not exist or cannot be described"):
            await PostgresAdapter().run(engine, "SELECT c.id FROM customers c", None, 10, "public")

        assert _statements(seen) == []

    async def test_redshift_is_not_asked(self):
        """Neither the notation nor the catalog query has been verified there: recorded, not a claim that it is safe."""
        engine, seen = _database({})
        sql = "SELECT c.record_out FROM customers c"

        await RedshiftAdapter().run(engine, sql, None, 10, "public")

        assert _statements(seen) == [sql]


# ── 3. The arrow inside a call ──────────────────────────────────────────────


class TestTheJsonOperators:
    """A denied JSON column is read by ``->`` and its family wherever they stand."""

    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    @pytest.mark.parametrize(
        "expression",
        [
            "profile -> 'ssn'",
            "profile ->> 'ssn'",
            "profile #> '{a}'",
            "profile #>> '{a}'",
            "profile @> '{}'",
            "profile -> 'a' -> 'b'",
            "profile -> 'a' ->> 'b'",
            "profile['ssn']",
            "\"profile\" -> 'ssn'",
            "(profile) -> 'ssn'",
            "c.profile -> 'ssn'",
        ],
    )
    @pytest.mark.parametrize(
        "around", ["{e}", "to_json({e})", "upper(CAST({e} AS varchar))", "coalesce({e}, NULL)", "f(g({e}))"]
    )
    def test_the_column_is_seen_bare_and_inside_a_call(self, around, expression, dialect):
        sql = f"SELECT id, {around.format(e=expression)} FROM customers c"
        try:
            result = _firewall().evaluate(sql, _profile("data-analyst", **COLUMNS), namespace=NS, dialect=dialect)
        except UnsafeSQLError:
            return  # e.g. ``@>`` cannot be read as Trino at all
        assert result.denied and statement_refusal(result) is None

    def test_a_lambda_parameter_named_like_a_denied_column_is_refused_too(self):
        """The price: the parser cannot tell a lambda from the arrow, so the name decides."""
        assert _denied("SELECT transform(tags, ssn -> upper(ssn)) FROM customers", COLUMNS)

    def test_a_lambda_parameter_named_like_the_table_alias_is_the_row(self):
        assert _denied("SELECT to_json(c -> 'ssn') FROM customers c", COLUMNS)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT transform(tags, t -> upper(t)) FROM customers",
            "SELECT reduce(scores, 0, (s, x) -> s + x, s -> s) FROM customers",
            "SELECT id, tags -> 'a' FROM customers",
        ],
    )
    def test_an_ordinary_lambda_and_an_allowed_column_still_run(self, sql):
        result = _evaluated(sql, COLUMNS)
        assert not result.denied, result.reason
