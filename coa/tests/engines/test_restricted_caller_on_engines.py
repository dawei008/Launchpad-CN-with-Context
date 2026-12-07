# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant restricts tables or columns, on the real engines.

For such a caller the engine is handed the text written once from the tree the
grant was judged on (``coa_serve.tier2.engine_text``). These tests run that text:
it must answer what the same statement answers for a caller without a
restriction, and the engine must be handed it as it was judged, to the byte.
"""

# ruff: noqa: F811  (a fixture imported from another test module is named again by each test that takes it)

from __future__ import annotations

import re
import secrets
from typing import Any

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

from .conftest import Engine, execute_all
from .test_direct_route import (  # noqa: F401  (fixtures)
    Service,
    mysql_two_databases,
    postgres_sales,
    sql_server_sales,
)

pytestmark = pytest.mark.integ

# Neither grant keeps anything of these statements from the caller: what differs is how the statement is run.
GRANTS: dict[str, dict[str, Any]] = {
    "columns": {"columnDenylist": {"orders": ["internal_note"]}},
    "tables": {"tableAllowlist": ["orders", "customers"]},
}

# As the writers write them (Trino's dialect, tables by name), over the ``orders`` every fixture has.
ORDINARY = [
    "SELECT COUNT(*) AS n, SUM(amount) AS total FROM orders",
    "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC, status",
    "SELECT status, SUM(amount) * 1.1 AS taxed FROM orders GROUP BY status ORDER BY status",
    "SELECT id, CASE WHEN amount > 500 THEN 'big' ELSE 'small' END AS size FROM orders ORDER BY id",
    "SELECT id, ROW_NUMBER() OVER (PARTITION BY status ORDER BY amount DESC) AS place FROM orders ORDER BY id",
    "WITH paid AS (SELECT id, amount FROM orders WHERE status = '已支付') "
    "SELECT COUNT(*) AS n, MAX(amount) AS largest FROM paid",
    "SELECT id FROM orders WHERE amount > (SELECT AVG(amount) FROM orders) ORDER BY id",
    "SELECT DISTINCT status FROM orders ORDER BY status",
    "SELECT id FROM orders WHERE status IN ('已支付', 'paid') AND amount BETWEEN 100 AND 7000 ORDER BY id",
    "SELECT id FROM orders WHERE status LIKE '已%' ORDER BY id DESC LIMIT 2",
    "SELECT status FROM orders GROUP BY status HAVING SUM(amount) > 1000 ORDER BY status",
    "SELECT NULLIF(status, '已取消') AS s, COUNT(*) AS n FROM orders GROUP BY NULLIF(status, '已取消') ORDER BY s",
    "SELECT status AS s, ROUND(AVG(amount), 2) AS mean FROM orders GROUP BY 1 ORDER BY 1 DESC",
    "SELECT o.id, p.total FROM orders AS o JOIN (SELECT status, SUM(amount) AS total FROM orders GROUP BY status) "
    "AS p ON p.status = o.status ORDER BY o.id",
    "SELECT id, amount FROM orders ORDER BY amount DESC, id",
    # A constant with a colon: the SQL toolkit would read ``:b`` as a bind parameter.
    "SELECT id, 'a :b' AS k, '{\"k\":1}' AS j FROM orders ORDER BY id",
]


# ``WITH _coa_cte_1_0123456789 AS (...) ... FROM _coa_cte_1_0123456789 AS paid``: back to the name asked.
_CTE_NAME = re.compile(r"_coa_cte_\d+_[0-9a-f]{10}( AS (\w+))?")


def _as_asked(match: re.Match[str]) -> str:
    return match.group(2) or "paid"


def _rows(outcome: Any) -> list[tuple[Any, ...]]:
    return [tuple(row.values()) for row in outcome.rows]


async def _same_for_a_restricted_caller(service: Service, statements: list[str]) -> None:
    for sql in statements:
        everyone = await service.ask(sql)
        assert everyone.status is SqlExecutionStatus.OK, (sql, everyone.reason)
        handed_to_everyone = service.sent[-1]
        for name, grant in GRANTS.items():
            sent_before = len(service.sent)

            restricted = await service.ask(sql, **grant)

            assert restricted.status is SqlExecutionStatus.OK, (name, sql, restricted.reason)
            assert _rows(restricted) == _rows(everyone), (name, sql)
            assert [list(row) for row in restricted.rows] == [list(row) for row in everyone.rows], (name, sql)
            # One statement reached the engine: the text everyone's statement was written as, except that
            # each CTE has a name of its own, which no stored table has, and is read under the old one.
            [handed] = service.sent[sent_before:]
            assert _CTE_NAME.sub(_as_asked, handed) == handed_to_everyone, (name, sql)
            assert bool(_CTE_NAME.search(handed)) is ("WITH " in sql), (name, sql)
    service.athena.execute.assert_not_awaited()


class TestTheSameAnswerAsWithoutARestriction:
    async def test_postgresql(self, postgres_sales: Service) -> None:
        await _same_for_a_restricted_caller(postgres_sales, ORDINARY)

    async def test_mysql(self, mysql_two_databases: Service) -> None:
        await _same_for_a_restricted_caller(mysql_two_databases, ORDINARY)

    async def test_sql_server(self, sql_server_sales: Service) -> None:
        await _same_for_a_restricted_caller(
            sql_server_sales,
            [
                *ORDINARY,
                # What the adapter does to the tree for this engine is in what is judged and written.
                "SELECT date_trunc('month', order_date) AS m, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY 1",
                "SELECT year(order_date) AS y, month(order_date) AS m, SUM(amount) AS total FROM orders "
                "GROUP BY year(order_date), month(order_date) ORDER BY 1, 2",
                "SELECT c.city, SUM(o.amount) AS total FROM orders AS o JOIN customers AS c "
                "ON c.id = o.customer_id GROUP BY c.city ORDER BY total DESC",
            ],
        )

    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_subtotals_followed_by_the_row_cap(
        self, postgres_sales: Service, sql_server_sales: Service, grant: str
    ) -> None:
        """``GROUP BY ROLLUP (...)`` with the cap right behind it is read, judged and run (``grouping_keys``)."""
        for service in (postgres_sales, sql_server_sales):
            sql = "SELECT status, COUNT(*) AS n FROM orders GROUP BY ROLLUP (status)"

            everyone = await service.ask(sql)
            restricted = await service.ask(sql, **GRANTS[grant])

            assert everyone.status is SqlExecutionStatus.OK, everyone.reason
            assert restricted.status is SqlExecutionStatus.OK, restricted.reason
            assert sorted(_rows(restricted), key=repr) == sorted(_rows(everyone), key=repr)
            subtotal = sum(row["n"] for row in everyone.rows if row["status"] is not None)
            assert (None, subtotal) in _rows(everyone)


class TestWhatTheEngineIsHanded:
    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_no_comment_of_the_statement(
        self, postgres_sales: Service, mysql_two_databases: Service, sql_server_sales: Service, grant: str
    ) -> None:
        """A comment is in the text and in no check; the engines differ in what they read as one."""
        for service in (postgres_sales, mysql_two_databases, sql_server_sales):
            out = await service.ask("SELECT COUNT(*) AS n /* how many */ FROM orders -- all of them", **GRANTS[grant])

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert "how many" not in service.sent[-1] and "all of them" not in service.sent[-1]
            assert "--" not in service.sent[-1] and "/*" not in service.sent[-1]

    @pytest.mark.parametrize("grant", sorted(GRANTS))
    async def test_a_statement_the_writer_adds_a_query_to_goes_to_athena(
        self, sql_server_sales: Service, grant: str
    ) -> None:
        """T-SQL caps a set operation by wrapping it (``SELECT TOP n * FROM (...) AS _l_0``): not the judged tree."""
        sql = "SELECT id FROM orders WHERE status = 'paid' UNION ALL SELECT id FROM orders WHERE status = N'已取消'"

        everyone = await sql_server_sales.ask(sql)
        handed = len(sql_server_sales.sent)
        await sql_server_sales.ask(sql, **GRANTS[grant])

        assert everyone.status is SqlExecutionStatus.OK, everyone.reason
        assert sorted(_rows(everyone)) == [(3,), (4,)]
        assert len(sql_server_sales.sent) == handed, "the wrapped text reached SQL Server for a restricted caller"
        sql_server_sales.athena.execute.assert_awaited_once()
        assert sql_server_sales.athena.execute.await_args.kwargs.get("judge") is not None

    async def test_a_denied_column_reaches_no_engine(
        self, postgres_sales: Service, mysql_two_databases: Service, sql_server_sales: Service
    ) -> None:
        grant = {"columnDenylist": {"orders": ["amount"]}}
        for service in (postgres_sales, mysql_two_databases, sql_server_sales):
            for sql in (
                "SELECT amount FROM orders",
                "SELECT id FROM orders ORDER BY amount",
                "SELECT COUNT(*) AS n FROM orders WHERE amount > 1000",
                "SELECT o.* FROM orders AS o",
                "SELECT date_trunc(amount, CURRENT_DATE) AS d FROM orders",
            ):
                out = await service.ask(sql, **grant)

                assert out.status is SqlExecutionStatus.DENIED, (sql, out.status)
            assert service.sent == []
            service.athena.execute.assert_not_awaited()


@pytest.fixture
async def postgres_people(postgres: Engine, monkeypatch: pytest.MonkeyPatch):
    """A table with two columns whose names differ by a backslash before the colon."""
    schema, user, password = f"hr_{secrets.token_hex(4)}", f"coa_reader_{secrets.token_hex(4)}", secrets.token_hex(16)
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {schema}",
            f'CREATE TABLE {schema}.people (id int PRIMARY KEY, name text, "pii:ssn" text, "pii\\:ssn" text)',
            f"INSERT INTO {schema}.people VALUES (1, '张三', 'DENIED-VALUE-1', 'open-1'),"
            " (2, '李四', 'DENIED-VALUE-2', 'open-2')",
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
        tables=[(schema, "people")],
        search_path=schema,
    )
    yield service
    await service.close()


@pytest.fixture
async def mysql_people(mysql: Engine, monkeypatch: pytest.MonkeyPatch):
    suffix = secrets.token_hex(4)
    database, user, password = f"hr_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)
    admin = mysql.admin(None)  # type: ignore[arg-type]
    execute_all(
        admin,
        [
            f"CREATE DATABASE {database} CHARACTER SET utf8mb4",
            f"CREATE TABLE {database}.people (id int PRIMARY KEY, name varchar(50), `pii:ssn` varchar(20),"
            " `pii\\:ssn` varchar(20))",
            f"INSERT INTO {database}.people VALUES (1, '张三', 'DENIED-VALUE-1', 'open-1'),"
            " (2, '李四', 'DENIED-VALUE-2', 'open-2')",
            f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}'",
            f"GRANT SELECT ON {database}.* TO '{user}'@'%'",
        ],
    )
    admin.close()
    service = Service(
        monkeypatch, engine="MYSQL", port=mysql.port, database=database, user=user, password=password,
        tables=[(database, "people")],
    )  # fmt: skip
    yield service
    await service.close()


class TestNothingReadsTheTextAgainBelowTheJudgment:
    """The SQL toolkit must not write ``\\:`` as ``:`` after the statement has been judged.

    ``"pii\\:ssn"`` is a name the grant does not deny; ``"pii:ssn"`` is one it does.
    The statement reaches the driver as judged.
    """

    GRANT = {"columnDenylist": {"people": ["pii:ssn"]}}
    ASKED = 'SELECT id, "pii\\:ssn" AS v FROM people ORDER BY id'

    async def _the_engine_reads_the_name_that_was_judged(self, service: Service) -> None:
        out = await service.ask(self.ASKED, **self.GRANT)
        denied = await service.ask('SELECT id, "pii:ssn" AS v FROM people ORDER BY id', **self.GRANT)

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [row["v"] for row in out.rows] == ["open-1", "open-2"]
        assert "DENIED-VALUE" not in repr(out.rows)
        assert "pii\\:ssn" in service.sent[0]
        assert denied.status is SqlExecutionStatus.DENIED
        assert len(service.sent) == 1

    async def test_postgresql(self, postgres_people: Service) -> None:
        await self._the_engine_reads_the_name_that_was_judged(postgres_people)

    async def test_mysql_refuses_a_restricted_caller_such_a_name(self, mysql_people: Service) -> None:
        """Where names are compared by collation, a name that is not plain is closed to such a caller."""
        out = await mysql_people.ask(self.ASKED, **self.GRANT)

        assert out.status is SqlExecutionStatus.DENIED
        assert mysql_people.sent == []

    async def test_a_caller_without_a_restriction_reads_the_same_column(
        self, postgres_people: Service, mysql_people: Service
    ) -> None:
        for service in (postgres_people, mysql_people):
            out = await service.ask(self.ASKED)

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert [row["v"] for row in out.rows] == ["open-1", "open-2"]
            assert "pii\\:ssn" in service.sent[0]
