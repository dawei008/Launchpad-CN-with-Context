# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""No result column is lost because another column has its name.

A row is a mapping from column name to value. SQL Server names an expression
without an alias ``""``, PostgreSQL and Redshift name it ``?column?``, and every
engine returns ``id`` twice for ``SELECT a.id, b.id``: as keys of one row, two
such columns would be one value. ``SELECT MAX(amount), MIN(amount)`` would come
back from SQL Server as ``{"": 320}``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.clients import athena, redshift_data
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import result_column_names, rows_by_column
from coa_serve.clients.db_adapters import mysql, postgres, sqlserver
from coa_serve.clients.db_adapters.base import DBCredentials
from coa_serve.clients.db_adapters.mysql import MySQLAdapter
from coa_serve.clients.db_adapters.postgres import PostgresAdapter, RedshiftAdapter
from coa_serve.clients.db_adapters.sqlserver import SqlServerAdapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor

pytestmark = pytest.mark.unit


class TestTheRule:
    @pytest.mark.parametrize(
        ("given", "named"),
        [
            (["id", "name"], ["id", "name"]),
            # SQL Server: SELECT MAX(amount), MIN(amount)
            (["", ""], ["_col0", "_col1"]),
            (["n", "", "total", None], ["n", "_col1", "total", "_col3"]),
            # PostgreSQL and Redshift: SELECT 1, 2
            (["?column?", "?column?"], ["?column?", "?column?_1"]),
            # SELECT a.id, b.id, a.name
            (["id", "id", "name"], ["id", "id_1", "name"]),
            (["max", "min", "max"], ["max", "min", "max_2"]),
            # The name a column would be given is another column's own name.
            (["id", "id", "id_1"], ["id", "id_1_", "id_1"]),
            (["", "_col0"], ["_col0_", "_col0"]),
            ([], []),
        ],
    )
    def test_names(self, given, named):
        assert result_column_names(given) == named
        assert len(set(named)) == len(named)

    def test_every_value_of_a_record_is_kept(self):
        columns = result_column_names(["", ""])
        assert rows_by_column(columns, [(6400, 320)]) == [{"_col0": 6400, "_col1": 320}]

    def test_a_record_of_another_width_is_an_error_not_a_shorter_row(self):
        with pytest.raises(ValueError):
            rows_by_column(["a", "b"], [(1, 2, 3)])


def _sqlalchemy_engine(keys: list[str], records: list[tuple]) -> MagicMock:
    """An async SQLAlchemy engine whose every statement returns ``keys`` and ``records``."""
    result = MagicMock()
    result.keys.return_value = keys
    result.fetchall.return_value = records
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    # The statement itself goes to the driver as it is (``send_as_it_is``).
    db.execution_options = AsyncMock(return_value=db)
    db.exec_driver_sql = AsyncMock(return_value=result)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=db)
    transaction.__aexit__ = AsyncMock(return_value=False)
    engine = MagicMock()
    engine.begin.return_value = transaction
    return engine


class TestEveryExecutor:
    async def test_sql_server_two_expressions_without_an_alias(self):
        cursor = MagicMock()
        cursor.description = [("",), ("",)]
        cursor.fetchall.return_value = [(6400, 320)]
        connection = MagicMock()
        connection.cursor.return_value = cursor
        fake = MagicMock()
        fake.connect.return_value = connection
        creds = DBCredentials(username="u", password="p", host="h", port=1433, database="db", engine_type="SQLSERVER")

        with patch.dict(sys.modules, {"pytds": fake}):
            rows, columns = await SqlServerAdapter().run(creds, "SELECT MAX(a), MIN(a) FROM t", None, 10, schema="")

        assert columns == ["_col0", "_col1"]
        assert rows == [{"_col0": 6400, "_col1": 320}]

    @pytest.mark.parametrize("adapter", [PostgresAdapter(), RedshiftAdapter()], ids=["postgresql", "redshift"])
    async def test_postgresql_family_two_expressions_without_an_alias(self, adapter, monkeypatch):
        monkeypatch.setattr(adapter, "_refuse_functions_written_as_fields", AsyncMock(), raising=False)
        engine = _sqlalchemy_engine(["?column?", "?column?"], [(6400, 320)])

        rows, columns = await adapter.run(engine, "SELECT 6400, 320", None, 10, "public")

        assert columns == ["?column?", "?column?_1"]
        assert rows == [{"?column?": 6400, "?column?_1": 320}]

    async def test_mysql_the_same_column_of_two_tables(self):
        engine = _sqlalchemy_engine(["id", "id", "name"], [(1, 7, "acme")])

        rows, columns = await MySQLAdapter().run(engine, "SELECT a.id, b.id, a.name FROM a JOIN b", None, 10, "")

        assert columns == ["id", "id_1", "name"]
        assert rows == [{"id": 1, "id_1": 7, "name": "acme"}]

    async def test_athena_the_same_column_of_two_tables(self):
        with patch("boto3.client") as boto, patch("boto3.resource"):
            client = MagicMock()
            boto.return_value = client
            client.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "id"}, {"Name": "id"}]},
                    "Rows": [
                        {"Data": [{"VarCharValue": "id"}, {"VarCharValue": "id"}]},
                        {"Data": [{"VarCharValue": "1"}, {"VarCharValue": "7"}]},
                    ],
                }
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            rows, columns, _ = await executor._get_results("query-1", 10)

        assert columns == ["id", "id_1"]
        assert rows == [{"id": "1", "id_1": "7"}]

    async def test_redshift_data_api_two_expressions_without_an_alias(self):
        client = MagicMock()
        client.get_statement_result.return_value = {
            "ColumnMetadata": [{"label": "?column?"}, {"name": "?column?"}],
            "Records": [[{"longValue": 6400}, {"longValue": 320}]],
        }
        with patch("boto3.client", return_value=client):
            executor = RedshiftDataAPIExecutor(sources_registry=MagicMock(), region="us-east-1")
        executor._client = client

        rows, columns, _ = await executor._get_results("statement-1", 10)

        assert columns == ["?column?", "?column?_1"]
        assert rows == [{"?column?": 6400, "?column?_1": 320}]

    @pytest.mark.parametrize("module", [sqlserver, mysql, postgres, athena, redshift_data])
    def test_names_its_columns_through_the_one_function(self, module):
        """A new executor, or a rewrite of one, that builds rows from the engine's own names fails here."""
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "result_column_names(" in source
        assert "dict(row._mapping)" not in source
        assert "dict(zip(columns, row" not in source
