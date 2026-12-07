# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""For a restricted caller the engine is handed a text written from the tree the grant was judged on.

The firewall judges a tree, the one the parser read from a statement's text. An
engine reads text, and the two readings differ: the parser drops an argument it
has no place for, keeps a name as a keyword, reads a call as output names.
Whatever it lost is in the text and in no check. Comparing the text with the
tree afterwards finds the losses somebody thought of.

So for a caller whose grant restricts tables or columns the caller's text is not
what runs. What runs is written from the judged tree, once
(``engine_text.write_for_engine``), and judged where it is written:

* the tree may hold only what is on a list of parts known here
  (:func:`unrecognized_part`): a part the writer is known to write as what the
  checks read it as. Anything else is refused;
* the text holds nothing the tree does not: no comment, no bare word that is
  not a name of the tree, no ``SELECT`` that is not one of its queries, no
  constant that became part of the statement;
* the grant is judged on that tree (:class:`StatementJudge`,
  ``SQLFirewall.judge_for_engine``): the tree the executor wrote, with the row
  cap, the catalogs and schemas and what the engine's adapter did to it, for
  the source the statement runs on. The executor then hands the driver the text
  it wrote from it.

What the parser dropped from the caller's text is not in what runs, and what it
misread reaches the engine as the misreading the checks judged. The text handed
to the engine is never read to learn what it reads.

A caller without a restriction is not judged here: on Athena the caller's text
runs.

How the list is kept, and what to rerun after a parser upgrade:
``docs/cn/interfaces/column-restriction-names.md`` and
``coa/scripts/firewall_text_and_tree.py``.
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from sqlglot import exp

from ..exceptions import AccessDeniedError
from . import registered_relations as registry
from .identifier_rules import identifier_comparison_for, restricts_data

logger = structlog.get_logger(__name__)


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


# The parts of a statement, other than function calls, that a restricted caller's
# tree may hold. A function call is judged by ``coa_common.sql_function_allowlist``.
# A part is listed when (1) every name, query and value it holds is a child the
# firewall's checks walk, and (2) the writer writes those children and, around
# them, only words of the syntax. What is not listed, and why, is in the document
# named in the module docstring; the short form:
#   Placeholder / Parameter    a value supplied after the judgment
#   UnicodeString, RawString   written without the escaping the reader undid
#                              (``National``, SQL Server's ``N'…'``, is listed: the
#                              writer writes it as a string constant with ``N`` before it)
#   Aliases                    a call read as output names (``DEFAULT(ssn)``)
#   Hint, TableSample, Pivot,  written from text kept as words, or reading
#   MatchRecognize, Dot, ...   columns the statement does not name
RECOGNIZED_PARTS = _names(
    """
    Select Subquery With CTE Union Intersect Except From Join Where Group Rollup Cube GroupingSets Having
    Order Ordered Limit Offset Fetch LimitOptions
    Distinct Values Tuple Lateral Table TableAlias Alias Column Identifier Star Paren Window WindowSpec Filter
    WithinGroup Lambda Version
    Literal National Null Boolean Interval Var DataType DataTypeParam ColumnDef
    JSONPath JSONPathRoot JSONPathKey JSONPathSubscript
    EQ NEQ NullSafeEQ NullSafeNEQ GT GTE LT LTE Add Sub Mul Div Mod Neg Not Is In Between Like ILike Escape
    DPipe Bracket Any All
    AtTimeZone
    """
)

# The words a ``Var`` may hold: units of time, written as a keyword
# (``INTERVAL '1' DAY``, ``EXTRACT(YEAR FROM d)``) or as a string
# (``DATE_TRUNC('MONTH', d)``). Any other word is one the text had where the
# parser expected a unit, and the writer would write it back as a bare word.
RECOGNIZED_UNITS = _names(
    """
    YEAR YEARS QUARTER QUARTERS MONTH MONTHS WEEK WEEKS DAY DAYS HOUR HOURS MINUTE MINUTES SECOND SECONDS
    MILLISECOND MILLISECONDS MICROSECOND MICROSECONDS NANOSECOND NANOSECONDS
    DOW DOY DAYOFWEEK DAYOFYEAR DAYOFMONTH ISODOW ISOYEAR EPOCH DECADE CENTURY MILLENNIUM
    YEAR_OF_WEEK YOW DAY_OF_WEEK DAY_OF_MONTH DAY_OF_YEAR WEEK_OF_YEAR TIMEZONE_HOUR TIMEZONE_MINUTE
    """
)

# The words the parser keeps as text on a part (the side of a join, the frame of a
# window) and the writer writes back as they are.
_SYNTAX_WORDS = frozenset(
    {
        "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL", "SEMI", "ANTI",
        "OVER", "ROWS", "RANGE", "GROUPS", "UNBOUNDED", "CURRENT ROW", "PRECEDING", "FOLLOWING",
        "VERSION", "TIMESTAMP", "AS OF", "LEADING", "TRAILING", "BOTH", "FIRST", "NEXT",
    }
)  # fmt: skip

# Parts whose text is a name or a value of the statement: judged by a rule of their own below.
_HOLDS_ITS_OWN_TEXT = (
    exp.Literal,
    exp.National,
    exp.Identifier,
    exp.Var,
    exp.Anonymous,
    exp.JSONPathPart,
    exp.DataType,
)

_NUMBER = re.compile(r"(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
# An unquoted name is written as it is: letters, digits and ``_`` cannot end the place they are written into.
# No ``$``: Trino has no unquoted name with one, and an engine with dollar quoting (PostgreSQL, Redshift)
# reads ``$q$ ... $q$`` as a constant, whatever stands between. A name with a ``$`` is written in quotes.
_BARE_NAME = re.compile(r"\w+")
_UNREADABLE_TYPES = frozenset({"USERDEFINED", "UNKNOWN", "OBJECT_IDENTIFIER"})


def unrecognized_part(tree: exp.Expression) -> str | None:
    """The first part of ``tree`` that is not on the list, as a label for the denial; None when all are.

    The label names the kind of part (``Placeholder``, ``Var(SSN)`` cut short), never
    the statement.
    """
    for node in tree.walk():
        label = _unrecognized(node)
        if label is not None:
            return label[:80]
    return None


def _unrecognized(node: exp.Expression) -> str | None:
    name = type(node).__name__
    if isinstance(node, exp.Func):
        # Which function may be called is the function list's to say, in the firewall.
        # Here only what a call keeps as text beside its name: a word of the syntax.
        return None if isinstance(node, exp.Anonymous) else _text_kept_as_words(node)
    if name not in RECOGNIZED_PARTS:
        return name
    if isinstance(node, exp.Var):
        word = str(node.this).upper()
        # ``NVARCHAR(MAX)``: the one word a type's size may be (SQL Server).
        if word in RECOGNIZED_UNITS or (word == "MAX" and isinstance(node.parent, exp.DataTypeParam)):
            return None
        return f"Var({node.this})"
    if isinstance(node, exp.Literal):
        if node.is_string or _NUMBER.fullmatch(str(node.this)):
            return None
        return "Literal(not a number)"
    if isinstance(node, exp.Identifier):
        if node.args.get("quoted") or (isinstance(node.this, str) and _BARE_NAME.fullmatch(node.this)):
            return None
        return "Identifier(unquoted, not a plain name)"
    if isinstance(node, exp.DataType):
        kind = getattr(node.this, "name", None)
        if kind is None or kind in _UNREADABLE_TYPES or node.args.get("kind"):
            return "DataType(not a built-in type)"
        return None
    if isinstance(node, exp.DataTypeParam):
        size = node.this
        if isinstance(size, exp.Literal) and not size.is_string:
            return None
        if isinstance(size, exp.Var) and str(size.this).upper() == "MAX":
            return None
        return "DataTypeParam(not a number)"
    if isinstance(node, _HOLDS_ITS_OWN_TEXT):
        return None
    return _text_kept_as_words(node)


def _text_kept_as_words(node: exp.Expression) -> str | None:
    """The argument of ``node`` that holds text other than a word of the syntax, as a label; None without one."""
    for key, value in node.args.items():
        for item in value if isinstance(value, list) else (value,):
            if isinstance(item, str) and item.upper() not in _SYNTAX_WORDS:
                return f"{type(node).__name__}.{key}"
    return None


class StatementJudge:
    """Judges, for one restricted caller, the statement an executor is about to hand an engine.

    Built by the path that asked the firewall (:func:`judged`), and handed to the
    executor with the statement. The executor writes the text for its engine once
    (``engine_text.write_for_engine``) and calls the judge with the tree it wrote
    and the text, the dialect the engine reads and the source the statement runs
    on. The judge allows that or raises; it changes nothing, and the executor
    hands the engine the text it showed.
    """

    def __init__(self, firewall: Any, executor: Any, namespace: str, profile: dict[str, Any]):
        """Bind the caller's grant and the executor that knows the data domain's sources."""
        self._firewall = firewall
        self._executor = executor
        self._namespace = namespace
        self._profile = profile

    async def __call__(
        self, tree: exp.Expression, text: str, *, dialect: str = "trino", data_source_id: str = ""
    ) -> None:
        """Allow ``text``, written from ``tree``, to be handed to the engine as it is, or raise.

        Raises:
            AccessDeniedError: When the statement is not one the caller's grant allows as it is about to run.
        """
        try:
            relations = await registry.registered_relations_for(
                self._executor,
                self._namespace,
                self._profile,
                text,
                data_source_id=data_source_id,
                dialect=dialect,
                tree=tree,
            )
            comparison = await identifier_comparison_for(self._executor, self._namespace, self._profile)
            result = self._firewall.judge_for_engine(
                tree,
                text,
                self._profile,
                self._namespace,
                dialect,
                identifier_comparison=comparison,
                registered_relations=relations,
            )
        except Exception as error:
            # Whatever went wrong, nothing unjudged is sent: the request ends as a denial.
            logger.warning("statement_judge_failed", dialect=dialect, error=type(error).__name__)
            raise self.refusal("Access denied: the statement could not be judged as it is about to run") from error
        if result.denied or result.authorized_sql != text:
            logger.warning("statement_refused_at_the_engine", dialect=dialect, reason=result.reason)
            raise self.refusal(result.reason or "Access denied")

    @staticmethod
    def refusal(reason: str) -> AccessDeniedError:
        """The denial an executor raises for this caller in place of a fallback (a default database)."""
        return AccessDeniedError(reason)


def judged(firewall: Any, executor: Any, namespace: str, profile: dict[str, Any] | None) -> dict[str, Any]:
    """The keyword a path adds to ``executor.execute(...)``: ``judge=`` for a restricted caller, nothing otherwise.

    ``await executor.execute(sql, ..., **judged(firewall, executor, namespace, profile))``.
    A caller without a table or column restriction gets the call without the keyword.
    """
    if not restricts_data(profile):
        return {}
    return {"judge": StatementJudge(firewall, executor, namespace, profile or {})}
