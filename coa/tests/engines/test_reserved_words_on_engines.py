# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Every reserved word of SQL Server and of PostgreSQL as a name, on the engine.

Unquoted, ``SELECT MAX(amount) AS top FROM orders`` is "Incorrect syntax near the
keyword 'top'" on SQL Server. Each word of the two lists (``reserved_words``) is used
here as the name of a column, read back by that name: the engine runs every one,
and the list holds no word the engine takes as a plain name anyway but few.
"""

# ruff: noqa: F811  (a fixture imported from another test module is named again by each test that takes it)

from __future__ import annotations

from typing import Any

import pytest
from coa_serve.clients.db_adapters import reserved_words
from coa_serve.sql_execution import SqlExecutionStatus

from .conftest import Engine
from .test_direct_route import Service, postgres_sales, sql_server_sales  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integ


def _runs_bare(connection: Any, sql: str) -> bool:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        cursor.fetchall()
        return True
    except Exception:  # noqa: BLE001  (each driver has its own error)
        connection.rollback()
        return False
    finally:
        cursor.close()


async def _every_word_is_a_name(service: Service, words: frozenset[str]) -> None:
    failed = {}
    for word in sorted(words):
        out = await service.ask(f"SELECT x.{word} FROM (SELECT id AS {word} FROM orders) AS x ORDER BY 1 DESC")
        if out.status is not SqlExecutionStatus.OK or list(out.rows[0]) != [word]:
            failed[word] = out.reason or out.rows[:1]
    assert failed == {}


class TestEveryReservedWordIsWrittenAsAName:
    async def test_sql_server(self, sql_server_sales: Service) -> None:
        # Words the statement's own dialect cannot have as a bare name are quoted by whoever wrote it.
        await _every_word_is_a_name(sql_server_sales, reserved_words.SQL_SERVER - _NOT_A_BARE_NAME_IN_TRINO)

    async def test_postgresql(self, postgres_sales: Service) -> None:
        await _every_word_is_a_name(postgres_sales, reserved_words.POSTGRESQL - _NOT_A_BARE_NAME_IN_TRINO)

    async def test_the_statement_that_failed(self, sql_server_sales: Service) -> None:
        out = await sql_server_sales.ask("SELECT MAX(amount) AS top, COUNT(*) AS percent FROM orders")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert list(out.rows[0]) == ["top", "percent"]
        assert "AS [top]" in sql_server_sales.sent[0]

    async def test_order_by_user_sorts_by_the_column_on_postgresql(self, postgres_sales: Service) -> None:
        """Without quotes PostgreSQL reads ``user`` as the session's user name: every row equal, no order."""
        out = await postgres_sales.ask("SELECT status AS user, amount FROM orders ORDER BY user DESC, amount")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert [row["user"] for row in out.rows] == ["已支付", "已支付", "已取消"]


class TestTheWordsAreReservedOnTheEngine:
    """The list against the engine: bare, most of the words are no name there."""

    def test_sql_server_refuses_most_of_them_bare(self, sqlserver: Engine) -> None:
        connection = sqlserver.admin("master")
        accepted = {word for word in reserved_words.SQL_SERVER if _runs_bare(connection, f"SELECT 1 AS {word}")}
        connection.close()

        # A reserved word is one the engine may refuse somewhere, not everywhere: after AS a few pass.
        assert len(accepted) <= 5, sorted(accepted)


# Reserved in Trino as well (the parser of the statement's dialect takes none of them as a bare alias).
_NOT_A_BARE_NAME_IN_TRINO = reserved_words._words(  # noqa: SLF001
    """
    all alter and as between by case cast create cross current_date current_time current_timestamp current_user
    current_catalog current_schema current_role delete distinct drop else end escape except execute exists false
    fetch for from full group having in inner insert intersect into is join left like limit localtime
    localtimestamp natural not null on or order outer right select session_user some table then true union
    unnest using values when where with array asc desc offset only primary references constraint check default
    foreign unique any both leading trailing lateral window analyze analyse nullif coalesce convert try_convert
    if set update merge to of over pivot unpivot tablesample collate column current grant revoke commit rollback
    begin declare exec return while open close print use view trigger index
    """
)
