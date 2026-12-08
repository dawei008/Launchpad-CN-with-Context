# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""MySQL adapter (SQLAlchemy + aiomysql).

MySQL speaks its own wire protocol (not PostgreSQL's), so it uses the pure-Python
async ``aiomysql`` driver rather than asyncpg. Key differences from the Postgres
adapter:

- No ``search_path`` — in MySQL the database IS the schema, so unqualified names
  resolve against the connection's default database (set from ``databaseName`` in
  the URL). ``schema`` is therefore ignored.
- Statement timeout is enforced with ``SET SESSION max_execution_time`` (MySQL
  5.7.8+; milliseconds; applies to read-only SELECTs — exactly our workload).
- ``LIMIT`` is the native row-limit idiom, as the ``mysql`` writer spells the cap.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar

import structlog
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlglot import exp

from ...tier2.identifier_rules import IdentifierComparison
from ..base import result_column_names, rows_by_column
from .base import (
    SSL_CONTEXT,
    ConnHandle,
    DBCredentials,
    EngineAdapter,
    joined_collection_as_string_aggregate,
    null_placed_in_framed_windows,
    send_as_it_is,
)

logger = structlog.get_logger(__name__)

_POOL_SIZE = 5
_POOL_TIMEOUT_S = 10
_POOL_RECYCLE_S = 300
# Bound the TCP+handshake so an unreachable host can't hang the connect forever.
_CONNECT_TIMEOUT_S = 10
# Grace added over the server-side timeout for the client-side wait_for deadline,
# so the server's own abort normally wins the race and the outer bound only catches
# a stalled socket read the server-side timeout can't cover.
_CLIENT_TIMEOUT_GRACE_S = 5


def _decimal_with_room(node: exp.Expression) -> exp.Expression:
    """Write a ``DECIMAL`` without a precision as ``DECIMAL(38, 0)``.

    MySQL reads it as ``DECIMAL(10, 0)`` and answers 9999999999 for every larger
    value, with a warning nobody sees: ``CAST(SUM(amount) AS DECIMAL)`` of 32
    billion comes back as that. No decimals either way, as MySQL and the
    statement's dialect (Trino, ``decimal(38,0)``) both read it; only the room.
    """
    if isinstance(node, exp.DataType) and node.is_type(exp.DataType.Type.DECIMAL) and not node.expressions:
        return exp.DataType.build("DECIMAL(38, 0)")
    return node


def _positions_by_their_items(tree: exp.Expression) -> exp.Expression:
    """Write ``ORDER BY 1`` as the item of the select list at that position, so the writer can place NULL for it.

    The item's alias when it has one (MySQL reads an alias anywhere in ORDER BY),
    else the column it is; an expression without an alias is copied, except under
    DISTINCT, where MySQL takes only what the select list holds. A star and the
    keys of a set operation are left as written. No table or column is added.
    """
    tree = tree.copy()
    for select in tree.find_all(exp.Select):
        order = select.args.get("order")
        if not isinstance(order, exp.Order):
            continue
        for ordered in order.expressions:
            key = ordered.this
            if not isinstance(ordered, exp.Ordered) or not isinstance(key, exp.Literal) or not key.is_int:
                continue
            position = int(key.this)
            if not 1 <= position <= len(select.expressions):
                continue
            item = select.expressions[position - 1]
            if isinstance(item, exp.Alias) and item.alias:
                ordered.set("this", exp.column(item.args["alias"].copy()))
            elif isinstance(item, exp.Column):
                if not isinstance(item.this, exp.Star):
                    ordered.set("this", item.copy())
            elif not isinstance(item, exp.Star) and select.args.get("distinct") is None:
                ordered.set("this", item.copy())
    return tree


class MySQLAdapter(EngineAdapter):
    """Direct-JDBC adapter for MySQL over SQLAlchemy + aiomysql."""

    engine_type: ClassVar[str] = "MYSQL"
    sqlglot_dialect: ClassVar[str] = "mysql"
    # Column names by the server's identifier collation, table names by the file system's rules.
    identifier_comparison: ClassVar[IdentifierComparison] = IdentifierComparison.BY_COLLATION
    resolves_bare_names_by_search_path: ClassVar[bool] = False
    # MySQL 8.4 reads the stored table in both places, with ``lower_case_table_names`` 0 and 1.
    reads_a_cte_declared_later: ClassVar[bool] = False
    reads_a_cte_from_outside_a_branch: ClassVar[bool] = False
    default_port: ClassVar[int] = 3306

    async def open_connection(self, creds: DBCredentials) -> ConnHandle:
        """Open a SQLAlchemy async engine (aiomysql) with TLS."""
        url = URL.create(
            "mysql+aiomysql",
            username=creds.username,
            password=creds.password,
            host=creds.host,
            port=creds.port,
            database=creds.database,
        )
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
            # aiomysql accepts an ssl.SSLContext directly; SSL_CONTEXT is
            # intentionally permissive (see base.build_ssl_context).
            #
            # connect_timeout bounds the TCP+handshake (see _CONNECT_TIMEOUT_S).
            connect_args={"ssl": SSL_CONTEXT, "connect_timeout": _CONNECT_TIMEOUT_S},
        )

    def prepare_tree(self, tree: exp.Expression) -> exp.Expression:
        """Write ``array_join(array_agg(...), sep)`` as ``GROUP_CONCAT``, and a position in ORDER BY as its item.

        MySQL has no array to join; its ``GROUP_CONCAT`` takes ``DISTINCT``, so
        ``array_agg(DISTINCT x)`` is one too (left alone it reaches MySQL as
        ``ARRAY_TO_STRING(GROUP_CONCAT(DISTINCT x), sep)``, a function MySQL does
        not have). And it sorts NULL first ascending, where the
        statement's dialect (Trino) and every other engine sort it last: the
        writer places NULL for a key that is a name, not for ``ORDER BY 1``
        (:func:`_positions_by_their_items`), nor inside a window with a frame
        (``base.null_placed_in_framed_windows``). A ``DECIMAL`` without a precision
        is given room for 38 digits (:func:`_decimal_with_room`).
        """
        tree = tree.transform(joined_collection_as_string_aggregate, distinct=True).transform(_decimal_with_room)
        return null_placed_in_framed_windows(_positions_by_their_items(tree))

    async def run(
        self,
        conn: ConnHandle,
        sql: str,
        params: dict[str, Any] | None,
        timeout_seconds: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Run SELECT with a SET SESSION max_execution_time timeout; no search_path.

        A client-side ``asyncio.wait_for`` deadline (server-side timeout + grace)
        wraps the transaction so a stalled socket read the server-side timeout
        can't cover — or a MariaDB where neither timeout var could be set — still
        frees the coroutine.
        """
        engine: AsyncEngine = conn
        timeout_ms = int(timeout_seconds) * 1000
        if not (1 <= timeout_ms <= 300_000):
            raise ValueError(f"timeout_ms out of range: {timeout_ms}")
        client_deadline = float(timeout_seconds) + _CLIENT_TIMEOUT_GRACE_S
        return await asyncio.wait_for(self._run_txn(engine, sql, params, timeout_ms), timeout=client_deadline)

    async def _run_txn(
        self,
        engine: AsyncEngine,
        sql: str,
        params: dict[str, Any] | None,
        timeout_ms: int,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        async with engine.begin() as db:
            # Per-statement server-side timeout (see _set_statement_timeout).
            if not await self._set_statement_timeout(db, timeout_ms):
                logger.warning("mysql_statement_timeout_unset", timeout_ms=timeout_ms)
            # No search_path: the URL's database is the active schema. Unqualified
            # names resolve there; fully-qualified `db.table` also works.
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
    async def _set_statement_timeout(db: Any, timeout_ms: int) -> bool:
        """Set a per-statement timeout, handling MySQL and MariaDB. Returns success.

        MySQL 5.7.8+: ``SET SESSION max_execution_time = <ms>``.
        MariaDB:      ``SET SESSION max_statement_time = <seconds>`` (float).
        """
        try:
            await db.execute(text(f"SET SESSION max_execution_time = {int(timeout_ms)}"))
            return True
        except SQLAlchemyError as exc:
            logger.debug("mysql_max_execution_time_unsupported_trying_maria", error=str(exc))
        try:
            # MariaDB expects seconds (float); convert from ms.
            await db.execute(text(f"SET SESSION max_statement_time = {timeout_ms / 1000.0}"))
            return True
        except SQLAlchemyError as exc:
            logger.warning("mysql_maria_statement_timeout_set_failed", error=str(exc))
            return False

    async def close(self, conn: ConnHandle) -> None:
        """Dispose the SQLAlchemy engine and its connection pool."""
        engine: AsyncEngine = conn
        await engine.dispose()
