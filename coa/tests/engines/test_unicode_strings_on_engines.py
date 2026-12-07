# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

r"""A ``U&'...'`` string on the engines: the rows whose value is the string it stands for.

``U&'\5DF2\652F\4ED8'`` is ``已支付``. An engine handed
``'已支付'`` in its place compares with that: no row matches, and no
engine says so.
"""

# ruff: noqa: F811  (a fixture imported from another test module is named again by each test that takes it)

from __future__ import annotations

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

from .test_direct_route import (  # noqa: F401  (fixtures)
    Service,
    mysql_two_databases,
    postgres_sales,
    sql_server_sales,
)

pytestmark = pytest.mark.integ

PAID = r"U&'\5DF2\652F\4ED8'"  # 已支付


class TestAUnicodeStringIsTheStringItStandsFor:
    async def test_a_filter_matches_the_rows_with_that_value(
        self, postgres_sales: Service, mysql_two_databases: Service, sql_server_sales: Service
    ) -> None:
        for service in (postgres_sales, mysql_two_databases, sql_server_sales):
            escaped = await service.ask(f"SELECT COUNT(*) AS n FROM orders WHERE status = {PAID}")
            plain = await service.ask("SELECT COUNT(*) AS n FROM orders WHERE status = '已支付'")

            assert escaped.status is SqlExecutionStatus.OK, escaped.reason
            assert escaped.rows == plain.rows == [{"n": 2}]
            assert "\\u" not in service.sent[-2] and "已支付" in service.sent[-2]

    async def test_the_value_comes_back_as_the_characters(
        self, postgres_sales: Service, mysql_two_databases: Service, sql_server_sales: Service
    ) -> None:
        for service in (postgres_sales, mysql_two_databases, sql_server_sales):
            out = await service.ask(f"SELECT {PAID} AS s, U&'it''s #5DDD' UESCAPE '#' AS t FROM orders WHERE id = 1")

            assert out.status is SqlExecutionStatus.OK, out.reason
            assert out.rows == [{"s": "已支付", "t": "it's 川"}]

    async def test_a_string_trino_refuses_reaches_no_engine(
        self, postgres_sales: Service, mysql_two_databases: Service, sql_server_sales: Service
    ) -> None:
        for service in (postgres_sales, mysql_two_databases, sql_server_sales):
            out = await service.ask(r"SELECT COUNT(*) AS n FROM orders WHERE status = U&'\zz'")

            assert out.status is not SqlExecutionStatus.OK
            assert service.sent == []
            service.athena.execute.assert_not_awaited()
