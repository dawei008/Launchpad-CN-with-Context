# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A date and an interval, and the current date, as SQL Server reads them.

T-SQL has no interval constant: ``order_date - INTERVAL '7' DAY`` sent to SQL
Server as written fails ("Incorrect syntax near '7'"). And ``CURRENT_DATE``
sent as ``GETDATE()`` is the moment of the statement, not the day:
``WHERE order_date = current_date`` would match a row only at midnight,
without an error. The adapter writes both in a form the engine has
(``clients/db_adapters/sqlserver.py``).
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.clients.composite_executor import _write_for_engine, _written_for_engine
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.db_adapters.sqlserver import _dates_as_sql_server_reads_them
from coa_serve.tier2.engine_text import writing_options
from sqlglot import exp

pytestmark = pytest.mark.unit


def _on_sql_server(sql: str) -> str:
    return _written_for_engine(sql, get_adapter("SQLSERVER"), max_rows=10)


class TestADateAndAnInterval:
    @pytest.mark.parametrize(
        ("expression", "written"),
        [
            ("order_date + INTERVAL '7' DAY", "DATEADD(DAY, 7, order_date)"),
            ("order_date - INTERVAL '7' DAY", "DATEADD(DAY, -7, order_date)"),
            ("INTERVAL '3' DAY + order_date", "DATEADD(DAY, 3, order_date)"),
            ("order_date + INTERVAL '1' MONTH", "DATEADD(MONTH, 1, order_date)"),
            ("order_date - INTERVAL '1' YEAR", "DATEADD(YEAR, -1, order_date)"),
            ("order_date - INTERVAL '2' WEEK", "DATEADD(WEEK, -2, order_date)"),
            ("ts + INTERVAL '90' MINUTE", "DATEADD(MINUTE, 90, ts)"),
            ("ts - INTERVAL '2' HOUR", "DATEADD(HOUR, -2, ts)"),
            ("ts + INTERVAL '30' SECOND", "DATEADD(SECOND, 30, ts)"),
            # One after the other, and inside a call.
            ("order_date + INTERVAL '1' MONTH - INTERVAL '1' DAY", "DATEADD(DAY, -1, DATEADD(MONTH, 1, order_date))"),
            ("MAX(order_date - INTERVAL '7' DAY)", "MAX(DATEADD(DAY, -7, order_date))"),
        ],
    )
    def test_it_is_written_as_dateadd(self, expression, written):
        assert _on_sql_server(f"SELECT {expression} AS d FROM orders") == f"SELECT TOP 10 {written} AS d FROM orders"

    def test_in_a_filter_with_the_current_date(self):
        assert _on_sql_server("SELECT id FROM orders WHERE order_date > current_date - INTERVAL '7' DAY") == (
            "SELECT TOP 10 id FROM orders WHERE order_date > DATEADD(DAY, -7, CAST(GETDATE() AS DATE))"
        )

    @pytest.mark.parametrize(
        "expression",
        [
            "order_date + n * INTERVAL '1' DAY",  # the amount is not a constant
            "order_date + INTERVAL '1.5' DAY",  # not a whole number
            "order_date - INTERVAL '1-2' YEAR TO MONTH",
            "INTERVAL '3' DAY - order_date",  # not a date at all
        ],
    )
    def test_an_amount_that_is_no_whole_number_is_left_as_written(self, expression):
        """The engine then says what it cannot read; the statement is not guessed at."""
        tree = sqlglot.parse_one(f"SELECT {expression} AS d FROM orders", read="trino")

        assert tree.transform(_dates_as_sql_server_reads_them) == tree

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "MYSQL", "REDSHIFT"])
    def test_the_engines_that_have_intervals_are_written_them(self, engine):
        written = _written_for_engine("SELECT order_date - INTERVAL '7' DAY AS d FROM orders", get_adapter(engine))

        assert "INTERVAL" in written and "DATEADD" not in written


class TestTheCurrentDateIsADate:
    def test_it_is_the_day_and_not_the_moment(self):
        assert _on_sql_server("SELECT id FROM orders WHERE order_date = current_date") == (
            "SELECT TOP 10 id FROM orders WHERE order_date = CAST(GETDATE() AS DATE)"
        )

    def test_the_current_time_stays_the_moment(self):
        assert _on_sql_server("SELECT current_timestamp AS t, now() AS n FROM orders") == (
            "SELECT TOP 10 GETDATE() AS t, GETDATE() AS n FROM orders"
        )

    def test_inside_the_functions_the_adapter_writes_out(self):
        written = _on_sql_server(
            "SELECT date_trunc('month', current_date) AS m, date_diff('day', d, current_date) AS n FROM t"
        )

        assert "DATEDIFF(MONTH, 0, CAST(GETDATE() AS DATE))" in written
        assert "DATEDIFF(DAY, d, CAST(GETDATE() AS DATE))" in written

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "MYSQL", "REDSHIFT"])
    def test_the_other_engines_have_the_word(self, engine):
        assert "CURRENT_DATE" in _written_for_engine(
            "SELECT id FROM orders WHERE d = current_date", get_adapter(engine)
        )


class TestNothingElseChanges:
    def test_no_table_and_no_column_is_added(self):
        sql = (
            "SELECT id FROM orders "
            "WHERE order_date > current_date - INTERVAL '7' DAY AND ts < now() + INTERVAL '1' HOUR"
        )
        tree = sqlglot.parse_one(sql, read="trino")
        prepared = get_adapter("SQLSERVER").prepare_tree(tree)

        assert {column.sql() for column in prepared.find_all(exp.Column)} == {"id", "order_date", "ts"}
        assert [table.name for table in prepared.find_all(exp.Table)] == ["orders"]

    def test_for_a_judged_caller_the_text_is_its_tree_written_out(self):
        sql = "SELECT id FROM orders WHERE order_date > current_date - INTERVAL '7' DAY"

        text, tree = _write_for_engine(sql, get_adapter("SQLSERVER"), max_rows=10, judged=True)

        assert text == "SELECT TOP 10 id FROM orders WHERE order_date > DATEADD(DAY, -7, CAST(GETDATE() AS DATE))"
        assert tree.sql(dialect="tsql", **writing_options(judged=True)) == text
