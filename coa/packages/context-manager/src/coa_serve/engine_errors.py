# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a trace step says when the engine refused or failed a statement.

With the exception's type name alone (``trace.client_error_detail``), a
steward looking at a failed query sees ``ProgrammingError`` and nothing else:
not the statement, not what the engine said about it (``Invalid object name
'orders'``). The cause of a failure on a directly connected database is nearly
always in those two.

They go into the detail of the execute step, and only there. A step's detail
is returned to a caller who holds both ``viewSource`` and ``viewOntology`` and to
nobody else, in a live answer (``schema_visibility.scrub_trace_step``) and in the
query history (``query_trace_store``), where it is stored after the history's own
scrubbing. The asker's answer, the error returned to a caller and the logs
carry the type name only.

The engine's words are cleaned here as well, before the step leaves the service:
the account ids, ARNs, addresses and credentials the history's deny patterns
know are replaced, the text a database driver appends after the engine's message
(the statement again, a link) is left out, and the text is cut. A statement of a
metric is not put into a step (``statement`` is for the statements the service
wrote itself): who may read a metric's expression is decided where metrics are read.
"""

from __future__ import annotations

import re

from .query_trace_store import scrub_text
from .trace import client_error_detail

# Enough for what an engine says about one statement; a longer text is a dump.
_MESSAGE_CHARS = 300
_STATEMENT_CHARS = 2000
# What SQLAlchemy appends to the driver's message.
_DRIVER_SUFFIXES = ("\n[SQL:", "\n[parameters:", "\n(Background on this error")


# SQLSTATE classes that say the statement is at fault: 42 "syntax error or access rule
# violation" (an unknown column or table, a function the engine lacks, a privilege the
# login does not hold) and 22 "data exception" (a value that cannot be converted, a
# division by zero). asyncpg and aiomysql report the code through the SQL toolkit's
# wrapper (`orig.sqlstate`), with PostgreSQL 17 and MySQL 8.4.
_STATEMENT_SQLSTATE_CLASSES = ("42", "22")
# SQL Server's severity of a message: 11 to 16 are errors the statement's writer can
# correct; python-tds puts it on the exception (207 and 208 arrive with 16).
_SQL_SERVER_STATEMENT_SEVERITIES = range(11, 17)
# How Athena names the failure of a statement that is itself at fault, at the start of
# the reason it gives (Trino's error names).
_ATHENA_STATEMENT_ERRORS = (
    "SYNTAX_ERROR",
    "COLUMN_NOT_FOUND",
    "TABLE_NOT_FOUND",
    "SCHEMA_NOT_FOUND",
    "FUNCTION_NOT_FOUND",
    "TYPE_MISMATCH",
    "AMBIGUOUS_NAME",
    "MISSING_GROUP_BY",
    "EXPRESSION_NOT_AGGREGATE",
    "INVALID_FUNCTION_ARGUMENT",
    "INVALID_CAST_ARGUMENT",
    "DIVISION_BY_ZERO",
    "NOT_SUPPORTED",
)
# The driver's class in front of asyncpg's message, as the SQL toolkit passes it on.
_DRIVER_CLASS_PREFIX = re.compile(r"^<class '[^']*'>:\s*")


def statement_failed_on_engine(exc: BaseException) -> bool:
    """Whether ``exc`` says the engine was reached and found the statement at fault.

    True only for what a driver or Athena reports in a form that says so (see the
    constants above). Everything else — a connection that could not be made, a
    time limit, a failure this function does not know — is not: the caller then
    answers as for a data source that is not available.
    """
    if getattr(exc, "statement_error", False) is True:
        return True
    original = getattr(exc, "orig", None)
    source = original if isinstance(original, BaseException) else exc
    sqlstate = getattr(source, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate[:2] in _STATEMENT_SQLSTATE_CLASSES:
        return True
    severity, number = getattr(source, "severity", None), getattr(source, "number", None)
    return isinstance(severity, int) and isinstance(number, int) and severity in _SQL_SERVER_STATEMENT_SEVERITIES


def athena_statement_error(reason: object) -> bool:
    """Whether the reason Athena gave for a failed query names a fault of the statement."""
    return isinstance(reason, str) and reason.lstrip().startswith(_ATHENA_STATEMENT_ERRORS)


def engine_message(exc: BaseException) -> str:
    """The engine's own words about a failed statement, cleaned and cut; ``""`` when the exception carries none."""
    # A driver error wrapped by the SQL toolkit: the engine spoke through the wrapped one.
    original = getattr(exc, "orig", None)
    source = original if isinstance(original, BaseException) else exc
    # The first text among the arguments: python-tds raises (message, code), PyMySQL (code, message).
    text = next((arg for arg in source.args if isinstance(arg, str) and arg.strip()), "") or str(source)
    for suffix in _DRIVER_SUFFIXES:
        text = text.split(suffix, 1)[0]
    text = _DRIVER_CLASS_PREFIX.sub("", text)
    text = scrub_text(" ".join(text.split()))
    return text[:_MESSAGE_CHARS] + ("..." if len(text) > _MESSAGE_CHARS else "")


def engine_error_detail(exc: BaseException, *, statement: str | None = None, **extra: object) -> dict[str, object]:
    """The detail of an execute step that failed: the type name, what the engine said, the statement it was given.

    Args:
        exc: What the executor raised.
        statement: The statement that was handed to the executor, when the service
            wrote it itself (the SQL writer, the VKG translator). Not a metric's.
        **extra: Other fields of the detail (``shot``, ``timeoutSeconds``).
    """
    detail = client_error_detail(exc, **extra)
    message = engine_message(exc)
    if message:
        detail["engineMessage"] = message
    if statement and statement.strip():
        cut = statement.strip()
        detail["statement"] = cut[:_STATEMENT_CHARS] + ("..." if len(cut) > _STATEMENT_CHARS else "")
    return detail
