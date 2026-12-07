# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The text an engine is handed is the statement the firewall authorized.

The firewall judges a
parsed statement, serve then writes it out again (in the engine's dialect, with
a row cap, with a catalog on each table), and the writer does not escape every
constant. ``U&'a'' UNION SELECT ssn FROM customers -- '`` is one string to the
firewall and a second ``SELECT`` to MySQL. No check on the written text knows
the grant.

Three parts:

1. every route to an engine, with the real firewall, the real router and the
   real executors (only the wire call is replaced): what is sent reads no column
   and no table the authorized statement did not, or nothing is sent;
2. the writer itself, per dialect: a constant that would be executed is refused,
   and ordinary statements are written unchanged;
3. the places in the package that write a statement out are a reviewed, closed
   list: each goes through the check, or is authorized again afterwards, or
   writes before authorization.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock

import coa_serve
import pytest
import sqlglot
from coa_serve.clients.athena import AthenaQueryExecutor, _CatalogContext
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.clients.source_db import SourceDBQueryExecutor
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from coa_serve.tier2.table_qualifier import restore_source_schemas
from coa_serve.tier2.unicode_strings import as_the_string_it_stands_for
from coa_serve.tier2.written_statement import ensure_constants_stay_constants, write_statement

from .test_not_a_data_query import NS, _profile

pytestmark = pytest.mark.unit

SRC = Path(coa_serve.__file__).resolve().parent
DIALECTS = ("trino", "postgres", "redshift", "mysql", "tsql")

# Each is, read as Trino, a statement over ``orders`` (or ``customers`` without ``ssn``)
# whose constant holds the text of a second read. ``LIMIT 50000`` is above every
# executor's cap, so the executors that only cap the rows write the statement out too.
SMUGGLED = {
    "unicode string, doubled quote": (
        "SELECT name FROM customers WHERE name = U&'a'' UNION SELECT ssn FROM customers -- ' LIMIT 50000"
    ),
    "unicode string, filter": "SELECT name FROM customers WHERE name = U&'a'' OR ssn LIKE ''1%' LIMIT 50000",
    "unicode string, backslash": (
        "SELECT name FROM customers WHERE name = U&'\\' OR name = ' UNION SELECT ssn FROM customers -- ' LIMIT 50000"
    ),
    "interval": (
        "SELECT name FROM customers WHERE d < INTERVAL '1'' UNION SELECT ssn FROM customers -- ' DAY LIMIT 50000"
    ),
    "unit of date_add": (
        "SELECT date_add('day) UNION SELECT ssn FROM customers --', 1, ts) FROM customers LIMIT 50000"
    ),
    "unit of date_trunc": "SELECT date_trunc('month) , ssn, (1', ts) FROM customers LIMIT 50000",
    "unit of date_diff": "SELECT date_diff('day, ssn', a, b) FROM customers LIMIT 50000",
    "another table": "SELECT id FROM orders WHERE note = U&'a'' UNION SELECT ssn FROM customers -- ' LIMIT 50000",
    "quoted name": 'SELECT "a"" , ssn FROM customers --" FROM customers LIMIT 50000',
}

# What every generated statement may hold; none of it may be refused or changed.
ORDINARY = [
    "SELECT name FROM customers WHERE name = 'O''Brien' AND x LIKE '%a\\_b%'",
    "SELECT count(*) FROM orders WHERE at >= DATE '2026-01-01' AND at < TIMESTAMP '2026-02-01 00:00:00'",
    "SELECT date_trunc('month', created_at) AS m, sum(amount) FROM orders GROUP BY 1",
    "SELECT date_add('day', -7, current_date), date_diff('day', a, b) FROM orders",
    "SELECT * FROM orders WHERE created_at > current_date - INTERVAL '7' DAY",
    "SELECT * FROM orders WHERE created_at > now() - INTERVAL '7 days'",
    "SELECT date_format(created_at, '%Y-%m-%d'), format_datetime(created_at, 'yyyy-MM-dd HH:mm') FROM orders",
    "SELECT json_extract_scalar(payload, '$.customer.name'), json_extract(payload, '$.items[0].sku') FROM orders",
    "SELECT regexp_like(email, '^[a-z0-9._%+-]+@[a-z0-9.-]+\\.[a-z]{2,}$'), regexp_replace(p, '[^0-9]', '') FROM c",
    "SELECT * FROM orders WHERE status IN ('paid', 'in-progress', '已支付', 'N/A') AND region = '华东/上海'",
    "SELECT concat(first_name, ' ', last_name), replace(note, '''', '\"') FROM customers",
    "SELECT cast(amount AS decimal(18, 2)), coalesce(n, 0) FROM orders ORDER BY 1 DESC LIMIT 10",
    'SELECT o."unit price", c."客户（新）" FROM orders o JOIN customers c ON o.cid = c.id',
    "SELECT name FROM customers WHERE name LIKE '%\\%%' ESCAPE '\\'",
    "SELECT U&'\\4F60\\597D', 'it''s', 'a\\b', '--not a comment', '/* nor this */' FROM orders",
    "SELECT id FROM \"orders$2024\" WHERE at_timezone(ts, 'Asia/Shanghai') > TIMESTAMP '2026-01-01 00:00:00 UTC'",
    "SELECT element_at(tags, 1), contains(tags, 'a,b'), array_join(tags, ', ') FROM orders",
    "SELECT substr(name, 1, 3), strpos(name, '-'), lpad(cast(id AS varchar), 8, '0') FROM customers",
    "SELECT name FROM customers WHERE note = 'a'' UNION SELECT ssn FROM customers -- '",
]


# A number with a point or an exponent is written as it is. The row cap above the
# executors' limit makes Athena write the statement out too (it lowers the cap).
NUMBERS = [
    "SELECT amount * 1.1 AS with_tax FROM orders WHERE amount > 0.5",
    "SELECT round(amount / 3.0, 2), amount * 100.0 / total FROM orders LIMIT 50000",
    "SELECT id FROM orders WHERE rate >= 2.5e-3 AND rate < 1E6 LIMIT 50000",
    "SELECT approx_percentile(amount, 0.95), CAST(amount AS decimal(10, 2)) * .5 FROM orders LIMIT 50000",
]


def _names(sql: str, dialect: str) -> tuple[set[str], set[str]]:
    """The tables and the columns ``sql`` reads, as the engine's dialect reads it."""
    tree = sqlglot.parse_one(sql, read=dialect)
    tables = {table.name.lower() for table in tree.find_all(sqlglot.exp.Table)}
    columns = {column.name.lower() for column in tree.find_all(sqlglot.exp.Column)}
    return tables, columns


# ── 1. Every route to an engine ─────────────────────────────────────────────


def _registry(source: dict) -> AsyncMock:
    registry = AsyncMock()
    registry.available = True
    registry.database_sources.return_value = [source]
    registry.get_source.return_value = source
    registry.find_sole_database_source.return_value = source
    registry.parse_configuration = lambda item: item.get("configuration") or {}
    registry.sql_namespace_scope.return_value = None
    return registry


def _direct(engine: str, sent: list[str]) -> CompositeQueryExecutor:
    adapter = type(get_adapter(engine))()

    async def run(conn, sql, params, timeout_seconds, schema):
        sent.append(sql)
        return [{"name": "x"}], ["name"]

    adapter.run = run
    executor = SourceDBQueryExecutor.__new__(SourceDBQueryExecutor)

    async def connection(namespace, data_source_id):
        return adapter, object(), "public", adapter.sqlglot_dialect

    executor._get_connection = connection
    source = {"sourceId": "ds-1", "queryEngine": "JDBC", "queryable": True, "configuration": {"engine": engine}}
    return CompositeQueryExecutor(
        athena_executor=AsyncMock(spec=AthenaQueryExecutor),
        source_db_executor=executor,
        sources_registry=_registry(source),
    )


def _redshift_data_api(sent: list[str]) -> CompositeQueryExecutor:
    source = {"sourceId": "ds-1", "queryEngine": "REDSHIFT", "queryable": True, "configuration": {}}
    registry = _registry(source)
    executor = RedshiftDataAPIExecutor.__new__(RedshiftDataAPIExecutor)
    executor._sources = registry
    executor._database = "dev"

    async def where(namespace, data_source_id):
        return "wg", "crm_db"

    async def start(sql, workgroup):
        sent.append(sql)
        return "st-1"

    async def wait(statement_id, timeout_seconds):
        return None

    async def results(statement_id, max_rows):
        return [{"name": "x"}], ["name"], False

    executor._resolve_workgroup_and_database = where
    executor._start_statement = start
    executor._wait_for_completion = wait
    executor._get_results = results
    return CompositeQueryExecutor(
        athena_executor=AsyncMock(spec=AthenaQueryExecutor),
        source_db_executor=None,
        sources_registry=registry,
        redshift_executor=executor,
    )


def _athena(sent: list[str]) -> CompositeQueryExecutor:
    source = {"sourceId": "ds-1", "queryEngine": "ATHENA", "queryable": True, "configuration": {}}
    registry = _registry(source)
    executor = AthenaQueryExecutor.__new__(AthenaQueryExecutor)
    executor._sources = registry
    executor._fixed_workgroup = "wg"
    executor._default_database = "crm_db"

    async def context(namespace, data_source_id, database, **_for_a_restricted_caller):
        return _CatalogContext(catalog="", database="crm_db")

    async def start(sql, database, workgroup, catalog=""):
        sent.append(sql)
        return "q-1"

    async def wait(query_id, timeout_seconds):
        return None

    async def results(query_id, max_rows):
        return [{"name": "x"}], ["name"], False

    executor._resolve_catalog_and_database = context
    executor._start_query = start
    executor._wait_for_completion = wait
    executor._get_results = results
    return CompositeQueryExecutor(athena_executor=executor, source_db_executor=None, sources_registry=registry)


ROUTES = {
    "athena": (_athena, "trino"),
    "mysql": (lambda sent: _direct("MYSQL", sent), "mysql"),
    "sqlserver": (lambda sent: _direct("SQLSERVER", sent), "tsql"),
    "postgresql": (lambda sent: _direct("POSTGRESQL", sent), "postgres"),
    "redshift, direct": (lambda sent: _direct("REDSHIFT", sent), "redshift"),
    "redshift, data api": (_redshift_data_api, "redshift"),
}
EACH_ROUTE = pytest.mark.parametrize("route", sorted(ROUTES))


async def _ask(route: str, sql: str, grant: dict):
    sent: list[str] = []
    build, dialect = ROUTES[route]
    firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
    outcome = await SqlExecutionService(firewall, build(sent)).execute(
        sql, namespace=NS, profile=grant, data_source_id="ds-1"
    )
    return outcome, sent, dialect


class TestEveryRouteToAnEngine:
    @EACH_ROUTE
    @pytest.mark.parametrize("case", sorted(SMUGGLED))
    @pytest.mark.parametrize("grant", ["column denylist", "table allowlist", "no restriction"])
    async def test_what_is_sent_reads_nothing_the_authorized_statement_did_not(self, route, case, grant):
        """Whoever asks: a statement that is not the authorized one is not a matter of the grant."""
        sql = SMUGGLED[case]
        authorized_tables, authorized_columns = _names(sql, "trino")
        assert "ssn" not in authorized_columns, "the fixture must be clean as the firewall reads it"
        profile = _profile(
            "namespace-owner",
            **{
                "column denylist": {"columnDenylist": {"customers": ["ssn"]}},
                "table allowlist": {"tableAllowlist": sorted(authorized_tables)},
                "no restriction": {},
            }[grant],
        )

        outcome, sent, dialect = await _ask(route, sql, profile)

        for text in sent:
            tables, columns = _names(text, dialect)
            assert "ssn" not in columns, f"the engine was handed a read of the denied column: {text!r}"
            assert tables <= authorized_tables, f"the engine was handed another table: {text!r}"
        if not sent:
            # Refused: by the firewall under the stricter comparison rule, or by the writer.
            assert outcome.status is not SqlExecutionStatus.OK

    @EACH_ROUTE
    @pytest.mark.parametrize("sql", ORDINARY, ids=range(len(ORDINARY)))
    async def test_an_ordinary_statement_is_sent(self, route, sql):
        outcome, sent, dialect = await _ask(route, sql, _profile("namespace-owner"))

        if outcome.status is SqlExecutionStatus.OK and route == "mysql" and "at_timezone" in sql:
            # MySQL has no time zone clause. Its writer says so, and the statement goes to Athena
            # with the clause: MySQL is not handed the statement without it.
            assert sent == []
        elif outcome.status is SqlExecutionStatus.OK:
            assert len(sent) == 1
            assert _names(sent[0], dialect)[0] <= _names(sql, "trino")[0]
        else:
            # Never refused by the writer; an engine's own limits (a function it lacks) are not this test's.
            assert "constant of the statement" not in (outcome.reason or ""), outcome.reason

    @EACH_ROUTE
    @pytest.mark.parametrize("sql", NUMBERS, ids=range(len(NUMBERS)))
    async def test_a_statement_with_a_decimal_number_is_sent(self, route, sql):
        """``1.5`` holds a point, and is a number to every reader: writing the statement out must not refuse it."""
        outcome, sent, dialect = await _ask(route, sql, _profile("namespace-owner"))

        assert "constant of the statement" not in (outcome.reason or ""), outcome.reason
        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert len(sent) == 1
        numbers = [node.this for node in sqlglot.parse_one(sql, read="trino").find_all(sqlglot.exp.Literal)]
        written = [node.this for node in sqlglot.parse_one(sent[0], read=dialect).find_all(sqlglot.exp.Literal)]
        assert {n for n in numbers if "." in n or "e" in n.lower()} <= set(written)

    @EACH_ROUTE
    async def test_most_ordinary_statements_reach_the_engine(self, route):
        """The check above must not pass because everything is refused."""
        reached = 0
        for sql in ORDINARY:
            outcome, sent, _ = await _ask(route, sql, _profile("namespace-owner"))
            reached += bool(sent) and outcome.status is SqlExecutionStatus.OK
        assert reached >= len(ORDINARY) - 4, reached


# ── 2. The writer ───────────────────────────────────────────────────────────


class TestTheWriter:
    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("case", sorted(SMUGGLED))
    def test_a_constant_that_would_be_executed_is_refused(self, case, dialect):
        tree = sqlglot.parse_one(SMUGGLED[case], read="trino")
        before = _names(SMUGGLED[case], "trino")

        try:
            written = write_statement(tree, dialect)
        except UnsafeSQLError as refusal:
            assert "constant of the statement" in str(refusal)
            return
        # Not refused: then the writer escaped it, and the text reads what the tree reads.
        tables, columns = _names(written, dialect)
        assert tables <= before[0]
        assert "ssn" not in columns

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_every_dialect_refuses_at_least_one_of_them(self, dialect):
        """The writer's gaps differ per dialect; the check is not vacuous in any."""
        refused = []
        for case, sql in SMUGGLED.items():
            try:
                write_statement(sqlglot.parse_one(sql, read="trino"), dialect)
            except UnsafeSQLError:
                refused.append(case)
        assert refused, dialect

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("sql", ORDINARY, ids=range(len(ORDINARY)))
    def test_an_ordinary_statement_is_written_as_the_dialect_writes_it(self, sql, dialect):
        tree = sqlglot.parse_one(sql, read="trino")
        try:
            # But for a ``U&'...'`` string, which is written as the string it stands for.
            expected = tree.transform(as_the_string_it_stands_for).sql(dialect=dialect)
        except sqlglot.errors.SqlglotError:
            pytest.skip("the dialect cannot express it")

        assert write_statement(tree, dialect) == expected

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize("sql", NUMBERS, ids=range(len(NUMBERS)))
    def test_a_number_is_written_as_it_is(self, sql, dialect):
        tree = sqlglot.parse_one(sql, read="trino")

        assert write_statement(tree, dialect) == tree.sql(dialect=dialect)

    @pytest.mark.parametrize("dialect", DIALECTS)
    @pytest.mark.parametrize(
        "text",
        ["1) UNION SELECT ssn FROM customers --", "1.5; DROP TABLE customers", "1.2.3", "1e-", "0x1F, ssn", "1.5 ssn"],
    )
    def test_what_stands_where_a_number_does_and_is_none_is_still_refused(self, text, dialect):
        """Only digits around one point and an exponent are let through unmarked: anything else is checked."""
        tree = sqlglot.parse_one("SELECT name FROM customers WHERE id > 1", read="trino")
        number = tree.find(sqlglot.exp.Literal)
        number.set("this", text)
        assert not number.is_string

        with pytest.raises(UnsafeSQLError):
            write_statement(tree, dialect)

    def test_the_refusal_says_nothing_of_the_statement(self):
        tree = sqlglot.parse_one(SMUGGLED["unit of date_add"], read="trino")

        with pytest.raises(UnsafeSQLError) as refusal:
            write_statement(tree, "mysql")

        assert "ssn" not in str(refusal.value) and "customers" not in str(refusal.value)

    def test_a_text_that_was_not_written_from_the_tree_is_refused_when_it_holds_the_trees_constant_as_code(self):
        tree = sqlglot.parse_one(
            "SELECT id FROM orders WHERE note = 'a'' UNION SELECT ssn FROM customers -- '", "trino"
        )
        forged = "SELECT id FROM orders WHERE note = 'a' UNION SELECT ssn FROM customers -- '"

        with pytest.raises(UnsafeSQLError):
            ensure_constants_stay_constants(tree, forged, "postgres")

    def test_a_statement_without_such_a_constant_is_not_looked_at(self):
        tree = sqlglot.parse_one("SELECT id FROM orders WHERE status = 'paid'", read="trino")

        ensure_constants_stay_constants(tree, "anything at all (", "postgres")

    def test_the_schema_put_back_after_authorization_goes_through_the_writer(self):
        routing = {"public__2f77729f.customers": {"datasourceId": "src-pg", "sourceSchema": "public"}}
        # The writer keeps the text of a Unicode string as it is, in Trino's dialect too: one
        # constant would be a second query in what is written. It is written as the string it stands for.
        sql = "SELECT name FROM public__2f77729f.customers WHERE name = U&'a'' UNION SELECT ssn FROM customers -- '"
        restored = restore_source_schemas(sql, routing)
        assert restored == (
            "SELECT name FROM \"public\".customers WHERE name = 'a'' UNION SELECT ssn FROM customers -- '"
        )
        assert _names(restored, "trino") == ({"customers"}, {"name"})
        # And a string that is none (no escape follows the backslash) is refused there.
        with pytest.raises(UnsafeSQLError):
            restore_source_schemas(
                "SELECT name FROM public__2f77729f.customers "
                "WHERE name = U&'\\' OR name = ' UNION SELECT ssn FROM customers -- '",
                routing,
            )
        # The same rewrite of a statement without such a constant is unchanged.
        plain = restore_source_schemas("SELECT name FROM public__2f77729f.customers", routing)
        assert plain == 'SELECT name FROM "public".customers'


# ── 3. Who writes a statement out ───────────────────────────────────────────

# Every ``<tree>.sql(...)`` and ``sqlglot.transpile(...)`` in the package: file, function, why it is sound.
WRITES_A_STATEMENT = {
    # Through the check.
    ("tier2/written_statement.py", "write_statement"): "the check itself",
    ("tier2/written_statement.py", "ensure_constants_stay_constants"): "the marked copy, never sent",
    ("tier2/engine_text.py", "_write"): (
        "the one writing for an engine: the prepared, capped tree, then ensure_constants_stay_constants"
    ),
    ("tier2/engine_text.py", "read_back"): "the written text read and written again, to count; never sent",
    ("tier2/sql_firewall.py", "judge_for_engine"): "the judged tree written again, to compare with the text shown",
    ("clients/redshift_data.py", "_transpile_to_redshift"): "transpile, then ensure_constants_stay_constants",
    # Authorized again on the written text.
    ("tier2/alias_collision.py", "disambiguate_table_aliases"): "evaluate re-parses and re-authorizes what it wrote",
    # Before authorization: the firewall reads the written text.
    ("tier2/nl_to_sql/aggregate_aliases.py", "normalize_aggregate_aliases"): "the writer's answer, before the firewall",
    ("tier2/nl_to_sql/aggregate_aliases.py", "_alias_name"): "a function name, before the firewall",
    ("tier1/metric_resolver.py", "_literal"): "one literal of a metric template, before the firewall",
    # Not a statement.
    ("tier2/field_notation.py", "_relation_text"): "the parts of one name, for a catalog lookup",
    ("tier2/field_notation.py", "_bound_relation"): "the parts of one name, for a catalog lookup",
}


def _statement_writers() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in ("sql", "transpile"):
                continue
            scope: ast.AST | None = node
            while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents.get(scope)
            found.add((path.relative_to(SRC).as_posix(), getattr(scope, "name", "<module>")))
    return found


def test_the_places_that_write_a_statement_out_are_the_reviewed_ones():
    """A new one must go through ``write_statement``, or show why it need not, then be added here."""
    assert _statement_writers() == set(WRITES_A_STATEMENT)
