# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A statement written out for an engine holds its constants as constants.

The firewall authorizes a parsed statement. Before an engine runs it, serve
writes it out again in several places: in the engine's dialect, with a row cap,
with a catalog and a database on each table. The writer (sqlglot) does not
escape every constant it writes. A Unicode string (``U&'a'' UNION SELECT ssn
FROM customers -- '``), the text of an ``INTERVAL``, a unit given as a string
(``date_add('day) UNION SELECT ...', 1, ts)``) come out as they are, so text
that was one constant in the authorized statement is read by the engine as part
of the statement: another ``SELECT``, a table, a column the grant denies. The
checks on the written text know no grant.

So wherever a statement is written out after authorization, it is written with
:func:`write_statement`, which proves that no constant became code:

* every constant that holds more than words is written a second time with each
  of its words marked;
* the two texts must lex to the same shape in the engine's dialect, and the mark
  may appear in string and quoted-name tokens only. A mark anywhere else is
  constant text the engine would execute.

A constant of words and blanks only (``'7 days'``, ``'paid'``) is not marked:
the writer may split it (``INTERVAL '7' DAY``), and without punctuation it cannot
close the place it is written into. Nor is a number (``1.5``, ``2.5e-3``): it is
written as it is, and its point or sign is part of the number to every reader.
Anything else where a number stands is marked like any other constant.

Fails closed: a text that does not lex, or whose shape depends on the words of a
constant, is refused (:class:`UnsafeSQLError`), for every caller.
"""

from __future__ import annotations

import re
from typing import Any

import sqlglot
import sqlglot.errors
import structlog
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

logger = structlog.get_logger(__name__)

# Prefixed to each word of a marked constant. Lower case, letters and digits only,
# and not a word of any statement: it survives whatever the writer does to case.
_MARK = "zq7x"
_WORD = re.compile(r"\w+")
# Anything but letters, digits, the underscore, ``$`` (an unquoted lake table name
# may hold it) and the blank.
_MORE_THAN_WORDS = re.compile(r"[^\w$ ]")
# A number as every reader takes one from the text: digits, at most one point, an exponent.
_NUMBER = re.compile(r"(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")

_STRING_TOKENS = frozenset(
    token_type
    for name in (
        "STRING",
        "NATIONAL_STRING",
        "RAW_STRING",
        "UNICODE_STRING",
        "HEX_STRING",
        "BIT_STRING",
        "BYTE_STRING",
        "HEREDOC_STRING",
    )
    if (token_type := getattr(TokenType, name, None)) is not None
)
# A quoted name is written from an identifier, which may hold what a constant holds.
_MAY_HOLD_THE_MARK = _STRING_TOKENS | {TokenType.IDENTIFIER}

_REFUSAL = "A constant of the statement would be read as part of the statement when written for the engine"


def write_statement(tree: exp.Expression, dialect: str, **options: Any) -> str:
    """``tree`` written in ``dialect``, refused unless every constant of it is still a constant in that text.

    The one way a statement is written out after the firewall authorized it.

    A ``U&'...'`` string is written as the string it stands for (``unicode_strings``):
    the writers keep its text as it is, without the escaping a constant needs, in
    Trino's own dialect too, and put a ``u`` after each backslash in the others.

    Raises:
        UnsafeSQLError: When constant text would be executed (see the module docstring),
            or a Unicode string holds what is no escape.
    """
    if tree.find(exp.UnicodeString) is not None:
        from .unicode_strings import as_the_string_it_stands_for

        tree = tree.transform(as_the_string_it_stands_for)
    written = tree.sql(dialect=dialect, **options)
    ensure_constants_stay_constants(tree, written, dialect, **options)
    return written


def ensure_constants_stay_constants(tree: exp.Expression, written: str, dialect: str, **options: Any) -> None:
    """Refuse ``written`` (``tree`` in ``dialect``) when a constant of ``tree`` is not a constant in it."""
    probe = tree.copy()
    marked = False
    for node in probe.walk():
        if isinstance(node, exp.Literal) and not node.is_string and _NUMBER.fullmatch(str(node.this)):
            # ``1.5`` is written as it is, and digits around a point or an exponent sign
            # are a number and nothing else to any reader.
            continue
        for key, value in node.args.items():
            if isinstance(value, str) and _MORE_THAN_WORDS.search(value):
                node.set(key, _WORD.sub(lambda word: _MARK + word.group(0), value))
                marked = True
    if not marked:
        return
    try:
        probe_tokens = sqlglot.tokenize(probe.sql(dialect=dialect, **options), read=dialect)
        written_tokens = sqlglot.tokenize(written, read=dialect)
    except sqlglot.errors.SqlglotError as error:
        raise _refusal(dialect, "does_not_lex") from error
    if _shape(probe_tokens) != _shape(written_tokens):
        raise _refusal(dialect, "shape_follows_a_constant")
    for token in probe_tokens:
        escaped = token.token_type not in _MAY_HOLD_THE_MARK and _MARK in token.text.lower()
        if escaped or any(_MARK in comment.lower() for comment in token.comments or ()):
            raise _refusal(dialect, "constant_text_outside_a_constant")


def _shape(tokens: list[Token]) -> list[TokenType | str]:
    """The kinds of the tokens in order, every kind of string counted as one."""
    return ["string" if token.token_type in _STRING_TOKENS else token.token_type for token in tokens]


def _refusal(dialect: str, reason: str) -> ValueError:
    # Imported here: the firewall's own helpers write statements through this module.
    from .sql_firewall import UnsafeSQLError

    # No statement text: it may hold a caller's literal values.
    logger.warning("written_statement_refused", dialect=dialect, reason=reason, security_event="unsafe_sql_attempt")
    return UnsafeSQLError(_REFUSAL)
