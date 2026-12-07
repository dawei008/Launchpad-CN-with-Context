# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A name that is a reserved word of the engine is written in quotes.

``SELECT MAX(amount) AS top FROM orders`` is a statement of Trino's dialect and,
unquoted, "Incorrect syntax near the keyword 'top'" on SQL Server; an unquoted
``ORDER BY user`` sorts by the session's user name on PostgreSQL. sqlglot's writers for MySQL and
Redshift quote the reserved words of their engines; those for T-SQL and
PostgreSQL know none, so the adapters quote them on the tree
(``clients/db_adapters/reserved_words.py``).
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.clients.composite_executor import _write_for_engine, _written_for_engine
from coa_serve.clients.db_adapters import get_adapter, reserved_words
from coa_serve.clients.db_adapters.reserved_words import reserved_words_quoted
from coa_serve.tier2.engine_text import writing_options
from coa_serve.tier2.sql_firewall import SQLFirewall
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

pytestmark = pytest.mark.unit


def _on(engine: str, sql: str) -> str:
    return _written_for_engine(sql, get_adapter(engine), max_rows=10)


class TestOnSqlServer:
    @pytest.mark.parametrize("word", ["top", "percent", "plan", "key", "user", "index", "file", "rule", "public"])
    def test_an_alias_and_what_reads_it(self, word):
        written = _on("SQLSERVER", f"SELECT x.{word} FROM (SELECT id AS {word} FROM orders) AS x")

        assert written == f"SELECT TOP 10 x.[{word}] FROM (SELECT id AS [{word}] FROM orders) AS x"

    def test_the_case_of_the_name_is_kept(self):
        assert "AS [Top]" in _on("SQLSERVER", "SELECT MAX(amount) AS Top FROM orders")

    def test_the_name_of_a_cte_and_what_reads_it(self):
        written = _on("SQLSERVER", "WITH plan AS (SELECT id FROM orders) SELECT plan.id FROM plan")

        assert written == "WITH [plan] AS (SELECT id AS id FROM orders) SELECT TOP 10 [plan].id FROM [plan]"

    def test_in_brackets_a_word_is_a_name_whatever_else_the_engine_reads_it_as(self):
        """Bare, ``IDENTITYCOL`` is the table's identity column to SQL Server; the statement names a column."""
        assert _on("SQLSERVER", "SELECT IDENTITYCOL, t.rowguidcol FROM accounts t") == (
            "SELECT TOP 10 [IDENTITYCOL], t.[rowguidcol] FROM accounts AS t"
        )

    def test_a_name_that_is_no_reserved_word_is_written_as_it_was(self):
        assert _on("SQLSERVER", "SELECT id AS n, name FROM customers AS c") == (
            "SELECT TOP 10 id AS n, name FROM customers AS c"
        )

    def test_a_name_the_statement_quoted_stays_as_it_is(self):
        assert _on("SQLSERVER", 'SELECT id AS "Top" FROM orders') == "SELECT TOP 10 id AS [Top] FROM orders"


class TestOnPostgresql:
    @pytest.mark.parametrize("word", ["user", "end", "desc", "limit", "window", "offset", "analyze", "verbose"])
    def test_an_alias_and_what_reads_it(self, word):
        written = _on("POSTGRESQL", f"SELECT x.{word} FROM (SELECT id AS {word} FROM orders) AS x")

        assert written == f'SELECT x."{word}" FROM (SELECT id AS "{word}" FROM orders) AS x LIMIT 10'

    def test_the_name_is_quoted_in_lower_case_as_the_engine_reads_it_without_quotes(self):
        """``User`` without quotes is ``user`` to PostgreSQL; ``"User"`` would be another name."""
        assert _on("POSTGRESQL", "SELECT name AS User FROM customers ORDER BY User") == (
            'SELECT name AS "user" FROM customers ORDER BY "user" LIMIT 10'
        )

    def test_words_reserved_elsewhere_are_names_here(self):
        assert _on("POSTGRESQL", "SELECT MAX(amount) AS top, id AS key FROM orders GROUP BY id") == (
            "SELECT MAX(amount) AS top, id AS key FROM orders GROUP BY id LIMIT 10"
        )


class TestTheListsAndTheWriters:
    def test_the_writers_that_know_no_reserved_words_are_the_two_given_a_list(self):
        """When sqlglot's T-SQL or PostgreSQL writer gets a list of its own, this says so, and ours can go."""
        known = {name: bool(Dialect.get_or_raise(name).generator_class.RESERVED_KEYWORDS) for name in
                 ("tsql", "postgres", "mysql", "redshift")}  # fmt: skip

        assert known == {"tsql": False, "postgres": False, "mysql": True, "redshift": True}

    @pytest.mark.parametrize("engine", ["MYSQL", "REDSHIFT"])
    def test_the_other_two_engines_writers_quote_their_own(self, engine):
        written = _on(engine, "SELECT COUNT(*) AS rank, id AS key FROM orders GROUP BY id")

        assert ("`rank`" in written and "`key`" in written) if engine == "MYSQL" else "AS key" in written

    @pytest.mark.parametrize(("words", "some"), [
        (reserved_words.SQL_SERVER, {"top", "percent", "plan", "user", "identitycol", "rowguidcol", "key"}),
        (reserved_words.POSTGRESQL, {"user", "end", "limit", "window", "analyse", "current_user"}),
    ])  # fmt: skip
    def test_the_lists_are_lower_case_words(self, words, some):
        assert some <= words
        assert all(word == word.lower() and word.replace("_", "").isalnum() for word in words)

    def test_only_names_are_touched(self):
        """Functions, types, units and keywords of the statement are no names: the tree is the same but for quotes."""
        sql = (
            "SELECT CAST(o.amount AS DOUBLE) AS top, COALESCE(c.name, 'x') AS public, date_trunc('month', o.d) AS m "
            "FROM orders AS o LEFT JOIN customers AS c ON c.id = o.cid WHERE o.d > current_date - INTERVAL '7' DAY"
        )
        tree = sqlglot.parse_one(sql, read="trino")
        quoted = reserved_words_quoted(tree, reserved_words.SQL_SERVER)

        assert [name.this for name in quoted.find_all(exp.Identifier) if name.args.get("quoted")] == ["top", "public"]
        for name in quoted.find_all(exp.Identifier):
            name.set("quoted", False)
        assert quoted == tree
        assert tree.find(exp.Identifier).args.get("quoted") in (None, False), "the tree handed in is kept"


class TestACallerWhoseGrantIsJudged:
    @pytest.mark.parametrize("engine", ["SQLSERVER", "POSTGRESQL"])
    def test_the_text_is_its_tree_written_out_and_holds_nothing_else(self, engine):
        adapter = get_adapter(engine)
        sql = "SELECT x.user, x.top FROM (SELECT name AS user, id AS top FROM customers) AS x"

        text, tree = _write_for_engine(sql, adapter, max_rows=10, judged=True)

        assert tree.sql(dialect=adapter.sqlglot_dialect, **writing_options(judged=True)) == text
        assert ("[user]" in text) if engine == "SQLSERVER" else ('"user"' in text)

    def test_a_denied_column_in_quotes_is_the_denied_column(self):
        grant = {"columnDenylist": {"customers": ["user"]}}
        text, tree = _write_for_engine("SELECT c.User FROM customers c", get_adapter("POSTGRESQL"), max_rows=10)

        assert text == 'SELECT c."user" FROM customers AS c LIMIT 10'
        assert SQLFirewall().evaluate("SELECT c.User FROM customers c", grant, "ns").denied
