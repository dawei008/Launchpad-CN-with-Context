# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""For a restricted caller each CTE is written under a name no stored table has.

A table name that a ``WITH`` of the statement declares is not checked against
the grant. Whether an engine reads the CTE there or the stored table of the same
name is the engine's scope rule; the firewall's rule lists the differences found
so far. Renaming makes the ones not found harmless: an engine that does not bind
a reference to the CTE finds no table at all.

The engines' side is held by ``coa/tests/engines/test_names_an_engine_reads_another_way.py``.
"""

from __future__ import annotations

import re

import pytest
import sqlglot
import sqlglot.errors
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor, RedshiftQueryError
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.engine_text import with_cte_names_of_their_own, write_for_engine
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.registered_relations import RegisteredRelations
from coa_serve.tier2.sql_firewall import SQLFirewall
from sqlglot import exp

from .test_what_runs_is_what_was_judged import lab  # noqa: F401  (fixture)

pytestmark = pytest.mark.unit

NAME = re.compile(r"_coa_cte_\d+_[0-9a-f]{10}")
TABLES = {"tableAllowlist": ["orders", "customers", "products"]}
DIALECTS = ["trino", "postgres", "mysql", "tsql", "redshift"]


def _renamed(sql: str) -> exp.Expression:
    return with_cte_names_of_their_own(sqlglot.parse_one(sql, read="trino"))


def _written(sql: str, dialect: str = "trino", *, judged: bool = True) -> str:
    return write_for_engine(sqlglot.parse_one(sql, read="trino"), dialect, max_rows=10, judged=judged)[0]


class _EveryRelation(RegisteredRelations):
    def match(self, table, comparison):  # noqa: ARG002
        return None, ()


class TestEachCteGetsANameOfItsOwn:
    def test_the_cte_and_what_reads_it_are_renamed_and_the_old_name_stays_as_the_alias(self):
        tree = _renamed("WITH paid AS (SELECT id, amount FROM orders) SELECT paid.id, MAX(paid.amount) FROM paid")

        cte = tree.find(exp.CTE)
        reference = next(table for table in tree.find_all(exp.Table) if table.alias == "paid")
        assert NAME.fullmatch(cte.alias)
        assert reference.name == cte.alias
        # The stored table keeps its name, and the columns their qualifier.
        assert [table.name for table in tree.find_all(exp.Table) if not table.alias] == ["orders"]
        assert {column.table for column in tree.find_all(exp.Column) if column.table} == {"paid"}

    def test_an_alias_the_statement_gave_is_kept(self):
        tree = _renamed("WITH paid AS (SELECT id FROM orders) SELECT p.id FROM paid AS p JOIN paid q ON q.id = p.id")

        assert sorted(table.alias for table in tree.find_all(exp.Table) if NAME.fullmatch(table.name)) == ["p", "q"]

    def test_a_statement_without_a_cte_is_left_as_it_is(self):
        sql = "SELECT c.name FROM customers AS c JOIN orders ON orders.customer_id = c.id"

        assert _renamed(sql).sql(dialect="trino") == sqlglot.parse_one(sql, read="trino").sql(dialect="trino")

    def test_the_same_statement_gets_the_same_names_and_another_statement_others(self):
        sql = "WITH paid AS (SELECT id FROM orders) SELECT id FROM paid"

        assert _written(sql) == _written(sql)
        assert NAME.search(_written(sql)).group() != NAME.search(_written(sql.replace("id", "amount"))).group()

    def test_a_cte_declared_twice_under_one_name_is_two_ctes_and_each_reference_reads_the_nearest(self):
        tree = _renamed(
            "WITH t AS (SELECT id FROM orders) "
            "SELECT * FROM (WITH t AS (SELECT status FROM orders) SELECT t.status FROM t) AS d JOIN t ON 1 = 1"
        )

        outer, inner = (cte.alias for cte in tree.find_all(exp.CTE))
        assert outer != inner
        subquery = tree.find(exp.Subquery)
        assert [table.name for table in subquery.find_all(exp.Table) if table.alias == "t"] == [inner]
        assert [join.this.name for join in tree.args["joins"]] == [outer]

    def test_a_recursive_cte_reads_itself_under_the_new_name_and_keeps_its_column_list(self):
        text = _written(
            "WITH RECURSIVE r (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r", "postgres"
        )

        name = NAME.search(text).group()
        assert text.count(name) == 3
        assert f"{name}(n) AS" in text

    def test_the_body_of_a_cte_named_like_a_stored_table_still_reads_the_stored_table(self):
        """``WITH orders AS (SELECT ... FROM orders)``: inside, the name is the stored table on every engine."""
        text = _written("WITH orders AS (SELECT id FROM orders WHERE status = 'paid') SELECT id FROM orders")

        name = NAME.search(text).group()
        assert (
            text
            == f"WITH {name} AS (SELECT id FROM orders WHERE status = 'paid') SELECT id FROM {name} AS orders LIMIT 10"
        )

    def test_a_name_the_statement_already_holds_is_not_given_to_a_cte(self):
        sql = "WITH paid AS (SELECT id FROM orders) SELECT id FROM paid"
        first = NAME.search(_written(sql)).group()

        # The same statement, but for an alias spelled like the name it would get.
        tree = sqlglot.parse_one(sql, read="trino")
        tree.find(exp.Column).replace(exp.alias_(exp.column("id"), first))
        taken = with_cte_names_of_their_own(tree)

        given = taken.find(exp.CTE).alias
        assert NAME.fullmatch(given) and given != first
        assert sum(1 for node in taken.find_all(exp.Identifier) if node.this == given) == 2

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_the_written_text_holds_nothing_its_tree_does_not_and_the_grant_is_judged_on_it(self, dialect):
        sql = (
            "WITH paid AS (SELECT id, amount FROM orders) "
            "SELECT c.name, paid.amount FROM paid JOIN customers c ON c.id = paid.id"
        )
        text, tree = write_for_engine(sqlglot.parse_one(sql, read="trino"), dialect, max_rows=10, judged=True)

        verdict = SQLFirewall().judge_for_engine(
            tree, text, TABLES, "ns", dialect,
            identifier_comparison=IdentifierComparison.BY_CASE, registered_relations=_EveryRelation(),
        )  # fmt: skip

        assert NAME.search(text)
        assert not verdict.denied, verdict.reason
        assert " paid " not in text.replace("AS paid", "")


class TestOnlyForACallerWhoseGrantIsJudged:
    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_anyone_else_s_statement_keeps_its_names(self, dialect):
        text = _written("WITH paid AS (SELECT id FROM orders) SELECT id FROM paid", dialect, judged=False)

        assert "paid" in text and not NAME.search(text)

    async def test_through_the_service_on_athena_and_on_a_direct_engine(self, lab):  # noqa: F811
        lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["public"])
        for table in ("customers", "orders", "products"):
            lab.approve("ds-pg", "public", table)
        sql = "WITH paid AS (SELECT id FROM orders WHERE status = 'paid') SELECT COUNT(*) AS n FROM paid"

        for source in ("ds-a", "ds-pg"):
            restricted = await lab.service(sql, TABLES, source)
            everyone = await lab.service(sql, {}, source)

            assert restricted.status is SqlExecutionStatus.OK, restricted.reason
            assert everyone.status is SqlExecutionStatus.OK, everyone.reason
        sent = [run["sql"] for run in lab.runs]
        assert [bool(NAME.search(text)) for text in sent] == [True, False, True, False]
        # What the caller is shown stays the statement as asked.
        assert restricted.authorized_sql == everyone.authorized_sql


class TestTheRedshiftDataApiRoute:
    """Its last writing, after the tables got their catalog and database, is the one the grant is judged on."""

    SQL = "WITH paid AS (SELECT id FROM orders) SELECT paid.id FROM paid"

    def test_a_judged_caller_s_cte_is_renamed_and_the_stored_table_qualified(self):
        text, tree = RedshiftDataAPIExecutor._qualified_for_redshift(self.SQL, "sales", judged=True)

        name = NAME.search(text).group()
        assert text == (
            f'WITH {name} AS (SELECT id FROM "awsdatacatalog"."sales"."orders") SELECT paid.id FROM {name} AS paid'
        )
        assert tree.sql(dialect="redshift", identify=False, comments=False) == text

    def test_anyone_else_s_cte_keeps_its_name(self):
        text, _ = RedshiftDataAPIExecutor._qualified_for_redshift(self.SQL, "sales")

        assert text == 'WITH paid AS (SELECT id FROM "awsdatacatalog"."sales"."orders") SELECT paid.id FROM paid'

    def test_a_name_the_engines_read_two_ways_is_refused_there_for_every_caller(self):
        for judged in (False, True):
            with pytest.raises(RedshiftQueryError):
                RedshiftDataAPIExecutor._qualified_for_redshift(
                    READ_TWO_WAYS["an operand with its own WITH"], "sales", judged=judged
                )


# A reference the firewall judges as the stored table although some engine binds it to the CTE.
READ_TWO_WAYS = {
    "an operand with its own WITH": (
        "WITH payroll AS (SELECT id FROM orders) SELECT 1 AS id UNION ALL "
        "(WITH q AS (SELECT 2 AS id) SELECT id FROM payroll)"
    ),
    "another case of the name": "WITH Orders AS (SELECT id FROM customers) SELECT id FROM ORDERS",
    "a later sibling under WITH RECURSIVE": (
        "WITH RECURSIVE first AS (SELECT id FROM later), later AS (SELECT id FROM orders) SELECT id FROM first"
    ),
}


class TestANameTheEnginesReadTwoWays:
    @pytest.mark.parametrize("case", sorted(READ_TWO_WAYS))
    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_the_statement_is_not_written_for_a_judged_caller(self, case, dialect):
        """Renamed, the engines that read the CTE there would read the stored table: another statement."""
        with pytest.raises(sqlglot.errors.UnsupportedError, match="a common table expression on one engine"):
            _written(READ_TWO_WAYS[case], dialect)

    @pytest.mark.parametrize("case", sorted(READ_TWO_WAYS))
    def test_it_is_not_renamed_for_anyone_else(self, case):
        assert not NAME.search(_written(READ_TWO_WAYS[case], "postgres", judged=False))

    @pytest.mark.parametrize(
        ("case", "grant", "kind", "way_out"),
        [
            (
                "an operand with its own WITH",
                {"tableAllowlist": ["orders", "payroll"]},
                "'payroll' is declared outside a branch of UNION, INTERSECT or EXCEPT that has a WITH clause "
                "of its own, and read inside that branch",
                "declare it in the branch's own WITH clause, or move that WITH clause to the top of the statement",
            ),
            (
                "another case of the name",
                {"tableAllowlist": ["orders", "customers"]},
                "'ORDERS' differs from a name of the WITH clause only in capital letters or quotes",
                "spell it exactly as the WITH clause does",
            ),
            (
                "a later sibling under WITH RECURSIVE",
                {"tableAllowlist": ["orders", "later"]},
                "'later' is read by a query of the WITH RECURSIVE clause that stands before its declaration",
                "declare it before the query that reads it",
            ),
        ],
    )
    def test_the_refusal_says_which_kind_of_name_it_is_and_how_to_write_it(self, case, grant, kind, way_out):
        """The stored table of that name is one the caller may read: the refusal says more than "cannot be written"."""
        decision = SQLFirewall().evaluate(READ_TWO_WAYS[case], grant, "ns", registered_relations=_EveryRelation())

        assert decision.denied
        assert decision.reason == (
            "Not available under a table or column restriction: a table name that some database engines read as "
            f"a common table expression and others as a stored table. {kind}: {way_out}"
        )
        assert not SQLFirewall().evaluate(READ_TWO_WAYS[case], None, "ns").denied

    def test_where_the_stored_table_is_not_the_caller_s_to_read_the_refusal_names_that_table(self):
        decision = SQLFirewall().evaluate(
            READ_TWO_WAYS["an operand with its own WITH"], TABLES, "ns", registered_relations=_EveryRelation()
        )

        assert decision.reason == "Access denied to table(s): payroll"

    def test_a_name_no_engine_takes_for_the_cte_is_left_alone(self):
        """A CTE declared after the body that names it, without RECURSIVE: the stored table everywhere."""
        text = _written("WITH first AS (SELECT id FROM later), later AS (SELECT id FROM orders) SELECT id FROM first")

        assert re.search(r"FROM later\)", text)
        assert len(set(NAME.findall(text))) == 2

    def test_the_router_hands_such_a_statement_to_athena_which_refuses_to_write_it(self):
        from coa_serve.clients import composite_executor as router_module

        for engine in ("POSTGRESQL", "MYSQL", "SQLSERVER", "REDSHIFT"):
            with pytest.raises(sqlglot.errors.SqlglotError):
                router_module._write_for_engine(
                    READ_TWO_WAYS["an operand with its own WITH"], get_adapter(engine), max_rows=10, judged=True
                )
