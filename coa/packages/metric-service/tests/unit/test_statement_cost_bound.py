# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A metric expression the parser cannot read within its bound is not accepted, and validating it ends.

``coa_common.sql_parse_limits`` bounds sqlglot's parser. This package imports
sqlglot late (Lambda cold start), so each function of the validator that parses
puts the bound in place first. The statements below make sqlglot 30.8 spin; the
calls run under a signal alarm, so a parser that spins fails in seconds.
"""

from __future__ import annotations

import ast
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import coa_metrics
import pytest
import sqlglot
import sqlglot.parser
import sqlglot.tokens
from coa_common import sql_parse_limits
from coa_metrics.validator import check_data_modifying, check_select_shape, validate_metric

pytestmark = pytest.mark.unit

NEVER_RETURNED = "SELECT name FROM customers AS t (name, NOT ssn)"
NEVER_RETURNED_IN_A_CTE = "WITH c (name, NOT ssn) AS (SELECT name, ssn FROM customers) SELECT name FROM c"
DOUBLES_PER_LEVEL = "SELECT name FROM customers WHERE tags = " + "ARRAY[" * 40 + "1" + "]" * 40
TOO_COSTLY = (NEVER_RETURNED, NEVER_RETURNED_IN_A_CTE, DOUBLES_PER_LEVEL)
DIALECTS = ("TRINO", "POSTGRESQL", "REDSHIFT", "MYSQL", "")

SRC = Path(coa_metrics.__file__).parent


class DidNotEnd(BaseException):
    """Not an ``Exception``: no handler of the code under test may swallow it."""


@contextmanager
def must_end(seconds: float = 20.0) -> Iterator[None]:
    """Fail the test when its body is still running after ``seconds`` (main thread only)."""

    def stop(*_: object) -> None:
        raise DidNotEnd(f"still running after {seconds} s")

    previous = signal.signal(signal.SIGALRM, stop)
    outer, _ = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, outer)  # an alarm around this one goes on
        signal.signal(signal.SIGALRM, previous)


@pytest.fixture(autouse=True)
def _every_test_here_ends() -> Iterator[None]:
    with must_end(60.0):
        yield


@pytest.fixture
def no_bound_yet():
    """As in a Lambda that has parsed nothing so far: sqlglot as it was imported."""
    for owner, name in (
        (sqlglot.tokens.Tokenizer, "tokenize"),
        (sqlglot.parser.Parser, "_parse"),
        (sqlglot.parser.Parser, "_advance"),
    ):
        setattr(owner, name, sql_parse_limits._original(owner, name))
    yield
    sql_parse_limits.install()


def _metric(sql: str, dialect: str) -> dict:
    return {
        "name": "customers",
        "dataSourceId": "ds-1",
        "sourceTable": "customers",
        "expression": {"dialects": [{"dialect": dialect or "TRINO", "expression": sql}]},
    }


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
class TestTheValidator:
    def test_the_metric_is_not_valid(self, no_bound_yet, sql, dialect):
        with must_end():
            result = validate_metric(_metric(sql, dialect))
        assert not result.valid
        assert "sql_syntax" in [error["check"] for error in result.errors]

    def test_the_shape_check_refuses_it(self, no_bound_yet, sql, dialect):
        with must_end():
            assert check_select_shape(sql, dialect) is not None

    def test_the_data_change_check_ends_and_leaves_it_to_the_shape_check(self, no_bound_yet, sql, dialect):
        with must_end():
            assert check_data_modifying(sql, dialect) is None


def test_an_ordinary_expression_is_still_valid(no_bound_yet):
    sql = "SELECT region, SUM(amount) AS total FROM orders WHERE status = 'paid' GROUP BY region"
    for dialect in DIALECTS:
        result = validate_metric(_metric(sql, dialect))
        assert [error["check"] for error in result.errors if error["check"].startswith("sql_")] == []


def test_every_function_that_parses_puts_the_bound_in_place_first():
    """A new call of the parser in this package fails this until the function bounds the parser before it."""
    parses = {"parse", "parse_one", "transpile", "tokenize"}
    seen = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
            parse_lines = [
                call.lineno
                for call in calls
                if isinstance(call.func, ast.Attribute)
                and call.func.attr in parses
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "sqlglot"
            ]
            if not parse_lines:
                continue
            bound_lines = [
                call.lineno for call in calls if isinstance(call.func, ast.Name) and call.func.id == "_bound_the_parser"
            ]
            seen.append(function.name)
            assert bound_lines and min(bound_lines) < min(parse_lines), f"{path.name}:{function.name}"
    assert sorted(seen) == ["check_data_modifying", "check_select_shape", "validate_metric"]
