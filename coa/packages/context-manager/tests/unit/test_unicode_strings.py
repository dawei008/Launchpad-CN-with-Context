# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

r"""A ``U&'...'`` string reaches an engine as the string it stands for.

``U&'\4F60\597D'`` is ``你好`` in the statement's dialect (Trino). The writers of
the other dialects, left to themselves, write ``'\4F60\597D'``, which is ``你好`` to
none of the engines served: a filter on it would match other rows, or none, without
an error.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.clients.composite_executor import _written_for_engine
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from coa_serve.tier2.unicode_strings import as_the_string_it_stands_for, decoded
from sqlglot import exp

pytestmark = pytest.mark.unit

ENGINES = ("POSTGRESQL", "MYSQL", "SQLSERVER", "REDSHIFT")


class TestWhatAUnicodeStringMeans:
    @pytest.mark.parametrize(
        ("text", "escape", "means"),
        [
            (r"\4F60\597D", "\\", "你好"),
            (r"d\0061t\+000061!", "\\", "data!"),
            ("plain", "\\", "plain"),
            ("", "\\", ""),
            (r"a\\b", "\\", r"a\b"),
            (r"100\+00FF5E", "\\", "100～"),
            # The two halves of one character beyond U+FFFF.
            (r"\D83D\DE00", "\\", "😀"),
            (r"\+01F600", "\\", "😀"),
            # Another escape character: the backslash is then a character like any other.
            ("x#4F60", "#", "x你"),
            (r"x#4F60\4F60", "#", "x你\\4F60"),
            ("50##", "#", "50#"),
            ("it's", "\\", "it's"),
        ],
    )
    def test_the_characters_it_stands_for(self, text, escape, means):
        assert decoded(text, escape) == means

    @pytest.mark.parametrize(
        ("text", "escape"),
        [
            (r"\zz", "\\"),  # no digits
            (r"\4F6", "\\"),  # three digits
            ("\\", "\\"),  # the escape character at the end
            (r"\+110000", "\\"),  # beyond the last character there is
            (r"\D83D", "\\"),  # half a character
            (r"\DE00\D83D", "\\"),  # the halves the wrong way round
            ("x", "+"),
            ("x", "a"),
            ("x", "'"),
            ("x", "ab"),
        ],
    )
    def test_what_trino_refuses_means_nothing(self, text, escape):
        assert decoded(text, escape) is None

    def test_trino_agrees_on_what_it_reads(self):
        """The parser keeps the text between the quotes and the escape character; a doubled quote is one."""
        string = sqlglot.parse_one(r"SELECT U&'it''s #4F60' UESCAPE '#'", read="trino").find(exp.UnicodeString)

        assert as_the_string_it_stands_for(string) == exp.Literal.string("it's 你")


class TestTheEngineIsWrittenTheString:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_filter_compares_with_the_characters(self, engine):
        written = _written_for_engine(
            r"SELECT name FROM customers WHERE city = U&'\4F60\597D'", get_adapter(engine), max_rows=10
        )

        # SQL Server takes a constant with such characters only as a national one.
        assert ("city = N'你好'" if engine == "SQLSERVER" else "city = '你好'") in written
        assert "\\u" not in written and "U&" not in written

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_quote_in_it_is_escaped_as_the_engine_reads_it(self, engine):
        """As any other constant: written unescaped, the one constant would be two statements."""
        sql = r"SELECT name FROM customers WHERE name = U&'a'' UNION SELECT ssn FROM customers -- '"

        written = _written_for_engine(sql, get_adapter(engine), max_rows=10)

        constants = [
            node.this
            for node in sqlglot.parse_one(written, read=get_adapter(engine).sqlglot_dialect).find_all(exp.Literal)
            if node.is_string
        ]
        assert constants == ["a' UNION SELECT ssn FROM customers -- "]
        assert len(list(sqlglot.parse_one(written, read=get_adapter(engine).sqlglot_dialect).find_all(exp.Select))) == 1

    @pytest.mark.parametrize("engine", ENGINES)
    def test_another_escape_character(self, engine):
        written = _written_for_engine(
            "SELECT U&'x#4F60' UESCAPE '#' AS s FROM orders", get_adapter(engine), max_rows=10
        )

        assert "'x你' AS s" in written and "UESCAPE" not in written

    def test_the_redshift_data_api_route_too(self):
        assert RedshiftDataAPIExecutor._transpile_to_redshift(r"SELECT U&'\4F60\597D' AS s FROM orders") == (
            "SELECT '你好' AS s FROM orders"
        )

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_string_trino_refuses_is_refused_and_not_left_to_the_engine_s_reading(self, engine):
        sql = r"SELECT name FROM customers WHERE name = U&'\' OR name = ' UNION SELECT ssn FROM customers -- '"

        with pytest.raises(UnsafeSQLError, match="a Unicode string that holds what is no escape"):
            _written_for_engine(sql, get_adapter(engine), max_rows=10)
        with pytest.raises(UnsafeSQLError):
            RedshiftDataAPIExecutor._transpile_to_redshift(sql)

    def test_a_statement_without_one_is_left_as_it_is(self):
        sql = "SELECT name FROM customers WHERE city = '你好' AND note = 'a''b'"

        assert sqlglot.parse_one(sql, read="trino").transform(as_the_string_it_stands_for) == sqlglot.parse_one(
            sql, read="trino"
        )


class TestACallerWithARestriction:
    @pytest.mark.parametrize("grant", [{"columnDenylist": {"customers": ["ssn"]}}, {"tableAllowlist": ["customers"]}])
    def test_is_still_refused_a_unicode_string(self, grant):
        """Its statement is written for Athena too, and Trino's writer writes such a string as it is."""
        decision = SQLFirewall().evaluate(r"SELECT name FROM customers WHERE city = U&'\4F60\597D'", grant, "ns")

        assert decision.denied
        assert decision.reason == "Not available under a table or column restriction: UnicodeString"
