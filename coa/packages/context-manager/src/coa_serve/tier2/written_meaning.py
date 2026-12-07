# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A statement written out for an engine still removes the duplicates and keeps the order it was judged with.

The statement is judged as it reads in Trino's dialect and then written in the
engine's. For some shapes the engine's writer and reader lose what the statement
asked for, without an error. On SQL Server, ``array_join(
array_sort(array_agg(DISTINCT tier)), ',')`` is written as ``STRING_AGG(
ARRAY_SORT(ARRAY_AGG(DISTINCT tier)), ',')``, and a ``tsql`` reader that reads
that text again to cap the rows keeps ``STRING_AGG(tier, ',')`` of it: the
statement runs and answers ``零售,零售`` for one distinct value. Recognizing
such shapes one by one does not hold: the next shape goes through.

So nothing is recognized here. What is checked is the text that will run, against
the statement that was judged:

* every ``DISTINCT`` inside a function of the judged statement, and every
  ``SELECT DISTINCT`` the engine's adapter left one, is a ``DISTINCT`` in the text;
* every ``ORDER BY`` of the judged statement (of a query, a window, an aggregate)
  is an ``ORDER BY`` in the text;
* every sort of an array (``array_sort``) is still a call of that function.

Counted, not located: the writer may move a call, never drop the word. A text
with fewer is not handed to the engine (:class:`sqlglot.errors.UnsupportedError`,
which the router answers by sending the statement to Athena, where it runs as
written). The text is checked both as written and as the direct executor's row
cap leaves it, because the cap reads and writes the text once more.

Fails closed: more of them in the text is fine (a writer may spell a function
with ``DISTINCT``), fewer is refused whatever the reason.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

import sqlglot
import sqlglot.errors
from sqlglot import exp
from sqlglot.tokens import TokenType

# The names an array sort is written with by the writers of the engines served.
_ARRAY_SORTS = frozenset({"ARRAY_SORT", "SORT_ARRAY", "LIST_SORT"})

# The parts the parser reads an array sort as. sqlglot 30.8 has two (``array_sort(x)`` and
# ``sort_array(x)``); by 30.26 the second is gone and both are read as the first. Named by text,
# so that the module can be imported, and counts the same, under either.
_ARRAY_SORT_PARTS: tuple[type[exp.Expression], ...] = tuple(
    part for part in (getattr(exp, name, None) for name in ("ArraySort", "SortArray")) if part is not None
)


class Asked(NamedTuple):
    """How often a statement removes duplicates inside a function, orders, and sorts an array."""

    distinct: int
    order: int
    array_sort: int


def _select_distinct(tree: exp.Expression) -> int:
    return sum(1 for node in tree.find_all(exp.Distinct) if isinstance(node.parent, exp.Select))


def asked_of(tree: exp.Expression) -> Asked:
    """What the judged statement asks for. ``SELECT DISTINCT`` is not counted: see :func:`ensure_meaning_is_kept`."""
    distinct = sum(1 for node in tree.find_all(exp.Distinct) if not isinstance(node.parent, exp.Select))
    order = sum(1 for _ in tree.find_all(exp.Order))
    array_sort = sum(1 for _ in tree.find_all(*_ARRAY_SORT_PARTS))
    array_sort += sum(1 for node in tree.find_all(exp.Anonymous) if str(node.this).upper() in _ARRAY_SORTS)
    return Asked(distinct, order, array_sort)


def _written(text: str, dialect: str) -> Asked:
    """The same three, counted in the words of ``text`` as the engine's dialect lexes it."""
    tokens = sqlglot.tokenize(text, read=dialect)
    distinct = order = array_sort = 0
    for token, following in zip(tokens, [*tokens[1:], None], strict=True):
        if token.token_type == TokenType.DISTINCT:
            # ``a IS DISTINCT FROM b`` compares; it removes no duplicate.
            if following is None or following.token_type != TokenType.FROM:
                distinct += 1
        elif token.token_type == TokenType.ORDER_BY:
            order += 1
        elif following is not None and following.token_type == TokenType.L_PAREN and token.text.upper() in _ARRAY_SORTS:
            array_sort += 1
    return Asked(distinct, order, array_sort)


def ensure_meaning_is_kept(asked: Asked, prepared: exp.Expression, texts: Iterable[str], dialect: str) -> None:
    """Refuse a text that removes fewer duplicates, or orders less, than the judged statement.

    Args:
        asked: :func:`asked_of` the judged statement, taken before the engine's
            adapter prepared its tree.
        prepared: The tree the adapter prepared. Its ``SELECT DISTINCT`` are the
            ones the text must hold: an adapter may write one as a ``GROUP BY``
            of the same rows.
        texts: Every form of the statement the engine may be handed.
        dialect: The engine's sqlglot dialect.

    Raises:
        sqlglot.errors.UnsupportedError: A ``DISTINCT``, an ``ORDER BY`` or an
            array sort of the judged statement is not in a text. The message
            names which, never a part of the statement.
    """
    distinct = asked.distinct + _select_distinct(prepared)
    for text in texts:
        try:
            written = _written(text, dialect)
        except sqlglot.errors.SqlglotError as exc:
            raise sqlglot.errors.UnsupportedError("the written statement cannot be read again") from exc
        if written.distinct < distinct:
            raise sqlglot.errors.UnsupportedError(
                "a DISTINCT of the statement is not in the text written for the engine"
            )
        if written.order < asked.order:
            raise sqlglot.errors.UnsupportedError(
                "an ORDER BY of the statement is not in the text written for the engine"
            )
        if written.array_sort < asked.array_sort:
            raise sqlglot.errors.UnsupportedError(
                "an array sort of the statement is not in the text written for the engine"
            )
