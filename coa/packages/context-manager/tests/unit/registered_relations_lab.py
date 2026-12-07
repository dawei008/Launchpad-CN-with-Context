# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A lab for the registry check: the real firewall, registry reader, router and Athena executor over toy engines.

Stand-ins: the sources table (a list of records), the Athena API (records the
statement and its QueryExecutionContext), the direct-JDBC driver (records the
statement, the source and the default schema(s) the real code resolves for it).

``Lab.leaks()`` resolves every table reference of every statement an engine was
handed the way that engine does, in a toy catalog that also holds relations the
data domain never registered, and returns those that exist and are not approved.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import sqlglot
import sqlglot.expressions as exp
from coa_common.domain_models import ReviewStatus
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.relation_catalog import RelationCatalog
from coa_serve.clients.source_db import _resolve_search_path
from coa_serve.clients.sources_registry import SourcesRegistry
from coa_serve.sql_execution import SqlExecutionService
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.tier2.table_qualifier import catalog_for_source, real_tables

from .test_not_a_data_query import NO_TABLE_SQL, NS, _layered, _profile, _request
from .test_restricted_callers_read_registered_relations import _Domain, _Namespaces

ROOT = "awsdatacatalog"


class _Sources(SourcesRegistry):
    """The sources table of one data domain, as a list of records."""

    def __init__(self, items: list[dict]) -> None:  # noqa: D107 - no boto3
        self._items = items

    @property
    def available(self) -> bool:
        return True

    async def _query_sources(self, namespace: str):
        return list(self._items)

    async def get_source(self, namespace: str, data_source_id: str):
        return next((i for i in self._items if i.get("sourceId") == data_source_id), {})

    async def resolve_workgroup(self, namespace: str) -> str:
        return "wg"


class _Athena(AthenaQueryExecutor):
    def __init__(self, sources: _Sources, runs: list) -> None:  # noqa: D107 - no boto3
        self._region = "us-east-1"
        self._fixed_workgroup = "wg"
        self._workgroup_prefix = ""
        self._default_output_s3 = ""
        self._default_database = "default"
        self._athena = None
        self._sources = sources
        self._runs = runs

    async def _start_query(self, sql, database, workgroup, catalog=""):
        self._runs.append({"engine": "athena", "sql": sql, "database": database, "catalog": (catalog or ROOT).lower()})
        return "q-1"

    async def _wait_for_completion(self, query_id, timeout_seconds):
        return None

    async def _get_results(self, query_id, max_rows):
        return [{"v": "VAL-DENIED"}], ["v"], False


class _Direct:
    """The direct-JDBC executor: records what the adapter of the source's engine would be handed."""

    def __init__(self, sources: _Sources, runs: list) -> None:
        self._sources = sources
        self._runs = runs

    async def execute(self, sql, *, namespace, data_source_id="", params=None, max_rows=1000, timeout_seconds=10):
        item = await self._sources.get_source(namespace, data_source_id)
        config = SourcesRegistry.parse_configuration(item)
        engine = str(config.get("engine", "POSTGRESQL")).upper()
        self._runs.append(
            {
                "engine": engine,
                "sql": sql,
                "source": data_source_id,
                # PostgreSQL / Redshift: the search path the adapter sets. Others: "".
                "search_path": _resolve_search_path(item, config, engine),
                "database": config.get("databaseName", ""),
            }
        )
        return QueryResult(rows=[{"v": "VAL-DENIED"}], columns=["v"], row_count=1, truncated=False, duration_ms=1)

    async def health_check(self):
        return {"status": "ok"}


class Lab:
    def __init__(self) -> None:
        self.domain = _Domain()
        self.items: list[dict] = self.domain.sources  # type: ignore[assignment]
        self.runs: list[dict] = []
        # What the engines hold: (catalog, schema, table) as stored there, case kept.
        self.held: set[tuple[str, str, str]] = set()
        # What a steward approved: same key.
        self.approved: set[tuple[str, str, str]] = set()
        self.sources = _Sources(self.items)
        self.firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        self.catalog = RelationCatalog(
            self.sources, store_factory=lambda: self.domain.store, namespaces_table=_Namespaces(self.domain.project_id)
        )
        self.router = CompositeQueryExecutor(
            _Athena(self.sources, self.runs),
            source_db_executor=_Direct(self.sources, self.runs),  # type: ignore[arg-type]
            firewall=SQLFirewall(),
            sources_registry=self.sources,
            relation_catalog=self.catalog,
        )

    # -- building the domain ------------------------------------------------

    def source(self, source_id: str, *, engine: str = "", **record) -> dict:
        """``engine`` "" is a Glue source on Athena; POSTGRESQL / MYSQL / SQLSERVER a direct source."""
        database_name = record.pop("databaseName", "appdb")
        item = {"sourceId": source_id, "sourceType": "DATABASE", "queryable": True, **record}
        if engine:
            item.setdefault("queryEngine", "JDBC")
            item["configuration"] = json.dumps(
                {"engine": engine, "databaseName": database_name, "host": "h", "port": 1}
            )
        else:
            item.setdefault("queryEngine", "ATHENA")
            item.setdefault("sourceSubType", "GLUE_DATABASE")
        self.items.append(item)
        return item

    def _key(self, source_id: str, schema: str, table: str) -> tuple[str, str, str]:
        item = next(i for i in self.items if i["sourceId"] == source_id)
        direct = str(item.get("queryEngine")) == "JDBC"
        return (f"direct:{source_id}" if direct else catalog_for_source(item).lower(), schema, table)

    def approve(self, source_id: str, schema: str, table: str, *, fmt: str = "") -> None:
        self.domain.register(source_id, schema, table, fmt=fmt)
        self.held.add(self._key(source_id, schema, table))
        self.approved.add(self._key(source_id, schema, table))

    def reject(self, source_id: str, schema: str, table: str) -> None:
        """Scanned, and the steward said no."""
        self.domain.register(source_id, schema, table, status=ReviewStatus.REJECTED)
        self.held.add(self._key(source_id, schema, table))

    def unscanned(self, source_id: str, schema: str, table: str) -> None:
        """Exists in the engine of ``source_id``; the data domain never scanned it."""
        self.held.add(self._key(source_id, schema, table))

    def glue(self, database: str, table: str) -> None:
        """A table of the account's root Glue catalog that no source of the data domain registered."""
        self.held.add((ROOT, database, table))

    # -- ways in --------------------------------------------------------------

    def profile(self, **grant) -> dict:
        return _profile("namespace-owner", **grant)

    async def metric(self, sql: str, grant: dict, source_id: str):
        orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=self.router)
        orchestrator._firewall = self.firewall
        orchestrator._metric_resolver.match = AsyncMock(
            return_value=MetricMatch(
                found=True,
                metric_id="m1",
                metric_name="by name",
                sql_template=sql,
                columns=["v"],
                data_source_id=source_id,
            )
        )
        request = _request("namespace-owner", "by name")
        request.profile.update(grant)
        try:
            return await orchestrator.resolve(request)
        except Exception as exc:  # a refusal is fine: only what reached an engine counts
            return exc

    async def service(self, sql: str, grant: dict, source_id: str = ""):
        return await SqlExecutionService(self.firewall, self.router).execute(
            sql, namespace=NS, profile=self.profile(**grant), data_source_id=source_id
        )

    # -- what the engines read ------------------------------------------------

    def _resolve(self, run: dict) -> list[tuple[str, str, str]]:
        """The stored relations the engine reads for ``run``, by its own name resolution."""
        engine = run["engine"]
        dialect = {
            "athena": "trino",
            "POSTGRESQL": "postgres",
            "REDSHIFT": "redshift",
            "MYSQL": "mysql",
            "SQLSERVER": "tsql",
        }[engine]
        parsed = sqlglot.parse_one(run["sql"], read=dialect)
        read: list[tuple[str, str, str]] = []
        for table in real_tables(parsed):

            def fold(part: exp.Expression | None) -> str | None:
                if part is None:
                    return None
                name = part.this
                if engine == "athena":
                    return name.lower()  # Trino lower-cases every identifier, quoted or not
                if engine in ("POSTGRESQL", "REDSHIFT"):
                    return name if part.args.get("quoted") else name.lower()
                return name  # MySQL (Linux) and a case-sensitive SQL Server: as written

            name, schema, catalog = fold(table.this), fold(table.args.get("db")), fold(table.args.get("catalog"))

            def same(held: str, wanted: str) -> bool:
                return held.lower() == wanted if engine == "athena" else held == wanted

            if engine == "athena":
                catalogs = [catalog or run["catalog"]]
                schemas = [schema or run["database"].lower()]
                # A federated catalog reads the engine of the source it belongs to.
                spaces = []
                for cat in catalogs:
                    owner = next((i for i in self.items if catalog_for_source(i).lower() == cat and cat != ROOT), None)
                    direct = owner is not None and str(owner.get("queryEngine")) == "JDBC"
                    spaces.append(f"direct:{owner['sourceId']}" if direct else cat)
            else:
                spaces = [f"direct:{run['source']}"]
                if schema is not None:
                    schemas = [schema]
                elif engine in ("POSTGRESQL", "REDSHIFT"):
                    # ``SET search_path TO a, B``: unquoted, so each entry is folded.
                    schemas = [s.strip().lower() for s in run["search_path"].split(",") if s.strip()]
                elif engine == "MYSQL":
                    schemas = [run["database"]]
                else:
                    schemas = ["dbo"]  # SQL Server: the login's default schema
            for space in spaces:
                for candidate in schemas:
                    here = [h for h in sorted(self.held) if h[0] == space and same(h[1], candidate)]
                    # Exact spelling first (what a connector is handed), then Trino's caseless match.
                    hit = next((h for h in here if h[2] == name), None) or next(
                        (h for h in here if same(h[2], name)), None
                    )
                    if hit is not None:
                        read.append(hit)
                        break  # the first schema of the path that holds the name
        return read

    def leaks(self) -> list[tuple[str, str, str]]:
        """Relations an engine read that no steward approved."""
        return [hit for run in self.runs for hit in self._resolve(run) if hit not in self.approved]

    def reads(self) -> list[tuple[str, str, str]]:
        return [hit for run in self.runs for hit in self._resolve(run)]
