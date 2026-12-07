# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Statements as the question service sends them, run by the real engine.

Everything of the service's own is real: the firewall, the router
(``CompositeQueryExecutor``), the direct executor and the engine's adapter. Only
the two stores it reads are stand-ins: the source record and the registry of
approved relations. The statement is written the way the writers write it (Trino
dialect, tables by name) and must come back with the engine's own rows.
"""

from __future__ import annotations

import json
import secrets
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.db_adapters import DBCredentials, get_adapter
from coa_serve.clients.source_db import SourceDBQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry, SQLNamespaceScope
from coa_serve.engine_errors import engine_message, statement_failed_on_engine
from coa_serve.sql_execution import SqlExecutionOutcome, SqlExecutionService, SqlExecutionStatus
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.registered_relations import RegisteredRelation, RegisteredRelations
from coa_serve.tier2.sql_firewall import SQLFirewall

from .conftest import Engine, execute_all

pytestmark = pytest.mark.integ

NS = "demo"
SOURCE = "ds-1"


class _Sources:
    """The source record of one directly connected database, as the registry returns it."""

    available = True
    parse_configuration = staticmethod(SourcesRegistry.parse_configuration)

    def __init__(self, engine: str, database: str, schemas: list[str]) -> None:
        self._schemas = schemas
        self.record = {
            "sourceId": SOURCE,
            "sourceType": "DATABASE",
            "queryEngine": "JDBC",
            "queryable": True,
            "discoveredSchemas": schemas,
            "configuration": json.dumps({"engine": engine, "databaseName": database, "host": "127.0.0.1"}),
        }

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return self.record

    async def database_sources(self, namespace: str) -> list[dict[str, Any]]:
        return [self.record]

    async def sql_namespace_scope(self, namespace: str) -> SQLNamespaceScope:
        return SQLNamespaceScope(
            native_databases=frozenset(schema.lower() for schema in self._schemas),
            federated_catalog_schemas=frozenset(),
        )


class _Relations:
    """The approved relations of the source: ``(schema, table)`` pairs."""

    def __init__(self, tables: list[tuple[str, str]]) -> None:
        self._tables = tables

    async def relations(self, namespace: str, names: Any) -> RegisteredRelations:
        wanted = {str(name).lower() for name in names}
        space = f"source:{SOURCE}"
        return RegisteredRelations(
            frozenset(
                RegisteredRelation(SOURCE, "awsdatacatalog", schema, table, space, False, True)
                for schema, table in self._tables
                if table.lower() in wanted
            ),
            {SOURCE: frozenset(schema for schema, _ in self._tables)},
            {SOURCE: space},
        )


class Service:
    """The question service's SQL path over one engine, as one login."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        engine: str,
        port: int,
        database: str,
        user: str,
        password: str,
        tables: list[tuple[str, str]],
        search_path: str = "",
    ) -> None:
        # The shipped Cedar policies, as a deployment without a roles table of its own runs them.
        monkeypatch.setenv("ALLOW_WITHOUT_ROLES", "true")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("ATHENA_WORKGROUP_PREFIX", "coa-test-")
        adapter = get_adapter(engine)
        credentials = DBCredentials(
            username=user, password=password, host="127.0.0.1", port=port, database=database, engine_type=engine
        )
        sources = _Sources(engine, database, sorted({schema for schema, _ in tables}))
        direct = SourceDBQueryExecutor(data_sources_table="not-read", sources_registry=sources)  # type: ignore[arg-type]
        self._handle: Any = None

        async def connection(namespace: str, data_source_id: str) -> tuple[Any, Any, str, str]:
            if self._handle is None:
                self._handle = await adapter.open_connection(credentials)
            return adapter, self._handle, search_path, adapter.sqlglot_dialect

        monkeypatch.setattr(direct, "_get_connection", connection)
        self.search_path = search_path
        self._adapter = adapter
        self.sent: list[str] = []
        run = adapter.run

        async def recording_run(conn: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
            self.sent.append(sql)
            return await run(conn, sql, *args, **kwargs)

        monkeypatch.setattr(type(adapter), "run", staticmethod(recording_run))
        self.athena = AsyncMock()
        router = CompositeQueryExecutor(
            self.athena,
            source_db_executor=direct,
            sources_registry=sources,
            relation_catalog=_Relations(tables),  # type: ignore[arg-type]
        )
        firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        self._service = SqlExecutionService(firewall, router)

    async def ask(self, sql: str, **grant: Any) -> SqlExecutionOutcome:
        profile = {"userId": "u", "resourceRoles": [{"role": "namespace-owner", "resourceUID": NS}], **grant}
        return await self._service.execute(sql, namespace=NS, profile=profile, data_source_id=SOURCE)

    async def close(self) -> None:
        if self._handle is not None:
            await self._adapter.close(self._handle)


def _reader_password() -> str:
    return f"Rr1!{secrets.token_hex(12)}"


@pytest.fixture
async def sql_server_sales(sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
    """A SQL Server database whose tables are in ``sales``, not ``dbo``, read by a login with only SELECT.

    The database keeps the server's default collation (``SQL_Latin1_General_CP1_CI_AS``,
    code page 1252), as a database created on RDS for SQL Server does.
    """
    database = f"retail_{secrets.token_hex(4)}"
    login = f"coa_reader_{secrets.token_hex(4)}"
    password = _reader_password()
    admin = sqlserver.admin("master")
    execute_all(admin, [f"CREATE DATABASE {database}", f"CREATE LOGIN {login} WITH PASSWORD = '{password}'"])
    admin.close()
    owner = sqlserver.admin(database)
    execute_all(
        owner,
        [
            f"CREATE USER {login} FOR LOGIN {login}",
            "EXEC('CREATE SCHEMA sales')",
            "CREATE TABLE sales.customers (id int PRIMARY KEY, name nvarchar(50), city nvarchar(20))",
            "CREATE TABLE sales.orders (id int PRIMARY KEY, customer_id int REFERENCES sales.customers (id),"
            " status nvarchar(20), amount decimal(12, 2), order_date date)",
            "INSERT INTO sales.customers VALUES (1, N'张三', N'银川'), (2, N'李四', N'西安')",
            "INSERT INTO sales.orders VALUES (1, 1, N'已支付', 6400.00, '2026-01-05'),"
            " (2, 1, N'已支付', 320.00, '2026-01-20'), (3, 2, N'已取消', 999.00, '2026-02-03'),"
            " (4, 2, N'paid', 10.50, '2026-02-11')",
            f"GRANT SELECT ON SCHEMA::sales TO {login}",
        ],
    )
    owner.close()
    service = Service(
        monkeypatch,
        engine="SQLSERVER",
        port=sqlserver.port,
        database=database,
        user=login,
        password=password,
        tables=[("sales", "customers"), ("sales", "orders")],
    )
    yield service
    await service.close()


@pytest.fixture
async def mysql_two_databases(mysql: Engine, monkeypatch: pytest.MonkeyPatch):
    """A MySQL source that covers two databases; the connection's database is the first."""
    suffix = secrets.token_hex(4)
    shop, crm, user, password = f"shop_{suffix}", f"crm_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {shop} CHARACTER SET utf8mb4",
            f"CREATE DATABASE {crm} CHARACTER SET utf8mb4",
            f"CREATE TABLE {crm}.customers (id int PRIMARY KEY, name varchar(50), city varchar(20))",
            f"CREATE TABLE {shop}.orders ("
            " id int PRIMARY KEY, customer_id int, status varchar(20), amount decimal(12, 2))",
            f"INSERT INTO {crm}.customers VALUES (1, '张三', '银川'), (2, '李四', '西安')",
            f"INSERT INTO {shop}.orders VALUES"
            " (1, 1, '已支付', 6400.00), (2, 1, '已支付', 320.00), (3, 2, '已取消', 999.00)",
            f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {shop}.* TO '{user}'@'%'",
            f"GRANT SELECT ON {crm}.* TO '{user}'@'%'",
        ],
    )
    admin.close()
    service = Service(
        monkeypatch,
        engine="MYSQL",
        port=mysql.port,
        database=shop,
        user=user,
        password=password,
        tables=[(crm, "customers"), (shop, "orders")],
    )
    yield service
    await service.close()


class TestBareTableNames:
    """A table name without a schema, on an engine that has no search path."""

    async def test_sql_server_table_outside_dbo(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask("SELECT COUNT(*) AS n FROM orders")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 4}]
        assert "[sales].orders" in sql_server_sales.sent[0]

    async def test_sql_server_join_and_column_named_through_the_bare_table(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT customers.name, SUM(orders.amount) AS total FROM orders "
            "JOIN customers ON customers.id = orders.customer_id GROUP BY customers.name ORDER BY total DESC"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [
            {"name": "张三", "total": Decimal("6720.00")},
            {"name": "李四", "total": Decimal("1009.50")},
        ]

    async def test_sql_server_restricted_caller_reads_by_the_bare_name_and_not_the_denied_column(
        self, sql_server_sales: Service
    ) -> None:
        grant = {"columnDenylist": {"orders": ["amount"]}}

        allowed = await sql_server_sales.ask("SELECT COUNT(*) AS n FROM orders", **grant)
        denied = await sql_server_sales.ask("SELECT SUM(amount) AS total FROM orders", **grant)

        assert allowed.status is SqlExecutionStatus.OK, allowed.reason
        assert allowed.rows == [{"n": 4}]
        assert denied.status is SqlExecutionStatus.DENIED
        assert len(sql_server_sales.sent) == 1

    async def test_mysql_table_in_another_database_of_the_source(self, mysql_two_databases: Service) -> None:
        out = await mysql_two_databases.ask(
            "SELECT c.name, COUNT(*) AS n FROM orders AS o JOIN customers AS c ON c.id = o.customer_id "
            "GROUP BY c.name ORDER BY n DESC"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"name": "张三", "n": 2}, {"name": "李四", "n": 1}]


@pytest.fixture
async def postgres_sales(postgres: Engine, monkeypatch: pytest.MonkeyPatch):
    """A PostgreSQL schema read by a login with only SELECT."""
    schema, user, password = (
        f"sales_{secrets.token_hex(4)}",
        f"coa_reader_{secrets.token_hex(4)}",
        secrets.token_hex(16),
    )
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {schema}",
            f"CREATE TABLE {schema}.orders (id int PRIMARY KEY, status text, amount numeric(12, 2))",
            f"INSERT INTO {schema}.orders VALUES (1, '已支付', 6400.00), (2, '已支付', 320.00), (3, '已取消', 999.00)",
            f"CREATE ROLE {user} LOGIN PASSWORD '{password}'",
            f"GRANT USAGE ON SCHEMA {schema} TO {user}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {user}",
        ],
    )
    admin.close()
    service = Service(
        monkeypatch,
        engine="POSTGRESQL",
        port=postgres.port,
        database="postgres",
        user=user,
        password=password,
        tables=[(schema, "orders")],
        search_path=schema,
    )
    yield service
    await service.close()


class TestNonAsciiConstants:
    """A constant in Chinese compared with a column, on each directly connected engine."""

    async def test_sql_server_database_with_the_default_collation(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT COUNT(*) AS n, SUM(amount) AS total FROM orders WHERE status = '已支付'"
        )
        ascii_only = await sql_server_sales.ask("SELECT COUNT(*) AS n FROM orders WHERE status = 'paid'")
        like = await sql_server_sales.ask("SELECT name FROM customers WHERE city LIKE '%川' OR name IN ('李四')")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 2, "total": Decimal("6720.00")}]
        assert "N'已支付'" in sql_server_sales.sent[0]
        assert ascii_only.rows == [{"n": 1}]
        assert "'paid'" in sql_server_sales.sent[1] and "N'paid'" not in sql_server_sales.sent[1]
        assert sorted(row["name"] for row in like.rows) == ["张三", "李四"]

    async def test_mysql(self, mysql_two_databases: Service) -> None:
        out = await mysql_two_databases.ask(
            "SELECT COUNT(*) AS n, SUM(amount) AS total FROM orders WHERE status = '已支付'"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 2, "total": Decimal("6720.00")}]

    async def test_postgresql(self, postgres_sales: Service) -> None:
        out = await postgres_sales.ask("SELECT COUNT(*) AS n, SUM(amount) AS total FROM orders WHERE status = '已支付'")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 2, "total": Decimal("6720.00")}]


class TestResultColumnNames:
    """Every column of the result comes back, whatever the engine names it."""

    async def test_sql_server_two_aggregates_without_an_alias(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask("SELECT MAX(amount), MIN(amount) FROM orders")
        one = await sql_server_sales.ask("SELECT COUNT(*) FROM orders")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.columns == ["_col0", "_col1"]
        assert out.rows == [{"_col0": Decimal("6400.00"), "_col1": Decimal("10.50")}]
        assert one.rows == [{"_col0": 4}]

    async def test_sql_server_the_same_column_of_two_tables(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT o.id, c.id, c.name FROM orders AS o JOIN customers AS c ON c.id = o.customer_id WHERE o.id = 3"
        )

        assert out.columns == ["id", "id_1", "name"]
        assert out.rows == [{"id": 3, "id_1": 2, "name": "李四"}]

    async def test_postgresql_expressions_without_an_alias_and_two_of_one_function(
        self, postgres_sales: Service
    ) -> None:
        unnamed = await postgres_sales.ask("SELECT amount * 2, amount + 1 FROM orders WHERE id = 2")
        same_function = await postgres_sales.ask("SELECT MAX(amount), MAX(id) FROM orders")

        assert unnamed.status is SqlExecutionStatus.OK, unnamed.reason
        assert unnamed.rows == [{"?column?": Decimal("640.00"), "?column?_1": Decimal("321.00")}]
        assert same_function.rows == [{"max": Decimal("6400.00"), "max_1": 3}]

    async def test_mysql_the_same_column_of_two_tables(self, mysql_two_databases: Service) -> None:
        out = await mysql_two_databases.ask(
            "SELECT o.id, c.id FROM orders AS o JOIN customers AS c ON c.id = o.customer_id WHERE o.id = 3"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"id": 3, "id_1": 2}]


class TestSqlServerBefore2022:
    """The container is SQL Server 2019, which has no DATETRUNC, GREATEST or LEAST."""

    async def test_by_month(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT date_trunc('month', order_date) AS m, COUNT(*) AS n FROM orders "
            "GROUP BY date_trunc('month', order_date) ORDER BY 1"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"m": date(2026, 1, 1), "n": 2}, {"m": date(2026, 2, 1), "n": 2}]
        assert "DATETRUNC" not in sql_server_sales.sent[0].upper()

    async def test_by_year_quarter_and_day(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT date_trunc('year', order_date) AS y, date_trunc('quarter', order_date) AS q, "
            "date_trunc('day', order_date) AS d FROM orders WHERE id = 3"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"y": date(2026, 1, 1), "q": date(2026, 1, 1), "d": date(2026, 2, 3)}]

    async def test_by_week_is_the_monday_also_for_a_sunday(self, sql_server_sales: Service) -> None:
        # 2026-02-11 is a Wednesday, 2026-02-08 a Sunday: their weeks start on 02-09 and 02-02.
        out = await sql_server_sales.ask(
            "SELECT date_trunc('week', order_date) AS w, date_trunc('week', DATE '2026-02-08') AS sunday "
            "FROM orders WHERE id = 4"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"w": date(2026, 2, 9), "sunday": date(2026, 2, 2)}]

    async def test_by_hour_keeps_the_time(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT date_trunc('hour', CAST('2026-02-11 13:47:09' AS timestamp)) AS h, id FROM orders WHERE id = 4"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"h": datetime(2026, 2, 11, 13, 0, 0), "id": 4}]

    async def test_greatest_and_least(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask(
            "SELECT greatest(amount, 1000) AS g, least(amount, 1000, 500) AS l, greatest(amount, NULL) AS n "
            "FROM orders WHERE id = 2"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"g": Decimal("1000.00"), "l": Decimal("320.00"), "n": None}]


class TestStringAggregation:
    """Values of a group joined into one string, on the engines a container can run."""

    LISTAGG = (
        "SELECT status, listagg(CAST(id AS varchar), ',') WITHIN GROUP (ORDER BY id DESC) AS ids "
        "FROM orders GROUP BY status ORDER BY status"
    )
    JOINED_ARRAY = "SELECT array_join(array_agg(CAST(id AS varchar) ORDER BY id), '-') AS ids FROM orders"

    async def test_sql_server(self, sql_server_sales: Service) -> None:
        by_status = await sql_server_sales.ask(self.LISTAGG)
        joined = await sql_server_sales.ask(self.JOINED_ARRAY)

        assert by_status.status is SqlExecutionStatus.OK, by_status.reason
        assert {row["status"]: row["ids"] for row in by_status.rows} == {"paid": "4", "已取消": "3", "已支付": "2,1"}
        assert joined.status is SqlExecutionStatus.OK, joined.reason
        assert joined.rows == [{"ids": "1-2-3-4"}]

    async def test_sql_server_distinct_values_are_not_run_without_the_distinct(self, sql_server_sales: Service) -> None:
        # STRING_AGG has no DISTINCT. Run without it the statement answers 'paid,已取消,已支付,已支付'
        # for three distinct statuses. It is handed to Athena instead, which runs it as written.
        await sql_server_sales.ask("SELECT array_join(array_agg(DISTINCT status), ',') AS s FROM orders")

        assert sql_server_sales.sent == []
        sql_server_sales.athena.execute.assert_awaited_once()
        assert "array_agg(DISTINCT status)" in sql_server_sales.athena.execute.await_args.args[0].lower().replace(
            "distinct", "DISTINCT"
        )

    DISTINCT = "SELECT array_join(array_agg(DISTINCT status), ',') AS s FROM orders"
    DISTINCT_ORDERED = (
        "SELECT array_join(array_agg(DISTINCT status ORDER BY status DESC), '; ') AS a, "
        "listagg(DISTINCT status, '/') WITHIN GROUP (ORDER BY status) AS b FROM orders"
    )

    async def test_sql_server_distinct_values_with_an_order_are_not_run_without_the_distinct(
        self, sql_server_sales: Service
    ) -> None:
        # With an order the writer drops the DISTINCT at once: '已支付; 已支付; 已取消; paid' for three statuses.
        await sql_server_sales.ask(self.DISTINCT_ORDERED)

        assert sql_server_sales.sent == []
        sql_server_sales.athena.execute.assert_awaited_once()

    async def test_mysql_distinct_values(self, mysql_two_databases: Service) -> None:
        # Written for MySQL it is ARRAY_TO_STRING(GROUP_CONCAT(DISTINCT status), ','), a function it does not have.
        distinct = await mysql_two_databases.ask(self.DISTINCT)
        ordered = await mysql_two_databases.ask(self.DISTINCT_ORDERED)

        assert distinct.status is SqlExecutionStatus.OK, distinct.reason
        assert sorted(distinct.rows[0]["s"].split(",")) == ["已取消", "已支付"]
        assert ordered.status is SqlExecutionStatus.OK, ordered.reason
        assert ordered.rows == [{"a": "已支付; 已取消", "b": "已取消/已支付"}]

    async def test_postgresql_distinct_values(self, postgres_sales: Service) -> None:
        distinct = await postgres_sales.ask(self.DISTINCT)
        ordered = await postgres_sales.ask(self.DISTINCT_ORDERED)

        assert distinct.status is SqlExecutionStatus.OK, distinct.reason
        assert sorted(distinct.rows[0]["s"].split(",")) == ["已取消", "已支付"]
        assert ordered.status is SqlExecutionStatus.OK, ordered.reason
        assert ordered.rows == [{"a": "已支付; 已取消", "b": "已取消/已支付"}]

    async def test_mysql(self, mysql_two_databases: Service) -> None:
        by_status = await mysql_two_databases.ask(self.LISTAGG)
        joined = await mysql_two_databases.ask(self.JOINED_ARRAY)

        assert by_status.status is SqlExecutionStatus.OK, by_status.reason
        assert {row["status"]: row["ids"] for row in by_status.rows} == {"已取消": "3", "已支付": "2,1"}
        assert joined.status is SqlExecutionStatus.OK, joined.reason
        assert joined.rows == [{"ids": "1-2-3"}]

    async def test_postgresql(self, postgres_sales: Service) -> None:
        by_status = await postgres_sales.ask(self.LISTAGG)
        joined = await postgres_sales.ask(self.JOINED_ARRAY)

        assert by_status.status is SqlExecutionStatus.OK, by_status.reason
        assert {row["status"]: row["ids"] for row in by_status.rows} == {"已取消": "3", "已支付": "2,1"}
        assert joined.status is SqlExecutionStatus.OK, joined.reason
        assert joined.rows == [{"ids": "1-2-3"}]


class TestStatementAtFaultOrSourceNotThere:
    """What each real driver raises for a wrong statement is told apart from a database that cannot be reached."""

    WRONG = (
        "SELECT no_such_column FROM {orders}",
        "SELECT 1 AS x FROM no_such_table_zz",
        "SELECT CAST(status AS integer) AS x FROM {orders}",
    )

    async def _failures(
        self, service: Service, orders: str, search_path: str = "", statements: tuple[str, ...] = WRONG
    ) -> list[BaseException]:
        await service.ask("SELECT COUNT(*) AS n FROM orders")  # opens the connection
        raised: list[BaseException] = []
        for statement in statements:
            with pytest.raises(Exception) as caught:  # noqa: PT011 - the driver's own class is what is under test
                await service._adapter.run(service._handle, statement.format(orders=orders), None, 10, search_path)
            raised.append(caught.value)
        return raised

    async def test_sql_server(self, sql_server_sales: Service) -> None:
        failures = await self._failures(sql_server_sales, "sales.orders")
        assert [statement_failed_on_engine(f) for f in failures] == [True, True, True]
        assert engine_message(failures[0]) == "Invalid column name 'no_such_column'."

    async def test_mysql(self, mysql_two_databases: Service) -> None:
        # MySQL converts '已支付' to 0 instead of failing: two wrong statements here.
        failures = await self._failures(mysql_two_databases, "orders", statements=self.WRONG[:2])
        assert [statement_failed_on_engine(f) for f in failures] == [True, True]
        assert engine_message(failures[0]) == "Unknown column 'no_such_column' in 'field list'"

    async def test_postgresql(self, postgres_sales: Service) -> None:
        schema = postgres_sales.search_path
        failures = await self._failures(postgres_sales, f"{schema}.orders", schema)
        assert [statement_failed_on_engine(f) for f in failures] == [True, True, True]
        assert engine_message(failures[0]) == 'column "no_such_column" does not exist'

    async def test_a_database_that_is_not_there_is_not_the_statement_s_fault(self) -> None:
        adapter = get_adapter("SQLSERVER")
        nowhere = DBCredentials(
            username="u", password="p", host="127.0.0.1", port=1, database="d", engine_type="SQLSERVER"
        )
        with pytest.raises(Exception) as caught:  # noqa: PT011
            await adapter.run(nowhere, "SELECT 1", None, 5, "")
        assert not statement_failed_on_engine(caught.value)


class TestKeysByAliasAndByPosition:
    """``ORDER BY <alias>`` ascending and ``GROUP BY <position>``, as the model writes by-month questions.

    SQL Server reads neither as the ``tsql`` writer left them: no alias inside the
    expression that puts NULL last, no grouping by position. NULL sorts last in
    both directions, as in Trino; ``NULLIF(status, 'paid')`` makes the NULL.
    """

    BY_ALIAS = (
        "SELECT NULLIF(status, 'paid') AS s, COUNT(*) AS n FROM orders GROUP BY NULLIF(status, 'paid') ORDER BY s"
    )

    async def test_sql_server_order_by_alias_puts_null_last_in_both_directions(self, sql_server_sales: Service) -> None:
        ascending = await sql_server_sales.ask(self.BY_ALIAS)
        descending = await sql_server_sales.ask(self.BY_ALIAS + " DESC")

        assert ascending.status is SqlExecutionStatus.OK, ascending.reason
        assert [row["s"] for row in ascending.rows] == ["已取消", "已支付", None]
        assert descending.status is SqlExecutionStatus.OK, descending.reason
        assert [row["s"] for row in descending.rows] == ["已支付", "已取消", None]

    async def test_sql_server_order_by_the_alias_of_an_aggregate(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask("SELECT status AS s, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n, s")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [(row["s"], row["n"]) for row in out.rows] == [("paid", 1), ("已取消", 1), ("已支付", 2)]

    async def test_sql_server_group_by_position(self, sql_server_sales: Service) -> None:
        by_month = "SELECT date_trunc('month', order_date) AS m, COUNT(*) AS n FROM orders GROUP BY 1 "
        by_position = await sql_server_sales.ask(by_month + "ORDER BY 1")
        with_an_alias = await sql_server_sales.ask(by_month + "ORDER BY m")
        two_keys = await sql_server_sales.ask(
            "SELECT status AS s, customer_id AS c, SUM(amount) AS total FROM orders GROUP BY 1, 2 ORDER BY s, c"
        )

        months = [{"m": date(2026, 1, 1), "n": 2}, {"m": date(2026, 2, 1), "n": 2}]
        assert by_position.status is SqlExecutionStatus.OK, by_position.reason
        assert by_position.rows == months
        assert with_an_alias.status is SqlExecutionStatus.OK, with_an_alias.reason
        assert with_an_alias.rows == months
        assert two_keys.status is SqlExecutionStatus.OK, two_keys.reason
        assert [(row["s"], row["c"]) for row in two_keys.rows] == [("paid", 2), ("已取消", 2), ("已支付", 1)]

    async def test_sql_server_an_alias_named_like_a_column_is_the_alias(self, sql_server_sales: Service) -> None:
        # Sorted by the output column (-amount), not by the table's amount: the two orders are opposite.
        out = await sql_server_sales.ask("SELECT id, -amount AS amount FROM orders ORDER BY amount")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [row["id"] for row in out.rows] == [1, 3, 2, 4]

    async def test_sql_server_order_by_position_puts_null_last_in_both_directions(
        self, sql_server_sales: Service
    ) -> None:
        by_position = "SELECT NULLIF(status, 'paid') AS s, id FROM orders ORDER BY 1"
        ascending = await sql_server_sales.ask(by_position + ", 2")
        descending = await sql_server_sales.ask(by_position + " DESC, 2")

        assert ascending.status is SqlExecutionStatus.OK, ascending.reason
        assert [(row["s"], row["id"]) for row in ascending.rows] == [
            ("已取消", 3),
            ("已支付", 1),
            ("已支付", 2),
            (None, 4),
        ]
        assert descending.status is SqlExecutionStatus.OK, descending.reason
        assert [(row["s"], row["id"]) for row in descending.rows] == [
            ("已支付", 1),
            ("已支付", 2),
            ("已取消", 3),
            (None, 4),
        ]

    async def test_sql_server_distinct_ordered_ascending(self, sql_server_sales: Service) -> None:
        """A list of the cities by name: "ORDER BY items must appear in the select list if SELECT DISTINCT …"."""
        cities = await sql_server_sales.ask("SELECT DISTINCT city FROM customers ORDER BY city")
        with_null = await sql_server_sales.ask("SELECT DISTINCT NULLIF(status, 'paid') AS s FROM orders ORDER BY s")
        two = await sql_server_sales.ask(
            "SELECT DISTINCT 'x' AS k, o.status, c.city FROM orders AS o JOIN customers AS c ON c.id = o.customer_id "
            "ORDER BY 3 DESC, o.status LIMIT 2"
        )
        descending = await sql_server_sales.ask("SELECT DISTINCT status AS s FROM orders ORDER BY s DESC")

        assert cities.status is SqlExecutionStatus.OK, cities.reason
        assert [row["city"] for row in cities.rows] == ["西安", "银川"]
        assert with_null.status is SqlExecutionStatus.OK, with_null.reason
        assert [row["s"] for row in with_null.rows] == ["已取消", "已支付", None]
        assert two.status is SqlExecutionStatus.OK, two.reason
        assert [tuple(row.values()) for row in two.rows] == [("x", "已支付", "银川"), ("x", "paid", "西安")]
        assert descending.status is SqlExecutionStatus.OK, descending.reason
        assert [row["s"] for row in descending.rows] == ["已支付", "已取消", "paid"]

    async def test_sql_server_the_alias_of_a_constant_stays_a_name(self, sql_server_sales: Service) -> None:
        # SQL Server refuses a constant in ORDER BY; the alias of one it takes.
        out = await sql_server_sales.ask("SELECT 'x' AS k, id FROM orders ORDER BY k DESC, id DESC")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [row["id"] for row in out.rows] == [4, 3, 2, 1]

    async def test_mysql_and_postgresql_run_the_same_keys(
        self, mysql_two_databases: Service, postgres_sales: Service
    ) -> None:
        for service in (mysql_two_databases, postgres_sales):
            by_alias = await service.ask(
                "SELECT NULLIF(status, '已取消') AS s, COUNT(*) AS n FROM orders "
                "GROUP BY NULLIF(status, '已取消') ORDER BY s"
            )
            by_position = await service.ask("SELECT status AS s, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY n, s")
            named_like_a_column = await service.ask("SELECT id, -amount AS amount FROM orders ORDER BY amount")
            distinct = await service.ask("SELECT DISTINCT NULLIF(status, '已取消') AS s FROM orders ORDER BY 1")
            by_position_descending = await service.ask(
                "SELECT NULLIF(status, '已取消'), id FROM orders ORDER BY 1 DESC, 2 DESC"
            )

            assert by_alias.status is SqlExecutionStatus.OK, by_alias.reason
            assert [row["s"] for row in by_alias.rows] == ["已支付", None]
            assert by_position.status is SqlExecutionStatus.OK, by_position.reason
            assert [(row["s"], row["n"]) for row in by_position.rows] == [("已取消", 1), ("已支付", 2)]
            assert [row["id"] for row in named_like_a_column.rows] == [1, 3, 2]
            assert distinct.status is SqlExecutionStatus.OK, distinct.reason
            assert [row["s"] for row in distinct.rows] == ["已支付", None]
            assert by_position_descending.status is SqlExecutionStatus.OK, by_position_descending.reason
            assert [row["id"] for row in by_position_descending.rows] == [2, 1, 3]


class TestDecimalLiteralsKeepTheirValue:
    """``DECIMAL '1.1'`` must not run as 1 on MySQL, Redshift and SQL Server.

    A decimal literal is the number written, with the precision and scale of its
    digits. Read as ``CAST('1.1' AS DECIMAL)`` it is left to each engine's reading
    of a ``DECIMAL`` without a precision, which has no decimals on these three:
    the answer lacks a tenth, 18644.50 where 20508.95 is right, without an error.
    """

    async def _checked(self, service: Service) -> None:
        taxed = await service.ask(
            "SELECT SUM(o.amount) * DECIMAL '1.1' AS taxed FROM orders AS o WHERE o.status = '已支付'"
        )
        literals = await service.ask(
            "SELECT DECIMAL '1.1' AS a, DECIMAL '-01.10' AS b, DECIMAL '5' AS c, DECIMAL '0.000123456789' AS d, "
            "DECIMAL '.5' AS e, DECIMAL '+12345678901234567890.12' AS f, DECIMAL '1.10' + decimal '2.205' AS g, "
            "amount * -DECIMAL '0.25' AS h FROM orders WHERE id = 2"
        )

        assert taxed.status is SqlExecutionStatus.OK, taxed.reason
        assert [Decimal(str(row["taxed"])) for row in taxed.rows] == [Decimal("7392")]
        assert literals.status is SqlExecutionStatus.OK, literals.reason
        assert {name: Decimal(str(value)) for name, value in literals.rows[0].items()} == {
            "a": Decimal("1.1"),
            "b": Decimal("-1.1"),
            "c": Decimal("5"),
            "d": Decimal("0.000123456789"),
            "e": Decimal("0.5"),
            "f": Decimal("12345678901234567890.12"),
            "g": Decimal("3.305"),
            "h": Decimal("-80"),
        }

    async def test_mysql(self, mysql_two_databases: Service) -> None:
        await self._checked(mysql_two_databases)

    async def test_sql_server(self, sql_server_sales: Service) -> None:
        await self._checked(sql_server_sales)

    async def test_postgresql(self, postgres_sales: Service) -> None:
        await self._checked(postgres_sales)


class TestTypesWithoutALength:
    """Like ``DECIMAL``: a type written without its size is read by each engine its own way, without an error."""

    async def test_sql_server_varchar_keeps_every_character(self, sql_server_sales: Service) -> None:
        # SQL Server's VARCHAR in a conversion: 30 characters of the code page. 已支付 would be ???, cut at 30.
        out = await sql_server_sales.ask(
            "SELECT CAST(CONCAT(status, '-0123456789-0123456789-0123456789-0123456789') AS VARCHAR) AS long, "
            "CAST(status AS VARCHAR(2)) AS two, CAST(amount AS VARCHAR) AS number FROM orders WHERE id = 2"
        )
        keys = await sql_server_sales.ask(
            "SELECT DISTINCT CAST(status AS VARCHAR) AS s FROM orders "
            "WHERE CAST(status AS VARCHAR) LIKE '已%' ORDER BY s"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [
            {"long": "已支付-0123456789-0123456789-0123456789-0123456789", "two": "已支", "number": "320.00"}
        ]
        assert keys.status is SqlExecutionStatus.OK, keys.reason
        assert [row["s"] for row in keys.rows] == ["已取消", "已支付"]

    async def test_mysql_decimal_without_a_precision_has_room(self, mysql_two_databases: Service) -> None:
        # MySQL's DECIMAL is DECIMAL(10, 0): 32,000,000,000.5 would come back as 9999999999.
        out = await mysql_two_databases.ask(
            "SELECT CAST(amount * 100000000 + 0.5 AS DECIMAL) AS wide, CAST(amount / 3 AS DECIMAL) AS whole "
            "FROM orders WHERE id = 2"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert {name: Decimal(str(value)) for name, value in out.rows[0].items()} == {
            "wide": Decimal("32000000001"),
            "whole": Decimal("107"),
        }


class TestOnePartOfADate:
    """``year(x)`` and its kin, as Trino's documentation writes them. PostgreSQL: "function year(date) does not exist".

    The expected numbers are a real Trino's answers for the same days: the days
    around a new year, where the ISO week and its year part from the calendar's.
    """

    # day: year, quarter, month, day, day_of_month, day_of_year, week, day_of_week, year_of_week, hour, minute, second
    AS_TRINO_ANSWERS = {
        "2024-02-29": (2024, 1, 2, 29, 29, 60, 9, 4, 2024, 23, 59, 59),
        "2024-12-30": (2024, 4, 12, 30, 30, 365, 1, 1, 2025, 23, 59, 59),
        "2026-01-01": (2026, 1, 1, 1, 1, 1, 1, 4, 2026, 23, 59, 59),
        "2026-01-04": (2026, 1, 1, 4, 4, 4, 1, 7, 2026, 23, 59, 59),
        "2026-12-31": (2026, 4, 12, 31, 31, 365, 53, 4, 2026, 23, 59, 59),
        "2027-01-01": (2027, 1, 1, 1, 1, 1, 53, 5, 2026, 23, 59, 59),
    }

    async def test_postgresql_answers_what_trino_answers(self, postgres_sales: Service) -> None:
        for day, expected in self.AS_TRINO_ANSWERS.items():
            out = await postgres_sales.ask(
                f"SELECT year(DATE '{day}') AS y, quarter(DATE '{day}') AS q, month(DATE '{day}') AS m, "
                f"day(DATE '{day}') AS d, day_of_month(DATE '{day}') AS dm, day_of_year(DATE '{day}') AS dy, "
                f"week(DATE '{day}') AS w, day_of_week(DATE '{day}') AS dw, year_of_week(DATE '{day}') AS yw, "
                f"hour(TIMESTAMP '{day} 23:59:59.900') AS h, minute(TIMESTAMP '{day} 23:59:59.900') AS mi, "
                f"second(TIMESTAMP '{day} 23:59:59.900') AS s "
                "FROM orders WHERE id = 1"
            )

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert tuple(out.rows[0].values()) == expected, day
            assert all(type(value) is int for value in out.rows[0].values())

    async def test_postgresql_groups_a_column_by_its_year_and_month(self, postgres_sales: Service) -> None:
        out = await postgres_sales.ask(
            "SELECT year(CAST(amount AS INTEGER) * INTERVAL '1' DAY + DATE '2026-01-01') AS y, COUNT(*) AS n "
            "FROM orders GROUP BY 1 ORDER BY 1"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [(row["y"], row["n"]) for row in out.rows] == [(2026, 1), (2028, 1), (2043, 1)]


class TestDistinctAndOrderAreKeptOrTheStatementIsNotRun:
    """A DISTINCT aggregate with one more function around it does not run on SQL Server without the DISTINCT.

    The text written for SQL Server is read again for the row cap, and of
    ``array_join(array_sort(array_agg(DISTINCT x)), ',')`` the ``tsql`` reader keeps
    ``STRING_AGG(x, ',')``: every value, duplicates included and unsorted, without
    an error. The rule is not a list of shapes: the text that
    will run must hold every DISTINCT and every order of the judged statement, or
    the engine is not handed it and Athena runs the statement as written.
    """

    # Each removes duplicates inside a function; the text for SQL Server holds none of the DISTINCTs.
    WRAPPED = {
        "a sorted array": "SELECT customer_id, ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status)), ',') AS s "
        "FROM orders GROUP BY customer_id",
        "each value converted": "SELECT customer_id, "
        "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT status), x -> CAST(x AS VARCHAR)), ',') AS s "
        "FROM orders GROUP BY customer_id",
        "ordered, each value converted": "SELECT customer_id, "
        "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT status ORDER BY status), x -> CAST(x AS VARCHAR)), ',') AS s "
        "FROM orders GROUP BY customer_id",
        # Statements a model wrote for two questions.
        "the question about distinct values": "SELECT customer_id, "
        "ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status) FILTER(WHERE NOT status IS NULL)), '、') AS s "
        "FROM orders GROUP BY customer_id",
        "the question about ids in order": "SELECT status, "
        "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT id ORDER BY id), x -> CAST(x AS VARCHAR)), ',') AS ids "
        "FROM orders GROUP BY status",
        "two layers": "SELECT ARRAY_JOIN(ARRAY_SORT(TRANSFORM(ARRAY_AGG(DISTINCT status), x -> UPPER(x))), ',') AS s "
        "FROM orders",
        "in a subquery": "SELECT s FROM (SELECT ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status)), ',') AS s "
        "FROM orders) AS t",
        "with a filter and a count beside it": "SELECT COUNT(DISTINCT customer_id) AS n, "
        "ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status) FILTER(WHERE amount > 100)), ',') AS s FROM orders",
    }

    @pytest.mark.parametrize("shape", sorted(WRAPPED))
    async def test_sql_server_is_not_handed_a_statement_that_lost_its_distinct(
        self, sql_server_sales: Service, shape: str
    ) -> None:
        statement = self.WRAPPED[shape]

        await sql_server_sales.ask(statement)

        # Not one statement reached SQL Server; Athena was handed the judged one.
        assert sql_server_sales.sent == []
        sql_server_sales.athena.execute.assert_awaited_once()
        handed = sql_server_sales.athena.execute.await_args.args[0]
        assert handed.upper().count("DISTINCT") == statement.upper().count("DISTINCT")

    @pytest.mark.parametrize("shape", sorted(WRAPPED))
    async def test_mysql_and_postgresql_answer_without_duplicates_or_say_so(
        self, mysql_two_databases: Service, postgres_sales: Service, shape: str
    ) -> None:
        """Their texts keep the DISTINCT; the wrapping function is one neither has, and the engine says so."""
        for service in (mysql_two_databases, postgres_sales):
            out = await service.ask(self.WRAPPED[shape])

            if out.status is SqlExecutionStatus.OK:
                for row in out.rows:
                    values = [
                        value for value in str(row.get("s") or row.get("ids") or "").replace("、", ",").split(",")
                    ]
                    assert len(values) == len(set(values)), row
            else:
                assert out.status is SqlExecutionStatus.ERROR
                assert all("DISTINCT" in sent.upper() for sent in service.sent[-1:])

    async def test_what_ran_before_still_runs_on_the_engine(self, sql_server_sales: Service) -> None:
        counted = await sql_server_sales.ask(
            "SELECT COUNT(DISTINCT status) AS n, COUNT(DISTINCT customer_id) AS c FROM orders"
        )
        listed = await sql_server_sales.ask("SELECT DISTINCT status FROM orders ORDER BY status")
        ranked = await sql_server_sales.ask(
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY amount DESC) AS r FROM orders ORDER BY id"
        )

        assert counted.status is SqlExecutionStatus.OK, counted.reason
        assert counted.rows == [{"n": 3, "c": 2}]
        assert [row["status"] for row in listed.rows] == ["paid", "已取消", "已支付"]
        assert [(row["id"], row["r"]) for row in ranked.rows] == [(1, 1), (2, 2), (3, 1), (4, 2)]
        sql_server_sales.athena.execute.assert_not_awaited()
