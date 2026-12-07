# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A grouping with subtotals followed by a row limit is read as that, in every dialect.

Every statement gets a row cap before an engine runs it. sqlglot 30.8 takes the
``LIMIT`` after ``GROUP BY ROLLUP (...)`` for a further grouping key and fails,
so by itself it cannot read the text the service capped
(``coa_serve.grouping_keys`` reads it).
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve import grouping_keys
from coa_serve.tier2.engine_text import with_row_cap
from coa_serve.tier2.sql_firewall import SQLFirewall
from sqlglot import exp
from sqlglot.errors import ParseError

pytestmark = pytest.mark.unit

EVERY_DIALECT = pytest.mark.parametrize(
    "dialect", ["trino", "athena", "presto", "postgres", "redshift", "mysql", "tsql", None]
)
SUBTOTALS = {
    "ROLLUP (region, status)": exp.Rollup,
    "CUBE (region, status)": exp.Cube,
    "GROUPING SETS ((region), (status), ())": exp.GroupingSets,
}
ROW_LIMITS = {
    "LIMIT 10": "limit",
    "OFFSET 5": "offset",
    "LIMIT 10 OFFSET 5": "limit",
    "FETCH FIRST 10 ROWS ONLY": "limit",
}


@EVERY_DIALECT
@pytest.mark.parametrize("subtotals", sorted(SUBTOTALS))
@pytest.mark.parametrize("row_limit", sorted(ROW_LIMITS))
def test_the_row_limit_after_the_subtotals_is_a_row_limit(dialect, subtotals, row_limit):
    sql = f"SELECT region, status, SUM(amount) AS total FROM orders GROUP BY {subtotals} {row_limit}"

    tree = sqlglot.parse_one(sql, read=dialect)

    group = tree.args["group"]
    assert group.find(SUBTOTALS[subtotals]) is not None
    assert group.args.get("expressions") in (None, []), "the word after the grouping was read as a key"
    assert tree.args.get(ROW_LIMITS[row_limit]) is not None
    assert {column.name for column in group.find_all(exp.Column)} == {"region", "status"}


@EVERY_DIALECT
def test_the_text_the_service_capped_can_be_read_again(dialect):
    """The cap is written right after the grouping, and that text is read by the next check."""
    tree = sqlglot.parse_one("SELECT region, SUM(amount) FROM orders GROUP BY ROLLUP (region)", read=dialect)
    capped = with_row_cap(tree, 1001).sql(dialect=dialect)

    again = sqlglot.parse_one(capped, read=dialect)

    assert again.sql(dialect=dialect) == capped
    assert again.find(exp.Rollup) is not None


@EVERY_DIALECT
@pytest.mark.parametrize(
    "sql",
    [
        # A clause between the two: sqlglot reads these by itself.
        "SELECT region FROM orders GROUP BY ROLLUP (region) ORDER BY region LIMIT 10",
        "SELECT region FROM orders GROUP BY CUBE (region, status) HAVING COUNT(*) > 1 LIMIT 10",
        # Keys beside the grouping, before it and after it.
        "SELECT region FROM orders GROUP BY status, ROLLUP (region) LIMIT 10",
        "SELECT region FROM orders GROUP BY ROLLUP (region), status LIMIT 10",
        "SELECT region FROM orders GROUP BY ROLLUP (region), CUBE (status) LIMIT 10",
        # A key that is named like a clause, where a key may stand.
        'SELECT region FROM orders GROUP BY ROLLUP (region), "limit" LIMIT 10',
        # Plain groupings, and the one MySQL writes after its keys.
        "SELECT region FROM orders GROUP BY region LIMIT 10",
        "SELECT region FROM orders GROUP BY region WITH ROLLUP LIMIT 10",
        # A grouping inside a query that is grouped itself, and beside another query.
        "SELECT r FROM (SELECT r FROM orders GROUP BY ROLLUP (r) LIMIT 5) AS s GROUP BY CUBE (r) LIMIT 3",
        "SELECT r FROM orders GROUP BY ROLLUP (r) UNION ALL SELECT r FROM returns GROUP BY CUBE (r) LIMIT 4",
    ],
)
def test_what_was_read_before_is_read_as_it_was(dialect, sql):
    """The same tree as the parser gives without the module, wherever it can read the statement at all."""
    with _without_the_change():
        try:
            before = sqlglot.parse_one(sql, read=dialect)
        except ParseError:
            before = None

    tree = sqlglot.parse_one(sql, read=dialect)

    if before is not None:
        assert tree == before
    assert tree.find(exp.Limit) is not None
    assert grouping_keys._AFTER_A_GROUPING == {}


def test_without_the_change_the_parser_fails_on_it():
    """The reason for the module: when sqlglot reads this by itself, the module and this test can go."""
    with _without_the_change(), pytest.raises(ParseError):
        sqlglot.parse_one("SELECT region FROM orders GROUP BY ROLLUP (region) LIMIT 10", read="trino")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT region FROM orders GROUP BY ROLLUP (region) LIMIT",
        "SELECT region FROM orders GROUP BY ROLLUP (region LIMIT 10",
        "SELECT region FROM orders GROUP BY ROLLUP (region) LIMIT 10 LIMIT 10",
        "SELECT region FROM orders GROUP BY CUBE (region) WHERE",
    ],
)
def test_a_statement_that_cannot_be_read_leaves_nothing_behind(sql):
    """The place the parser was at is kept while one GROUP BY is read, and dropped when the reading fails too."""
    with pytest.raises(ParseError):
        sqlglot.parse_one(sql, read="trino")
    assert grouping_keys._AFTER_A_GROUPING == {}


def test_importing_the_package_installs_it_once():
    from pathlib import Path

    import coa_serve
    from sqlglot.parser import Parser

    assert "grouping_keys" in Path(coa_serve.__file__).read_text()
    installed = Parser._parse_group
    grouping_keys.install()
    assert Parser._parse_group is installed
    assert Parser._parse_disjunction.__module__ == grouping_keys.__name__


@pytest.mark.parametrize("grant", [None, {"columnDenylist": {"orders": ["ssn"]}}, {"tableAllowlist": ["orders"]}])
class TestTheFirewallReadsIt:
    def test_the_statement_is_allowed(self, grant):
        sql = "SELECT region, SUM(amount) AS total FROM orders GROUP BY ROLLUP (region) LIMIT 10"
        assert not SQLFirewall().evaluate(sql, grant, "ns").denied

    def test_a_table_or_a_column_in_the_row_limit_is_judged(self, grant):
        """What follows the grouping is read as the clause it is, with the names it holds."""
        sql = "SELECT region FROM orders GROUP BY ROLLUP (region) LIMIT (SELECT MAX(ssn) FROM customers)"
        result = SQLFirewall().evaluate(sql, grant, "ns")
        assert set(SQLFirewall.extract_tables(sql)) == {"orders", "customers"}
        assert result.denied is (grant is not None)


class _without_the_change:
    """sqlglot's own parser for the body: the four methods as they were before ``install``."""

    def __enter__(self) -> None:
        from sqlglot.parser import Parser

        self._installed = {
            name: getattr(Parser, name)
            for name in ("_parse_group", "_parse_cube_or_rollup", "_parse_grouping_sets", "_parse_disjunction")
        }
        Parser._parse_group = grouping_keys._group
        Parser._parse_cube_or_rollup = grouping_keys._cube_or_rollup
        Parser._parse_grouping_sets = grouping_keys._grouping_sets
        Parser._parse_disjunction = grouping_keys._disjunction

    def __exit__(self, *_: object) -> None:
        from sqlglot.parser import Parser

        for name, method in self._installed.items():
            setattr(Parser, name, method)
