# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""An upper bound on what reading one SQL statement may cost.

sqlglot's parser is a recursive descent parser that backtracks, and it has no
limit of its own. Two kinds of statement make it spend time out of all
proportion to their length (sqlglot 30.8):

* ``SELECT a FROM t AS x (a, NOT b)`` never returns: a column list that holds
  ``NOT`` moves the parser's cursor back two tokens for one read, so the list is
  read again from the comma, for ever. Later releases (30.21 on) read it as a
  syntax error.
* ``SELECT ARRAY[ARRAY[ARRAY[...]]]`` (also ``ROW(``, ``STRUCT(``, ``MAP(``)
  doubles the work with every level: 16 levels take a second, 40 take months.
  The newest release (30.37) still does.

Every caller parses in its own thread of control, most of them inside a
coroutine of the data service, and a Python thread cannot be stopped from
outside. So the bound is put where the time is spent, inside the parser:

* the statement is refused before it is split into tokens when it is longer than
  :data:`MAX_STATEMENT_CHARS`, and before it is parsed when it has more than
  :data:`MAX_STATEMENT_TOKENS` tokens (time and memory grow with both: about
  5 microseconds and 1 KB a token);
* every move of the parser's cursor, forward or back, is counted, and the parse
  is refused at ``STEPS_PER_TOKEN * tokens + STEPS_ALLOWANCE`` moves. A statement
  the parser reads without trouble takes one to three moves a token; both kinds
  above pass any such line within a few thousand moves. The price: an array
  literal nested five levels deep is refused once it holds more than 32 values
  (four levels are read whatever the length);
* a statement nested deeper than the interpreter's stack is refused the same way
  (``RecursionError`` does not leave the parser).

A refusal is :class:`StatementTooCostlyError`, a ``sqlglot.errors.ParseError``:
every place that parses already treats a statement it cannot parse as one it
must not run, and this is such a statement. The count is of moves, not of time,
so the same statement is refused on a loaded machine and on an idle one.

:func:`install` puts the bound on the installed sqlglot for the whole process.
A package that parses SQL calls it before it can parse anything: ``coa_serve``
when it is imported, ``coa_metrics`` where it imports sqlglot (late, in its
validator). It proves on the spot that the
installed sqlglot runs through the bound, and raises when it does not (a build
of sqlglot compiled to machine code calls its own methods directly).

Not imported by ``coa_common`` itself: sqlglot is a dependency of the packages
that parse, not of this one.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from typing import Any

import sqlglot
import sqlglot.parser
import sqlglot.tokens
from sqlglot.errors import ParseError

# Longer than any statement the product writes or accepts: a metric expression is
# at most 10,000 characters, a written statement is bounded by the writer's
# output cap (16,000 model tokens).
MAX_STATEMENT_CHARS = 200_000
MAX_STATEMENT_TOKENS = 50_000

# Moves of the cursor one parse may make. The statements of the unit suites
# (17,500 of them) take at most 3.3 moves a token; see the tests for the margin.
STEPS_PER_TOKEN = 16
STEPS_ALLOWANCE = 1_000


class StatementTooCostlyError(ParseError):
    """The statement is too long, too deeply nested, or takes the parser too many steps to read.

    The message holds numbers only, never a part of the statement.
    """

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        """Carry one error entry, as sqlglot's own errors do.

        Its parser writes into the first entry when it was asked to read the
        statement as a given kind of node (``parse_one(..., into=...)``).
        """
        super().__init__(message, errors or ParseError.new(message, description=message).errors)


_UNBOUNDED = sys.maxsize


class _Bound(threading.local):
    """What is left of the bound for the parse running in this thread."""

    steps_left = _UNBOUNDED
    max_chars = MAX_STATEMENT_CHARS


_bound = _Bound()

# Marks this module's wrappers on sqlglot's classes, so that a second install
# (the module imported again) replaces them instead of wrapping them twice.
_MARK = "_coa_parse_limit_original"


def _original(owner: type, name: str) -> Callable[..., Any]:
    current = getattr(owner, name)
    return getattr(current, _MARK, current)


def _wrap(owner: type, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    original = _original(owner, name)
    wrapper = make(original)
    setattr(wrapper, _MARK, original)
    setattr(owner, name, wrapper)


def _bounded_tokenize(original: Callable[..., Any]) -> Callable[..., Any]:
    def tokenize(self: Any, sql: str) -> Any:
        if len(sql) > _bound.max_chars:
            raise StatementTooCostlyError(
                f"The statement is {len(sql)} characters long; at most {_bound.max_chars} are read"
            )
        return original(self, sql)

    return tokenize


def _bounded_parse(original: Callable[..., Any]) -> Callable[..., Any]:
    def _parse(self: Any, parse_method: Any, raw_tokens: Any, sql: str | None = None) -> Any:
        tokens = len(raw_tokens)
        if tokens > MAX_STATEMENT_TOKENS:
            raise StatementTooCostlyError(
                f"The statement has {tokens} tokens; at most {MAX_STATEMENT_TOKENS} are parsed"
            )
        # A parse started inside another one (the parser reads a quoted fragment)
        # spends from the outer parse's bound as well.
        outer = _bound.steps_left
        allowed = min(outer, STEPS_PER_TOKEN * tokens + STEPS_ALLOWANCE)
        _bound.steps_left = allowed
        try:
            return original(self, parse_method, raw_tokens, sql)
        except RecursionError:
            raise StatementTooCostlyError("The statement is nested too deeply to be parsed") from None
        finally:
            spent = allowed - max(_bound.steps_left, 0)
            _bound.steps_left = outer if outer == _UNBOUNDED else outer - spent

    return _parse


def _bounded_advance(original: Callable[..., Any]) -> Callable[..., Any]:
    def _advance(self: Any, times: int = 1) -> None:
        left = _bound.steps_left - 1
        _bound.steps_left = left
        if left < 0:
            raise StatementTooCostlyError(
                f"The statement takes the parser more than {STEPS_PER_TOKEN} steps a token "
                f"(+{STEPS_ALLOWANCE}); it is not parsed further"
            )
        original(self, times)

    return _advance


def _prove_installed() -> None:
    """Raise unless the installed sqlglot runs through the three wrappers."""
    probe = "SELECT 1"
    bound = _bound
    try:
        bound.steps_left = 0
        try:
            sqlglot.parse_one(probe)
        except StatementTooCostlyError:
            pass
        else:
            raise RuntimeError(
                "sqlglot does not move its parser through the step count of coa_common.sql_parse_limits "
                "(a compiled build?): the cost of parsing a statement would be unbounded"
            )
        bound.steps_left = _UNBOUNDED
        bound.max_chars = len(probe) - 1
        try:
            sqlglot.tokenize(probe)
        except StatementTooCostlyError:
            pass
        else:
            raise RuntimeError(
                "sqlglot does not tokenize through the length check of coa_common.sql_parse_limits: "
                "the length of a statement would be unbounded"
            )
    finally:
        bound.steps_left = _UNBOUNDED
        bound.max_chars = MAX_STATEMENT_CHARS


_install_lock = threading.Lock()
# The wrappers this module put in place: (owner, name) -> wrapper.
_installed: dict[tuple[type, str], Callable[..., Any]] = {}


def install() -> None:
    """Put the bound on the installed sqlglot, for every parse of this process.

    Safe to call again, and cheap then: a package that imports sqlglot late calls
    it before each parse.
    """
    wrapped = (
        (sqlglot.tokens.Tokenizer, "tokenize", _bounded_tokenize),
        (sqlglot.parser.Parser, "_parse", _bounded_parse),
        (sqlglot.parser.Parser, "_advance", _bounded_advance),
    )
    with _install_lock:
        if _installed and all(getattr(owner, name) is wrapper for (owner, name), wrapper in _installed.items()):
            return
        # Nothing counts as in place until the proof below has passed.
        _installed.clear()
        for owner, name, make in wrapped:
            _wrap(owner, name, make)
        _prove_installed()
        _installed.update({(owner, name): getattr(owner, name) for owner, name, _ in wrapped})
