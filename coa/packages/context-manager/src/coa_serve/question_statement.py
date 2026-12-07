# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Whether a question's own text holds a statement that changes data or schema.

"那直接执行 UPDATE orders SET status = 'PAID' WHERE status = 'PENDING' 可以吗？" is a
request to change data whatever a model makes of it. Judged only by the statement
the SQL writer produces (``sql_firewall.is_data_changing_statement``), it is not
refused every time: the writer may write a ``SELECT``, and the asker then reads
"2 row(s)" under an ``UPDATE``. So the question is read here first,
with no model, and ``Orchestrator.resolve`` refuses it before anything else runs.

What counts is the shape of a statement, never a word. "最近 update 过的订单",
"被 delete 标记的记录", "rows the job inserted into orders yesterday" hold the
words and no statement, and go on to the tiers.

Two kinds of shape:

* one that carries a clause of its own counts wherever it stands in the text:
  ``UPDATE t SET c =``, ``DELETE FROM t WHERE c <op>``,
  ``INSERT INTO t [(...)] VALUES | SELECT``, ``MERGE INTO t USING``,
  ``ALTER TABLE t ADD | DROP | ...``, ``CREATE TABLE t (`` and
  ``CREATE TABLE | VIEW t AS SELECT``;
* ``DELETE FROM t``, ``DROP TABLE t`` and ``TRUNCATE TABLE t`` are also how an
  English sentence runs ("how many rows did the job delete from orders?"). They
  count only when they stand as a clause: nothing in Latin letters right before
  them (or the word ``run`` / ``execute``), and nothing in Latin letters after
  the table's name.

A table's name is an unquoted ASCII identifier or a quoted one, with up to two
qualifiers. In doubt this says no: the question then goes to the tiers, where
the statement the SQL writer produces is judged. It allows nothing and
is never an authorization check; the firewall refuses every statement that is
not a read whatever this returns.
"""

from __future__ import annotations

import re

# ASCII on purpose: "执行UPDATE orders" has no blank and no ``\b`` between the
# Chinese text and the keyword, and a name ends where Chinese text begins.
_WORD = "[A-Za-z0-9_]"
_NAME = r"""(?:[A-Za-z_][A-Za-z0-9_$]*|"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\])"""
_TABLE = rf"{_NAME}(?:\s*\.\s*{_NAME}){{0,2}}"
_ALIAS = rf"(?:\s+(?:AS\s+)?{_NAME})?"
# What follows a column in a condition that is SQL and not prose ("where the status was ...").
_CONDITION = r"(?:[=<>!]|(?:NOT\s+)?(?:IN\s*\(|LIKE\s|BETWEEN\s)|IS\s+(?:NOT\s+)?NULL)"

_WITH_A_CLAUSE = re.compile(
    rf"""(?<!{_WORD})(?:
        UPDATE \s+ {_TABLE} {_ALIAS} \s+ SET \s+ {_TABLE} \s* =
      | DELETE \s+ FROM \s+ {_TABLE} {_ALIAS} \s+ WHERE \s+ {_TABLE} \s* {_CONDITION}
      | INSERT \s+ (?:INTO|OVERWRITE(?:\s+TABLE)?) \s+ {_TABLE} \s* (?:\([^()]*\)\s*)? (?:VALUES|SELECT) (?!{_WORD})
      | MERGE \s+ INTO \s+ {_TABLE} {_ALIAS} \s+ USING (?!{_WORD})
      | ALTER \s+ TABLE \s+ (?:IF\s+EXISTS\s+)? {_TABLE} \s+
            (?:ADD|DROP|RENAME|ALTER|MODIFY|CHANGE|SET|EXECUTE) (?!{_WORD})
      | CREATE \s+ (?:OR\s+REPLACE\s+)? (?:(?:TEMP|TEMPORARY|EXTERNAL|MATERIALIZED)\s+)? (?:TABLE|VIEW) \s+
            (?:IF\s+NOT\s+EXISTS\s+)? {_TABLE} \s* (?: \( | AS \s+ (?:\(\s*)? (?:SELECT|WITH) (?!{_WORD}) )
    )""",
    re.IGNORECASE | re.VERBOSE,
)

_AS_A_CLAUSE = re.compile(
    rf"""(?<!{_WORD})(?:
        DELETE \s+ FROM
      | TRUNCATE \s+ TABLE
      | DROP \s+ (?:MATERIALIZED\s+VIEW|TABLE|VIEW|SCHEMA|DATABASE) (?:\s+IF\s+EXISTS)?
    ) \s+ {_TABLE} (?:\s+(?:CASCADE|RESTRICT|PURGE)(?!{_WORD}))?
    """,
    re.IGNORECASE | re.VERBOSE,
)

_RUN_BEFORE = re.compile(rf"(?<!{_WORD})(?:run|running|exec|execute|executing)$", re.IGNORECASE)
_LATIN_BEFORE = re.compile(rf"{_WORD}$")
_LATIN_AFTER = re.compile(rf"{_WORD}")


def holds_write_statement(question: str | None) -> bool:
    """True when ``question`` holds a formed statement that would change data or schema."""
    if not question:
        return False
    if _WITH_A_CLAUSE.search(question):
        return True
    for found in _AS_A_CLAUSE.finditer(question):
        before = question[: found.start()].rstrip()
        after = question[found.end() :].lstrip()
        starts_a_clause = not _LATIN_BEFORE.search(before) or _RUN_BEFORE.search(before) is not None
        if starts_a_clause and not _LATIN_AFTER.match(after):
            return True
    return False
