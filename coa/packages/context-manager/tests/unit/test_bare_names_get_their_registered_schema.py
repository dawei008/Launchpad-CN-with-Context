# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table name written without a schema, on an engine that has no search path.

MySQL looks such a name up in the connection's database, SQL Server in the
login's default schema (``dbo``). The writers of statements (the model, a
person writing a metric) are shown tables by name, and ``FROM orders`` sent to SQL
Server as written fails there for every table outside ``dbo``.

Real firewall, real registry reader, real router; toy engines that resolve a name
the way each engine does (``registered_relations_lab.Lab``). The name is given
the schema it is registered in BEFORE the firewall judges the statement, so the
text that is authorized is the text the engine gets, for a caller with a table
or column restriction too.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.exceptions import AmbiguousReferenceError
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.registered_relations import named_in_registered_schema

from .registered_relations_lab import NS, Lab

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

EVERYONE = {}
RESTRICTED = {
    "a table allowlist": {"tableAllowlist": ["orders"]},
    "a column denylist": {"columnDenylist": {"orders": ["card_no"]}},
}
EACH_RESTRICTION = pytest.mark.parametrize("grant", sorted(RESTRICTED))


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        yield Lab()


def _sql_server(lab: Lab, *tables: tuple[str, str]) -> None:
    lab.source("ds-ms", engine="SQLSERVER", discoveredSchemas=sorted({schema for schema, _ in tables}))
    for schema, table in tables:
        lab.approve("ds-ms", schema, table)


def _tables_sent(lab: Lab, dialect: str) -> list[str]:
    """``schema.table`` (or the bare name) of every table in the statements the engines were handed."""
    names = []
    for run in lab.runs:
        for table in sqlglot.parse_one(run["sql"], read=dialect).find_all(sqlglot.exp.Table):
            names.append(f"{table.db}.{table.name}" if table.db else table.name)
    return names


class TestSqlServer:
    async def test_a_question_about_a_table_outside_dbo_reads_it(self, lab):
        _sql_server(lab, ("sales", "orders"))

        out = await lab.service("SELECT SUM(amount) AS total FROM orders WHERE status = 'paid'", EVERYONE, "ds-ms")

        assert out.status is SqlExecutionStatus.OK
        assert lab.reads() == [("direct:ds-ms", "sales", "orders")]
        assert _tables_sent(lab, "tsql") == ["sales.orders"]

    async def test_a_metric_written_without_the_schema_reads_it(self, lab):
        _sql_server(lab, ("sales", "orders"))

        await lab.metric("SELECT COUNT(*) AS n FROM orders", EVERYONE, "ds-ms")

        assert lab.reads() == [("direct:ds-ms", "sales", "orders")]

    async def test_every_name_of_a_join_is_given_its_own_schema(self, lab):
        _sql_server(lab, ("sales", "orders"), ("crm", "customers"))

        out = await lab.service(
            "SELECT c.name, o.amount FROM orders AS o JOIN customers AS c ON c.id = o.customer_id", EVERYONE, "ds-ms"
        )

        assert out.status is SqlExecutionStatus.OK
        assert sorted(lab.reads()) == [("direct:ds-ms", "crm", "customers"), ("direct:ds-ms", "sales", "orders")]

    async def test_a_name_inside_a_subquery_and_a_cte_body_is_given_its_schema_and_the_cte_name_is_not(self, lab):
        _sql_server(lab, ("sales", "orders"))

        out = await lab.service(
            "WITH paid AS (SELECT amount FROM orders WHERE status = 'paid') "
            "SELECT SUM(amount) AS total FROM paid WHERE amount > (SELECT AVG(amount) FROM orders)",
            EVERYONE,
            "ds-ms",
        )

        assert out.status is SqlExecutionStatus.OK
        assert sorted(_tables_sent(lab, "tsql")) == ["paid", "sales.orders", "sales.orders"]

    async def test_a_table_registered_in_dbo_is_named_dbo(self, lab):
        _sql_server(lab, ("dbo", "orders"))

        await lab.service("SELECT amount FROM orders", EVERYONE, "ds-ms")

        assert _tables_sent(lab, "tsql") == ["dbo.orders"]
        assert lab.reads() == [("direct:ds-ms", "dbo", "orders")]

    async def test_a_name_registered_in_two_schemas_is_refused_with_the_schemas_named(self, lab):
        _sql_server(lab, ("sales", "orders"), ("archive", "orders"))

        out = await lab.service("SELECT amount FROM orders", EVERYONE, "ds-ms")
        answer = await lab.metric("SELECT amount FROM orders", EVERYONE, "ds-ms")

        assert lab.runs == []
        assert out.status is SqlExecutionStatus.ERROR
        assert "registered in more than one schema of the data source (archive, sales)" in out.reason
        assert "write it as schema.table" in out.reason
        assert isinstance(answer, AmbiguousReferenceError)
        assert "(archive, sales)" in str(answer)

    async def test_names_that_differ_only_in_case_in_two_schemas_are_refused_too(self, lab):
        # SQL Server compares names by the database's collation, which is case-insensitive by default.
        _sql_server(lab, ("sales", "Orders"), ("archive", "orders"))

        out = await lab.service("SELECT amount FROM orders", EVERYONE, "ds-ms")

        assert lab.runs == []
        assert out.status is SqlExecutionStatus.ERROR

    async def test_the_schema_a_statement_names_is_kept(self, lab):
        _sql_server(lab, ("sales", "orders"), ("archive", "orders"))
        written = "SELECT amount FROM archive.orders"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-ms") == written
        await lab.service(written, EVERYONE, "ds-ms")

        assert lab.reads() == [("direct:ds-ms", "archive", "orders")]

    async def test_a_name_registered_nowhere_goes_on_as_written(self, lab):
        _sql_server(lab, ("sales", "orders"))
        lab.unscanned("ds-ms", "dbo", "audit_log")
        written = "SELECT 1 AS one FROM audit_log"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-ms") == written

    async def test_a_schema_with_a_capital_or_a_blank_is_written_as_registered(self, lab):
        _sql_server(lab, ("Sales Data", "orders"))

        await lab.service("SELECT amount FROM orders", EVERYONE, "ds-ms")

        assert "[Sales Data].orders" in lab.runs[0]["sql"]
        assert lab.reads() == [("direct:ds-ms", "Sales Data", "orders")]


class TestARestrictedCaller:
    """What the firewall judges is the statement with the schema, and that statement is what runs."""

    @EACH_RESTRICTION
    async def test_reads_the_table_by_its_bare_name(self, lab, grant):
        _sql_server(lab, ("sales", "orders"))

        out = await lab.service("SELECT amount FROM orders", RESTRICTED[grant], "ds-ms")
        await lab.metric("SELECT amount FROM orders", RESTRICTED[grant], "ds-ms")

        assert out.status is SqlExecutionStatus.OK
        assert out.authorized_sql == 'SELECT amount FROM "sales".orders'
        assert lab.reads() == [("direct:ds-ms", "sales", "orders")] * 2
        assert lab.leaks() == []

    async def test_the_denied_column_stays_denied(self, lab):
        _sql_server(lab, ("sales", "orders"))

        out = await lab.service("SELECT card_no FROM orders", RESTRICTED["a column denylist"], "ds-ms")
        await lab.metric("SELECT card_no FROM orders", RESTRICTED["a column denylist"], "ds-ms")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    async def test_a_table_outside_the_allowlist_stays_refused(self, lab):
        _sql_server(lab, ("sales", "orders"), ("sales", "payroll"))

        out = await lab.service("SELECT amount FROM payroll", RESTRICTED["a table allowlist"], "ds-ms")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    @EACH_RESTRICTION
    async def test_an_unapproved_twin_in_dbo_is_not_read(self, lab, grant):
        # The engine would read dbo.orders for the bare name; the statement names sales.orders.
        _sql_server(lab, ("sales", "orders"))
        lab.unscanned("ds-ms", "dbo", "orders")

        await lab.service("SELECT amount FROM orders", RESTRICTED[grant], "ds-ms")

        assert lab.reads() == [("direct:ds-ms", "sales", "orders")]
        assert lab.leaks() == []

    @EACH_RESTRICTION
    async def test_the_text_the_firewall_authorized_is_the_text_handed_to_the_router(self, lab, grant, monkeypatch):
        _sql_server(lab, ("sales", "orders"))
        judged: list[str] = []
        handed: list[str] = []
        evaluate, execute = lab.firewall.evaluate, lab.router.execute

        def recording_evaluate(sql, *args, **kwargs):
            judged.append(sql)
            return evaluate(sql, *args, **kwargs)

        async def recording_execute(sql, **kwargs):
            handed.append(sql)
            return await execute(sql, **kwargs)

        monkeypatch.setattr(lab.firewall, "evaluate", recording_evaluate)
        monkeypatch.setattr(lab.router, "execute", recording_execute)

        await lab.service("SELECT amount FROM orders", RESTRICTED[grant], "ds-ms")
        await lab.metric("SELECT amount FROM orders", RESTRICTED[grant], "ds-ms")

        assert judged == ['SELECT amount FROM "sales".orders'] * 2
        assert handed == judged


class TestOtherEngines:
    async def test_mysql_table_in_another_database_than_the_connection_s(self, lab):
        # A MySQL "schema" is a database; a bare name resolves in the connection's database only.
        lab.source("ds-my", engine="MYSQL", databaseName="shop", discoveredSchemas=["crm", "shop"])
        lab.approve("ds-my", "crm", "customers")
        lab.approve("ds-my", "shop", "orders")

        out = await lab.service(
            "SELECT c.name FROM orders AS o JOIN customers AS c ON c.id = o.customer_id", EVERYONE, "ds-my"
        )

        assert out.status is SqlExecutionStatus.OK
        assert sorted(lab.reads()) == [("direct:ds-my", "crm", "customers"), ("direct:ds-my", "shop", "orders")]
        assert "`crm`.customers" in lab.runs[0]["sql"] and "`shop`.orders" in lab.runs[0]["sql"]

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    async def test_an_engine_with_a_search_path_gets_the_statement_as_written(self, lab, engine):
        lab.source("ds-pg", engine=engine, discoveredSchemas=["sales"])
        lab.approve("ds-pg", "sales", "orders")
        written = "SELECT amount   FROM orders"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-pg") == written
        await lab.service(written, EVERYONE, "ds-pg")

        assert lab.reads() == [("direct:ds-pg", "sales", "orders")]

    async def test_a_statement_for_athena_is_returned_as_written(self, lab):
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "orders")
        written = "SELECT amount   FROM orders"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-a") == written

    async def test_the_table_of_another_source_of_the_data_domain_is_not_taken_for_this_one_s(self, lab):
        _sql_server(lab, ("sales", "orders"))
        lab.source("ds-other", engine="SQLSERVER", discoveredSchemas=["crm"])
        lab.approve("ds-other", "crm", "customers")
        written = "SELECT name FROM customers"

        assert await lab.router.schema_named(written, namespace=NS, data_source_id="ds-ms") == written


class TestTheCallerSideHelper:
    async def test_an_executor_without_the_method_leaves_the_statement(self):
        assert (
            await named_in_registered_schema(object(), NS, "SELECT 1 FROM t", data_source_id="x") == "SELECT 1 FROM t"
        )

    async def test_a_failure_leaves_the_statement_and_an_ambiguity_is_raised(self):
        class Failing:
            async def schema_named(self, sql, **kwargs):
                raise RuntimeError("registry down")

        class Ambiguous:
            async def schema_named(self, sql, **kwargs):
                raise AmbiguousReferenceError("two schemas")

        assert await named_in_registered_schema(Failing(), NS, "SELECT 1 FROM t") == "SELECT 1 FROM t"
        with pytest.raises(AmbiguousReferenceError):
            await named_in_registered_schema(Ambiguous(), NS, "SELECT 1 FROM t")
