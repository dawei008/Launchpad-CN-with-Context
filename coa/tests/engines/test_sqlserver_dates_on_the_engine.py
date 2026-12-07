# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A date and an interval, and the current date, run by SQL Server; PostgreSQL and MySQL beside it.

``d - INTERVAL '7' DAY`` sent as written fails on SQL Server ("Incorrect syntax
near '7'"), and ``d = current_date`` sent as ``GETDATE()`` matches nothing there (it
is compared with the moment the statement runs). The three engines answer the same
questions alike.
"""

from __future__ import annotations

import datetime
import secrets
from typing import Any

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

from .conftest import Engine, execute_all
from .test_direct_route import Service

pytestmark = pytest.mark.integ


@pytest.fixture
async def visits_on_every_engine(postgres: Engine, mysql: Engine, sqlserver: Engine, monkeypatch: pytest.MonkeyPatch):
    """``visits (id, d, ts)``: today, three days ago, ten days ago, and the last day of a 31-day month."""
    suffix = secrets.token_hex(4)
    reader, password = f"coa_reader_{suffix}", f"Rr1!{secrets.token_hex(12)}"
    services: dict[str, Service] = {}

    schema = f"vi_{suffix}"
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {schema}",
            f"CREATE TABLE {schema}.visits (id int PRIMARY KEY, d date, ts timestamp)",
            f"INSERT INTO {schema}.visits VALUES (1, CURRENT_DATE, LOCALTIMESTAMP),"
            " (2, CURRENT_DATE - 3, LOCALTIMESTAMP - INTERVAL '3 days'),"
            " (3, CURRENT_DATE - 10, LOCALTIMESTAMP - INTERVAL '10 days'),"
            " (4, DATE '2026-01-31', TIMESTAMP '2026-01-31 23:30:00')",
            f"CREATE ROLE {reader} LOGIN PASSWORD '{password}'",
            f"GRANT USAGE ON SCHEMA {schema} TO {reader}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {reader}",
        ],
    )
    admin.close()
    services["PostgreSQL"] = Service(
        monkeypatch, engine="POSTGRESQL", port=postgres.port, database="postgres", user=reader, password=password,
        tables=[(schema, "visits")], search_path=schema,
    )  # fmt: skip

    database = f"vi_{suffix}"
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database} CHARACTER SET utf8mb4",
            f"CREATE TABLE {database}.visits (id int PRIMARY KEY, d date, ts datetime)",
            f"INSERT INTO {database}.visits VALUES (1, CURRENT_DATE, NOW()),"
            " (2, CURRENT_DATE - INTERVAL 3 DAY, NOW() - INTERVAL 3 DAY),"
            " (3, CURRENT_DATE - INTERVAL 10 DAY, NOW() - INTERVAL 10 DAY),"
            " (4, '2026-01-31', '2026-01-31 23:30:00')",
            f"CREATE USER '{reader}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {database}.* TO '{reader}'@'%'",
        ],
    )
    admin.close()
    services["MySQL"] = Service(
        monkeypatch, engine="MYSQL", port=mysql.port, database=database, user=reader, password=password,
        tables=[(database, "visits")],
    )  # fmt: skip

    admin = sqlserver.admin("master")
    execute_all(admin, [f"CREATE DATABASE {database}", f"CREATE LOGIN {reader} WITH PASSWORD = '{password}'"])
    admin.close()
    owner = sqlserver.admin(database)
    execute_all(
        owner,
        [
            f"CREATE USER {reader} FOR LOGIN {reader}",
            "CREATE TABLE dbo.visits (id int PRIMARY KEY, d date, ts datetime2)",
            "INSERT INTO dbo.visits VALUES (1, CAST(GETDATE() AS DATE), GETDATE()),"
            " (2, DATEADD(DAY, -3, CAST(GETDATE() AS DATE)), DATEADD(DAY, -3, GETDATE())),"
            " (3, DATEADD(DAY, -10, CAST(GETDATE() AS DATE)), DATEADD(DAY, -10, GETDATE())),"
            " (4, '2026-01-31', '2026-01-31 23:30:00')",
            f"GRANT SELECT ON SCHEMA::dbo TO {reader}",
        ],
    )
    owner.close()
    services["SQL Server"] = Service(
        monkeypatch, engine="SQLSERVER", port=sqlserver.port, database=database, user=reader, password=password,
        tables=[("dbo", "visits")],
    )  # fmt: skip

    yield services
    for service in services.values():
        await service.close()


def _ids(outcome: Any) -> list[int]:
    return sorted(row["id"] for row in outcome.rows)


def _day(value: Any) -> datetime.date:
    return value.date() if isinstance(value, datetime.datetime) else value


class TestDatesOnTheEngines:
    @pytest.mark.parametrize("grant", [{}, {"tableAllowlist": ["visits"]}], ids=["anyone", "restricted"])
    async def test_today_is_a_day(self, visits_on_every_engine, grant) -> None:
        """Compared with the moment the statement runs, the date matches no row, and there is no error."""
        for engine, service in visits_on_every_engine.items():
            out = await service.ask("SELECT id FROM visits WHERE d = current_date", **grant)

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _ids(out) == [1], engine

    @pytest.mark.parametrize("grant", [{}, {"tableAllowlist": ["visits"]}], ids=["anyone", "restricted"])
    async def test_the_last_seven_days(self, visits_on_every_engine, grant) -> None:
        """``current_date - INTERVAL '7' DAY``: SQL Server has no interval constant."""
        for engine, service in visits_on_every_engine.items():
            out = await service.ask(
                "SELECT id FROM visits WHERE d > current_date - INTERVAL '7' DAY AND d <= current_date", **grant
            )

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _ids(out) == [1, 2], engine
            service.athena.execute.assert_not_awaited()

    async def test_a_month_after_the_last_day_of_january_is_the_last_day_of_february(
        self, visits_on_every_engine
    ) -> None:
        for engine, service in visits_on_every_engine.items():
            out = await service.ask(
                "SELECT d + INTERVAL '1' MONTH AS due, d - INTERVAL '1' DAY AS eve, ts + INTERVAL '90' MINUTE AS later "
                "FROM visits WHERE id = 4"
            )

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            row = out.rows[0]
            assert (_day(row["due"]), _day(row["eve"])) == (datetime.date(2026, 2, 28), datetime.date(2026, 1, 30)), (
                engine
            )
            assert row["later"] == datetime.datetime(2026, 2, 1, 1, 0), engine

    async def test_the_moment_stays_the_moment(self, visits_on_every_engine) -> None:
        for engine, service in visits_on_every_engine.items():
            out = await service.ask("SELECT id FROM visits WHERE ts > now() - INTERVAL '5' DAY AND ts <= now()")

            assert out.status is SqlExecutionStatus.OK, (engine, out.reason)
            assert _ids(out) == [1, 2], engine
