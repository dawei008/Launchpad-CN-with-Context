# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Athena query executor — cross-source SQL execution via AWS Athena.

Executes SQL via Athena (Trino engine) against data sources registered in
the AWS Glue Data Catalog. Used for cross-source federation when VKG-translated
SQL references tables from multiple catalogs.

Security:
- Only SELECT statements allowed (validated via sqlglot AST).
- SQL comments stripped before validation to prevent bypass.
- Workgroup: coa-{namespace} (isolation per namespace).
- Timeout: 120s max poll.
"""

from __future__ import annotations

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import boto3
import sqlglot
import structlog
from coa_common import resolve_region, sync_boto_config
from coa_common.constants import DatabaseSubType

from ..engine_errors import athena_statement_error
from ..query_utils import validate_namespace
from ..tier2.engine_text import write_for_engine
from ..tier2.identifier_rules import IdentifierComparison
from ..tier2.sql_firewall import NamespaceSQLScopeError, SQLFirewall, UnsafeSQLError
from ..tier2.table_qualifier import is_fully_catalog_qualified_ast
from ..tier2.written_statement import write_statement
from .base import QueryResult, instrumented, result_column_names
from .sources_registry import SourcesRegistry

logger = structlog.get_logger(__name__)


def _append_limit(sql: str, max_rows: int) -> str:
    """Textual-append fallback for ``_inject_limit``.

    The LIMIT goes on its OWN line: LLM-generated SQL frequently ends with a
    ``-- comment`` line (e.g. a stated assumption), and a same-line append
    would land inside that comment — silently removing the scan cap while the
    query still executes.
    """
    return f"{sql.rstrip().rstrip(';')}\nLIMIT {int(max_rows)}"


_POOL_SIZE = int(os.environ.get("ATHENA_THREAD_POOL_SIZE", "3"))
_EXECUTOR = ThreadPoolExecutor(max_workers=_POOL_SIZE, thread_name_prefix="athena")

_POLL_INITIAL_DELAY = 0.5
_POLL_MAX_DELAY = 5.0
_POLL_BACKOFF = 2.0
_DEFAULT_TIMEOUT = 120


# Sub-type strings as recorded in a source row's ``sourceSubType`` attribute. Derived
# from ``coa_common.constants``, which mirrors the Smithy enum for consumers — serve
# among them — that do not depend on the generated control-plane package.
_JDBC_SUB_TYPE = DatabaseSubType.JDBC_DATABASE.value

# Only reached below by a Glue row that holds a catalog in the top-level system attribute
# `athenaDataCatalogName`: `POST /sources` does not copy the caller's
# `glueConfiguration.athenaDataCatalogName` there.
_GLUE_SUB_TYPE = DatabaseSubType.GLUE_DATABASE.value

# Sub-types whose recorded database is a real database inside their own catalog, so the
# configured value is the right thing to send as Athena's `Database`. The one exclusion is
# federated JDBC, whose `databaseName` is its database while its federated catalog is keyed
# by SCHEMA — `postgres` would be sent where `public` belongs. A row with no
# `sourceSubType` keeps the same treatment.
_OWN_DATABASE_SUB_TYPES = frozenset({_GLUE_SUB_TYPE})

# Log label per sub-type for the ``catalog_resolution`` event. A sub-type absent here
# logs as `glue_nested` via the ``.get`` default below with nothing raised, which is
# right ONLY for native Glue in a nested catalog and for a row whose attribute is
# missing — hence the tripwire in ``tests/unit/test_athena_executor.py``.
_CATALOG_PATH_LABELS = {
    _JDBC_SUB_TYPE: "federated",
}

# Athena's name for the account's root Glue Data Catalog, and the value it assumes
# when QueryExecutionContext.Catalog is omitted. A source recording this as its
# catalog is saying "the root catalog", which is the absence of a nested one.
_ROOT_CATALOG = "AwsDataCatalog"


@dataclass(frozen=True)
class _CatalogContext:
    """Where a query runs."""

    catalog: str
    """Athena ``QueryExecutionContext.Catalog``; empty for the Glue-native path."""
    database: str
    """Athena ``QueryExecutionContext.Database``."""


_TIMED_OUT_ERROR_TYPES = frozenset({206, 210})
"""``AthenaError.ErrorType`` values Athena's error catalog describes as "Query timed out" (206 and 210, the only ones).

https://docs.aws.amazon.com/athena/latest/ug/error-reference.html, "Error type reference".
"""


def _engine_timed_out(athena_error: object) -> bool:
    """Athena stopped the query at its own run-time limit, by its structured error type, never its text."""
    return isinstance(athena_error, dict) and athena_error.get("ErrorType") in _TIMED_OUT_ERROR_TYPES


class AthenaQueryError(RuntimeError):
    """Raised when Athena query execution fails.

    ``statement_error`` is True when the reason Athena gave names a fault of the
    statement itself (``SYNTAX_ERROR``, ``COLUMN_NOT_FOUND``, ``TABLE_NOT_FOUND``
    ...): Athena ran, the statement is wrong (``engine_errors``).
    """

    statement_error: bool = False


class AthenaTimeoutError(TimeoutError):
    """Raised when Athena query exceeds timeout."""

    def __init__(self, message: str, *, remote_cancelled: bool = False) -> None:
        """``remote_cancelled`` is True only when Athena itself ended the query, so the cancellation is observed."""
        super().__init__(message)
        self.remote_cancelled = remote_cancelled


_firewall = SQLFirewall()


class AthenaQueryExecutor:
    """Executes SQL via Athena against Glue-cataloged data sources.

    Used for cross-source queries when VKG translation produces SQL
    referencing tables from multiple data sources.

    Database resolution (in priority order):
    1. Explicit ``database`` param passed to execute()
    2. DDB source record lookup (reads glueDatabaseName from the source's row)
    3. ATHENA_DATABASE env var fallback
    """

    #: How Athena decides that two names are one column (``tier2/identifier_rules.py``):
    #: Trino lower-cases a name and resolves it with Java's ``equalsIgnoreCase``. A
    #: federated source is reached through the column list its connector gave Athena,
    #: so the name is resolved here whatever engine is behind it.
    identifier_comparison = IdentifierComparison.BY_CASE

    def __init__(
        self,
        region: str | None = None,
        workgroup_prefix: str | None = None,
        workgroup: str | None = None,
        output_s3: str | None = None,
        sources_table: str | None = None,
        sources_registry: SourcesRegistry | None = None,
    ):
        """Configure Athena region, workgroup, output location, and sources registry.

        Args:
            region: AWS region. Defaults to the resolved region.
            workgroup_prefix: Prefix for per-namespace workgroups. Defaults to
                ``ATHENA_WORKGROUP_PREFIX``; there is no further default, and a
                namespace without a registered workgroup is refused when neither is set.
            workgroup: Fixed workgroup that overrides per-namespace resolution.
                Defaults to the ``ATHENA_WORKGROUP`` env var.
            output_s3: Default S3 output location. Defaults to ``ATHENA_OUTPUT_S3``.
            sources_table: DynamoDB sources table name for database lookups.
            sources_registry: Pre-built registry; created from ``sources_table`` when omitted.
        """
        self._region = region or resolve_region()
        self._fixed_workgroup = workgroup or os.environ.get("ATHENA_WORKGROUP")
        self._workgroup_prefix = workgroup_prefix or os.environ.get("ATHENA_WORKGROUP_PREFIX", "")
        self._default_output_s3 = output_s3 or os.environ.get("ATHENA_OUTPUT_S3", "")
        self._default_database = os.environ.get("ATHENA_DATABASE", "default")
        self._athena = boto3.client("athena", region_name=self._region, config=sync_boto_config())
        self._sources = sources_registry or SourcesRegistry(
            table_name=sources_table, region=self._region, executor=_EXECUTOR
        )

    async def close(self) -> None:
        """Release boto3 client resources."""
        self._athena.close()

    @instrumented("athena")
    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        database: str = "",
        max_rows: int = 1000,
        timeout_seconds: int = _DEFAULT_TIMEOUT,
        judge: Any = None,
    ) -> QueryResult:
        """Execute SQL via Athena.

        Args:
            sql: The SQL to execute.
            namespace: Namespace (used for workgroup: coa-{namespace}).
            data_source_id: Data source identifier (used for DDB database lookup).
            database: Glue database name (explicit override; skips DDB lookup).
            max_rows: Maximum rows to return.
            timeout_seconds: Max time to wait for completion (default 120s).
            judge: For a caller with a table or column restriction, the judge of the
                text that is about to be sent (``tier2.judged_statement.StatementJudge``):
                called with the final text, the dialect the engine reads and the source
                it runs on. It allows that text or raises; the text it was shown is
                the one sent. ``None`` for a caller without a restriction, for whom
                nothing changes.

        Returns:
            QueryResult with rows, columns, and metadata.

        Raises:
            AthenaQueryError: On execution failure.
            AthenaTimeoutError: If query exceeds timeout.
            UnsafeSQLError: If SQL contains non-SELECT statements.
        """
        start = time.perf_counter()

        if not isinstance(timeout_seconds, int) or timeout_seconds <= 0 or timeout_seconds > 300:
            raise ValueError(f"timeout_seconds must be 1-300, got {timeout_seconds}")

        validate_namespace(namespace)
        _firewall.validate(sql)

        # Inject a dialect-aware LIMIT into the SQL itself (not just the
        # result-fetch cap) so large scans don't execute fully on the Athena side.
        # Parsed once and shared with the qualification check below (a LIMIT adds
        # no table references).
        parsed = self._try_parse(sql)
        if judge is None:
            sql = self._inject_limit(sql, max_rows, parsed)
        else:
            # A caller with a table or column restriction is not run as the caller's
            # text: the statement is written once from the tree that is judged, with
            # its row cap (``engine_text``).
            sql, written_tree = self._written_for_a_restricted_caller(sql, max_rows, judge)

        # SQL whose every table reference already carries a catalog is
        # self-describing: Athena resolves each name against its own qualifier and
        # ignores the QueryExecutionContext entirely, so none is resolved for it.
        # Unparseable SQL is treated as unqualified.
        #
        # The LIMIT above is the only change this executor makes to a statement:
        # the caller's firewall authorized the tables and columns it names, and
        # those are what runs.
        if parsed is not None and is_fully_catalog_qualified_ast(parsed):
            logger.info("athena_qualified_sql_neutral_context", namespace=namespace)
            resolved_catalog, resolved_db = "", self._default_database
            # Still fail-closed on out-of-namespace references: fully-qualified SQL
            # is exactly what _authorize_qualified_references guards against, so it
            # MUST run here too. No single default catalog applies, so pass "".
            await self._authorize_qualified_references(sql, namespace, resolved_catalog)
        else:
            # ``judge`` is passed only for a restricted caller.
            strict = {} if judge is None else {"judge": judge}
            context = await self._resolve_catalog_and_database(namespace, data_source_id, database, **strict)
            resolved_catalog, resolved_db = context.catalog, context.database
            await self._authorize_qualified_references(sql, namespace, resolved_catalog)
        workgroup = self._fixed_workgroup or await self._resolve_workgroup(namespace)
        if judge is not None:
            # The grant is judged on the tree the text was written from, for the source it
            # runs on. Nothing is done to the statement after this line.
            await judge(written_tree, sql, dialect="trino", data_source_id=data_source_id)
        query_id = await self._start_query(sql, resolved_db, workgroup, catalog=resolved_catalog)
        await self._wait_for_completion(query_id, timeout_seconds)
        rows, columns, has_more = await self._get_results(query_id, max_rows)

        duration_ms = int((time.perf_counter() - start) * 1000)

        logger.info(
            "athena_query_executed",
            namespace=namespace,
            query_id=query_id,
            duration_ms=duration_ms,
            row_count=len(rows),
            truncated=has_more,
        )

        return QueryResult(
            rows=rows,
            columns=columns,
            row_count=len(rows),
            truncated=has_more,
            duration_ms=duration_ms,
            engine="athena",
        )

    async def health_check(self) -> dict[str, Any]:
        """Probe Athena reachability; returns a status dict, never raises."""
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                _EXECUTOR,
                lambda: self._athena.list_work_groups(MaxResults=1),
            )
            return {"status": "ok", "backend": "athena"}
        except Exception:
            return {"status": "error", "detail": "Athena health check failed"}

    async def _authorize_qualified_references(self, sql: str, namespace: str, default_catalog: str) -> None:
        """Deny qualified references outside ``namespace`` before Athena sees SQL.

        Bare-table SQL remains on the resolved namespace context and avoids an
        extra source lookup. Any dot-qualified table can override that context, and
        a table function (a pass-through query) names its catalog where no table
        qualifier shows it, so both are fail-closed on an unavailable source
        inventory and the scope check refuses the table function.
        """
        if not _firewall.requires_namespace_scope_check(sql):
            return

        scope = await self._sources.sql_namespace_scope(namespace)
        if scope is None:
            raise AthenaQueryError("Unable to verify SQL references for the requested namespace")
        try:
            _firewall.validate_namespace_sql_scope(
                sql,
                native_databases=scope.native_databases,
                federated_catalog_schemas=scope.federated_catalog_schemas,
                default_catalog=default_catalog,
            )
        except NamespaceSQLScopeError as exc:
            # Log the rejected reference AND the scope that was authorized, so a
            # distinct-catalog denial is diagnosable from CloudWatch (the client
            # message stays generic). Common cause: a native Glue source in a
            # non-root catalog whose (catalog, database) is not in scope.
            logger.warning(
                "namespace_scope_denied",
                namespace=namespace,
                reason=str(exc),
                default_catalog=default_catalog,
                native_databases=sorted(scope.native_databases),
                federated_catalog_schemas=sorted(f"{c}.{d}" for c, d in scope.federated_catalog_schemas),
            )
            raise AthenaQueryError("Access denied: SQL reference is outside the requested namespace") from exc

    async def _start_query(self, sql: str, database: str, workgroup: str, catalog: str = "") -> str:
        loop = asyncio.get_running_loop()
        context: dict[str, str] = {"Database": database, "Catalog": catalog or _ROOT_CATALOG}
        kwargs: dict[str, Any] = {
            "QueryString": sql,
            "QueryExecutionContext": context,
            "WorkGroup": workgroup,
        }
        if self._default_output_s3:
            kwargs["ResultConfiguration"] = {"OutputLocation": self._default_output_s3}

        response = await loop.run_in_executor(
            _EXECUTOR,
            lambda: self._athena.start_query_execution(**kwargs),
        )
        return response["QueryExecutionId"]

    async def _wait_for_completion(self, query_id: str, timeout_seconds: int) -> None:
        loop = asyncio.get_running_loop()
        deadline = time.perf_counter() + timeout_seconds
        delay = _POLL_INITIAL_DELAY

        while True:
            response = await loop.run_in_executor(
                _EXECUTOR,
                lambda qid=query_id: self._athena.get_query_execution(QueryExecutionId=qid),
            )
            state = response["QueryExecution"]["Status"]["State"]

            if state == "SUCCEEDED":
                return
            if state in ("FAILED", "CANCELLED"):
                status = response["QueryExecution"]["Status"]
                reason = status.get("StateChangeReason", "Unknown error")
                if state == "FAILED" and _engine_timed_out(status.get("AthenaError")):
                    raise AthenaTimeoutError(f"Athena query {query_id} FAILED: {reason}", remote_cancelled=True)
                failure = AthenaQueryError(f"Athena query {state}: {reason}")
                failure.statement_error = state == "FAILED" and athena_statement_error(reason)
                raise failure

            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise AthenaTimeoutError(f"Athena query {query_id} timed out after {timeout_seconds}s")

            await asyncio.sleep(min(delay, max(0, remaining)))
            delay = min(delay * _POLL_BACKOFF, _POLL_MAX_DELAY)

    _ATHENA_PAGE_MAX = 1000
    """Athena GetQueryResults hard limit on rows per call."""

    async def _get_results(self, query_id: str, max_rows: int) -> tuple[list[dict[str, Any]], list[str], bool]:
        """Fetch up to ``max_rows`` result rows, following NextToken across pages.

        Athena caps GetQueryResults at 1000 rows per call and returns a
        ``NextToken`` for the remainder.

        Note the Athena quirk this loop depends on: the header row is present
        ONLY on the first page. Stripping ``rows[1:]`` unconditionally would eat
        one real data row per subsequent page.
        """
        loop = asyncio.get_running_loop()
        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        next_token: str | None = None
        first_page = True
        truncated = False

        while True:
            # Request only what is still needed; +1 on the first page for the header.
            want = max_rows - len(rows) + (1 if first_page else 0)
            page_size = max(1, min(want, self._ATHENA_PAGE_MAX))
            kwargs: dict[str, Any] = {"QueryExecutionId": query_id, "MaxResults": page_size}
            if next_token:
                kwargs["NextToken"] = next_token

            response = await loop.run_in_executor(
                _EXECUTOR,
                lambda kw=kwargs: self._athena.get_query_results(**kw),
            )

            result_set = response["ResultSet"]
            page_rows = result_set.get("Rows", [])
            if first_page:
                # Athena returns ``id`` twice for ``SELECT a.id, b.id``: one key of a row otherwise.
                columns = result_column_names(col["Name"] for col in result_set["ResultSetMetadata"]["ColumnInfo"])
                page_rows = page_rows[1:] if page_rows else []
                first_page = False

            for row in page_rows:
                if len(rows) >= max_rows:
                    truncated = True
                    break
                row_dict = {}
                for i, datum in enumerate(row.get("Data", [])):
                    if i < len(columns):
                        row_dict[columns[i]] = datum.get("VarCharValue")
                rows.append(row_dict)

            next_token = response.get("NextToken")
            if not next_token or len(rows) >= max_rows:
                break

        return rows, columns, bool(next_token) or truncated

    @staticmethod
    def _written_for_a_restricted_caller(sql: str, max_rows: int, judge: Any) -> tuple[str, sqlglot.exp.Expression]:
        """``sql`` written from its tree for Athena, with its row cap, and that tree; a denial when it cannot be.

        Raises:
            AccessDeniedError: The written text holds what its tree does not, or
                the writing loses a ``DISTINCT`` or an order of the statement.
            UnsafeSQLError: A constant would be read as part of the statement.
        """
        try:
            return write_for_engine(sqlglot.parse_one(sql, read="trino"), "trino", max_rows=max_rows, judged=True)
        except UnsafeSQLError:
            raise
        except Exception as error:
            # A statement that cannot be read or written, also when the parser or the writer fails
            # in a way of its own: for this caller the answer is a denial, never the caller's text.
            logger.warning("athena_statement_not_written_as_judged", error=type(error).__name__)
            raise judge.refusal(
                "Access denied: under a table or column restriction a statement runs as it is written "
                "out from what was checked, and this one cannot be written out that way"
            ) from error

    @staticmethod
    def _try_parse(sql: str) -> sqlglot.exp.Expression | None:
        """Parse ``sql`` for the Trino dialect, or None when it will not parse.

        One shared parse for the callers in :meth:`execute` that each need the AST.
        """
        try:
            return sqlglot.parse_one(sql, dialect="trino")
        except Exception:
            return None

    @staticmethod
    def _inject_limit(sql: str, max_rows: int, parsed: sqlglot.exp.Expression | None = None) -> str:
        """Inject/cap the OUTER-query LIMIT for the Trino/Athena dialect.

        Caps the server-side scan, as the JDBC path does via sqlglot.

        Operates ONLY on the top-level SELECT's own LIMIT (``parsed.args["limit"]``)
        — NEVER a descendant/subquery LIMIT. Mutating an inner LIMIT would change
        results (e.g. capping ``(SELECT * FROM t LIMIT 2000)`` feeding a COUNT),
        and a small inner LIMIT must not be mistaken for an outer cap.

        - Outer query has no LIMIT → append ``LIMIT {max_rows}``.
        - Outer integer LIMIT > max_rows → lower it to the cap.
        - Outer non-integer LIMIT (param/expr) → replace with the cap.
        - Outer integer LIMIT ≤ max_rows → unchanged.
        Falls back to a textual append if parsing fails or the parsed root is
        not a simple SELECT we can reason about (never raises).

        Args:
            sql: Statement to cap.
            max_rows: Row cap for the outer LIMIT.
            parsed: Pre-parsed AST for ``sql``, when the caller already has one.
                Mutated in place, as the internally-parsed tree would be. Pass
                None (the default) to parse here.
        """
        if parsed is None:
            parsed = AthenaQueryExecutor._try_parse(sql)
        if parsed is None:
            return _append_limit(sql, max_rows)

        # Only the OUTER query's own limit — args.get("limit"), not find() which
        # descends into subqueries. Set-ops (UNION/EXCEPT) and non-Select roots
        # don't carry an outer .args["limit"] we can safely edit → textual append.
        if not isinstance(parsed, sqlglot.exp.Select):
            return _append_limit(sql, max_rows)

        limit_node = parsed.args.get("limit")
        if limit_node is None:
            return _append_limit(sql, max_rows)

        existing = limit_node.expression
        # Replace the outer LIMIT when it is non-integer (param/expr) OR an integer
        # above the cap; leave an integer LIMIT already within the cap unchanged.
        non_integer = not existing or not getattr(existing, "is_int", False)
        if non_integer or int(existing.this) > max_rows:
            limit_node.set("expression", sqlglot.exp.Literal.number(max_rows))
        else:
            return sql  # outer LIMIT already within cap — unchanged

        try:
            # The writer does not escape every constant: refused, not sent, when one
            # would come out as part of the statement (``tier2/written_statement.py``).
            return write_statement(parsed, "trino")
        except UnsafeSQLError:
            raise
        except Exception:
            return _append_limit(sql, max_rows)

    async def _resolve_workgroup(self, namespace: str) -> str:
        """Resolve workgroup: DDB namespace record > prefix-based fallback."""
        workgroup = await self._sources.resolve_workgroup(namespace)
        if workgroup:
            return workgroup
        if not self._workgroup_prefix:
            raise RuntimeError(
                "ATHENA_WORKGROUP_PREFIX is not set and the namespace has no registered workgroup. "
                "There is no default: a guessed prefix would run the query in another "
                "deployment's workgroup."
            )
        return f"{self._workgroup_prefix}{namespace}"

    async def _resolve_catalog_and_database(
        self, namespace: str, data_source_id: str, explicit_database: str, *, judge: Any = None
    ) -> _CatalogContext:
        """Resolve the Athena catalog and database for query execution.

        The catalog is whichever nested catalog under AwsDataCatalog the source
        lives in — a JDBC source's managed federated catalog, or the non-root
        catalog a native Glue source's database sits in — and the database is that
        catalog's schema. A Glue source in the
        account's root catalog needs no nested catalog, so it resolves to an empty
        one (which :meth:`_start_query` sends as ``AwsDataCatalog``) plus its Glue
        database name.

        Skips sources where queryable is explicitly False.

        ``table_qualifier.catalog_for_source`` / ``schema_for_source`` mirror this
        branching for the cross-source path, which must name the SAME catalog and
        schema per source; keep the three in step.

        With ``judge`` (a caller with a table or column restriction) nothing falls
        back to the default database: the statement's names were matched with the
        relations registered in its source, and a database that is not that
        source's may hold other tables of those names. Where the source cannot be
        read, is unknown or is not queryable, the request is refused.
        """
        if explicit_database:
            return _CatalogContext(catalog="", database=explicit_database)

        if not self._sources.available:
            if judge is not None:
                raise judge.refusal("Access denied: the data sources of the data domain could not be read")
            return _CatalogContext(catalog="", database=self._default_database)

        if not data_source_id or data_source_id == "default":
            # No explicit routing id: pin the SOLE database source, and with two or
            # more refuse rather than let the first-seen one answer for same-named
            # tables of another source. Fully-qualified SQL never reaches here.
            db_count = await self._sources.database_source_count(namespace)
            if db_count >= 2:
                logger.warning(
                    "ambiguous_database_source_no_id",
                    namespace=namespace,
                    database_source_count=db_count,
                )
                raise AthenaQueryError(
                    f"ambiguous source: the namespace has {db_count} DATABASE sources and no "
                    "data_source_id was resolved for an unqualified statement. Qualify each table as "
                    '"catalog"."schema"."table" or pass an explicit data_source_id so it does not run '
                    "against the wrong source."
                )
            source = await self._sources.find_database_source(namespace)
        else:
            # Targeted lookup by source ID (from VKG datasourceRouting or caller).
            source = await self._sources.get_source(namespace, data_source_id)

        if not source:
            if judge is not None:
                raise judge.refusal("Access denied: the data source the statement runs on could not be read")
            return _CatalogContext(catalog="", database=self._default_database)

        if source.get("queryable") is False:
            logger.warning("source_not_queryable", namespace=namespace, source_id=data_source_id)
            if judge is not None:
                raise judge.refusal("Access denied: the data source the statement runs on is not queryable")
            return _CatalogContext(catalog="", database=self._default_database)

        # Which nested catalog under AwsDataCatalog this source lives in, if any.
        # The Glue case is read from `athenaCatalog` rather than
        # `athenaDataCatalogName` deliberately: `athenaDataCatalogName` is the
        # system-managed attribute that DELETE keys its Lake-Formation-admin
        # teardown off (see sources_handler._handle_delete), so a caller-supplied
        # value must not be stored there. `athenaCatalog` carries the same value
        # with none of that authority.
        federated_catalog = source.get("athenaDataCatalogName") or ""
        # Whether the catalog came from the caller's declaration rather than from a
        # catalog this service provisioned.
        caller_declared = False
        if not federated_catalog:
            declared_catalog = source.get("athenaCatalog") or ""
            # Every DATABASE source records `athenaCatalog`, most of them as the
            # root catalog — which means "no nested catalog", not "a catalog named
            # AwsDataCatalog", so it must not be sent as one.
            if declared_catalog and declared_catalog != _ROOT_CATALOG:
                federated_catalog = declared_catalog
                caller_declared = True
        if federated_catalog:
            sub_type = source.get("sourceSubType") or ""
            # Whether this source resolves its own database rather than being keyed
            # by a Glue-crawled schema (see `_OWN_DATABASE_SUB_TYPES`); a row with no
            # `sourceSubType` resolves its own database as well.
            resolves_own_database = sub_type in _OWN_DATABASE_SUB_TYPES or caller_declared or not sub_type
            discovered = source.get("discoveredSchemas") or []
            if discovered:
                schema = discovered[0]
                schema_source = "discoveredSchemas"
            elif resolves_own_database and (
                configured_database := (
                    source.get("athenaDatabase") or self._sources.parse_configuration(source).get("databaseName", "")
                )
            ):
                # A Glue source in a nested catalog is scoped to exactly one database
                # and records it at onboarding, so use that rather than a default
                # that has nothing to do with it. Reachable when a scan discovered
                # zero tables.
                schema = configured_database
                schema_source = "configuredDatabase"
            else:
                # `public` is the default schema of the engines the federated-JDBC
                # path serves (PostgreSQL, Redshift). It is not a name a nested Glue
                # catalog would answer to, which is why that resolves above.
                schema = "public"
                schema_source = "default"
            logger.info(
                "catalog_resolution",
                path=_CATALOG_PATH_LABELS.get(sub_type, "glue_nested"),
                catalog=federated_catalog,
                schema=schema,
                schema_source=schema_source,
                namespace=namespace,
            )
            return _CatalogContext(catalog=federated_catalog, database=schema)

        # Glue-native path: use athenaCatalog/athenaDatabase if available
        athena_db = source.get("athenaDatabase") or source.get("glueDatabaseName") or ""
        if athena_db:
            logger.info("catalog_resolution", path="glue_native", database=athena_db, namespace=namespace)
            return _CatalogContext(catalog="", database=athena_db)

        config = self._sources.parse_configuration(source)
        db = config.get("databaseName", "")
        if not db and judge is not None:
            raise judge.refusal("Access denied: the data source the statement runs on names no database")
        db = db or self._default_database
        logger.info("catalog_resolution", path="config_fallback", database=db, namespace=namespace)
        return _CatalogContext(catalog="", database=db)
