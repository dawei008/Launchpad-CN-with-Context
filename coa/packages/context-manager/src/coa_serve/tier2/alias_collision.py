# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Repair of a statement Trino rejects: a table alias that is also an output column of the same query.

Ontop emits two independent alias families into one query: ``V1``, ``V2`` for
tables and ``v0``, ``v1`` for computed projections, and an SQL writer can pick
the same name twice just as well (``SELECT o.region, SUM(o.total) AS o FROM
orders o ...``). When the names meet - a table aliased ``V1`` alongside a
projection aliased ``v1`` - Trino fails the query with::

    TYPE_MISMATCH: Expression V1 is not of type ROW

because ``ORDER BY`` resolves output columns *before* FROM-clause aliases, so
``V1."total_amount"`` is read as dereferencing the ``v1`` output column (a
scalar) rather than the table. ``SELECT`` and ``WHERE`` are unaffected - output
columns are not in scope there - which is why the same alias works in every
clause except the one that sorts.

Quoting cannot fix this. Trino folds identifiers to lower case whether or not
they are quoted, so ``"V1"`` and ``"v1"`` stay the same name, and the quoted
form fails identically. Renaming the table alias
is the repair that holds, and it is invisible outside the query because the
alias is local to it.

The repair changes the statement, so it is made where a statement is
authorized: :meth:`SQLFirewall.evaluate` makes it on a statement that passed
every check as written, checks the repaired text again, and hands that text back
as ``authorized_sql``, which is what every path (Tier 1 metric SQL, NL to SQL,
the SQL agent, Ontop) executes. Made after authorization, in an executor, it
could move a column to another relation than the one that was authorized.

What is repaired is kept narrow, so that a statement keeps its meaning:

- only a table alias (``FROM orders V1``) that is an output column of the SELECT
  whose FROM declares it and qualifies a sort key of that SELECT's ORDER BY;
- only when no other relation in the statement is declared under that name
  (another table, a derived table, a CTE): a column written with the alias could
  belong to that one;
- not when the name is also used bare (``SELECT c FROM customers c``, a
  whole-row reference where the engine has them): renaming the alias would turn
  it into a column. A sort key of that SELECT that is the bare name and nothing
  else (``ORDER BY o DESC, o.region``) is not such a use: every engine reads it
  as the output column, so it is left as written and the alias is renamed;
- not when the name is also a schema or catalog a table is read from
  (``JOIN v1.tbl``): ``v1.tbl.col`` is a column of that table;
- only columns that can see the table are requalified. A derived table beside it
  and a CTE body cannot, and ``V1.x`` there is something else.

A statement outside these limits is left as written and fails on Trino.
One reading is taken on trust: ``ORDER BY V1.city`` is taken to mean the
table's column, as the writer of ``FROM people V1`` meant it, and not field
``city`` of an output column ``v1`` that happens to be a row.
"""

from __future__ import annotations

from collections import Counter

import sqlglot

_QUALIFIER_PARTS = ("catalog", "db", "table")


def _head_part(column: sqlglot.exp.Column) -> str | None:
    """The arg holding the first part of a dotted column name (``V1`` in ``V1.pii.ssn``); None for a bare name."""
    return next((part for part in _QUALIFIER_PARTS if column.args.get(part) is not None), None)


def _sees(column: sqlglot.exp.Column, select: sqlglot.exp.Select) -> bool:
    """Whether ``column`` can refer to a FROM item of ``select``.

    It can from anywhere inside ``select``, correlated subqueries included, except
    from a non-LATERAL derived table in its FROM clause and from the body of one of
    its own CTEs.
    """
    item: sqlglot.exp.Expression | None = None
    child: sqlglot.exp.Expression = column
    scope = column.parent
    while scope is not None:
        if scope is select:
            derived_table = (
                isinstance(child, (sqlglot.exp.From, sqlglot.exp.Join))
                and item is child.this
                and isinstance(item, sqlglot.exp.Subquery)
            )
            return not derived_table and not isinstance(child, sqlglot.exp.With)
        item, child, scope = child, scope, scope.parent
    return False


def _colliding_tables(tree: sqlglot.exp.Expression) -> list[tuple[sqlglot.exp.Table, sqlglot.exp.Select]]:
    """The aliased tables of ``tree`` to rename, each with the SELECT that declares it (see the module docstring)."""
    # Every name a relation is declared under, folded the way Trino folds them:
    # aliases of tables, derived tables, UNNEST and VALUES, CTE names, and the own
    # names of tables that carry no alias (an alias hides the own name).
    declared = Counter(alias.name.lower() for alias in tree.find_all(sqlglot.exp.TableAlias) if alias.name)
    declared.update(t.name.lower() for t in tree.find_all(sqlglot.exp.Table) if t.name and not t.alias)
    # Other things the name can stand for, which a rename would change: a bare column or
    # whole-row reference, and the schema or catalog of a table.
    bare_uses = Counter(c.name.lower() for c in tree.find_all(sqlglot.exp.Column) if _head_part(c) is None)
    schemas = {part.lower() for t in tree.find_all(sqlglot.exp.Table) for part in (t.db, t.catalog) if part}

    found = []
    for select in tree.find_all(sqlglot.exp.Select):
        order = select.args.get("order")
        if order is None:
            continue
        outputs = {name.lower() for projection in select.expressions if (name := projection.alias_or_name)}
        sort_qualifiers = {
            column.args[part].name.lower()
            for column in order.find_all(sqlglot.exp.Column)
            if (part := _head_part(column)) is not None
        }
        # A sort key that is one bare name is the output column of that name, on every
        # engine; inside a sort expression PostgreSQL reads the table's row instead.
        output_sort_keys = Counter(
            key.this.name.lower()
            for key in order.expressions
            if isinstance(key.this, sqlglot.exp.Column) and _head_part(key.this) is None
        )
        # sqlglot renamed "from" to "from_"; read both under the >=25 floor.
        from_ = select.args.get("from_") or select.args.get("from")
        sources = ([from_.this] if from_ is not None else []) + [join.this for join in select.args.get("joins") or []]
        for source in sources:
            alias = source.alias.lower() if isinstance(source, sqlglot.exp.Table) else ""
            if (
                alias in outputs & sort_qualifiers
                and declared[alias] == 1
                and bare_uses[alias] == output_sort_keys[alias]
                and alias not in schemas
            ):
                found.append((source, select))
    return found


def disambiguate_table_aliases(parsed: sqlglot.exp.Expression, dialect: str) -> str | None:
    """``parsed`` with each colliding table alias renamed, written in ``dialect``; None when none collides.

    ``parsed`` is not changed.
    """
    if not _colliding_tables(parsed):
        return None
    tree = parsed.copy()
    # The new alias is no name the statement already uses for anything.
    taken = {identifier.name.lower() for identifier in tree.find_all(sqlglot.exp.Identifier)}
    for table, select in _colliding_tables(tree):
        old = table.alias
        candidate = f"{old}_t"
        suffix = 0
        while candidate.lower() in taken:
            suffix += 1
            candidate = f"{old}_t{suffix}"
        taken.add(candidate.lower())
        # The alias node is kept, so a column list on it (``AS V1(a, b)``) survives.
        table.args["alias"].set("this", sqlglot.exp.to_identifier(candidate))
        # Matching is case-insensitive because the collision itself is: the
        # qualifier may be spelled ``V1`` while the projection spells it ``v1``.
        for column in tree.find_all(sqlglot.exp.Column):
            part = _head_part(column)
            if part is not None and column.args[part].name.lower() == old.lower() and _sees(column, select):
                column.set(part, sqlglot.exp.to_identifier(candidate))
    return tree.sql(dialect=dialect)
