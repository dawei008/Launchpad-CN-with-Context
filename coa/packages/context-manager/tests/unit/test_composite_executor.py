# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the CompositeQueryExecutor (single-vs-cross dispatch)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import sqlglot
import sqlglot.errors
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry, SQLNamespaceScope
from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError


def _make_executor(label: str):
    ex = AsyncMock()
    ex.execute.return_value = QueryResult(
        rows=[{"engine": label}], columns=["engine"], row_count=1, truncated=False, duration_ms=1
    )
    ex.health_check.return_value = {"status": "ok", "backend": label}
    return ex


def _jdbc_registry(engine: str = "POSTGRESQL"):
    """Registry mock returning a REAL-shaped direct-JDBC source record.

    Real records set sourceType=DATABASE for BOTH Glue and JDBC; the
    discriminator is queryEngine (JDBC vs ATHENA) + queryable. The source
    engine (POSTGRESQL/REDSHIFT) lives in the ``configuration`` JSON blob under
    the ``engine`` key — the same key the sources package reads. ``engine=""``
    omits the blob to exercise the missing-config fail-safe path.
    """
    import json

    reg = AsyncMock()
    record = {
        "sourceType": "DATABASE",
        "sourceSubType": "JDBC_DATABASE",
        "queryEngine": "JDBC",
        "queryable": True,
        "credentialSecretArn": "arn:secret",
        "discoveredSchemas": ["mydb", "public", "sales", "crm", "orders", "customers"],
    }
    if engine:
        record["configuration"] = json.dumps({"engine": engine})
    reg.get_source.return_value = record
    # parse_configuration is a synchronous @staticmethod — use the real impl so
    # dialect resolution parses the blob exactly as production does (an
    # AsyncMock would return an unawaited coroutine and break the JSON parse).
    reg.parse_configuration = SourcesRegistry.parse_configuration
    # The scope authorizes every schema the routing tests use.
    reg.sql_namespace_scope.return_value = SQLNamespaceScope(
        native_databases=frozenset({"mydb", "public", "sales", "crm", "orders", "customers"}),
        federated_catalog_schemas=frozenset({("mydb", "public"), ("mydb", "sales"), ("mydb", "crm")}),
    )
    return reg


def _glue_registry(queryable=True):
    """Registry mock returning a REAL-shaped Glue source (sourceType=DATABASE, queryEngine=ATHENA)."""
    reg = AsyncMock()
    reg.get_source.return_value = {
        "sourceType": "DATABASE",
        "sourceSubType": "GLUE_DATABASE",
        "queryEngine": "ATHENA",
        "queryable": queryable,
    }
    return reg


class _RealSignatureAthena:
    """Fake Athena executor with the REAL execute() signature (NO ``params`` kwarg).

    Mirrors AthenaQueryExecutor.execute so a regression where the composite
    forwards ``params`` to Athena raises TypeError here (an AsyncMock would
    silently accept it and would hide a TypeError on the real executor).
    """

    def __init__(self):
        self.calls: list[dict] = []

    async def execute(self, sql, *, namespace, data_source_id="", database="", max_rows=1000, timeout_seconds=120):
        self.calls.append({"sql": sql, "namespace": namespace, "data_source_id": data_source_id})
        return QueryResult(rows=[{"engine": "athena"}], columns=["engine"], row_count=1, truncated=False, duration_ms=1)

    async def health_check(self):
        return {"status": "ok", "backend": "athena"}


@pytest.mark.unit
class TestCompositeDispatch:
    async def test_no_jdbc_executor_always_athena(self):
        """Without a JDBC executor, every query (even single-source) → Athena."""
        athena = _make_executor("athena")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=None)
        await comp.execute("SELECT * FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()

    async def test_single_source_with_id_routes_jdbc(self):
        """Single catalog + explicit id + JDBC executor + DATABASE source → direct JDBC."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        result = await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()
        assert result.rows[0]["engine"] == "jdbc"

    async def test_two_part_single_source_multi_schema_routes_jdbc(self):
        """Two-part ``schema.table`` names over two schemas are single-source and
        route to direct JDBC, not Athena federation."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        result = await comp.execute(
            'SELECT a.id FROM "sales"."orders" a JOIN "crm"."customers" b ON a.cid = b.cid',
            namespace="ns",
            data_source_id="mydb",
        )
        jdbc.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()
        assert result.rows[0]["engine"] == "jdbc"

    async def test_three_part_two_catalog_still_routes_athena(self):
        """The complement of the above: genuinely cross-CATALOG (3-part, two
        distinct catalogs) still routes to Athena federation even with a JDBC
        executor and an explicit source id — the two-part fix must not widen this."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        await comp.execute(
            'SELECT a.id FROM "pg_cat"."public"."orders" a JOIN "awsdatacatalog"."crm"."customers" b ON a.cid = b.cid',
            namespace="ns",
            data_source_id="mydb",
        )
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    @pytest.mark.parametrize("engine", ["SNOWFLAKE", "ORACLE"])
    async def test_no_direct_adapter_routes_athena_not_jdbc(self, engine):
        """Engines without a direct-query adapter route through Athena federation.

        Snowflake and Oracle have no adapter in db_adapters, so get_adapter hands
        back the PostgreSQL fail-safe — taking the direct route would transpile
        Trino->postgres and run it against the wrong engine. Athena federation speaks
        Trino natively and is the route these sources already get from their ATHENA
        queryEngine; this asserts the guard holds even with a stale queryEngine=JDBC
        on the record.
        """
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry(engine=engine)
        )
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_glue_source_routes_athena_even_if_single(self):
        """endpoint gate: a single-source query against a GLUE source → Athena."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_glue_registry()
        )
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_no_registry_fails_safe_to_athena(self):
        """No registry to confirm endpoint → fail safe to Athena (never unconfirmed JDBC)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_jdbc_not_yet_queryable_routes_athena(self):
        """A JDBC source not yet provisioned (queryable=False) → Athena until ready."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = AsyncMock()
        reg.get_source.return_value = {"sourceType": "DATABASE", "queryEngine": "JDBC", "queryable": False}
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_cross_source_routes_athena(self):
        """Multiple catalogs → Athena federation even with a JDBC executor present."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute(
            "SELECT a.id FROM db1.s.t a JOIN db2.s.t b ON a.id = b.id",
            namespace="ns",
            data_source_id="db1",
        )
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_no_data_source_id_routes_athena(self):
        """Single catalog but no resolvable source id → Athena (JDBC can't get creds)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_default_sentinel_routes_athena(self):
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="default")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_bare_table_with_explicit_source_routes_jdbc(self):
        """Bare tables + explicit data_source_id → JDBC (NL-to-SQL retrieval-based resolution)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        result = await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="src-uuid")
        jdbc.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()
        assert result.rows[0]["engine"] == "jdbc"

    async def test_bare_table_no_source_id_no_registry_routes_athena(self):
        """Bare table SQL + no source ID + no registry → Athena."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_glue_bare_table_sole_source_still_routes_athena(self):
        """The sole-source fallback resolves a source id for bare-table SQL, but it
        requires queryEngine=JDBC — so a namespace whose only source is a Glue database
        stays on Athena rather than being handed to the direct-JDBC executor."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = _glue_registry()
        reg.find_sole_database_source = AsyncMock(return_value=reg.get_source.return_value)
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_engine_gate_order_is_what_keeps_a_glue_source_off_direct_jdbc(self):
        """``_fetch_jdbc_source`` must gate before ``_engine_has_direct_route``.

        ``_engine_has_direct_route`` defaults an absent ``configuration.engine`` to
        POSTGRESQL (a record stored without it), so it returns True for a Glue record, which has
        no ``engine`` at all.
        """
        reg = _glue_registry()
        reg.parse_configuration = SourcesRegistry.parse_configuration
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            source_db_executor=_make_executor("jdbc"),
            sources_registry=reg,
        )
        glue_record = await comp._sources.get_source("ns", "glue")

        assert comp._engine_has_direct_route(glue_record) is True
        assert await comp._fetch_jdbc_source("ns", "glue") is None


@pytest.mark.unit
class TestJdbcRouteNamespaceScopeAuthorization:
    """The direct-JDBC route enforces namespace-scope authorization.

    Routing is asserted elsewhere; these assert authorization."""

    def _registry_scoped_to(self, *databases: str):
        reg = _jdbc_registry()  # base record for routing + dialect
        reg.get_source.return_value["discoveredSchemas"] = list(databases)
        reg.sql_namespace_scope.return_value = SQLNamespaceScope(
            native_databases=frozenset(databases),
            federated_catalog_schemas=frozenset(),
        )
        return reg

    async def test_jdbc_route_invokes_namespace_scope_check(self):
        """A qualified statement routed to JDBC whose schema IS in scope executes,
        and the scope check was consulted (not skipped)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = self._registry_scoped_to("sales", "crm")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute(
            'SELECT a.id FROM "sales"."orders" a JOIN "crm"."customers" b ON a.cid = b.cid',
            namespace="ns",
            data_source_id="mydb",
        )
        reg.sql_namespace_scope.assert_awaited()  # authorization actually ran
        jdbc.execute.assert_awaited_once()

    async def test_out_of_scope_schema_on_jdbc_is_denied(self):
        """A qualified reference to a schema OUTSIDE the namespace's scope, routed
        to JDBC, is denied — the JDBC executor is never reached."""
        from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError

        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        # Scope authorizes only "sales"; the query also references "secret_hr".
        reg = self._registry_scoped_to("sales")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(
                'SELECT a.id FROM "sales"."orders" a JOIN "secret_hr"."salaries" b ON a.cid = b.cid',
                namespace="ns",
                data_source_id="mydb",
            )
        jdbc.execute.assert_not_awaited()
        athena.execute.assert_not_awaited()

    async def test_scope_unavailable_fails_closed_on_jdbc(self):
        """If the source inventory cannot be resolved, a qualified JDBC statement
        is denied rather than executed unauthorized."""
        from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError

        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = _jdbc_registry()
        reg.sql_namespace_scope.return_value = None  # inventory unavailable
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute('SELECT id FROM "sales"."orders"', namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_not_awaited()

    async def test_mixed_qualified_and_bare_table_routes_athena(self):
        """One qualified catalog + a BARE table is ambiguous → Athena,
        NOT single-source JDBC (the bare table could live in another source)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        await comp.execute(
            "SELECT o.id FROM catalog_a.public.orders o JOIN customers c ON o.cid = c.id",
            namespace="ns",
            data_source_id="catalog_a",
        )
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_all_qualified_single_catalog_routes_jdbc(self):
        """All tables qualified to one catalog, no bare table, DATABASE source → direct JDBC."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        await comp.execute(
            "SELECT o.id FROM mydb.public.orders o JOIN mydb.public.customers c ON o.cid = c.id",
            namespace="ns",
            data_source_id="mydb",
        )
        jdbc.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()

    async def test_athena_dispatch_omits_params_real_signature(self):
        """The composite must NOT forward params to Athena (real sig has none)."""
        athena = _RealSignatureAthena()
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=None)
        # Would raise TypeError if the composite forwarded params= to Athena.
        result = await comp.execute(
            "SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb", params={"x": 1}
        )
        assert result.rows == [{"engine": "athena"}]
        assert len(athena.calls) == 1

    async def test_jdbc_dispatch_receives_params(self):
        """JDBC path still receives bind params (its execute accepts them)."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb", params={"x": 1})
        jdbc.execute.assert_awaited_once()
        assert jdbc.execute.call_args.kwargs["params"] == {"x": 1}

    async def test_sole_source_fallback_routes_jdbc(self):
        """Bare SQL + no explicit source + sole JDBC source in namespace → JDBC."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = AsyncMock()
        reg.get_source.return_value = {
            "sourceType": "DATABASE",
            "queryEngine": "JDBC",
            "queryable": True,
            "sourceId": "only-source",
        }
        reg.find_sole_database_source.return_value = {
            "sourceType": "DATABASE",
            "queryEngine": "JDBC",
            "queryable": True,
            "sourceId": "only-source",
        }
        reg.parse_configuration = SourcesRegistry.parse_configuration
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="")
        jdbc.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()
        assert jdbc.execute.call_args.kwargs["data_source_id"] == "only-source"

    async def test_sole_source_fallback_multiple_sources_routes_athena(self):
        """Bare SQL + no explicit source + multiple DB sources → Athena (ambiguous)."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = AsyncMock()
        reg.find_sole_database_source.return_value = None  # multiple sources
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="")
        athena.execute.assert_awaited_once()
        jdbc.execute.assert_not_awaited()

    async def test_jdbc_path_retranspiles_trino_to_postgres(self):
        """VKG produces Trino SQL; JDBC path must re-transpile to Postgres before execution."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("POSTGRESQL")
        )
        # SUBSTR is Trino syntax; Postgres uses SUBSTRING(x FROM n FOR m)
        trino_sql = "SELECT SUBSTR(name, 1, 3) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        received_sql = jdbc.execute.call_args.args[0]
        # sqlglot rewrites SUBSTR → SUBSTRING(... FROM ... FOR ...) for postgres
        assert "SUBSTRING" in received_sql.upper()
        assert "SUBSTR(" not in received_sql.upper()

    async def test_jdbc_path_transpiles_trino_to_redshift_for_redshift_source(self):
        """a REDSHIFT-engine source must transpile to the redshift dialect.

        DATE_ADD is the clearest divergence: postgres emits interval arithmetic
        (``ts + INTERVAL '1 DAY'``, which Redshift rejects) while redshift emits
        ``DATEADD(DAY, 1, ts)``. Asserting DATEADD proves the write-dialect was
        redshift, not the hardcoded postgres of the original bug.
        """
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("REDSHIFT")
        )
        trino_sql = "SELECT DATE_ADD('day', 1, ts) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        received_sql = jdbc.execute.call_args.args[0]
        assert "DATEADD" in received_sql.upper()
        # The postgres form (INTERVAL arithmetic) must NOT be produced.
        assert "INTERVAL" not in received_sql.upper()

    async def test_jdbc_path_transpiles_trino_to_mysql_for_mysql_source(self):
        """a MYSQL-engine source must transpile to the mysql dialect.

        DATE_ADD is the clearest divergence: mysql emits
        ``DATE_ADD(ts, INTERVAL 1 DAY)`` while postgres emits interval arithmetic
        (``ts + INTERVAL '1 DAY'``). Asserting the mysql form proves the
        write-dialect was mysql (via the shared adapter registry), not postgres.
        """
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("MYSQL")
        )
        trino_sql = "SELECT DATE_ADD('day', 1, ts) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        received_sql = jdbc.execute.call_args.args[0]
        assert "DATE_ADD" in received_sql.upper()
        assert "INTERVAL" in received_sql.upper()

    async def test_jdbc_path_transpiles_trino_to_tsql_for_sqlserver_source(self):
        """a SQLSERVER-engine source must transpile to the tsql dialect.

        Trino ``STRPOS`` becomes T-SQL ``CHARINDEX`` — a construct unique to the
        tsql write-dialect — proving the composite resolved SQLSERVER -> tsql via
        the shared adapter registry, not the postgres fallback.
        """
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("SQLSERVER")
        )
        trino_sql = "SELECT STRPOS(name, 'x') FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        received_sql = jdbc.execute.call_args.args[0]
        assert "CHARINDEX" in received_sql.upper()

    async def test_sqlserver_non_ascii_constant_is_written_as_a_national_one(self):
        """SQL Server reads ``'已支付'`` in the database's code page (``???`` on the default collation): ``N'已支付'``.

        A constant of ASCII characters only stays as written, and one that already
        is a national constant stays one.
        """
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(),
            source_db_executor=jdbc,
            sources_registry=_jdbc_registry("SQLSERVER"),
        )
        await comp.execute(
            "SELECT COUNT(*) AS n FROM mydb.public.orders "
            "WHERE status = '已支付' AND city IN ('银川', 'Xi''an') AND note LIKE '%退款 it''s%' AND tag = N'加急'",
            namespace="ns",
            data_source_id="mydb",
        )
        received_sql = jdbc.execute.call_args.args[0]
        assert "status = N'已支付'" in received_sql
        assert "IN (N'银川', 'Xi''an')" in received_sql
        assert "LIKE N'%退款 it''s%'" in received_sql
        assert "tag = N'加急'" in received_sql
        assert "NN'" not in received_sql

    async def _written_for_sqlserver(self, trino_sql: str) -> str:
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(),
            source_db_executor=jdbc,
            sources_registry=_jdbc_registry("SQLSERVER"),
        )
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        return jdbc.execute.call_args.args[0]

    async def test_sqlserver_date_trunc_is_written_without_datetrunc(self):
        """``DATETRUNC`` came with SQL Server 2022; the source record does not say which version the server is."""
        written = await self._written_for_sqlserver(
            "SELECT date_trunc('month', d) AS m, date_trunc('year', d) AS y, date_trunc('quarter', d) AS q, "
            "date_trunc('day', ts) AS dd, date_trunc('hour', ts) AS h, date_trunc('minute', ts) AS mi, "
            "date_trunc('week', d) AS w FROM mydb.public.orders"
        )
        assert "DATETRUNC" not in written.upper()
        assert "CAST(DATEADD(MONTH, DATEDIFF(MONTH, 0, d), 0) AS DATE) AS m" in written
        assert "CAST(DATEADD(YEAR, DATEDIFF(YEAR, 0, d), 0) AS DATE) AS y" in written
        assert "CAST(DATEADD(QUARTER, DATEDIFF(QUARTER, 0, d), 0) AS DATE) AS q" in written
        assert "CAST(DATEADD(DAY, DATEDIFF(DAY, 0, ts), 0) AS DATE) AS dd" in written
        assert "DATEADD(HOUR, DATEDIFF(HOUR, 0, ts), 0) AS h" in written
        assert "DATEADD(MINUTE, DATEDIFF(MINUTE, 0, ts), 0) AS mi" in written
        # The Monday of the week, whatever DATEFIRST the session has.
        assert "DATEADD(DAY, -(((DATEDIFF(DAY, 0, d) % 7) + 7) % 7), CAST(d AS DATE)) AS w" in written

    async def test_sqlserver_date_trunc_inside_group_by_and_inside_another_function(self):
        written = await self._written_for_sqlserver(
            "SELECT date_trunc('month', d) AS m, COUNT(*) AS n, greatest(date_trunc('month', d), d2) AS g "
            "FROM mydb.public.orders GROUP BY date_trunc('month', d), d2"
        )
        assert "DATETRUNC" not in written.upper() and "GREATEST" not in written.upper()
        assert written.count("CAST(DATEADD(MONTH, DATEDIFF(MONTH, 0, d), 0) AS DATE)") >= 4

    async def test_sqlserver_a_unit_it_has_no_form_for_is_left_to_the_writer(self):
        written = await self._written_for_sqlserver("SELECT date_trunc('second', ts) AS s FROM mydb.public.orders")
        assert "DATETRUNC(SECOND, ts)" in written

    async def test_sqlserver_greatest_and_least_are_written_as_case(self):
        """``GREATEST`` / ``LEAST`` came with SQL Server 2022. NULL when any argument is NULL, as in Trino."""
        written = await self._written_for_sqlserver(
            "SELECT greatest(a, b) AS g, least(a, b + 1) AS l FROM mydb.public.orders"
        )
        assert "CASE WHEN a IS NULL OR b IS NULL THEN NULL WHEN a >= b THEN a ELSE b END AS g" in written
        assert (
            "CASE WHEN a IS NULL OR (b + 1) IS NULL THEN NULL WHEN a <= (b + 1) THEN a ELSE (b + 1) END AS l" in written
        )

    async def test_sqlserver_greatest_of_many_arguments_is_left_to_the_writer(self):
        written = await self._written_for_sqlserver("SELECT greatest(a, b, c, d, e) AS g FROM mydb.public.orders")
        assert "GREATEST(a, b, c, d, e)" in written

    async def test_sqlserver_order_by_an_alias_is_written_as_the_aliased_expression(self):
        """SQL Server reads no alias inside the expression that puts NULL last ("Invalid column name 's'")."""
        ascending = await self._written_for_sqlserver(
            "SELECT status AS s, COUNT(*) AS n FROM mydb.public.orders GROUP BY status ORDER BY s, n"
        )
        descending = await self._written_for_sqlserver(
            "SELECT status AS s, COUNT(*) AS n FROM mydb.public.orders GROUP BY status ORDER BY s DESC, N DESC"
        )
        nulls_first = await self._written_for_sqlserver(
            "SELECT status AS s FROM mydb.public.orders ORDER BY s NULLS FIRST"
        )
        assert ascending.endswith(
            "ORDER BY CASE WHEN status IS NULL THEN 1 ELSE 0 END, status, "
            "CASE WHEN COUNT_BIG(*) IS NULL THEN 1 ELSE 0 END, COUNT_BIG(*)"
        )
        # NULL is last in a descending order on SQL Server as in Trino: nothing is put in front.
        assert descending.endswith("ORDER BY status DESC, COUNT_BIG(*) DESC")
        assert nulls_first.endswith("ORDER BY status")

    async def test_sqlserver_group_by_a_position_is_written_as_that_item_of_the_select_list(self):
        """T-SQL has no ``GROUP BY 1``; a by-month question is written with it."""
        by_month = await self._written_for_sqlserver(
            "SELECT date_trunc('month', d) AS m, COUNT(*) AS n FROM mydb.public.orders GROUP BY 1 ORDER BY m"
        )
        two_keys = await self._written_for_sqlserver(
            "SELECT status, customer_id AS c, SUM(amount) AS total FROM mydb.public.orders GROUP BY 1, 2 ORDER BY 1"
        )
        month = "CAST(DATEADD(MONTH, DATEDIFF(MONTH, 0, d), 0) AS DATE)"
        assert f"GROUP BY {month} ORDER BY CASE WHEN {month} IS NULL THEN 1 ELSE 0 END, {month}" in by_month
        # A position in ORDER BY is one SQL Server reads, but NULL would come first: the item, with NULL placed.
        assert two_keys.endswith(
            "GROUP BY status, customer_id ORDER BY CASE WHEN status IS NULL THEN 1 ELSE 0 END, status"
        )

    async def test_sqlserver_an_alias_named_like_a_column_is_the_alias(self):
        written = await self._written_for_sqlserver(
            "SELECT id, -amount AS amount FROM mydb.public.orders ORDER BY amount"
        )
        assert written.endswith("ORDER BY CASE WHEN -amount IS NULL THEN 1 ELSE 0 END, -amount")

    async def test_sqlserver_order_by_a_position_puts_null_last_like_the_other_engines(self):
        ascending = await self._written_for_sqlserver(
            "SELECT status AS s, id FROM mydb.public.orders ORDER BY 1, 2 DESC"
        )
        assert ascending.endswith("ORDER BY CASE WHEN status IS NULL THEN 1 ELSE 0 END, status, id DESC")

    async def test_sqlserver_distinct_with_a_key_that_places_null_is_written_as_group_by(self):
        """SQL Server: "ORDER BY items must appear in the select list if SELECT DISTINCT is specified"."""
        cities = await self._written_for_sqlserver("SELECT DISTINCT city FROM mydb.public.customers ORDER BY city")
        two = await self._written_for_sqlserver(
            "SELECT DISTINCT 'x' AS k, o.status, amount * 2 AS d FROM mydb.public.orders AS o "
            "ORDER BY d, 2 DESC LIMIT 5"
        )
        # The text carries its row cap: it is written once, with the cap, for the engine.
        assert cities == (
            "SELECT TOP 1001 city FROM mydb.[public].customers GROUP BY city "
            "ORDER BY CASE WHEN city IS NULL THEN 1 ELSE 0 END, city"
        )
        assert "DISTINCT" not in cities
        # The constant is not grouped by; the position and the alias are the items they stand for.
        assert two.startswith("SELECT TOP 5 'x' AS k, o.status, amount * 2 AS d FROM")
        assert two.endswith(
            "GROUP BY o.status, amount * 2 "
            "ORDER BY CASE WHEN amount * 2 IS NULL THEN 1 ELSE 0 END, amount * 2, o.status DESC"
        )

    @pytest.mark.parametrize(
        "trino_sql",
        [
            # No key needs NULL placed: SQL Server takes these as they are.
            "SELECT DISTINCT city FROM mydb.public.customers ORDER BY city DESC",
            "SELECT DISTINCT city FROM mydb.public.customers ORDER BY city NULLS FIRST",
            "SELECT DISTINCT city FROM mydb.public.customers",
            # Not the same statement when grouped: a star, an aggregate, a window function, a subquery,
            # a GROUP BY of its own.
            "SELECT DISTINCT * FROM mydb.public.customers ORDER BY name",
            "SELECT DISTINCT COUNT(*) AS n FROM mydb.public.customers ORDER BY n",
            "SELECT DISTINCT city, ROW_NUMBER() OVER (ORDER BY id DESC) AS rn FROM mydb.public.customers ORDER BY city",
            "SELECT DISTINCT city, (SELECT MAX(id) FROM mydb.public.orders) AS m "
            "FROM mydb.public.customers ORDER BY city",
            "SELECT DISTINCT city FROM mydb.public.customers GROUP BY city, name ORDER BY city",
        ],
    )
    async def test_sqlserver_distinct_is_kept_where_group_by_is_not_needed_or_not_the_same(self, trino_sql):
        written = await self._written_for_sqlserver(trino_sql)
        assert written.startswith("SELECT DISTINCT ")

    @pytest.mark.parametrize(
        ("trino_sql", "kept"),
        [
            # A name with its table in front is the table's column, not the alias.
            (
                "SELECT -o.amount AS amount FROM mydb.public.orders AS o ORDER BY o.amount DESC",
                "ORDER BY o.amount DESC",
            ),
            # An alias two items have names no one expression.
            ("SELECT a AS k, b AS k FROM mydb.public.orders ORDER BY k DESC", "ORDER BY k DESC"),
            # The keys of a set operation name its output columns.
            (
                "SELECT a AS k FROM mydb.public.orders UNION ALL SELECT b FROM mydb.public.orders ORDER BY k DESC",
                "ORDER BY k DESC",
            ),
            # No item of the select list at that position, and every column is no one key.
            ("SELECT a, COUNT(*) AS n FROM mydb.public.orders GROUP BY 3", "GROUP BY 3"),
            ("SELECT * FROM mydb.public.orders GROUP BY 1", "GROUP BY 1"),
            ("SELECT * FROM mydb.public.orders ORDER BY 1 DESC", "ORDER BY 1 DESC"),
            # SQL Server refuses a constant as a key: an alias or a position that stands for one stays.
            ("SELECT 'x' AS k, id FROM mydb.public.orders ORDER BY k DESC", "ORDER BY k DESC"),
            ("SELECT 'x' AS k, id FROM mydb.public.orders ORDER BY 1 DESC", "ORDER BY 1 DESC"),
        ],
    )
    async def test_sqlserver_a_key_that_is_no_one_item_of_the_select_list_is_left_as_written(self, trino_sql, kept):
        assert (await self._written_for_sqlserver(trino_sql)).endswith(kept)

    @pytest.mark.parametrize(
        "trino_sql",
        [
            "SELECT status AS s, COUNT(*) AS n FROM mydb.public.orders GROUP BY 1 ORDER BY n, s",
            "SELECT o.status AS s, c.city AS amount, SUM(o.amount) AS total FROM mydb.public.orders AS o "
            "JOIN mydb.public.customers AS c ON c.id = o.customer_id GROUP BY 1, 2 ORDER BY amount, total DESC",
            "SELECT id, -amount AS amount FROM mydb.public.orders ORDER BY amount",
            "SELECT status, customer_id AS c FROM mydb.public.orders ORDER BY 2, 1 DESC",
            "SELECT DISTINCT o.status AS s, c.city FROM mydb.public.orders AS o "
            "JOIN mydb.public.customers AS c ON c.id = o.customer_id ORDER BY s, 2",
        ],
    )
    async def test_sqlserver_the_keys_written_out_read_the_tables_and_columns_of_the_statement(self, trino_sql):
        """The firewall judged the statement as it was written; what runs reads nothing else."""

        def reads(sql: str, dialect: str) -> tuple[set[str], set[tuple[str, str]]]:
            tree = sqlglot.parse_one(sql, read=dialect)
            aliases = {alias.alias.lower() for alias in tree.find_all(sqlglot.exp.Alias)}
            tables = {table.name.lower() for table in tree.find_all(sqlglot.exp.Table)}
            columns = {(column.table.lower(), column.name.lower()) for column in tree.find_all(sqlglot.exp.Column)}
            # A bare name that is an alias of the select list is no column of a table...
            named = {column for column in columns if column[0] or column[1] not in aliases}
            # ...unless the aliased expression itself reads the column of that name.
            for alias in tree.find_all(sqlglot.exp.Alias):
                named |= {(c.table.lower(), c.name.lower()) for c in alias.this.find_all(sqlglot.exp.Column)}
            return tables, named

        written = await self._written_for_sqlserver(trino_sql)

        assert reads(written, "tsql") == reads(trino_sql, "trino")

    async def _written_for(self, engine: str, trino_sql: str) -> str:
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(), source_db_executor=jdbc, sources_registry=_jdbc_registry(engine)
        )
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        return jdbc.execute.call_args.args[0]

    async def test_sqlserver_varchar_is_written_as_nvarchar(self):
        """SQL Server's ``VARCHAR`` in a conversion: 30 characters of the code page. ``已支付`` becomes ``???``."""
        written = await self._written_for_sqlserver(
            "SELECT CAST(status AS VARCHAR) AS a, CAST(status AS VARCHAR(10)) AS b, "
            "TRY_CAST(note AS VARCHAR(100000)) AS c, CAST(code AS CHAR(2)) AS d, CAST('已支付' AS VARCHAR) AS e "
            "FROM mydb.public.orders"
        )
        assert "CAST(status AS NVARCHAR(MAX)) AS a" in written
        assert "CAST(status AS NVARCHAR(10)) AS b" in written
        assert "TRY_CAST(note AS NVARCHAR(MAX)) AS c" in written
        assert "CAST(code AS CHAR(2)) AS d" in written
        assert "CAST(N'已支付' AS NVARCHAR(MAX)) AS e" in written

    async def test_mysql_decimal_without_a_precision_is_given_room(self):
        """MySQL's ``DECIMAL`` is ``DECIMAL(10, 0)``: anything above 9999999999 comes back as 9999999999."""
        written = await self._written_for(
            "MYSQL",
            "SELECT CAST(SUM(amount) AS DECIMAL) AS a, CAST(amount AS DECIMAL(12, 2)) AS b, "
            "amount * DECIMAL '1.1' AS c FROM mydb.public.orders",
        )
        assert "CAST(SUM(amount) AS DECIMAL(38, 0)) AS a" in written
        assert "CAST(amount AS DECIMAL(12, 2)) AS b" in written
        assert "amount * CAST('1.1' AS DECIMAL(2, 1)) AS c" in written

    @pytest.mark.parametrize(
        ("engine", "kept"),
        [("POSTGRESQL", "AS DECIMAL)"), ("REDSHIFT", "AS DECIMAL)"), ("SQLSERVER", "AS NUMERIC)")],
    )
    async def test_a_conversion_to_decimal_without_a_precision_is_the_engine_s_own_elsewhere(self, engine, kept):
        """A direct source's statement is mostly written for that engine: ``x::numeric`` keeps decimals on PG."""
        written = await self._written_for(engine, "SELECT CAST(SUM(amount) AS DECIMAL) AS a FROM mydb.public.orders")
        assert f"CAST(SUM(amount) {kept} AS a" in written

    async def test_mysql_order_by_a_position_is_written_as_its_item_so_that_null_is_placed(self):
        """MySQL sorts NULL first ascending; the writer places it last for a name, not for a position."""
        written = await self._written_for(
            "MYSQL", "SELECT NULLIF(status, 'x') AS s, city, amount * 2 FROM mydb.public.orders ORDER BY 1, 2 DESC, 3"
        )
        assert written.endswith(
            "ORDER BY CASE WHEN s IS NULL THEN 1 ELSE 0 END, s, city DESC, "
            "CASE WHEN amount * 2 IS NULL THEN 1 ELSE 0 END, amount * 2 LIMIT 1001"
        )

    @pytest.mark.parametrize(
        "sql",
        [
            # Under DISTINCT MySQL takes only what the select list holds: the expression stays a position.
            "SELECT DISTINCT amount * 2, city FROM mydb.public.orders ORDER BY 1, 2",
            # The keys of a set operation name its output columns.
            "SELECT city FROM mydb.public.orders UNION SELECT name FROM mydb.public.orders ORDER BY 1",
        ],
    )
    async def test_mysql_is_not_handed_a_position_that_null_cannot_be_placed_for(self, sql):
        """MySQL sorts NULL first ascending where the statement's dialect sorts it last: Athena runs it as written."""
        jdbc, athena = _make_executor("jdbc"), _RealSignatureAthena()
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("MYSQL")
        )

        await comp.execute(sql, namespace="ns", data_source_id="mydb")

        jdbc.execute.assert_not_called()
        assert athena.calls[0]["sql"] == sql

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    async def test_postgresql_family_places_null_for_a_position_by_itself(self, engine):
        written = await self._written_for(engine, "SELECT city AS c, name FROM mydb.public.orders ORDER BY 1, 2 DESC")
        assert written.endswith("ORDER BY 1, 2 DESC NULLS LAST LIMIT 1001")

    DATE_PARTS = (
        "SELECT year(d) AS y, quarter(d) AS q, month(d) AS m, day(d) AS dd, day_of_month(d) AS dm, "
        "day_of_year(d) AS dy, hour(ts) AS h, minute(ts) AS mi, second(ts) AS s, week(d) AS w, "
        "day_of_week(d) AS dw, year_of_week(d) AS yw, COUNT(*) AS n FROM mydb.public.orders GROUP BY year(d), 2"
    )
    EXTRACTED = (
        "CAST(EXTRACT(YEAR FROM d) AS BIGINT) AS y, CAST(EXTRACT(QUARTER FROM d) AS BIGINT) AS q, "
        "CAST(EXTRACT(MONTH FROM d) AS BIGINT) AS m, CAST(EXTRACT(DAY FROM d) AS BIGINT) AS dd, "
        "CAST(EXTRACT(DAY FROM d) AS BIGINT) AS dm, CAST(EXTRACT(DOY FROM d) AS BIGINT) AS dy, "
        "CAST(EXTRACT(HOUR FROM ts) AS BIGINT) AS h, CAST(EXTRACT(MINUTE FROM ts) AS BIGINT) AS mi, "
        "CAST(FLOOR(EXTRACT(SECOND FROM ts)) AS BIGINT) AS s, "
    )

    async def test_postgresql_one_part_of_a_date_is_written_as_extract(self):
        """``year(x)`` as Trino's documentation writes it does not reach PostgreSQL as ``YEAR(x)``, which it lacks."""
        written = await self._written_for("POSTGRESQL", self.DATE_PARTS)

        assert written.startswith("SELECT " + self.EXTRACTED)
        # The ISO week, which PostgreSQL has a field for each part of (checked against a real Trino).
        assert (
            "CAST(EXTRACT(WEEK FROM d) AS BIGINT) AS w, CAST(EXTRACT(ISODOW FROM d) AS BIGINT) AS dw, "
            "CAST(EXTRACT(ISOYEAR FROM d) AS BIGINT) AS yw"
        ) in written
        assert "GROUP BY CAST(EXTRACT(YEAR FROM d) AS BIGINT), 2" in written

    async def test_redshift_one_part_of_a_date_is_written_as_extract_and_the_iso_week_is_left(self):
        written = await self._written_for("REDSHIFT", self.DATE_PARTS)

        assert written.startswith("SELECT " + self.EXTRACTED)
        # Not run on a real Redshift, whose week fields are its own: left to the writer.
        assert "WEEK_OF_YEAR(d) AS w, DAYOFWEEK_ISO(d) AS dw, YEAR_OF_WEEK(d) AS yw" in written

    @pytest.mark.parametrize("engine", ["MYSQL", "SQLSERVER"])
    async def test_the_other_engines_keep_their_own_functions_for_a_part_of_a_date(self, engine):
        written = await self._written_for(engine, "SELECT year(d) AS y, month(d) AS m FROM mydb.public.orders")
        assert "YEAR(d) AS y, MONTH(d) AS m" in written

    async def test_redshift_string_aggregate_puts_its_order_into_within_group(self):
        """The writer's ``LISTAGG(x ORDER BY y, ',')`` is a syntax error on Redshift."""
        written = await self._written_for(
            "REDSHIFT",
            "SELECT city, listagg(name, ',') WITHIN GROUP (ORDER BY id DESC) AS names "
            "FROM mydb.public.customers GROUP BY city",
        )
        assert "LISTAGG(name, ',') WITHIN GROUP (ORDER BY id DESC" in written
        assert "LISTAGG(name ORDER BY" not in written

    async def test_redshift_string_aggregate_without_an_order_is_as_the_writer_has_it(self):
        written = await self._written_for("REDSHIFT", "SELECT listagg(name, ',') AS names FROM mydb.public.customers")
        assert "LISTAGG(name, ',') AS names" in written and "WITHIN GROUP" not in written

    @pytest.mark.parametrize(
        ("engine", "expected"),
        [
            ("REDSHIFT", "LISTAGG(name, '-') WITHIN GROUP (ORDER BY id"),
            ("MYSQL", "GROUP_CONCAT(name ORDER BY"),
            ("SQLSERVER", "STRING_AGG(name, '-') WITHIN GROUP (ORDER BY"),
            # PostgreSQL has arrays: the statement is written as it was meant.
            ("POSTGRESQL", "ARRAY_TO_STRING(ARRAY_AGG(name ORDER BY id), '-')"),
        ],
    )
    async def test_an_array_collected_only_to_be_joined_is_the_engine_s_string_aggregate(self, engine, expected):
        written = await self._written_for(
            engine, "SELECT array_join(array_agg(name ORDER BY id), '-') AS names FROM mydb.public.customers"
        )
        assert expected in written
        if engine != "POSTGRESQL":
            assert "ARRAY_AGG" not in written and "ARRAY_TO_STRING" not in written

    async def test_sqlserver_string_aggregate_over_distinct_values_is_not_sent_to_the_engine(self):
        """SQL Server's STRING_AGG has no DISTINCT; a written text that loses it returns duplicates, without an error.

        Written as a plain STRING_AGG, ``array_join(array_agg(DISTINCT status), ',')`` over three distinct
        statuses in four rows comes back from SQL Server 2019 as four values. Athena runs the statement
        as it was written.
        """
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("SQLSERVER")
        )
        statement = "SELECT array_join(array_agg(DISTINCT status), ',') AS s FROM mydb.public.orders"

        result = await comp.execute(statement, namespace="ns", data_source_id="mydb")

        jdbc.execute.assert_not_awaited()
        assert [call["sql"] for call in athena.calls] == [statement]
        assert result.rows == [{"engine": "athena"}]

    @pytest.mark.parametrize(
        ("engine", "trino_sql"),
        [
            ("REDSHIFT", "SELECT array_join(array_agg(name), ',', 'none') AS names FROM mydb.public.customers"),
            ("MYSQL", "SELECT array_join(array_agg(name), ',', 'none') AS names FROM mydb.public.customers"),
            ("SQLSERVER", "SELECT array_join(array_agg(name), ',', 'none') AS names FROM mydb.public.customers"),
        ],
    )
    async def test_a_join_with_a_null_replacement_is_left_to_the_writer(self, engine, trino_sql):
        written = await self._written_for(engine, trino_sql)
        assert "LISTAGG" not in written and "GROUP_CONCAT(name SEPARATOR" not in written

    @pytest.mark.parametrize(
        ("engine", "plain", "ordered", "listagg"),
        [
            (
                "MYSQL",
                "GROUP_CONCAT(DISTINCT name SEPARATOR ',')",
                "GROUP_CONCAT(DISTINCT name ORDER BY name DESC SEPARATOR '; ')",
                "GROUP_CONCAT(DISTINCT name ORDER BY CASE WHEN name IS NULL THEN 1 ELSE 0 END, name SEPARATOR '/')",
            ),
            (
                "REDSHIFT",
                "LISTAGG(DISTINCT name, ',')",
                "LISTAGG(DISTINCT name, '; ') WITHIN GROUP (ORDER BY name DESC NULLS LAST)",
                "LISTAGG(DISTINCT name, '/') WITHIN GROUP (ORDER BY name)",
            ),
            (
                "POSTGRESQL",
                "ARRAY_TO_STRING(ARRAY_AGG(DISTINCT name), ',')",
                "ARRAY_TO_STRING(ARRAY_AGG(DISTINCT name ORDER BY name DESC NULLS LAST), '; ')",
                "STRING_AGG(DISTINCT name, '/' ORDER BY name)",
            ),
        ],
    )
    async def test_distinct_values_joined_keep_the_distinct_in_each_engine_s_own_aggregate(
        self, engine, plain, ordered, listagg
    ):
        """MySQL is not handed ``ARRAY_TO_STRING(GROUP_CONCAT(DISTINCT name), ',')``, a function it lacks."""
        written = await self._written_for(
            engine,
            "SELECT array_join(array_agg(DISTINCT name), ',') AS a, "
            "array_join(array_agg(DISTINCT name ORDER BY name DESC), '; ') AS b, "
            "listagg(DISTINCT name, '/') WITHIN GROUP (ORDER BY name) AS c FROM mydb.public.customers",
        )
        assert f"{plain} AS a" in written
        assert f"{ordered} AS b" in written
        assert f"{listagg} AS c" in written
        assert "ARRAY_TO_STRING(GROUP_CONCAT" not in written

    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT array_join(array_agg(DISTINCT status ORDER BY status), ',') AS s FROM mydb.public.orders",
            "SELECT listagg(DISTINCT status, ',') WITHIN GROUP (ORDER BY status) AS s FROM mydb.public.orders",
            "SELECT listagg(DISTINCT status, ',') AS s FROM mydb.public.orders",
        ],
    )
    async def test_sqlserver_distinct_values_with_an_order_go_to_athena_too(self, statement):
        """With an order the DISTINCT sits inside it; the ``tsql`` writer drops it, and duplicates would come back."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("SQLSERVER")
        )

        await comp.execute(statement, namespace="ns", data_source_id="mydb")

        jdbc.execute.assert_not_awaited()
        assert [call["sql"] for call in athena.calls] == [statement]

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT", "MYSQL"])
    async def test_other_engines_keep_their_own_date_trunc_and_greatest(self, engine):
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(), source_db_executor=jdbc, sources_registry=_jdbc_registry(engine)
        )
        await comp.execute(
            "SELECT date_trunc('month', d) AS m, greatest(a, b) AS g FROM mydb.public.orders",
            namespace="ns",
            data_source_id="mydb",
        )
        written = jdbc.execute.call_args.args[0].upper()
        assert "DATEDIFF" not in written and "GREATEST(A, B)" in written

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT", "MYSQL"])
    async def test_other_engines_get_the_constant_as_written(self, engine):
        """Their connections carry UTF-8 text; ``N'…'`` there is another type or not a constant at all."""
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(), source_db_executor=jdbc, sources_registry=_jdbc_registry(engine)
        )
        await comp.execute(
            "SELECT COUNT(*) AS n FROM mydb.public.orders WHERE status = '已支付'",
            namespace="ns",
            data_source_id="mydb",
        )
        assert "status = '已支付'" in jdbc.execute.call_args.args[0]

    async def test_sqlserver_constant_that_would_close_its_quotes_is_still_refused(self):
        """The national spelling goes through the same check as every written constant."""
        from coa_serve.clients.db_adapters import get_adapter
        from coa_serve.clients.db_adapters.sqlserver import SqlServerAdapter

        tree = sqlglot.parse_one("SELECT 1 FROM t WHERE a = '已支付'' OR 1=1 --'", read="trino")
        written = get_adapter("SQLSERVER").prepare_tree(tree).sql(dialect="tsql")
        assert isinstance(get_adapter("SQLSERVER"), SqlServerAdapter)
        assert written == "SELECT 1 FROM t WHERE a = N'已支付'' OR 1=1 --'"
        assert [type(n).__name__ for n in sqlglot.parse_one(written, read="tsql").find_all(sqlglot.exp.National)] == [
            "National"
        ]

    async def test_jdbc_explicit_source_does_single_get_source_lookup(self):
        """The explicit-source JDBC path calls get_source exactly once."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        reg = _jdbc_registry("REDSHIFT")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute(
            "SELECT DATE_ADD('day', 1, ts) FROM mydb.public.orders",
            namespace="ns",
            data_source_id="mydb",
        )
        jdbc.execute.assert_awaited_once()
        # Exactly one get_source round-trip for the whole dispatch (gate + dialect reuse it).
        assert reg.get_source.await_count == 1

    async def test_jdbc_sole_source_does_no_extra_get_source_lookup(self):
        """perf guard: the sole-source fallback resolves via
        find_sole_database_source and reuses that record for dialect — it must NOT
        call get_source at all on the JDBC path.
        """
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        reg = AsyncMock()
        sole = {
            "sourceType": "DATABASE",
            "queryEngine": "JDBC",
            "queryable": True,
            "sourceId": "only-source",
            "configuration": '{"engine": "REDSHIFT"}',
        }
        reg.find_sole_database_source.return_value = sole
        reg.parse_configuration = SourcesRegistry.parse_configuration
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc, sources_registry=reg)
        await comp.execute("SELECT DATE_ADD('day', 1, ts) FROM orders", namespace="ns", data_source_id="")
        jdbc.execute.assert_awaited_once()
        # Sole-source path reuses find_sole_database_source's record — no get_source.
        reg.get_source.assert_not_awaited()
        # And the reused record still drives redshift dialect selection.
        assert "DATEADD" in jdbc.execute.call_args.args[0].upper()

    async def test_jdbc_path_postgres_source_keeps_postgres_dialect(self):
        """regression guard: a POSTGRESQL source keeps postgres interval arithmetic."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("POSTGRESQL")
        )
        trino_sql = "SELECT DATE_ADD('day', 1, ts) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        received_sql = jdbc.execute.call_args.args[0]
        assert "INTERVAL" in received_sql.upper()
        assert "DATEADD" not in received_sql.upper()

    async def test_jdbc_path_missing_engine_config_fails_safe_to_postgres(self):
        """a source with no engine in its config falls back to postgres (previous behavior)."""
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry(engine="")
        )
        trino_sql = "SELECT DATE_ADD('day', 1, ts) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        received_sql = jdbc.execute.call_args.args[0]
        assert "INTERVAL" in received_sql.upper()
        assert "DATEADD" not in received_sql.upper()

    async def test_athena_path_does_not_retranspile(self):
        """Athena runs Trino SQL natively — SQL reaches Athena unchanged."""
        athena = _RealSignatureAthena()
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=None)
        trino_sql = "SELECT SUBSTR(name, 1, 3) FROM mydb.public.orders"
        await comp.execute(trino_sql, namespace="ns", data_source_id="mydb")
        received_sql = athena.calls[0]["sql"]
        # SQL passed to Athena unchanged — Athena/Trino handles SUBSTR natively
        assert "SUBSTR(" in received_sql

    async def test_jdbc_transpile_failure_falls_back_to_athena(self):
        """If sqlglot transpile fails, the query falls back to Athena (which runs
        Trino SQL natively) rather than forwarding untranspiled Trino SQL to the
        JDBC engine, where it would run with wrong semantics or be rejected."""
        from unittest.mock import patch

        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        bad_sql = "SELECT @@INVALID_TRINO FROM mydb.public.t"
        patch_target = "coa_serve.clients.composite_executor._written_for_engine"
        # transpile raises SqlglotError on parse/unsupported/optimize failures — the
        # executor catches THAT specifically (a generic bug must propagate, not reroute).
        with patch(patch_target, side_effect=sqlglot.errors.ParseError("parse error")):
            result = await comp.execute(bad_sql, namespace="ns", data_source_id="mydb")
        # JDBC executor must NOT be called; Athena handles it with the ORIGINAL SQL.
        jdbc.execute.assert_not_awaited()
        assert len(athena.calls) == 1
        assert athena.calls[0]["sql"] == bad_sql
        assert result.rows == [{"engine": "athena"}]

    async def test_jdbc_transpile_failure_log_omits_sql(self):
        """CWE-532: the fallback warning must not carry the SQL —
        neither directly nor via the sqlglot error message, which echoes a snippet."""
        from unittest.mock import patch

        import structlog.testing

        comp = CompositeQueryExecutor(
            athena_executor=_RealSignatureAthena(),
            source_db_executor=_make_executor("jdbc"),
            sources_registry=_jdbc_registry(),
        )
        sql = "SELECT * FROM mydb.public.t WHERE email = 'alice@example.com'"
        err = sqlglot.errors.ParseError(f"Invalid expression. Line 1.\n  {sql}")
        with (
            patch("coa_serve.clients.composite_executor._written_for_engine", side_effect=err),
            structlog.testing.capture_logs() as logs,
        ):
            await comp.execute(sql, namespace="ns", data_source_id="mydb")
        event = next(log for log in logs if log["event"] == "jdbc_trino_transpile_failed_fallback_athena")
        assert event["sql_len"] == len(sql)
        assert event["error_type"] == "ParseError"
        assert "alice@example.com" not in repr(logs)

    async def test_jdbc_transpile_unexpected_error_propagates(self):
        """A non-sqlglot error during transpile (a real bug) must PROPAGATE, not be
        silently rerouted to Athena — the except is narrowed to SqlglotError."""
        from unittest.mock import patch

        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        patch_target = "coa_serve.clients.composite_executor._written_for_engine"
        with (
            patch(patch_target, side_effect=RuntimeError("unexpected bug")),
            pytest.raises(RuntimeError, match="unexpected bug"),
        ):
            await comp.execute("SELECT 1 FROM mydb.public.t", namespace="ns", data_source_id="mydb")
        # Neither executor should have been used — the bug surfaced instead.
        jdbc.execute.assert_not_awaited()
        assert len(athena.calls) == 0

    async def test_health_check_includes_both(self):
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(athena_executor=athena, source_db_executor=jdbc)
        health = await comp.health_check()
        assert health["status"] == "ok"
        assert "athena" in health and "source_db" in health


@pytest.mark.unit
class TestAthenaLimitInjection:
    """dialect-aware LIMIT injection on the Athena/Trino path."""

    @staticmethod
    def _inject(sql: str, max_rows: int = 1000) -> str:
        from coa_serve.clients.athena import AthenaQueryExecutor

        return AthenaQueryExecutor._inject_limit(sql, max_rows)

    def test_caps_larger_existing_limit(self):
        out = self._inject("SELECT id FROM orders LIMIT 100000", 1000)
        assert "100000" not in out
        assert "LIMIT 1000" in out.upper()

    def test_unparseable_sql_falls_back_to_textual_append(self):
        # Garbage that sqlglot can't parse → still gets a textual LIMIT appended.
        out = self._inject(")(*&^ not sql", 50)
        assert out.rstrip().upper().endswith("LIMIT 50")

    def test_does_not_mutate_inner_subquery_limit(self):
        """Capping a descendant LIMIT changes results (e.g. COUNT).
        Inner LIMIT 2000 must NOT be lowered; an outer LIMIT IS added instead."""
        out = self._inject("SELECT count(*) FROM (SELECT * FROM orders LIMIT 2000) t", 1000)
        assert "2000" in out  # inner limit preserved
        assert out.rstrip().upper().endswith("LIMIT 1000")  # outer cap appended

    def test_outer_query_with_only_inner_limit_still_capped(self):
        """A small subquery LIMIT must not be mistaken for an outer cap."""
        sql = "SELECT a.x FROM (SELECT x FROM orders LIMIT 5) a JOIN other_tbl o ON a.x = o.x"
        out = self._inject(sql, 1000)
        assert "LIMIT 5" in out  # inner preserved
        assert out.rstrip().upper().endswith("LIMIT 1000")  # outer cap added


def _redshift_glue_registry(queryable=True, source_id="src-redshift"):
    """Registry mock returning a Glue source that opted into Redshift execution
    (sourceType=DATABASE, queryEngine=REDSHIFT)."""
    reg = AsyncMock()
    record = {
        "sourceId": source_id,
        "sourceType": "DATABASE",
        "sourceSubType": "GLUE_DATABASE",
        "queryEngine": "REDSHIFT",
        "queryable": queryable,
        "redshiftWorkgroup": "my-wg",
        "athenaDatabase": "insurance_lake",
    }
    reg.get_source.return_value = record
    reg.find_sole_database_source.return_value = record
    return reg


@pytest.mark.unit
class TestRedshiftDispatch:
    """Glue sources with queryEngine=REDSHIFT route to the Redshift executor."""

    async def test_redshift_glue_source_routes_redshift(self):
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        result = await comp.execute(
            "SELECT id FROM awsdatacatalog.insurance_lake.claims",
            namespace="ns",
            data_source_id="src-redshift",
        )
        redshift.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()
        assert result.rows[0]["engine"] == "redshift"

    async def test_redshift_sole_source_no_id_routes_redshift(self):
        """No explicit data_source_id: the namespace's SOLE Glue source with
        queryEngine=REDSHIFT is resolved via find_sole_database_source → Redshift
        (mirrors the JDBC sole-source path)."""
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            "SELECT id FROM awsdatacatalog.insurance_lake.claims",
            namespace="ns",
            data_source_id="",
        )
        redshift.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()

    async def test_no_redshift_executor_falls_back_to_athena(self):
        """Without a Redshift executor wired, a REDSHIFT-engine Glue source → Athena
        (deployed behaviour never regresses)."""
        athena = _make_executor("athena")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=None,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            "SELECT id FROM awsdatacatalog.insurance_lake.claims",
            namespace="ns",
            data_source_id="src-redshift",
        )
        athena.execute.assert_awaited_once()

    async def test_athena_glue_source_never_routes_redshift(self):
        """A normal ATHENA Glue source is untouched by the Redshift path."""
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_glue_registry(),
        )
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    async def test_redshift_not_yet_queryable_falls_back_to_athena(self):
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(queryable=False),
        )
        await comp.execute(
            "SELECT id FROM awsdatacatalog.insurance_lake.claims",
            namespace="ns",
            data_source_id="src-redshift",
        )
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    async def test_redshift_registry_error_fails_safe_to_athena(self):
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        reg = AsyncMock()
        reg.get_source.side_effect = RuntimeError("ddb throttled")
        comp = CompositeQueryExecutor(athena_executor=athena, redshift_executor=redshift, sources_registry=reg)
        await comp.execute(
            "SELECT id FROM awsdatacatalog.insurance_lake.claims",
            namespace="ns",
            data_source_id="src-redshift",
        )
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    async def test_cross_catalog_sql_never_routes_redshift(self):
        """Qualified cross-catalog SQL must go to Athena, not Redshift.

        Redshift reaches Glue via Spectrum (``awsdatacatalog`` only) and cannot
        address an Athena federated connector catalog at all. The sole DATABASE
        source can still be Redshift-routed while the query's OTHER source is
        Glue/S3 (not a DATABASE source), so the sole-source resolution succeeds
        and only the catalog count can stop the misroute.
        """
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            'SELECT a.id FROM "awsdatacatalog"."insurance_lake"."claims" a '
            'JOIN "pg_cat"."public"."policies" b ON a.id = b.claim_id',
            namespace="ns",
            data_source_id="",
        )
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    @pytest.mark.parametrize("sql", ["SELECT * FROM fedcat.sales.orders", 'SELECT * FROM "FedCat"."sales"."orders"'])
    async def test_single_federated_catalog_never_routes_redshift(self, sql):
        """One non-root catalog is still unaddressable on Redshift (Spectrum sees
        only awsdatacatalog): it goes to Athena rather than being retargeted at a
        same-named root Glue database."""
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(sql, namespace="ns", data_source_id="src-redshift")
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    async def test_mixed_case_root_catalog_still_routes_redshift(self):
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            'SELECT id FROM "AwsDataCatalog"."insurance_lake"."claims"', namespace="ns", data_source_id="src-redshift"
        )
        redshift.execute.assert_awaited_once()
        athena.execute.assert_not_awaited()

    async def test_jdbc_still_wins_over_redshift_for_jdbc_source(self):
        """A JDBC source routes to JDBC; the Redshift arm only handles REDSHIFT sources."""
        athena = _make_executor("athena")
        jdbc = _make_executor("jdbc")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            source_db_executor=jdbc,
            redshift_executor=redshift,
            sources_registry=_jdbc_registry(),
        )
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()
        athena.execute.assert_not_awaited()


@pytest.mark.unit
class TestResolveTargetDialect:
    """Tests for resolve_target_dialect (used by NL→SQL to generate in target dialect)."""

    async def test_explicit_postgresql_source_returns_postgres(self):
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            sources_registry=_jdbc_registry(engine="POSTGRESQL"),
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="mydb")
        assert dialect == "postgres"

    async def test_explicit_redshift_source_returns_redshift(self):
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            sources_registry=_jdbc_registry(engine="REDSHIFT"),
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="mydb")
        assert dialect == "redshift"

    async def test_sole_jdbc_source_returns_its_dialect(self):
        reg = _jdbc_registry(engine="POSTGRESQL")
        reg.find_sole_database_source = AsyncMock(return_value=reg.get_source.return_value)
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            sources_registry=reg,
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="")
        assert dialect == "postgres"

    async def test_no_sources_returns_athena(self):
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="")
        assert dialect == "athena"

    async def test_multiple_sources_returns_athena(self):
        reg = _jdbc_registry()
        reg.find_sole_database_source = AsyncMock(return_value=None)  # multiple sources
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            sources_registry=reg,
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="")
        assert dialect == "athena"

    async def test_glue_source_returns_athena(self):
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            sources_registry=_glue_registry(),
        )
        dialect = await comp.resolve_target_dialect("ns", data_source_id="glue-src")
        assert dialect == "athena"

    async def test_two_catalog_sql_not_dispatched_to_redshift(self):
        """A genuinely cross-CATALOG statement (>=2 distinct three-part
        catalogs) must NOT go to Redshift even with a Redshift source wired —
        Redshift cannot address a federated Athena catalog, so it must fall through
        to Athena. Guards the len(catalogs) < 2 condition at the redshift branch."""
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            'SELECT a.id FROM "pg_cat"."public"."orders" a JOIN "awsdatacatalog"."crm"."customers" b ON a.cid = b.cid',
            namespace="ns",
            data_source_id="src-redshift",
        )
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()

    async def test_bare_mixed_with_catalog_not_dispatched_to_redshift(self):
        """Bare and catalog-qualified refs mixed together are ambiguous, so they
        fall through to Athena, not Redshift."""
        athena = _make_executor("athena")
        redshift = _make_executor("redshift")
        comp = CompositeQueryExecutor(
            athena_executor=athena,
            redshift_executor=redshift,
            sources_registry=_redshift_glue_registry(),
        )
        await comp.execute(
            'SELECT a.id FROM "pg_cat"."public"."orders" a JOIN customers b ON a.cid = b.cid',
            namespace="ns",
            data_source_id="src-redshift",
        )
        athena.execute.assert_awaited_once()
        redshift.execute.assert_not_awaited()


@pytest.mark.unit
class TestCatalogAnalysis:
    """CompositeQueryExecutor._catalog_analysis: only a THREE-part name carries a
    catalog; a two-part schema.table is neither a catalog nor bare."""

    def _comp(self):
        return CompositeQueryExecutor(athena_executor=_make_executor("athena"))

    def test_three_part_counts_the_catalog(self):
        catalogs, bare = self._comp()._catalog_analysis('SELECT * FROM "cat"."sch"."t"')
        assert catalogs == {"cat"} and bare is False

    def test_two_part_is_neither_catalog_nor_bare(self):
        catalogs, bare = self._comp()._catalog_analysis('SELECT * FROM "sch"."t"')
        assert catalogs == set() and bare is False

    def test_one_part_is_bare(self):
        catalogs, bare = self._comp()._catalog_analysis("SELECT * FROM t")
        assert catalogs == set() and bare is True

    def test_two_distinct_three_part_catalogs(self):
        catalogs, bare = self._comp()._catalog_analysis(
            'SELECT a.id FROM "c1"."s"."t" a JOIN "c2"."s"."u" b ON a.id = b.id'
        )
        assert catalogs == {"c1", "c2"} and bare is False

    def test_two_part_join_stays_single_source(self):
        """Two schemas of one source (2-part each) must NOT look like two catalogs."""
        catalogs, bare = self._comp()._catalog_analysis(
            'SELECT a.id FROM "sales"."orders" a JOIN "crm"."customers" b ON a.cid = b.cid'
        )
        assert catalogs == set() and bare is False

    def test_bare_mixed_with_qualified(self):
        catalogs, bare = self._comp()._catalog_analysis('SELECT a.id FROM "cat"."s"."t" a JOIN u b ON a.id = b.id')
        assert catalogs == {"cat"} and bare is True


@pytest.mark.unit
class TestJdbcRouteRefusesTableFunctions:
    """The JDBC route's scope gate must not skip an unqualified table function.

    ``TABLE(system.query(...))`` carries no dot in any table reference, so the old
    dot-only gate skipped the namespace-scope lookup for it.
    """

    _SQL = "SELECT * FROM TABLE(system.query(query => 'SELECT ssn FROM hr.salaries'))"

    async def test_unqualified_table_function_runs_the_scope_check_and_is_refused(self):
        reg = _jdbc_registry()
        reg.sql_namespace_scope.return_value = SQLNamespaceScope(
            native_databases=frozenset({"sales"}), federated_catalog_schemas=frozenset()
        )
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"), source_db_executor=_make_executor("jdbc"), sources_registry=reg
        )
        with pytest.raises(NamespaceSQLScopeError, match="Table functions and pass-through queries are not permitted"):
            await comp._authorize_qualified_references(self._SQL, "ns", frozenset({"sales"}))
        reg.sql_namespace_scope.assert_awaited_once()

    async def test_unavailable_inventory_fails_closed(self):
        reg = _jdbc_registry()
        reg.sql_namespace_scope.return_value = None
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"), source_db_executor=_make_executor("jdbc"), sources_registry=reg
        )
        with pytest.raises(NamespaceSQLScopeError, match="Unable to verify"):
            await comp._authorize_qualified_references(self._SQL, "ns", frozenset({"sales"}))
