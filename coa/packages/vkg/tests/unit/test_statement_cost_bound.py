# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The translation server reads no statement that costs sqlglot's parser more than its bound.

The image holds no ``coa_common``, so ``sql_parse_limits.py`` beside
``translate-server.py`` is a copy of ``coa_common/sql_parse_limits.py`` and the
server puts the bound in place when it starts. The statements below make sqlglot
30.8 spin; every test runs under a signal alarm, so a parser that spins fails in
seconds.
"""

from __future__ import annotations

import ast
import importlib.util
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlglot
import sqlglot.parser

pytestmark = pytest.mark.unit

VKG = Path(__file__).parent.parent.parent
SERVER = VKG / "translate-server.py"

# The same module object as the other tests of the server (see test_translate_internals.py).
if "translate_server" in sys.modules:
    translate_server = sys.modules["translate_server"]
else:
    _spec = importlib.util.spec_from_file_location("translate_server", SERVER)
    assert _spec is not None and _spec.loader is not None
    translate_server = importlib.util.module_from_spec(_spec)
    sys.modules["translate_server"] = translate_server
    _spec.loader.exec_module(translate_server)

NEVER_RETURNED = "SELECT name FROM customers AS t (name, NOT ssn)"
NEVER_RETURNED_IN_A_CTE = "WITH c (name, NOT ssn) AS (SELECT name, ssn FROM customers) SELECT name FROM c"
DOUBLES_PER_LEVEL = "SELECT name FROM customers WHERE tags = " + "ARRAY[" * 40 + "1" + "]" * 40
TOO_COSTLY = (NEVER_RETURNED, NEVER_RETURNED_IN_A_CTE, DOUBLES_PER_LEVEL)


class DidNotEnd(BaseException):
    """Not an ``Exception``: no handler of the code under test may swallow it."""


@pytest.fixture(autouse=True)
def _every_test_here_ends() -> Iterator[None]:
    def stop(*_: object) -> None:
        raise DidNotEnd("still running after 30 s")

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 30.0)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_the_file_beside_the_server_is_the_shared_module_byte_for_byte():
    shared = VKG.parent.parent / "libs" / "common" / "src" / "coa_common" / "sql_parse_limits.py"
    assert (VKG / "sql_parse_limits.py").read_bytes() == shared.read_bytes(), (
        "copy libs/common/src/coa_common/sql_parse_limits.py to packages/vkg/sql_parse_limits.py"
    )


def test_the_image_takes_the_file():
    assert "COPY --chown=ontop:ontop sql_parse_limits.py /app/sql_parse_limits.py" in (VKG / "Dockerfile").read_text()
    assert "!sql_parse_limits.py" in (VKG / ".dockerignore").read_text().splitlines()


def test_the_server_puts_the_bound_on_the_parser_when_it_starts():
    limits = translate_server.sql_parse_limits
    assert Path(limits.__file__) == VKG / "sql_parse_limits.py"
    for name in ("_parse", "_advance"):
        assert getattr(sqlglot.parser.Parser, name).__module__ == limits.__name__, name
    with pytest.raises(limits.StatementTooCostlyError):
        sqlglot.parse_one(DOUBLES_PER_LEVEL, read="postgres")


def test_a_sqlglot_the_bound_cannot_be_put_on_does_not_keep_the_server_from_starting(monkeypatch, caplog):
    """sqlglot is not pinned in this image: the server says so in its log and serves."""

    def refuse() -> None:
        raise RuntimeError("sqlglot does not move its parser through the step count")

    monkeypatch.setattr(translate_server.sql_parse_limits, "install", refuse)
    spec = importlib.util.spec_from_file_location("translate_server_started_again", SERVER)
    assert spec is not None and spec.loader is not None
    with caplog.at_level("ERROR", logger="vkg-translate"):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    assert "no bound on the cost of parsing a statement" in caplog.text


@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
class TestThePlacesThatParse:
    """Each leaves the statement as it is, at once; the data service's firewall refuses it before anything runs."""

    def test_the_rewrite_of_h2_functions(self, sql):
        assert translate_server._rewrite_h2_functions(sql) == sql

    @pytest.mark.parametrize("target", ["trino", "postgres", "mysql", "tsql", "redshift"])
    def test_the_translation_to_the_engine_s_dialect(self, sql, target):
        assert translate_server._translate_dialect(sql, "postgres", target) == sql

    def test_the_table_references(self, sql):
        assert translate_server._extract_table_refs(sql) == []


def test_every_place_of_the_server_that_parses_is_held_here():
    parses = {"parse", "parse_one", "transpile", "tokenize"}
    found = set()
    for function in ast.walk(ast.parse(SERVER.read_text())):
        if isinstance(function, ast.FunctionDef) and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr in parses
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "sqlglot"
            for call in ast.walk(function)
        ):
            found.add(function.name)
    assert found == {"_rewrite_h2_functions", "_translate_dialect", "_extract_table_refs"}
