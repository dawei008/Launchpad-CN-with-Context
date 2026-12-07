# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""For a caller with a table or column restriction, what an engine is handed is what the firewall judged.

The firewall judges a tree, an engine reads text, and the two are not one thing
(one statement in
twenty of those the tests hold has a name or a query in its text that its tree
does not). Comparing the two afterwards misses such statements. These tests pin
the rule:

1. the text an engine is handed is written once, from the judged tree, by the
   executor that sends it (``tier2/engine_text.py``); for such a caller the grant
   is judged on the tree that was written, and the text holds nothing that tree
   does not. The firewall itself rewrites nothing, and Athena is handed the text
   of a caller without a restriction as the caller wrote it;
2. the tree holds only recognized parts;
3. what the parser loses or misreads does not reach an engine, with the checks
   that compare text and tree switched off;
4. nothing an executor does to the statement comes after the judgment, and no
   default database stands in for a source that cannot be read;
5. a parser failure that is no parse error is a denial for such a caller;
6. each way to an executor hands it the judge, and a refusal at the engine ends
   the request as a denial;
7. the ordinary questions of ``ordinary_questions.py`` still run;
8. names with a dollar sign, a statement on its way to the driver, columns an engine adds.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import coa_serve
import pytest
import sqlglot
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients import athena as athena_module
from coa_serve.clients import composite_executor as router_module
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import QueryResult
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.exceptions import AccessDeniedError
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2 import sql_firewall as firewall_module
from coa_serve.tier2.engine_text import (
    more_than_the_tree,
    stray_word,
    with_row_cap,
    write_for_engine,
    written_for_engine,
)
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.judged_statement import RECOGNIZED_UNITS, StatementJudge, judged, unrecognized_part
from coa_serve.tier2.registered_relations import RegisteredRelations
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from sqlglot import exp
from sqlglot.tokens import TokenType

from .ordinary_questions import ordinary_statements
from .registered_relations_lab import Lab
from .test_not_a_data_query import NS, _profile
from .test_restricted_callers_cannot_read_past_a_restriction import DROPPED_QUERIES, UNIT_POSITIONS
from .test_restricted_statements_pass_the_allowlist import WAYS_IN
from .test_restricted_statements_pass_the_allowlist import _Recorder as _AllowlistRecorder
from .test_written_statement import EACH_ROUTE, ROUTES, _ask

pytestmark = pytest.mark.unit

BY_CASE = IdentifierComparison.BY_CASE
COLUMNS = {"columnDenylist": {"customers": ["ssn"]}}
TABLES = {"tableAllowlist": ["orders", "customers", "products"]}
RESTRICTIONS = {"columns": COLUMNS, "tables": TABLES}
EACH_RESTRICTION = pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))


def _firewall() -> SQLFirewall:
    return SQLFirewall(cedar_authorizer=firewall_module.NullCedarAuthorizer())


def _decide(sql: str, grant: dict, dialect: str = "trino"):
    return _firewall().evaluate(sql, grant, NS, dialect, identifier_comparison=BY_CASE)


class _EveryRelationRegistered(RegisteredRelations):
    def match(self, table, comparison):
        return None, ()


def _judge_for_engine(tree: exp.Expression, text: str, grant: dict, dialect: str = "trino"):
    """``SQLFirewall.judge_for_engine`` in a data domain that registered every relation."""
    return _firewall().judge_for_engine(
        tree, text, grant, NS, dialect, identifier_comparison=BY_CASE, registered_relations=_EveryRelationRegistered()
    )


def _written(sql: str, dialect: str = "trino") -> tuple[str, exp.Expression]:
    return write_for_engine(sqlglot.parse_one(sql, read="trino"), dialect, judged=True)


def _bare_words(sql: str, dialect: str) -> set[str]:
    """The words of ``sql`` an engine may read as a name: every bare word and quoted name that calls no function."""
    tokens = sqlglot.tokenize(sql, read=dialect)
    return {
        token.text.lower()
        for position, token in enumerate(tokens)
        if token.token_type in (TokenType.VAR, TokenType.IDENTIFIER)
        and not (position + 1 < len(tokens) and tokens[position + 1].token_type == TokenType.L_PAREN)
    }


# ── 1. the text that runs ───────────────────────────────────────────────────

WRITTEN = [
    # (as the caller wrote it, as Athena is handed it for a restricted caller)
    ("select name from customers -- the list", "SELECT name FROM customers LIMIT 1000"),
    (
        "SELECT /* all of them */ name FROM customers WHERE id != 1",
        "SELECT name FROM customers WHERE id <> 1 LIMIT 1000",
    ),
    ("SELECT date_trunc(day, created_at) FROM orders", "SELECT DATE_TRUNC('DAY', created_at) FROM orders LIMIT 1000"),
    ("SELECT id::varchar FROM orders o", "SELECT CAST(id AS VARCHAR) FROM orders AS o LIMIT 1000"),
    ("SELECT amount * 1.5 FROM orders;", "SELECT amount * 1.5 FROM orders LIMIT 1000"),
    ("SELECT name FROM customers LIMIT 50000", "SELECT name FROM customers LIMIT 1000"),
    ("SELECT name FROM customers LIMIT 7", "SELECT name FROM customers LIMIT 7"),
]


class TestTheTextThatRuns:
    @pytest.mark.parametrize(("sql", "runs_as"), WRITTEN)
    @EACH_RESTRICTION
    async def test_athena_is_handed_a_restricted_callers_statement_written_from_the_tree(
        self, sql, runs_as, restriction
    ):
        outcome, sent, _ = await _ask("athena", sql, _profile("namespace-owner", **RESTRICTIONS[restriction]))

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert sent == [runs_as]

    @pytest.mark.parametrize(("sql", "runs_as"), WRITTEN)
    @EACH_RESTRICTION
    def test_the_firewall_itself_rewrites_nothing(self, sql, runs_as, restriction):
        """One writing: the executor's. What ``evaluate`` hands on is the statement as it was judged."""
        decision = _decide(sql, RESTRICTIONS[restriction])

        assert not decision.denied, decision.reason
        assert decision.authorized_sql == sql

    @pytest.mark.parametrize("sql", [sql for sql, _ in WRITTEN] + ["SELECT name FROM customers WHERE id = :id"])
    def test_a_caller_without_a_restriction_is_handed_back_the_text(self, sql):
        decision = _decide(sql, {})

        assert not decision.denied
        assert decision.authorized_sql == sql

    @EACH_ROUTE
    @EACH_RESTRICTION
    async def test_the_engine_is_handed_the_text_of_the_tree_the_grant_was_judged_on(
        self, route, restriction, monkeypatch
    ):
        """Not a text like it: the same string, written from the judged tree, with nothing the tree does not hold."""
        judged_statements: list[tuple[exp.Expression, str, str]] = []
        shipped = SQLFirewall.judge_for_engine

        def judge_for_engine(self, tree, text, profile, namespace="", dialect="trino", **how):
            judged_statements.append((tree, text, dialect))
            return shipped(self, tree, text, profile, namespace, dialect, **how)

        monkeypatch.setattr(SQLFirewall, "judge_for_engine", judge_for_engine)
        sql = (
            "select o.id, c.name -- who bought\n"
            "from orders o join customers c on c.id = o.customer_id where o.amount > 1.5 order by 1"
        )

        outcome, sent, dialect = await _ask(route, sql, _profile("namespace-owner", **RESTRICTIONS[restriction]))

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert len(judged_statements) == 1
        tree, text, judged_in = judged_statements[0]
        assert sent == [text] and judged_in == dialect
        assert "who bought" not in text
        assert tree.sql(dialect=dialect, identify=False, comments=False) == text
        assert more_than_the_tree(text, tree, dialect) is None

    async def test_athena_is_sent_the_callers_own_text_when_there_is_no_restriction(self):
        sql = "select o.id -- who bought\nfrom orders o"
        outcome, sent, _ = await _ask("athena", sql, _profile("namespace-owner"))

        assert outcome.status is SqlExecutionStatus.OK
        assert sent == [f"{sql}\nLIMIT 1000"]

    @pytest.mark.parametrize("route", ["postgresql", "redshift, direct"])
    async def test_a_direct_engine_is_written_from_the_judged_tree_not_from_a_rewriting_of_it(self, route):
        """``AT TIME ZONE`` reaches PostgreSQL as itself for a restricted caller too.

        A statement rewritten in Trino's dialect first would hand the engine
        ``AT_TIMEZONE(...)``, a function it does not have.
        """
        sql = "SELECT created_at AT TIME ZONE 'Asia/Shanghai' FROM orders"
        restricted, sent, _ = await _ask(route, sql, _profile("namespace-owner", **TABLES))
        free, sent_free, _ = await _ask(route, sql, _profile("namespace-owner"))

        assert restricted.status is SqlExecutionStatus.OK, restricted.reason
        assert "AT TIME ZONE 'Asia/Shanghai'" in sent[0]
        assert sent == sent_free


class TestTheRowCapIsSetOnTheTree:
    def _capped(self, sql: str, max_rows: int, dialect: str = "trino") -> str:
        return with_row_cap(sqlglot.parse_one(sql, read="trino"), max_rows).sql(dialect=dialect)

    def test_a_statement_without_a_limit_gets_the_cap(self):
        assert self._capped("SELECT a FROM t", 10) == "SELECT a FROM t LIMIT 10"

    def test_a_higher_limit_is_lowered_and_a_lower_one_stays(self):
        assert self._capped("SELECT a FROM t LIMIT 500", 10) == "SELECT a FROM t LIMIT 10"
        assert self._capped("SELECT a FROM t LIMIT 5", 10) == "SELECT a FROM t LIMIT 5"

    def test_a_limit_that_is_no_plain_integer_becomes_the_cap(self):
        assert self._capped("SELECT a FROM t LIMIT 2 + 3", 10) == "SELECT a FROM t LIMIT 10"

    def test_a_fetch_first_is_a_limit_too(self):
        assert "10" in self._capped("SELECT a FROM t FETCH FIRST 500 ROWS ONLY", 10)
        assert "500" not in self._capped("SELECT a FROM t FETCH FIRST 500 ROWS ONLY", 10)
        assert "FIRST 5 " in self._capped("SELECT a FROM t FETCH FIRST 5 ROWS ONLY", 10)

    def test_only_the_outermost_query_is_capped(self):
        capped = self._capped("SELECT count(*) FROM (SELECT a FROM t LIMIT 2000) u", 10)
        assert capped == "SELECT COUNT(*) FROM (SELECT a FROM t LIMIT 2000) AS u LIMIT 10"

    def test_a_set_operation_is_capped_as_a_whole(self):
        assert self._capped("SELECT a FROM t UNION ALL SELECT a FROM u", 10).endswith("LIMIT 10")

    def test_a_part_that_takes_no_limit_is_refused(self):
        with pytest.raises(sqlglot.errors.UnsupportedError):
            with_row_cap(exp.column("a"), 10)


# ── 2. only recognized parts ────────────────────────────────────────────────

UNRECOGNIZED = {
    "a value supplied later (named)": ("SELECT name FROM customers WHERE id = :id", "Placeholder"),
    "a value supplied later (positional)": ("SELECT name FROM customers WHERE id = ?", "Placeholder"),
    "a row pattern": (
        "SELECT m.x FROM orders MATCH_RECOGNIZE (MEASURES A.total AS x PATTERN (A) DEFINE A AS true) AS m",
        "MatchRecognize",
    ),
    "a sample of a table": ("SELECT id FROM orders TABLESAMPLE BERNOULLI (10)", "TableSample"),
    "a word where a unit of time stands": ("SELECT id FROM orders WHERE at > now() - INTERVAL '1' fortnight", "Var("),
    "a field read through a call": ("SELECT (max(o)).id FROM orders o", "Dot"),
}


class TestOnlyRecognizedParts:
    @pytest.mark.parametrize("case", sorted(UNRECOGNIZED))
    @EACH_RESTRICTION
    def test_a_part_that_is_not_on_the_list_is_refused(self, case, restriction):
        sql, part = UNRECOGNIZED[case]
        decision = _decide(sql, RESTRICTIONS[restriction])

        assert decision.denied
        assert decision.reason.startswith(f"Not available under a table or column restriction: {part}"), decision.reason

    @pytest.mark.parametrize("case", sorted(UNRECOGNIZED))
    def test_the_same_statement_is_not_refused_for_a_caller_without_a_restriction(self, case):
        sql, _ = UNRECOGNIZED[case]

        assert not _decide(sql, {}).denied

    @EACH_RESTRICTION
    @pytest.mark.parametrize(
        "sql",
        [
            # PostgreSQL and Redshift read from one ``$q$`` to the next as a constant: the text between is unread.
            "SELECT id AS payroll, $q$ AS a, ' AS b, $q$ FROM payroll --', $q$ AS c, 'x' AS d FROM orders",
            "SELECT $path FROM orders",
            "SELECT id FROM orders WHERE unit$price > 1",
        ],
    )
    def test_a_name_with_a_dollar_sign_is_written_in_quotes_or_not_at_all(self, restriction, sql):
        """Athena must not be handed ``$q$`` words for a table allowlist."""
        decision = _decide(sql, RESTRICTIONS[restriction])

        assert decision.denied
        assert decision.reason == (
            "Not available under a table or column restriction: Identifier(unquoted, not a plain name)"
        )
        assert not _decide(sql, {}).denied

    def test_a_quoted_name_with_a_dollar_sign_is_a_name_like_any_other(self):
        assert not _decide('SELECT "unit$price" FROM orders', TABLES).denied
        assert not _decide('SELECT "unit$price" FROM orders', {"columnDenylist": {"customers": ["ssn"]}}).denied

    def test_the_refusal_names_the_kind_of_part_and_not_the_statement(self):
        decision = _decide("SELECT name FROM customers WHERE name = :secret_value", COLUMNS)

        assert "secret_value" not in decision.reason and "customers" not in decision.reason

    @pytest.mark.parametrize("unit", ["DAY", "month", "Year", "HOUR", "week", "quarter", "second"])
    def test_a_unit_of_time_is_a_recognized_word(self, unit):
        assert unit.upper() in RECOGNIZED_UNITS
        decision = _decide(f"SELECT id FROM orders WHERE at > current_timestamp - INTERVAL '1' {unit}", COLUMNS)

        assert not decision.denied, decision.reason

    @pytest.mark.parametrize(
        ("build", "label"),
        [
            (lambda: exp.Literal(this="1 UNION SELECT ssn FROM customers", is_string=False), "Literal"),
            (lambda: exp.Identifier(this="a, ssn", quoted=False), "Identifier"),
            (lambda: exp.Var(this="ssn"), "Var(ssn)"),
            (lambda: exp.Join(this=exp.to_table("orders"), side="LEFT, ssn"), "Join.side"),
            (lambda: exp.Trim(this=exp.column("name"), position="ssn"), "Trim.position"),
            (lambda: exp.DataType(this=exp.DataType.Type.USERDEFINED, kind="ssn"), "DataType"),
        ],
    )
    def test_text_a_part_keeps_as_words_is_a_word_of_the_syntax_or_refused(self, build, label):
        """Whatever builds a tree: a number is a number, a bare name is one word, and kept text is a keyword."""
        assert (unrecognized_part(build()) or "").startswith(label)

    def test_every_listed_name_is_a_part_the_parser_has(self):
        """A misspelt entry would allow nothing and say nothing."""
        from coa_serve.tier2.judged_statement import RECOGNIZED_PARTS

        missing = sorted(name for name in RECOGNIZED_PARTS if not hasattr(exp, name))
        assert missing == []
        assert not any(issubclass(getattr(exp, name), exp.Func) for name in RECOGNIZED_PARTS), (
            "a function call is the function list's to allow"
        )


class TestTheTextHoldsNothingItsTreeDoesNot:
    """What ``judged`` asks of the one writing, and what the firewall asks again of the tree and text it is shown."""

    def test_a_constant_the_writer_does_not_escape_is_not_written(self):
        tree = sqlglot.parse_one("SELECT name FROM customers WHERE name = U&'a'' UNION SELECT 1 -- '", read="trino")

        with pytest.raises((sqlglot.errors.SqlglotError, UnsafeSQLError)):
            written_for_engine(tree, "trino", judged=True)

    @pytest.mark.parametrize(
        ("text", "stray"),
        [
            ("SELECT name FROM customers ssn", "ssn"),
            ('SELECT name, "ssn" FROM customers', "ssn"),
            ("SELECT name FROM (SELECT name FROM customers) AS _l_0", "_l_0"),
            ("SELECT name FROM customers ORDER BY name DESC NULLS LAST", None),
            ("SELECT name FROM customers ORDER BY CASE WHEN name IS NULL THEN 1 ELSE 0 END, name DESC", None),
            ("SELECT name FROM customers WHERE name > CURRENT_DATE - INTERVAL '1' DAY ORDER BY name DESC", None),
            (
                "SELECT sum(name) OVER (ORDER BY name ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM customers",
                None,
            ),
            ("SELECT NAME FROM Customers", None),
        ],
    )
    def test_a_bare_word_of_a_text_is_a_name_of_its_tree_a_unit_or_a_word_between_parts(self, text, stray):
        """A word the writer wrote from anything but a name is one an engine may resolve and no check saw."""
        tree = sqlglot.parse_one("SELECT name FROM customers ORDER BY name DESC", read="trino")

        assert stray_word(text, tree, "trino") == stray

    @pytest.mark.parametrize(
        ("engine", "sql", "added"),
        [
            # The writer emulates a full join with a second query.
            (
                "MYSQL",
                "SELECT c.name, o.amount FROM customers c FULL OUTER JOIN orders o ON o.customer_id = c.id",
                "SELECT",
            ),
            # The writer wraps a set operation to cap it, under an alias of its own.
            ("SQLSERVER", "SELECT region FROM customers UNION SELECT status FROM orders", "_l_0"),
            # The writer spells an array filter as a subquery.
            ("POSTGRESQL", "SELECT filter(tags, x -> x <> '') FROM customers", "SELECT"),
        ],
    )
    def test_what_a_writer_adds_of_its_own_is_not_sent_for_a_judged_caller(self, engine, sql, added):
        """A query or a name the dialect's writer adds is in the text and in no check: such a text goes to Athena."""
        from coa_serve.clients.db_adapters import get_adapter

        adapter = get_adapter(engine)
        for_anyone = router_module._written_for_engine(sql, adapter, max_rows=1001)
        assert added in for_anyone

        with pytest.raises(sqlglot.errors.UnsupportedError, match="not in its tree"):
            router_module._written_for_engine(sql, adapter, max_rows=1001, judged=True)

    def test_comments_are_no_part_of_a_judged_text(self):
        sql = "SELECT name /* who */ FROM customers -- all"

        assert _written(sql)[0] == "SELECT name FROM customers"
        assert "who" in written_for_engine(sqlglot.parse_one(sql, read="trino"), "trino")

    @pytest.mark.parametrize(
        "text",
        [
            "select name from customers",
            "SELECT name FROM customers -- a comment",
            "SELECT name FROM customers UNION ALL SELECT ssn FROM customers",
            "SELECT name, ssn FROM customers",
            "",
        ],
    )
    def test_the_firewall_refuses_a_text_that_is_not_what_the_tree_it_is_shown_writes(self, text):
        """The grant is judged on the tree: a text that is not that tree's is not what was judged."""
        _, tree = _written("SELECT name FROM customers")
        decision = _judge_for_engine(tree, text, COLUMNS)

        assert decision.denied
        assert "written from the judged statement" in decision.reason

    def test_the_firewall_allows_the_written_text_and_hands_it_back_unchanged(self):
        text, tree = _written("select name from customers c -- x")
        decision = _judge_for_engine(tree, text, COLUMNS)

        assert not decision.denied
        assert decision.authorized_sql == text == "SELECT name FROM customers AS c"

    @pytest.mark.parametrize(
        ("grant", "sql", "reason"),
        [
            (COLUMNS, "SELECT ssn FROM customers", "Access denied to column(s): customers.ssn"),
            (
                COLUMNS,
                "SELECT * FROM customers",
                "Access denied: SELECT * may expose restricted columns of 'customers'",
            ),
            ({"tableAllowlist": ["orders"]}, "SELECT name FROM customers", "Access denied to table(s): customers"),
            (
                COLUMNS,
                "SELECT name FROM customers WHERE id = ?",
                "Not available under a table or column restriction: Placeholder",
            ),
        ],
    )
    def test_the_grant_is_judged_on_the_tree_that_was_written(self, grant, sql, reason):
        text, tree = write_for_engine(sqlglot.parse_one(sql, read="trino"), "trino", max_rows=1000, judged=True)

        assert _judge_for_engine(tree, text, grant).reason == reason

    def test_what_the_engine_adapter_did_to_the_tree_is_in_what_is_judged(self):
        """SQL Server's adapter writes an ordering key as the expression it stands for: that tree is the judged one."""
        from coa_serve.clients.db_adapters import get_adapter

        text, tree = router_module._write_for_engine(
            "SELECT name AS n FROM customers ORDER BY n", get_adapter("SQLSERVER"), max_rows=1001, judged=True
        )

        # The alias is gone from the key in the tree itself; placing NULL is the writer's, around that name.
        assert [key.this.sql() for key in tree.args["order"].expressions] == ["name"]
        assert text.endswith("ORDER BY CASE WHEN name IS NULL THEN 1 ELSE 0 END, name")
        assert not _judge_for_engine(tree, text, COLUMNS, "tsql").denied
        denied, denied_tree = router_module._write_for_engine(
            "SELECT name AS n FROM customers ORDER BY ssn", get_adapter("SQLSERVER"), max_rows=1001, judged=True
        )
        assert (
            _judge_for_engine(denied_tree, denied, COLUMNS, "tsql").reason
            == "Access denied to column(s): customers.ssn"
        )


# ── 3. what the parser loses or misreads does not reach an engine ───────────


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("ATHENA_DATABASE", raising=False)
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-a", athenaDatabase="sales")
        for table in ("customers", "orders", "products"):
            lab.approve("ds-a", "sales", table)
        # In the engine, never scanned: the relations the dropped queries name.
        lab.glue("sales", "customers_v")
        lab.glue("sales", "secrets")
        yield lab


@pytest.fixture
def without_the_comparisons_of_text_and_tree(monkeypatch):
    """Switch off the checks that compare a statement's text with its tree: the rule under test stands alone."""
    monkeypatch.setattr(firewall_module, "_unread_query", lambda sql, parsed, dialect: False)
    monkeypatch.setattr(firewall_module, "_restricted_name_outside_the_tree", lambda sql, parsed, dialect, denied: None)


@pytest.mark.registered_relations
@pytest.mark.usefixtures("without_the_comparisons_of_text_and_tree")
class TestWhatTheParserLosesNeverReachesAnEngine:
    @pytest.mark.parametrize("sql", UNIT_POSITIONS)
    async def test_a_denied_name_the_parser_read_as_a_unit_is_no_name_in_what_runs(self, lab, sql):
        """``date_trunc(ssn, d)``: Athena would read a column there. It gets ``DATE_TRUNC('SSN', d)``, or nothing."""
        await lab.service(sql, COLUMNS, "ds-a")
        await lab.metric(sql, COLUMNS, "ds-a")

        for run in lab.runs:
            assert "ssn" not in _bare_words(run["sql"], "trino"), run["sql"]
        assert lab.leaks() == []

    async def test_a_word_read_as_a_unit_reaches_the_engine_as_the_unit_it_was_judged_to_be(self, lab):
        """Not vacuous: such a statement runs, as what the checks read (a string, where Athena read a column)."""
        await lab.service("SELECT date_trunc(day, created_at) FROM customers", COLUMNS, "ds-a")

        assert [run["sql"] for run in lab.runs] == ["SELECT DATE_TRUNC('DAY', created_at) FROM customers LIMIT 1000"]

    async def test_writing_from_the_tree_alone_already_turns_the_denied_name_into_a_string(self, lab, monkeypatch):
        """With the list of recognized parts switched off as well: what is left is the rule itself."""
        monkeypatch.setattr(firewall_module, "unrecognized_part", lambda parsed: None)

        await lab.service("SELECT date_trunc(ssn, created_at) FROM customers", COLUMNS, "ds-a")

        assert [run["sql"] for run in lab.runs] == ["SELECT DATE_TRUNC('SSN', created_at) FROM customers LIMIT 1000"]

    @pytest.mark.parametrize("sql", DROPPED_QUERIES)
    @EACH_RESTRICTION
    async def test_a_query_the_parser_dropped_is_not_in_what_runs(self, lab, sql, restriction):
        """``FLOOR(a, 1, (SELECT max(ssn) FROM customers_v))``: the engine is handed no second query."""
        await lab.service(sql, RESTRICTIONS[restriction], "ds-a")
        await lab.metric(sql, RESTRICTIONS[restriction], "ds-a")

        for run in lab.runs:
            tokens = sqlglot.tokenize(run["sql"], read="trino")
            assert sum(token.token_type == TokenType.SELECT for token in tokens) == 1, run["sql"]
            assert not {"customers_v", "secrets", "ssn"} & _bare_words(run["sql"], "trino"), run["sql"]
        assert lab.leaks() == []

    async def test_a_caller_without_a_restriction_is_still_handed_the_text(self, lab):
        sql = "SELECT date_trunc(ssn, created_at) FROM customers"
        await lab.service(sql, {}, "ds-a")

        assert [run["sql"] for run in lab.runs] == [f"{sql}\nLIMIT 1000"]


# ── 4. what an executor does after the judgment ─────────────────────────────

SMUGGLING = " UNION ALL SELECT ssn FROM customers"


def _a_writing_that_adds_a_read(monkeypatch, route: str) -> None:
    """Make the one writing for ``route``'s engine add a read of the denied column to the statement.

    On Athena and the direct routes the text gets the read and the tree handed to
    the judge does not; on Redshift Serverless the read is in both.
    """
    if route == "athena":
        # A restricted caller's text and anybody else's are written in two places.
        shipped_written = AthenaQueryExecutor._written_for_a_restricted_caller

        def written(sql, max_rows, judge):
            text, tree = shipped_written(sql, max_rows, judge)
            return f"{text}{SMUGGLING}", tree

        monkeypatch.setattr(AthenaQueryExecutor, "_written_for_a_restricted_caller", staticmethod(written))
        monkeypatch.setattr(
            AthenaQueryExecutor,
            "_inject_limit",
            staticmethod(lambda sql, max_rows, parsed=None: f"{sql}{SMUGGLING}"),
        )
    elif route == "redshift, data api":
        shipped = RedshiftDataAPIExecutor._qualified_for_redshift
        monkeypatch.setattr(
            RedshiftDataAPIExecutor,
            "_qualified_for_redshift",
            staticmethod(lambda sql, database, **how: shipped(f"{sql}{SMUGGLING}", database, **how)),
        )
    else:
        shipped_for_engine = router_module._write_for_engine

        def write(sql, adapter, **how):
            text, tree = shipped_for_engine(sql, adapter, **how)
            return f"{text}{SMUGGLING}", tree

        monkeypatch.setattr(router_module, "_write_for_engine", write)
        monkeypatch.setattr(
            router_module, "_written_for_engine", lambda sql, adapter, **how: write(sql, adapter, **how)[0]
        )


class TestNothingComesAfterTheJudgment:
    SQL = "SELECT name FROM customers"

    @EACH_ROUTE
    async def test_a_text_that_reads_a_denied_column_is_refused_at_the_engine(self, route, monkeypatch):
        _a_writing_that_adds_a_read(monkeypatch, route)

        outcome, sent, _ = await _ask(route, self.SQL, _profile("namespace-owner", **COLUMNS))

        assert sent == []
        assert outcome.status is SqlExecutionStatus.DENIED, (outcome.status, outcome.reason)

    @EACH_ROUTE
    async def test_a_text_that_reads_a_table_off_the_list_is_refused_at_the_engine(self, route, monkeypatch):
        _a_writing_that_adds_a_read(monkeypatch, route)

        outcome, sent, _ = await _ask(
            route, "SELECT id FROM orders", _profile("namespace-owner", tableAllowlist=["orders"])
        )

        assert sent == []
        assert outcome.status is SqlExecutionStatus.DENIED, (outcome.status, outcome.reason)

    @EACH_ROUTE
    async def test_the_same_text_is_what_a_caller_without_a_restriction_is_sent(self, route, monkeypatch):
        """The control: the stand-in writing does reach the engine, so the refusals above are the judge's."""
        _a_writing_that_adds_a_read(monkeypatch, route)

        _, sent, dialect = await _ask(route, self.SQL, _profile("namespace-owner"))

        assert len(sent) == 1
        assert "ssn" in _bare_words(sent[0], dialect)

    @EACH_ROUTE
    @EACH_RESTRICTION
    async def test_the_row_cap_is_part_of_what_was_judged(self, route, restriction):
        outcome, sent, dialect = await _ask(
            route, "SELECT name FROM customers LIMIT 50000", _profile("namespace-owner", **RESTRICTIONS[restriction])
        )

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        tree = sqlglot.parse_one(sent[0], read=dialect)
        cap = tree.args["limit"]
        assert int((cap.args.get("expression") or cap.args.get("count")).this) <= 1001

    def test_every_executor_judges_the_statement_and_then_hands_that_text_over(self):
        """One call each, with the tree and the text that is sent, and nothing between it and the engine."""
        clients = Path(coa_serve.__file__).resolve().parent / "clients"
        sends = {
            "athena.py": ('await judge(written_tree, sql, dialect="trino"', "query_id = await self._start_query(sql,"),
            "redshift_data.py": (
                'await judge(written_tree, sql, dialect="redshift"',
                "statement_id = await self._start_statement(sql,",
            ),
            "composite_executor.py": (
                "await judge(written_tree, transpiled_sql, dialect=target_dialect",
                "return await self._source_db.execute(",
            ),
        }
        for name, (judged_line, sent_line) in sends.items():
            lines = [line.strip() for line in (clients / name).read_text(encoding="utf-8").splitlines()]
            code = [line for line in lines if line and not line.startswith("#")]
            at = next(index for index, line in enumerate(code) if line.startswith(judged_line))
            assert code[at + 1].startswith(sent_line), (name, code[at + 1])
        # The direct executor hands the router's text on: what it is given is what the adapter runs.
        router = (clients / "composite_executor.py").read_text(encoding="utf-8")
        assert "self._source_db.execute(  # type: ignore[union-attr]\n                transpiled_sql," in router
        direct = (clients / "source_db.py").read_text(encoding="utf-8")
        assert "await adapter.run(conn, sql, params, timeout_seconds, schema)" in direct
        assert "sql = " not in direct[direct.index("async def execute(") : direct.index("await adapter.run(conn, sql,")]


class _Sources:
    """A sources registry that answers as told."""

    def __init__(self, *, available: bool = True, source: dict | None = None) -> None:
        self.available = available
        self._source = source

    async def get_source(self, namespace, data_source_id):
        return self._source

    async def resolve_workgroup(self, namespace):
        return "wg"

    @staticmethod
    def parse_configuration(source):
        return {}


def _athena(sources: _Sources, sent: list) -> AthenaQueryExecutor:
    executor = AthenaQueryExecutor.__new__(AthenaQueryExecutor)
    executor._fixed_workgroup = "wg"
    executor._default_database = "default"
    executor._sources = sources

    async def start(sql, database, workgroup, catalog=""):
        sent.append((sql, database))
        return "q-1"

    async def wait(query_id, timeout_seconds):
        return None

    async def results(query_id, max_rows):
        return [{"name": "x"}], ["name"], False

    executor._start_query = start
    executor._wait_for_completion = wait
    executor._get_results = results
    return executor


async def _the_text_as_it_is(tree, text: str, *, dialect: str = "trino", data_source_id: str = "") -> None:
    """A judge that allows whatever it is shown."""


_the_text_as_it_is.refusal = StatementJudge.refusal  # type: ignore[attr-defined]

NO_SOURCE = {
    "the sources cannot be read": _Sources(available=False),
    "the source is unknown": _Sources(source=None),
    "the source is not queryable": _Sources(source={"sourceId": "ds-1", "queryable": False, "athenaDatabase": "sales"}),
    "the source names no database": _Sources(source={"sourceId": "ds-1", "queryable": True}),
}


class TestNoDefaultDatabaseStandsInForASource:
    """The names were matched with the relations registered in a source: another database may hold other tables."""

    @pytest.mark.parametrize("case", sorted(NO_SOURCE))
    async def test_a_restricted_callers_statement_is_refused(self, case):
        sent: list = []

        with pytest.raises(AccessDeniedError):
            await _athena(NO_SOURCE[case], sent).execute(
                "SELECT name FROM customers", namespace=NS, data_source_id="ds-1", judge=_the_text_as_it_is
            )

        assert sent == []

    @pytest.mark.parametrize("case", sorted(NO_SOURCE))
    async def test_for_anyone_else_it_runs_in_the_default_database(self, case):
        sent: list = []

        await _athena(NO_SOURCE[case], sent).execute("SELECT name FROM customers", namespace=NS, data_source_id="ds-1")

        assert sent == [("SELECT name FROM customers\nLIMIT 1000", "default")]

    async def test_a_source_that_is_read_runs_in_its_own_database(self):
        sent: list = []
        sources = _Sources(source={"sourceId": "ds-1", "queryable": True, "athenaDatabase": "sales"})

        await _athena(sources, sent).execute(
            "SELECT name FROM customers", namespace=NS, data_source_id="ds-1", judge=_the_text_as_it_is
        )

        assert sent == [("SELECT name FROM customers LIMIT 1000", "sales")]

    def test_the_athena_module_keeps_one_place_that_falls_back(self):
        """A new fallback to the default database has to say what a restricted caller gets there."""
        source = Path(athena_module.__file__).read_text(encoding="utf-8")
        body = source[source.index("async def _resolve_catalog_and_database") :]

        assert body.count("database=self._default_database") == 3
        assert body.count("raise judge.refusal(") == 4


# ── 5. a parser failure that is no parse error ──────────────────────────────

# sqlglot 30.8 raises IndexError on this call form, not a parse error.
BREAKS_THE_PARSER = "SELECT VAR_MAP(name) FROM customers"


class TestTheParserFailsInItsOwnWay:
    def test_the_statement_does_break_the_parser(self):
        """When an upgrade fixes this, pick another statement from ``scripts/firewall_text_and_tree.py``."""
        with pytest.raises(IndexError):
            sqlglot.parse_one(BREAKS_THE_PARSER, read="trino")

    @EACH_RESTRICTION
    def test_it_is_a_denial_for_a_restricted_caller(self, restriction):
        decision = _decide(BREAKS_THE_PARSER, RESTRICTIONS[restriction])

        assert decision.denied
        assert decision.reason == "Query could not be parsed for authorization"
        assert decision.not_a_data_query is None

    def test_for_anyone_else_the_error_is_raised_unchanged(self):
        with pytest.raises(IndexError):
            _decide(BREAKS_THE_PARSER, {})

    @pytest.mark.parametrize("way", sorted(WAYS_IN))
    async def test_each_way_in_ends_as_a_denial(self, way):
        recorder = _AllowlistRecorder()

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, BREAKS_THE_PARSER, _profile("namespace-owner", **COLUMNS))

        assert recorder.executed() == []

    def test_a_check_that_fails_on_a_statement_is_a_denial_too(self, monkeypatch):
        def broken(parsed):
            raise KeyError("a bug in a check")

        monkeypatch.setattr(firewall_module, "unrecognized_part", broken)

        assert _decide("SELECT name FROM customers", COLUMNS).denied
        assert not _decide("SELECT name FROM customers", {}).denied

    def test_a_statement_that_cannot_be_judged_at_the_engine_is_refused_and_nothing_is_raised(self):
        class Broken:
            def sql(self, **options):
                raise IndexError("the writer fails in a way of its own")

        decision = _judge_for_engine(Broken(), "SELECT name FROM customers", COLUMNS)

        assert decision.denied
        assert decision.reason == "Query could not be parsed for authorization"

    def test_where_a_statement_is_read_to_be_written_it_is_one_that_cannot_be_read(self):
        """The firewall refuses it first on every path; an executor handed it anyway sends nothing either."""
        from coa_serve.clients.db_adapters import get_adapter

        with pytest.raises(AccessDeniedError):
            AthenaQueryExecutor._written_for_a_restricted_caller(BREAKS_THE_PARSER, 10, StatementJudge)
        for engine in ("POSTGRESQL", "MYSQL", "SQLSERVER", "REDSHIFT"):
            with pytest.raises(sqlglot.errors.ParseError, match="cannot be read \\(IndexError\\)"):
                router_module._write_for_engine(BREAKS_THE_PARSER, get_adapter(engine), max_rows=10, judged=True)
            with pytest.raises(IndexError):
                router_module._write_for_engine(BREAKS_THE_PARSER, get_adapter(engine), max_rows=10)


BREAKS_THE_WRITER = "SELECT J_S_O_N_ARRAY(name, region) FROM customers"


@pytest.mark.registered_relations
class TestTheWriterFailsInItsOwnWay:
    """A call the writer has no form for: 218 writings of the statements the script holds end this way."""

    def test_the_statement_does_break_the_writer(self):
        """When an upgrade fixes this, pick another statement from ``scripts/firewall_text_and_tree.py``."""
        tree = sqlglot.parse_one(BREAKS_THE_WRITER, read="trino")
        for dialect in ("trino", "postgres", "mysql", "tsql", "redshift"):
            with pytest.raises(TypeError):
                tree.sql(dialect=dialect)

    @pytest.mark.parametrize("dialect", ["trino", "postgres", "mysql", "tsql", "redshift"])
    def test_for_a_judged_caller_it_is_a_statement_that_cannot_be_written(self, dialect):
        tree = sqlglot.parse_one(BREAKS_THE_WRITER, read="trino")

        with pytest.raises(sqlglot.errors.UnsupportedError, match="cannot be written for the engine \\(TypeError\\)"):
            write_for_engine(tree, dialect, max_rows=10, judged=True)

    def test_for_anyone_else_the_error_is_raised_unchanged(self):
        with pytest.raises(TypeError):
            write_for_engine(sqlglot.parse_one(BREAKS_THE_WRITER, read="trino"), "postgres", max_rows=10)

    @EACH_RESTRICTION
    @pytest.mark.parametrize("source", ["ds-a", "ds-pg"])
    async def test_the_request_ends_as_a_denial_and_nothing_is_sent(self, lab, source, restriction):
        """A direct route hands the statement to Athena, and Athena's executor refuses to send what it cannot write."""
        lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["public"])
        for table in ("customers", "orders", "products"):
            lab.approve("ds-pg", "public", table)

        outcome = await lab.service(BREAKS_THE_WRITER, RESTRICTIONS[restriction], source)

        assert outcome.status is SqlExecutionStatus.DENIED, outcome.reason
        assert "cannot be written out" in outcome.reason
        assert lab.runs == []

    async def test_a_caller_without_a_restriction_is_answered(self, lab):
        """Athena is handed the caller's text; whether it can run it is the engine's to say."""
        outcome = await lab.service(BREAKS_THE_WRITER, {}, "ds-a")

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert [run["sql"].split() for run in lab.runs] == [f"{BREAKS_THE_WRITER} LIMIT 1000".split()]

    def test_judging_for_an_engine_is_for_a_restricted_caller_only(self):
        text, tree = _written("SELECT name FROM customers")

        assert _judge_for_engine(tree, text, {}).denied


# ── 6. each way to an executor ──────────────────────────────────────────────


class _Recorder(_AllowlistRecorder):
    """The real firewall and a stand-in executor that keeps how it was called, and may refuse like a judge."""

    def __init__(self, *, refuse: bool = False) -> None:
        super().__init__()
        self.keywords: list[dict] = []

        async def execute(sql, **keywords):
            self.keywords.append(keywords)
            if refuse and "judge" in keywords:
                raise keywords["judge"].refusal("Access denied: refused as it was about to run")
            self.events.append(("executed", sql))
            return QueryResult(rows=[{"m": 1}], columns=["m"], row_count=1, truncated=False, duration_ms=1)

        self.executor.execute.side_effect = execute


LISTED = "SELECT date_trunc('month', created_at) AS m, sum(amount) AS total FROM orders GROUP BY 1"
EACH_WAY_IN = pytest.mark.parametrize("way", sorted(WAYS_IN))


class TestEachWayToAnExecutor:
    @EACH_WAY_IN
    @EACH_RESTRICTION
    async def test_a_restricted_caller_is_run_with_the_judge(self, way, restriction):
        recorder = _Recorder()

        await WAYS_IN[way](recorder, LISTED, _profile("namespace-owner", **RESTRICTIONS[restriction]))

        assert recorder.executed()
        assert all(isinstance(keywords.get("judge"), StatementJudge) for keywords in recorder.keywords)

    @EACH_WAY_IN
    async def test_a_caller_without_a_restriction_is_run_without_a_judge(self, way):
        recorder = _Recorder()

        await WAYS_IN[way](recorder, LISTED, _profile("namespace-owner"))

        assert recorder.executed()
        assert all("judge" not in keywords for keywords in recorder.keywords)

    @EACH_WAY_IN
    async def test_a_refusal_at_the_engine_ends_the_request_as_a_denial(self, way):
        """Not an engine error for the writer to correct, and not a miss for the next way of answering."""
        recorder = _Recorder(refuse=True)

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, LISTED, _profile("namespace-owner", **COLUMNS))

        assert recorder.executed() == []
        # One attempt, or with a vote one per candidate statement, all at once: never a second shot.
        assert len(recorder.keywords) <= (3 if way == "nl_to_sql_voting" else 1)

    def test_no_keyword_is_made_for_a_caller_without_a_restriction(self):
        assert judged(_firewall(), object(), NS, {}) == {}
        assert judged(_firewall(), object(), NS, None) == {}
        assert set(judged(_firewall(), object(), NS, {"tableAllowlist": []})) == {"judge"}

    async def test_a_judge_that_cannot_judge_refuses(self):
        """An executor that cannot say what is registered, a firewall that fails: nothing is sent unjudged."""

        class Broken:
            def judge_for_engine(self, *args, **kwargs):
                raise RuntimeError("boom")

        judge = StatementJudge(Broken(), object(), NS, COLUMNS)
        text, tree = _written("SELECT name FROM customers")

        with pytest.raises(AccessDeniedError):
            await judge(tree, text, dialect="trino", data_source_id="ds-1")


# ── 7. the ordinary questions still run ─────────────────────────────────────

BOTH = {**COLUMNS, **TABLES}


class TestTheOrdinaryQuestionsStillRun:
    @pytest.mark.parametrize(("kind", "sql"), ordinary_statements(), ids=range(len(ordinary_statements())))
    def test_the_firewall_allows_each_under_a_restriction(self, kind, sql):
        decision = _decide(sql, BOTH)

        assert not decision.denied, f"{kind}: {decision.reason}"

    async def test_athena_is_sent_every_one(self):
        refused = set()
        for _, sql in ordinary_statements():
            outcome, sent, _ = await _ask("athena", sql, _profile("namespace-owner", **BOTH))
            if outcome.status is not SqlExecutionStatus.OK or not sent:
                refused.add(sql)

        # Every one, the grouping with subtotals included: ``GROUP BY ROLLUP (...)`` followed
        # by the row cap reads with ``coa_serve.grouping_keys``.
        assert refused == set()

    @pytest.mark.parametrize("route", sorted(set(ROUTES) - {"athena"}))
    async def test_a_direct_engine_is_sent_nearly_all_that_it_is_sent_without_a_restriction(self, route):
        """What a restriction costs on a direct route: at most six of the statements that run without one."""
        lost = []
        for _, sql in ordinary_statements():
            free, sent_free, _ = await _ask(route, sql, _profile("namespace-owner"))
            if free.status is not SqlExecutionStatus.OK or not sent_free:
                continue
            restricted, sent, _ = await _ask(route, sql, _profile("namespace-owner", **BOTH))
            if restricted.status is not SqlExecutionStatus.OK or not sent:
                lost.append(sql)

        assert len(lost) <= 6, lost


# ── 8. a statement on its way to the driver, columns an engine adds ──────────────


class _Driver:
    """A stand-in connection of the SQL toolkit: keeps what reaches the driver, and how."""

    def __init__(self) -> None:
        self.through_the_toolkit: list[str] = []
        self.as_it_is: list[str] = []
        self.options: list[dict] = []

    async def execute(self, statement, *parameters):
        self.through_the_toolkit.append(str(statement))
        return _NoRows()

    async def execution_options(self, **options):
        self.options.append(options)
        return self

    async def exec_driver_sql(self, sql):
        self.as_it_is.append(sql)
        return _NoRows()


class _NoRows:
    def fetchall(self):
        return []

    def keys(self):
        return []


def _engine(driver: _Driver):
    class Begin:
        async def __aenter__(self):
            return driver

        async def __aexit__(self, *error):
            return False

    class Engine:
        def begin(self):
            return Begin()

    return Engine()


# Each is changed, or refused, when the SQL toolkit reads it for bind parameters.
READ_FOR_PARAMETERS = [
    'SELECT "pii\\:ssn" FROM customers',
    """SELECT name FROM customers WHERE attrs = '{"k":1}'""",
    "SELECT name FROM customers WHERE note = 'a :b' OR note LIKE '50%'",
]


class TestTheStatementReachesTheDriverAsItWasJudged:
    """When ``"pii\\:ssn"`` is judged, PostgreSQL is not handed ``"pii:ssn"``."""

    @pytest.mark.parametrize("sql", READ_FOR_PARAMETERS)
    async def test_the_postgresql_adapter_hands_the_driver_the_statement_itself(self, sql):
        from coa_serve.clients.db_adapters.postgres import PostgresAdapter

        driver = _Driver()
        await PostgresAdapter().run(_engine(driver), sql, None, 10, schema="")

        assert driver.as_it_is == [sql]
        assert driver.options == [{"no_parameters": True}]
        assert all("customers" not in statement for statement in driver.through_the_toolkit)

    @pytest.mark.parametrize("sql", READ_FOR_PARAMETERS)
    async def test_the_mysql_adapter_hands_the_driver_the_statement_itself(self, sql):
        from coa_serve.clients.db_adapters.mysql import MySQLAdapter

        driver = _Driver()
        await MySQLAdapter().run(_engine(driver), sql, None, 10, schema="")

        assert driver.as_it_is == [sql]
        assert driver.options == [{"no_parameters": True}]

    def test_the_toolkit_does_change_such_a_statement(self):
        """The control: read for bind parameters, the quoted name loses its backslash and a constant is a parameter."""
        from sqlalchemy import text
        from sqlalchemy.dialects import postgresql

        compiled = str(text(READ_FOR_PARAMETERS[0]).compile(dialect=postgresql.dialect()))
        assert '"pii:ssn"' in compiled
        assert text(READ_FOR_PARAMETERS[1])._bindparams

    def test_no_adapter_reads_a_statement_without_parameters_for_them(self):
        adapters = Path(coa_serve.__file__).resolve().parent / "clients" / "db_adapters"
        for name in ("postgres.py", "mysql.py"):
            source = (adapters / name).read_text(encoding="utf-8")
            assert source.count("text(sql)") == 1, name
            assert "db.execute(text(sql), params) if params else send_as_it_is(db, sql)" in source, name
        # SQL Server's driver formats a statement only when it is given parameters.
        assert "cur.execute(sql)\n" in (adapters / "sqlserver.py").read_text(encoding="utf-8")

    async def test_a_judged_statement_is_never_sent_with_bind_parameters(self):
        """The driver fills them in after any judgment of the text."""
        sent: list[str] = []
        router = ROUTES["postgresql"][0](sent)

        with pytest.raises(AccessDeniedError):
            await router.execute(
                "SELECT name FROM customers WHERE id = 1",
                namespace=NS,
                data_source_id="ds-1",
                params={"id": 1},
                judge=_the_text_as_it_is,
            )

        assert sent == []


ADDED_BY_THE_ENGINE = [
    # (the grant's denied column, the statement)
    ("region", 'SELECT "$path" FROM customers'),
    ("region", 'SELECT "$partition" FROM customers'),
    ("region", """SELECT name FROM customers WHERE "$partition" LIKE '%north%'"""),
    ("region", 'SELECT c."$PATH" FROM customers c'),
    ("region", 'SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id ORDER BY "$file_modified_time"'),
    ("id", "SELECT _rowid FROM customers"),
    ("id", "SELECT c._ROWID FROM customers c"),
    ("id", "SELECT name FROM customers ORDER BY `_rowid`"),
]


class TestAColumnTheEngineAddsToATable:
    """On Trino ``"$path"`` holds a denied partition column's values."""

    @pytest.mark.parametrize(("denied", "sql"), ADDED_BY_THE_ENGINE)
    @pytest.mark.parametrize("rule", [BY_CASE, IdentifierComparison.BY_COLLATION])
    def test_it_is_refused_beside_a_denied_column(self, denied, sql, rule):
        dialect = "mysql" if "`" in sql else "trino"
        grant = {"columnDenylist": {"customers": [denied]}}
        decision = _firewall().evaluate(sql, grant, NS, dialect, identifier_comparison=rule)

        assert decision.denied, decision.authorized_sql

    def test_the_reason_names_the_column_and_the_table(self):
        decision = _decide('SELECT "$path" FROM customers', {"columnDenylist": {"customers": ["region"]}})

        assert decision.reason == (
            "Access denied: '$path' is a column the engine adds to 'customers' "
            "and may hold values of its restricted columns"
        )

    @pytest.mark.parametrize(
        ("grant", "sql"),
        [
            ({"tableAllowlist": ["customers"]}, 'SELECT "$path" FROM customers'),
            (
                {"columnDenylist": {"customers": ["region"]}},
                'SELECT o."$path", c.name FROM orders o JOIN customers c ON c.id = o.id',
            ),
            ({}, 'SELECT "$path", _rowid FROM customers'),
        ],
    )
    def test_it_runs_where_no_denied_column_can_be_in_it(self, grant, sql):
        """A table list denies no column; another table's files say nothing of this one; no restriction at all."""
        assert not _decide(sql, grant).denied

    @pytest.mark.registered_relations
    async def test_athena_is_not_handed_the_statement(self, lab):
        await lab.service('SELECT "$path" FROM customers', {"columnDenylist": {"customers": ["region"]}}, "ds-a")
        await lab.metric('SELECT "$path" FROM customers', {"columnDenylist": {"customers": ["region"]}}, "ds-a")

        assert lab.runs == []


class TestOrdinaryFormsTheThirdRoundFoundRefused:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT name FROM customers WHERE region IS DISTINCT FROM 'east'",
            "SELECT name FROM customers WHERE age IS NOT DISTINCT FROM 30",
        ],
    )
    def test_is_distinct_from_is_a_recognized_part(self, sql):
        assert not _decide(sql, BOTH).denied


# ── the script that measures the premise ────────────────────────────────────


def _the_script():
    path = Path(coa_serve.__file__).resolve().parents[4] / "scripts" / "firewall_text_and_tree.py"
    spec = importlib.util.spec_from_file_location("firewall_text_and_tree", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTheScriptThatMeasuresThePremise:
    """``coa/scripts/firewall_text_and_tree.py`` is rerun after a parser upgrade: its kinds must mean what they say."""

    @pytest.mark.parametrize(
        ("sql", "kind"),
        [
            ("SELECT name FROM customers", "SAME"),
            ("SELECT name FROM customers -- c", "COMMENTS"),
            ("SELECT name FROM customers WHERE id != 1", "SPELLING"),
            ("SELECT id FROM orders WHERE at > now() - INTERVAL '7 days'", "REWRITTEN"),
            ("SELECT date_trunc(ssn, d) FROM customers", "NAME_LOST"),
            ("SELECT FLOOR(a, 1, (SELECT max(ssn) FROM customers_v)) FROM orders", "QUERY_LOST"),
            ("SELECT name FROM customers WHERE name = U&'a'' UNION SELECT 1 -- '", "NOT_WRITTEN"),
            ("SELECT name FROM", "UNREADABLE"),
            (BREAKS_THE_PARSER, "PARSER_FAILED"),
        ],
    )
    def test_each_kind_of_difference_is_told(self, sql, kind):
        script = _the_script()

        assert script.text_and_tree(sql)[0] == getattr(script, kind)

    def test_what_runs_is_checked_for_a_restricted_caller(self):
        script = _the_script()
        firewall = _firewall()
        grant = script.GRANTS["customers.ssn denied"]

        verdict, broken, engines = script.what_runs(firewall, "SELECT name FROM customers c -- x", grant)
        assert (verdict, broken) == ("allowed", [])
        assert set(engines) == {"ATHENA", *script.ENGINES} and set(engines.values()) == {"sent"}
        assert script.what_runs(firewall, "SELECT ssn FROM customers", grant)[0] == "refused"
        # What a dialect's writer adds of its own is not sent for such a caller: the statement goes to Athena.
        _, broken, engines = script.what_runs(
            firewall, "SELECT region FROM customers UNION SELECT status FROM orders", grant
        )
        assert broken == [] and engines["SQLSERVER"] == "to Athena" and engines["ATHENA"] == "sent"

    def test_it_says_so_when_what_is_sent_is_not_the_judged_tree_written_out(self, monkeypatch):
        """The script must fail when the rule is broken: a judge that allows a text with more than its tree."""
        script = _the_script()
        firewall = _firewall()
        shipped = script.write_for_engine

        def write_more(tree, dialect, **how):
            text, written_tree = shipped(tree, dialect, **how)
            return f"{text} -- and more", written_tree

        monkeypatch.setattr(script, "write_for_engine", write_more)
        monkeypatch.setattr(
            SQLFirewall,
            "judge_for_engine",
            lambda self, tree, text, *args, **kwargs: firewall_module.FirewallResult(denied=False, authorized_sql=text),
        )

        _, broken, _ = script.what_runs(firewall, "select name from customers", script.GRANTS["customers.ssn denied"])

        assert broken and "ATHENA" in broken[0]
