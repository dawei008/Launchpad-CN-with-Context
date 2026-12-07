# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a dialect's writer cannot write, on the engines themselves.

A statement whose time zone MySQL's writer leaves out, or whose ``split_part``
SQL Server's writer leaves out, would run and answer another question. Such a
statement is not handed to that engine. And NULL in the order of a window
with a frame, which those two writers do not place, is placed by the adapters:
the three engines answer a running total alike, as the statement's dialect
(Trino) defines it, NULL last.
"""

from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Any

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

from .conftest import Engine, execute_all
from .test_direct_route import Service

pytestmark = pytest.mark.integ

ROWS = "(1, '2026-01-01', 10.00), (2, NULL, 5.00), (3, '2026-01-03', 20.00), (4, '2026-01-02', 1.00)"


@pytest.fixture
async def events_on_every_engine(postgres: Engine, mysql: Engine, sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
    """One table ``events (id, d, amount)`` with a NULL date, on each engine, read by a login with only SELECT."""
    suffix = secrets.token_hex(4)
    reader, password = f"coa_reader_{suffix}", f"Rr1!{secrets.token_hex(12)}"
    services: dict[str, Service] = {}

    schema = f"ev_{suffix}"
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {schema}",
            f"CREATE TABLE {schema}.events (id int PRIMARY KEY, d date, amount numeric(12, 2), name text)",
            f"INSERT INTO {schema}.events (id, d, amount) VALUES {ROWS}",
            f"CREATE ROLE {reader} LOGIN PASSWORD '{password}'",
            f"GRANT USAGE ON SCHEMA {schema} TO {reader}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {reader}",
        ],
    )
    admin.close()
    services["PostgreSQL"] = Service(
        monkeypatch, engine="POSTGRESQL", port=postgres.port, database="postgres", user=reader, password=password,
        tables=[(schema, "events")], search_path=schema,
    )  # fmt: skip

    database = f"ev_{suffix}"
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database} CHARACTER SET utf8mb4",
            f"CREATE TABLE {database}.events (id int PRIMARY KEY, d date, amount decimal(12, 2), name varchar(50))",
            f"INSERT INTO {database}.events (id, d, amount) VALUES {ROWS}",
            f"CREATE USER '{reader}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {database}.* TO '{reader}'@'%'",
        ],
    )
    admin.close()
    services["MySQL"] = Service(
        monkeypatch, engine="MYSQL", port=mysql.port, database=database, user=reader, password=password,
        tables=[(database, "events")],
    )  # fmt: skip

    admin = sqlserver.admin("master")
    execute_all(admin, [f"CREATE DATABASE {database}", f"CREATE LOGIN {reader} WITH PASSWORD = '{password}'"])
    admin.close()
    owner = sqlserver.admin(database)
    execute_all(
        owner,
        [
            f"CREATE USER {reader} FOR LOGIN {reader}",
            "CREATE TABLE dbo.events (id int PRIMARY KEY, d date, amount decimal(12, 2), name nvarchar(50))",
            f"INSERT INTO dbo.events (id, d, amount) VALUES {ROWS}",
            f"GRANT SELECT ON SCHEMA::dbo TO {reader}",
        ],
    )
    owner.close()
    services["SQL Server"] = Service(
        monkeypatch, engine="SQLSERVER", port=sqlserver.port, database=database, user=reader, password=password,
        tables=[("dbo", "events")],
    )  # fmt: skip

    yield services
    for service in services.values():
        await service.close()


def _by_id(outcome: Any, column: str) -> dict[int, Decimal]:
    return {row["id"]: Decimal(row[column]) for row in outcome.rows}


class TestNullInTheOrderOfAWindowWithAFrame:
    RUNNING = (
        "SELECT id, SUM(amount) OVER (ORDER BY d {direction} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS t "
        "FROM events"
    )

    @pytest.mark.parametrize("grant", [{}, {"tableAllowlist": ["events"]}], ids=["anyone", "restricted"])
    async def test_a_running_total_puts_the_row_without_a_date_last_on_every_engine(
        self, events_on_every_engine, grant
    ) -> None:
        """2026-01-01, -02, -03, then NULL: 10, 11, 31, 36. MySQL and SQL Server put the NULL row first."""
        for engine, service in events_on_every_engine.items():
            out = await service.ask(self.RUNNING.format(direction=""), **grant)

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _by_id(out, "t") == {1: Decimal(10), 4: Decimal(11), 3: Decimal(31), 2: Decimal(36)}, engine
            service.athena.execute.assert_not_awaited()

    async def test_descending_too(self, events_on_every_engine) -> None:
        for engine, service in events_on_every_engine.items():
            out = await service.ask(self.RUNNING.format(direction="DESC"))

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _by_id(out, "t") == {3: Decimal(20), 4: Decimal(21), 1: Decimal(31), 2: Decimal(36)}, engine

    async def test_null_first_when_the_statement_asks_for_it(self, events_on_every_engine) -> None:
        for engine, service in events_on_every_engine.items():
            out = await service.ask(self.RUNNING.format(direction="NULLS FIRST"))

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _by_id(out, "t") == {2: Decimal(5), 1: Decimal(15), 4: Decimal(16), 3: Decimal(36)}, engine

    async def test_a_moving_average_over_the_two_rows_before(self, events_on_every_engine) -> None:
        sql = "SELECT id, AVG(amount) OVER (ORDER BY d ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS t FROM events"
        for engine, service in events_on_every_engine.items():
            out = await service.ask(sql)

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            got = {key: value.quantize(Decimal("0.01")) for key, value in _by_id(out, "t").items()}
            assert got == {1: Decimal("10.00"), 4: Decimal("5.50"), 3: Decimal("10.50"), 2: Decimal("12.50")}, engine


class TestWhatTheWriterCannotWriteIsNotHandedOver:
    async def test_mysql_is_not_handed_a_statement_without_its_time_zone(self, events_on_every_engine) -> None:
        service = events_on_every_engine["MySQL"]

        await service.ask("SELECT id, CAST(d AS TIMESTAMP) AT TIME ZONE 'Asia/Shanghai' AS local FROM events")

        assert service.sent == [], "MySQL ran the statement with the time zone left out"
        service.athena.execute.assert_awaited_once()
        assert "Asia/Shanghai" in service.athena.execute.await_args.args[0]

    async def test_postgresql_runs_it_with_the_time_zone(self, events_on_every_engine) -> None:
        service = events_on_every_engine["PostgreSQL"]

        out = await service.ask("SELECT id, CAST(d AS TIMESTAMP) AT TIME ZONE 'Asia/Shanghai' AS local FROM events")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert "AT TIME ZONE 'Asia/Shanghai'" in service.sent[0]

    async def test_sql_server_is_not_handed_a_select_list_without_its_split_part(self, events_on_every_engine) -> None:
        service = events_on_every_engine["SQL Server"]

        await service.ask("SELECT id, split_part(name, ' ', 1) AS first_name FROM events")

        assert service.sent == [], "SQL Server ran the statement with one item of its select list missing"
        service.athena.execute.assert_awaited_once()

    async def test_what_those_engines_can_be_written_still_runs_on_them(self, events_on_every_engine) -> None:
        for engine, service in events_on_every_engine.items():
            out = await service.ask("SELECT COUNT(*) AS n, MAX(amount) AS largest FROM events WHERE d IS NOT NULL")

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert (out.rows[0]["n"], Decimal(out.rows[0]["largest"])) == (3, Decimal(20)), engine
