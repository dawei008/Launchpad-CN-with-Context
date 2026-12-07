# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The firewall's function rules, checked from outside.

Checked by running it:

* a query given as text (``query_to_xml`` and its family) is refused by the
  firewall, on the text written for the engine, and for every caller;
* ordinary analytic statements still run under a table / column restriction;
* a row function written as a column: eight conversion and quoting functions, and
  the nine more PostgreSQL 16 built-ins that read the whole row the same way;
* ``column -> key`` inside a function's argument list is not taken for a lambda:
  a denied JSON column is seen there too;
* a function name with a dotless ``ı`` is refused by the firewall and on the text
  written for the engine; a business table named ``pg_...`` cannot be read on a
  directly connected PostgreSQL source.

Every "PostgreSQL does this" below was run on a throwaway local PostgreSQL 16.15
container (no network, made-up rows) as a role holding only SELECT.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier2.sql_firewall import UnsafeSQLError, statement_refusal

from .test_not_a_data_query import NS, _firewall, _profile

pytestmark = pytest.mark.unit

ROLE = "data-analyst"
COLUMN_DENYLIST = {"columnDenylist": {"customers": ["ssn", "profile"]}}
TABLE_ALLOWLIST = {"tableAllowlist": ["orders", "customers"]}
BOTH = {**TABLE_ALLOWLIST, **COLUMN_DENYLIST}
GRANTS = pytest.mark.parametrize(
    "grant", [COLUMN_DENYLIST, TABLE_ALLOWLIST, BOTH, {}], ids=["columns", "tables", "both", "none"]
)


def _refused(sql: str, grant: dict) -> bool:
    """Whether the firewall keeps ``sql`` from running for a caller with ``grant`` (unsafe, or an access denial)."""
    try:
        result = _firewall().evaluate(sql, _profile(ROLE, **grant), namespace=NS)
    except UnsafeSQLError:
        return True
    return result.denied and statement_refusal(result) is None


def _as_written_for(dialect: str, sql: str) -> str:
    """The text the router sends to a directly connected engine."""
    return sqlglot.transpile(sql, read="trino", write=dialect, identify=False)[0]


# ── 1. A query given as text ────────────────────────────────────────────────

_TEXT = "'select ssn from customers', true, false, ''"
SPELLINGS = [
    f"SELECT id, query_to_xml({_TEXT}) AS x FROM orders",  # the plain call
    f"SELECT id, QUERY_TO_XML({_TEXT}) FROM orders",
    f'SELECT id, "query_to_xml"({_TEXT}) FROM orders',
    f"SELECT id, pg_catalog.query_to_xml({_TEXT}) FROM orders",
    f"SELECT id, query_to_xml /* c */ ({_TEXT}) FROM orders",
    f"SELECT id, query_to_xml\n({_TEXT}) FROM orders",
    f'SELECT id, U&"query\\005fto_xml"({_TEXT}) FROM orders',
    f"SELECT id, {{fn query_to_xml({_TEXT})}} FROM orders",
    f"SELECT * FROM query_to_xml({_TEXT})",
    f"SELECT o.id, x FROM orders o, LATERAL query_to_xml({_TEXT}) AS x",
    f"SELECT o.id, t.x FROM orders o CROSS JOIN LATERAL (SELECT query_to_xml({_TEXT})) AS t(x)",
    f"WITH t AS (SELECT query_to_xml({_TEXT}) AS x) SELECT id, x FROM orders, t",
    f"SELECT id, (SELECT query_to_xml({_TEXT})) FROM orders",
    f"SELECT id FROM orders ORDER BY CAST(query_to_xml({_TEXT}) AS varchar)",
    f"SELECT id, query_to_xmlschema({_TEXT}) FROM orders",
    f"SELECT id, query_to_xml_and_xmlschema({_TEXT}) FROM orders",
    "SELECT id, table_to_xml('customers', true, false, '') FROM orders",
    "SELECT id, schema_to_xml('public', true, false, '') FROM orders",
    "SELECT id, database_to_xml(true, false, '') FROM orders",
    "SELECT id, cursor_to_xml('c', 10, true, false, '') FROM orders",
]


class TestAQueryGivenAsTextIsRefused:
    @GRANTS
    @pytest.mark.parametrize("sql", SPELLINGS)
    def test_by_the_firewall_for_every_caller(self, sql, grant):
        assert _refused(sql, grant)

    @pytest.mark.parametrize("sql", SPELLINGS)
    def test_on_the_text_written_for_postgresql(self, sql):
        with pytest.raises(UnsafeSQLError):
            _firewall().validate(_as_written_for("postgres", sql), dialect="postgres")


# ── 2. Ordinary statements under a restriction ──────────────────────────────

ORDINARY = [
    "SELECT date_trunc('month', o.created_at) AS m, sum(o.amount) FROM orders o GROUP BY 1 ORDER BY 1",
    "SELECT to_char(created_at, 'YYYY-MM') AS ym, count(*) FROM orders GROUP BY 1",
    "SELECT c.name, string_agg(o.status, ', ') FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY c.name",
    "SELECT id, count(*) FILTER (WHERE status = 'cancelled') FROM orders GROUP BY id",
    "SELECT id, percentile_cont(0.5) WITHIN GROUP (ORDER BY amount) FROM orders GROUP BY id",
    "SELECT id, amount, lag(amount) OVER (PARTITION BY customer_id ORDER BY created_at) FROM orders",
    "SELECT id FROM orders WHERE created_at >= CURRENT_DATE - INTERVAL '30' DAY",
    "SELECT id, coalesce(nullif(trim(status), ''), 'unknown') FROM orders",
    "SELECT id, upper(substr(name, 1, 1)) || lower(substr(name, 2)), split_part(name, ' ', 1) FROM customers",
    "SELECT id, regexp_replace(name, '[^a-z]', '') FROM customers WHERE regexp_like(name, '^a')",
    "SELECT id, CAST(amount AS decimal(10, 2)), try_cast(status AS integer), round(amount, 2) FROM orders",
    "SELECT id, payload ->> 'channel', json_extract_scalar(payload, '$.channel') FROM orders",
    "SELECT id, CASE WHEN amount > 100 THEN 'big' ELSE 'small' END, sum(amount) OVER (ORDER BY id) FROM orders",
    "SELECT id, date_diff('day', created_at, shipped_at), date_format(created_at, '%Y-%m') FROM orders",
    "SELECT id, year(created_at), quarter(created_at), day_of_week(created_at) FROM orders",
    "SELECT id, approx_distinct(customer_id), max_by(status, created_at), count_if(amount > 0) FROM orders GROUP BY id",
]


class TestOrdinaryStatementsStillRun:
    @pytest.mark.parametrize("sql", ORDINARY)
    def test_under_a_table_and_column_restriction(self, sql):
        result = _firewall().evaluate(sql, _profile(ROLE, **BOTH), namespace=NS)
        assert not result.denied, result.reason


# ── 3. A row function written as a column ───────────────────────────────────

# Each of these eight is refused as a column name of a table with denied columns.
CONVERSION_AND_QUOTING = [
    "to_json",
    "to_jsonb",
    "row_to_json",
    "hstore",
    "quote_literal",
    "quote_nullable",
    "json_build_array",
    "jsonb_build_array",
]
# PostgreSQL 16 runs each of these as f(c) too and hands back the whole row, ssn included.
# The list is every pg_proc entry with one argument (or VARIADIC) of type record, anyelement,
# "any", anynonarray or anycompatible, tried as ``SELECT c.<name> FROM customers c``.
OTHER_ROW_READERS = [
    "record_out",
    "record_send",
    "array_agg",
    "json_agg",
    "json_agg_strict",
    "jsonb_agg",
    "jsonb_agg_strict",
    "any_value",
    "concat",
]


class TestARowFunctionWrittenAsAColumn:
    @pytest.mark.parametrize("name", CONVERSION_AND_QUOTING)
    def test_the_conversion_and_quoting_functions_are_refused(self, name):
        assert _refused(f"SELECT c.id, c.{name} FROM customers c", COLUMN_DENYLIST)

    @pytest.mark.parametrize("grant", [COLUMN_DENYLIST, BOTH], ids=["columns", "both"])
    @pytest.mark.parametrize("name", OTHER_ROW_READERS)
    def test_the_other_names_postgresql_reads_a_row_through_are_refused(self, name, grant):
        assert _refused(f"SELECT c.id, c.{name} FROM customers c", grant)

    @pytest.mark.parametrize("name", OTHER_ROW_READERS)
    def test_nothing_after_the_firewall_stops_them(self, name):
        """The text for PostgreSQL holds the same spelling, and the check of the text alone passes it.

        The PostgreSQL adapter asks the database for the table's columns
        before it runs the statement and refuses a name that is not one of them
        (``test_whole_row_as_a_value.py``); nothing that only reads the text can tell.
        """
        written = _as_written_for("postgres", f"SELECT c.id, c.{name} FROM customers c")
        assert f"c.{name}" in written
        _firewall().validate(written, dialect="postgres")


# ── 4. The arrow inside a call ──────────────────────────────────────────────


class TestTheArrowInsideAFunctionCall:
    """``profile -> 'ssn'`` is a JSON read to PostgreSQL and MySQL. In a function's argument
    list the parser reads it as a lambda whose parameter is ``profile``, so no column is seen."""

    def test_outside_a_call_the_denied_column_is_seen(self):
        assert _refused("SELECT id, profile -> 'ssn' FROM customers", COLUMN_DENYLIST)
        assert _refused("SELECT id, to_json((profile -> 'ssn')) FROM customers", COLUMN_DENYLIST)

    @pytest.mark.parametrize("call", ["to_json", "jsonb_pretty", "array_agg", "upper"])
    def test_inside_a_call_the_denied_column_is_seen_too(self, call):
        assert _refused(f"SELECT id, {call}(profile -> 'ssn') FROM customers GROUP BY id", COLUMN_DENYLIST)

    def test_the_text_for_postgresql_still_reads_the_column(self):
        written = _as_written_for("postgres", "SELECT id, to_json(profile -> 'ssn') FROM customers")
        assert written == "SELECT id, TO_JSON(profile -> 'ssn') FROM customers"


# ── 5. A dotless letter; a table named like a catalog ───────────────────────


class TestALetterThatUpperCasesIntoAscii:
    """sqlglot writes an unqualified function name in upper case, and Python upper-cases
    the dotless ``ı`` to ``I``: the name the firewall compared is not the name that is sent."""

    DOTLESS = [
        "SELECT id, current_settıng('data_directory') FROM orders",
        "SELECT id, ts_rewrıte(q, 'select t, s from aliases') FROM orders",
        "SELECT id, load_fıle('/etc/passwd') FROM orders",
    ]

    @pytest.mark.parametrize("sql", DOTLESS)
    def test_the_text_for_the_engine_is_refused(self, sql):
        """What keeps it from running today: the two later checks read the ASCII name."""
        written = _as_written_for("postgres", sql)
        assert written.isascii()
        with pytest.raises(UnsafeSQLError):
            _firewall().validate(written, dialect="postgres")

    @pytest.mark.parametrize("sql", DOTLESS)
    def test_the_firewall_refuses_it_for_a_caller_without_restrictions(self, sql):
        with pytest.raises(UnsafeSQLError):
            _firewall().evaluate(sql, _profile("namespace-owner"), namespace=NS)


class TestABusinessTableNamedLikeACatalog:
    """Recorded as it behaves: the price of refusing ``pg_stats`` by its name."""

    @pytest.mark.parametrize("table", ["pg_orders", "stl_shipments"])
    def test_a_bare_name_is_refused_for_everybody_on_a_direct_postgresql_source(self, table):
        with pytest.raises(UnsafeSQLError, match="SystemCatalog"):
            _firewall().validate(_as_written_for("postgres", f"SELECT id FROM {table}"), dialect="postgres")
        _firewall().validate(_as_written_for("postgres", f"SELECT id FROM public.{table}"), dialect="postgres")

    @pytest.mark.parametrize("table", ["pg_orders", "public.pg_orders", '"orders$2024"'])
    def test_under_a_column_denylist_alone_it_is_refused_however_it_is_written(self, table):
        assert _refused(f"SELECT id FROM {table}", COLUMN_DENYLIST)
