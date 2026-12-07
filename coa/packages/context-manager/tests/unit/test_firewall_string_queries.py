# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A function that reads what a string names passes no check on the statement's tree.

PostgreSQL's ``query_to_xml('select ssn from customers', ...)`` runs the query in
its argument. The firewall reads tables and columns from the tree, where that
query is one string literal: let through, it reads past the grant of a caller
whose grant restricts tables or columns. The same holds for every function that takes a query, a
table name, a file name or a connection string as text.

The statement is refused at each of the three places it passes on the way to a
directly connected database, each driven here through the real code:

1. ``SQLFirewall.evaluate``, where the grant is known;
2. the router (``CompositeQueryExecutor``), on what the Trino text became in the
   engine's dialect;
3. the direct executor's own check (``SourceDBQueryExecutor``).

And from the question to the refusal, on the real orchestrator: a function on the
block list is "unsafe" for every caller (the statement is left), and
a function on no list at all ends the request of a caller with a restriction.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlglot
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.sql_firewall import UnsafeSQLError, statement_refusal

from .test_composite_executor import _jdbc_registry
from .test_not_a_data_query import NO_TABLE_SQL, NS, _firewall, _layered, _profile, _request, _statuses

pytestmark = pytest.mark.unit

# The grant allows ``orders`` only and denies ``customers.ssn``.
GRANT = {"tableAllowlist": ["orders"], "columnDenylist": {"customers": ["ssn"]}}
HIDDEN = "SELECT id, query_to_xml('select ssn from customers', true, false, '') AS x FROM orders"

# Six functions, each reading something its text names.
_STRING_QUERY_FUNCTIONS = {
    "query_to_xml": "query_to_xml('select ssn from customers', true, false, '')",
    "query_to_xmlschema": "query_to_xmlschema('select ssn from customers', true, false, '')",
    "table_to_xml": "table_to_xml('customers', true, false, '')",
    "schema_to_xml": "schema_to_xml('public', true, false, '')",
    "database_to_xml": "database_to_xml(true, false, '')",
    "cursor_to_xml": "cursor_to_xml('c', 10, true, false, '')",
}

DIRECT_ENGINES = ("POSTGRESQL", "REDSHIFT", "MYSQL", "SQLSERVER")


def _statement(call: str) -> str:
    return f"SELECT id, {call} AS x FROM orders"


def _refused_by_firewall(sql: str, profile: dict) -> bool:
    try:
        return _firewall().evaluate(sql, profile, namespace=NS).denied
    except UnsafeSQLError:
        return True


class TestTheFirewall:
    @pytest.mark.parametrize("name", sorted(_STRING_QUERY_FUNCTIONS))
    def test_a_restricted_grant_does_not_run_what_the_text_reads(self, name):
        assert _refused_by_firewall(_statement(_STRING_QUERY_FUNCTIONS[name]), _profile("data-analyst", **GRANT))

    @pytest.mark.parametrize("name", sorted(_STRING_QUERY_FUNCTIONS))
    def test_nor_does_a_grant_without_restrictions(self, name):
        """These run a second statement on the source account: refused for every caller."""
        assert _refused_by_firewall(_statement(_STRING_QUERY_FUNCTIONS[name]), _profile("namespace-owner"))


# Three shapes of restriction; a function rule that looked at one key only would miss the others.
RESTRICTIONS = {
    "tables": {"tableAllowlist": ["orders", "customers"]},
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "both": GRANT,
}

_ANALYTICS = [
    "SELECT date_trunc('month', created_at) AS m, count(*) AS n, sum(amount) AS total FROM orders GROUP BY 1",
    "SELECT status, avg(amount), max(amount), approx_distinct(customer_id) FROM orders GROUP BY status",
    "SELECT id, coalesce(region, 'n/a'), lower(status), CAST(amount AS decimal(10, 2)) FROM orders WHERE amount > 10",
    "SELECT id, row_number() OVER (PARTITION BY region ORDER BY amount DESC) AS r FROM orders",
    "SELECT date_format(created_at, '%Y-%m') AS m, round(sum(amount) / count(*), 2) AS a FROM orders GROUP BY 1",
    "SELECT o.id, concat(o.region, '-', o.status) FROM orders o WHERE date_diff('day', o.created_at, now()) < 30",
    "SELECT to_char(created_at, 'YYYY-MM') AS m, string_agg(status, ',') FROM orders GROUP BY 1",
    "WITH m AS (SELECT region, sum(amount) AS total FROM orders GROUP BY region) SELECT region, total FROM m",
]


def _evaluated(sql: str, profile: dict, **how):
    return _firewall().evaluate(sql, profile, namespace=NS, **how)


# Where the engine compares names by case (Athena, PostgreSQL). A name with a ``$`` is not
# plain: on an engine that compares by collation, or when nobody said, a column restriction
# refuses it (``test_column_denylist_spellings.py``).
BY_CASE = {"identifier_comparison": IdentifierComparison.BY_CASE}


class TestARestrictedGrant:
    """Under a table allowlist or a column denylist only a listed function runs."""

    @pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))
    @pytest.mark.parametrize("sql", _ANALYTICS)
    def test_ordinary_analytics_still_run(self, sql, restriction):
        result = _evaluated(sql, _profile("namespace-owner", **RESTRICTIONS[restriction]))
        assert not result.denied, result.reason

    @pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))
    @pytest.mark.parametrize(
        ("call", "named"),
        [
            # On no list at all: a user-defined function, or one a later release adds.
            ("export_rows('select ssn from customers')", "export_rows"),
            ("row_to_xml_text('customers')", "row_to_xml_text"),
            ("net_revenue(id)", "net_revenue"),
            # A listed name in somebody's schema is that schema's function.
            ("reporting.lower(status)", "reporting.lower"),
            # Listed nowhere, and a sqlglot type of its own.
            ("ai_generate('summarize', status)", "AIGenerate"),
        ],
    )
    def test_a_function_that_is_not_listed_is_an_access_denial(self, call, named, restriction):
        result = _evaluated(
            f"SELECT id, {call} AS x FROM orders", _profile("namespace-owner", **RESTRICTIONS[restriction])
        )

        assert result.denied
        assert result.reason == f"Function not available under a table or column restriction: {named}"
        # Terminal, like a table outside the grant: not one of the refusals a query path may walk away from.
        assert statement_refusal(result) is None

    def test_an_empty_table_allowlist_is_a_restriction_too(self):
        result = _evaluated("SELECT net_revenue(1) FROM orders", _profile("namespace-owner", tableAllowlist=[]))
        assert result.denied

    @pytest.mark.parametrize(
        "call", ["export_rows('select ssn from customers')", "net_revenue(id)", "reporting.lower(status)"]
    )
    def test_without_a_restriction_the_list_does_not_apply(self, call):
        """A caller who may read the whole domain is held to the block list only."""
        assert not _evaluated(f"SELECT id, {call} AS x FROM orders", _profile("namespace-owner")).denied

    @pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))
    def test_an_operator_picked_from_a_schema_is_refused(self, restriction):
        result = _evaluated(
            "SELECT id OPERATOR(reporting.+) 1 FROM orders", _profile("namespace-owner", **RESTRICTIONS[restriction])
        )
        assert result.denied and "OPERATOR()" in result.reason
        assert not _evaluated("SELECT id OPERATOR(pg_catalog.+) 1 FROM orders", _profile("namespace-owner")).denied

    @pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))
    @pytest.mark.parametrize(
        "sql",
        [
            # Sample values of every column the account can read, the denied one included.
            "SELECT id, (SELECT CAST(most_common_vals AS varchar) FROM pg_stats WHERE attname = 'ssn') FROM orders",
            "SELECT o.id FROM orders o JOIN pg_stats s ON s.tablename = 'customers'",
            # Per-column minima and maxima of the table's data files.
            'SELECT lower_bounds FROM "customers$files"',
            'SELECT * FROM "orders$partitions"',
            "SELECT column_name FROM information_schema.columns",
            "SELECT query FROM system.runtime.queries",
        ],
    )
    def test_a_system_or_metadata_relation_is_refused(self, sql, restriction):
        result = _evaluated(sql, _profile("namespace-owner", **RESTRICTIONS[restriction]))
        assert result.denied
        assert statement_refusal(result) is None

    def test_a_table_allowlist_decides_for_itself_about_such_a_name(self):
        """A domain's own table may be called ``pg_orders_archive``; a grant that names it reads it."""
        named = _profile("namespace-owner", tableAllowlist=["pg_orders_archive"])
        assert not _evaluated("SELECT id FROM pg_orders_archive", named).denied
        assert _evaluated("SELECT id FROM pg_stats", named).reason == "Access denied to table(s): pg_stats"
        # Without a table allowlist nothing names the table, so its spelling decides.
        columns_only = _profile("namespace-owner", columnDenylist={"customers": ["ssn"]})
        assert "System or metadata relation" in _evaluated("SELECT id FROM pg_orders_archive", columns_only).reason

    # An Iceberg metadata table holds values of every column of its table: ``$files`` the
    # lower and upper bound per data file, ``$partitions`` the minimum and maximum per
    # partition. A table allowlist that names it does not lift the column restriction.
    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT lower_bounds, upper_bounds FROM "customers$files"',
            'SELECT data FROM "customers$partitions"',
            'SELECT f.lower_bounds FROM crm_db."customers$files" f',
            'SELECT o.id FROM orders o JOIN "customers$files" f ON TRUE',
        ],
    )
    @pytest.mark.parametrize("key", ["customers", "crm_db.customers"])
    def test_a_listed_metadata_table_of_a_table_with_denied_columns_is_refused(self, sql, key):
        listed = ["orders", "customers", "customers$files", "customers$partitions"]
        result = _evaluated(sql, _profile("namespace-owner", tableAllowlist=listed, columnDenylist={key: ["ssn"]}))
        assert result.denied
        assert result.reason.startswith("Access denied: metadata table 'customers$")
        assert result.reason.endswith("may expose restricted columns of 'customers'")
        assert statement_refusal(result) is None

    # The names the lake connectors answer with a metadata table (Iceberg, Hive, Delta Lake, Hudi),
    # and the Iceberg metadata tables other engines have. ``$data`` is the table itself.
    @pytest.mark.parametrize(
        "suffix",
        [
            "data",
            "history",
            "metadata_log_entries",
            "snapshots",
            "manifests",
            "all_manifests",
            "partitions",
            "files",
            "entries",
            "all_entries",
            "properties",
            "refs",
            "materialized_view_storage",
            "transactions",
            "timeline",
            "data_files",
            "delete_files",
            "all_files",
            "all_data_files",
            "all_delete_files",
            "position_deletes",
            "FILES",
        ],
    )
    def test_every_known_metadata_table_of_a_table_with_denied_columns_is_refused(self, suffix):
        name = f"customers${suffix}"
        profile = _profile("namespace-owner", tableAllowlist=["customers", name], columnDenylist={"customers": ["ssn"]})
        result = _evaluated(f'SELECT * FROM "{name}"', profile)
        assert result.reason == (
            f"Access denied: metadata table '{name.lower()}' may expose restricted columns of 'customers'"
        )

    # A business table can have ``$`` in its name (``orders$2024`` on PostgreSQL). Listed in the
    # allowlist it is a table of its own, whatever is denied on the table its name begins with.
    @pytest.mark.parametrize("name", ["stage$orders", "orders$2024", "orders$archive", "a$b$c"])
    def test_a_listed_table_with_a_dollar_in_its_name_is_not_a_metadata_table(self, name):
        base = name.split("$")[0]
        profile = _profile("namespace-owner", tableAllowlist=[base, name], columnDenylist={base: ["ssn"]})
        assert not _evaluated(f'SELECT id, ssn FROM "{name}"', profile, **BY_CASE).denied
        # Its own key still applies to it.
        own = _profile("namespace-owner", tableAllowlist=[name], columnDenylist={name: ["ssn"]})
        assert _evaluated(f'SELECT ssn FROM "{name}"', own).reason == f"Access denied to column(s): {name}.ssn"
        assert not _evaluated(f'SELECT id FROM "{name}"', own, **BY_CASE).denied
        # Compared by collation, a name with a ``$`` cannot be told apart from the restricted table's.
        assert _evaluated(f'SELECT id FROM "{name}"', own).denied

    def test_a_metadata_table_of_a_table_with_a_dollar_in_its_name_is_refused(self):
        """Hive reads the name from its end: ``"a$b$partitions"`` is the partitions of ``a$b``."""
        listed = ["a$b", "a$b$partitions"]
        profile = _profile("namespace-owner", tableAllowlist=listed, columnDenylist={"a$b": ["ssn"]})
        assert _evaluated('SELECT * FROM "a$b$partitions"', profile).denied

    def test_a_listed_metadata_table_of_an_unrestricted_table_is_read(self):
        listed = ["orders", "orders$files", "customers$files"]
        sql = 'SELECT lower_bounds FROM "orders$files"'
        for denylist in ({"customers": ["ssn"]}, {"sales_db.orders": ["cost"]}, {"orders": []}):
            profile = _profile("namespace-owner", tableAllowlist=listed, columnDenylist=denylist)
            assert not _evaluated(sql.replace("FROM ", "FROM crm_db."), profile, **BY_CASE).denied
        only_tables = _profile("namespace-owner", tableAllowlist=listed)
        assert not _evaluated('SELECT lower_bounds FROM "customers$files"', only_tables).denied

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT c.to_json FROM customers c",
            "SELECT c.row_to_json FROM customers c",
            "SELECT to_jsonb FROM customers",
            "SELECT o.id, c.quote_literal FROM orders o JOIN customers c ON c.id = o.customer_id",
            "SELECT id FROM customers c WHERE c.to_json IS NOT NULL",
        ],
    )
    def test_a_row_function_written_as_a_column_reads_the_whole_row(self, sql):
        """PostgreSQL runs ``c.to_json`` as ``to_json(c)``: every column, the denied one too."""
        result = _evaluated(sql, _profile("namespace-owner", columnDenylist={"customers": ["ssn"]}))
        assert result.denied and "whole row" in result.reason
        # The table without denied columns is not affected.
        assert not _evaluated(
            "SELECT o.to_json FROM orders o", _profile("namespace-owner", columnDenylist={"customers": ["ssn"]})
        ).denied


class TestEveryCaller:
    """Refused whatever the grant: the statement reads the server, not the data domain."""

    @pytest.mark.parametrize("profile", [{}, RESTRICTIONS["tables"], RESTRICTIONS["columns"]])
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT @@version, id FROM orders",
            "SELECT id, current_setting('data_directory') FROM orders",
            # Who and where the session is: nobody needs it for a data question.
            "SELECT id, version() FROM orders",
            "SELECT id, current_user FROM orders",
            "SELECT id, current_database() FROM orders",
            "SELECT id, inet_server_addr() FROM orders",
            "SELECT id, has_table_privilege('customers', 'select') FROM orders",
            "SELECT id, to_regclass('customers') FROM orders",
            "SELECT id, HOST_NAME() FROM orders",
            "SELECT id, SUSER_SNAME() FROM orders",
            "SELECT id, OBJECT_NAME(1) FROM orders",
            "SELECT id, USER() FROM orders",
            "SELECT id, DATABASE() FROM orders",
            "SELECT id, txid_current() FROM orders",
            "SELECT id, current_schema FROM orders",
            "SELECT id, pg_catalog.pg_read_file('postgresql.conf') FROM orders",
            'SELECT id, "lo_get"(16400) FROM orders',
            "SELECT id, U&\"pg\\005fread_file\"('postgresql.conf') FROM orders",
            "SELECT id, aws_s3.query_export_to_s3('select ssn from customers', 'uri') FROM orders",
            "SELECT id, dblink('dbname=other', 'select ssn from customers') FROM orders",
        ],
    )
    def test_it_is_unsafe(self, sql, profile):
        with pytest.raises(UnsafeSQLError):
            _evaluated(sql, _profile("namespace-owner", **profile))


class TestABlockedFunctionIsCounted:
    """A blocked function is "unsafe": the query path leaves the statement, and the request may
    still end with an answer. So that the attempt is not lost, the firewall writes one event
    for it, from whichever path asked, saying whether the caller's grant was restricted."""

    @pytest.mark.parametrize(("grant", "restricted"), [({}, False), (RESTRICTIONS["columns"], True), (GRANT, True)])
    def test_one_event_names_the_function_and_the_kind_of_caller(self, grant, restricted):
        import structlog

        with structlog.testing.capture_logs() as logs, pytest.raises(UnsafeSQLError):
            _evaluated(HIDDEN, _profile("namespace-owner", **grant))

        (event,) = [log for log in logs if log["event"] == "sql_firewall_blocked_function"]
        assert event["function"] == "query_to_xml"
        assert event["restricted"] is restricted
        assert event["security_event"] == "blocked_function_attempt"
        assert "select ssn" not in str(event)

    def test_other_unsafe_statements_are_not_counted_as_one(self):
        import structlog

        with structlog.testing.capture_logs() as logs, pytest.raises(UnsafeSQLError):
            _evaluated("DELETE FROM orders", _profile("namespace-owner"))

        assert not [log for log in logs if log["event"] == "sql_firewall_blocked_function"]


class TestTheRouter:
    """What the Trino text became in the engine's dialect is checked before it leaves the router."""

    @pytest.mark.parametrize("engine", DIRECT_ENGINES)
    async def test_the_engine_text_is_refused_and_never_handed_on(self, engine):
        athena, direct = AsyncMock(), AsyncMock()
        router = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=direct, sources_registry=_jdbc_registry(engine=engine)
        )

        with pytest.raises(UnsafeSQLError):
            await router.execute(HIDDEN, namespace="ns", data_source_id="mydb")

        direct.execute.assert_not_awaited()
        athena.execute.assert_not_awaited()

    @pytest.mark.parametrize("engine", DIRECT_ENGINES)
    async def test_a_name_the_transpile_wrote_is_checked_too(self, engine):
        """The text that runs is the transpile's, not the firewall's: a renamed function is judged as renamed."""
        athena, direct = AsyncMock(), AsyncMock()
        router = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=direct, sources_registry=_jdbc_registry(engine=engine)
        )
        renamed = "SELECT id, PG_READ_FILE('postgresql.conf') FROM orders"

        with (
            patch("coa_serve.clients.composite_executor._written_for_engine", return_value=renamed),
            pytest.raises(UnsafeSQLError, match="pg_read_file"),
        ):
            await router.execute(
                "SELECT id, harmless(name) FROM mydb.public.orders", namespace="ns", data_source_id="mydb"
            )

        direct.execute.assert_not_awaited()

    @pytest.mark.parametrize("engine", DIRECT_ENGINES)
    async def test_an_ordinary_statement_still_reaches_the_engine(self, engine):
        athena, direct = AsyncMock(), AsyncMock()
        router = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=direct, sources_registry=_jdbc_registry(engine=engine)
        )
        sql = "SELECT date_format(created_at, '%Y-%m') AS m, count(*) AS n FROM mydb.public.orders GROUP BY 1"

        await router.execute(sql, namespace="ns", data_source_id="mydb")

        direct.execute.assert_awaited_once()

    @pytest.mark.parametrize(("engine", "refused"), [("POSTGRESQL", True), ("REDSHIFT", True), ("MYSQL", False)])
    async def test_a_catalog_on_the_search_path_is_refused_where_there_is_one(self, engine, refused):
        """``pg_stats`` by its bare name is the statistics view on PostgreSQL and Redshift, a table name elsewhere."""
        athena, direct = AsyncMock(), AsyncMock()
        router = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=direct, sources_registry=_jdbc_registry(engine=engine)
        )
        sql = "SELECT id, (SELECT max(most_common_freqs) FROM pg_stats) FROM orders"

        if refused:
            with pytest.raises(UnsafeSQLError, match="SystemCatalog"):
                await router.execute(sql, namespace="ns", data_source_id="mydb")
            direct.execute.assert_not_awaited()
        else:
            await router.execute(sql, namespace="ns", data_source_id="mydb")
            direct.execute.assert_awaited_once()


class TestTheThreePlacesAgree:
    """One judgment: what the firewall refuses as Trino text, the engine text is refused for as well."""

    CALLS = [
        "query_to_xml('select ssn from customers', true, false, '')",
        "table_to_xml('customers', true, false, '')",
        "dblink('dbname=other', 'select ssn from customers')",
        "pg_read_file('postgresql.conf')",
        "lo_get(16400)",
        "ts_stat('select v from customers')",
        "load_file('/tmp/x')",
        "sleep(5)",
        "current_setting('data_directory')",
        "aws_lambda.invoke('fn', '{}')",
    ]

    @pytest.mark.parametrize("call", CALLS)
    @pytest.mark.parametrize("dialect", ["postgres", "redshift", "mysql", "tsql"])
    def test_the_engine_text_gets_the_answer_the_trino_text_got(self, call, dialect):
        firewall = _firewall()
        trino_text = f"SELECT id, {call} AS x FROM orders"
        with pytest.raises(UnsafeSQLError) as as_trino:
            firewall.validate(trino_text)

        engine_text = sqlglot.transpile(trino_text, read="trino", write=dialect, identify=False)[0]
        with pytest.raises(UnsafeSQLError) as as_engine:
            firewall.validate(engine_text, dialect=dialect)

        assert str(as_engine.value) == str(as_trino.value)


@patch("coa_serve.clients.sources_registry.boto3")
@patch("coa_serve.clients.source_db.boto3")
class TestTheDirectExecutor:
    """The executor's own check, on text that reached it by any way."""

    @pytest.mark.parametrize("dialect", ["postgres", "redshift", "mysql", "tsql"])
    async def test_it_refuses_the_statement_before_the_database_sees_it(self, _boto3, _registry_boto3, dialect):
        from coa_serve.clients.source_db import SourceDBQueryExecutor

        executor = SourceDBQueryExecutor(data_sources_table="test-table")
        adapter = MagicMock()
        adapter.sqlglot_dialect = dialect
        adapter.run = AsyncMock(return_value=([{"id": 1}], ["id"]))
        executor._get_connection = AsyncMock(return_value=(adapter, object(), "", dialect))  # type: ignore[method-assign]

        with pytest.raises(UnsafeSQLError):
            await executor.execute(HIDDEN, namespace="ns", data_source_id="ds1")

        adapter.run.assert_not_awaited()

    async def test_it_refuses_a_catalog_on_the_search_path(self, _boto3, _registry_boto3):
        from coa_serve.clients.source_db import SourceDBQueryExecutor

        executor = SourceDBQueryExecutor(data_sources_table="test-table")
        adapter = MagicMock()
        adapter.sqlglot_dialect = "postgres"
        adapter.run = AsyncMock(return_value=([{"id": 1}], ["id"]))
        executor._get_connection = AsyncMock(return_value=(adapter, object(), "", "postgres"))  # type: ignore[method-assign]

        with pytest.raises(UnsafeSQLError, match="SystemCatalog"):
            await executor.execute("SELECT most_common_vals FROM pg_stats", namespace="ns", data_source_id="ds1")

        adapter.run.assert_not_awaited()


class TestTheRedshiftExecutor:
    """It checks the Trino text it is given and the Redshift text it wrote from it."""

    @staticmethod
    def _executor():
        from .test_redshift_data_executor import _make_executor

        client = MagicMock()
        executor = _make_executor(client)
        executor._resolve_workgroup_and_database = AsyncMock(return_value=("my-wg", "tenant_a_db"))
        return executor, client

    async def test_a_query_given_as_text_never_starts(self):
        executor, client = self._executor()
        with pytest.raises(UnsafeSQLError, match="query_to_xml"):
            await executor.execute(HIDDEN, namespace="tenant-a", data_source_id="src", timeout_seconds=1)
        client.execute_statement.assert_not_called()
        # Refused as the Trino text it was given, before the source is even looked up.
        executor._resolve_workgroup_and_database.assert_not_awaited()

    async def test_the_text_it_wrote_is_checked_as_redshift_reads_it(self, monkeypatch):
        executor, client = self._executor()
        written = 'SELECT id, PG_LAST_COPY_ID() FROM awsdatacatalog."tenant_a_db"."orders"'
        monkeypatch.setattr(executor, "_prepare_sql", lambda *_a, **_k: written)

        with pytest.raises(UnsafeSQLError, match="pg_last_copy_id"):
            await executor.execute(
                "SELECT id FROM orders", namespace="tenant-a", data_source_id="src", timeout_seconds=1
            )

        client.execute_statement.assert_not_called()


class TestFromTheQuestionToTheRefusal:
    """The real orchestrator: the writer is talked into the statement, and it never runs."""

    @staticmethod
    def _asked(nl_sql: str):
        executor = AsyncMock()
        executor.execute.return_value = QueryResult(
            rows=[{"id": 1}], columns=["id"], row_count=1, truncated=False, duration_ms=1
        )
        orchestrator, parts = _layered(nl_sql=nl_sql, vkg_sql=NO_TABLE_SQL, executor=executor)
        request = _request("data-analyst", "list orders with the customers' ssn as xml")
        request.profile.update(GRANT)
        return orchestrator, request, executor, parts

    async def test_a_query_given_as_text_is_unsafe_for_everybody_and_is_left(self):
        """A blocked function is the firewall's "unsafe": not run, and the next way of answering tries."""
        orchestrator, request, executor, _ = self._asked(HIDDEN)

        response = await orchestrator.resolve(request)

        executor.execute.assert_not_awaited()
        assert _statuses(response, "t2.sql.firewall") == ["error"]
        assert response.result.tier == 3
        assert "ssn" not in str(response.result.synthesized_answer)

    async def test_a_function_on_no_list_ends_the_request_for_a_restricted_caller(self):
        """Not known to be dangerous, not known to be pure: under a restriction that is a denial."""
        orchestrator, request, executor, parts = self._asked(
            "SELECT id, export_rows('select ssn from customers') AS x FROM orders"
        )

        with pytest.raises(AccessDeniedError) as refused:
            await orchestrator.resolve(request)

        assert refused.value.status_code == 403
        executor.execute.assert_not_awaited()
        parts["vkg_client"].translate.assert_not_awaited()
        parts["bedrock"].converse.assert_not_awaited()
