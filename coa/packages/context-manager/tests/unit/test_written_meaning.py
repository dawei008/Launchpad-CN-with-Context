# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A statement that lost a DISTINCT or an order in writing is not handed to the engine.

The text written for an engine is read again for the row cap. Of
``array_join(array_sort(array_agg(DISTINCT tier)), ',')`` the ``tsql`` reader keeps
``STRING_AGG(tier, ',')``, and SQL Server answers ``零售,零售``. The rule here
recognizes no shape: it counts what the judged statement asks for and what the
text that will run still says.
"""

from __future__ import annotations

import pytest
import sqlglot
import sqlglot.errors
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.composite_executor import CompositeQueryExecutor, _written_for_engine
from coa_serve.clients.db_adapters import get_adapter, sqlserver
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.written_meaning import Asked, asked_of, ensure_meaning_is_kept

from .registered_relations_lab import Lab
from .test_composite_executor import _jdbc_registry, _make_executor, _RealSignatureAthena

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

DIRECT_ENGINES = ["SQLSERVER", "MYSQL", "POSTGRESQL", "REDSHIFT"]

# A DISTINCT aggregate with something around it. Read again, each loses its DISTINCT for SQL Server.
WRAPPED = {
    "a sorted array": "SELECT city, ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT tier)), ',') AS s "
    "FROM mydb.public.customers GROUP BY city",
    "each value converted": "SELECT city, "
    "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT tier), x -> CAST(x AS VARCHAR)), ',') AS s "
    "FROM mydb.public.customers GROUP BY city",
    "ordered, each value converted": "SELECT city, "
    "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT tier ORDER BY tier), x -> CAST(x AS VARCHAR)), ',') AS s "
    "FROM mydb.public.customers GROUP BY city",
    "the question about distinct values": "SELECT city, "
    "ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT tier) FILTER(WHERE NOT tier IS NULL)), '、') AS s "
    "FROM mydb.public.customers GROUP BY city",
    "the question about ids in order": "SELECT status, "
    "ARRAY_JOIN(TRANSFORM(ARRAY_AGG(DISTINCT id ORDER BY id), x -> CAST(x AS VARCHAR)), ',') AS ids "
    "FROM mydb.public.orders GROUP BY status",
    "two layers": "SELECT ARRAY_JOIN(ARRAY_SORT(TRANSFORM(ARRAY_AGG(DISTINCT status), x -> UPPER(x))), ',') AS s "
    "FROM mydb.public.orders",
    "in a subquery": "SELECT s FROM (SELECT ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status)), ',') AS s "
    "FROM mydb.public.orders) AS t",
    "beside a DISTINCT that is kept": "SELECT COUNT(DISTINCT customer_id) AS n, "
    "ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status) FILTER(WHERE amount > 100)), ',') AS s FROM mydb.public.orders",
}
# Shapes no rule recognizes by name: the writer or the count refuses them.
DISTINCT_STRING_AGGREGATES = [
    "SELECT ARRAY_JOIN(ARRAY_AGG(DISTINCT status), ',') AS s FROM mydb.public.orders",
    "SELECT ARRAY_JOIN(ARRAY_AGG(DISTINCT status ORDER BY status), ',') AS s FROM mydb.public.orders",
    "SELECT LISTAGG(DISTINCT status, ',') WITHIN GROUP (ORDER BY status) AS s FROM mydb.public.orders",
]
BY_POSITION_OVER_A_SET_OPERATION = (
    "SELECT status FROM mydb.public.orders UNION SELECT city FROM mydb.public.customers ORDER BY 1"
)
# Statements with a DISTINCT or an order that every direct engine is handed.
RUN_TODAY = [
    "SELECT COUNT(DISTINCT status) AS n, SUM(DISTINCT amount) AS s FROM mydb.public.orders",
    "SELECT DISTINCT city FROM mydb.public.customers ORDER BY city",
    "SELECT DISTINCT city, name FROM mydb.public.customers ORDER BY 2 DESC, 1 LIMIT 5",
    "SELECT status, COUNT(*) AS n FROM mydb.public.orders GROUP BY 1 ORDER BY n DESC, 1",
    "SELECT id, ROW_NUMBER() OVER (PARTITION BY status ORDER BY amount DESC) AS r FROM mydb.public.orders ORDER BY id",
    BY_POSITION_OVER_A_SET_OPERATION,
    "SELECT * FROM (SELECT id, amount FROM mydb.public.orders ORDER BY amount DESC LIMIT 3) AS t ORDER BY id",
    "WITH s AS (SELECT DISTINCT status FROM mydb.public.orders) SELECT COUNT(*) AS n FROM s",
    "SELECT status, LISTAGG(CAST(id AS VARCHAR), ',') WITHIN GROUP (ORDER BY id DESC) AS ids "
    "FROM mydb.public.orders GROUP BY status ORDER BY status",
    "SELECT ARRAY_JOIN(ARRAY_AGG(CAST(id AS VARCHAR) ORDER BY id), '-') AS ids FROM mydb.public.orders",
    "SELECT COUNT(*) AS n FROM mydb.public.orders WHERE status IS DISTINCT FROM 'paid'",
    "SELECT date_trunc('month', d) AS m, COUNT(DISTINCT customer_id) AS c "
    "FROM mydb.public.orders GROUP BY 1 ORDER BY m",
]


class TestWhatIsCounted:
    def test_what_a_statement_asks_for(self):
        tree = sqlglot.parse_one(
            "SELECT DISTINCT city, COUNT(DISTINCT a, b) AS n, ARRAY_SORT(ARRAY_AGG(DISTINCT x ORDER BY x)) AS s, "
            "SUM(y) OVER (ORDER BY z) AS w FROM t WHERE p IS DISTINCT FROM q ORDER BY 1",
            read="trino",
        )

        # SELECT DISTINCT and IS DISTINCT FROM are not counted. Three orders: the aggregate's, the window's,
        # the query's.
        assert asked_of(tree) == Asked(distinct=2, order=3, array_sort=1)

    @pytest.mark.parametrize(
        ("judged", "text", "lost"),
        [
            ("SELECT COUNT(DISTINCT a) AS n FROM t", "SELECT COUNT(a) AS n FROM t", "DISTINCT"),
            # One of two is gone: counted, so the one that is kept does not hide it.
            (
                "SELECT COUNT(DISTINCT a) AS n, ARRAY_AGG(DISTINCT b) AS s FROM t",
                "SELECT COUNT(DISTINCT a) AS n, STRING_AGG(b, ',') AS s FROM t",
                "DISTINCT",
            ),
            # A comparison spelled with the word is no DISTINCT of an aggregate.
            (
                "SELECT COUNT(DISTINCT a) AS n FROM t",
                "SELECT COUNT(a) AS n FROM t WHERE a IS DISTINCT FROM 1",
                "DISTINCT",
            ),
            (
                "SELECT ARRAY_AGG(a ORDER BY b) AS s FROM t ORDER BY 1",
                "SELECT STRING_AGG(a, ',') AS s FROM t ORDER BY 1",
                "ORDER BY",
            ),
            ("SELECT ARRAY_SORT(ARRAY_AGG(a)) AS s FROM t", "SELECT ARRAY_AGG(a) AS s FROM t", "array sort"),
        ],
    )
    def test_a_text_that_says_less_is_refused_and_the_message_names_what_is_missing(self, judged, text, lost):
        tree = sqlglot.parse_one(judged, read="trino")

        with pytest.raises(sqlglot.errors.UnsupportedError) as refused:
            ensure_meaning_is_kept(asked_of(tree), tree, [judged, text], "tsql")

        assert lost in str(refused.value)
        # Nothing of the statement is in the message: it reaches a log.
        assert " t" not in str(refused.value).replace(" the ", " ").replace(" text", "")

    def test_a_text_that_says_as_much_or_more_passes(self):
        tree = sqlglot.parse_one("SELECT COUNT(DISTINCT a) AS n FROM t ORDER BY 1", read="trino")

        ensure_meaning_is_kept(
            asked_of(tree),
            tree,
            [
                "SELECT COUNT(DISTINCT a) AS n FROM t ORDER BY 1",
                "SELECT DISTINCT COUNT(DISTINCT a) AS n FROM t ORDER BY 1",
            ],
            "tsql",
        )

    def test_a_select_distinct_the_adapter_wrote_as_group_by_is_not_missed(self):
        """SQL Server's adapter writes ``SELECT DISTINCT a … ORDER BY a`` as ``GROUP BY a``: the same rows."""
        written = _written_for_engine(
            "SELECT DISTINCT city FROM mydb.public.customers ORDER BY city", get_adapter("SQLSERVER")
        )

        assert "DISTINCT" not in written and "GROUP BY city" in written


class TestTheCountUnderAnotherParser:
    """sqlglot 30.26 has no ``SortArray``: the count does not depend on the class being there."""

    @pytest.mark.parametrize("call", ["array_sort(tags)", "sort_array(tags)", "array_sort(tags, (x, y) -> 1)"])
    def test_an_array_sort_is_counted_whichever_part_the_parser_reads_it_as(self, call):
        assert asked_of(sqlglot.parse_one(f"SELECT {call} FROM customers", read="trino")).array_sort == 1

    def test_the_module_names_no_part_the_parser_may_not_have(self, monkeypatch):
        import importlib

        from coa_serve.tier2 import written_meaning
        from sqlglot import exp

        monkeypatch.delattr(exp, "SortArray", raising=False)
        try:
            reloaded = importlib.reload(written_meaning)
            assert [part.__name__ for part in reloaded._ARRAY_SORT_PARTS] == ["ArraySort"]
            tree = sqlglot.parse_one("SELECT array_sort(tags), count(DISTINCT id) FROM customers ORDER BY 1")
            assert reloaded.asked_of(tree) == reloaded.Asked(distinct=1, order=1, array_sort=1)
        finally:
            monkeypatch.undo()
            importlib.reload(written_meaning)

    def test_no_module_of_the_package_reads_that_part_as_an_attribute(self):
        from pathlib import Path

        import coa_serve

        named = [
            path.name for path in Path(coa_serve.__file__).parent.rglob("*.py") if "exp.SortArray" in path.read_text()
        ]
        assert named == []


class TestTheTextThatWillRun:
    @pytest.mark.parametrize("shape", sorted(WRAPPED))
    def test_sql_server_is_not_written_a_statement_whose_distinct_the_row_cap_would_lose(self, shape):
        adapter = get_adapter("SQLSERVER")
        judged = sqlglot.parse_one(WRAPPED[shape], read="trino")
        # What a second reading runs: the engine's dialect reads the written text again
        # (to cap the rows) and writes less than it was given.
        written = adapter.prepare_tree(judged).sql(dialect="tsql")
        as_it_ran = sqlglot.parse_one(written, read="tsql").sql(dialect="tsql")
        assert as_it_ran.upper().count("DISTINCT") < WRAPPED[shape].upper().count("DISTINCT")

        with pytest.raises(sqlglot.errors.UnsupportedError, match="DISTINCT"):
            _written_for_engine(WRAPPED[shape], adapter)

    @pytest.mark.parametrize("engine", ["MYSQL", "POSTGRESQL", "REDSHIFT"])
    @pytest.mark.parametrize("shape", sorted(WRAPPED))
    def test_the_other_engines_texts_keep_every_distinct_and_order(self, engine, shape):
        """Checked the same way; nothing is lost there. The wrapping function is one the engine refuses by name."""
        adapter = get_adapter(engine)
        written = _written_for_engine(WRAPPED[shape], adapter, max_rows=1001)

        for text in (
            written,
            sqlglot.parse_one(written, read=adapter.sqlglot_dialect).sql(dialect=adapter.sqlglot_dialect),
        ):
            assert text.upper().count("DISTINCT") == WRAPPED[shape].upper().count("DISTINCT")
            assert text.upper().count("ORDER BY") >= WRAPPED[shape].upper().count("ORDER BY")

    @pytest.mark.parametrize("statement", DISTINCT_STRING_AGGREGATES)
    def test_distinct_string_aggregates_are_refused_without_a_rule_that_names_them(self, statement):
        """The adapter does not look for them. The ``tsql`` writer says it has no DISTINCT there, or the count sees."""
        assert not hasattr(sqlserver, "_refuse_distinct_string_aggregate")

        with pytest.raises(
            sqlglot.errors.UnsupportedError,
            match="STRING_AGG doesn't support DISTINCT|DISTINCT of the statement is not in the text",
        ):
            _written_for_engine(statement, get_adapter("SQLSERVER"))

    @pytest.mark.parametrize("engine", DIRECT_ENGINES)
    @pytest.mark.parametrize("statement", RUN_TODAY)
    def test_a_statement_every_engine_is_handed_today_is_not_refused(self, engine, statement):
        if statement == BY_POSITION_OVER_A_SET_OPERATION and engine in {"SQLSERVER", "MYSQL"}:
            # These two sort NULL first ascending, and the writer cannot place it for a position
            # over a set operation: it would run with NULL first, where the statement's dialect puts it last.
            with pytest.raises(sqlglot.errors.UnsupportedError, match="not supported with positional ordering"):
                _written_for_engine(statement, get_adapter(engine))
            return
        assert _written_for_engine(statement, get_adapter(engine))


class TestTheRouter:
    @pytest.mark.parametrize("shape", sorted(WRAPPED))
    async def test_sql_server_s_statement_goes_to_athena_as_it_was_judged(self, shape):
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry("SQLSERVER")
        )

        result = await comp.execute(WRAPPED[shape], namespace="ns", data_source_id="mydb")

        jdbc.execute.assert_not_awaited()
        assert [call["sql"] for call in athena.calls] == [WRAPPED[shape]]
        assert result.rows == [{"engine": "athena"}]

    @pytest.mark.parametrize("engine", ["MYSQL", "POSTGRESQL", "REDSHIFT"])
    async def test_the_other_engines_are_handed_their_text_with_the_distinct(self, engine):
        athena = _RealSignatureAthena()
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=athena, source_db_executor=jdbc, sources_registry=_jdbc_registry(engine)
        )

        await comp.execute(WRAPPED["a sorted array"], namespace="ns", data_source_id="mydb")

        assert athena.calls == []
        assert "DISTINCT tier" in jdbc.execute.call_args.args[0]


class TestARestrictedCaller:
    """The statement that goes to Athena is the one the firewall judged: nothing is judged anew, nothing is loosened."""

    STATEMENT = "SELECT ARRAY_JOIN(ARRAY_SORT(ARRAY_AGG(DISTINCT status)), ',') AS s FROM orders"

    @pytest.fixture
    def lab(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.delenv("ATHENA_DATABASE", raising=False)
        with mock_metadata_store_table():
            lab = Lab()
            # A directly connected SQL Server that Athena also reaches, through its own catalog.
            lab.source(
                "ds-ms",
                engine="SQLSERVER",
                discoveredSchemas=["sales"],
                athenaDataCatalogName="mssqlcat",
                sourceSubType="JDBC_DATABASE",
            )
            lab.approve("ds-ms", "sales", "orders")
            yield lab

    @pytest.mark.parametrize(
        "grant",
        [{}, {"tableAllowlist": ["orders"]}, {"columnDenylist": {"orders": ["card_no"]}}],
        ids=["everyone", "a table allowlist", "a column denylist"],
    )
    async def test_what_runs_is_what_was_authorized(self, lab, grant):
        out = await lab.service(self.STATEMENT, grant, "ds-ms")

        assert out.status is SqlExecutionStatus.OK, out.reason
        # One run, on Athena, of the statement as Trino reads it: the text the firewall authorized.
        assert len(lab.runs) == 1
        assert "ARRAY_SORT(ARRAY_AGG(DISTINCT status))" in lab.runs[0]["sql"]
        assert "STRING_AGG" not in lab.runs[0]["sql"]
        assert (lab.runs[0]["engine"], lab.runs[0]["catalog"]) == ("athena", "mssqlcat")
        assert lab.leaks() == []

    async def test_a_denied_column_stays_denied(self, lab):
        out = await lab.service(self.STATEMENT, {"columnDenylist": {"orders": ["status"]}}, "ds-ms")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []

    async def test_a_table_outside_the_allowlist_stays_refused(self, lab):
        lab.approve("ds-ms", "sales", "payroll")
        out = await lab.service(self.STATEMENT.replace("orders", "payroll"), {"tableAllowlist": ["orders"]}, "ds-ms")

        assert out.status is SqlExecutionStatus.DENIED
        assert lab.runs == []
