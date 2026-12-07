# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A statement the parser cannot read within its bound is refused wherever the data service parses.

``coa_common.sql_parse_limits`` bounds the parser itself; ``coa_serve`` installs it
when it is imported. These tests hold the other half: at every place of this
package that parses a statement, such a statement comes back at once, and either
is refused there or is left for the firewall that every way in runs first.

Three statements stand for the kind (the full list is in
``libs/common/tests/unit/test_sql_parse_limits.py``): two that sqlglot 30.8 never
returned from, one whose cost doubles with every level. Every call runs under a
signal alarm, so a parser that spins fails in seconds.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import coa_serve
import pytest
import sqlglot
import sqlglot.parser
from coa_common import sql_parse_limits
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.composite_executor import _write_for_engine
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor, RedshiftQueryError
from coa_serve.clients.source_db import SourceDBQueryExecutor
from coa_serve.exceptions import AccessDeniedError
from coa_serve.schema_visibility import _parse_sql
from coa_serve.tier2.engine_text import read_back
from coa_serve.tier2.field_notation import stored_table_fields
from coa_serve.tier2.judged_statement import StatementJudge
from coa_serve.tier2.nl_to_sql.aggregate_aliases import normalize_aggregate_aliases
from coa_serve.tier2.nl_to_sql.sql_generator import _is_prose_taken_for_sql, _referenced_tables
from coa_serve.tier2.registered_relations import referenced_names, refusal_at_run
from coa_serve.tier2.sql_firewall import (
    NamespaceSQLScopeError,
    SQLFirewall,
    UnsafeSQLError,
    is_data_changing_statement,
)
from coa_serve.tier2.strategy import is_unmarked_literal_refusal_sql, reads_no_stored_table
from coa_serve.tier2.table_qualifier import (
    AMBIGUOUS_KEY,
    QualificationError,
    _reference_signature,
    ambiguous_reference,
    is_fully_catalog_qualified,
    qualify_cross_source_sql,
    restore_source_schemas,
)
from sqlglot.errors import ParseError

from .registered_relations_lab import Lab
from .test_not_a_data_query import NS, _layered, _request

pytestmark = pytest.mark.unit

NEVER_RETURNED = "SELECT name FROM customers AS t (name, NOT ssn)"
NEVER_RETURNED_IN_A_CTE = "WITH c (name, NOT ssn) AS (SELECT name, ssn FROM customers) SELECT name FROM c"
DOUBLES_PER_LEVEL = "SELECT name FROM customers WHERE tags = " + "ARRAY[" * 40 + "1" + "]" * 40
TOO_COSTLY = (NEVER_RETURNED, NEVER_RETURNED_IN_A_CTE, DOUBLES_PER_LEVEL)
READINGS = ("trino", "postgres", "redshift", "mysql")

SRC = Path(coa_serve.__file__).parent
ROUTING = {
    "customers": {"datasourceId": "ds-a", "schema": "sales"},
    "orders": {"datasourceId": "ds-b", "schema": "public"},
}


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


def test_importing_the_package_puts_the_bound_on_the_parser():
    """``coa_serve/__init__.py`` installs it, so no module of the package can parse without it."""
    assert "sql_parse_limits" in (SRC / "__init__.py").read_text()
    for owner, name in ((sqlglot.parser.Parser, "_parse"), (sqlglot.parser.Parser, "_advance")):
        assert getattr(owner, name).__module__ == sql_parse_limits.__name__, name
    with must_end(), pytest.raises(sql_parse_limits.StatementTooCostlyError):
        sqlglot.parse_one(DOUBLES_PER_LEVEL, read="trino")


# -- every place that parses -------------------------------------------------


def _redshift() -> RedshiftDataAPIExecutor:
    executor = RedshiftDataAPIExecutor.__new__(RedshiftDataAPIExecutor)  # no boto3 client
    executor._sources = MagicMock()
    return executor


def _run(coroutine: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coroutine)


def _restricted_run(sql: str) -> str | None:
    executor = MagicMock()
    executor.identifier_comparison_for = AsyncMock(return_value=None)
    return _run(refusal_at_run(executor, NS, {"columnDenylist": {"customers": ["ssn"]}}, sql))


# What each place does with a statement it cannot parse. ``raises`` names the
# refusal; a value is what the place answers when it leaves the refusing to the
# firewall (the statement unchanged, nothing found, "cannot tell").
RAISES: dict[str, tuple[Callable[[str], Any], type[BaseException]]] = {
    "tier2/sql_firewall.py:SQLFirewall._parse_validated": (
        lambda sql: [SQLFirewall()._parse_validated(sql, reading) for reading in READINGS],
        UnsafeSQLError,
    ),
    "tier2/sql_firewall.py:SQLFirewall.validate_namespace_sql_scope": (
        lambda sql: SQLFirewall.validate_namespace_sql_scope(
            sql,
            native_databases=frozenset({"sales"}),
            federated_catalog_schemas=frozenset(),
            default_catalog="awsdatacatalog",
        ),
        NamespaceSQLScopeError,
    ),
    "tier2/field_notation.py:stored_table_fields": (stored_table_fields, ParseError),
    "clients/redshift_data.py:RedshiftDataAPIExecutor._authorize_rewritten_sql": (
        lambda sql: _run(_redshift()._authorize_rewritten_sql(sql, NS, "sales", None)),
        RedshiftQueryError,
    ),
    "tier2/table_qualifier.py:qualify_cross_source_sql": (
        lambda sql: _run(qualify_cross_source_sql(sql, ROUTING, None, namespace=NS)),
        QualificationError,
    ),
    "clients/composite_executor.py:_write_for_engine": (
        lambda sql: [
            _write_for_engine(sql, get_adapter(engine), max_rows=10, judged=judged)
            for engine in ("POSTGRESQL", "MYSQL", "SQLSERVER")
            for judged in (False, True)
        ],
        ParseError,  # the router then hands the statement to Athena, whose safety check refuses it
    ),
    "clients/redshift_data.py:RedshiftDataAPIExecutor._qualified_for_redshift": (
        lambda sql: [
            RedshiftDataAPIExecutor._qualified_for_redshift(sql, "sales", judged=judged) for judged in (False, True)
        ],
        RedshiftQueryError,
    ),
    # Only for a caller whose grant restricts tables or columns: the statement is written from its tree.
    "clients/athena.py:AthenaQueryExecutor._written_for_a_restricted_caller": (
        lambda sql: AthenaQueryExecutor._written_for_a_restricted_caller(sql, 10, StatementJudge),
        AccessDeniedError,
    ),
}

ANSWERS: dict[str, tuple[Callable[[str], Any], Callable[[str], Any]]] = {
    "tier2/sql_firewall.py:is_data_changing_statement": (is_data_changing_statement, lambda sql: False),
    "tier2/sql_firewall.py:SQLFirewall.requires_namespace_scope_check": (
        SQLFirewall.requires_namespace_scope_check,
        lambda sql: True,  # cannot tell: the scope check runs, and refuses
    ),
    "tier2/sql_firewall.py:SQLFirewall._analyze_refs": (
        lambda sql: [SQLFirewall._analyze_refs(sql, reading) for reading in (*READINGS, None)],
        lambda sql: [None] * 5,
    ),
    "tier2/sql_firewall.py:SQLFirewall.extract_tables": (SQLFirewall.extract_tables, lambda sql: []),
    "tier2/strategy.py:reads_no_stored_table": (reads_no_stored_table, lambda sql: False),
    "tier2/strategy.py:is_unmarked_literal_refusal_sql": (is_unmarked_literal_refusal_sql, lambda sql: False),
    "tier2/registered_relations.py:referenced_names": (referenced_names, lambda sql: frozenset()),
    "tier2/registered_relations.py:refusal_at_run": (
        _restricted_run,
        lambda sql: "Access denied: the statement to run could not be read for its tables",
    ),
    "tier2/nl_to_sql/sql_generator.py:_referenced_tables": (_referenced_tables, lambda sql: []),
    "tier2/nl_to_sql/sql_generator.py:_is_prose_taken_for_sql": (
        lambda sql: _is_prose_taken_for_sql(sql, "trino"),
        lambda sql: False,  # it names a table: the firewall's to refuse
    ),
    "tier2/nl_to_sql/aggregate_aliases.py:normalize_aggregate_aliases": (
        lambda sql: normalize_aggregate_aliases(sql, "trino"),
        lambda sql: sql,
    ),
    "tier2/table_qualifier.py:ambiguous_reference": (
        lambda sql: ambiguous_reference(sql, {"customers": {AMBIGUOUS_KEY: ["sales.customers", "crm.customers"]}}),
        lambda sql: "could not parse the SQL to check ambiguous table references (StatementTooCostlyError)",
    ),
    "tier2/table_qualifier.py:is_fully_catalog_qualified": (is_fully_catalog_qualified, lambda sql: False),
    "tier2/table_qualifier.py:restore_source_schemas": (
        lambda sql: restore_source_schemas(sql, ROUTING),
        lambda sql: sql,
    ),
    "tier2/table_qualifier.py:_reference_signature": (lambda sql: _reference_signature(sql, "trino"), lambda sql: None),
    "schema_visibility.py:_parse_sql": (_parse_sql, lambda sql: None),
    "clients/athena.py:AthenaQueryExecutor._try_parse": (AthenaQueryExecutor._try_parse, lambda sql: None),
    # The second text the DISTINCT / ORDER BY count looks at: without it the count has the written text alone.
    "tier2/engine_text.py:read_back": (
        lambda sql: [read_back(sql, reading) for reading in (*READINGS, "tsql")],
        lambda sql: [None] * 5,
    ),
    "clients/redshift_data.py:RedshiftDataAPIExecutor._transpile_to_redshift": (
        RedshiftDataAPIExecutor._transpile_to_redshift,
        lambda sql: sql,
    ),
    "clients/redshift_data.py:RedshiftDataAPIExecutor._inject_limit": (
        lambda sql: RedshiftDataAPIExecutor._inject_limit(sql, 10),
        lambda sql: f"{sql} LIMIT 10",
    ),
}

# Read the text of a statement next to the tree a parse of the same text gave
# them, so the statement has been through the bound by then. The tokenizer's own
# bound is the length.
READ_BESIDE_THE_PARSED_TREE = {
    "tier2/sql_firewall.py:_holds_table_keyword",
    "tier2/sql_firewall.py:_unread_query",
    "tier2/sql_firewall.py:_restricted_name_outside_the_tree",
    "tier2/written_statement.py:ensure_constants_stay_constants",
    "tier2/written_meaning.py:_written",
    # The text an engine is handed, beside the tree it was written from (``write_for_engine``).
    "tier2/engine_text.py:more_than_the_tree",
    "tier2/engine_text.py:stray_word",
}

# Needs the registry of a data domain: held by ``test_the_router_asked_to_name_the_schema``, below.
ONLY_WITH_A_DATA_DOMAIN = {"clients/composite_executor.py:CompositeQueryExecutor.schema_named"}


def _places_that_parse() -> set[str]:
    """``file:function`` of every call of sqlglot's parse / parse_one / transpile / tokenize in the package."""
    found: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text()
        if "sqlglot" not in source:
            continue

        def walk(node: ast.AST, inside: tuple[str, ...], file: str = path.relative_to(SRC).as_posix()) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    walk(child, (*inside, child.name))
                    continue
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in {"parse", "parse_one", "transpile", "tokenize"}
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id == "sqlglot"
                ):
                    found.add(f"{file}:{'.'.join(inside)}")
                walk(child, inside)

        walk(ast.parse(source), ())
    return found


def test_every_place_that_parses_is_held_here():
    """A new call of the parser fails this until it is given a line above, and so a test."""
    held = set(RAISES) | set(ANSWERS) | READ_BESIDE_THE_PARSED_TREE | ONLY_WITH_A_DATA_DOMAIN
    assert _places_that_parse() == held


@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
@pytest.mark.parametrize("place", sorted(RAISES))
def test_the_place_refuses(place, sql):
    call, refusal = RAISES[place]
    with must_end(), pytest.raises(refusal):
        call(sql)


@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
@pytest.mark.parametrize("place", sorted(ANSWERS))
def test_the_place_answers_at_once_and_allows_nothing(place, sql):
    call, expected = ANSWERS[place]
    with must_end():
        assert call(sql) == expected(sql)


# -- every way in ------------------------------------------------------------

GRANTS = {
    "no restriction": {},
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "tables": {"tableAllowlist": ["customers"]},
}
SOURCES = {"athena": "ds-a", "postgresql": "ds-b", "mysql": "ds-c", "sqlserver": "ds-d"}


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "customers")
        for source_id, engine in (("ds-b", "POSTGRESQL"), ("ds-c", "MYSQL"), ("ds-d", "SQLSERVER")):
            lab.source(source_id, engine=engine, discoveredSchemas=["public"])
            lab.approve(source_id, "public", "customers")
        yield lab


@pytest.mark.parametrize("grant", sorted(GRANTS))
@pytest.mark.parametrize("source", sorted(SOURCES))
@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
class TestEveryWayIn:
    """Nothing reaches an engine, and the answer comes back, whoever asks and wherever it would run."""

    async def test_a_metric_whose_expression_is_such_a_statement(self, lab, sql, source, grant):
        """Tier 1 refuses the metric; the question goes on to the writer, whose stand-in reads no table."""
        with must_end():
            await lab.metric(sql, GRANTS[grant], SOURCES[source])
        assert [run["sql"] for run in lab.runs if "customers" in run["sql"]] == []

    async def test_a_statement_the_sql_agent_asks_to_run(self, lab, sql, source, grant):
        with must_end():
            outcome = await lab.service(sql, GRANTS[grant], SOURCES[source])
        assert lab.runs == []
        assert outcome.status.value == "unsafe"

    async def test_a_statement_the_writer_or_the_graph_translator_hands_back(self, lab, sql, source, grant):
        """NL->SQL writes it first; with nothing run, the question goes on to the graph path, which is handed it too."""
        orchestrator, _ = _layered(nl_sql=sql, vkg_sql=sql, executor=lab.router)
        orchestrator._firewall = lab.firewall
        request = _request("namespace-owner", "names of the customers", dataSourceId=SOURCES[source])
        request.profile.update(GRANTS[grant])
        # A refusal is as good as an answer without rows.
        with must_end(), contextlib.suppress(Exception):
            await orchestrator.resolve(request)
        assert lab.runs == []

    async def test_the_router_asked_to_name_the_schema(self, lab, sql, source, grant):
        """Before a statement is judged its bare table names are given their schema; this one is left as it came."""
        with must_end():
            assert await lab.router.schema_named(sql, namespace=NS, data_source_id=SOURCES[source]) == sql

    async def test_the_router_handed_it_directly(self, lab, sql, source, grant):
        with must_end(), pytest.raises(UnsafeSQLError, match="Failed to parse SQL statement"):
            await lab.router.execute(sql, namespace=NS, data_source_id=SOURCES[source])
        assert lab.runs == []


@pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
class TestTheExecutorsRefuseBeforeTheySend:
    """Each executor runs the firewall's safety check on what it was handed, in the reading of its engine."""

    @pytest.mark.parametrize("dialect", ["postgres", "mysql", "tsql", "redshift"])
    async def test_a_direct_database(self, sql, dialect, monkeypatch):
        monkeypatch.setattr("coa_serve.clients.source_db.boto3", MagicMock())
        executor = SourceDBQueryExecutor(data_sources_table="test-table")
        adapter = MagicMock()
        adapter.run = AsyncMock()
        executor._get_connection = AsyncMock(return_value=(adapter, object(), "", dialect))  # type: ignore[method-assign]
        with must_end(), pytest.raises(UnsafeSQLError):
            await executor.execute(sql, namespace=NS, data_source_id="ds")
        adapter.run.assert_not_awaited()

    async def test_redshift_serverless(self, sql):
        executor = _redshift()
        executor._client = MagicMock()
        with must_end(), pytest.raises(UnsafeSQLError):
            await executor.execute(sql, namespace=NS, data_source_id="ds")
        assert executor._client.mock_calls == []

    async def test_athena(self, sql):
        executor = AthenaQueryExecutor.__new__(AthenaQueryExecutor)  # no boto3 client
        executor._client = MagicMock()
        with must_end(), pytest.raises(UnsafeSQLError):
            await executor.execute(sql, namespace=NS)
        assert executor._client.mock_calls == []


class TestTheFirewallItself:
    @pytest.mark.parametrize("grant", sorted(GRANTS))
    @pytest.mark.parametrize("reading", [*READINGS, "tsql", "athena"])
    @pytest.mark.parametrize("sql", TOO_COSTLY, ids=["alias list", "cte list", "nested arrays"])
    def test_evaluate_refuses_in_every_reading(self, sql, reading, grant):
        if reading == "tsql" and sql is DOUBLES_PER_LEVEL:
            sql = "SELECT " + "STRUCT(" * 40 + "name" + ")" * 40 + " FROM customers"  # T-SQL has no bracket arrays
        with must_end(), pytest.raises(UnsafeSQLError, match="Failed to parse SQL statement"):
            SQLFirewall().evaluate(sql, GRANTS[grant] or None, NS, dialect=reading)

    def test_the_statements_beside_them_are_judged_by_the_grant(self):
        """The same statements without the part the parser trips on."""
        firewall = SQLFirewall()
        for sql in (
            "SELECT name FROM customers AS t (name, ssn)",
            "WITH c (name, ssn) AS (SELECT name, ssn FROM customers) SELECT name FROM c",
            "SELECT name FROM customers WHERE tags = ARRAY[ARRAY[1]]",
        ):
            assert not firewall.evaluate(sql, None, NS).denied, sql
            assert firewall.evaluate(sql, {"tableAllowlist": ["orders"]}, NS).denied, sql


async def test_naming_the_schema_reads_an_ordinary_statement_on_these_sources(lab):
    """So the test above reaches the parse: where the engine looks in one place a bare name gets its schema."""
    named = await lab.router.schema_named("SELECT name FROM customers", namespace=NS, data_source_id=SOURCES["mysql"])
    assert named != "SELECT name FROM customers"
    assert "public" in named
