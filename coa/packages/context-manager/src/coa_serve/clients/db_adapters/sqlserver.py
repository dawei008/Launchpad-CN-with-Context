# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""SQL Server adapter (python-tds / pytds, pure-Python, run in a threadpool).

There is no maintained SQLAlchemy async driver for SQL Server that avoids a
native ODBC dependency, so this adapter uses ``python-tds`` (the same pure-Python
driver the discovery side uses) and runs its blocking calls in
``asyncio.to_thread``.

Connection model — CONNECT-PER-QUERY: pytds connections are synchronous and NOT
concurrency-safe. A shared cached connection could be closed by LRU eviction
while another coroutine is mid-query, and an ``asyncio.wait_for`` timeout cannot
cancel the OS thread, so a reused connection could interleave on a non-thread-safe
socket (TDS protocol corruption). Each ``run()`` therefore opens, executes and
closes a fresh connection in one ``asyncio.to_thread`` unit; the cached
``ConnHandle`` is just the resolved ``DBCredentials``.

Row-limit idiom is ``SELECT TOP N``: the ``tsql`` writer spells the cap that way when
the router writes the statement, capped on its tree, for this engine.

There is no ``search_path``: SQL Server looks a table name written without a
schema up in the login's default schema only (``dbo`` unless the login says
otherwise). Nothing here adds a schema. The router gives a name without one the
schema it is registered in, before the statement is authorized
(``CompositeQueryExecutor.schema_named``); a name that is registered in no schema
of the source arrives here as written and resolves, or fails, in the default schema.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, ClassVar

import structlog
from sqlglot import exp

from ...tier2.identifier_rules import IdentifierComparison
from ..base import result_column_names, rows_by_column
from . import reserved_words
from .base import (
    ConnHandle,
    DBCredentials,
    EngineAdapter,
    joined_collection_as_string_aggregate,
    null_placed_in_framed_windows,
)
from .reserved_words import reserved_words_quoted

logger = structlog.get_logger(__name__)


def _national_when_not_ascii(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Literal) and node.is_string and not str(node.this).isascii():
        return exp.National(this=node.this)
    return node


def _call(name: str, *arguments: exp.Expression) -> exp.Expression:
    return exp.Anonymous(this=name, expressions=list(arguments))


def _operand(node: exp.Expression) -> exp.Expression:
    """A copy of ``node`` that can stand as an operand: in parentheses unless it is a name, a constant or a call."""
    copy = node.copy()
    return (
        copy if isinstance(copy, (exp.Column, exp.Literal, exp.National, exp.Func, exp.Paren)) else exp.Paren(this=copy)
    )


# date_trunc units written with DATEADD / DATEDIFF from day 0 (1900-01-01), which every version has.
_TRUNCATED_TO_A_DATE = frozenset({"YEAR", "QUARTER", "MONTH", "DAY"})
_TRUNCATED_TO_A_TIME = frozenset({"HOUR", "MINUTE"})


def _truncation_for_every_version(node: exp.Expression) -> exp.Expression:
    """``date_trunc(unit, x)`` without ``DATETRUNC``, which only SQL Server 2022 and later have.

    * year, quarter, month, day: ``CAST(DATEADD(unit, DATEDIFF(unit, 0, x), 0) AS DATE)``;
    * week: the Monday of ``x``'s week, as Trino truncates (``DATETRUNC(WEEK, …)``
      follows the session's ``DATEFIRST`` instead). Day 0 is a Monday, so the days
      since it, modulo 7, are the days since Monday;
    * hour, minute: ``DATEADD(unit, DATEDIFF(unit, 0, x), 0)``.

    Any other unit, and a unit that is not a plain word, is left to the writer.
    """
    if not isinstance(node, (exp.TimestampTrunc, exp.DateTrunc)):
        return node
    unit_node = node.args.get("unit")
    unit = str(unit_node.name).upper() if isinstance(unit_node, (exp.Var, exp.Literal)) else ""
    value = node.this
    if not isinstance(value, exp.Expression):
        return node
    zero = exp.Literal.number(0)
    if unit in _TRUNCATED_TO_A_DATE or unit in _TRUNCATED_TO_A_TIME:
        whole = _call("DATEDIFF", exp.Var(this=unit), zero.copy(), value.copy())
        start = _call("DATEADD", exp.Var(this=unit), whole, zero.copy())
        return exp.Cast(this=start, to=exp.DataType.build("DATE")) if unit in _TRUNCATED_TO_A_DATE else start
    if unit == "WEEK":
        seven = exp.Literal.number(7)
        days = _call("DATEDIFF", exp.Var(this="DAY"), zero.copy(), value.copy())
        # ((days % 7) + 7) % 7: T-SQL's % keeps the sign of the dividend, and a date before 1900 has a negative count.
        since_monday = exp.Mod(
            this=exp.Paren(
                this=exp.Add(this=exp.Paren(this=exp.Mod(this=days, expression=seven.copy())), expression=seven.copy())
            ),
            expression=seven.copy(),
        )
        return _call(
            "DATEADD",
            exp.Var(this="DAY"),
            exp.Neg(this=exp.Paren(this=since_monday)),
            exp.Cast(this=value.copy(), to=exp.DataType.build("DATE")),
        )
    return node


# More arguments than this and the CASE below repeats them too often; such a call is left to the writer.
_MAX_COMPARED = 4


def _greatest_or_least_for_every_version(node: exp.Expression) -> exp.Expression:
    """``greatest(a, b, …)`` / ``least(…)`` as ``CASE``: ``GREATEST`` and ``LEAST`` came with SQL Server 2022.

    ``CASE WHEN a IS NULL OR b IS NULL THEN NULL WHEN a >= b THEN a ELSE b END``,
    nested for a third and fourth argument. NULL when any argument is NULL, as the
    statement's own dialect (Trino) has it; SQL Server's ``GREATEST`` would skip a
    NULL argument.
    """
    if not isinstance(node, (exp.Greatest, exp.Least)):
        return node
    arguments = [node.this, *node.expressions]
    if not 2 <= len(arguments) <= _MAX_COMPARED or not all(isinstance(a, exp.Expression) for a in arguments):
        return node
    keeps_first = exp.GTE if isinstance(node, exp.Greatest) else exp.LTE
    chosen = arguments[0]
    for other in arguments[1:]:
        either_is_null = exp.Or(
            this=exp.Is(this=_operand(chosen), expression=exp.Null()),
            expression=exp.Is(this=_operand(other), expression=exp.Null()),
        )
        chosen = exp.Case(
            ifs=[
                exp.If(this=either_is_null, true=exp.Null()),
                exp.If(this=keeps_first(this=_operand(chosen), expression=_operand(other)), true=_operand(chosen)),
            ],
            default=_operand(other),
        )
    return chosen


def _selected(select: exp.Select, position: int) -> exp.Expression | None:
    """The expression of the ``position``-th item of the select list (from 1), without its alias; None for a star."""
    if not 1 <= position <= len(select.expressions):
        return None
    item = select.expressions[position - 1]
    expression = item.this if isinstance(item, exp.Alias) else item
    if not isinstance(expression, exp.Expression) or _is_star(expression) or not _is_a_key(expression):
        return None
    return expression


def _is_a_key(expression: exp.Expression) -> bool:
    """Whether SQL Server takes ``expression`` as a key: it refuses a constant in ORDER BY and in GROUP BY."""
    return expression.find(exp.Column, exp.AggFunc, exp.Window, exp.Subquery) is not None


def _is_star(expression: exp.Expression) -> bool:
    """``*`` or ``t.*``: every column, which is no one key. ``COUNT(*)`` is not one of them."""
    return isinstance(expression, exp.Star) or (
        isinstance(expression, exp.Column) and isinstance(expression.this, exp.Star)
    )


def _keys_by_their_expressions(tree: exp.Expression) -> exp.Expression:
    """Write the keys SQL Server does not read, or reads another way, as the expression they stand for.

    * ``GROUP BY 1``: T-SQL has no grouping by position ("Each GROUP BY expression
      must contain at least one column that is not an outer reference"). The
      number becomes the expression of that item of the select list.
    * ``ORDER BY s`` where ``s`` is an alias of the select list, ascending. Trino
      sorts NULL last, SQL Server first, so the ``tsql`` writer puts ``CASE WHEN s
      IS NULL THEN 1 ELSE 0 END`` in front, and SQL Server does not read an alias
      inside an expression of ORDER BY ("Invalid column name 's'"). The key
      becomes the aliased expression, which is what the alias means there: a bare
      name in ORDER BY is the output column of that name before it is a column of
      a table, in Trino as in SQL Server, so an alias that shares a column's name
      is still the alias.

    * ``ORDER BY 1``: SQL Server reads the position, but the writer cannot place
      NULL for it, so NULL comes first ascending where every other engine puts it
      last. The number becomes the expression of that item, like the alias.
    * ``SELECT DISTINCT … ORDER BY``: see :func:`_distinct_as_group_by`.

    A constant is no key for SQL Server ("A constant expression was encountered in
    the ORDER BY list"): an alias or a position that stands for one is left as written.

    Only a name without a table in front, only an alias that one item of the list
    has, and only in a plain ``SELECT``: the keys of a set operation name its
    output columns and are left as written. Nothing here adds or removes a table
    or a column: both keys are replaced by expressions the statement already holds.
    """
    tree = tree.copy()
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if isinstance(group, exp.Group):
            for key in list(group.expressions):
                if isinstance(key, exp.Literal) and key.is_int:
                    expression = _selected(select, int(key.this))
                    if expression is not None:
                        key.replace(expression.copy())
        order = select.args.get("order")
        if not isinstance(order, exp.Order):
            continue
        named: dict[str, list[exp.Expression]] = {}
        for item in select.expressions:
            if isinstance(item, exp.Alias) and isinstance(item.this, exp.Expression) and item.alias:
                named.setdefault(item.alias.lower(), []).append(item.this)
        for ordered in order.expressions:
            key = ordered.this
            if not isinstance(ordered, exp.Ordered):
                continue
            if isinstance(key, exp.Literal) and key.is_int:
                expression = _selected(select, int(key.this))
                if expression is not None:
                    ordered.set("this", expression.copy())
                continue
            if not isinstance(key, exp.Column) or key.table:
                continue
            aliased = named.get(key.name.lower(), [])
            if len(aliased) == 1 and _is_a_key(aliased[0]):
                ordered.set("this", aliased[0].copy())
        _distinct_as_group_by(select, order)
    return tree


def _null_is_placed_by_an_expression(ordered: exp.Expression) -> bool:
    """Whether the ``tsql`` writer puts ``CASE WHEN key IS NULL …`` in front of this key.

    SQL Server sorts NULL first ascending and last descending. Any other place
    (Trino's NULL last ascending, an explicit ``NULLS FIRST`` descending) is
    written as an expression in front of the key.
    """
    return bool(ordered.args.get("desc")) == bool(ordered.args.get("nulls_first"))


def _distinct_as_group_by(select: exp.Select, order: exp.Order) -> None:
    """Write ``SELECT DISTINCT a, b … ORDER BY a`` as ``SELECT a, b … GROUP BY a, b ORDER BY a``.

    With DISTINCT, SQL Server takes only items of the select list as keys of
    ORDER BY, and the expression that places NULL is not one ("ORDER BY items must
    appear in the select list if SELECT DISTINCT is specified"). Grouping by every
    item of the list gives the same rows, one for each distinct combination, NULL
    equal to NULL in both, and under GROUP BY an expression over the grouped items
    is a key SQL Server takes.

    Only when a key needs that expression, and only where the two are the same
    statement: no GROUP BY or HAVING of its own, no star, and no aggregate, window
    function or subquery in the list. A constant in the list is not grouped by (SQL
    Server refuses one as a key, and it is the same in every row).
    """
    distinct = select.args.get("distinct")
    if not isinstance(distinct, exp.Distinct) or distinct.args.get("on") is not None:
        return
    if select.args.get("group") is not None or select.args.get("having") is not None:
        return
    if not any(_null_is_placed_by_an_expression(ordered) for ordered in order.expressions):
        return
    keys: list[exp.Expression] = []
    for item in select.expressions:
        expression = item.this if isinstance(item, exp.Alias) else item
        if not isinstance(expression, exp.Expression) or _is_star(expression):
            return
        if expression.find(exp.AggFunc, exp.Window, exp.Subquery, exp.Star) is not None:
            return
        if _is_a_key(expression):
            keys.append(expression.copy())
    if not keys:
        return
    select.set("distinct", None)
    select.set("group", exp.Group(expressions=keys))


# The longest NVARCHAR SQL Server takes with a number; longer is NVARCHAR(MAX).
_NVARCHAR_MAX_LENGTH = 4000


def _text_type_that_keeps_every_character(node: exp.Expression) -> exp.Expression:
    """Write the text type ``VARCHAR`` as ``NVARCHAR``, of the same length or without a limit.

    In the statement's dialect (Trino) ``VARCHAR`` holds any character and, without
    a length, any number of them. SQL Server's ``VARCHAR`` holds the characters of
    the database's code page (``CAST(status AS VARCHAR)`` answers ``???`` for
    ``已支付`` on the default collation) and, without a length in a conversion, 30
    of them: a longer value is cut, without an error. ``NVARCHAR(MAX)`` is what
    ``VARCHAR`` means; a length that is written is kept, up to the 4000 SQL Server
    takes. ``CHAR`` is left as written.
    """
    if not isinstance(node, exp.DataType) or not node.is_type(exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT):
        return node
    length = node.expressions[0].this if len(node.expressions) == 1 else None
    if isinstance(length, exp.Literal) and length.is_int and int(length.this) <= _NVARCHAR_MAX_LENGTH:
        return exp.DataType(
            this=exp.DataType.Type.NVARCHAR, expressions=[expression.copy() for expression in node.expressions]
        )
    return exp.DataType.build("NVARCHAR(MAX)", dialect="tsql")


_WHOLE_NUMBER = re.compile(r"\d+")


def _dates_as_sql_server_reads_them(node: exp.Expression) -> exp.Expression:
    """A date and an interval added or subtracted, and the current date, in forms T-SQL has.

    * ``d + INTERVAL '7' DAY``, ``d - INTERVAL '1' MONTH``: T-SQL has no interval
      constant, and the ``tsql`` writer leaves the statement's own (SQL Server:
      "Incorrect syntax near '7'"). It becomes ``DATEADD(DAY, 7, d)``, with the
      amount negated for a subtraction. Only an amount that is a whole number, as
      a constant: anything else is left as written, and the engine says so.
    * ``CURRENT_DATE`` is a date. The writer spells it ``GETDATE()``, which is the
      moment the statement runs, so ``order_date = current_date`` matches a row
      only at midnight and a question about today answers nothing. It becomes
      ``CAST(GETDATE() AS DATE)``.

    Nothing here adds a table or a column.
    """
    if isinstance(node, exp.CurrentDate):
        return exp.Cast(this=exp.CurrentTimestamp(), to=exp.DataType.build("DATE"))
    if not isinstance(node, (exp.Add, exp.Sub)):
        return node
    left, right = node.this, node.expression
    if isinstance(right, exp.Interval):
        moment, interval = left, right
    elif isinstance(node, exp.Add) and isinstance(left, exp.Interval):
        moment, interval = right, left
    else:
        return node
    amount, unit = interval.this, interval.args.get("unit")
    if (
        not isinstance(amount, exp.Literal)
        or not _WHOLE_NUMBER.fullmatch(str(amount.this))
        or not isinstance(unit, exp.Var)
    ):
        return node
    by = exp.Literal.number(int(amount.this) * (-1 if isinstance(node, exp.Sub) else 1))
    return exp.DateAdd(this=moment.copy(), expression=by, unit=unit.copy())


def _for_every_version(node: exp.Expression) -> exp.Expression:
    # ``array_join(array_agg(...), sep)`` is ``STRING_AGG``: SQL Server has no array to join.
    node = joined_collection_as_string_aggregate(node)
    node = _dates_as_sql_server_reads_them(node)
    return _greatest_or_least_for_every_version(_truncation_for_every_version(node))


# A function inside a rewritten function is rewritten on the next pass; statements nest a few deep at most.
_MAX_PASSES = 8


# Bounded connect/login timeout (seconds) so an unreachable SQL Server host can't
# hang the connect indefinitely and leak a threadpool worker.
_LOGIN_TIMEOUT_S = 15


class SqlServerAdapter(EngineAdapter):
    """Direct-JDBC adapter for Microsoft SQL Server over python-tds (connect-per-query)."""

    engine_type: ClassVar[str] = "SQLSERVER"
    sqlglot_dialect: ClassVar[str] = "tsql"
    # Every name by the database's collation.
    identifier_comparison: ClassVar[IdentifierComparison] = IdentifierComparison.BY_COLLATION
    resolves_bare_names_by_search_path: ClassVar[bool] = False
    # T-SQL has no RECURSIVE: written without it, a query before the declaration reads the stored table.
    reads_a_cte_declared_later: ClassVar[bool] = False
    # T-SQL has no WITH inside a query either: its writer moves a branch's WITH to the top of the
    # statement, and there the CTEs of the statement are in the branch's sight.
    reads_a_cte_from_outside_a_branch: ClassVar[bool] = True
    default_port: ClassVar[int] = 1433

    async def open_connection(self, creds: DBCredentials) -> ConnHandle:
        """Return the resolved credentials as the cached handle — NO live socket."""
        return creds

    async def run(
        self,
        conn: ConnHandle,
        sql: str,
        params: dict[str, Any] | None,
        timeout_seconds: int,
        schema: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Open a fresh pytds connection, run the SELECT, and close it — in one thread.

        The timeout is enforced driver-side and with an outer ``asyncio.wait_for``.
        Bind ``params`` are not supported (pytds uses ``%s`` paramstyle); the serve
        layer passes fully-materialized SQL, so non-empty ``params`` is rejected.
        """
        if params:
            raise ValueError(
                "SqlServerAdapter does not support bind params (pytds paramstyle differs); pass literal SQL"
            )
        creds: DBCredentials = conn

        def _connect_execute() -> tuple[list[dict[str, Any]], list[str]]:
            import pytds  # noqa: PLC0415

            # TLS: pytds encrypts the LOGIN handshake but leaves the DATA stream
            # plaintext unless the server requires encryption or a ``cafile`` is
            # supplied. No ``cafile`` is passed: pytds only offers full-stream TLS with
            # CA/hostname verification, and managed SQL Server certs commonly don't
            # chain to the container trust store (see base.build_ssl_context). The
            # boundary is credentials + VPC/SG isolation.
            # timeout = per-query server-side abort; login_timeout bounds connect.
            connection = pytds.connect(
                server=creds.host,
                port=creds.port,
                database=creds.database,
                user=creds.username,
                password=creds.password,
                autocommit=True,
                login_timeout=_LOGIN_TIMEOUT_S,
                timeout=int(timeout_seconds),
            )
            try:
                cur = connection.cursor()
                try:
                    cur.execute(sql)
                    # SQL Server names an expression without an alias "": two of them
                    # would be one key of the row (``result_column_names``).
                    columns = result_column_names(d[0] for d in cur.description) if cur.description else []
                    rows = rows_by_column(columns, cur.fetchall()) if columns else []
                    return rows, columns
                finally:
                    cur.close()
            finally:
                connection.close()

        # Outer bound: connect + query + close together. Grace over the driver
        # timeout + login timeout so the driver's own aborts normally win the race.
        outer_timeout = float(timeout_seconds) + _LOGIN_TIMEOUT_S + 5
        return await asyncio.wait_for(asyncio.to_thread(_connect_execute), timeout=outer_timeout)

    async def close(self, conn: ConnHandle) -> None:
        """No-op — connections are opened and closed per-query inside ``run()``."""
        return None

    def prepare_tree(self, tree: exp.Expression) -> exp.Expression:
        """Spell every string constant that holds a non-ASCII character as a national one (``N'…'``).

        SQL Server converts a constant written without the ``N`` prefix to the code
        page of the database's default collation, and a character that page does
        not have becomes ``?``. A database created with the server default
        (``SQL_Latin1_General_CP1_CI_AS``, code page 1252, also the default of RDS
        for SQL Server) reads ``'已支付'`` as ``'???'``: the comparison with an
        ``NVARCHAR`` column matches no row and the statement returns zero rows or
        a NULL total without an error. ``N'已支付'`` is a Unicode constant in every
        database. A constant of ASCII characters only is left as written: it reads
        the same either way, and a ``VARCHAR`` column compared with it keeps its
        index. A constant that already is a national one stays one.

        Before that, two functions the ``tsql`` writer would spell with a name
        that only SQL Server 2022 and later have are written out in a form every
        version runs: ``date_trunc`` (``DATETRUNC``, see
        :func:`_truncation_for_every_version`) and ``greatest`` / ``least`` (see
        :func:`_greatest_or_least_for_every_version`). The source record does not
        say which version the server is, and 2017 and 2019 are in use.

        First of all, a key SQL Server does not read, or reads another way, is
        written as the expression it stands for: a position in ``GROUP BY``, an
        alias and a position in ``ORDER BY`` (:func:`_keys_by_their_expressions`).
        NULL is placed in the order of a window with a frame, where the writer
        does not (``base.null_placed_in_framed_windows``). And the text type
        ``VARCHAR`` is written as ``NVARCHAR``
        (:func:`_text_type_that_keeps_every_character`).
        """
        tree = null_placed_in_framed_windows(_keys_by_their_expressions(tree))
        for _ in range(_MAX_PASSES):
            before = tree
            tree = tree.transform(_for_every_version)
            if tree == before:
                break
        tree = tree.transform(_text_type_that_keeps_every_character).transform(_national_when_not_ascii)
        # Last, so that every name is in the tree: a name that is a reserved word of T-SQL, in brackets.
        # The ``tsql`` writer knows no such words, and ``AS top`` is a syntax error.
        return reserved_words_quoted(tree, reserved_words.SQL_SERVER)
