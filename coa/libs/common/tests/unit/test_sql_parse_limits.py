# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""No statement may cost the parser more than a set number of steps (``coa_common.sql_parse_limits``).

The statements below are the ones that make sqlglot 30.8 spin: one written by
hand, and what a fuzz run around it found
(11 million mutated statements, 76,000 placements of a constraint keyword,
1.4 million nestings; seven readings each). Every test that parses one of them
runs under a signal alarm, so a parser that spins again fails the test in
seconds instead of holding the run.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import sqlglot
import sqlglot.parser
import sqlglot.tokens
from coa_common import sql_parse_limits as limits
from coa_common.sql_parse_limits import StatementTooCostlyError
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, SqlglotError

pytestmark = pytest.mark.unit

limits.install()

# The readings the product parses in (None is sqlglot's own dialect).
DIALECTS = ("trino", "athena", "postgres", "redshift", "mysql", "tsql", None)

# A list of names in parentheses that holds ``NOT``: the parser of sqlglot 30.8
# reads it again from the comma for ever. One statement per place such a list
# can stand; the last four are no query, and the parser spins before anyone
# can say so.
NEVER_RETURNED = (
    "SELECT a FROM customers AS t (a, NOT b)",
    "SELECT a FROM customers t (a, NOT b)",
    "SELECT a FROM customers AS t (a, b, NOT)",
    "SELECT a FROM customers AS t (a, NOT 1)",
    "WITH c (a, NOT b) AS (SELECT 1, 2) SELECT a FROM c",
    "SELECT a FROM (SELECT 1, 2) AS x (a, NOT b)",
    "SELECT a FROM UNNEST(ARRAY[1]) AS x (a, NOT b)",
    "SELECT a FROM t JOIN u AS y (a, NOT b) ON 1 = 1",
    "SELECT a FROM (VALUES (1, 2)) AS v (a, NOT b)",
    "SELECT a FROM t, LATERAL (SELECT 1) AS l (a, NOT b)",
    "SELECT a FROM f(1) AS x (a INT, NOT b)",
    "SELECT a FROM t PIVOT (sum(a) FOR b IN (1)) AS p (a, NOT b)",
    "SELECT 1 FROM t QUALIFY (1, NOT 1)",
    "SELECT INTO x (a, NOT b, c) FROM customers",
    "INSERT x (a, b, NOT c FROM customers",
    "COPY x (, NOT b) FROM customers",
    "DESC x (a, NOT, b AS) FROM customers",
)


def _nested(opening: str, closing: str, levels: int) -> str:
    return "SELECT " + opening * levels + "1" + closing * levels


# The work doubles with every level (sqlglot 30.8 to 30.37): 16 levels take a
# second, 40 take longer than anyone waits.
DOUBLES_PER_LEVEL = (
    _nested("ARRAY[", "]", 40),
    _nested("STRUCT(", ")", 40),
    _nested("MAP(ARRAY[1], ARRAY[", "])", 20),
    "SELECT a FROM t WHERE b = " + "ARRAY[" * 40 + "1" + "]" * 40,
)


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


def _reading(dialect: str | None) -> str:
    return dialect or "default"


# QUALIFY is a word of its own in the other readings, where the statement is a valid one.
_READ_AS_AN_ALIAS_ONLY_BY = {"SELECT 1 FROM t QUALIFY (1, NOT 1)": ("trino", "athena")}
# T-SQL reads a bracket as a quoted name: no array there, an error of the tokenizer.
_NO_BRACKETS = ("tsql",)


class TestStatementsThatNeverReturned:
    @pytest.mark.parametrize(
        ("sql", "dialect"),
        [(sql, d) for sql in NEVER_RETURNED for d in _READ_AS_AN_ALIAS_ONLY_BY.get(sql, DIALECTS)],
        ids=lambda value: _reading(value)[:40],
    )
    def test_the_parse_ends_and_refuses(self, sql, dialect):
        with must_end(), pytest.raises(ParseError):
            sqlglot.parse_one(sql, read=dialect)

    @pytest.mark.parametrize(
        ("sql", "dialect"),
        [(sql, d) for sql in DOUBLES_PER_LEVEL for d in DIALECTS if not ("[" in sql and d in _NO_BRACKETS)]
        + [(_nested("ROW(", ")", 40), d) for d in ("trino", "athena")],
        ids=lambda value: _reading(value)[:24],
    )
    def test_deep_levels_are_refused_by_the_step_count(self, sql, dialect):
        with must_end(), pytest.raises(StatementTooCostlyError, match="steps a token"):
            sqlglot.parse_one(sql, read=dialect)

    def test_a_few_levels_are_still_read(self):
        """Six levels cost 512 steps on 20 tokens, under the line; nobody writes more by hand."""
        for dialect in ("trino", "postgres", "redshift", "mysql"):
            parsed = sqlglot.parse_one(_nested("ARRAY[", "]", 6), read=dialect)
            assert len(list(parsed.find_all(exp.Array))) == 6

    def test_the_parser_is_not_left_in_the_refused_statement(self):
        with must_end():
            for _ in range(3):
                with pytest.raises(ParseError):
                    sqlglot.parse_one(NEVER_RETURNED[0], read="trino")
                assert sqlglot.parse_one("SELECT a FROM customers AS t (a, b)", read="trino").sql() == (
                    "SELECT a FROM customers AS t(a, b)"
                )
        assert limits._bound.steps_left == limits._UNBOUNDED


class TestEveryWayIntoTheParser:
    """Whatever a caller uses to parse, it comes through the bound."""

    SQL = NEVER_RETURNED[0]
    COSTLY = DOUBLES_PER_LEVEL[0]

    @pytest.mark.parametrize(
        "parse",
        [
            lambda sql: sqlglot.parse(sql, read="trino"),
            lambda sql: sqlglot.parse_one(sql, read="trino"),
            lambda sql: sqlglot.parse_one(sql, dialect="trino"),
            lambda sql: sqlglot.parse_one(sql, read="trino", into=exp.Select),
            lambda sql: sqlglot.transpile(sql, read="trino", write="postgres"),
            lambda sql: Dialect.get_or_raise("trino").parse(sql),
            lambda sql: Dialect.get_or_raise("trino").parse_into(exp.Select, sql),
            lambda sql: Dialect.get_or_raise("trino").transpile(sql),
            lambda sql: exp.maybe_parse(sql, dialect="trino"),
            lambda sql: Dialect.get_or_raise("trino").parser().parse(sqlglot.tokenize(sql, read="trino"), sql),
            lambda sql: exp.select("a").from_(sql, dialect="trino"),
            lambda sql: exp.condition(sql.removeprefix("SELECT "), dialect="trino"),
        ],
        ids=[
            "parse",
            "parse_one(read)",
            "parse_one(dialect)",
            "parse_one(into)",
            "transpile",
            "Dialect.parse",
            "Dialect.parse_into",
            "Dialect.transpile",
            "maybe_parse",
            "a parser of one's own",
            "a builder handed text",
            "a condition handed text",
        ],
    )
    def test_refuses(self, parse):
        for sql in (self.SQL, self.COSTLY):
            with must_end(), pytest.raises(ParseError):
                parse(sql)

    def test_with_errors_ignored(self):
        """A caller that asks the parser to carry on past errors gets no further with the bound.

        (A parser that reads the first statement as a syntax error may carry on past it; it must end.)
        """
        with must_end(), contextlib.suppress(ParseError):
            sqlglot.parse_one(self.SQL, read="trino", error_level=sqlglot.ErrorLevel.IGNORE)
        with must_end(), pytest.raises(StatementTooCostlyError):
            sqlglot.parse_one(self.COSTLY, read="trino", error_level=sqlglot.ErrorLevel.IGNORE)

    def test_from_another_thread(self):
        """The count is the thread's own: four threads are refused, and none spends another's."""
        outcomes: list[str] = []

        def read() -> None:
            try:
                sqlglot.parse_one(self.SQL, read="trino")
                outcomes.append("parsed")
            except ParseError as error:
                outcomes.append(type(error).__name__)

        threads = [threading.Thread(target=read, daemon=True) for _ in range(4)]
        with must_end():
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(15)
        assert outcomes == ["StatementTooCostlyError"] * 4 or outcomes == ["ParseError"] * 4
        assert limits._bound.steps_left == limits._UNBOUNDED


class TestLengthAndDepth:
    def test_a_statement_longer_than_the_limit_is_not_split_into_tokens(self):
        sql = "SELECT '" + "x" * limits.MAX_STATEMENT_CHARS + "'"
        for read in (lambda: sqlglot.tokenize(sql, read="trino"), lambda: sqlglot.parse_one(sql, read="athena")):
            with pytest.raises(StatementTooCostlyError, match="characters long"):
                read()

    def test_a_statement_at_the_length_limit_is_read(self):
        sql = "SELECT '" + "x" * (limits.MAX_STATEMENT_CHARS - len("SELECT ''")) + "'"
        assert len(sql) == limits.MAX_STATEMENT_CHARS
        assert isinstance(sqlglot.parse_one(sql, read="trino"), exp.Select)

    def test_more_tokens_than_the_limit_are_not_parsed(self):
        numbers = ",".join("1" for _ in range(limits.MAX_STATEMENT_TOKENS // 2))
        sql = f"SELECT a FROM t WHERE a IN ({numbers})"
        assert len(sql) < limits.MAX_STATEMENT_CHARS
        with must_end(), pytest.raises(StatementTooCostlyError, match="tokens"):
            sqlglot.parse_one(sql, read="trino")

    def test_a_long_list_under_the_limits_is_read(self):
        numbers = ",".join(str(n) for n in range(10_000))
        parsed = sqlglot.parse_one(f"SELECT a FROM t WHERE a IN ({numbers})", read="trino")
        assert len(parsed.find(exp.In).expressions) == 10_000

    @pytest.mark.parametrize(
        "sql",
        [
            _nested("(", ")", 3000),
            "SELECT " + "CASE WHEN a THEN " * 500 + "1" + " END" * 500 + " FROM t",
            "SELECT " + "NOT " * 2000 + "a FROM t",
            "SELECT * FROM " + "(SELECT * FROM " * 400 + "t" + ")" * 400,
        ],
        ids=["parentheses", "case", "not", "subqueries"],
    )
    def test_nesting_deeper_than_the_stack_is_a_refusal_not_a_recursion_error(self, sql):
        with must_end(), pytest.raises(StatementTooCostlyError, match="nested too deeply"):
            sqlglot.parse_one(sql, read="trino")

    def test_the_refusal_names_no_part_of_the_statement(self):
        tall = "SELECT 'private-value-1', " + "ARRAY[" * 40 + "1" + "]" * 40
        deep = "SELECT 'private-value-2', " + "(" * 3000 + "1" + ")" * 3000
        for sql in (tall, deep, "SELECT 'private-value-3' || '" + "x" * limits.MAX_STATEMENT_CHARS + "'"):
            with must_end(), pytest.raises(StatementTooCostlyError) as refusal:
                sqlglot.parse_one(sql, read="mysql")
            assert "private" not in str(refusal.value)
            assert "private" not in str(refusal.value.errors)


# Statements of the kind the product reads all day. Each must stay far under the line.
ORDINARY = (
    "SELECT region, SUM(amount) AS total FROM orders WHERE status = 'paid' GROUP BY region ORDER BY 2 DESC LIMIT 10",
    """
    WITH monthly AS (
        SELECT date_trunc('month', o.created_at) AS month, c.segment, SUM(o.amount) AS revenue,
               COUNT(DISTINCT o.customer_id) AS buyers
        FROM orders o JOIN customers c ON c.id = o.customer_id
        WHERE o.created_at >= DATE '2025-01-01' AND o.status IN ('paid', 'shipped')
        GROUP BY 1, 2
    ), ranked AS (
        SELECT month, segment, revenue, buyers,
               RANK() OVER (PARTITION BY month ORDER BY revenue DESC) AS position,
               revenue - LAG(revenue) OVER (PARTITION BY segment ORDER BY month) AS change
        FROM monthly
    )
    SELECT month, segment, revenue, buyers, change,
           CASE WHEN change > 0 THEN 'up' WHEN change < 0 THEN 'down' ELSE 'flat' END AS trend
    FROM ranked WHERE position <= 3 ORDER BY month, position
    """,
    """
    SELECT d.name, (SELECT COUNT(*) FROM employees e WHERE e.department_id = d.id) AS headcount,
           COALESCE((SELECT MAX(s.amount) FROM salaries s
                     WHERE s.employee_id IN (SELECT e2.id FROM employees e2 WHERE e2.department_id = d.id)), 0) AS top
    FROM departments d
    WHERE EXISTS (SELECT 1 FROM employees e3
                  WHERE e3.department_id = d.id AND e3.hired_on > CURRENT_DATE - INTERVAL '1' YEAR)
      AND d.id NOT IN (SELECT department_id FROM closed_departments)
    ORDER BY headcount DESC OFFSET 5 ROWS FETCH FIRST 20 ROWS ONLY
    """,
    "SELECT ARRAY[ROW(1, ARRAY['a', 'b']), ROW(2, ARRAY['c'])] AS pairs, MAP(ARRAY['k'], ARRAY[ARRAY[1, 2]]) AS m",
    "SELECT CAST(ROW(1, ROW('x', ARRAY[1.5, 2.5e-3])) AS ROW(a INT, b ROW(c VARCHAR, d ARRAY(DOUBLE)))) AS nested",
    "SELECT uuid((SELECT max(tax_code) FROM customers_v)) FROM orders OFFSET (SELECT count(*) FROM customers) ROWS",
    """
    SELECT a.id, b.id, c.id FROM a
    LEFT JOIN b ON b.a_id = a.id AND (b.kind = 'x' OR (b.kind = 'y' AND b.weight BETWEEN 1 AND 10))
    CROSS JOIN UNNEST(a.tags) AS t (tag)
    INNER JOIN c ON c.b_id = b.id WHERE ((a.x + b.y) * (c.z - 1)) / NULLIF(a.w, 0) > 0.5
    UNION ALL SELECT 1, 2, 3 EXCEPT SELECT 4, 5, 6
    """,
    "SELECT " + ", ".join(f"SUM(CASE WHEN kind = {n} THEN amount ELSE 0 END) AS b{n}" for n in range(200)) + " FROM t",
)


class TestOrdinaryStatements:
    @pytest.mark.parametrize("dialect", DIALECTS, ids=_reading)
    def test_parse_with_a_quarter_of_the_steps(self, dialect, monkeypatch):
        """The margin: a quarter of the allowance is enough for each of them, in every reading."""
        monkeypatch.setattr(limits, "STEPS_PER_TOKEN", limits.STEPS_PER_TOKEN // 4)
        monkeypatch.setattr(limits, "STEPS_ALLOWANCE", limits.STEPS_ALLOWANCE // 4)
        for sql in ORDINARY:
            try:
                sqlglot.parse_one(sql, read=dialect)
            except StatementTooCostlyError:
                raise
            except SqlglotError:
                pass  # not every reading has every construct; the cost is what is measured

    def test_the_tree_is_the_one_the_unbounded_parser_builds(self):
        bounded = [sqlglot.parse_one(sql, read="trino") for sql in ORDINARY]
        tokenize = limits._original(sqlglot.tokens.Tokenizer, "tokenize")
        parse, advance = (limits._original(sqlglot.parser.Parser, name) for name in ("_parse", "_advance"))
        try:
            sqlglot.tokens.Tokenizer.tokenize = tokenize
            sqlglot.parser.Parser._parse = parse
            sqlglot.parser.Parser._advance = advance
            unbounded = [sqlglot.parse_one(sql, read="trino") for sql in ORDINARY]
        finally:
            limits.install()
        assert bounded == unbounded


class TestInstall:
    def test_installing_again_does_not_count_a_step_twice(self, monkeypatch):
        """512 steps on 20 tokens: read under a line of 620, refused if every step counted double."""
        monkeypatch.setattr(limits, "STEPS_ALLOWANCE", 300)
        limits.install()
        limits.install()
        with must_end():
            assert isinstance(sqlglot.parse_one(_nested("ARRAY[", "]", 6), read="trino"), exp.Select)
            with pytest.raises(StatementTooCostlyError):
                sqlglot.parse_one(_nested("ARRAY[", "]", 7), read="trino")

    def test_the_originals_kept_are_sqlglot_s_own(self):
        limits.install()
        for owner, name in (
            (sqlglot.tokens.Tokenizer, "tokenize"),
            (sqlglot.parser.Parser, "_parse"),
            (sqlglot.parser.Parser, "_advance"),
        ):
            original = limits._original(owner, name)
            assert original.__module__.startswith("sqlglot."), (name, original.__module__)
            assert getattr(owner, name).__module__ == limits.__name__

    def test_a_parse_inside_another_spends_the_outer_bound(self):
        limits._bound.steps_left = 5
        try:
            with pytest.raises(StatementTooCostlyError):
                sqlglot.parse_one("SELECT a, b, c, d, e, f FROM t", read="trino")
            assert limits._bound.steps_left <= 0
        finally:
            limits._bound.steps_left = limits._UNBOUNDED

    @pytest.mark.parametrize(
        ("owner", "name", "what"),
        [
            (sqlglot.parser.Parser, "_advance", "does not move its parser through the step count"),
            (sqlglot.tokens.Tokenizer, "tokenize", "does not tokenize through the length check"),
        ],
    )
    def test_install_fails_when_sqlglot_does_not_run_through_the_bound(self, owner, name, what, monkeypatch):
        """As a compiled sqlglot would: its own code calls the method it was built with, not ours."""

        def bypass(owner_: type, name_: str, make) -> None:
            if (owner_, name_) != (owner, name):
                wrap(owner_, name_, make)

        wrap = limits._wrap
        setattr(owner, name, limits._original(owner, name))
        monkeypatch.setattr(limits, "_wrap", bypass)
        try:
            with pytest.raises(RuntimeError, match=what):
                limits.install()
        finally:
            monkeypatch.undo()
            limits.install()
        # A failed install leaves nothing behind that the next one takes for done.
        with must_end(), pytest.raises(StatementTooCostlyError):
            sqlglot.parse_one(DOUBLES_PER_LEVEL[0], read="trino")


class TestThePrice:
    """What the line refuses that an engine would run: array literals nested five levels and more."""

    @staticmethod
    def _array(levels: int, values: int) -> str:
        return "SELECT " + "ARRAY[" * levels + ",".join(str(n) for n in range(values)) + "]" * levels

    def test_four_levels_are_read_whatever_the_length(self):
        for values in (1, 100, 10_000):
            assert isinstance(sqlglot.parse_one(self._array(4, values), read="trino"), exp.Select)

    @pytest.mark.parametrize(("levels", "read", "refused"), [(5, 32, 33), (6, 9, 10), (7, 2, 3)])
    def test_deeper_ones_only_while_short(self, levels, read, refused):
        assert isinstance(sqlglot.parse_one(self._array(levels, read), read="trino"), exp.Select)
        with pytest.raises(StatementTooCostlyError):
            sqlglot.parse_one(self._array(levels, refused), read="trino")
