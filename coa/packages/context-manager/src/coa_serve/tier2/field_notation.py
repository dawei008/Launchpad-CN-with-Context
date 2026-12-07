# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Names a PostgreSQL statement reads as fields of a stored table.

PostgreSQL runs ``c.f`` as ``f(c)`` when table ``c`` has no column ``f`` and a
function ``f`` accepts its row: ``c.record_out``, ``c.to_json``, ``c.array_agg``
and any user-defined function of the row type hand back every column. To the
parser, and to every check that reads the statement alone, ``c.f`` is a column
named ``f``. Whether it is one is known only to the database.

This module finds, in the text written for PostgreSQL, each name that is read
through a stored table (``c.f``, ``customers.f``, ``public.customers.f``,
``(c).f``), so that the PostgreSQL adapter can ask the catalog for the table's
real columns and refuse a name that is not among them. No list of function
names is involved.

Names are resolved the way PostgreSQL resolves them: the nearest enclosing
SELECT that declares the qualifier decides; an alias hides the table's own
name; a derived table or a CTE is not a stored table (a field of theirs is a
function of a row the statement built itself, from columns already named);
a derived table that is not LATERAL does not see the FROM items beside it.
An unquoted identifier is folded to lower case, a quoted one is kept.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from .table_qualifier import resolves_to_cte

_DIALECT = "postgres"


def _folded(identifier: exp.Expression | None) -> str:
    """An identifier as PostgreSQL compares it."""
    if not isinstance(identifier, exp.Identifier):
        return ""
    return identifier.this if identifier.args.get("quoted") else identifier.this.lower()


def _sources(select: exp.Select) -> list[exp.Expression]:
    """The FROM and JOIN items of one SELECT."""
    from_ = select.args.get("from_") or select.args.get("from")
    sources = [from_.this] if from_ is not None else []
    return sources + [join.this for join in select.args.get("joins") or []]


def _declared_name(source: exp.Expression) -> str:
    """The one name a FROM item is known by: its alias, else a table's own name."""
    alias = source.args.get("alias")
    if isinstance(alias, exp.TableAlias) and isinstance(alias.this, exp.Identifier):
        return _folded(alias.this)
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
        return _folded(source.this)
    return ""


def _stored_table(source: exp.Expression) -> exp.Table | None:
    """``source`` as a stored table, through any parentheses; None for a CTE, a derived table or a function."""
    body = source
    while isinstance(body, (exp.Subquery, exp.Paren)) and not isinstance(body.this, exp.Query):
        body = body.this
    if not isinstance(body, exp.Table) or not isinstance(body.this, exp.Identifier):
        return None
    return None if resolves_to_cte(body) else body


def _relation_text(table: exp.Table) -> str:
    """The table as ``to_regclass`` reads it: schema-qualified when written so, quotes kept."""
    parts = [table.args.get(part) for part in ("catalog", "db", "this")]
    return ".".join(part.sql(dialect=_DIALECT) for part in parts if isinstance(part, exp.Identifier))


def _bound_relation(
    node: exp.Expression, table: exp.Expression | None, *qualifiers: exp.Expression | None
) -> str | None:
    """The stored table that ``table`` (with its schema and database ``qualifiers``, if written) names from ``node``.

    Returned as ``to_regclass`` reads it, or None when the name is no stored
    table there: a CTE, a derived table, or a name no enclosing SELECT declares
    (PostgreSQL then rejects the statement itself).

    A bare name (``c.f``, ``customers.f``) is what the nearest enclosing SELECT
    declares under it: the FROM item, as that item is written.

    A name with a schema (``public.customers.f``) is bound by PostgreSQL to a
    FROM item that *is* that relation and has no alias, at any enclosing level
    and however the item is written: ``FROM customers`` is ``public.customers``
    when the search path says so. Whether it is cannot be told from the text,
    so an item without an alias that is written without a schema, or with the
    same one, counts; and the relation that is asked about is the one the
    reference names, which is the row PostgreSQL would hand to the function.
    """
    name = _folded(table)
    wanted = [_folded(qualifier) for qualifier in qualifiers]
    item: exp.Expression | None = None
    child: exp.Expression = node
    scope = node.parent
    while name and scope is not None:
        from_item = isinstance(child, (exp.From, exp.Join)) and item is child.this
        inside_derived_table = from_item and isinstance(item, exp.Subquery)
        inside_own_cte = isinstance(child, exp.With)
        if isinstance(scope, exp.Select) and not inside_derived_table and not inside_own_cte:
            for source in _sources(scope):
                stored = _stored_table(source)
                if not any(wanted):
                    if _declared_name(source) == name:
                        return _relation_text(stored) if stored is not None else None
                    continue
                if stored is None or source.args.get("alias") is not None or _folded(stored.this) != name:
                    continue
                written = [_folded(stored.args.get(part)) for part in ("db", "catalog")]
                if all(not w or not q or w == q for w, q in zip(written, wanted, strict=False)):
                    parts = [*reversed(qualifiers), table]
                    return ".".join(part.sql(dialect=_DIALECT) for part in parts if isinstance(part, exp.Identifier))
        item, child, scope = child, scope, scope.parent
    return None


def stored_table_fields(sql: str) -> dict[str, set[str]]:
    """Each stored table of ``sql`` that a name is read through, with those names.

    Keys are relation names as written for PostgreSQL (``customers``,
    ``public.customers``, ``"Customers"``); values are the names read as its
    fields, folded as PostgreSQL folds them. A statement that reads columns only
    by their bare names gives an empty result: PostgreSQL never runs a bare name
    as a function of a row.

    Raises:
        sqlglot.errors.SqlglotError: If ``sql`` cannot be read as PostgreSQL.
    """
    # Unquoted identifiers folded to lower case first, as PostgreSQL does: a CTE
    # declared as ``Monthly`` and read as ``monthly`` is then the same name to the
    # CTE rule (which compares names the strictest way any engine does).
    parsed = normalize_identifiers(sqlglot.parse_one(sql, read=_DIALECT), dialect=_DIALECT)
    fields: dict[str, set[str]] = {}

    def read(node: exp.Expression, name: exp.Expression | None, table: exp.Expression | None, *qualifiers) -> None:
        if not isinstance(name, exp.Identifier):
            return
        relation = _bound_relation(node, table, *qualifiers)
        if relation is not None:
            fields.setdefault(relation, set()).add(_folded(name))

    for column in parsed.find_all(exp.Column):
        if isinstance(column.this, exp.Star):
            continue
        read(column, column.this, column.args.get("table"), column.args.get("db"), column.args.get("catalog"))

    # ``(c).f`` and ``(c.*).f``: a field of the row itself.
    for dot in parsed.find_all(exp.Dot):
        base = dot.this
        while isinstance(base, exp.Paren):
            base = base.this
        if not isinstance(base, exp.Column):
            continue
        if isinstance(base.this, exp.Star):
            read(dot, dot.expression, base.args.get("table"), base.args.get("db"), base.args.get("catalog"))
        else:
            # ``(c).f``, ``(public.customers).f``, ``(db.public.customers).f``: the last part is the table.
            read(dot, dot.expression, base.this, base.args.get("table"), base.args.get("db"))
    return fields
