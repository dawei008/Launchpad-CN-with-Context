# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""References the SQL firewall has to see although the parser does not show them as such.

Four shapes the table allowlist and the column denylist must not miss:

- ``TABLE name`` used as a query (a CTE body, an ``IN`` / ``EXISTS`` / scalar
  subquery): the engine reads the stored table, the parser sees no table.
- A struct field read (``pii.ssn``): the denied column is the *qualifier*.
- ``MATCH_RECOGNIZE`` and ``PIVOT``: a pattern variable or the pivot's alias
  qualifies the column, and the clause can return every input column.
- ``JOIN ... USING`` / ``NATURAL JOIN``: the join column is named by a bare
  identifier, or not named at all.

And one about the grant itself: two ``columnDenylist`` keys naming one table.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.role_resolver import _restrictive_merge
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier2.cedar_authorizer import CedarDecision, NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError, column_denylist_for, statement_refusal

_UNREADABLE = "Query could not be parsed for authorization"
_ENGINES = ["trino", "athena", "postgres", "redshift", "mysql", "tsql"]


def _evaluate(sql: str, profile: dict, dialect: str = "trino"):
    return SQLFirewall(NullCedarAuthorizer()).evaluate(sql, profile, namespace="ns", dialect=dialect)


def _reason(sql: str, profile: dict, dialect: str = "trino") -> str | None:
    """The denial reason, or None when the statement is allowed."""
    result = _evaluate(sql, profile, dialect)
    return result.reason if result.denied else None


class _RecordingCedar(NullCedarAuthorizer):
    """Allows everything and records the table lists it was asked about."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def authorize(self, *, namespace: str, profile: dict, tables: list[str]) -> CedarDecision:
        self.asked.append(list(tables))
        return CedarDecision(allowed=True)


# --------------------------------------------------------------------------- #
# TABLE name as a query
# --------------------------------------------------------------------------- #

_TABLE_QUERY_FORMS = [
    pytest.param("WITH x AS (TABLE customers) SELECT x.id FROM x CROSS JOIN orders o", id="cte-body"),
    pytest.param("SELECT id FROM orders WHERE id IN ((TABLE customers))", id="in-subquery"),
    pytest.param("SELECT id FROM orders WHERE EXISTS ((TABLE customers))", id="exists-subquery"),
    pytest.param("SELECT id, (TABLE customers) AS c FROM orders", id="scalar-subquery"),
    pytest.param("SELECT x.id FROM orders o CROSS JOIN (TABLE customers) x", id="from-item"),
    pytest.param("SELECT id FROM orders WHERE id IN ((table Customers))", id="lower-case-keyword"),
]


@pytest.mark.unit
class TestTableNameAsAQuery:
    """``TABLE customers`` reads the stored table on the engine; no reference check may miss it."""

    @pytest.mark.parametrize("dialect", _ENGINES)
    @pytest.mark.parametrize("sql", _TABLE_QUERY_FORMS)
    @pytest.mark.parametrize(
        "profile",
        [
            pytest.param({"tableAllowlist": ["orders"]}, id="allowlist"),
            pytest.param({"columnDenylist": {"customers": ["ssn"]}}, id="denylist"),
            pytest.param({}, id="no-restriction"),
        ],
    )
    def test_it_is_refused_wherever_it_stands(self, sql, profile, dialect):
        result = _evaluate(sql, profile, dialect)
        assert result.denied
        assert result.reason == _UNREADABLE
        # An access denial: it ends the request instead of handing over to the next strategy.
        assert statement_refusal(result) is None

    async def test_it_never_reaches_an_executor(self):
        """Without the refusal Athena would be handed the statement as written."""
        executor = MagicMock()
        executor.execute = AsyncMock()
        service = SqlExecutionService(SQLFirewall(NullCedarAuthorizer()), executor)
        outcome = await service.execute(
            "WITH x AS (TABLE customers) SELECT x.* FROM x CROSS JOIN (SELECT count(*) AS n FROM orders) o",
            namespace="ns",
            profile={"tableAllowlist": ["orders"]},
        )
        assert outcome.status is SqlExecutionStatus.DENIED
        executor.execute.assert_not_called()

    @pytest.mark.parametrize("sql", _TABLE_QUERY_FORMS)
    def test_the_policy_is_never_asked_about_a_table_list_that_lacks_the_table(self, sql):
        cedar = _RecordingCedar()
        result = SQLFirewall(cedar).evaluate(sql, {}, namespace="ns")
        assert result.denied
        assert cedar.asked == []

    @pytest.mark.parametrize("dialect", _ENGINES)
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param("SELECT id FROM orders WHERE id IN ((TABLE crm.customers))", id="qualified-name"),
            pytest.param(
                "WITH x AS (SELECT id FROM orders UNION ALL TABLE customers) SELECT id FROM x", id="set-operation"
            ),
        ],
    )
    def test_a_form_the_parser_gives_up_on_is_refused_as_unsafe(self, sql, dialect):
        """The forms above are the ones the parser accepts; these it gives up on."""
        with pytest.raises(UnsafeSQLError):
            _evaluate(sql, {"tableAllowlist": ["orders"]}, dialect)

    @pytest.mark.parametrize("dialect", _ENGINES)
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param('SELECT o."table" FROM orders o', id="quoted-column"),
            pytest.param("SELECT o.id FROM orders o WHERE o.note = 'TABLE customers'", id="string-literal"),
            pytest.param("SELECT o.id FROM orders o -- TABLE customers", id="line-comment"),
            pytest.param("SELECT o.id /* TABLE customers */ FROM orders o", id="block-comment"),
            pytest.param("SELECT o.table_id, o.tables FROM orders o", id="longer-names"),
        ],
    )
    def test_the_word_as_a_name_or_as_text_is_not_the_keyword(self, sql, dialect):
        assert _reason(sql, {"tableAllowlist": ["orders"]}, dialect) is None


# --------------------------------------------------------------------------- #
# Struct field reads
# --------------------------------------------------------------------------- #

_DENY_PII = {"columnDenylist": {"customers": ["pii"]}}
_PII = "Access denied to column(s): customers.pii"


@pytest.mark.unit
class TestStructFieldRead:
    """``pii.ssn`` reads column ``pii``; the parser calls ``pii`` a table."""

    @pytest.mark.parametrize("dialect", ["trino", "athena", "redshift", "postgres"])
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param("SELECT pii.ssn FROM customers", id="projection"),
            pytest.param('SELECT "pii"."ssn" FROM customers', id="quoted"),
            pytest.param("SELECT PII.ssn FROM customers", id="upper-case"),
            pytest.param("SELECT name FROM customers WHERE pii.ssn LIKE '1%'", id="where"),
            pytest.param("SELECT name FROM customers ORDER BY pii.ssn", id="order-by"),
            pytest.param("SELECT c.pii.ssn FROM customers c", id="alias-then-column"),
            pytest.param("SELECT customers.pii.ssn FROM customers", id="table-then-column"),
            pytest.param("SELECT pii.a.b.c.d FROM customers", id="deep-field"),
            pytest.param("SELECT c.pii.a.b.c FROM customers c", id="alias-then-deep-field"),
        ],
    )
    def test_a_field_of_a_denied_column_is_denied(self, sql, dialect):
        assert _reason(sql, _DENY_PII, dialect) == _PII

    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param("SELECT pii.* FROM customers", id="all-fields"),
            pytest.param("SELECT c.pii.* FROM customers c", id="alias-then-all-fields"),
        ],
    )
    def test_all_fields_of_a_denied_column_are_denied(self, sql):
        reason = _reason(sql, _DENY_PII)
        assert reason is not None and "customers" in reason

    @pytest.mark.parametrize(
        "sql",
        [
            # A relation of the same name elsewhere in the statement does not make
            # the qualifier a relation here: none of these is in the column's scope.
            pytest.param("WITH pii AS (SELECT 1 AS z) SELECT pii.ssn FROM customers", id="unused-cte"),
            pytest.param(
                "SELECT pii.ssn FROM customers WHERE EXISTS (SELECT 1 FROM orders pii)", id="alias-in-a-subquery"
            ),
            pytest.param(
                "SELECT pii.ssn FROM customers UNION ALL SELECT pii.id FROM orders pii", id="alias-in-another-branch"
            ),
            # And one in scope does not either, when it has no such column: the
            # engine then reads the column of that name.
            pytest.param("SELECT pii.ssn FROM customers CROSS JOIN (SELECT 1 AS z) pii", id="derived-table-in-scope"),
            pytest.param("SELECT pii.ssn FROM customers CROSS JOIN orders pii", id="table-alias-in-scope"),
        ],
    )
    def test_a_relation_of_the_same_name_does_not_hide_the_column(self, sql):
        assert _reason(sql, _DENY_PII) == _PII

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT c.name FROM customers c",
            "SELECT o.pii FROM orders o JOIN customers c ON o.id = c.id",
            "SELECT o.pii.ssn FROM orders o JOIN customers c ON o.id = c.id",
            "SELECT a.city FROM address a JOIN customers c ON a.id = c.id",
            "WITH recent AS (SELECT id FROM customers) SELECT recent.id FROM recent",
            "SELECT d.id FROM (SELECT id FROM customers) d",
            "SELECT t.x FROM customers c CROSS JOIN UNNEST(ARRAY[1, 2]) AS t(x)",
        ],
    )
    def test_other_columns_stay_readable(self, sql):
        assert _reason(sql, _DENY_PII) is None

    def test_a_qualifier_no_relation_declares_is_checked_against_every_table(self):
        """``q.ssn`` where nothing is called ``q``: whatever ``q`` is, ``ssn`` is read through it."""
        profile = {"columnDenylist": {"customers": ["ssn"]}}
        assert _reason("SELECT q.ssn FROM customers", profile) == "Access denied to column(s): customers.ssn"
        assert _reason("SELECT q.* FROM customers", profile) == (
            "Access denied: SELECT * may expose restricted columns of 'customers'"
        )
        assert _reason("SELECT q.ssn FROM orders", profile) is None
        assert _reason("SELECT q.* FROM orders", profile) is None

    def test_a_relation_referenced_in_another_case_is_still_a_relation(self):
        """Trino binds ``recent`` to ``Recent``; its ``pii`` is the CTE's own column, not the table's."""
        sql = "WITH Recent AS (SELECT id AS pii FROM orders) SELECT recent.pii FROM Recent CROSS JOIN customers c"
        assert _reason(sql, _DENY_PII) is None


# --------------------------------------------------------------------------- #
# MATCH_RECOGNIZE
# --------------------------------------------------------------------------- #

_DENY_SSN = {"columnDenylist": {"customers": ["ssn"]}}
_PATTERN = "Access denied: MATCH_RECOGNIZE may expose restricted columns of 'customers'"


@pytest.mark.unit
class TestRowPatternRecognition:
    """A pattern variable is not a FROM item, and ALL ROWS PER MATCH returns every input column."""

    @pytest.mark.parametrize("dialect", ["trino", "athena"])
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param(
                "SELECT m.x FROM customers MATCH_RECOGNIZE (MEASURES A.ssn AS x PATTERN (A) DEFINE A AS true) AS m",
                id="pattern-variable",
            ),
            pytest.param(
                "SELECT m.x FROM customers MATCH_RECOGNIZE "
                "(MEASURES 1 AS x PATTERN (A) DEFINE A AS A.ssn LIKE '1%') AS m",
                id="define",
            ),
            pytest.param(
                "WITH a AS (SELECT 1 AS z) SELECT m.x FROM customers MATCH_RECOGNIZE "
                "(MEASURES A.ssn AS x PATTERN (A) DEFINE A AS true) AS m",
                id="variable-named-like-a-cte",
            ),
            pytest.param(
                "SELECT m.x FROM customers MATCH_RECOGNIZE (MEASURES a.ssn AS x PATTERN (a) DEFINE a AS true) AS m "
                "CROSS JOIN (SELECT 1 AS z) a",
                id="variable-named-like-a-relation-in-scope",
            ),
            pytest.param(
                "SELECT m.ssn FROM customers MATCH_RECOGNIZE "
                "(ORDER BY id ALL ROWS PER MATCH PATTERN (A) DEFINE A AS true) AS m",
                id="all-rows-output-column",
            ),
            pytest.param(
                "SELECT m.id FROM customers MATCH_RECOGNIZE "
                "(ORDER BY id MEASURES A.id AS id PATTERN (A) DEFINE A AS true) AS m",
                id="no-denied-name-written",
            ),
        ],
    )
    def test_it_is_denied_over_a_table_with_denied_columns(self, sql, dialect):
        assert _reason(sql, _DENY_SSN, dialect) == _PATTERN

    def test_it_is_not_a_part_a_restricted_caller_runs_even_where_no_table_has_denied_columns(self):
        """What runs for such a caller is written from the tree, and a row pattern is kept there as words."""
        sql = "SELECT m.x FROM orders MATCH_RECOGNIZE (MEASURES A.total AS x PATTERN (A) DEFINE A AS true) AS m"
        refused = "Not available under a table or column restriction: MatchRecognize"
        assert _reason(sql, _DENY_SSN) == refused
        assert _reason(sql, {"tableAllowlist": ["orders"]}) == refused
        assert _reason(sql, {}) is None


_PIVOT = "Access denied: PIVOT may expose restricted columns of 'customers'"


@pytest.mark.unit
class TestPivot:
    """A pivot returns the columns it does not aggregate, under an alias that is no FROM item."""

    @pytest.mark.parametrize("dialect", ["redshift", "tsql"])
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param("SELECT p.ssn FROM customers PIVOT (count(id) FOR k IN ('a')) p", id="column"),
            pytest.param("SELECT p.a FROM customers PIVOT (count(id) FOR k IN ('a')) p", id="no-denied-name-written"),
            pytest.param(
                "SELECT (SELECT o.ssn FROM customers PIVOT (count(id) FOR k IN ('a')) AS o LIMIT 1) AS s FROM orders o",
                id="alias-shared-with-an-outer-table",
            ),
            pytest.param(
                "SELECT o.id FROM orders o WHERE EXISTS "
                "(SELECT 1 FROM customers PIVOT (count(id) FOR k IN ('a')) AS o WHERE o.ssn LIKE '1%')",
                id="alias-shared-in-exists",
            ),
            pytest.param("SELECT u.v FROM customers UNPIVOT (v FOR k IN (name, city)) u", id="unpivot"),
        ],
    )
    def test_it_is_denied_over_a_table_with_denied_columns(self, sql, dialect):
        assert _reason(sql, _DENY_SSN, dialect) == _PIVOT

    def test_all_columns_through_its_alias_are_denied_as_a_star(self):
        sql = "SELECT p.* FROM customers PIVOT (count(id) FOR k IN ('a')) p"
        assert _reason(sql, _DENY_SSN, "redshift") == (
            "Access denied: SELECT * may expose restricted columns of 'customers'"
        )

    def test_it_is_not_a_part_a_restricted_caller_runs_even_where_no_table_has_denied_columns(self):
        """A pivot's output columns are named by values of the data: not on the list of parts written back."""
        sql = "SELECT p.a FROM orders PIVOT (count(id) FOR k IN ('a')) p"
        assert _reason(sql, _DENY_SSN, "redshift") == "Not available under a table or column restriction: Pivot"
        assert _reason(sql, {}, "redshift") is None


# --------------------------------------------------------------------------- #
# JOIN ... USING / NATURAL JOIN
# --------------------------------------------------------------------------- #

_DENY_SALARY = {"tableAllowlist": ["employees"], "columnDenylist": {"employees": ["salary"]}}
_SALARY = "Access denied to column(s): employees.salary"
_NATURAL = "Access denied: NATURAL JOIN may read restricted columns of 'employees'"


@pytest.mark.unit
class TestJoinColumnsWithoutAColumnReference:
    """A join on a denied column returns its values through the other side."""

    @pytest.mark.parametrize("dialect", _ENGINES)
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param(
                "SELECT e.name, v.salary FROM (SELECT 90000 AS salary) v JOIN employees e USING (salary)", id="using"
            ),
            pytest.param(
                "SELECT e.name FROM (SELECT 1 AS id, 2 AS salary) v JOIN employees e USING (id, salary)",
                id="second-using-column",
            ),
            pytest.param(
                "SELECT e.name FROM (SELECT 90000 AS salary) v LEFT JOIN employees e USING (SALARY)",
                id="upper-case-outer-join",
            ),
            pytest.param(
                "SELECT e.name FROM employees e JOIN (SELECT 90000 AS salary) v USING (salary)", id="table-on-the-left"
            ),
        ],
    )
    def test_using_a_denied_column_is_denied(self, sql, dialect):
        assert _reason(sql, _DENY_SALARY, dialect) == _SALARY

    def test_using_a_quoted_denied_column_is_denied(self):
        sql = 'SELECT e.name FROM (SELECT 90000 AS salary) v JOIN employees e USING ("salary")'
        assert _reason(sql, _DENY_SALARY) == _SALARY

    def test_using_from_a_row_generator_is_denied(self):
        """The other side enumerates the value range."""
        sql = "SELECT e.name, v.salary FROM UNNEST(sequence(0, 500000)) AS v(salary) JOIN employees e USING (salary)"
        assert _reason(sql, _DENY_SALARY) == _SALARY

    @pytest.mark.parametrize("dialect", _ENGINES)
    @pytest.mark.parametrize("join", ["NATURAL JOIN", "NATURAL INNER JOIN", "NATURAL LEFT JOIN", "NATURAL FULL JOIN"])
    def test_a_natural_join_is_denied_beside_a_table_with_denied_columns(self, join, dialect):
        sql = f"SELECT e.name, v.salary FROM (SELECT 90000 AS salary) v {join} employees e"
        assert _reason(sql, _DENY_SALARY, dialect) == _NATURAL

    @pytest.mark.parametrize("dialect", _ENGINES)
    def test_other_joins_stay_allowed(self, dialect):
        allowed = [
            "SELECT e.name FROM (SELECT 1 AS id) v JOIN employees e USING (id)",
            "SELECT e.name FROM (SELECT 1 AS id) v JOIN employees e ON e.id = v.id",
        ]
        for sql in allowed:
            assert _reason(sql, _DENY_SALARY, dialect) is None
        # No table of the statement has denied columns: nothing a NATURAL JOIN could expose.
        natural = "SELECT o.id FROM orders o NATURAL JOIN shipments s"
        assert _reason(natural, {"columnDenylist": {"employees": ["salary"]}}, dialect) is None
        assert _reason(natural, {"tableAllowlist": ["orders", "shipments"]}, dialect) is None


# --------------------------------------------------------------------------- #
# Two denylist keys for one table
# --------------------------------------------------------------------------- #


@pytest.mark.unit
class TestDenylistKeysForOneTable:
    """Keys that differ only in case, quoting or the root catalog name one table: their columns add up."""

    @pytest.mark.parametrize(
        "denylist",
        [
            pytest.param({"Customers": ["email"], "customers": ["ssn"]}, id="case"),
            pytest.param({'"customers"': ["email"], "customers": ["ssn"]}, id="quoting"),
            pytest.param({" customers ": ["email"], "`Customers`": ["ssn"]}, id="spaces-and-backticks"),
            pytest.param({"customers": ["ssn"], "Customers": ["email"]}, id="case-other-order"),
            pytest.param({"CUSTOMERS": ["email"], "Customers": [], "customers": ["ssn"]}, id="an-empty-one-between"),
        ],
    )
    def test_bare_keys(self, denylist):
        profile = {"columnDenylist": denylist}
        assert _reason("SELECT ssn FROM customers", profile) == "Access denied to column(s): customers.ssn"
        assert _reason("SELECT email FROM customers", profile) == "Access denied to column(s): customers.email"
        assert _reason("SELECT name FROM customers", profile) is None

    def test_a_quoted_entry_names_the_table_in_the_allowlist_too(self):
        """One reading of a grant entry for both lists (and for ``tables_visible_to``, which already unquoted)."""
        profile = {"tableAllowlist": ['"Orders"']}
        assert _reason("SELECT id FROM orders", profile) is None
        assert _reason("SELECT id FROM customers", profile) == "Access denied to table(s): customers"

    @pytest.mark.parametrize("entries", [[""], [" "], ['""'], ["[]"], ["orders", " "]])
    def test_an_allowlist_entry_that_names_nothing_allows_nothing(self, entries):
        """A reference that names no database must not match it as its (empty) database-qualified form."""
        profile = {"tableAllowlist": entries}
        assert _reason("SELECT ssn FROM customers", profile) == "Access denied to table(s): customers"
        assert _reason("SELECT s FROM hr.salaries", profile) == "Access denied to table(s): hr.salaries"

    def test_database_qualified_keys(self):
        profile = {
            "columnDenylist": {
                "crm_db.customers": ["email"],
                'AwsDataCatalog."CRM_DB".customers': ["ssn"],
            }
        }
        for column in ("email", "ssn"):
            assert _reason(f"SELECT {column} FROM crm_db.customers", profile) == (
                f"Access denied to column(s): customers.{column}"
            )
        assert _reason("SELECT name FROM crm_db.customers", profile) is None

    def test_two_grants_merged_by_the_role_resolver(self):
        """A group grant and a personal grant that spell the table differently."""
        merged = _restrictive_merge(
            [
                {"resourceId": "ns", "columnDenylist": {"Customers": ["email"]}},
                {"resourceId": "ns", "columnDenylist": {"customers": ["ssn"]}},
            ]
        )
        profile = {"columnDenylist": merged.column_denylist}
        assert _reason("SELECT ssn FROM customers", profile) is not None
        assert _reason("SELECT email FROM customers", profile) is not None
        # The graph path's reader of the same grant agrees.
        assert column_denylist_for("customers", profile) == frozenset({"email", "ssn"})
