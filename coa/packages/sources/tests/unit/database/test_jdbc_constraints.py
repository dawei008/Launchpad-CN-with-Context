# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for JDBC deterministic PK/FK discovery and IAM authentication."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from coa_common.domain_models import EnrichmentSource

_mock_pg8000 = sys.modules.setdefault("pg8000", MagicMock())

from coa_sources.database.connectors.jdbc import JdbcConnector  # noqa: E402


@pytest.fixture
def connector():
    return JdbcConnector()


@pytest.fixture
def base_config():
    return {
        "host": "db.example.com",
        "port": 5432,
        "engine": "POSTGRESQL",
        "database_name": "testdb",
        "credential_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:db-creds",
        "region": "us-east-1",
    }


def _mock_conn_with_constraints(*, pk_rows, fk_rows):
    """pg8000-style mock answering schema/table/column + constraint queries."""
    conn = MagicMock()

    def make_cursor():
        cursor = MagicMock()
        state = {"sql": "", "params": ()}

        def execute(sql, params=()):
            state["sql"] = sql.lower()
            state["params"] = params

        def fetchall():
            sql = state["sql"]
            if "from information_schema.schemata" in sql:
                return [("public",)]
            # PostgreSQL keys come from pg_constraint: (table, column) for a primary
            # key, (table, column, target schema, target table, target column) for a foreign key.
            if "pg_constraint" in sql and "contype = 'p'" in sql:
                return pk_rows
            if "pg_constraint" in sql and "contype = 'f'" in sql:
                return fk_rows
            if "from information_schema.tables" in sql:
                return [("orders", "BASE TABLE")]
            if "from information_schema.columns" in sql:
                return [("orders", "id", "bigint", "NO"), ("orders", "customer_id", "bigint", "YES")]
            return []

        cursor.execute.side_effect = execute
        cursor.fetchall.side_effect = fetchall
        return cursor

    conn.cursor.side_effect = make_cursor
    return conn


def _patch_creds(mock_boto3, secret=None):
    secret = secret or {"username": "u", "password": "p"}
    mock_session = MagicMock()
    mock_boto3.Session.return_value = mock_session
    mock_client = MagicMock()
    mock_session.client.return_value = mock_client
    mock_client.get_secret_value.return_value = {"SecretString": json.dumps(secret)}
    return mock_session


class TestDeterministicConstraints:
    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_primary_key_tagged_deterministic(self, mock_boto3, connector, base_config):
        _patch_creds(mock_boto3)
        _mock_pg8000.connect.reset_mock()
        _mock_pg8000.connect.side_effect = None
        _mock_pg8000.connect.return_value = _mock_conn_with_constraints(pk_rows=[("orders", "id")], fk_rows=[])

        table = connector.discover_metadata(base_config).tables[0]
        assert table.primary_key.columns == ["id"]
        assert table.primary_key.source == EnrichmentSource.DETERMINISTIC
        assert table.primary_key.confidence == 1.0

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_foreign_keys_tagged_deterministic(self, mock_boto3, connector, base_config):
        _patch_creds(mock_boto3)
        _mock_pg8000.connect.reset_mock()
        _mock_pg8000.connect.side_effect = None
        _mock_pg8000.connect.return_value = _mock_conn_with_constraints(
            pk_rows=[("orders", "id")], fk_rows=[("orders", "customer_id", "public", "customers", "id")]
        )

        table = connector.discover_metadata(base_config).tables[0]
        assert len(table.foreign_keys) == 1
        fk = table.foreign_keys[0]
        assert (fk.column, fk.target_table, fk.target_column) == ("customer_id", "customers", "id")
        assert fk.source == EnrichmentSource.DETERMINISTIC

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_no_constraints_leaves_defaults(self, mock_boto3, connector, base_config):
        _patch_creds(mock_boto3)
        _mock_pg8000.connect.reset_mock()
        _mock_pg8000.connect.side_effect = None
        _mock_pg8000.connect.return_value = _mock_conn_with_constraints(pk_rows=[], fk_rows=[])

        table = connector.discover_metadata(base_config).tables[0]
        assert table.primary_key.columns == []
        assert table.foreign_keys == []

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_keys_that_were_read_are_not_reported_as_unread(self, mock_boto3, connector, base_config):
        _patch_creds(mock_boto3)
        _mock_pg8000.connect.reset_mock()
        _mock_pg8000.connect.side_effect = None
        _mock_pg8000.connect.return_value = _mock_conn_with_constraints(pk_rows=[("orders", "id")], fk_rows=[])

        assert connector.discover_metadata(base_config).keys_not_read == []


def _conn_whose_key_statements_fail(*failing: str, pk_rows=(), fk_rows=()):
    """A PostgreSQL stand-in on which the key statement of each kind in ``failing`` ("p", "f") raises."""
    conn = MagicMock()

    def make_cursor():
        cursor = MagicMock()
        state = {"sql": ""}

        def execute(sql, params=()):
            state["sql"] = sql.lower()
            for kind in failing:
                if "pg_constraint" in state["sql"] and f"contype = '{kind}'" in state["sql"]:
                    raise Exception("permission denied for table pg_constraint")

        def fetchall():
            sql = state["sql"]
            if "from information_schema.schemata" in sql:
                return [("public",)]
            if "pg_constraint" in sql and "contype = 'p'" in sql:
                return list(pk_rows)
            if "pg_constraint" in sql and "contype = 'f'" in sql:
                return list(fk_rows)
            if "from information_schema.tables" in sql:
                return [("orders", "BASE TABLE")]
            if "from information_schema.columns" in sql:
                return [("orders", "id", "bigint", "NO"), ("orders", "customer_id", "bigint", "YES")]
            return []

        cursor.execute.side_effect = execute
        cursor.fetchall.side_effect = fetchall
        return cursor

    conn.cursor.side_effect = make_cursor
    return conn


class TestKeysThatCouldNotBeRead:
    """A schema whose keys could not be read is not a schema without keys: the scan says so."""

    def _discover(self, mock_boto3, connector, base_config, conn):
        _patch_creds(mock_boto3)
        _mock_pg8000.connect.reset_mock()
        _mock_pg8000.connect.side_effect = None
        _mock_pg8000.connect.return_value = conn
        return connector.discover_metadata(base_config)

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_both_statements_fail_the_scan_goes_on_and_names_the_schema(self, mock_boto3, connector, base_config):
        metadata = self._discover(mock_boto3, connector, base_config, _conn_whose_key_statements_fail("p", "f"))

        assert len(metadata.tables) == 1
        assert metadata.tables[0].primary_key.columns == []
        assert metadata.tables[0].foreign_keys == []
        assert metadata.keys_not_read == [{"schema": "public", "primaryKeys": True, "foreignKeys": True}]

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_a_failing_foreign_key_statement_does_not_take_the_primary_keys_with_it(
        self, mock_boto3, connector, base_config
    ):
        conn = _conn_whose_key_statements_fail("f", pk_rows=[("orders", "id")])
        metadata = self._discover(mock_boto3, connector, base_config, conn)

        table = metadata.tables[0]
        assert table.primary_key.columns == ["id"]
        assert table.primary_key.source == EnrichmentSource.DETERMINISTIC
        assert table.foreign_keys == []
        assert metadata.keys_not_read == [{"schema": "public", "primaryKeys": False, "foreignKeys": True}]

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_a_failing_primary_key_statement_does_not_take_the_foreign_keys_with_it(
        self, mock_boto3, connector, base_config
    ):
        conn = _conn_whose_key_statements_fail("p", fk_rows=[("orders", "customer_id", "public", "customers", "id")])
        metadata = self._discover(mock_boto3, connector, base_config, conn)

        table = metadata.tables[0]
        assert table.primary_key.columns == []
        assert [(fk.column, fk.target_table) for fk in table.foreign_keys] == [("customer_id", "customers")]
        assert metadata.keys_not_read == [{"schema": "public", "primaryKeys": True, "foreignKeys": False}]

    @patch("coa_sources.database.connectors.jdbc.boto3")
    def test_sql_server_keys_are_read_through_the_connector(self, mock_boto3, connector, base_config):
        """The statement SQL Server refuses (``position_in_unique_constraint``) is not sent."""
        _patch_creds(mock_boto3)
        sent: list[str] = []
        conn = MagicMock()

        def make_cursor():
            cursor = MagicMock()
            state = {"sql": ""}

            def execute(sql, params=()):
                state["sql"] = sql.lower()
                sent.append(state["sql"])
                if "position_in_unique_constraint" in state["sql"]:
                    raise Exception("Invalid column name 'position_in_unique_constraint'.")

            def fetchall():
                sql = state["sql"]
                if "from information_schema.schemata" in sql:
                    return [("sales",)]
                if "sys.key_constraints" in sql:
                    return [("orders", "id")]
                if "sys.foreign_keys" in sql:
                    return [("orders", "customer_id", "sales", "customers", "id")]
                if "from information_schema.tables" in sql:
                    return [("orders", "BASE TABLE")]
                if "from information_schema.columns" in sql:
                    return [("orders", "id", "int", "NO"), ("orders", "customer_id", "int", "YES")]
                return []

            cursor.execute.side_effect = execute
            cursor.fetchall.side_effect = fetchall
            return cursor

        conn.cursor.side_effect = make_cursor
        fake_pytds = MagicMock()
        fake_pytds.connect.return_value = conn
        config = {**base_config, "engine": "SQLSERVER", "port": 1433}

        with patch.dict(sys.modules, {"pytds": fake_pytds}):
            metadata = connector.discover_metadata(config)

        table = metadata.tables[0]
        assert table.primary_key.columns == ["id"]
        assert table.primary_key.source == EnrichmentSource.DETERMINISTIC
        assert [(fk.column, fk.target_table, fk.target_column, fk.source) for fk in table.foreign_keys] == [
            ("customer_id", "customers", "id", EnrichmentSource.DETERMINISTIC)
        ]
        assert metadata.keys_not_read == []
        assert not any("position_in_unique_constraint" in sql for sql in sent)
