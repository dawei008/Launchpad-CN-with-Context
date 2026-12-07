# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for AthenaQueryExecutor."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlglot
from coa_common.constants import (
    DATABASE_SUB_TYPES,
    GRAPH_BACKED_SUB_TYPES,
    DatabaseSubType,
)
from coa_serve.clients.athena import (
    _CATALOG_PATH_LABELS,
    AthenaQueryError,
    AthenaQueryExecutor,
)
from coa_serve.clients.sources_registry import SQLNamespaceScope
from coa_serve.tier2.sql_firewall import UnsafeSQLError
from coa_serve.tier2.table_qualifier import real_tables

RESOURCE_PREFIX = "coa"  # the bare prefix these tests name things with; no code under test defaults to it


@pytest.mark.unit
class TestAthenaValidation:
    """Test namespace validation and SQL safety (via centralized firewall)."""

    async def test_workgroup_prefix(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(workgroup_prefix="custom-", sources_table="t")
        executor._sources.resolve_workgroup = AsyncMock(return_value=None)
        assert await executor._resolve_workgroup("demo") == "custom-demo"

    async def test_workgroup_prefix_comes_from_the_deployment(self, monkeypatch):
        monkeypatch.setenv("ATHENA_WORKGROUP_PREFIX", "acme-prod-")
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(sources_table="t")
        executor._sources.resolve_workgroup = AsyncMock(return_value=None)
        assert await executor._resolve_workgroup("demo") == "acme-prod-demo"

    async def test_without_a_prefix_no_workgroup_is_guessed(self, monkeypatch):
        """A default prefix would run the query in another deployment's workgroup."""
        monkeypatch.delenv("ATHENA_WORKGROUP_PREFIX", raising=False)
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(sources_table="t")  # building it asks for nothing
        executor._sources.resolve_workgroup = AsyncMock(return_value="registered-wg")
        assert await executor._resolve_workgroup("demo") == "registered-wg"
        executor._sources.resolve_workgroup = AsyncMock(return_value=None)
        with pytest.raises(RuntimeError, match="ATHENA_WORKGROUP_PREFIX is not set"):
            await executor._resolve_workgroup("demo")


@pytest.mark.unit
class TestAthenaExecution:
    """Test query execution (mocked boto3)."""

    async def test_execute_success(self):
        with patch("boto3.client") as mock_boto:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena

            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-123"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {
                        "ColumnInfo": [
                            {"Name": "id"},
                            {"Name": "name"},
                        ]
                    },
                    "Rows": [
                        {"Data": [{"VarCharValue": "id"}, {"VarCharValue": "name"}]},  # header
                        {"Data": [{"VarCharValue": "1"}, {"VarCharValue": "Alice"}]},
                        {"Data": [{"VarCharValue": "2"}, {"VarCharValue": "Bob"}]},
                    ],
                }
            }

            with patch("boto3.resource"):
                executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            result = await executor.execute(
                "SELECT id, name FROM users",
                namespace="demo",
                database="mydb",
            )

            assert result.row_count == 2
            assert result.columns == ["id", "name"]
            assert result.rows[0]["id"] == "1"
            assert result.rows[0]["name"] == "Alice"
            assert result.truncated is False

    async def test_invalid_timeout_raises(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(ValueError, match="timeout_seconds must be 1-300"):
            await executor.execute(
                "SELECT 1",
                namespace="demo",
                timeout_seconds=0,
            )

        with pytest.raises(ValueError, match="timeout_seconds must be 1-300"):
            await executor.execute(
                "SELECT 1",
                namespace="demo",
                timeout_seconds=400,
            )

    async def test_invalid_sql_raises(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(UnsafeSQLError):
            await executor.execute(
                "DROP TABLE users",
                namespace="demo",
            )

    async def test_foreign_qualified_database_is_denied_before_submission(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"tenant_a_db"}),
                federated_catalog_schemas=frozenset(),
            )
        )
        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute(
                "SELECT * FROM AwsDataCatalog.tenant_b_db.customers",
                namespace="tenant-a",
                database="tenant_a_db",
            )

        athena_client.start_query_execution.assert_not_called()

    async def test_qualified_database_is_denied_when_namespace_scope_is_unavailable(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(return_value=None)
        with pytest.raises(AthenaQueryError, match="Unable to verify SQL references"):
            await executor.execute(
                "SELECT * FROM AwsDataCatalog.tenant_a_db.customers",
                namespace="tenant-a",
                database="tenant_a_db",
            )

        athena_client.start_query_execution.assert_not_called()

    async def test_table_function_is_refused_by_the_namespace_scope_check(self):
        # Behind validate(): the scope check no longer skips a statement whose only
        # catalog is named inside a pass-through call.
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"tenant_a_db"}), federated_catalog_schemas=frozenset()
            )
        )
        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor._authorize_qualified_references(
                "SELECT * FROM TABLE(pg.system.query(query => 'SELECT ssn FROM hr.salaries'))",
                "tenant-a",
                "AwsDataCatalog",
            )
        executor._sources.sql_namespace_scope.assert_awaited_once()

    async def test_table_function_is_refused_before_submission(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(UnsafeSQLError, match="TableFunction"):
            await executor.execute(
                "SELECT o.id FROM orders o CROSS JOIN TABLE(system.query(query => 'SELECT 1')) t",
                namespace="tenant-a",
                database="tenant_a_db",
            )
        athena_client.start_query_execution.assert_not_called()


def _table_names(sql: str) -> list[str]:
    """The stored tables ``sql`` names, as written, in the reading every executor gives it."""
    return sorted(table.name for table in real_tables(sqlglot.parse_one(sql, dialect="trino")))


@pytest.mark.unit
class TestTableNamesReachAthenaAsAuthorized:
    """The executor runs after the firewall, so it must not change which table a statement names.

    Cutting everything up to ``<schema>_`` out of a table name, to turn a Glue
    crawler's ``<database>_<schema>_<table>`` into the source's own name, would run
    after authorization: under a column denylist on ``customers`` the firewall allows
    ``SELECT ssn FROM x_sales_customers`` (another table to it) and Athena would be
    sent ``SELECT ssn FROM "customers"``. Nothing writes crawler names (the mapping
    carries the source's own), so no name is changed.
    """

    JDBC_SOURCE = {
        "sourceType": "DATABASE",
        "sourceSubType": "JDBC_DATABASE",
        "athenaDataCatalogName": "pg_cat",
        "discoveredSchemas": ["sales"],
        "queryable": True,
        "configuration": '{"databaseName": "postgres"}',
    }

    @pytest.mark.parametrize(
        "sql",
        [
            pytest.param("SELECT ssn FROM x_sales_customers", id="schema-inside-the-name"),
            pytest.param("SELECT id FROM sales_orders", id="name-starting-with-the-schema"),
            pytest.param("SELECT id FROM presales_leads", id="schema-as-part-of-a-word"),
            pytest.param("SELECT COUNT(*) AS v0 FROM POSTGRES_SALES_INCOME AS V1", id="crawler-shaped-name"),
            pytest.param(
                'SELECT a.id FROM sales_orders a JOIN "SALES_customers" b ON a.id = b.id', id="two-tables-one-quoted"
            ),
            pytest.param(
                "WITH sales_recent AS (SELECT id FROM sales_orders) SELECT id FROM sales_recent", id="cte-and-table"
            ),
        ],
    )
    async def test_a_federated_jdbc_source(self, sql):
        kwargs = await _start_query_kwargs(self.JDBC_SOURCE, sql)
        assert kwargs["QueryExecutionContext"] == {"Catalog": "pg_cat", "Database": "sales"}
        assert _table_names(kwargs["QueryString"]) == _table_names(sql)

    async def test_what_the_firewall_allowed_is_what_is_sent(self):
        """End to end: the allowed statement names a table the denylist does not cover."""
        from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
        from coa_serve.tier2.sql_firewall import SQLFirewall

        sql = "SELECT ssn FROM x_sales_customers"
        verdict = SQLFirewall(NullCedarAuthorizer()).evaluate(sql, {"columnDenylist": {"customers": ["ssn"]}})
        assert not verdict.denied
        kwargs = await _start_query_kwargs(self.JDBC_SOURCE, verdict.authorized_sql)
        assert _table_names(kwargs["QueryString"]) == ["x_sales_customers"]
        assert '"customers"' not in kwargs["QueryString"]


@pytest.mark.unit
class TestFullyQualifiedSQLSkipsCatalogResolution:
    """Cross-catalog SQL must reach Athena verbatim.

    A statement whose every table carries its own catalog is context-independent
    (verified live: it succeeds with a nonexistent context Database and with no
    context at all), so resolving ONE catalog for it is meaningless.
    """

    def _mock_athena(self, mock_boto):
        mock_athena = MagicMock()
        mock_boto.return_value = mock_athena
        mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-xcat"}
        mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
        mock_athena.get_query_results.return_value = {
            "ResultSet": {
                "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
                "Rows": [{"Data": [{"VarCharValue": "cnt"}]}, {"Data": [{"VarCharValue": "7"}]}],
            }
        }
        return mock_athena

    @staticmethod
    async def _qualified_sql() -> str:
        """The cross-catalog statement as the qualifier actually writes it.

        Built through ``qualify_cross_source_sql`` so the test tracks the qualifier's real output.
        """
        from coa_serve.tier2.table_qualifier import qualify_cross_source_sql

        sources = {
            "src-pg": {"athenaDataCatalogName": "pg_cat", "discoveredSchemas": ["public"]},
            "src-glue": {"glueDatabaseName": "insurance"},
        }
        registry = AsyncMock()
        registry.get_source.side_effect = lambda namespace, data_source_id: sources.get(data_source_id, {})
        routing = {
            "claims": {"datasourceId": "src-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "src-glue", "sourceSchema": "insurance"},
        }
        return await qualify_cross_source_sql(
            "SELECT COUNT(*) AS cnt FROM claims a JOIN policies b ON a.id = b.claim_id",
            routing,
            registry,
            namespace="ns-123",
        )

    async def test_cross_catalog_sql_is_not_rewritten(self):
        sql = await self._qualified_sql()
        # Guard the fixture itself: if the qualifier stopped producing 3-part names
        # the assertions below would be vacuous rather than failing.
        assert '"pg_cat"."public".claims' in sql and '"awsdatacatalog"."insurance".policies' in sql, sql
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = self._mock_athena(mock_boto)
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.get_item.return_value = {"Item": None}
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        # Namespace-scope authorization runs on every qualified reference, so grant a
        # scope covering exactly the two refs the qualifier wrote; the no-rewrite
        # invariant below is then what is under test.
        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"insurance"}),
                federated_catalog_schemas=frozenset({("pg_cat", "public")}),
            )
        )

        await executor.execute(sql, namespace="ns-123")

        sent = mock_athena.start_query_execution.call_args[1]["QueryString"]
        # Verbatim: every table reference the qualifier wrote survives untouched.
        for table in real_tables(sqlglot.parse_one(sql, dialect="trino")):
            assert table.sql(dialect="trino") in sent, f"{table.sql(dialect='trino')} was rewritten. sent={sent!r}"
        # No catalog RESOLUTION was needed to route it: the source-metadata table is
        # never queried to pick a single (catalog, database) for the statement.
        # (sql_namespace_scope above is authorization, not routing, and is mocked.)
        mock_table.query.assert_not_called()

    async def test_bare_sql_still_resolves_a_catalog(self):
        """The unqualified path is untouched — it still consults the registry."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = self._mock_athena(mock_boto)
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "athenaDataCatalogName": "scldevds_abc123",
                        "discoveredSchemas": ["public"],
                        "queryable": True,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        await executor.execute("SELECT COUNT(*) AS cnt FROM claims", namespace="ns-123")

        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Catalog"] == "scldevds_abc123"
        assert ctx["Database"] == "public"


@pytest.mark.unit
class TestFederatedCatalogResolution:
    """Test that federated catalog sources route correctly."""

    async def test_federated_source_uses_discovered_schemas(self):
        """When athenaDataCatalogName + discoveredSchemas set, uses first discovered schema."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "athenaDataCatalogName": "scldevds_abc123",
                        "discoveredSchemas": ["public", "analytics"],
                        "queryable": True,
                        "configuration": json.dumps({"schemaName": "ignored"}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": {"athenaWorkgroupName": f"{RESOURCE_PREFIX}-dev-ns-123"}}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-fed"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
                    "Rows": [
                        {"Data": [{"VarCharValue": "cnt"}]},
                        {"Data": [{"VarCharValue": "42"}]},
                    ],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources", sources_registry=None)
            executor._sources._table_name = "coa-sources"

        result = await executor.execute(
            "SELECT COUNT(*) FROM BIRD_PUBLIC_INCOME",
            namespace="ns-123",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Catalog"] == "scldevds_abc123"
        assert call_kwargs["QueryExecutionContext"]["Database"] == "public"
        assert _table_names(call_kwargs["QueryString"]) == ["BIRD_PUBLIC_INCOME"]
        assert result.row_count == 1

    async def test_not_queryable_source_falls_back(self):
        """When queryable is explicitly False, falls back to default database."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "athenaDataCatalogName": "scldevds_abc123",
                        "queryable": False,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-nq"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            with patch.dict("os.environ", {"ATHENA_DATABASE": "fallback_db"}):
                executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute("SELECT 1 as x", namespace="ns-123")

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "fallback_db"
        assert call_kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"

    async def test_glue_source_uses_athena_database(self):
        """Glue native source uses athenaDatabase field."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.get_item.return_value = {
                "Item": {
                    "sourceType": "DATABASE",
                    "sourceSubType": "GLUE_DATABASE",
                    "athenaDatabase": "my_glue_db",
                    "queryable": True,
                    "configuration": json.dumps({"databaseName": "ignored"}),
                }
            }
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-g"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute("SELECT 1", namespace="ns-123", data_source_id="src-glue")

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "my_glue_db"
        assert call_kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"


@pytest.mark.unit
class TestAthenaDatabaseResolution:
    """Test per-namespace database resolution via SourcesRegistry."""

    async def test_uses_resolved_database_from_ddb(self):
        """When data_source_id resolves to a database, that database is used in the query."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.get_item.return_value = {
                "Item": {"configuration": json.dumps({"databaseName": "bird_test_db_catalog"})}
            }
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-1"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "count"}]},
                    "Rows": [
                        {"Data": [{"VarCharValue": "count"}]},
                        {"Data": [{"VarCharValue": "42"}]},
                    ],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute(
            "SELECT count(*) as count FROM bird_public_claim",
            namespace="ns-123",
            data_source_id="src-456",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "bird_test_db_catalog"

    async def test_empty_id_multi_database_source_bare_sql_refuses(self):
        """With an empty data_source_id and >=2 DATABASE sources, a bare
        (unqualified) statement must be REFUSED, not silently pinned to the first
        DATABASE source (which ran same-named tables against the wrong database)."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            # Three DATABASE sources sharing a `customers` table — the same-name shape.
            mock_table.query.return_value = {
                "Items": [
                    {"sourceType": "DATABASE", "glueDatabaseName": "analytics", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "sales", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "billing", "queryable": True},
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        with pytest.raises(AthenaQueryError, match="ambiguous source"):
            await executor.execute("SELECT COUNT(*) FROM customers", namespace="ns-tri", data_source_id="")
        # Never dispatched to Athena — refused before start_query_execution.
        mock_athena.start_query_execution.assert_not_called()

    async def test_empty_id_single_database_source_bare_sql_still_pins(self):
        """No regression: with exactly ONE DATABASE source, an empty id + bare SQL
        still resolves to that sole source (the legitimate single-source case)."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "glueDatabaseName": "only_db",
                        "queryable": True,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-solo"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "c"}]},
                    "Rows": [{"Data": [{"VarCharValue": "c"}]}],
                }
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        await executor.execute("SELECT COUNT(*) AS c FROM customers", namespace="ns-solo", data_source_id="")
        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Database"] == "only_db"

    async def test_empty_id_multi_source_but_fully_qualified_sql_does_not_raise(self):
        """No regression: with an empty data_source_id and >=2 DATABASE
        sources, a FULLY catalog-qualified statement must still run (via the
        neutral-context path) — the same-name refusal applies ONLY to bare SQL, since
        qualified names are context-independent and route themselves."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            # >=2 DATABASE sources — the same ambiguous namespace as the refuse test.
            mock_table.query.return_value = {
                "Items": [
                    {"sourceType": "DATABASE", "glueDatabaseName": "analytics", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "billing", "queryable": True},
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-q"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "c"}]},
                    "Rows": [{"Data": [{"VarCharValue": "c"}]}],
                }
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")
            # sql_namespace_scope covers the two qualified refs so authorization passes.
            executor._sources.sql_namespace_scope = AsyncMock(
                return_value=SQLNamespaceScope(
                    native_databases=frozenset({"analytics", "billing"}),
                    federated_catalog_schemas=frozenset(),
                )
            )

        # Fully qualified across two databases of AwsDataCatalog, empty id → must NOT raise.
        await executor.execute(
            'SELECT COUNT(*) AS c FROM "awsdatacatalog"."analytics".customers a '
            'JOIN "awsdatacatalog"."billing".invoices b ON a.id = b.cid',
            namespace="ns-tri",
            data_source_id="",
        )
        # Neutral context: no single database pinned.
        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Database"] == executor._default_database

    async def test_falls_back_to_env_var_when_ddb_empty(self):
        """When DDB lookup returns nothing, falls back to ATHENA_DATABASE env var."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-2"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            with patch.dict("os.environ", {"ATHENA_DATABASE": "fallback_db"}):
                executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

            await executor.execute(
                "SELECT 1 as x",
                namespace="ns-123",
                data_source_id="missing-source",
            )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "fallback_db"

    async def test_explicit_database_param_skips_ddb(self):
        """When database param is passed explicitly, DDB is not queried."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-3"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute(
            "SELECT 1 as x",
            namespace="ns-123",
            database="explicit_db",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "explicit_db"
        mock_table.get_item.assert_not_called()


@pytest.mark.unit
class TestResultPagination:
    """Athena returns at most 1000 rows per call; results must page via NextToken.

    Regression coverage for the silent-truncation bug: `_get_results` issued a
    single GetQueryResults call and discarded `NextToken`, so every result set
    was capped at 999 rows (1000 minus the header) regardless of max_rows. It
    surfaced in benchmarking as four TPC-H queries returning exactly 999 rows.
    """

    @staticmethod
    def _page(start: int, count: int, *, header: bool, token: str | None):
        """Build one GetQueryResults page. The header row appears ONLY on page 1."""
        rows = []
        if header:
            rows.append({"Data": [{"VarCharValue": "id"}]})
        rows += [{"Data": [{"VarCharValue": str(i)}]} for i in range(start, start + count)]
        page = {"ResultSet": {"ResultSetMetadata": {"ColumnInfo": [{"Name": "id"}]}, "Rows": rows}}
        if token:
            page["NextToken"] = token
        return page

    async def _run(self, pages, max_rows):
        with patch("boto3.client") as mock_boto:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.side_effect = pages
            with patch("boto3.resource"):
                ex = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            res = await ex.execute("SELECT id FROM t", namespace="demo", database="db", max_rows=max_rows)
            return res, mock_athena

    async def test_follows_next_token_across_pages(self):
        """2500 rows across 3 pages must all be returned, not truncated at 999."""
        pages = [
            self._page(0, 1000, header=True, token="t1"),
            self._page(1000, 1000, header=False, token="t2"),
            self._page(2000, 500, header=False, token=None),
        ]
        res, mock_athena = await self._run(pages, 5000)

        assert res.row_count == 2500, f"expected all 2500 rows, got {res.row_count}"
        assert mock_athena.get_query_results.call_count == 3
        assert res.truncated is False
        # No row lost or duplicated at page boundaries.
        assert res.rows[0]["id"] == "0"
        assert res.rows[999]["id"] == "999"
        assert res.rows[1000]["id"] == "1000"
        assert res.rows[-1]["id"] == "2499"

    async def test_header_stripped_only_on_first_page(self):
        """Stripping rows[1:] on every page would drop one real row per page."""
        pages = [
            self._page(0, 3, header=True, token="t1"),
            self._page(3, 3, header=False, token=None),
        ]
        res, _ = await self._run(pages, 100)
        assert [r["id"] for r in res.rows] == ["0", "1", "2", "3", "4", "5"]

    async def test_stops_at_max_rows_and_flags_truncated(self):
        pages = [
            self._page(0, 1000, header=True, token="t1"),
            self._page(1000, 1000, header=False, token="t2"),
        ]
        res, mock_athena = await self._run(pages, 1500)
        assert res.row_count == 1500
        assert res.truncated is True
        assert mock_athena.get_query_results.call_count == 2

    async def test_single_page_needs_one_call(self):
        pages = [self._page(0, 5, header=True, token=None)]
        res, mock_athena = await self._run(pages, 1000)
        assert res.row_count == 5
        assert res.truncated is False
        assert mock_athena.get_query_results.call_count == 1

    async def test_empty_result_set(self):
        pages = [self._page(0, 0, header=True, token=None)]
        res, _ = await self._run(pages, 1000)
        assert res.row_count == 0
        assert res.truncated is False


@pytest.mark.unit
class TestInjectLimitTrailingComment:
    """Regression: a trailing ``-- comment`` line must not swallow the appended LIMIT.

    Every textual-append fallback in ``_inject_limit`` used to append
    `` LIMIT n`` to the last line. LLM-generated SQL frequently ends with a
    ``-- comment`` line, so the cap landed inside the comment: the query
    parsed fine server-side and executed WITHOUT the scan cap.
    """

    def test_no_limit_with_trailing_comment_appends_on_new_line(self):
        sql = "SELECT a FROM t\n-- assumption: default scope"
        out = AthenaQueryExecutor._inject_limit(sql, 1000)
        assert out.splitlines()[-1].strip() == "LIMIT 1000", out

    def test_parse_failure_with_trailing_comment_appends_on_new_line(self):
        sql = "NOT VALID SQL AT ALL\n-- trailing"
        out = AthenaQueryExecutor._inject_limit(sql, 500)
        assert out.splitlines()[-1].strip() == "LIMIT 500", out

    def test_normal_append_still_caps(self):
        out = AthenaQueryExecutor._inject_limit("SELECT a FROM t", 100)
        assert "LIMIT 100" in out

    def test_existing_outer_limit_within_cap_unchanged(self):
        sql = "SELECT a FROM t LIMIT 5"
        assert AthenaQueryExecutor._inject_limit(sql, 100) == sql


def _wire_source_row(mock_boto, mock_res, item):
    """Point a mocked Athena client and sources table at one DDB source row."""
    import json

    mock_athena = MagicMock()
    mock_boto.return_value = mock_athena
    mock_table = MagicMock()
    mock_res.return_value.Table.return_value = mock_table
    mock_table.query.return_value = {"Items": [{"configuration": json.dumps({}), **item}]}
    mock_table.get_item.return_value = {"Item": {"athenaWorkgroupName": f"{RESOURCE_PREFIX}-dev-ns-123"}}
    mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-conn"}
    mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    mock_athena.get_query_results.return_value = {
        "ResultSet": {
            "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
            "Rows": [{"Data": [{"VarCharValue": "cnt"}]}, {"Data": [{"VarCharValue": "7"}]}],
        }
    }
    return mock_athena


def _executor_for_source_row(item, scope=None):
    """Build an executor over a namespace holding one source row; return it and the client.

    Returns the Athena mock rather than its call kwargs, so a caller can assert
    ``start_query_execution`` was NOT called. ``scope`` pins
    ``SourcesRegistry.sql_namespace_scope``.
    """
    with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
        mock_athena = _wire_source_row(mock_boto, mock_res, item)
        executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")
        executor._sources._table_name = "coa-sources"
    if scope is not None:
        executor._sources.sql_namespace_scope = AsyncMock(return_value=scope)
    return executor, mock_athena


async def _start_query_kwargs(item, sql="SELECT COUNT(*) FROM orders"):
    """Run ``sql`` against a namespace holding one source row; return Athena's kwargs.

    One place for how the source record reaches the executor.
    """
    executor, mock_athena = _executor_for_source_row(item)
    await executor.execute(sql, namespace="ns-123")
    return mock_athena.start_query_execution.call_args[1]


@pytest.mark.unit
class TestFederatedJdbcCatalogResolution:
    """A federated JDBC source resolves its managed catalog by SCHEMA."""

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    # `public` is the default schema of the engines the federated-JDBC path serves,
    # where the Athena database is a PostgreSQL schema rather than the source's own
    # database name.
    async def test_a_federated_jdbc_source_keeps_the_public_default(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "JDBC_DATABASE",
                "athenaDataCatalogName": "coadevds_abc123",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "public"

    # A JDBC source's configured `databaseName` is its DATABASE, while the federated
    # catalog is keyed by SCHEMA — so the configured-database fallback that serves a
    # nested Glue catalog must not divert this one to `postgres`.
    async def test_a_federated_jdbc_source_ignores_its_configured_database_name(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "JDBC_DATABASE",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "postgres",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "public"

    # The log is the only place this resolution is observable in a deployment.
    async def test_the_resolution_log_names_the_sub_type(self):
        with patch("coa_serve.clients.athena.logger") as mock_logger:
            await self._execute(
                {
                    "sourceType": "DATABASE",
                    "sourceSubType": "JDBC_DATABASE",
                    "athenaDataCatalogName": "coadevds_abc123",
                    "discoveredSchemas": ["public"],
                    "queryable": True,
                }
            )
        paths = [c.kwargs.get("path") for c in mock_logger.info.call_args_list if c.args[:1] == ("catalog_resolution",)]
        assert paths == ["federated"]


@pytest.mark.unit
class TestFederatedQualifiedReferenceScope:
    """The POSITIVE half of the namespace-qualifier check, through the executor.

    Without it, "denied" would satisfy every scope test in the suite: what is asserted is
    that given the pair a scanned federated JDBC source contributes, a
    correctly-qualified query reaches Athena.
    """

    _SOURCE_ROW = {
        "sourceType": "DATABASE",
        "sourceSubType": "JDBC_DATABASE",
        "athenaDataCatalogName": "coadevds_fed1",
        "glueConnectionName": "coadevds_fed1",
        "discoveredSchemas": ["public"],
        "queryable": True,
    }
    _QUALIFIED_SQL = "SELECT COUNT(*) FROM coadevds_fed1.public.orders"

    async def test_a_qualified_query_within_the_namespace_scope_is_allowed(self):
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(
                native_databases=frozenset(),
                federated_catalog_schemas=frozenset({("coadevds_fed1", "public")}),
            ),
        )

        await executor.execute(self._QUALIFIED_SQL, namespace="ns-123")

        mock_athena.start_query_execution.assert_called_once()
        submitted = mock_athena.start_query_execution.call_args[1]["QueryString"]
        # The qualifier survives to Athena.
        assert "coadevds_fed1" in submitted
        assert "orders" in submitted

    async def test_the_same_query_is_denied_when_the_pair_is_missing_from_the_scope(self):
        """The scope pair is what allows it, not the sub-type and not the catalog name:
        same SQL and source row, with only ``discoveredSchemas``' contribution removed.
        """
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(native_databases=frozenset(), federated_catalog_schemas=frozenset()),
        )

        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute(self._QUALIFIED_SQL, namespace="ns-123")

        mock_athena.start_query_execution.assert_not_called()

    async def test_a_foreign_federated_catalog_is_denied(self):
        """A federated catalog is a per-tenant catalog an injected qualifier could
        usefully target, and one that resolves a credential."""
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(
                native_databases=frozenset(),
                federated_catalog_schemas=frozenset({("coadevds_fed1", "public")}),
            ),
        )

        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute("SELECT COUNT(*) FROM coadevds_fed2.public.orders", namespace="ns-123")

        mock_athena.start_query_execution.assert_not_called()


@pytest.mark.unit
class TestLegacySystemCatalogGlueRows:
    """A native Glue row carrying the SYSTEM catalog attribute — a legacy shape.

    `POST /sources` used to copy the caller's `glueConfiguration.athenaDataCatalogName`
    into the top-level attribute and no longer does, so rows written before that change
    still carry one.

    Such a row reaches serve's federated arm with `caller_declared` False, so it is the one
    shape that keying the configured-database fallback on the sub-type alone
    would change: with a zero-table scan it would start resolving `public`, which names
    nothing in its catalog.
    """

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_a_zero_table_scan_keeps_its_configured_glue_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "legacy_seeded_catalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_a_zero_table_scan_falls_back_to_the_configuration_blob(self):
        """Same row without `athenaDatabase` — the Glue database is read from the blob."""
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "configuration": '{"databaseName": "sales"}',
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_a_row_with_no_sub_type_at_all_keeps_its_configured_database(self):
        """A row predating the `sourceSubType` attribute must not be reclassified as
        federated JDBC and sent to `public`."""
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_an_unrecognised_sub_type_falls_to_the_federated_default(self):
        """A sub-type that does not exist yet cannot be assumed to record a database its
        own catalog answers to, so it takes the federated-JDBC default rather than having
        its configured value guessed at.
        """
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "SOME_FUTURE_WAREHOUSE",
                "athenaDataCatalogName": "coadevds_future1",
                "athenaDatabase": "whatever",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "public"


@pytest.mark.unit
class TestNestedGlueCatalogResolution:
    """A native Glue source whose database lives in a non-root catalog is addressed
    through that nested catalog, read from `athenaCatalog`.

    It is NOT read from `athenaDataCatalogName`: that attribute is system-managed and
    DELETE runs a Lake-Formation-admin teardown against the name it finds there, so a
    caller-declared catalog is deliberately kept out of it (see
    `database_routes._create_database_source`).
    """

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_uses_the_declared_nested_catalog(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "customer_fed_cat",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "customer_fed_cat"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_falls_back_to_the_configured_database_when_none_were_discovered(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "customer_fed_cat",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "customer_fed_cat"
        # Not "public" — that is the federated-JDBC default and names nothing here.
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    # Every DATABASE source records `athenaCatalog`, and for most it is the root
    # catalog. That means "no nested catalog", so it must not be sent as one — and
    # the source must stay on the Glue-native path.
    async def test_the_root_catalog_is_not_treated_as_a_nested_one(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "AwsDataCatalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    # A source with no catalog information at all still resolves its database from
    # the configuration blob.
    async def test_a_source_with_no_catalog_falls_back_to_the_configured_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "configuration": '{"databaseName": "configured_db"}',
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "configured_db"

    # No kind of source has its table names changed on the way to Athena:
    # `sales_orders` in database `sales` is a real table, not a prefixed alias for
    # `orders` (see TestTableNamesReachAthenaAsAuthorized for the federated JDBC kind).
    @pytest.mark.parametrize(
        "item",
        [
            pytest.param(
                {"sourceSubType": "GLUE_DATABASE", "athenaCatalog": "customer_fed_cat", "athenaDatabase": "sales"},
                id="nested-glue-catalog",
            ),
            pytest.param(
                {"sourceSubType": "GLUE_DATABASE", "athenaDataCatalogName": "legacy_cat", "athenaDatabase": "sales"},
                id="legacy-row-with-the-system-catalog-attribute",
            ),
            pytest.param({"athenaDataCatalogName": "legacy_cat"}, id="legacy-row-without-a-sub-type"),
        ],
    )
    async def test_table_names_are_sent_as_written(self, item):
        kwargs = await self._execute(
            {"sourceType": "DATABASE", "discoveredSchemas": ["sales"], "queryable": True, **item},
            sql="SELECT COUNT(*) FROM sales_orders",
        )
        assert _table_names(kwargs["QueryString"]) == ["sales_orders"]


@pytest.mark.unit
def test_every_database_sub_type_but_native_glue_has_a_catalog_resolution_label():
    """A sub-type missing from ``_CATALOG_PATH_LABELS`` logs as ``glue_nested`` via the
    ``.get`` default with nothing raised, so this is the only tripwire possible.
    ``glue_nested`` is right for exactly two shapes: a native Glue source in a nested
    catalog, and a row with no ``sourceSubType``. A graph source has no Athena catalog
    and never reaches this resolver, so it needs no label.
    """
    unlabelled = (
        DATABASE_SUB_TYPES - set(_CATALOG_PATH_LABELS) - {DatabaseSubType.GLUE_DATABASE.value} - GRAPH_BACKED_SUB_TYPES
    )
    assert not unlabelled, (
        f"DATABASE sub-type(s) {sorted(unlabelled)} have no catalog_resolution label and would log as "
        "'glue_nested'. Add each to _CATALOG_PATH_LABELS in coa_serve.clients.athena."
    )
