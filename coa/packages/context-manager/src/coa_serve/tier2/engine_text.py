# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The text an engine is handed is written once, from the judged tree, and checked where it is written.

A statement is judged as a tree (Trino's reading of its text). Read and written
several times on the way to an engine (in the engine's dialect, to cap the rows,
to judge it again), it can lose or gain something each time, and a check after
each step looks at a text that is not always the one that runs: a constant that
becomes a second ``SELECT``, a ``DISTINCT`` the engine's reader drops when the
row cap reads the text again, a name of the text that the tree does not hold.

So there is one writing. :func:`write_for_engine` takes the judged tree, lets
the engine's adapter prepare it, caps the rows on the tree, and writes the text
once. Nothing reads that text to change it afterwards: it is the text the driver
is handed, and the tree it was written from is the statement that was judged.
Around that one writing stand the checks, each of which asks one question of the
same text:

* nothing more than the tree: a constant is still a constant
  (``written_statement``);
* nothing less than was asked: every ``DISTINCT``, ``ORDER BY`` and array sort
  of the judged statement is in the text, and still in it when the engine's
  dialect reads the text back (``written_meaning``). A writer that drops one, or
  writes what its own reader does not keep, is how a statement runs and answers
  with duplicates. And what the writer itself says it has no form for (it would
  leave the part out) is not written at all (:func:`writing_options`);
* for a caller whose grant restricts tables or columns (``judged``): each CTE
  is written under a name no stored table has
  (:func:`with_cte_names_of_their_own`); the text
  holds no comment, no bare word that is not a name of the tree, and no
  ``SELECT`` that is not a query of the tree (:func:`more_than_the_tree`). The
  grant is judged on that tree, which is the tree the text was written from
  (``judged_statement``, ``SQLFirewall.judge_for_engine``); the text is never
  read to learn what it reads.

A text that fails is not handed to the engine (``sqlglot.errors.UnsupportedError``;
``UnsafeSQLError`` for a constant). The router answers by sending the statement
to Athena, which is written the same way for a restricted caller and runs the
caller's own text for anyone else.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

import sqlglot
import sqlglot.errors
from sqlglot import ErrorLevel, exp
from sqlglot.tokens import TokenType

from .judged_statement import RECOGNIZED_UNITS as _UNITS_OF_TIME
from .table_qualifier import bound_cte, read_two_ways
from .written_meaning import asked_of, ensure_meaning_is_kept
from .written_statement import ensure_constants_stay_constants

# The words the writer puts between the parts of a statement that the reader takes
# for a name wherever one may stand (it has no keyword for them): ``NULLS LAST``,
# ``CURRENT ROW``, ``WITHIN GROUP``, ``AT TIME ZONE``. In a written text every
# other bare word is a name of its tree, or a unit (:func:`stray_word`).
_WORDS_BETWEEN_PARTS = frozenset(
    {
        "current", "row", "preceding", "following", "unbounded", "of", "nulls", "first", "last", "next", "only",
        "ties", "within", "name", "approximate", "at", "zone",
    }
)  # fmt: skip

#: How a statement is written for an engine, and how for a caller whose grant is judged on it.
#: ``unsupported_level``: a dialect's writer that has no form for a part of the tree says so and leaves
#: the part out (MySQL has no ``AT TIME ZONE``, T-SQL no ``split_part``). Left at its default the statement
#: runs without that part; raised, the statement is one that cannot be written for that engine.
_AS_BEFORE: dict[str, Any] = {"identify": False, "unsupported_level": ErrorLevel.RAISE}
_JUDGED: dict[str, Any] = {"identify": False, "comments": False, "unsupported_level": ErrorLevel.RAISE}


def writing_options(*, judged: bool) -> dict[str, Any]:
    """The writer's options for a text an engine is handed; without comments when the grant is judged on its tree."""
    return dict(_JUDGED if judged else _AS_BEFORE)


def with_row_cap(tree: exp.Expression, max_rows: int) -> exp.Expression:
    """``tree`` with the rows of its outermost query capped at ``max_rows``, changed in place and returned.

    Only the root's own limit: a limit inside a subquery is part of the
    statement's meaning and is left alone. A root without a limit gets one; a
    limit that is no plain integer, or above the cap, becomes the cap; a lower
    one stays.

    Raises:
        sqlglot.errors.UnsupportedError: The root is no query that takes a limit.
    """
    if "limit" not in tree.arg_types:
        raise sqlglot.errors.UnsupportedError("the statement's outermost part takes no row cap")
    cap = exp.Literal.number(int(max_rows))
    limit = tree.args.get("limit")
    if limit is None:
        tree.set("limit", exp.Limit(expression=cap))
        return tree
    key = "count" if isinstance(limit, exp.Fetch) else "expression"
    existing = limit.args.get(key)
    if isinstance(existing, exp.Literal) and existing.is_int and int(existing.this) <= max_rows:
        return tree
    limit.set(key, cap)
    return tree


def with_cte_names_of_their_own(tree: exp.Expression) -> exp.Expression:
    """``tree`` with each CTE under a name no stored table has, changed in place and returned.

    A bare table name that a ``WITH`` of the statement declares is not checked
    against the grant: it reads the CTE. Whether an engine binds the name to the
    CTE at a given place is that engine's scope rule, and they differ (MySQL
    reads the stored table in an operand of a set operation that has a ``WITH``
    of its own). The firewall's rule (``table_qualifier.bound_cte``) lists the
    differences found; this makes the rest harmless. Every CTE is renamed
    (``_coa_cte_<n>_<stamp>``), and so is each reference the rule binds to it,
    which keeps its old name as its alias so that ``payroll.id`` still reads.
    Where an engine does not bind such a reference to the CTE it finds no table
    of that name, and fails; it cannot read the stored table the CTE was named
    like.

    Raises:
        sqlglot.errors.UnsupportedError: A reference is a CTE on one engine and
            a stored table on another, or one CTE on one engine and another CTE
            on another. Renamed by the strict rule, the engines that bound it
            otherwise would read the stored table, or the other CTE, which is
            another statement than was asked.
    """
    ctes = [
        cte
        for cte in tree.find_all(exp.CTE)
        if isinstance(cte.args.get("alias"), exp.TableAlias) and isinstance(cte.args["alias"].this, exp.Identifier)
    ]
    if not ctes:
        return tree
    references: list[tuple[exp.Table, exp.CTE]] = []
    for table in tree.find_all(exp.Table):
        if read_two_ways(table) is not None:
            raise sqlglot.errors.UnsupportedError(
                "a table name of the statement is a common table expression on one engine and a stored table, "
                "or another common table expression, on another"
            )
        cte = bound_cte(table)
        if cte is not None:
            references.append((table, cte))
    taken = {str(node.this).lower() for node in tree.find_all(exp.Identifier)}
    # Of the statement (its parts, names and constants in order): the same statement gets the same names every time.
    parts = (
        f"{type(node).__name__}:{node.this}" if isinstance(node, (exp.Identifier, exp.Literal)) else type(node).__name__
        for node in tree.walk()
    )
    stamp = hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:10]
    names: dict[int, str] = {}
    number = 0
    for cte in ctes:
        number += 1
        while f"_coa_cte_{number}_{stamp}" in taken:
            number += 1
        names[id(cte)] = f"_coa_cte_{number}_{stamp}"
    for table, cte in references:
        if not table.alias:
            table.set("alias", exp.TableAlias(this=table.this.copy()))
        table.set("this", exp.to_identifier(names[id(cte)]))
    for cte in ctes:
        cte.args["alias"].set("this", exp.to_identifier(names[id(cte)]))
    return tree


def read_back(text: str, dialect: str) -> str | None:
    """``text`` as ``dialect`` reads it, written again; None when it cannot be read.

    Never sent: it is the second text the ``DISTINCT`` / ``ORDER BY`` count looks at.
    """
    try:
        return sqlglot.parse_one(text, read=dialect).sql(dialect=dialect, identify=False)
    except Exception:
        # A parse error, or the parser failing in a way of its own.
        return None


def write_for_engine(
    judged_tree: exp.Expression,
    dialect: str,
    *,
    prepare: Callable[[exp.Expression], exp.Expression] | None = None,
    max_rows: int | None = None,
    judged: bool = False,
) -> tuple[str, exp.Expression]:
    """The judged statement as the text an engine reading ``dialect`` is handed, and the tree it was written from.

    Args:
        judged_tree: The statement's tree as the firewall read it (Trino's dialect).
            It is consumed: the cap is set on it, or on what ``prepare`` returns.
        dialect: The sqlglot dialect of the engine.
        prepare: The engine adapter's ``prepare_tree``: what the engine needs and
            the writer of its dialect does not do by itself.
        max_rows: The row cap of the outermost query; None writes none.
        judged: The caller's grant restricts tables or columns, and is judged on
            the returned tree: the text is written without comments and must hold
            nothing the tree does not (see the module docstring).

    Raises:
        sqlglot.errors.SqlglotError: The statement cannot be written; a
            ``DISTINCT``, an ``ORDER BY`` or an array sort of it is not in the
            text or not in its reading; with ``judged``, the text holds a bare
            word or a ``SELECT`` that is not in the tree, or the writer failed
            in a way of its own (for anyone else that failure is raised as it
            is). The message names the kind, never the statement.
        UnsafeSQLError: A constant would be read as part of the statement.
    """
    if not judged:
        return _write(judged_tree, dialect, prepare, max_rows, judged=False)
    from .sql_firewall import UnsafeSQLError  # imports this module

    try:
        return _write(judged_tree, dialect, prepare, max_rows, judged=True)
    except (sqlglot.errors.SqlglotError, UnsafeSQLError):
        raise
    except Exception as error:
        # The writer failing in a way of its own (a call it has no form for, a tree too deep). For a caller
        # whose grant is judged on what is written that is a statement that cannot be written, not a failure
        # of the service: the router tries Athena, and Athena's executor refuses.
        raise sqlglot.errors.UnsupportedError(
            f"the statement cannot be written for the engine ({type(error).__name__})"
        ) from error


def _write(
    judged_tree: exp.Expression,
    dialect: str,
    prepare: Callable[[exp.Expression], exp.Expression] | None,
    max_rows: int | None,
    *,
    judged: bool,
) -> tuple[str, exp.Expression]:
    asked = asked_of(judged_tree)
    tree = prepare(judged_tree) if prepare is not None else judged_tree
    if judged:
        tree = with_cte_names_of_their_own(tree)
    if max_rows is not None:
        tree = with_row_cap(tree, max_rows)
    options = writing_options(judged=judged)
    written = tree.sql(dialect=dialect, **options)
    ensure_constants_stay_constants(tree, written, dialect, **options)
    reading = read_back(written, dialect)
    ensure_meaning_is_kept(asked, tree, (written,) if reading is None else (written, reading), dialect)
    if judged:
        more = more_than_the_tree(written, tree, dialect)
        if more is not None:
            raise sqlglot.errors.UnsupportedError(
                f"the text written for the engine holds {more} that is not in its tree"
            )
    return written, tree


def written_for_engine(
    judged_tree: exp.Expression,
    dialect: str,
    *,
    prepare: Callable[[exp.Expression], exp.Expression] | None = None,
    max_rows: int | None = None,
    judged: bool = False,
) -> str:
    """:func:`write_for_engine`, for a caller that needs the text alone."""
    return write_for_engine(judged_tree, dialect, prepare=prepare, max_rows=max_rows, judged=judged)[0]


def more_than_the_tree(written: str, tree: exp.Expression, dialect: str) -> str | None:
    """What ``written`` holds that ``tree``, which it was written from, does not: the kind, or None.

    The checks judge the names and the queries of the tree. The writer of a
    dialect adds to what it is given: an alias of its own for a query it wraps
    (``_l_0``), a subquery for a function the engine lacks, a ``SELECT`` around a
    set operation that it caps. What it adds is in the text and in no check, so a
    text with such an addition is not the judged statement, and is not sent on
    the judged caller's behalf (the statement goes to Athena, whose writer adds
    none of these).
    """
    if stray_word(written, tree, dialect) is not None:
        return "a bare word"
    selects = sum(1 for token in sqlglot.tokenize(written, read=dialect) if token.token_type == TokenType.SELECT)
    if selects != sum(1 for _ in tree.find_all(exp.Select)):
        return "a SELECT"
    return None


def stray_word(written: str, tree: exp.Expression, dialect: str) -> str | None:
    """A bare word of ``written`` that an engine may read as a name and ``tree`` does not hold as one; else None.

    The checks judge the names of the tree. A word the writer wrote from
    something else (text a part keeps beside its children, an alias it made up)
    is a name the engine may resolve and no check saw. Each word or quoted name
    of the text that calls no function must be a name of the tree, a unit of
    time, or one of the words the writer puts between parts. By word, not by
    count: a writer may repeat a name of the tree (a sort key, to place NULL).
    """
    bare: set[str] = set()
    quoted: set[str] = set()
    for node in tree.find_all(exp.Identifier, exp.Var):
        text = str(node.this)
        bare.add(text.lower())
        if isinstance(node, exp.Identifier):
            quoted.add(text)
    tokens = sqlglot.tokenize(written, read=dialect)
    for position, token in enumerate(tokens):
        if token.token_type == TokenType.IDENTIFIER:
            if token.text not in quoted:
                return token.text
        elif token.token_type == TokenType.VAR:
            word = token.text.lower()
            calls = position + 1 < len(tokens) and tokens[position + 1].token_type == TokenType.L_PAREN
            if not (calls or word in bare or word in _WORDS_BETWEEN_PARTS or word.upper() in _UNITS_OF_TIME):
                return token.text
    return None
