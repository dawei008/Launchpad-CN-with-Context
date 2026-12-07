# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The repair of a table alias that is also an output column, and where it is made.

``ONTOP_SQL`` is a statement Ontop generates for a question about the largest
orders. Athena refuses it with ``TYPE_MISMATCH: line 1:285: Expression V1 is
not of type ROW``. ``WRITER_SQL`` is the same collision as an SQL writer would
produce it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlglot
from coa_serve.clients.base import QueryResult
from coa_serve.clients.vkg import VKGClient, VKGResult
from coa_serve.models import InvokeRequest
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2 import sql_firewall
from coa_serve.tier2.alias_collision import disambiguate_table_aliases
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.ontop.vkg_translator import VKGTranslator
from coa_serve.tier2.sql_firewall import SQLFirewall, StatementRefusal, UnsafeSQLError, statement_refusal

from .test_nl_to_sql_strategy import _make_context, _make_exec_result, _make_nl_to_sql_result, _vote_context
from .test_orchestrator import _make_orchestrator

ONTOP_SQL = (
    'SELECT V1."order_id" AS "order_id1m11", V1."order_ts" AS "order_ts1m16", '
    'CAST(V1."total_amount" AS DOUBLE) AS "v1" FROM "orders" AS V1 '
    'WHERE V1."total_amount" IS NOT NULL '
    'ORDER BY CAST(V1."total_amount" AS DOUBLE) DESC LIMIT 10'
)
WRITER_SQL = "SELECT o.region, SUM(o.total) AS o FROM orders o GROUP BY o.region ORDER BY SUM(o.total) DESC"
WRITER_SQL_2 = "SELECT o.region, COUNT(*) AS o FROM orders o GROUP BY o.region ORDER BY o.region"
# Sorted by the output column first, then by a column of the table: the bare name is the output column.
WRITER_SQL_3 = "SELECT o.region, SUM(o.total) AS o FROM orders o GROUP BY o.region ORDER BY o DESC, o.region"
ONTOP_SQL_2 = (
    'SELECT V1."name" AS "name1m2", COUNT(*) AS "v1" FROM "people" AS V1 '
    'GROUP BY V1."name" ORDER BY "v1" DESC, V1."name"'
)


def _repair(sql: str, dialect: str = "trino") -> str:
    """``sql`` as the repair leaves it: rewritten, or as written when there is nothing to repair."""
    return disambiguate_table_aliases(sqlglot.parse_one(sql, read=dialect), dialect) or sql


def _relation_names(sql: str) -> set[str]:
    """Every name a relation is declared under in ``sql``, lower-cased."""
    parsed = sqlglot.parse_one(sql, read="trino")
    names = {alias.name.lower() for alias in parsed.find_all(sqlglot.exp.TableAlias)}
    return names | {table.name.lower() for table in parsed.find_all(sqlglot.exp.Table)}


@pytest.mark.unit
class TestTableAliasDisambiguation:
    def test_renames_the_table_alias_that_collides_with_a_projection_alias(self):
        result = _repair(ONTOP_SQL)
        # The projection alias must survive: callers bind result columns by name,
        # so renaming that side instead would break them.
        assert '"v1"' in result
        # No bare V1 qualifier may remain in any case, or ORDER BY still resolves
        # it to the projection alias.
        assert "V1." not in result

    def test_keeps_every_column_bound_to_its_renamed_table(self):
        result = _repair(ONTOP_SQL)
        # Every reference must move together; a partial rename yields "column
        # cannot be resolved" rather than a clean failure. Asserted as a count
        # conservation rather than a literal, so the test states the invariant
        # instead of restating the fixture.
        qualified_before = ONTOP_SQL.count("V1.")
        assert result.count("V1_t.") == qualified_before
        assert result.lower().count("total_amount") == ONTOP_SQL.lower().count("total_amount")
        assert "order_id" in result and "order_ts" in result

    def test_the_parsed_statement_given_is_not_changed(self):
        parsed = sqlglot.parse_one(ONTOP_SQL, read="trino")
        before = parsed.sql(dialect="trino")
        assert disambiguate_table_aliases(parsed, "trino") != before
        assert parsed.sql(dialect="trino") == before

    def test_no_collision_is_nothing_to_repair(self):
        # V1 vs v0 — the numbers do not meet, so nothing needs repairing.
        parsed = sqlglot.parse_one('SELECT V1."amount" AS "v0" FROM "orders" AS V1 ORDER BY V1."amount" DESC')
        assert disambiguate_table_aliases(parsed, "trino") is None

    def test_collision_is_detected_across_case(self):
        # Trino folds identifiers regardless of quoting, so "V1" and "v1" are one
        # name to it even though they differ as Python strings.
        sql = 'SELECT CAST(v1."amount" AS DOUBLE) AS "V1" FROM "orders" AS v1 ORDER BY v1."amount"'
        assert 'FROM "orders" AS v1_t ORDER BY v1_t."amount"' in _repair(sql)

    def test_an_unaliased_column_named_like_the_alias_is_an_output_column_too(self):
        sql = "SELECT o.o, o.id FROM orders o ORDER BY o.id"
        assert _repair(sql) == "SELECT o_t.o, o_t.id FROM orders AS o_t ORDER BY o_t.id"

    @pytest.mark.parametrize(
        ("sql", "repaired"),
        [
            (
                WRITER_SQL_3,
                "SELECT o_t.region, SUM(o_t.total) AS o FROM orders AS o_t GROUP BY o_t.region "
                "ORDER BY o DESC, o_t.region",
            ),
            (
                ONTOP_SQL_2,
                'SELECT V1_t."name" AS "name1m2", COUNT(*) AS "v1" FROM "people" AS V1_t '
                'GROUP BY V1_t."name" ORDER BY "v1" DESC, V1_t."name"',
            ),
            (
                "SELECT o.region, SUM(o.total) AS o FROM orders o GROUP BY o.region "
                "ORDER BY o.region, O DESC NULLS FIRST",
                "SELECT o_t.region, SUM(o_t.total) AS o FROM orders AS o_t GROUP BY o_t.region "
                "ORDER BY o_t.region, O DESC NULLS FIRST",
            ),
        ],
        ids=["writer", "ontop", "other-case-and-nulls-first"],
    )
    def test_a_sort_key_that_is_the_output_column_itself_is_kept_and_the_table_alias_renamed(self, sql, repaired):
        # A sort key that is one bare name is the output column of that name on every
        # engine, whatever the table is called: the rename leaves it alone.
        assert _repair(sql) == repaired

    def test_a_table_aliased_with_its_own_name_is_renamed(self):
        sql = (
            "SELECT orders.region, COUNT(*) AS orders FROM orders AS orders "
            "GROUP BY orders.region ORDER BY orders.region"
        )
        assert "FROM orders AS orders_t GROUP BY orders_t.region ORDER BY orders_t.region" in _repair(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            # A table already aliased V1_t.
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1", V1_t."x" AS "c" '
            'FROM "orders" AS V1 JOIN "other" AS V1_t ON V1."id" = V1_t."id" ORDER BY V1."amount"',
            # A derived table and a stored table of the names it would try next.
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1", d."x" AS "c" '
            'FROM "orders" AS V1 JOIN (SELECT 1 AS "x") AS V1_t ON TRUE JOIN v1_t1 AS d ON TRUE ORDER BY V1."amount"',
            # A column of that name, which the new alias would otherwise capture as a qualifier.
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1", v1_t.city AS "c" FROM "orders" AS V1 ORDER BY V1."amount"',
        ],
    )
    def test_the_new_alias_is_no_name_the_statement_already_uses(self, sql):
        before = sqlglot.parse_one(sql, read="trino")
        used = {identifier.name.lower() for identifier in before.find_all(sqlglot.exp.Identifier)}
        added = _relation_names(_repair(sql)) - _relation_names(sql)
        assert len(added) == 1
        assert not added & used

    def test_multiple_colliding_aliases_are_each_renamed(self):
        sql = (
            'SELECT CAST(V1."a" AS DOUBLE) AS "v1", CAST(V2."b" AS DOUBLE) AS "v2" '
            'FROM "x" AS V1 JOIN "y" AS V2 ON V1."id" = V2."id" ORDER BY V1."a", V2."b"'
        )
        result = _repair(sql)
        assert "V1." not in result
        assert "V2." not in result

    def test_a_column_list_on_the_alias_is_kept(self):
        sql = 'SELECT CAST(V1.a AS DOUBLE) AS "v1" FROM "x" AS V1(a, b) ORDER BY V1.a'
        assert 'FROM "x" AS V1_t(a, b)' in _repair(sql)

    def test_a_field_read_through_the_alias_is_requalified(self):
        sql = "SELECT V1.pii.ssn AS x, CAST(V1.a AS DOUBLE) AS v1 FROM t V1 ORDER BY V1.addr.city"
        assert _repair(sql) == (
            "SELECT V1_t.pii.ssn AS x, CAST(V1_t.a AS DOUBLE) AS v1 FROM t AS V1_t ORDER BY V1_t.addr.city"
        )

    def test_a_correlated_subquery_is_requalified(self):
        sql = (
            "SELECT V1.id AS v1 FROM customers V1 "
            "WHERE EXISTS (SELECT 1 FROM orders b WHERE b.customer_id = V1.id) ORDER BY V1.id"
        )
        assert "WHERE b.customer_id = V1_t.id" in _repair(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            # A derived table beside the table does not see it: pii.x there is something else.
            "SELECT pii.id AS PII, d.s FROM orders pii CROSS JOIN (SELECT pii.x AS s FROM customers) d ORDER BY pii.id",
            # Nor does a CTE body see the query it belongs to.
            "WITH w AS (SELECT pii.x AS s FROM customers) SELECT pii.id AS PII FROM orders pii ORDER BY pii.id",
        ],
    )
    def test_a_column_that_cannot_see_the_table_is_left_alone(self, sql):
        result = _repair(sql)
        assert "FROM orders AS pii_t" in result and "ORDER BY pii_t.id" in result
        assert "SELECT pii.x AS s FROM customers" in result

    @pytest.mark.parametrize(
        "sql",
        [
            # Not sorted by a column of the table: Trino runs these as written.
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1" FROM "orders" AS V1 WHERE V1."amount" > 0',
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1" FROM "orders" AS V1 ORDER BY 1',
            'SELECT SUM(V1."amount") OVER (ORDER BY V1."ts") AS "v1" FROM "orders" AS V1',
            "SELECT ARRAY_AGG(o.id ORDER BY o.ts) AS o FROM orders o",
            # The output column of that name belongs to another query level.
            "SELECT V1.id FROM (SELECT 1 AS v1) d CROSS JOIN orders V1 ORDER BY V1.id",
            "SELECT (SELECT 1 AS v1) AS n, V1.id FROM orders V1 ORDER BY V1.id",
            # The name is also used bare: a whole-row reference where the engine has them,
            # which renaming the alias would turn into a column.
            "SELECT c, c.id FROM customers c ORDER BY c.id",
            "SELECT to_json(c) AS c, c.id FROM customers c ORDER BY c.id",
            "SELECT c.id AS c FROM customers c WHERE c IS NOT NULL ORDER BY c.id",
            # Bare inside a sort expression: PostgreSQL reads an output column only where the
            # name is the whole sort key, so there the name is the table's row.
            "SELECT o.region, SUM(o.total) AS o FROM orders o GROUP BY o.region ORDER BY o + 1, o.region",
            "SELECT o.region, COUNT(*) AS o FROM orders o GROUP BY o.region ORDER BY to_json(o), o.region",
            # The whole sort key and one more bare use.
            "SELECT o.region, SUM(o.total) AS o FROM orders o WHERE o IS NOT NULL GROUP BY o.region "
            "ORDER BY o, o.region",
            # A sort key of another query, where the name is no output column.
            "SELECT o.region, COUNT(*) AS o FROM orders o WHERE o.id IN (SELECT t.id FROM t ORDER BY o) "
            "GROUP BY o.region ORDER BY o.region",
            # A sort key written with the alias is no bare use of the name: the bare use is in WHERE.
            "SELECT o.o AS o FROM t o WHERE o IS NOT NULL ORDER BY o.o",
            # A sort key inside a window or an aggregate, where output columns are not in scope.
            "SELECT o.region, ROW_NUMBER() OVER (ORDER BY o) AS o FROM orders o ORDER BY o.region",
            # The name is also a schema a table is read from: v1.tbl.col is a column of that table.
            "SELECT CAST(V1.a AS DOUBLE) AS v1, v1.tbl.col AS c FROM t V1 JOIN v1.tbl ON TRUE ORDER BY V1.a",
        ],
    )
    def test_a_statement_outside_the_repairs_limits_is_left_as_written(self, sql):
        assert disambiguate_table_aliases(sqlglot.parse_one(sql, read="trino"), "trino") is None

    # The rename requalifies the columns written with the old alias. When another
    # relation is declared under that name, some of those columns belong to it:
    # each statement below reads ``ssn`` from a row of constants, and requalifying
    # it would read ``customers.ssn`` instead.
    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param(
                "SELECT (SELECT v1.ssn FROM (SELECT 'x' AS ssn) v1) AS v1, V1.id FROM customers V1 ORDER BY V1.id",
                id="derived-table-in-a-scalar-subquery",
            ),
            pytest.param(
                "SELECT V1.id AS v1 FROM customers V1 "
                "WHERE EXISTS (SELECT 1 FROM (SELECT '1' AS ssn) v1 WHERE v1.ssn LIKE '1%') ORDER BY V1.id",
                id="derived-table-in-exists",
            ),
            pytest.param(
                "WITH v1 AS (SELECT 'x' AS ssn) SELECT V1.id AS v1, (SELECT v1.ssn FROM v1) AS s FROM customers V1 "
                "ORDER BY V1.id",
                id="cte",
            ),
            pytest.param(
                "SELECT V1.id AS v1, (SELECT V1.ssn FROM constants V1) AS s FROM customers V1 ORDER BY V1.id",
                id="second-table-with-the-alias",
            ),
            pytest.param(
                "SELECT V1.id AS v1, (SELECT v1.ssn FROM v1) AS s FROM customers V1 ORDER BY V1.id",
                id="table-of-that-name-without-an-alias",
            ),
        ],
    )
    def test_an_alias_another_relation_shares_is_left_alone(self, sql):
        assert disambiguate_table_aliases(sqlglot.parse_one(sql, read="trino"), "trino") is None

    def test_the_statement_is_written_in_the_dialect_given(self):
        sql = "SELECT CAST(`V1`.`a` AS CHAR) AS v1 FROM `x` AS `V1` ORDER BY `V1`.`a`"
        assert "FROM `x` AS V1_t ORDER BY V1_t.`a`" in _repair(sql, "mysql")


def _evaluate(sql: str, profile: dict | None = None, dialect: str = "trino"):
    return SQLFirewall(NullCedarAuthorizer()).evaluate(sql, profile or {}, namespace="ns", dialect=dialect)


@pytest.mark.unit
class TestTheFirewallChecksWhatRuns:
    """``evaluate`` repairs a statement it allows, checks the repaired text too, and returns that text."""

    @pytest.mark.parametrize("sql", [ONTOP_SQL, WRITER_SQL, WRITER_SQL_2, WRITER_SQL_3, ONTOP_SQL_2])
    def test_the_authorized_statement_is_the_repaired_one(self, sql):
        assert _repair(sql) != sql
        result = _evaluate(sql, {"tableAllowlist": ["orders", "people"]})
        assert not result.denied
        assert result.authorized_sql == _repair(sql)

    def test_a_statement_without_a_collision_comes_back_as_written(self):
        sql = "select  o.id  ,o.total as amount from orders o -- as asked\norder by o.total desc"
        assert _evaluate(sql).authorized_sql == sql

    def test_the_repair_is_made_in_the_dialect_being_authorized(self):
        sql = "SELECT CAST(`V1`.`a` AS CHAR) AS v1 FROM `x` AS `V1` ORDER BY `V1`.`a`"
        assert _evaluate(sql, dialect="mysql").authorized_sql == _repair(sql, "mysql") != sql

    # Writing a statement back out turns what the parser misread into what it read. A statement
    # refused as written must stay refused, whatever the repaired text would look like.
    @pytest.mark.parametrize(
        "profile",
        [{"tableAllowlist": ["t"]}, {"columnDenylist": {"customers": ["ssn"]}}, {}],
        ids=["allowlist", "denylist", "no-restriction"],
    )
    @pytest.mark.parametrize(
        "body",
        [
            "FROM t V1 WHERE V1.a IN ((TABLE customers))",
            "FROM t V1 WHERE EXISTS ((TABLE customers))",
            "FROM t V1 CROSS JOIN (TABLE customers) c",
        ],
    )
    def test_a_statement_refused_as_written_is_not_repaired_into_one_that_passes(self, body, profile):
        result = _evaluate(f"SELECT CAST(V1.a AS DOUBLE) AS v1 {body} ORDER BY V1.a", profile)
        assert result.denied
        assert result.reason == "Query could not be parsed for authorization"

    def test_a_cte_refused_as_written_is_not_repaired_into_one_that_passes(self):
        sql = "WITH x AS (TABLE customers) SELECT CAST(V1.a AS DOUBLE) AS v1 FROM t V1 CROSS JOIN x ORDER BY V1.a"
        assert _evaluate(sql, {"tableAllowlist": ["t"]}).reason == "Query could not be parsed for authorization"

    def test_an_executable_comment_is_refused_before_any_rewrite(self):
        sql = "SELECT CAST(V1.a AS CHAR) AS v1 FROM t V1 /*!50000 UNION SELECT ssn FROM customers */ ORDER BY V1.a"
        with pytest.raises(UnsafeSQLError, match="MySQL executable comments"):
            _evaluate(sql, dialect="mysql")

    @pytest.mark.parametrize(
        ("sql", "denylist", "reason"),
        [
            # Denied as written: a field of column pii, read where alias pii is not in scope.
            (
                "SELECT pii.id AS PII, d.s FROM orders pii CROSS JOIN (SELECT pii.x AS s FROM customers) d "
                "ORDER BY pii.id",
                {"customers": ["pii"]},
                "Access denied to column(s): customers.pii",
            ),
            # Denied as written: the alias used as a value is the whole row.
            (
                "SELECT to_json(c) AS j, c.id AS c FROM customers c ORDER BY c.id",
                {"customers": ["ssn"]},
                "Access denied: whole-row reference may expose restricted columns of 'customers'",
            ),
            # Denied as written: the bare sort key is read as the row of the table aliased o,
            # whatever the repair would make of it.
            (
                WRITER_SQL_3,
                {"orders": ["cost"]},
                "Access denied: whole-row reference may expose restricted columns of 'orders'",
            ),
            # Denied as written and as repaired.
            (
                "SELECT CAST(V1.ssn AS VARCHAR) AS v1 FROM customers V1 ORDER BY V1.ssn",
                {"customers": ["ssn"]},
                "Access denied to column(s): customers.ssn",
            ),
        ],
    )
    def test_a_denial_of_the_statement_as_written_stands(self, sql, denylist, reason):
        assert _evaluate(sql, {"columnDenylist": denylist}).reason == reason

    def test_both_the_statement_as_written_and_the_repaired_one_are_put_to_the_policy(self):
        class Recording(NullCedarAuthorizer):
            asked = 0

            def authorize(self, *, namespace, profile, tables):
                self.asked += 1
                return super().authorize(namespace=namespace, profile=profile, tables=tables)

        for sql, passes in [(WRITER_SQL, 2), ("SELECT o.total FROM orders o ORDER BY o.total", 1)]:
            cedar = Recording()
            assert not SQLFirewall(cedar).evaluate(sql, {}, namespace="ns").denied
            assert cedar.asked == passes

    def test_a_denial_of_the_repaired_statement_stands(self):
        """A grant that denies a column named like the new alias: the name is read as a column too."""
        result = _evaluate(WRITER_SQL, {"columnDenylist": {"orders": ["o_t"]}})
        assert result.denied
        assert result.reason == "Access denied to column(s): orders.o_t"


@pytest.mark.unit
class TestTheRepairedStatementIsCheckedLikeAnyOther:
    """What the repair hands back is a statement nobody has checked: it gets every check, not only the grant's."""

    def test_a_repaired_statement_that_only_returns_its_own_text_is_refused(self):
        sql = "SELECT 'customer_id' AS v1 FROM orders V1 ORDER BY V1.a"
        assert _repair(sql) != sql
        result = _evaluate(sql, {"tableAllowlist": ["orders"]})
        assert result.denied
        assert statement_refusal(result) is StatementRefusal.CONSTANT_PROJECTION

    def test_a_source_viewer_gets_that_statement_repaired(self):
        sql = "SELECT 'customer_id' AS v1 FROM orders V1 ORDER BY V1.a"

        class SourceViewer(NullCedarAuthorizer):
            def can_view_source(self, *, namespace, profile):
                return True

        result = SQLFirewall(SourceViewer()).evaluate(sql, {}, namespace="ns")
        assert result.authorized_sql == _repair(sql)

    # The rewrite is driven here to texts it does not produce today. Whatever it
    # returns is the statement that would run, so the firewall treats it as it
    # treats a statement from a caller.
    @pytest.mark.parametrize(
        "rewritten",
        [
            "DELETE FROM orders",
            "SELECT o_t.total FROM orders AS o_t; DROP TABLE orders",
            "SELECT pg_read_file('/etc/passwd') AS o FROM orders AS o_t ORDER BY o_t.region",
            "WITH gone AS (DELETE FROM orders RETURNING id) SELECT id FROM gone",
        ],
        ids=["statement-type", "second-statement", "blocked-function", "data-modifying-cte"],
    )
    def test_a_rewrite_that_is_not_a_safe_statement_is_refused(self, monkeypatch, rewritten):
        monkeypatch.setattr(sql_firewall, "disambiguate_table_aliases", lambda parsed, dialect: rewritten)
        with pytest.raises(UnsafeSQLError):
            _evaluate(WRITER_SQL)

    def test_a_rewrite_the_grant_denies_is_refused(self, monkeypatch):
        rewritten = "SELECT o_t.region, c.ssn AS o FROM orders AS o_t JOIN customers AS c ON TRUE ORDER BY o_t.region"
        monkeypatch.setattr(sql_firewall, "disambiguate_table_aliases", lambda parsed, dialect: rewritten)
        assert _evaluate(WRITER_SQL, {"tableAllowlist": ["orders"]}).reason == "Access denied to table(s): customers"
        assert (
            _evaluate(WRITER_SQL, {"columnDenylist": {"customers": ["ssn"]}}).reason
            == "Access denied to column(s): customers.ssn"
        )

    def test_a_rewrite_that_only_returns_its_own_text_is_refused(self, monkeypatch):
        rewritten = "SELECT 'customer_id' AS o FROM orders AS o_t ORDER BY o_t.region"
        monkeypatch.setattr(sql_firewall, "disambiguate_table_aliases", lambda parsed, dialect: rewritten)
        assert statement_refusal(_evaluate(WRITER_SQL)) is StatementRefusal.CONSTANT_PROJECTION


def _firewall() -> MagicMock:
    """The real firewall, wrapped so a test can read what it was asked."""
    return MagicMock(wraps=SQLFirewall(NullCedarAuthorizer()))


def _executor() -> AsyncMock:
    executor = AsyncMock()
    executor.execute.return_value = QueryResult(rows=[{"n": 1}], columns=["n"], row_count=1, truncated=False)
    return executor


@pytest.mark.unit
class TestEveryPathRunsTheRepairedStatement:
    """Each path that executes SQL hands its statement to the firewall and runs what comes back.

    So a collision is repaired on every one of them, and none of them renames
    anything after authorization.
    """

    async def test_ontop(self):
        vkg_client = AsyncMock(spec=VKGClient)
        vkg_client.translate.return_value = VKGResult(sql=ONTOP_SQL, dialect="trino", ontology_version="v1")
        firewall, executor = _firewall(), _executor()
        translator = VKGTranslator(
            vkg_endpoint="http://vkg.test.local:8080", firewall=firewall, query_executor=executor
        )
        translator._clients["demo"] = vkg_client

        result = await translator.resolve("SELECT ?s WHERE { ?s ?p ?o }", namespace="demo")

        assert result.error is None
        assert firewall.evaluate.call_args.args[0] == ONTOP_SQL
        assert executor.execute.call_args.args[0] == _repair(ONTOP_SQL)
        assert result.executed_sql == _repair(ONTOP_SQL)

    async def test_nl_to_sql(self):
        sql_generator = AsyncMock()
        sql_generator.generate.return_value = _make_nl_to_sql_result(sql=WRITER_SQL)
        executor = AsyncMock()
        executor.execute.return_value = _make_exec_result()
        strategy = NLtoSQLStrategy(
            sql_generator=sql_generator, firewall=_firewall(), query_executor=executor, oss_ontology_index="test-index"
        )

        result = await strategy.resolve("Which region sold most?", "ns", _make_context())

        assert result is not None
        assert executor.execute.call_args.args[0] == _repair(WRITER_SQL)

    async def test_nl_to_sql_vote(self, monkeypatch):
        monkeypatch.delenv("SERVE_NL2SQL_VOTE_K", raising=False)
        sql_generator = AsyncMock()
        sql_generator.generate.return_value = _make_nl_to_sql_result(sql=WRITER_SQL, confidence=0.9)
        sql_generator.generate_from_context.side_effect = [(WRITER_SQL_2, 0.8)]
        executor = AsyncMock()
        executor.execute.return_value = _make_exec_result()
        strategy = NLtoSQLStrategy(
            sql_generator=sql_generator, firewall=_firewall(), query_executor=executor, oss_ontology_index="test-index"
        )

        result = await strategy.resolve("Which region sold most?", "ns", _vote_context(2))

        assert result is not None
        executed = {call.args[0] for call in executor.execute.call_args_list}
        assert executed == {_repair(WRITER_SQL), _repair(WRITER_SQL_2)}

    async def test_the_sql_agent_and_the_structured_tool(self):
        """Both execute through ``SqlExecutionService``."""
        executor = _executor()
        outcome = await SqlExecutionService(_firewall(), executor).execute(WRITER_SQL, namespace="ns", profile={})

        assert outcome.status is SqlExecutionStatus.OK
        assert executor.execute.call_args.args[0] == _repair(WRITER_SQL)
        assert outcome.authorized_sql == _repair(WRITER_SQL)

    async def test_tier_1_metric_sql(self):
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True, metric_name="revenue", sql_template=WRITER_SQL, columns=["region", "o"], data_source_id="ds-1"
        )
        orch._firewall = _firewall()

        response = await orch.resolve(InvokeRequest(query="What is revenue?", namespace="demo", profile={}))

        assert response.result.tier == 1
        assert orch._query_executor.execute.call_args.args[0] == _repair(WRITER_SQL)
