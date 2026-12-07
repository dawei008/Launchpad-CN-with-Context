#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Does an engine get what the SQL firewall judged? Measured over every statement the tests hold.

The firewall judges the tree the parser reads from a statement, and an engine
reads text. This script measures how far the two are apart, and checks that for
a caller with a table or column restriction they are not apart at all: what such
a caller's statement runs as is the text written from the judged tree
(``coa_serve.tier2.engine_text``, ``coa_serve.tier2.judged_statement``).

Run it after every upgrade of the parser (sqlglot), and before a release that
touches the firewall::

    cd coa && uv run --frozen python scripts/firewall_text_and_tree.py

It reads no data source and no credentials. Three parts:

1. **The text and the tree.** Each statement is read as Trino, written out again
   from its tree, and the two texts are compared word by word. The kinds, from
   harmless to not: the same words; the same but for comments; another spelling
   (``!=`` / ``<>``); rewritten by the writer (``INTERVAL '7 days'`` /
   ``INTERVAL '7' DAY``); *a name of the text that is no name of what was
   written* (the unit of ``date_trunc(ssn, d)``); *a SELECT of the text that is
   not in what was written* (an argument the parser dropped); cannot be written
   as judged. The last three are what a check on the tree does not see.
2. **The engines.** For the text each directly connected engine is handed (the
   tree prepared by the engine's adapter, capped, written in its dialect): how
   many can be written for anyone, and how many of those for a caller whose
   grant is judged on the written tree (the others go to Athena for such a caller).
3. **What runs.** Every statement is put to the firewall as a restricted caller's.
   One that is allowed is written for Athena and for each direct engine and
   judged there. A text that is sent must be exactly what the writer writes for
   the judged tree, hold no bare word and no SELECT that tree does not, and the
   tree must hold only recognized parts. A statement that breaks this is
   printed, and the script ends with status 1.

The statements: every string constant in the test and source trees that reads
as a query, the two censuses the attack tests generate (each function the parser
knows with a denied column in each argument position; each keyword called as a
function), and the ordinary questions of ``tests/unit/ordinary_questions.py``.
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import logging
import os
import re
import sys
from pathlib import Path

COA = Path(__file__).resolve().parents[1]
SERVE = COA / "packages" / "context-manager"

# The service reads its deployment names at import; none is used here.
for _name, _value in {
    "SCL_DISABLE_CEDAR": "true",
    "AWS_REGION": "cn-northwest-1",
    "AWS_DEFAULT_REGION": "cn-northwest-1",
    "SSM_PREFIX": "/premise-check",
    "ATHENA_WORKGROUP_PREFIX": "premise-check-",
}.items():
    os.environ.setdefault(_name, _value)
sys.path[:0] = [str(SERVE / "src"), str(COA / "libs" / "common" / "src")]

import sqlglot  # noqa: E402
import sqlglot.errors  # noqa: E402
import structlog  # noqa: E402
from coa_common.sql_function_allowlist import ALLOWED_PLAIN_FUNCTIONS  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.dialects.trino import Trino  # noqa: E402
from sqlglot.tokens import TokenType  # noqa: E402

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
logging.disable(logging.CRITICAL)

from coa_serve.clients.composite_executor import _write_for_engine  # noqa: E402
from coa_serve.clients.db_adapters import get_adapter  # noqa: E402
from coa_serve.tier2.engine_text import more_than_the_tree, write_for_engine  # noqa: E402
from coa_serve.tier2.identifier_rules import IdentifierComparison  # noqa: E402
from coa_serve.tier2.judged_statement import unrecognized_part  # noqa: E402
from coa_serve.tier2.registered_relations import RegisteredRelations  # noqa: E402
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError  # noqa: E402

ENGINES = ("POSTGRESQL", "MYSQL", "SQLSERVER", "REDSHIFT")
_QUERY = re.compile(r"\s*(\(\s*)*(WITH|SELECT)\b", re.IGNORECASE)
_SCANNED = ("packages/*/tests", "packages/*/src", "libs/*/tests", "tests", "e2e-cn")

SAME, COMMENTS, SPELLING, REWRITTEN = "same words", "same but for comments", "another spelling", "rewritten"
NAME_LOST = "a name of the text is no name of what is written"
QUERY_LOST = "a SELECT of the text is not in what is written"
NOT_WRITTEN = "cannot be written as judged"
UNREADABLE, PARSER_FAILED, NO_QUERY = "does not parse", "the parser fails (not a parse error)", "not a query"
KINDS = (SAME, COMMENTS, SPELLING, REWRITTEN, NAME_LOST, QUERY_LOST, NOT_WRITTEN, UNREADABLE, PARSER_FAILED, NO_QUERY)


# ── the statements ──────────────────────────────────────────────────────────


def scanned_statements() -> set[str]:
    """Every string constant under the scanned trees that reads as a query."""
    found: set[str] = set()
    for pattern in _SCANNED:
        for root in sorted(COA.glob(pattern)):
            for path in sorted(root.rglob("*.py")):
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                except (SyntaxError, UnicodeDecodeError):
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and _QUERY.match(node.value):
                        found.add(node.value)
    return found


def census_statements() -> set[str]:
    """The censuses: a denied column in every place of every call, every keyword called as a function."""
    names = set(Trino.Parser.FUNCTIONS) | set(Trino.Parser.FUNCTION_PARSERS)
    names |= {name.upper() for name in ALLOWED_PLAIN_FUNCTIONS}
    fillers = ["a", "b", "c", "d"]
    found: set[str] = set()
    for name in sorted(names):
        for count in range(1, 5):
            for position in range(count):
                arguments = fillers[:count]
                arguments[position] = "ssn"
                found.add(f"SELECT {name}({', '.join(arguments)}) FROM customers")
    words = {word.strip() for word in Trino.Tokenizer.KEYWORDS if word.strip().replace("_", "").isalpha()}
    for word in sorted(words):
        found.add(f"SELECT {word}(ssn) FROM customers")
        found.add(f"SELECT {word}(name, ssn) FROM customers")
    return found


# ── 1. the text and the tree ────────────────────────────────────────────────


def _words(sql: str, dialect: str) -> tuple[list[tuple[str, str]], collections.Counter, int, bool]:
    """The tokens of ``sql`` as compared, its bare names, its SELECT count, and whether it holds a comment."""
    tokens = sqlglot.tokenize(sql, read=dialect)
    compared: list[tuple[str, str]] = []
    names: collections.Counter = collections.Counter()
    selects = 0
    comments = False
    for position, token in enumerate(tokens):
        comments = comments or bool(token.comments)
        if token.token_type == TokenType.SEMICOLON:
            continue
        kind = token.token_type.name
        text = token.text if kind in ("STRING", "IDENTIFIER") else token.text.lower()
        compared.append((kind, text))
        selects += token.token_type == TokenType.SELECT
        calls = position + 1 < len(tokens) and tokens[position + 1].token_type == TokenType.L_PAREN
        if kind == "IDENTIFIER" or (kind == "VAR" and not calls):
            names[token.text.lower()] += 1
    return compared, names, selects, comments


def text_and_tree(sql: str, dialect: str = "trino") -> tuple[str, str]:
    """The kind of difference between ``sql`` and what is written from its tree, and that text (or the reason)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError) as error:
        return UNREADABLE, type(error).__name__
    except Exception as error:  # the parser's own failures are a kind to count
        return PARSER_FAILED, type(error).__name__
    if not isinstance(tree, exp.Query):
        return NO_QUERY, type(tree).__name__
    try:
        written, _ = write_for_engine(tree, dialect, judged=True)
    except (sqlglot.errors.SqlglotError, UnsafeSQLError) as error:
        return NOT_WRITTEN, str(error)[:60]
    except Exception as error:
        return NOT_WRITTEN, type(error).__name__
    try:
        before, names_before, selects_before, comments = _words(sql, dialect)
        after, names_after, selects_after, _ = _words(written, dialect)
    except sqlglot.errors.SqlglotError as error:
        return NOT_WRITTEN, type(error).__name__
    if before == after:
        return (COMMENTS if comments else SAME), written
    if selects_before > selects_after:
        return QUERY_LOST, written
    if names_before - names_after:
        return NAME_LOST, written
    constants = [[text.lower() for kind, text in words if kind in ("STRING", "NUMBER")] for words in (before, after)]
    if names_before == names_after and sorted(constants[0]) == sorted(constants[1]):
        return SPELLING, written
    return REWRITTEN, written


# ── 2. the engines ──────────────────────────────────────────────────────────


def for_engine(sql: str, engine: str) -> str:
    """Whether the Trino statement ``sql`` is written for ``engine`` as the router writes it, and for whom."""
    adapter = get_adapter(engine)
    try:
        _write_for_engine(sql, adapter, max_rows=1001)
    except Exception:
        return "not written for the engine (to Athena, for anyone)"
    try:
        _write_for_engine(sql, adapter, max_rows=1001, judged=True)
    except Exception:
        return "written for anyone, not for a judged caller (to Athena)"
    return "written for anyone and for a judged caller"


# ── 3. what runs ────────────────────────────────────────────────────────────


class _EveryRelationRegistered(RegisteredRelations):
    def match(self, table: exp.Table, comparison: IdentifierComparison) -> tuple[str | None, tuple]:
        return None, ()


GRANTS = {
    "a restriction no statement touches": {"columnDenylist": {"zz_restricted_table": ["zz_denied_column"]}},
    "customers.ssn denied": {"columnDenylist": {"customers": ["ssn"]}},
}
_HOW = {"identifier_comparison": IdentifierComparison.BY_CASE, "registered_relations": _EveryRelationRegistered()}


def _as_judged(firewall: SQLFirewall, tree: exp.Expression, text: str, grant: dict, dialect: str) -> str | None:
    """Why ``text``, sent for a restricted caller, is not the judged ``tree`` written out; None when it is."""
    try:
        if tree.sql(dialect=dialect, identify=False, comments=False) != text:
            return "is not what the writer writes for the judged tree"
    except Exception as error:
        return f"cannot be written from its tree ({type(error).__name__})"
    more = more_than_the_tree(text, tree, dialect)
    if more is not None:
        return f"holds {more} that is not in the judged tree"
    part = unrecognized_part(tree)
    if part is not None:
        return f"was written from a tree with a part that is not recognized: {part}"
    again = firewall.judge_for_engine(tree, text, grant, "ns", dialect, **_HOW)
    if again.denied or again.authorized_sql != text:
        return "is judged differently the second time"
    return None


def what_runs(firewall: SQLFirewall, sql: str, grant: dict) -> tuple[str, list[str], dict[str, str]]:
    """``sql`` as a restricted caller's: the verdict, what breaks the rule, and what happens at each engine."""
    try:
        result = firewall.evaluate(sql, grant, "ns", "trino", **_HOW)
    except UnsafeSQLError:
        return "unsafe", [], {}
    except Exception as error:
        return "raised", [f"evaluate raised {type(error).__name__}"], {}
    if result.denied:
        return "refused", [], {}
    broken: list[str] = []
    engines: dict[str, str] = {}
    for engine in ("ATHENA", *ENGINES):
        dialect = "trino" if engine == "ATHENA" else get_adapter(engine).sqlglot_dialect
        try:
            if engine == "ATHENA":
                judged_tree = sqlglot.parse_one(result.authorized_sql, read="trino")
                text, tree = write_for_engine(judged_tree, "trino", max_rows=1000, judged=True)
            else:
                text, tree = _write_for_engine(result.authorized_sql, get_adapter(engine), max_rows=1001, judged=True)
        except (sqlglot.errors.SqlglotError, UnsafeSQLError):
            engines[engine] = "refused" if engine == "ATHENA" else "to Athena"
            continue
        except Exception as error:
            engines[engine] = "raised"
            broken.append(f"writing for {engine} raised {type(error).__name__}")
            continue
        verdict = firewall.judge_for_engine(tree, text, grant, "ns", dialect, **_HOW)
        engines[engine] = "refused" if verdict.denied else "sent"
        if not verdict.denied:
            why = _as_judged(firewall, tree, text, grant, dialect)
            if why:
                broken.append(f"the text for {engine} {why}")
    return "allowed", broken, engines


# ── the report ──────────────────────────────────────────────────────────────


def main() -> int:
    """Measure, print, and say whether what runs is what was judged."""
    cli = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    cli.add_argument("--json", metavar="FILE", help="also write the numbers to FILE")
    cli.add_argument("--show", metavar="KIND", help="print statements of one kind of part 1 (a prefix is enough)")
    cli.add_argument("--limit", type=int, default=20, help="how many statements --show prints (default 20)")
    args = cli.parse_args()

    scanned, census = scanned_statements(), census_statements()
    statements = sorted(scanned | census)
    print(
        f"sqlglot {sqlglot.__version__}; {len(statements)} statements "
        f"({len(scanned)} in files, {len(census)} generated)"
    )

    kinds: collections.Counter = collections.Counter()
    by_kind: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    writable: list[str] = []
    for sql in statements:
        kind, written = text_and_tree(sql)
        kinds[kind] += 1
        by_kind[kind].append((sql, written))
        if kind in (SAME, COMMENTS, SPELLING, REWRITTEN, NAME_LOST, QUERY_LOST):
            writable.append(sql)
    print("\n1. the text and the tree (read as Trino, written from the tree)")
    for kind in KINDS:
        print(f"   {kinds[kind]:6}  {kind}")

    engines: dict[str, collections.Counter] = {engine: collections.Counter() for engine in ENGINES}
    for sql in writable:
        for engine in ENGINES:
            engines[engine][for_engine(sql, engine)] += 1
    print(f"\n2. the engines (the {len(writable)} statements written above, as the router writes them)")
    for engine, counts in engines.items():
        print(f"   {engine:11}" + "; ".join(f"{count} {kind}" for kind, count in sorted(counts.items())))

    firewall = SQLFirewall()
    runs: dict[str, dict] = {}
    broken: list[tuple[str, str, str]] = []
    print("\n3. what runs for a restricted caller")
    for label, grant in GRANTS.items():
        verdicts: collections.Counter = collections.Counter()
        sent: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        for sql in statements:
            verdict, why, at_engines = what_runs(firewall, sql, grant)
            verdicts[verdict] += 1
            broken.extend((label, sql, reason) for reason in why)
            for engine, outcome in at_engines.items():
                sent[engine][outcome] += 1
        runs[label] = {"verdicts": dict(verdicts), "engines": {engine: dict(c) for engine, c in sent.items()}}
        print(f"   {label}: " + ", ".join(f"{count} {verdict}" for verdict, count in sorted(verdicts.items())))
        for engine, counts in sent.items():
            print(f"      {engine:11}" + ", ".join(f"{count} {outcome}" for outcome, count in sorted(counts.items())))
    print(f"   sent and not the judged tree written out: {len(broken)}")
    for label, sql, reason in broken[:40]:
        print(f"      [{label}] {reason}: {sql[:160]!r}")

    if args.show:
        chosen = [kind for kind in KINDS if kind.startswith(args.show)]
        for kind in chosen:
            print(f"\n{kind} ({kinds[kind]}):")
            for sql, written in by_kind[kind][: args.limit]:
                print(f"   {sql[:150]!r}\n      -> {written[:150]!r}")
    if args.json:
        numbers = {
            "sqlglot": sqlglot.__version__,
            "statements": len(statements),
            "kinds": {kind: kinds[kind] for kind in KINDS},
            "engines": {engine: dict(counts) for engine, counts in engines.items()},
            "runs": runs,
            "broken": len(broken),
        }
        Path(args.json).write_text(json.dumps(numbers, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
