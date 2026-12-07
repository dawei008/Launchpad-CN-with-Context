# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A scan records which relations are views.

A view returns columns of other relations under names of its own. Serve's SQL
firewall lets a caller with a column restriction read a registered view only when
the grant has an entry for that view, and it tells a view by the ``format`` the
scan stored (``coa_common.constants.VIEW_FORMATS``). Glue stores its table type
(``VIRTUAL_VIEW``) there already; the JDBC connectors write ``VIEW``.
"""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import JDBC_VIEW_FORMAT, VIEW_FORMATS
from coa_sources.database.connectors.dialects import (
    DISCOVERY_ENGINES,
    Dialect,
    OracleDialect,
    PostgresDialect,
    get_dialect,
)
from coa_sources.database.connectors.jdbc import JdbcConnector

from .test_dialects import _Conn

pytestmark = pytest.mark.unit

# The driver is not installed where the unit tests run; the other JDBC suites stand it in the same way.
_pg8000 = sys.modules.setdefault("pg8000", MagicMock())


def test_the_format_a_jdbc_scan_writes_is_one_serve_reads_as_a_view():
    assert JDBC_VIEW_FORMAT in VIEW_FORMATS
    # What the Glue connector stores for a view without a classification: Glue's table type.
    assert "VIRTUAL_VIEW" in VIEW_FORMATS


def test_the_views_come_from_the_listing_the_tables_come_from():
    conn = _Conn(lambda sql, p: [("v1",)] if "information_schema.tables" in sql else [])

    assert PostgresDialect().list_views(conn, "public") == ["v1"]

    sql, params = conn.cursor_obj.calls[0]
    assert "table_type = 'VIEW'" in sql and params == ("public",)


def test_oracle_lists_its_views():
    conn = _Conn(lambda sql, p: [("EMP_V",)] if "all_views" in sql and "all_tables" not in sql else [])

    assert OracleDialect().list_views(conn, "HR") == ["EMP_V"]
    assert conn.cursor_obj.calls[0][1] == {"owner": "HR"}


@pytest.mark.parametrize("engine", sorted(DISCOVERY_ENGINES))
def test_every_engine_a_scan_connects_to_says_which_relations_are_views(engine):
    """A dialect that inherits the base method cannot say, and its scan fails rather than record a view as a table."""
    assert type(get_dialect(engine)).list_views is not Dialect.list_views


def test_a_dialect_that_cannot_say_fails():
    with pytest.raises(NotImplementedError):
        Dialect().list_views(MagicMock(), "public")


class TestTheJdbcScan:
    CONFIG = {
        "host": "db.example.com",
        "port": 5432,
        "engine": "POSTGRESQL",
        "database_name": "testdb",
        "credential_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:db-creds",
        "region": "us-east-1",
    }

    @staticmethod
    def _connection(*, views_fail: bool = False):
        conn = MagicMock()

        def make_cursor():
            cursor = MagicMock()
            state = {"sql": ""}

            def execute(sql, params=()):
                state["sql"] = sql.lower()
                if views_fail and "table_type = 'view'" in state["sql"]:
                    raise RuntimeError("permission denied")

            def fetchall():
                sql = state["sql"]
                if "from information_schema.schemata" in sql:
                    return [("sales",)]
                if "table_type = 'view'" in sql:
                    return [("customers_v",)]
                if "from information_schema.tables" in sql:
                    return [("customers",), ("customers_v",)]
                if "from information_schema.columns" in sql:
                    return [("customers", "ssn", "text", "YES"), ("customers_v", "tax_code", "text", "YES")]
                return []

            cursor.execute.side_effect = execute
            cursor.fetchall.side_effect = fetchall
            return cursor

        conn.cursor.side_effect = make_cursor
        return conn

    def _scan(self, mock_boto3, connection):
        secret = {"SecretString": json.dumps({"username": "u", "password": "p"})}
        mock_boto3.Session.return_value.client.return_value.get_secret_value.return_value = secret
        _pg8000.connect.return_value = connection
        return JdbcConnector().discover_metadata(self.CONFIG)

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_a_view_is_recorded_as_one_and_a_table_is_not(self, mock_boto3):
        result = self._scan(mock_boto3, self._connection())

        assert {t.name: t.technical_metadata.format for t in result.tables} == {
            "customers": "",
            "customers_v": JDBC_VIEW_FORMAT,
        }

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_a_listing_of_views_that_fails_ends_the_scan(self, mock_boto3):
        """Not best-effort: without it a view would be stored as a table."""
        with pytest.raises(RuntimeError, match="permission denied"):
            self._scan(mock_boto3, self._connection(views_fail=True))


class TestTheGlueScan:
    @patch("coa_sources.database.connectors.glue_catalog.boto3")
    def test_a_view_is_stored_under_glue_s_table_type(self, mock_boto3):
        """An Athena view has no classification: what is stored as its format is ``VIRTUAL_VIEW``."""
        from coa_sources.database.connectors.glue_catalog import GlueCatalogConnector

        columns = [{"Name": "tax_code", "Type": "string", "Comment": ""}]
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {
                "TableList": [
                    {
                        "Name": "customers_v",
                        "TableType": "VIRTUAL_VIEW",
                        "Parameters": {"presto_view": "true", "comment": "Presto View"},
                        "StorageDescriptor": {"Columns": columns},
                    },
                    {
                        "Name": "customers",
                        "TableType": "EXTERNAL_TABLE",
                        "Parameters": {"classification": "parquet"},
                        "StorageDescriptor": {"Location": "s3://bucket/customers/", "Columns": columns},
                    },
                ]
            }
        ]
        mock_boto3.client.return_value.get_paginator.return_value = paginator

        result = GlueCatalogConnector().discover_metadata({"database_name": "sales", "region": "us-east-1"})

        formats = {t.name: t.technical_metadata.format for t in result.tables}
        assert formats == {"customers_v": "VIRTUAL_VIEW", "customers": "parquet"}
        assert formats["customers_v"] in VIEW_FORMATS and formats["customers"] not in VIEW_FORMATS

    @patch("coa_sources.database.connectors.glue_catalog.boto3")
    def test_a_view_that_carries_a_classification_is_still_a_view(self, mock_boto3):
        from coa_sources.database.connectors.glue_catalog import GlueCatalogConnector

        paginator = MagicMock()
        paginator.paginate.return_value = [
            {
                "TableList": [
                    {
                        "Name": "customers_v",
                        "TableType": "VIRTUAL_VIEW",
                        "Parameters": {"classification": "parquet"},
                        "StorageDescriptor": {"Columns": [{"Name": "tax_code", "Type": "string", "Comment": ""}]},
                    }
                ]
            }
        ]
        mock_boto3.client.return_value.get_paginator.return_value = paginator

        result = GlueCatalogConnector().discover_metadata({"database_name": "sales", "region": "us-east-1"})

        assert [t.technical_metadata.format for t in result.tables] == ["VIRTUAL_VIEW"]
