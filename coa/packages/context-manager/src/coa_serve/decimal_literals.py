# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``DECIMAL '1.1'`` is read as the number 1.1, not as a conversion that each engine reads its own way.

A decimal literal has the precision and scale of the digits written: ``DECIMAL
'1.1'`` is 1.1, of type ``decimal(2,1)``. sqlglot's parser reads it as
``CAST('1.1' AS DECIMAL)`` and forgets that it was a literal, and a ``DECIMAL``
without a precision is something else: ``decimal(38,0)`` in Trino and on Athena,
``(10,0)`` on MySQL, ``(18,0)`` on Redshift and SQL Server. So wherever a
statement is read and written again (for a directly connected database, and for
Athena after any step that rewrites it), ``SUM(amount) * DECIMAL '1.1'`` would run as
``SUM(amount) * 1`` and the answer would lack a tenth, without an error.

Importing this module (``coa_serve`` does) makes the parser of every dialect
read the literal as ``CAST('1.1' AS DECIMAL(2, 1))``: the same constant, with the
type Trino gives it (zeros at the end count as digits,
zeros in front do not, so ``DECIMAL '01.10'`` is ``decimal(3,2)``). A text Trino
does not read as a decimal (an exponent, a letter) is left as the parser reads it. A conversion a statement
writes out, ``CAST(x AS DECIMAL)``, is not a literal and is not touched.
"""

from __future__ import annotations

import re
from typing import Any

from sqlglot import exp
from sqlglot.parser import Parser

# Trino's reading of the text of a decimal literal: a sign, digits, a point, digits. No exponent.
_DECIMAL_TEXT = re.compile(r"[+-]?([0-9]*)(?:\.([0-9]*))?")


def decimal_type_of(text: str) -> exp.DataType | None:
    """The type Trino gives ``DECIMAL '<text>'``; None for a text Trino does not read as a decimal."""
    match = _DECIMAL_TEXT.fullmatch(text)
    if match is None:
        return None
    whole, fraction = match.group(1), match.group(2) or ""
    if not whole and not fraction:
        return None
    # Zeros in front are not digits of the type; zeros at the end are.
    precision = len(whole.lstrip("0")) + len(fraction)
    return exp.DataType.build(f"DECIMAL({max(precision, 1)}, {len(fraction)})")


def _decimal_literal(parser: Any, this: exp.Expression, data_type: exp.DataType) -> exp.Expression:
    """What the parser builds for ``<DECIMAL type> '<text>'``: the conversion, with the type of the digits."""
    if isinstance(this, exp.Literal) and this.is_string and not data_type.expressions:
        data_type = decimal_type_of(this.name) or data_type
    return parser.expression(exp.Cast(this=this, to=data_type))


def _every_parser(parser: type) -> list[type]:
    return [parser, *(found for child in parser.__subclasses__() for found in _every_parser(child))]


def install() -> None:
    """Teach every dialect's parser, loaded now or later, to read a decimal literal with its digits' type."""
    decimal = exp.DataType.Type.DECIMAL
    # In place: a dialect loaded later builds its own table from this one, or looks this one up.
    Parser.TYPE_LITERAL_PARSERS[decimal] = _decimal_literal
    for parser in _every_parser(Parser):
        if decimal not in parser.TYPE_LITERAL_PARSERS:
            parser.TYPE_LITERAL_PARSERS = {**parser.TYPE_LITERAL_PARSERS, decimal: _decimal_literal}


install()
