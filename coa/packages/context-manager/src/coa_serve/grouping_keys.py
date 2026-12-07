# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``GROUP BY ROLLUP (a, b) LIMIT 10`` is read as a grouping followed by a row limit.

sqlglot's parser (30.8) reads the keys of a ``GROUP BY`` in a loop. After a
``ROLLUP``, a ``CUBE`` or ``GROUPING SETS`` it looks for a further key, and takes
the word that follows for one: ``LIMIT``, ``OFFSET``, ``FETCH`` are words it also
accepts as names. The statement then fails to parse (``ORDER BY`` and ``HAVING``
are no names, so a statement with one of them between the two reads fine).

Every statement is given a row cap before an engine runs it, so this is not a
rare text: it is every grouping with subtotals that ends without an ``ORDER BY``.
Athena is handed it and runs it, while the service cannot read what it
sent (the check of its table references fails on it, for every caller); and
a text that cannot be read back cannot be judged for a caller whose grant
restricts tables or columns.

Importing this module (``coa_serve`` does) makes every dialect's parser stop the
key list there: right after such a grouping, a word that begins a later clause
of the query is not read as a key.
"""

from __future__ import annotations

from typing import Any

from sqlglot.parser import Parser

# Parser -> the position right after its last ROLLUP / CUBE / GROUPING SETS. Parsers
# take no new attribute (``__slots__``); an entry lives as long as the GROUP BY is read.
_AFTER_A_GROUPING: dict[int, int] = {}

_group = Parser._parse_group
_cube_or_rollup = Parser._parse_cube_or_rollup
_grouping_sets = Parser._parse_grouping_sets
_disjunction = Parser._parse_disjunction


def _parse_group(self: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return _group(self, *args, **kwargs)
    finally:
        _AFTER_A_GROUPING.pop(id(self), None)


def _parse_cube_or_rollup(self: Any, *args: Any, **kwargs: Any) -> Any:
    found = _cube_or_rollup(self, *args, **kwargs)
    if found is not None:
        _AFTER_A_GROUPING[id(self)] = self._index
    return found


def _parse_grouping_sets(self: Any, *args: Any, **kwargs: Any) -> Any:
    found = _grouping_sets(self, *args, **kwargs)
    if found is not None:
        _AFTER_A_GROUPING[id(self)] = self._index
    return found


def _parse_disjunction(self: Any, *args: Any, **kwargs: Any) -> Any:
    if _AFTER_A_GROUPING and _AFTER_A_GROUPING.get(id(self)) == self._index:
        current = self._curr
        if current is not None and current.token_type in self.QUERY_MODIFIER_TOKENS:
            # The key list is over: what stands here begins the next clause.
            return None
    return _disjunction(self, *args, **kwargs)


def install() -> None:
    """Teach every dialect's parser to end a GROUP BY's keys where the next clause begins."""
    if getattr(Parser._parse_group, "_coa_grouping_keys", False):
        return
    _parse_group._coa_grouping_keys = True  # type: ignore[attr-defined]
    Parser._parse_group = _parse_group  # type: ignore[method-assign]
    Parser._parse_cube_or_rollup = _parse_cube_or_rollup  # type: ignore[method-assign]
    Parser._parse_grouping_sets = _parse_grouping_sets  # type: ignore[method-assign]
    Parser._parse_disjunction = _parse_disjunction  # type: ignore[method-assign]


install()
