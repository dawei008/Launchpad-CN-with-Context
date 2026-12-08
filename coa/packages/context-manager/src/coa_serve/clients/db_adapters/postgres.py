# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""PostgreSQL and Redshift adapters (SQLAlchemy + asyncpg).

Redshift speaks the PostgreSQL wire protocol, so it reuses the whole asyncpg
transport and differs only in (a) the driver token — a subclassed dialect that
skips the ``standard_conforming_strings`` connect-probe Redshift rejects — and
(b) the sqlglot dialect. Everything else (SSL, search_path, statement timeout) is
identical, so ``RedshiftAdapter`` subclasses ``PostgresAdapter``.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, ClassVar

import sqlglot.errors
import structlog
from sqlalchemy import text
from sqlalchemy.dialects import registry as _sa_registry
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from ...tier2.field_notation import stored_table_fields
from ...tier2.identifier_rules import IdentifierComparison
from ...tier2.sql_firewall import UnsafeSQLError
from ..base import result_column_names, rows_by_column
from . import reserved_words
from .base import (
    SSL_CONTEXT,
    ConnHandle,
    DBCredentials,
    EngineAdapter,
    ResultNotReadableError,
    joined_collection_as_string_aggregate,
    send_as_it_is,
)
from .reserved_words import reserved_words_quoted

logger = structlog.get_logger(__name__)

# SQLAlchemy connection pool tuning (per engine).
_POOL_SIZE = 5
_POOL_TIMEOUT_S = 10
_POOL_RECYCLE_S = 300
# Bound the TCP+handshake so an unreachable host can't hang the connect forever
# (asyncpg's own default is 60s; keep ours tighter and explicit).
_CONNECT_TIMEOUT_S = 10
# Grace added over the server-side statement_timeout for the client-side wait_for
# deadline, so the server's own abort normally wins the race and the outer bound
# only catches a stalled socket read the server-side timeout can't cover.
_CLIENT_TIMEOUT_GRACE_S = 5

# Valid unquoted PostgreSQL/Redshift identifier: starts with a letter or
# underscore, then letters/digits/underscores, max 63 chars. Used to validate the
# schema name before it is interpolated into `SET search_path` (which cannot be
# parameterized). Rejects anything that could carry a SQL-injection payload.
_SCHEMA_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# The columns of one relation, system columns included (``ctid``, ``xmin``): what
# PostgreSQL itself tries before it reads ``relation.name`` as a function call.
# ``to_regclass`` resolves the name as the statement's own FROM clause would.
_COLUMNS_OF = text(
    "SELECT a.attname FROM pg_catalog.pg_attribute AS a "
    "WHERE a.attrelid = pg_catalog.to_regclass(:relation) AND NOT a.attisdropped"
)


# Redshift-aware asyncpg dialect.
#
# SQLAlchemy's PGDialect.initialize() runs ``show standard_conforming_strings``
# once per engine (via _set_backslash_escapes) to decide backslash-escaping.
# Amazon Redshift does NOT expose that GUC, so the probe raises
# ``UndefinedObjectError`` AT CONNECT TIME — before any query runs — and every
# Redshift query fails. Override the hook to skip the probe and hardcode the
# modern-Redshift default (standard_conforming_strings=on -> _backslash_escapes
# =False). PostgreSQL sources keep the stock dialect and its probe.
_REDSHIFT_ASYNCPG_DRIVER = "postgresql+asyncpg_redshift"


class PGDialect_asyncpg_redshift(PGDialect_asyncpg):  # noqa: N801 (SQLAlchemy dialect naming convention)
    """asyncpg dialect for Amazon Redshift: skip the standard_conforming_strings probe."""

    def _set_backslash_escapes(self, connection: Any) -> None:  # type: ignore[override]
        self._backslash_escapes = False


_sa_registry.register(
    "postgresql.asyncpg_redshift",
    "coa_serve.clients.db_adapters.postgres",
    "PGDialect_asyncpg_redshift",
)


# Trino's functions for one part of a date, and the field of EXTRACT that is the same number.
# Each pair gives the same number on Trino and on PostgreSQL 17, the days around a new year included.
_DATE_PARTS: dict[type[sqlglot.exp.Expression], str] = {
    sqlglot.exp.Year: "YEAR",
    sqlglot.exp.Quarter: "QUARTER",
    sqlglot.exp.Month: "MONTH",
    sqlglot.exp.Day: "DAY",
    sqlglot.exp.DayOfMonth: "DAY",
    sqlglot.exp.DayOfYear: "DOY",
    sqlglot.exp.Hour: "HOUR",
    sqlglot.exp.Minute: "MINUTE",
}
# The ISO 8601 week: PostgreSQL has a field for each. Redshift's are not verified and are left to the writer.
_ISO_DATE_PARTS: dict[type[sqlglot.exp.Expression], str] = {
    sqlglot.exp.WeekOfYear: "WEEK",
    sqlglot.exp.DayOfWeekIso: "ISODOW",
    sqlglot.exp.YearOfWeek: "ISOYEAR",
}


def _date_part_as_extract(node: sqlglot.exp.Expression, *, iso_week: bool = False) -> sqlglot.exp.Expression:
    """Write ``year(x)``, ``month(x)`` and their kin as ``CAST(EXTRACT(YEAR FROM x) AS BIGINT)``.

    The ``postgres`` and ``redshift`` writers keep the function's name
    (``YEAR(x)``), which neither engine has: a metric written the way Trino's
    documentation shows fails with "function year(date) does not exist".
    ``EXTRACT`` is what both have. Its result is a number with decimals on
    PostgreSQL; the function's is a whole number, hence the conversion.

    ``second(x)`` is the whole seconds (a real Trino answers 59 for 59.9), and
    the field of ``EXTRACT`` holds the fraction too: ``FLOOR`` of it.
    """
    exp = sqlglot.exp
    part = _DATE_PARTS.get(type(node)) or (_ISO_DATE_PARTS.get(type(node)) if iso_week else None)
    if isinstance(node, exp.Second):
        part = "SECOND"
    if part is None or not isinstance(node.this, exp.Expression):
        return node
    extracted: sqlglot.exp.Expression = exp.Extract(this=exp.var(part), expression=node.this.copy())
    if isinstance(node, exp.Second):
        extracted = exp.Floor(this=extracted)
    return exp.Cast(this=extracted, to=exp.DataType.build("BIGINT"))


def _listagg_within_group(node: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
    """A string aggregate with an order, for Redshift: the order goes into ``WITHIN GROUP``."""
    exp = sqlglot.exp
    if not isinstance(node, exp.GroupConcat) or not isinstance(node.this, exp.Order):
        return node
    order = node.this
    separator = node.args.get("separator")
    arguments = [order.this.copy()] + ([separator.copy()] if isinstance(separator, exp.Expression) else [])
    return exp.WithinGroup(
        this=exp.Anonymous(this="LISTAGG", expressions=arguments),
        expression=exp.Order(expressions=[ordered.copy() for ordered in order.expressions]),
    )


class PostgresAdapter(EngineAdapter):
    """Direct-JDBC adapter for PostgreSQL over SQLAlchemy + asyncpg."""

    engine_type: ClassVar[str] = "POSTGRESQL"
    sqlglot_dialect: ClassVar[str] = "postgres"
    # Bytes, after lower-casing the ASCII letters of an unquoted name.
    identifier_comparison: ClassVar[IdentifierComparison] = IdentifierComparison.BY_CASE
    resolves_bare_names_by_search_path: ClassVar[bool] = True
    # PostgreSQL 17 reads the CTE in both places.
    reads_a_cte_declared_later: ClassVar[bool] = True
    reads_a_cte_from_outside_a_branch: ClassVar[bool] = True
    default_port: ClassVar[int] = 5432

    # Driver token for the SQLAlchemy URL — overridden by RedshiftAdapter.
    drivername: ClassVar[str] = "postgresql+asyncpg"

    def prepare_tree(self, tree: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
        """Write ``year(x)`` and its kin as ``EXTRACT``, the ISO week's too (:func:`_date_part_as_extract`).

        And a name that is a reserved word of PostgreSQL in quotes (``reserved_words``): the
        ``postgres`` writer knows no such words, and ``ORDER BY user`` sorts by the session's user.
        """
        tree = tree.transform(_date_part_as_extract, iso_week=True)
        return reserved_words_quoted(tree, reserved_words.POSTGRESQL, folds_to_lower=True)

    async def open_connection(self, creds: DBCredentials) -> ConnHandle:
        """Open a SQLAlchemy async engine (asyncpg) with SSL + search_path."""
        url = URL.create(
            self.drivername,
            username=creds.username,
            password=creds.password,
            host=creds.host,
            port=creds.port,
            database=creds.database,
        )
        server_settings = {"search_path": creds.schema}
        if self.engine_type == "POSTGRESQL":
            # Defense in depth beyond the SQL firewall's finite function
            # denylist. PostgreSQL enforces this default for every transaction
            # opened on the pooled connection, including writes hidden inside
            # SQL or user-defined functions. Redshift uses its own transaction
            # syntax and retains the firewall + least-privilege credential gate.
            server_settings["default_transaction_read_only"] = "on"
            # The statement is written, and its constants are checked, as PostgreSQL
            # reads a string by default: a backslash is a character. A role or a
            # database set to the old reading (``standard_conforming_strings = off``)
            # reads ``'x\''`` as a closed string and runs what follows it. Sent in the
            # startup packet, the value takes precedence over the role's or the
            # database's own. Redshift has no such setting.
            server_settings["standard_conforming_strings"] = "on"
        return create_async_engine(
            url,
            pool_size=_POOL_SIZE,
            # max_overflow=0: cap total connections at pool_size. The SQLAlchemy
            # default (10) would let each cached engine open up to 15 connections,
            # and with MAX_CONN_CACHE_SIZE engines that could exhaust the source
            # DB's max_connections under load.
            max_overflow=0,
            pool_timeout=_POOL_TIMEOUT_S,
            pool_recycle=_POOL_RECYCLE_S,
            # pool_pre_ping: a connection idle-killed server-side (before
            # pool_recycle elapses) is transparently replaced instead of erroring
            # the query with a stale-socket failure.
            pool_pre_ping=True,
            echo=False,
            connect_args={
                # TLS is REQUIRED by Redshift and expected by managed PostgreSQL
                # (RDS/Aurora); without it a require_ssl source refuses the
                # plaintext connection and the query hangs/errors. SSL_CONTEXT is
                # permissive (no peer-identity pinning) — see base.build_ssl_context.
                "ssl": SSL_CONTEXT,
                # pool_timeout only bounds waiting for a pooled slot, not the connect.
                "timeout": _CONNECT_TIMEOUT_S,
                "server_settings": server_settings,
            },
        )

    async def run(
        self,
        conn: ConnHandle,
        sql: str,
        params: dict[str, Any] | None,
        timeout_seconds: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Run SELECT with SET LOCAL statement_timeout + per-txn search_path.

        A client-side ``asyncio.wait_for`` deadline (server-side timeout + grace)
        wraps the whole transaction so a stalled socket read the server-side
        ``statement_timeout`` can't cover still frees the coroutine.
        """
        engine: AsyncEngine = conn
        timeout_ms = int(timeout_seconds) * 1000
        if not (1 <= timeout_ms <= 300_000):
            raise ValueError(f"timeout_ms out of range: {timeout_ms}")
        client_deadline = float(timeout_seconds) + _CLIENT_TIMEOUT_GRACE_S
        return await asyncio.wait_for(self._run_txn(engine, sql, params, timeout_ms, schema), timeout=client_deadline)

    async def _run_txn(
        self,
        engine: AsyncEngine,
        sql: str,
        params: dict[str, Any] | None,
        timeout_ms: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        search_path: str | None = None
        if schema:
            schemas = [token.strip() for token in schema.split(",")]
            if any(not token or not _SCHEMA_IDENTIFIER_PATTERN.match(token) for token in schemas):
                logger.warning("search_path_schema_invalid_rejected")
                raise ValueError("search_path contains an invalid schema identifier")
            # Source resolution already chose the authoritative ordered search
            # path. Appending ``public`` here would change that contract and
            # duplicate it when it is already present.
            search_path = ", ".join(schemas)

        async with engine.begin() as db:
            # SET LOCAL cannot be parameterized; timeout_ms validated to 1..300000.
            await db.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))
            # Redshift Serverless ignores search_path set via asyncpg server_settings
            # on connection startup, so set it per-transaction here. SET search_path
            # cannot be parameterized (identifiers were validated above).
            if search_path:
                try:
                    await db.execute(text(f"SET search_path TO {search_path}"))
                except SQLAlchemyError as exc:
                    logger.error("search_path_set_failed", schema=schema, error=str(exc))
                    # PostgreSQL marks the transaction aborted after a failed
                    # SET. Continuing with the customer query in this same
                    # transaction can only fail (and masks the real cause), so
                    # let the context manager roll it back.
                    raise
            if self.engine_type == "POSTGRESQL":
                await self._refuse_functions_written_as_fields(db, sql)
            # Without bind parameters (every statement serve writes) the text goes to
            # the driver as it is: what was judged is what the engine reads.
            result = await (db.execute(text(sql), params) if params else send_as_it_is(db, sql))
            rows_raw = result.fetchall()
            # Two columns may come back under one name (``SELECT a.id, b.id``; an
            # expression without an alias on PostgreSQL and Redshift is ``?column?``):
            # as keys of one row they would be one value (``result_column_names``).
            columns = result_column_names(result.keys())
        return rows_by_column(columns, rows_raw), columns

    @staticmethod
    async def _refuse_functions_written_as_fields(db: Any, sql: str) -> None:
        """Refuse ``c.f`` where ``f`` is not a column of the stored table ``c``.

        PostgreSQL then runs ``f(c)``: a function handed the whole row
        (``c.record_out``, ``c.to_json``, a user-defined function of the row
        type), and a way past a column restriction that no reading of the
        statement can see, because only the database knows the table's columns.
        So it is asked, in the statement's own transaction and search path, and
        a name that is not a column (system columns included) is refused,
        whatever function it would have been. A table that cannot be described
        is refused too. Statements that qualify no column cost nothing: a bare
        name is never run as a function of a row.

        Not applied to Redshift, where neither the notation nor this catalog
        query has been verified.

        Raises:
            UnsafeSQLError: If a name read through a stored table is not one of its columns.
        """
        try:
            fields = stored_table_fields(sql)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            raise UnsafeSQLError("Failed to parse SQL statement") from exc
        for relation, names in sorted(fields.items()):
            described = await db.execute(_COLUMNS_OF, {"relation": relation})
            columns = {row[0] for row in described.fetchall()}
            if not columns:
                raise UnsafeSQLError(f"Relation {relation} does not exist or cannot be described")
            unknown = sorted(names - columns)
            if unknown:
                logger.warning("postgres_field_is_not_a_column", relation=relation, field=unknown[0])
                raise UnsafeSQLError(
                    f"{unknown[0]} is not a column of {relation} "
                    "(PostgreSQL would read it as a function of the whole row)"
                )

    async def close(self, conn: ConnHandle) -> None:
        """Dispose the SQLAlchemy engine and its connection pool."""
        engine: AsyncEngine = conn
        await engine.dispose()


class RedshiftAdapter(PostgresAdapter):
    """Direct-JDBC adapter for Amazon Redshift (native tables over asyncpg).

    Identical to PostgreSQL except the probe-skipping driver token and the
    sqlglot dialect (Redshift diverges from postgres on DATE_ADD, TRY_CAST, and
    type-name normalization — a postgres-target transpile against Redshift raises
    at execution time, hence the distinct dialect).
    """

    engine_type: ClassVar[str] = "REDSHIFT"
    sqlglot_dialect: ClassVar[str] = "redshift"
    # Lower-cases a name, a quoted one too, and compares bytes: so Redshift
    # Serverless does (case R1 of column-restriction-names.md). A provisioned cluster
    # is not verified, so the strict rule stays.
    identifier_comparison: ClassVar[IdentifierComparison] = IdentifierComparison.BY_COLLATION
    resolves_bare_names_by_search_path: ClassVar[bool] = True
    # Not run on Redshift: held to what PostgreSQL does.
    reads_a_cte_declared_later: ClassVar[bool] = True
    reads_a_cte_from_outside_a_branch: ClassVar[bool] = True

    def prepare_tree(self, tree: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
        """Write a string aggregate the way Redshift has it: ``LISTAGG(x, sep) WITHIN GROUP (ORDER BY y)``.

        The ``redshift`` writer puts the order inside the call (``LISTAGG(x ORDER
        BY y, sep)``), which Redshift refuses (``syntax error at or near
        "ORDER"``), and leaves ``array_join(array_agg(...), sep)`` as
        ``ARRAY_TO_STRING(ARRAY_AGG(...))``, which Redshift does not have for a
        column of values. Both are ``LISTAGG``.
        """
        # LISTAGG takes DISTINCT: ``array_agg(DISTINCT x)`` joined is ``LISTAGG(DISTINCT x, sep)``.
        tree = tree.transform(joined_collection_as_string_aggregate, distinct=True).transform(_listagg_within_group)
        # ``year(x)`` and its kin: EXTRACT (see :func:`_date_part_as_extract`).
        return tree.transform(_date_part_as_extract)

    async def run(
        self,
        conn: ConnHandle,
        sql: str,
        params: dict[str, Any] | None,
        timeout_seconds: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Run the statement; say what happened when the driver cannot read the result.

        Redshift returns an ``INTERVAL`` (the difference of two timestamps) in a
        form the PostgreSQL driver does not decode: the statement succeeds on the
        engine and reading its rows ends in an ``AssertionError`` without a
        message. Every other type observed on a real workgroup is read.
        """
        try:
            return await super().run(conn, sql, params, timeout_seconds, schema)
        except AssertionError as exc:
            raise ResultNotReadableError(
                "Redshift ran the statement, and a value of its result has a type this connection cannot read "
                "(an INTERVAL, the difference of two timestamps, is one). "
                "Cast that column to VARCHAR, or compute the difference with DATE_DIFF."
            ) from exc

    default_port: ClassVar[int] = 5439
    drivername: ClassVar[str] = _REDSHIFT_ASYNCPG_DRIVER
