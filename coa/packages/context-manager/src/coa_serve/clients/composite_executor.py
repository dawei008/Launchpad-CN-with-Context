# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Composite Query Executor — single-vs-cross-source dispatch.

Implements the ``QueryExecutor`` protocol by routing each query to the
cheapest correct engine:

- **single-source, JDBC-backed** → ``SourceDBQueryExecutor`` (direct asyncpg,
  ~20-50ms p50)
- **cross-source / Glue-only / ambiguous** → ``AthenaQueryExecutor`` (federation,
  ~500-800ms p50)

The routing decision reuses the SQL Firewall's AST table extraction
(``SQLFirewall.extract_tables``) rather than re-parsing.

The direct-JDBC executor is optional: when it is not configured (no
``DATA_SOURCES_TABLE``, or it failed to build), the composite delegates every
query to Athena. Both underlying executors run the SQL Firewall ``validate()``
themselves, and data-level ``evaluate()`` already ran in the caller (Tier-1
orchestrator / Tier-2 VKGTranslator) before dispatch.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import sqlglot
import sqlglot.errors
import sqlglot.expressions as exp
import structlog

from ..exceptions import AmbiguousReferenceError
from ..tier2.engine_text import write_for_engine
from ..tier2.identifier_rules import IdentifierComparison, strictest
from ..tier2.registered_relations import RegisteredRelations
from ..tier2.sql_firewall import AWS_DATA_CATALOG, NamespaceSQLScopeError, SQLFirewall, UnsafeSQLError
from ..tier2.table_qualifier import catalog_for_source, may_read_a_cte, read_two_ways, real_tables
from ..tier2.unicode_strings import as_the_string_it_stands_for
from ..tier2.written_statement import write_statement
from .athena import AthenaQueryExecutor
from .base import QueryExecutor, QueryResult
from .db_adapters import EngineAdapter, get_adapter, is_direct_query_engine
from .redshift_data import RedshiftDataAPIExecutor
from .relation_catalog import RelationCatalog
from .source_db import SourceDBQueryExecutor, _resolve_search_path

logger = structlog.get_logger(__name__)


def _write_for_engine(
    sql: str, adapter: EngineAdapter, *, max_rows: int | None = None, judged: bool = False
) -> tuple[str, exp.Expression]:
    """The authorized statement ``sql`` (Trino dialect) as the text ``adapter``'s engine is handed, and its tree.

    Written once (``tier2/engine_text.py``): the statement's tree is given what
    the engine needs and the writer of its dialect does not do by itself
    (``EngineAdapter.prepare_tree``: SQL Server reads a constant with a non-ASCII
    character right only as ``N'…'``), the rows of the outermost query are capped
    on the tree, and the text is written. Nothing reads it again to change it:
    the direct executor hands it to the driver. Checked where it is written:
    a constant is still a constant; every ``DISTINCT``, ``ORDER BY`` and array
    sort of the statement is in the text and in its reading; and for a caller
    with a table or column restriction (``judged``) the text holds nothing the
    returned tree does not, since the grant is judged on that tree.

    Raises:
        sqlglot.errors.SqlglotError: The statement cannot be read or written, the
            text lost a ``DISTINCT`` or an order of the statement, or (``judged``)
            holds what its tree does not. The router sends the statement to Athena.
        UnsafeSQLError: A constant would be read as part of the statement.
    """
    try:
        tree = sqlglot.parse_one(sql, read="trino")
    except sqlglot.errors.SqlglotError:
        raise
    except Exception as error:
        if not judged:
            raise
        # The parser failing in a way of its own: for a judged caller, a statement that cannot be read.
        raise sqlglot.errors.ParseError(f"the statement cannot be read ({type(error).__name__})") from error
    return write_for_engine(
        tree.transform(_time_zone_as_the_clause).transform(as_the_string_it_stands_for),
        adapter.sqlglot_dialect,
        prepare=adapter.prepare_tree,
        max_rows=max_rows,
        judged=judged,
    )


def _time_zone_as_the_clause(node: exp.Expression) -> exp.Expression:
    """``AT_TIMEZONE(x, zone)`` read as ``x AT TIME ZONE zone``, which is what it is.

    The statement is in Trino's dialect, and Trino's writer spells the clause as
    this function. So a statement that was written once before it came here (a
    schema added to a bare name, a logical schema put back, an alias repaired)
    arrives with the function, the parser reads a call it does not know, and every
    engine would be handed ``AT_TIMEZONE(...)``, which none of them has. Read back as
    the clause, each engine's writer writes its own form, or says it has none.
    """
    if isinstance(node, exp.Anonymous) and str(node.this).upper() == "AT_TIMEZONE" and len(node.expressions) == 2:
        return exp.AtTimeZone(this=node.expressions[0], zone=node.expressions[1])
    return node


def _written_for_engine(sql: str, adapter: EngineAdapter, *, max_rows: int | None = None, judged: bool = False) -> str:
    """The text of :func:`_write_for_engine`."""
    return _write_for_engine(sql, adapter, max_rows=max_rows, judged=judged)[0]


def _handed_on(judge: Any) -> dict[str, Any]:
    """The ``judge`` keyword for the executor that runs the statement: only when there is one.

    Without a judge the executors are called without the keyword.
    """
    return {} if judge is None else {"judge": judge}


class CompositeQueryExecutor:
    """Routes SQL to a direct-JDBC or Athena executor by source cardinality."""

    def __init__(
        self,
        athena_executor: QueryExecutor,
        source_db_executor: QueryExecutor | None = None,
        firewall: SQLFirewall | None = None,
        sources_registry=None,
        redshift_executor: QueryExecutor | None = None,
        relation_catalog: RelationCatalog | None = None,
    ):
        """Wire the Athena and optional JDBC executors and the routing helpers.

        Args:
            athena_executor: Cross-source / federation executor; always the fallback.
            source_db_executor: Optional single-source direct-JDBC executor.
            firewall: SQLFirewall used only for its AST helpers; defaults to a
                fresh instance.
            sources_registry: Optional registry used solely for the
                ``has_jdbc_endpoint`` routing gate.
            redshift_executor: Optional Redshift Serverless executor for Glue/Iceberg
                sources that opt into ``queryEngine=REDSHIFT``. When
                ``None``, such sources fall through to Athena.
            relation_catalog: Reader of the relations the data domain registered;
                by default one over ``sources_registry``.
        """
        self._athena = athena_executor
        self._source_db = source_db_executor
        self._firewall = firewall or SQLFirewall()
        # Optional registry used only for the has_jdbc_endpoint gate.
        self._sources = sources_registry
        self._redshift = redshift_executor
        # The registered relations of a data domain, for a restricted caller's statements.
        self._relations = relation_catalog or (RelationCatalog(sources_registry) if sources_registry else None)

    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
        judge: Any = None,
    ) -> QueryResult:
        """Dispatch to the JDBC or Athena executor based on source cardinality.

        ``judge`` (``tier2.judged_statement.StatementJudge``, for a caller with a
        table or column restriction) is called with the text an engine is about to
        be handed, where that text is written: here for a directly connected
        database, in the Athena and Redshift executors for theirs, together with
        the tree it was written from. ``None`` changes nothing.

        Direct JDBC (fast path) is chosen when ALL hold: a JDBC executor exists,
        an explicit single ``data_source_id`` is supplied, the SQL targets a
        single source (either fully qualified or all-bare-table), AND that
        source is a JDBC-capable DATABASE source (``has_jdbc_endpoint``).

        NL-to-SQL provides ``data_source_id`` resolved from OpenSearch class
        metadata (all retrieved hits agree on one source) — its SQL uses bare
        table names, which are unambiguous when the source is known.

        Fallback: when no data_source_id is provided but the namespace has
        exactly one DATABASE source with queryEngine=JDBC, bare-table SQL is
        routed to JDBC (covers namespaces whose OpenSearch documents carry no
        data_source_id field).
        """
        route = await self._direct_route(sql, namespace, data_source_id)
        if route is not None:
            resolved_source_id, jdbc_source = route
            # Re-transpile VKG's Trino SQL to the source engine's dialect (see
            # _target_dialect_for_source).
            target_dialect = self._target_dialect_for_source(jdbc_source)
            try:
                # One more row than asked for, so that a result of exactly ``max_rows``
                # is told apart from a cut one. The cap is part of the one writing.
                adapter = get_adapter(self._engine_of(jdbc_source))
                written_tree = None
                if judge is None:
                    transpiled_sql = _written_for_engine(sql, adapter, max_rows=max_rows + 1)
                else:
                    # The grant is judged on the tree this text is written from (below).
                    transpiled_sql, written_tree = _write_for_engine(sql, adapter, max_rows=max_rows + 1, judged=True)
            except sqlglot.errors.SqlglotError as exc:
                # Catch transpilation failures specifically; a genuine bug must
                # surface. `sql` is post-substitution (potential PII), so log its
                # length and the error type only. Never forward untranspiled Trino
                # SQL to the JDBC engine: fall back to Athena, which runs it natively.
                logger.warning(
                    "jdbc_trino_transpile_failed_fallback_athena",
                    target_dialect=target_dialect,
                    sql_len=len(sql),
                    error_type=type(exc).__name__,
                )
                logger.info("composite_dispatch", route="athena_federation", data_source_id=data_source_id or "")
                return await self._athena.execute(
                    sql,
                    namespace=namespace,
                    data_source_id=data_source_id,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                    **_handed_on(judge),
                )
            logger.info(
                "composite_dispatch",
                route="jdbc_direct",
                data_source_id=resolved_source_id,
                target_dialect=target_dialect,
            )
            # Namespace-scope authorization for the direct-JDBC route. The Athena
            # and Redshift executors each run this check internally, but the
            # direct-JDBC executor (source_db.execute) does not — it only enforces
            # SELECT-only + dangerous-function rules. Without this, a statement that
            # the router sends to JDBC (a 2-part schema.table, or a mixed
            # bare/qualified join) could reference a schema OUTSIDE the namespace's
            # authorized scope and execute unauthorized on the source credential.
            # Checked on the pre-transpile Trino SQL, which carries the qualifiers.
            discovered_schemas = jdbc_source.get("discoveredSchemas")
            selected_source_schemas = frozenset(
                str(schema).lower()
                for schema in (discovered_schemas if isinstance(discovered_schemas, list) else [])
                if isinstance(schema, str)
            )
            await self._authorize_qualified_references(sql, namespace, selected_source_schemas)
            # The text that will run is not the text the firewall authorized: the
            # transpile can rename a function. Check what it wrote, read the way the
            # engine reads it, before it leaves the router (the direct executor
            # checks again on its own).
            self._firewall.validate(transpiled_sql, dialect=target_dialect)
            if judge is not None:
                if params:
                    # Bind parameters are filled in by the driver, after any judgment of the text.
                    raise judge.refusal("Access denied: a statement with bind parameters cannot be judged as it runs")
                # A restricted caller: the grant is judged on the tree this text was
                # written from, for the source it runs on. The direct executor hands
                # the driver this very text.
                await judge(written_tree, transpiled_sql, dialect=target_dialect, data_source_id=resolved_source_id)
            return await self._source_db.execute(  # type: ignore[union-attr]
                transpiled_sql,
                namespace=namespace,
                data_source_id=resolved_source_id,
                params=params,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )

        # Glue/Iceberg sources that opted into Redshift execution
        # (queryEngine=REDSHIFT) route to the Redshift Serverless executor instead
        # of Athena. Only attempted when a Redshift executor is wired AND the
        # target source is confirmed Redshift-capable — otherwise falls through to
        # Athena (deployed default). Uses the same data_source_id the Athena path
        # would; the Redshift executor rewrites to `awsdatacatalog` 3-part names.
        catalogs, has_bare_table = self._catalog_analysis(sql)
        # Keep off Redshift anything it cannot address: Spectrum sees only
        # awsdatacatalog, so >=2 distinct catalogs go to Athena, as does a bare
        # table mixed with a catalog-qualified one (ambiguous, as for the JDBC path).
        # A single non-root catalog (``fedcat.sales.orders``) goes to Athena too:
        # the Redshift rewriter refuses it rather than retarget it at a same-named
        # root Glue database.
        redshift_addressable = (
            len(catalogs) < 2
            and not (has_bare_table and catalogs)
            and all(catalog.strip('"').lower() == AWS_DATA_CATALOG for catalog in catalogs)
        )
        if self._redshift is not None and redshift_addressable:
            redshift_source_id = await self._resolve_redshift_source(namespace, data_source_id)
            if redshift_source_id:
                logger.info("composite_dispatch", route="redshift_serverless", data_source_id=redshift_source_id)
                return await self._redshift.execute(
                    sql,
                    namespace=namespace,
                    data_source_id=redshift_source_id,
                    params=params,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                    **_handed_on(judge),
                )
        # AthenaQueryExecutor.execute() takes no ``params`` kwarg (federation SQL is
        # fully materialized).
        logger.info("composite_dispatch", route="athena_federation", data_source_id=data_source_id or "")
        return await self._athena.execute(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            **_handed_on(judge),
        )

    async def schema_named(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        names: Collection[str] | None = None,
        restricted: bool = False,
    ) -> str:
        """``sql`` with each table name written without a schema given the schema it is registered in.

        The writers of statements (the model, a person writing a metric) are shown
        tables by name, and the engine decides where it looks such a name up:

        * MySQL in the connection's database only, SQL Server in the login's
          default schema only (``dbo``): ``FROM orders`` fails there for a table
          the scan found in another schema;
        * PostgreSQL and Redshift along the session's search path, Athena in the
          first discovered schema of a source that has a catalog of its own: the
          first relation of that name is read, registered in the data domain or
          not. With a table nobody scanned in an earlier schema, a caller without a
          restriction would be answered from it, without an error, and a caller with a
          table or column restriction would be refused although the question named a
          registered table.

        The registry holds the schema of every approved relation of the source,
        and the name is given it:

        * registered in one schema of the source the statement runs on: that schema
          is written in front of the name (quoted, exactly as registered);
        * registered in more than one: the statement is refused and the reason
          names the schemas; none is picked;
        * registered in none, or the registry cannot be read: on MySQL and SQL
          Server the name stays as written and resolves, or fails, in the one place
          the engine looks. Where the engine would look in several schemas the
          statement is refused and the reason says to write ``schema.table``: which
          relation a bare name reads there depends on the order of the schemas a
          scan found, and a source scanned again can put another relation first.
          On such a source no bare name of a stored table is left to the engine.

        Table names are compared without case, so two tables whose names differ
        only in case, in two schemas, count as registered in more than one.

        A name is given a schema only where the engine the statement runs on
        reads a stored table. The names listed are those the firewall judges as
        stored tables (``real_tables``), and that rule is strict on purpose: it
        also takes for a stored table a name that some engine binds to a CTE of
        the statement (``table_qualifier.read_two_ways``). With a schema in front
        such a name is the stored table to every engine, so an engine that read
        the CTE would be handed another statement and answer from the table,
        without an error. Left bare it is the stored table to the other engines,
        in the one place they look. Neither is the statement as asked on every
        engine, so it is refused, with the way to write it. Which names, by the
        engine the statement runs on (``table_qualifier.may_read_a_cte``; each
        adapter states where its engine looks for a CTE):

        * a name that is a CTE's in other capitals or quotes (``WITH Orders ...
          FROM ORDERS``), on every engine: SQL Server compares the two by the
          database's collation and MySQL by ``lower_case_table_names``, neither
          known here, and PostgreSQL, Redshift and Athena read the CTE;
        * a CTE declared outside a branch of a set operation that has a ``WITH``
          of its own: PostgreSQL reads the CTE in the branch, and so does SQL
          Server, which is handed the branch's ``WITH`` at the top of the
          statement (T-SQL has none inside a query). MySQL reads the stored
          table, and the name is given its schema there;
        * a CTE declared later under ``WITH RECURSIVE``: PostgreSQL reads the
          CTE. MySQL and SQL Server read the stored table, and the name is given
          its schema there.

        Redshift is held to PostgreSQL's readings and a statement for Athena to
        all three. Such a name that is registered in no schema of a MySQL or SQL
        Server source stays as written, like any other name that is not
        registered.

        ``restricted``: the caller's grant restricts tables or columns
        (``identifier_rules.restricts_data``). The statement of such a caller
        that holds a name of these kinds is returned as it came, before the
        registry is read: the firewall refuses such a caller every bare name
        that is read two ways, on every source, as an access denial
        (``SQLFirewall``, "a table name that some database engines read as a
        common table expression"). Refused here, the answer would differ with
        whether the name is a registered table (400 where it is, the firewall's
        403 where it is not), which tells such a caller of a table the grant may
        not let it see.

        Called by every path BEFORE it has the statement authorized: the firewall
        and Cedar judge the text this returns, and that text is what goes on to
        ``execute``. Any other statement is returned as it came, character for
        character: one with nothing to add, and one for a source on which a name
        can be looked up in one schema only (a PostgreSQL or Redshift source whose
        search path is one schema, a Glue database, a catalog with one discovered
        schema), where the engine and the registry cannot disagree.

        ``names``: for a statement that spans sources. Such a statement runs
        through Athena and is given catalogs after it is judged, each table name
        from the source the retrieval placed it in
        (``table_qualifier.prepare_execution_sql``), and that step would write the
        first schema a scan discovered. The caller passes, source by source, the
        bare names placed in ``data_source_id``: only those are given a schema
        here, by the same rule, and a source with one schema is left to that step.

        Raises:
            AmbiguousReferenceError: A name is registered in more than one schema,
                cannot be given one where the engine would look in several, or is
                one that the engine may read as a CTE of the statement.
        """
        if self._relations is None:
            return sql
        where = await self._bare_names_resolve_on(sql, namespace, data_source_id, spans_sources=names is not None)
        if where is None:
            return sql
        source_id, direct, engine_picks, cte_declared_later, cte_outside_a_branch = where
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except (sqlglot.errors.SqlglotError, RecursionError):
            return sql
        if parsed is None:
            return sql
        bare = [t for t in real_tables(parsed) if t.args.get("db") is None and t.args.get("catalog") is None]
        bare = [t for t in bare if isinstance(t.this, exp.Identifier)]
        if names is not None:
            placed_here = {str(name).lower() for name in names}
            bare = [t for t in bare if t.name.lower() in placed_here]
        if not bare:
            return sql
        a_cte_to_the_engine = [
            t
            for t in bare
            if may_read_a_cte(t, declared_later=cte_declared_later, outside_a_branch=cte_outside_a_branch)
        ]
        if restricted and a_cte_to_the_engine:
            # As it came: the firewall refuses it (403), whatever the registry holds.
            logger.warning("schema_named_table_read_two_ways", namespace=namespace, restricted=True)
            return sql
        registered = await self._relations.relations(namespace, {t.name.lower() for t in bare})
        if registered.unreadable:
            logger.warning("schema_named_registry_unreadable", namespace=namespace)
            if engine_picks:
                raise AmbiguousReferenceError(
                    f"Table '{bare[0].name[:200]}' is written without a schema, and the tables registered in the "
                    "data source could not be read to tell which schema it is in; write it as schema.table"
                )
            return sql
        running_on = str(source_id).removeprefix("DS#")
        schemas_of: dict[str, set[str]] = {}
        for relation in registered.relations:
            if relation.source_id == running_on and relation.direct == direct:
                schemas_of.setdefault(relation.table.lower(), set()).add(relation.database)
        changed = False
        for table in bare:
            schemas = schemas_of.get(table.name.lower(), set())
            if (schemas or engine_picks) and any(table is t for t in a_cte_to_the_engine):
                logger.warning("schema_named_table_read_two_ways", namespace=namespace, restricted=False)
                raise AmbiguousReferenceError(
                    "A table name that some database engines read as a common table expression and others "
                    f"as a stored table. {(read_two_ways(table) or '')[:300]}. "
                    "To read the stored table, write it as schema.table"
                )
            if len(schemas) > 1:
                raise AmbiguousReferenceError(
                    f"Table '{table.name[:200]}' is registered in more than one schema of the data source "
                    f"({', '.join(sorted(schemas))}); write it as schema.table"
                )
            if schemas:
                table.set("db", exp.Identifier(this=next(iter(schemas)), quoted=True))
                changed = True
            elif engine_picks:
                raise AmbiguousReferenceError(
                    f"Table '{table.name[:200]}' is written without a schema and is not a registered table of the "
                    "data source, which has more than one schema; write it as schema.table"
                )
        if not changed:
            return sql
        try:
            return write_statement(parsed, "trino")
        except (sqlglot.errors.SqlglotError, UnsafeSQLError) as exc:
            # Not rewritten, so not sent in a form nobody wrote: the statement goes on
            # as it came and the firewall reads that.
            logger.warning("schema_named_not_written", namespace=namespace, error=type(exc).__name__)
            if engine_picks:
                raise AmbiguousReferenceError(
                    f"Table '{bare[0].name[:200]}' is written without a schema and the statement could not be "
                    "rewritten with it; write it as schema.table"
                ) from exc
            return sql

    async def _bare_names_resolve_on(
        self, sql: str, namespace: str, data_source_id: str, *, spans_sources: bool = False
    ) -> tuple[str, bool, bool, bool, bool] | None:
        """Where the bare names of ``sql`` resolve, and how the engine there reads them.

        ``(source id, reached directly, the engine would pick a schema, the engine
        reads a CTE declared later, the engine reads a CTE from outside a branch)``.
        The source is the one whose registered schemas the names are given. The
        third says that, left as written, a name would be read in whichever of
        several schemas comes first in the order a scan found them. The last two
        are the adapter's (``EngineAdapter.reads_a_cte_declared_later``,
        ``reads_a_cte_from_outside_a_branch``); a statement for Athena is held to
        both, since Athena was not run.

        None when no name is to be given a schema: the statement runs on a source
        where a bare name can be looked up in one schema only, or on no one source
        that can be told here.

        The direct route: MySQL and SQL Server always (their one place to look is
        rarely where the table is); PostgreSQL and Redshift when the search path
        the direct executor sets names more than one schema. Athena: the source
        the statement is handed with, or the sole SQL source of the data domain
        (as ``AthenaQueryExecutor`` picks it), when it has a catalog of its own and
        a scan discovered more than one schema in it. A statement that spans
        sources (``spans_sources``) runs through Athena whatever engine
        ``data_source_id`` is, so only the second case applies to it.
        """
        route = None if spans_sources else await self._direct_route(sql, namespace, data_source_id)
        if route is not None:
            source_id, source = route
            engine = self._engine_of(source)
            adapter = get_adapter(engine)
            readings = (adapter.reads_a_cte_declared_later, adapter.reads_a_cte_from_outside_a_branch)
            if adapter.resolves_bare_names_by_search_path:
                try:
                    path = _resolve_search_path(
                        source, self._sources.parse_configuration(source), engine or "POSTGRESQL"
                    )
                except ValueError:
                    # The direct executor refuses such a record before it connects.
                    return None
                if len([schema for schema in path.split(",") if schema.strip()]) < 2:
                    return None
                return source_id, True, True, *readings
            return source_id, True, False, *readings
        if not self._sources:
            return None
        try:
            if data_source_id and data_source_id != "default":
                source = await self._sources.get_source(namespace, data_source_id)
            else:
                source = await self._sources.find_sole_database_source(namespace)
        except Exception as exc:
            logger.warning("schema_named_source_unreadable", namespace=namespace, error=type(exc).__name__)
            return None
        if not source or source.get("queryable") is False:
            return None
        if str(catalog_for_source(source)).lower() == AWS_DATA_CATALOG.lower():
            # A Glue database of the root catalog: one schema.
            return None
        discovered = source.get("discoveredSchemas")
        if not isinstance(discovered, list) or len(discovered) < 2:
            return None
        source_id = str(source.get("sourceId") or data_source_id or "")
        direct = str(source.get("queryEngine", "")).upper() == "JDBC"
        return (source_id, direct, True, True, True) if source_id else None

    async def _direct_route(self, sql: str, namespace: str, data_source_id: str) -> tuple[str, dict[str, Any]] | None:
        """The source ``sql`` runs on over the direct route and its record, or None when it does not take that route."""
        # JDBC fast path requires BOTH: a structurally single-source query (cheap
        # AST check) AND a confirmed JDBC-capable source (registry lookup — only
        # performed when the cheap check passes).
        resolved_source_id = data_source_id
        is_jdbc_candidate = self._source_db is not None and self._select_jdbc_candidate(sql, data_source_id)

        # The source record backing the JDBC decision, fetched ONCE and reused for
        # dialect resolution so the fast path does a single get_source DDB lookup.
        jdbc_source: dict[str, Any] | None = None

        # Fallback: for bare-table SQL with no explicit data_source_id, try to
        # resolve the namespace's sole DATABASE source for JDBC routing.
        # Guard: only attempt if SQL is actually bare-table — qualified
        # catalog.schema.table SQL cannot run on a single Postgres source.
        sole_source_resolved = False
        if (
            not is_jdbc_candidate
            and self._source_db is not None
            and self._sources
            and (not data_source_id or data_source_id == "default")
        ):
            catalogs_check, _ = self._catalog_analysis(sql)
            if not catalogs_check:
                sole_source, sole_source_record = await self._resolve_sole_jdbc_source(namespace)
                if sole_source:
                    resolved_source_id = sole_source
                    is_jdbc_candidate = True
                    sole_source_resolved = True
                    jdbc_source = sole_source_record

        # _resolve_sole_jdbc_source already validated queryEngine=JDBC + queryable=True
        # AND handed back the source record, so skip the redundant _fetch_jdbc_source
        # DDB round-trip for that path. Otherwise fetch (and reuse) the record once.
        if is_jdbc_candidate and not sole_source_resolved:
            jdbc_source = await self._fetch_jdbc_source(namespace, resolved_source_id)
        # A source whose engine has no direct adapter (Snowflake, Oracle) must NOT
        # take the direct route: get_adapter would hand back the PostgreSQL fail-safe
        # and we would transpile Trino->postgres and execute it against the wrong
        # engine. Athena federation speaks Trino natively and is the route these
        # sources already take (queryEngine is ATHENA for them), so this is a
        # belt-and-braces guard against a stale queryEngine value on the record.
        if is_jdbc_candidate and jdbc_source is not None and self._engine_has_direct_route(jdbc_source):
            return resolved_source_id, jdbc_source
        return None

    async def identifier_comparison(self, namespace: str) -> IdentifierComparison:
        """The strictest name comparison among the engines a statement of ``namespace`` can be routed to.

        The firewall judges a ``columnDenylist`` before the route is chosen, so it is
        told the strictest rule of every route this router can take for the
        namespace (``tier2/identifier_rules.py``): Athena always; the engine of each
        source registered for the direct route; Redshift when a source opted into
        it. Whether a source is queryable right now is not read: that can change
        before the statement runs. A source list that cannot be read in full is
        answered with the strict rule.
        """
        rules = [AthenaQueryExecutor.identifier_comparison]
        if self._sources is None or (self._source_db is None and self._redshift is None):
            # Without the registry, or without another executor, every statement goes to Athena.
            return strictest(rules)
        try:
            sources = await self._sources.database_sources(namespace)
        except Exception as exc:
            logger.warning("identifier_comparison_sources_failed", namespace=namespace, error=type(exc).__name__)
            return IdentifierComparison.BY_COLLATION
        if sources is None:
            return IdentifierComparison.BY_COLLATION
        for source in sources:
            query_engine = str(source.get("queryEngine", "")).upper()
            if query_engine == "JDBC" and self._source_db is not None:
                engine = str(self._sources.parse_configuration(source).get("engine", ""))
                rules.append(SourceDBQueryExecutor.comparison_of_engine(engine))
            elif query_engine == "REDSHIFT" and self._redshift is not None:
                rules.append(RedshiftDataAPIExecutor.identifier_comparison)
        return strictest(rules)

    async def registered_relations(self, namespace: str, names: Any) -> RegisteredRelations:
        """What the data domain registered and approved of the relations called ``names``.

        Asked by the firewall's callers for a grant with a table or column
        restriction (``tier2/registered_relations.py``). Without a registry to read
        there is nothing to show a relation is registered: the answer is "unknown",
        which refuses every reference of such a caller.
        """
        if self._relations is None:
            return RegisteredRelations.unknown()
        return await self._relations.relations(namespace, names)

    async def _authorize_qualified_references(
        self,
        sql: str,
        namespace: str,
        selected_source_schemas: frozenset[str],
    ) -> None:
        """Deny qualified references outside ``namespace`` before the JDBC route runs.

        Mirrors ``AthenaQueryExecutor._authorize_qualified_references`` /
        ``RedshiftDataQueryExecutor._authorize_qualified_references`` so all three
        executor routes enforce the same namespace-scope boundary. Bare-table SQL
        stays on the source-resolved context and needs no extra lookup; any
        dot-qualified reference or table function can escape that context, so it is
        fail-closed on an unavailable source inventory. Default catalog is
        ``awsdatacatalog`` — the same normalization the Redshift route uses —
        because a direct-JDBC single source carries one implicit catalog.
        """
        if self._sources is None:
            return
        if not self._firewall.requires_namespace_scope_check(sql):
            return
        scope = await self._sources.sql_namespace_scope(namespace)
        if scope is None:
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace")
        try:
            self._firewall.validate_namespace_sql_scope(
                sql,
                native_databases=scope.native_databases,
                federated_catalog_schemas=scope.federated_catalog_schemas,
                default_catalog=AWS_DATA_CATALOG,
                # The direct-JDBC connection supplies the catalog, so a bare
                # "schema.table" is authorized only when that schema belongs to
                # the selected source whose credentials will execute the query.
                # An explicit 3-part name is still checked catalog-strict.
                schema_only=True,
                selected_source_schemas=selected_source_schemas,
            )
        except NamespaceSQLScopeError as exc:
            logger.warning(
                "namespace_scope_denied",
                route="jdbc_direct",
                namespace=namespace,
                reason=str(exc),
                native_databases=sorted(scope.native_databases),
                federated_catalog_schemas=sorted(f"{c}.{d}" for c, d in scope.federated_catalog_schemas),
            )
            raise

    def _select_jdbc_candidate(self, sql: str, data_source_id: str) -> bool:
        """Return True if ``sql`` is a single-source candidate for the JDBC path.

        True when:
        1. an explicit, resolvable ``data_source_id`` is supplied (the JDBC
           executor needs it to locate credentials); AND
        2. the statement does not span more than one catalog and carries no bare
           reference that could belong to a different source. Concretely, with an
           explicit source, ALL of these route to JDBC:
           a) every table qualified to the SAME single catalog (3-part,
              one catalog) — unambiguous catalog routing;
           b) every table two-part ``schema.table`` — one implicit (default)
              catalog, possibly several schemas of the one source; this is the
              form the schema-restore pass emits for a single-source query and it
              MUST stay on JDBC (its whole reason to exist);
           c) all tables bare — bare tables belong to the explicit source (the
              NL-to-SQL path, where retrieval provides the source externally);
           d) any mix of the above that still resolves to ≤1 catalog and no bare
              table alongside a catalog-qualified one.

        Only genuinely ambiguous SQL — two or more distinct catalogs, or a bare
        table mixed with catalog-qualified ones — routes to Athena federation.
        """
        if not data_source_id or data_source_id == "default":
            return False
        catalogs, has_bare_table = self._catalog_analysis(sql)
        # ≥2 distinct catalogs is genuinely cross-catalog → Athena.
        if len(catalogs) >= 2:
            return False
        # A bare table is unambiguous ONLY when nothing is catalog-qualified
        # (all-bare, single source). Bare mixed with a catalog is ambiguous.
        if has_bare_table:
            return len(catalogs) == 0
        # No bare tables and ≤1 catalog: single-source, JDBC-eligible. This is the
        # 3-part-single-catalog case AND the 2-part schema.table case (catalogs is
        # empty for the latter, which must NOT disqualify it).
        return True

    async def _fetch_jdbc_source(self, namespace: str, data_source_id: str) -> dict[str, Any] | None:
        """Return the source record IFF it is direct-JDBC capable AND queryable, else None.

        Source records set ``sourceType=DATABASE`` for BOTH Glue-federated and
        direct-JDBC sources — so sourceType does NOT discriminate. The authoritative
        signal is ``queryEngine`` (set by the control plane's _resolve_query_engine:
        ``JDBC`` only when a direct dialect exists — PostgreSQL, Redshift, MySQL,
        and SQL Server today (``jdbc.py:DIRECT_QUERY_ENGINES``) —
        else ``ATHENA``). We additionally require ``queryable is True`` (a JDBC
        source is only queryable after federation provisioning). A Glue/S3 source,
        an Athena-engine source, or a not-yet-queryable source → None (Athena).

        Returns the fetched source dict so the caller can reuse it (e.g. to resolve
        the transpile dialect) WITHOUT a second DDB ``get_source`` round-trip on the
        JDBC fast path. With no registry wired, or any lookup error, we FAIL SAFE to
        None (never route an unconfirmed source to direct JDBC).
        """
        if self._sources is None:
            return None
        try:
            source = await self._sources.get_source(namespace, data_source_id)
        except Exception as exc:
            # Fail-safe to Athena, but keep transient registry errors (throttling,
            # network) distinguishable from a genuinely missing source in the logs.
            logger.warning(
                "jdbc_endpoint_check_failed",
                namespace=namespace,
                data_source_id=data_source_id,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            return None
        if not source:
            return None
        # queryEngine is a str-enum serialized as "JDBC"/"ATHENA"; compare uppercased.
        query_engine = str(source.get("queryEngine", "")).upper()
        if query_engine == "JDBC" and source.get("queryable") is True:
            return source
        return None

    def _engine_has_direct_route(self, source: dict[str, Any] | None) -> bool:
        """True when the source's engine may be executed over direct JDBC.

        Reads the engine from the ``configuration`` JSON blob (same place
        :meth:`_target_dialect_for_source` reads it) and defers the decision to
        ``db_adapters.is_direct_query_engine`` — so the route choice and the
        engine->dialect mapping can never disagree about which engines are enabled.
        A source with no parseable engine is taken as PostgreSQL, matching
        ``get_adapter(None)``. That default is load bearing: a direct-JDBC record
        whose ``configuration`` has no ``engine`` key must keep taking the direct
        route, so this cannot be tightened to "unknown engine → no direct route"
        without rerouting those sources to Athena.

        A sub-type with no ``engine`` member (a Glue source) would answer True,
        but never reaches here: ``_fetch_jdbc_source`` requires
        ``queryEngine == "JDBC"``, which such a source never carries (pinned by a
        test).
        """
        if not source or self._sources is None:
            return False
        config = self._sources.parse_configuration(source)
        engine = str(config.get("engine", "")).upper()
        # Absent engine == a PostgreSQL source; get_adapter defaults the same way.
        return is_direct_query_engine(engine or "POSTGRESQL")

    def _engine_of(self, source: dict[str, Any] | None) -> str:
        """The engine token of a source record, upper-cased; ``""`` when it names none."""
        if not source or self._sources is None:
            return ""
        return str(self._sources.parse_configuration(source).get("engine", "")).upper()

    def _target_dialect_for_source(self, source: dict[str, Any] | None) -> str:
        """Return the sqlglot write-dialect for an already-fetched JDBC source.

        VKG emits Trino SQL that we re-transpile to the source engine's dialect
        before direct JDBC execution. Engines diverge on constructs sqlglot
        rewrites per target (e.g. ``DATE_ADD`` -> ``ts + INTERVAL '1 DAY'`` for
        postgres, ``DATEADD(DAY, 1, ts)`` for redshift, ``DATE_ADD(ts, INTERVAL 1
        DAY)`` for mysql; ``LIMIT`` -> ``TOP`` for tsql), so a wrong-target
        transpile raises at execution time.

        The dialect comes from the per-engine adapter registry (the SAME
        ``get_adapter`` the direct executor uses), so the composite and executor
        never drift on the engine->dialect mapping. The source engine lives in the
        ``configuration`` JSON blob under the ``engine`` key. FAILS SAFE to
        ``"postgres"`` (the PostgreSQL adapter) for a missing source or an unknown
        engine.
        """
        if not source or self._sources is None:
            return "postgres"
        config = self._sources.parse_configuration(source)
        engine = str(config.get("engine", "")).upper()
        return get_adapter(engine).sqlglot_dialect

    @staticmethod
    def _is_redshift_routed(source: dict[str, Any]) -> bool:
        """A source routes to Redshift only when it opted in AND is queryable.

        The defining gate of ``_resolve_redshift_source``: ``queryEngine=REDSHIFT``
        (the opt-in) plus ``queryable is True`` (approved for serving). Anything
        else stays on Athena.
        """
        return str(source.get("queryEngine", "")).upper() == "REDSHIFT" and source.get("queryable") is True

    async def _resolve_redshift_source(self, namespace: str, data_source_id: str) -> str:
        """Resolve a Redshift-execution source id, or "" if none applies.

        Returns the source id when the target Glue source is confirmed
        ``queryEngine=REDSHIFT`` AND ``queryable is True`` — either the explicit
        ``data_source_id``, or the namespace's sole DATABASE source when no id was
        supplied. Returns "" (→ Athena fallback) for any other case, a missing
        registry, or a lookup error (fail-safe to Athena, never mis-route).
        """
        if self._sources is None:
            return ""
        try:
            if data_source_id and data_source_id != "default":
                source = await self._sources.get_source(namespace, data_source_id)
            else:
                source = await self._sources.find_sole_database_source(namespace)
        except Exception as exc:
            logger.warning(
                "redshift_endpoint_check_failed",
                namespace=namespace,
                data_source_id=data_source_id,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            return ""
        # The Redshift-routing gate (opted-in + queryable). Anything else → "" → Athena.
        if not source or not self._is_redshift_routed(source):
            return ""
        # Return the resolved sourceId; never echo back a "default"/empty caller
        # value (that would re-trigger the executor's weaker sole-source lookup).
        return source.get("sourceId", "")

    async def _resolve_sole_jdbc_source(self, namespace: str) -> tuple[str, dict[str, Any] | None]:
        """Resolve the namespace's sole JDBC source for bare-table SQL routing.

        Returns ``(source_id, source_record)`` only when exactly one DATABASE source
        exists in the namespace AND it has queryEngine=JDBC and queryable=True. Returns
        ``("", None)`` if zero, multiple, or non-JDBC sources — Athena handles it. The
        source record is returned alongside the id so the caller can reuse it for
        dialect resolution WITHOUT a second DDB lookup on the JDBC fast path.
        """
        try:
            source = await self._sources.find_sole_database_source(namespace)
        except Exception as exc:
            logger.warning(
                "sole_jdbc_resolve_failed",
                namespace=namespace,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            return "", None
        if not source:
            return "", None
        if str(source.get("queryEngine", "")).upper() != "JDBC":
            return "", None
        if source.get("queryable") is not True:
            return "", None
        source_id = source.get("sourceId", "")
        if source_id:
            logger.info(
                "composite_sole_jdbc_resolved",
                namespace=namespace,
                source_id=source_id,
            )
        return source_id, source

    def _catalog_analysis(self, sql: str) -> tuple[set[str], bool]:
        """Return (distinct catalog prefixes, any-bare-table-present) for ``sql``.

        Reuses the firewall's AST table extraction (qualified ``catalog.db.table``
        / ``db.table`` / bare ``table`` names) — never re-parses.

        Only a THREE-part ``catalog.schema.table`` name carries a catalog: its
        first segment is the Athena catalog and is counted. A TWO-part
        ``schema.table`` name does NOT — its first segment is a schema and the
        catalog is the pinned default, so counting it as a catalog would make a
        single-source, multi-schema query look cross-catalog and misroute it off
        the direct-JDBC path onto Athena federation (which is exactly what the
        two-part form exists to avoid). A bare one-part name cannot be attributed
        to a catalog, so its presence makes catalog routing ambiguous and forces
        the Athena path. A two-part name is therefore neither: it counts toward no
        catalog and is not bare.
        """
        catalogs: set[str] = set()
        has_bare_table = False
        for qualified in self._firewall.extract_tables(sql):
            parts = qualified.split(".")
            if len(parts) >= 3:
                catalogs.add(parts[0])
            elif len(parts) == 1:
                has_bare_table = True
            # len(parts) == 2 → schema.table, single implicit catalog: neither.
        return catalogs, has_bare_table

    async def resolve_target_dialect(self, namespace: str, data_source_id: str = "") -> str:
        """Resolve the sqlglot dialect for NL→SQL generation from the namespace sources.

        Returns the target SQL dialect that should be used for LLM SQL generation,
        matching the dialect the composite executor will use for execution.

        Args:
            namespace: The namespace to resolve sources for.
            data_source_id: Optional explicit source ID; when provided and resolvable,
                its engine's dialect is returned. When absent or unresolvable, falls
                back to sole-source resolution.

        Returns:
            A sqlglot dialect string (e.g. "postgresql", "athena"). Returns "athena"
            for cross-source/Glue/ambiguous cases, and the source engine's dialect
            when a single JDBC source is resolved.
        """
        if not self._sources:
            return "athena"

        if data_source_id and data_source_id != "default":
            source = await self._fetch_jdbc_source(namespace, data_source_id)
            if source:
                return self._target_dialect_for_source(source)

        _, sole_source = await self._resolve_sole_jdbc_source(namespace)
        if sole_source:
            return self._target_dialect_for_source(sole_source)

        return "athena"

    async def resolve_table_placements(
        self, namespace: str, table_sources: dict[str, str]
    ) -> dict[str, tuple[str, str]]:
        """Bare table name -> ``(source_id, Glue database)``, so NL→SQL can show and route it.

        Delegates to :meth:`SourcesRegistry.table_placements`, which places a table
        without a source among the relations the data domain registered and
        approved (the reader the firewall's registry check uses); ``{}`` (prompt
        and routing unchanged) when no registry is wired or the namespace holds
        < 2 Glue databases.
        """
        if not self._sources or not hasattr(self._sources, "table_placements"):
            return {}
        return await self._sources.table_placements(
            namespace, table_sources, lambda names: self.registered_relations(namespace, names)
        )

    async def resolve_same_name_databases(self, namespace: str, tables: list[str]) -> dict[str, dict[str, str]]:
        """Table name -> ``{Glue database: source_id}`` for names registered in two or more of the namespace's.

        Delegates to :meth:`SourcesRegistry.same_name_databases`, which counts the
        relations the data domain registered and approved and nothing else the
        engine holds; ``{}`` (routing unchanged) when no registry is wired or the
        namespace holds < 2 Glue databases.
        """
        if not self._sources or not hasattr(self._sources, "same_name_databases"):
            return {}
        return await self._sources.same_name_databases(
            namespace, tables, lambda names: self.registered_relations(namespace, names)
        )

    async def health_check(self) -> dict[str, Any]:
        """Aggregate the Athena, JDBC and Redshift executor health into one dict."""
        athena_health = await self._athena.health_check()
        health: dict[str, Any] = {"status": athena_health.get("status", "unknown"), "athena": athena_health}
        if self._source_db is not None:
            health["source_db"] = await self._source_db.health_check()
        if self._redshift is not None:
            health["redshift"] = await self._redshift.health_check()
        return health

    async def close(self) -> None:
        """Close the wrapped executors, logging (not raising) any close errors."""
        for executor in (self._athena, self._source_db, self._redshift):
            close_fn = getattr(executor, "close", None)
            if close_fn and callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    logger.warning("composite_close_error", executor=type(executor).__name__)
