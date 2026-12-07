# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Two kinds of name an engine reads another way than the firewall's tree shows.

* SQL Server reads the bare words ``IDENTITYCOL`` and ``ROWGUIDCOL`` as the table's
  identity column and its row-GUID column; MySQL reads ``_rowid`` as an integer
  primary key; Athena's lake tables answer ``"$path"`` with the partition values.
  A grant that denies that column is asked about each of these names.
* MySQL (8.4) does not show the CTEs declared outside to an operand of a set
  operation that has a ``WITH`` of its own: a name in it is the stored table.
  Taken for the CTE, the table allowlist, the column denylist and the registered
  relations would be judged on a relation the engine does not read.

The engines' side of both is held by ``coa/tests/engines/test_names_an_engine_reads_another_way.py``.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.tier2.table_qualifier import QualificationError, qualifier_tables, real_tables, resolves_to_cte
from sqlglot import exp

pytestmark = pytest.mark.unit

NS = "ns"
DENIED = {"columnDenylist": {"accounts": ["acct_no"]}}


def _decide(sql: str, grant: dict | None, dialect: str = "trino"):
    return SQLFirewall().evaluate(sql, grant, NS, dialect=dialect)


# ── a word that stands for a column of the table ────────────────────────────

BY_ANOTHER_NAME = [
    "SELECT IDENTITYCOL FROM accounts",
    "SELECT identitycol FROM accounts",
    "SELECT IdentityCol AS n FROM accounts",
    "SELECT owner, a.identitycol AS n FROM accounts a ORDER BY owner",
    "SELECT MAX(IDENTITYCOL) AS m FROM accounts",
    "SELECT owner FROM accounts WHERE IDENTITYCOL = 7770002",
    "SELECT owner FROM accounts ORDER BY IDENTITYCOL",
    "SELECT owner FROM accounts GROUP BY owner HAVING MIN(identitycol) > 1",
    'SELECT "IDENTITYCOL" FROM accounts',
    "SELECT owner, ROWGUIDCOL AS g FROM accounts ORDER BY owner",
    "SELECT rowguidcol FROM accounts",
    "SELECT CAST(a.RowGuidCol AS VARCHAR) FROM accounts a",
    'SELECT "$identity" FROM accounts',
    'SELECT "$rowguid" FROM accounts',
    "SELECT _rowid FROM accounts",
    'SELECT "$path" FROM accounts',
    "SELECT owner FROM accounts WHERE \"$partition\" LIKE '%7770001%'",
    "SELECT o.id FROM orders o JOIN accounts a ON a.identitycol = o.id",
]


class TestAWordThatStandsForAColumn:
    @pytest.mark.parametrize("sql", BY_ANOTHER_NAME)
    def test_beside_a_table_with_denied_columns_it_is_refused(self, sql):
        decision = _decide(sql, DENIED)

        assert decision.denied, sql
        assert "is a column the engine adds to 'accounts'" in str(decision.reason)
        assert "may hold values of its restricted columns" in str(decision.reason)

    @pytest.mark.parametrize("dialect", ["trino", "tsql", "mysql", "postgres", "redshift"])
    def test_in_the_reading_of_every_engine(self, dialect):
        for sql in ("SELECT IDENTITYCOL FROM accounts", "SELECT a.rowguidcol FROM accounts a"):
            assert _decide(sql, DENIED, dialect).denied, (dialect, sql)

    @pytest.mark.parametrize(
        "grant",
        [
            None,
            {},
            {"tableAllowlist": ["accounts", "orders"]},
            # The denied column is another table's: this table's identity is not withheld.
            {"columnDenylist": {"customers": ["ssn"]}},
            # An entry without a column withholds nothing of the table.
            {"columnDenylist": {"accounts": []}},
        ],
    )
    @pytest.mark.parametrize("sql", BY_ANOTHER_NAME[:3] + BY_ANOTHER_NAME[9:11] + BY_ANOTHER_NAME[14:16])
    def test_without_a_denied_column_on_the_table_nothing_changes(self, grant, sql):
        assert not _decide(sql, grant).denied, (grant, sql)

    def test_the_table_s_own_columns_are_read_and_the_denied_one_refused(self):
        assert not _decide("SELECT owner, balance FROM accounts", DENIED).denied
        assert _decide("SELECT acct_no FROM accounts", DENIED).reason == "Access denied to column(s): accounts.acct_no"


# ── an operand of a set operation with a WITH of its own ────────────────────

# The CTE reads a stored table, so each statement is a data query; ``payroll`` itself is on no list.
OUTER = "WITH payroll AS (SELECT id, amount AS salary FROM orders)"
OPERAND = "(WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll)"
SHADOW = "WITH customers AS (SELECT status AS ssn FROM orders)"
ITS_OWN = "(WITH payroll AS (SELECT amount AS salary FROM orders) SELECT salary FROM payroll)"

# The name ``payroll`` inside the operand: MySQL 8.4 reads the stored table in every one of these.
READ_AS_THE_STORED_TABLE = [
    f"{OUTER} SELECT 1 AS salary UNION ALL {OPERAND}",
    f"{OUTER} SELECT 1 AS salary UNION {OPERAND}",
    f"{OUTER} SELECT 1 AS salary INTERSECT {OPERAND}",
    f"{OUTER} SELECT 1 AS salary EXCEPT {OPERAND}",
    f"{OUTER} {OPERAND} UNION ALL SELECT 1 AS salary",
    f"{OUTER} SELECT 1 AS salary UNION ALL ({OPERAND})",
    f"WITH RECURSIVE payroll AS (SELECT id, amount AS salary FROM orders) SELECT 1 AS salary UNION ALL {OPERAND}",
    f"{OUTER} SELECT * FROM (SELECT 1 AS salary UNION ALL {OPERAND}) AS t",
    f"{OUTER} SELECT 1 AS salary UNION ALL {OPERAND} UNION ALL SELECT 3",
    f"{OUTER} SELECT 1 AS salary UNION ALL "
    "(WITH q AS (SELECT 2 AS id) SELECT id FROM q WHERE id IN (SELECT salary FROM payroll))",
    f"{OUTER} SELECT 1 AS salary UNION ALL "
    "(WITH q AS (SELECT 2 AS id) SELECT q.id FROM q JOIN payroll ON payroll.id = q.id)",
    f"{OUTER}, other AS (SELECT 1 AS salary UNION ALL {OPERAND}) SELECT salary FROM other",
]

# Read as the CTE by MySQL 8.4, PostgreSQL 17 and the firewall alike.
READ_AS_THE_CTE = [
    f"{OUTER} SELECT salary FROM payroll",
    f"{OUTER} SELECT 1 AS salary UNION ALL (SELECT salary FROM payroll)",
    f"{OUTER} SELECT 1 AS salary UNION ALL SELECT salary FROM payroll",
    f"{OUTER} SELECT * FROM (WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll) AS t",
    f"{OUTER} SELECT (WITH q AS (SELECT 2 AS id) SELECT MAX(salary) FROM payroll) AS top",
    f"{OUTER} SELECT 1 AS salary WHERE 1 IN (WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll)",
    f"{OUTER}, other AS (WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll) SELECT salary FROM other",
    # The operand's own WITH declares the name: it is that CTE on every engine.
    f"SELECT 1 AS salary UNION ALL {ITS_OWN}",
    f"{OUTER} SELECT 1 AS salary UNION ALL {ITS_OWN}",
]


def _the_reference(sql: str) -> exp.Table:
    """The last table named ``payroll`` in ``sql``: the one inside the operand, or the only one."""
    named = [table for table in sqlglot.parse_one(sql, read="trino").find_all(exp.Table) if table.name == "payroll"]
    return named[-1]


class TestAnOperandWithAWithOfItsOwn:
    @pytest.mark.parametrize("sql", READ_AS_THE_STORED_TABLE)
    def test_a_name_in_it_is_the_stored_table(self, sql):
        reference = _the_reference(sql)

        assert not resolves_to_cte(reference)
        # PostgreSQL does read the CTE there: the two readings differ, and both are known.
        assert resolves_to_cte(reference, on_any_engine=True)
        assert "payroll" in [table.name for table in real_tables(sqlglot.parse_one(sql, read="trino"))]

    @pytest.mark.parametrize("sql", READ_AS_THE_CTE)
    def test_elsewhere_the_name_is_the_cte(self, sql):
        assert resolves_to_cte(_the_reference(sql))
        assert {table.name for table in real_tables(sqlglot.parse_one(sql, read="trino"))} == {"orders"}

    @pytest.mark.parametrize("sql", READ_AS_THE_STORED_TABLE)
    def test_a_table_outside_the_allowlist_is_refused(self, sql):
        decision = _decide(sql, {"tableAllowlist": ["orders", "customers", "products"]})

        assert decision.denied
        assert "payroll" in str(decision.reason)

    @pytest.mark.parametrize("sql", READ_AS_THE_CTE)
    def test_a_cte_is_no_table_of_the_allowlist(self, sql):
        assert not _decide(sql, {"tableAllowlist": ["orders"]}).denied

    @pytest.mark.parametrize(
        "sql",
        [
            f"{SHADOW} SELECT ssn FROM customers UNION ALL (WITH q AS (SELECT 2 AS id) SELECT ssn FROM customers)",
            f"{SHADOW} (WITH q AS (SELECT 2 AS id) SELECT c.ssn FROM customers c) UNION ALL SELECT ssn FROM customers",
            f"{SHADOW} SELECT ssn FROM customers EXCEPT (WITH q AS (SELECT 2 AS id) SELECT MAX(ssn) FROM customers)",
        ],
    )
    def test_a_denied_column_of_the_stored_table_is_refused(self, sql):
        decision = _decide(sql, {"columnDenylist": {"customers": ["ssn"]}})

        assert decision.denied
        assert decision.reason == "Access denied to column(s): customers.ssn"

    def test_the_same_statement_without_the_operand_s_with_reads_the_cte(self):
        sql = f"{SHADOW} SELECT ssn FROM customers UNION ALL (SELECT ssn FROM customers)"

        assert not _decide(sql, {"columnDenylist": {"customers": ["ssn"]}}).denied

    @pytest.mark.parametrize("sql", READ_AS_THE_STORED_TABLE[:4])
    def test_a_caller_without_a_restriction_is_not_refused(self, sql):
        assert not _decide(sql, None).denied

    @pytest.mark.parametrize("sql", READ_AS_THE_STORED_TABLE)
    def test_a_rewrite_that_names_tables_refuses_what_the_engines_read_two_ways(self, sql):
        """Giving the name a catalog and a schema would pick one reading; leaving it would pick the other."""
        with pytest.raises(QualificationError, match="a branch of a set operation that has a WITH of its own"):
            qualifier_tables(sqlglot.parse_one(sql, read="trino"))
