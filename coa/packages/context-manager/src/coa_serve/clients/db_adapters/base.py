# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Per-engine database adapters for the direct-JDBC serve path.

The direct-JDBC executor (``clients/source_db.py``) delegates every
engine-specific decision to an :class:`EngineAdapter`. Each supported engine has
exactly one adapter that co-locates:

- the connection transport (SQLAlchemy async engine for wire-protocol drivers,
  or a synchronous driver wrapped in ``asyncio.to_thread`` — e.g. python-tds for
  SQL Server),
- the sqlglot dialect used to parse/transpile SQL for that engine,
- the per-transaction session settings (statement timeout, search_path, ...),
- the row-limit injection idiom (``LIMIT`` vs ``TOP``).

The executor holds NO engine ``if`` branches: it resolves ONE adapter via
:func:`get_adapter` and calls the abstract methods. Adding a new engine is a new
adapter subclass plus one registry entry — no executor edit.

``ConnHandle`` is the opaque connection object an adapter caches and later runs
queries against; its concrete type is private to each adapter (a SQLAlchemy
``AsyncEngine`` for the asyncpg/aiomysql adapters, a connection factory for the
python-tds adapter). The executor treats it as opaque.
"""

from __future__ import annotations

import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

import sqlglot
import sqlglot.errors
import structlog

from ...tier2.identifier_rules import IdentifierComparison


async def send_as_it_is(db: Any, sql: str) -> Any:
    r"""Hand ``sql`` to the database driver exactly as it is, and return the result.

    The SQL toolkit's ``text()`` reads a statement for bind parameters: ``:name``
    is a parameter wherever it stands (inside a constant too, so ``'{"k":1}'``
    fails for want of a value), and ``\:`` is written as ``:``, in a quoted name
    as well. A statement was judged as a text, and for a caller with a column
    restriction ``"pii\:ssn"`` is another name than ``"pii:ssn"``. So a statement
    without bind parameters goes to the driver's cursor as its own argument, with
    no parameter list (``no_parameters``: the drivers apply their ``%``
    formatting only when there is one).
    """
    connection = await db.execution_options(no_parameters=True)
    return await connection.exec_driver_sql(sql)


logger = structlog.get_logger(__name__)

# Opaque connection handle. Each adapter defines its own concrete type; the
# executor only ever passes it back to the SAME adapter's methods.
ConnHandle = Any


@dataclass(frozen=True)
class DBCredentials:
    """Resolved connection credentials + metadata for a source database."""

    username: str
    password: str
    host: str
    port: int
    database: str
    # Comma-separated search-path schema list. Defaults to "public" for parity with
    # the PostgreSQL/Redshift path (the only engines that consume it); MySQL/SQL
    # Server adapters ignore it. The real credential path always sets it explicitly
    # via _resolve_search_path.
    schema: str = "public"
    # Source engine ("POSTGRESQL"/"REDSHIFT"/"MYSQL"/"SQLSERVER"/...). Selects the
    # adapter and therefore the driver/dialect/session behavior.
    engine_type: str = "POSTGRESQL"


def build_ssl_context() -> ssl.SSLContext:
    """Permissive TLS context for source-DB connections.

    Redshift enforces TLS (``require_ssl=true`` by default), managed PostgreSQL
    (RDS/Aurora) accepts it, and managed MySQL (RDS) commonly requires it too, so
    the direct-JDBC executor must offer SSL or a require_ssl source refuses the
    plaintext connection.

    NOTE: this is intentionally MORE permissive than a fully-verifying context —
    it DISABLES hostname and certificate-chain verification because source
    endpoints (Redshift Serverless, RDS) commonly present certificates that don't
    chain to the container's default trust store; full verification would fail the
    handshake. The security boundary is the authenticated DB credentials + the
    VPC/SG network path, not TLS peer-identity pinning; this gives transport
    encryption in transit, not mutual auth. (A future hardening step could load
    the AWS RDS/Redshift CA bundle and re-enable verification.)
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# Built once at import — a single shared context is safe across connections/engines.
SSL_CONTEXT = build_ssl_context()


class ResultNotReadableError(RuntimeError):
    """The engine ran the statement and the driver could not read a value of the result.

    Raised in place of the driver's own failure where that failure says nothing
    (an ``AssertionError`` without a message): its type name is what the asker is
    shown, and its text is what a steward reads in the failed step.
    """


def joined_collection_as_string_aggregate(
    node: sqlglot.exp.Expression, *, distinct: bool = False
) -> sqlglot.exp.Expression:
    """``array_join(array_agg(x [ORDER BY y]), sep)`` as the string aggregate it is (``listagg``).

    Trino has no string aggregate of its own name that every writer knows, so a
    statement often collects the values into an array and joins it. The writers
    of the engines without arrays leave that as it is (``ARRAY_TO_STRING(
    GROUP_CONCAT(...))`` for MySQL, ``STRING_AGG(ARRAY_AGG(...))`` for SQL Server,
    ``ARRAY_AGG`` for Redshift), which none of them runs. As a ``GroupConcat``
    node each writer spells it its own way. Both forms skip a NULL value.

    Left as it is: a replacement for NULL values (the third argument), and
    ``array_agg(DISTINCT x)`` unless ``distinct`` says the engine's string
    aggregate has ``DISTINCT`` (MySQL's ``GROUP_CONCAT`` and Redshift's
    ``LISTAGG`` do, SQL Server's ``STRING_AGG`` does not). With an order,
    ``array_agg(DISTINCT x ORDER BY x)``, the ``DISTINCT`` is carried along
    either way.
    """
    exp = sqlglot.exp
    if not isinstance(node, exp.ArrayToString) or node.args.get("null") is not None:
        return node
    collected, separator = node.this, node.expression
    if not isinstance(collected, exp.ArrayAgg) or not isinstance(separator, exp.Expression):
        return node
    values = collected.this
    if not isinstance(values, exp.Expression) or (isinstance(values, exp.Distinct) and not distinct):
        return node
    if any(value is not None for key, value in collected.args.items() if key != "this"):
        return node
    return exp.GroupConcat(this=values.copy(), separator=separator.copy())


def null_placed_in_framed_windows(tree: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
    """Place NULL in the order of a window that has a frame, for an engine that sorts NULL first ascending.

    The statement's dialect (Trino) sorts NULL last in both directions; MySQL and
    SQL Server sort it first ascending and last descending, and have no ``NULLS
    LAST``. Their writers put ``CASE WHEN key IS NULL THEN 1 ELSE 0 END`` in front
    of a key of ``ORDER BY``, but not inside a window with a frame (``SUM(x) OVER
    (ORDER BY d ROWS BETWEEN ...)``): there they say they cannot, and would leave
    NULL where the engine puts it, so a running total would start with the rows whose
    key is NULL. The same expression is put in front of the key here. Rows that
    are peers stay peers (the expression is a function of the key), so a ``RANGE``
    frame of whole peer groups reads the same; a ``RANGE`` frame with an offset
    takes one key only and is left to the writer, which refuses it.

    A copy is returned. No table or column is added: the expression holds the key.
    """
    exp = sqlglot.exp
    tree = tree.copy()
    for window in tree.find_all(exp.Window):
        spec, order = window.args.get("spec"), window.args.get("order")
        if not isinstance(spec, exp.WindowSpec) or not isinstance(order, exp.Order):
            continue
        offsets = [side for side in (spec.args.get("start"), spec.args.get("end")) if isinstance(side, exp.Expression)]
        if str(spec.args.get("kind") or "").upper() == "RANGE" and offsets:
            continue
        keys: list[sqlglot.exp.Expression] = []
        for ordered in order.expressions:
            descending = isinstance(ordered, exp.Ordered) and bool(ordered.args.get("desc"))
            first = isinstance(ordered, exp.Ordered) and bool(ordered.args.get("nulls_first"))
            # The engine's own place for NULL: first ascending, last descending.
            if isinstance(ordered, exp.Ordered) and descending == first and not isinstance(ordered.this, exp.Literal):
                is_null = exp.Is(this=ordered.this.copy(), expression=exp.Null())
                placing = exp.Case(
                    ifs=[exp.If(this=is_null, true=exp.Literal.number(1))], default=exp.Literal.number(0)
                )
                # Ascending puts the rows with a key first; descending puts NULL first. Never NULL itself.
                keys.append(exp.Ordered(this=placing, desc=first, nulls_first=not first))
                ordered.set("nulls_first", not descending)
            keys.append(ordered)
        order.set("expressions", keys)
    return tree


class EngineAdapter(ABC):
    """Base class for per-engine direct-JDBC behavior.

    Subclasses set the three class vars and implement connection + query
    execution. The rows of a statement are capped on its tree before it is
    written for the engine (``tier2/engine_text.py``), so the writer of
    :attr:`sqlglot_dialect` spells the cap the engine's way (``LIMIT``, or
    ``TOP`` for SQL Server); no adapter reads a written text to cap it.
    """

    #: Canonical engine token as stored in the source configuration blob
    #: (matches DIRECT_QUERY_ENGINES / the sources connector registry).
    engine_type: ClassVar[str]
    #: sqlglot dialect used to (a) transpile Trino->engine in the composite
    #: executor and (b) parse the already-transpiled SQL for firewall + limit.
    sqlglot_dialect: ClassVar[str]
    #: Default TCP port when the source config omits one.
    default_port: ClassVar[int]
    #: How the engine decides that two names are one column or table
    #: (``tier2/identifier_rules.py``). Each adapter states it in its own class,
    #: also one that inherits its driver from another engine's adapter: the
    #: firewall judges a ``columnDenylist`` by the strictest engine a statement
    #: can reach, and an engine nobody looked at must not pass as a lenient one.
    identifier_comparison: ClassVar[IdentifierComparison]
    #: Whether a table name written without a schema is looked up in the schemas
    #: this adapter sets for the session (PostgreSQL and Redshift ``search_path``).
    #: Where it is not, the engine looks only in one place of its own (MySQL: the
    #: connection's database; SQL Server: the login's default schema). Either way
    #: the router gives such a name the schema it is registered in before the
    #: statement is authorized (``CompositeQueryExecutor.schema_named``): always
    #: where the engine looks in one place, and where it follows a search path
    #: when that path holds more than one schema (there the first relation of
    #: the name would be read, and a name that cannot be given a schema is refused).
    resolves_bare_names_by_search_path: ClassVar[bool]
    #: Where this engine, handed a statement as the writer of :attr:`sqlglot_dialect`
    #: writes it, looks for the CTE a bare table name stands for, beyond where every
    #: engine looks (``tier2/table_qualifier.py``, ``may_read_a_cte``). The router
    #: gives a bare name its registered schema only where the engine reads a stored
    #: table: a name this engine may read as a CTE gets none
    #: (``CompositeQueryExecutor.schema_named``). Each adapter states both in its own
    #: class, from a run on the engine; an engine nobody ran states True, which
    #: refuses more.
    #:
    #: Among the CTEs declared after the query that reads the name, under
    #: ``WITH RECURSIVE``.
    reads_a_cte_declared_later: ClassVar[bool]
    #: Outside a branch of a set operation that has a ``WITH`` of its own.
    reads_a_cte_from_outside_a_branch: ClassVar[bool]

    @abstractmethod
    async def open_connection(self, creds: DBCredentials) -> ConnHandle:
        """Create and return a cacheable connection handle for the source.

        Called once per (namespace, data_source) cache key. Whatever is returned
        is later passed back to :meth:`run` and :meth:`close`.
        """
        raise NotImplementedError

    @abstractmethod
    async def run(
        self,
        conn: ConnHandle,
        sql: str,
        params: dict[str, Any] | None,
        timeout_seconds: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Execute read-only SQL and return ``(rows, columns)``.

        The adapter is responsible for applying engine-appropriate session
        settings (statement timeout, search_path) inside this call.
        """
        raise NotImplementedError

    @abstractmethod
    async def close(self, conn: ConnHandle) -> None:
        """Dispose the connection handle and release resources."""
        raise NotImplementedError

    def prepare_tree(self, tree: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
        """The authorized statement's tree as this engine must be sent it, before it is written in the dialect.

        The router parses the authorized statement, hands the tree here, and
        writes what comes back in :attr:`sqlglot_dialect`. For what the writer of
        that dialect does not do by itself and the engine needs to read the
        statement as it was meant (how a constant is spelled, a function the
        engine's older versions lack). It must not change which tables or columns
        the statement reads. The written text is checked like every other:
        constants stay constants, and the firewall's safety checks read it in the
        engine's dialect. Default: nothing to change.
        """
        return tree
