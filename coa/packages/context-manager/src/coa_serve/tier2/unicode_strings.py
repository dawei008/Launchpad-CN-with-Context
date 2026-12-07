# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

r"""A ``U&'...'`` string is the string it stands for, for an engine that has no such form.

A statement is written in Trino's dialect, which has Unicode strings:
``U&'\4F60\597D'`` is ``你好``, with ``\XXXX`` and ``\+XXXXXX`` for a character by
its code point and ``UESCAPE`` for another escape character. The writers of the
other dialects keep the text between the quotes as it is and put ``\u`` before
the digits (``'\u4F60\u597D'``): PostgreSQL then compares with those ten
characters, MySQL reads ``\u`` as ``u``, and none of them has ``你好``. The
statement would run and match other rows, without an error.

Before a statement is written for such an engine, each Unicode string becomes
the string constant it stands for (:func:`as_the_string_it_stands_for`); the
writer of the dialect then escapes it like any other constant.
"""

from __future__ import annotations

import re

from sqlglot import exp

_ESCAPES = r"(?:{e}{e}|{e}\+([0-9A-Fa-f]{{6}})|{e}([0-9A-Fa-f]{{4}})|({e}))"


def decoded(text: str, escape: str = "\\") -> str | None:
    """The characters ``text`` (what stands between the quotes) means; None where Trino refuses the string.

    ``escape`` twice is the escape character itself. Two escapes may be the two
    halves of one character beyond U+FFFF.
    """
    if len(escape) != 1 or escape in "+'\" " or escape.isalnum():
        return None
    units: list[int] = []
    position = 0
    for match in re.finditer(_ESCAPES.format(e=re.escape(escape)), text):
        units.extend(ord(character) for character in text[position : match.start()])
        if match.group(3) is not None:
            return None  # the escape character before something that is no escape
        digits = match.group(1) or match.group(2)
        units.append(int(digits, 16) if digits else ord(escape))
        position = match.end()
    units.extend(ord(character) for character in text[position:])
    try:
        return "".join(chr(unit) for unit in units).encode("utf-16", "surrogatepass").decode("utf-16")
    except (ValueError, UnicodeError):
        return None  # beyond U+10FFFF, or half a character


def as_the_string_it_stands_for(node: exp.Expression) -> exp.Expression:
    """A ``U&'...'`` string as the plain string constant it means; any other part as it is.

    Raises:
        UnsafeSQLError: The string holds what is no escape. Trino refuses such a
            string, so what it would mean to another engine is not for the
            writer to choose: where the string ends decides what the rest of
            the statement is. Refused, for every caller.
    """
    if not isinstance(node, exp.UnicodeString):
        return node
    escape = node.args.get("escape")
    character = escape.this if isinstance(escape, exp.Literal) else "\\"
    value = decoded(str(node.this), str(character)) if isinstance(node.this, str) else None
    if value is None:
        from .sql_firewall import UnsafeSQLError  # imports the modules that import this one

        raise UnsafeSQLError("A constant of the statement is a Unicode string that holds what is no escape")
    return exp.Literal.string(value)
