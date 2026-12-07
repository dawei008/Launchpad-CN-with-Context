# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a dialect's writer says it cannot write is not handed to a directly connected engine.

sqlglot's writers have no form for some parts in some dialects. They say so
("AT TIME ZONE is not supported by MySQL") and, left at their default, write the
statement without the part: MySQL would run ``created_at AT TIME ZONE 'Asia/Shanghai'``
as ``created_at``, SQL Server a select list without its ``split_part`` item. The
statement would run and answer another question. The writer's own word is
taken: such a statement is one that cannot be written for that engine, and the
router hands it to Athena, like a statement whose ``DISTINCT`` was lost.

One part the writers do not place is placed by the adapters instead, so that
the common statements with it still run directly: NULL in the order of a window
that has a frame (MySQL, SQL Server).
"""

# ruff: noqa: F811  (a fixture imported from another test module is named again by each test that takes it)

from __future__ import annotations

import pytest
import sqlglot
import sqlglot.errors
from coa_serve.clients.composite_executor import _write_for_engine, _written_for_engine
from coa_serve.clients.db_adapters import get_adapter
from coa_serve.clients.db_adapters.base import null_placed_in_framed_windows
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.engine_text import write_for_engine, writing_options
from sqlglot import ErrorLevel, exp

from .ordinary_questions import ordinary_statements
from .test_what_runs_is_what_was_judged import lab  # noqa: F401  (fixture)

pytestmark = pytest.mark.unit

ENGINES = ("POSTGRESQL", "MYSQL", "SQLSERVER", "REDSHIFT")

# (engine, statement, what the writer says): each would run with the part left out.
LEFT_OUT = [
    (
        "MYSQL",
        "SELECT id, created_at AT TIME ZONE 'Asia/Shanghai' AS local FROM orders",
        "AT TIME ZONE is not supported",
    ),
    ("SQLSERVER", "SELECT id, split_part(name, ' ', 1) AS first_name FROM customers", "SPLIT_PART can be transpiled"),
    ("SQLSERVER", "SELECT l.x FROM customers c, LATERAL (SELECT c.name AS x) l", "LATERAL clause is not supported"),
    ("MYSQL", "SELECT c.id, any_match(ARRAY['a'], t -> t = c.name) FROM customers c", "Arrays are not supported"),
    (
        "MYSQL",
        "SELECT id, sum(amount) OVER (ORDER BY amount RANGE BETWEEN 10 PRECEDING AND CURRENT ROW) FROM orders",
        "'NULLS LAST' translation not supported in window function",
    ),
]


class TestWhatTheWriterCannotWriteIsNotWritten:
    @pytest.mark.parametrize(("engine", "sql", "says"), LEFT_OUT)
    @pytest.mark.parametrize("judged", [False, True])
    def test_the_statement_is_one_that_cannot_be_written_for_that_engine(self, engine, sql, says, judged):
        with pytest.raises(sqlglot.errors.UnsupportedError, match=says):
            _write_for_engine(sql, get_adapter(engine), max_rows=1001, judged=judged)

    @pytest.mark.parametrize(("engine", "sql", "says"), LEFT_OUT)
    def test_left_to_itself_the_writer_writes_the_statement_without_the_part(self, engine, sql, says):
        """What a lenient writing leaves out. When a parser upgrade writes one in full, drop it from the list."""
        adapter = get_adapter(engine)
        tree = adapter.prepare_tree(sqlglot.parse_one(sql, read="trino"))

        text = tree.sql(dialect=adapter.sqlglot_dialect, identify=False, unsupported_level=ErrorLevel.IGNORE)

        assert text  # written, and nothing said
        with pytest.raises(sqlglot.errors.UnsupportedError, match=says):
            tree.sql(dialect=adapter.sqlglot_dialect, **writing_options(judged=False))

    def test_a_lenient_writer_drops_the_time_zone_and_says_nothing(self):
        tree = sqlglot.parse_one("SELECT created_at AT TIME ZONE 'Asia/Shanghai' AS local FROM orders", read="trino")

        assert (
            tree.sql(dialect="mysql", unsupported_level=ErrorLevel.IGNORE) == "SELECT created_at AS local FROM orders"
        )

    @pytest.mark.parametrize(("engine", "sql", "says"), LEFT_OUT[:2])
    def test_an_engine_that_has_the_part_is_written_it(self, engine, sql, says):
        assert "AT TIME ZONE" in _written_for_engine(LEFT_OUT[0][1], get_adapter("POSTGRESQL"), max_rows=10)
        assert "SPLIT_PART(name, ' ', 1)" in _written_for_engine(LEFT_OUT[1][1], get_adapter("POSTGRESQL"), max_rows=10)

    @pytest.mark.parametrize("spelled", ["CAST(d AS TIMESTAMP) AT TIME ZONE 'Asia/Shanghai'", None])
    def test_the_time_zone_clause_is_the_clause_also_after_trino_s_writer_spelled_it_as_a_function(self, spelled):
        """A statement written once on its way (a schema added to a bare name) arrives as ``AT_TIMEZONE(x, zone)``."""
        asked = "SELECT id, CAST(d AS TIMESTAMP) AT TIME ZONE 'Asia/Shanghai' AS local FROM events"
        sql = asked if spelled else sqlglot.parse_one(asked, read="trino").sql(dialect="trino")
        assert spelled or "AT_TIMEZONE(" in sql

        for engine in ("POSTGRESQL", "REDSHIFT", "SQLSERVER"):
            written = _written_for_engine(sql, get_adapter(engine), max_rows=10)
            assert " AT TIME ZONE 'Asia/Shanghai'" in written and "AT_TIMEZONE" not in written, engine
        with pytest.raises(sqlglot.errors.UnsupportedError, match="AT TIME ZONE is not supported by MySQL"):
            _written_for_engine(sql, get_adapter("MYSQL"), max_rows=10)

    def test_the_options_of_every_writing_for_an_engine_say_so(self):
        for judged in (False, True):
            assert writing_options(judged=judged)["unsupported_level"] is ErrorLevel.RAISE

    @pytest.mark.parametrize("grant", [{}, {"tableAllowlist": ["orders", "customers", "products"]}])
    async def test_the_router_hands_the_statement_to_athena(self, lab, grant):
        lab.source("ds-my", engine="MYSQL", databaseName="sales", discoveredSchemas=["sales"])
        for table in ("customers", "orders", "products"):
            lab.approve("ds-my", "sales", table)
        sql = "SELECT id, created_at AT TIME ZONE 'Asia/Shanghai' AS local FROM sales.orders"

        outcome = await lab.service(sql, grant, "ds-my")
        plain = await lab.service("SELECT id FROM sales.orders", grant, "ds-my")

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert plain.status is SqlExecutionStatus.OK, plain.reason
        # The statement with the time zone went to Athena with it; the plain one to MySQL.
        assert [run["engine"] for run in lab.runs] == ["athena", "MYSQL"]
        assert "Asia/Shanghai" in lab.runs[0]["sql"]

    @pytest.mark.parametrize(
        ("engine", "sql", "part"),
        [
            ("MYSQL", "SELECT id, created_at AT TIME ZONE 'Asia/Shanghai' AS local FROM sales.orders", exp.AtTimeZone),
            ("MYSQL", "SELECT c.id, any_match(ARRAY['a'], t -> t = c.name) AS hit FROM sales.customers c", exp.Array),
            ("SQLSERVER", "SELECT id, split_part(name, ' ', 1) AS first_name FROM sales.customers", exp.SplitPart),
            ("SQLSERVER", "SELECT l.x FROM sales.customers c, LATERAL (SELECT c.name AS x) l", exp.Lateral),
            (
                "SQLSERVER",
                "SELECT status FROM sales.orders UNION SELECT name FROM sales.customers ORDER BY 1",
                exp.Union,
            ),
            (
                "MYSQL",
                "SELECT id, sum(amount) OVER (ORDER BY amount RANGE BETWEEN 10 PRECEDING AND CURRENT ROW) AS s "
                "FROM sales.orders",
                exp.WindowSpec,
            ),
        ],
    )
    @pytest.mark.parametrize(
        "grant", [{}, {"tableAllowlist": ["orders", "customers", "products"]}], ids=["anyone", "restricted"]
    )
    async def test_what_athena_is_handed_instead_is_the_statement_with_the_part_in_trino_s_dialect(
        self,
        lab,
        engine,
        sql,
        part,
        grant,
    ):
        """Each kind of statement that left the direct route: Athena's text reads, as Trino, with the part in it."""
        lab.source("ds-x", engine=engine, databaseName="sales", discoveredSchemas=["sales"])
        for table in ("customers", "orders", "products"):
            lab.approve("ds-x", "sales", table)

        outcome = await lab.service(sql, grant, "ds-x")

        assert outcome.status is SqlExecutionStatus.OK, outcome.reason
        assert [run["engine"] for run in lab.runs] == ["athena"]
        handed = sqlglot.parse_one(lab.runs[0]["sql"], read="trino")
        asked = sqlglot.parse_one(sql, read="trino")
        assert handed.find(part) is not None or handed.find(exp.Anonymous) is not None
        # Nothing of the statement is missing from it: the same items, the same tables, the same kinds of part.
        assert len(handed.expressions) == len(asked.expressions)
        assert {table.name for table in handed.find_all(exp.Table)} == {
            table.name for table in asked.find_all(exp.Table)
        }
        assert handed.sql(dialect="trino")  # Trino's writer has a form for every part of it

    def test_the_ordinary_questions_that_do_not_run_directly_are_these(self):
        """Counted, so that a change of the parser or an adapter that moves one is seen."""
        moved: dict[str, list[str]] = {}
        for _, sql in ordinary_statements():
            for engine in ENGINES:
                adapter = get_adapter(engine)
                tree = adapter.prepare_tree(sqlglot.parse_one(sql, read="trino"))
                try:
                    lenient = tree.sql(
                        dialect=adapter.sqlglot_dialect, identify=False, unsupported_level=ErrorLevel.IGNORE
                    )
                except Exception:  # noqa: BLE001, S112  (the lenient writer cannot write it either)
                    continue
                try:
                    tree.sql(dialect=adapter.sqlglot_dialect, **writing_options(judged=False))
                except sqlglot.errors.UnsupportedError as error:
                    assert lenient
                    moved.setdefault(engine, []).append(str(error).splitlines()[0][:40])

        # Of 78 statements on four engines, two: written leniently, both run without the part.
        assert {engine: sorted(why) for engine, why in moved.items()} == {
            "MYSQL": ["AT TIME ZONE is not supported by MySQL"],
            "SQLSERVER": ["SPLIT_PART can be transpiled to PARSENAM"],
        }


WITH_NULL = (
    "SELECT id, sum(amount) OVER (ORDER BY created_at ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS t "
    "FROM orders"
)
PLACING = "CASE WHEN created_at IS NULL THEN 1 ELSE 0 END"


class TestNullInTheOrderOfAWindowWithAFrame:
    @pytest.mark.parametrize("engine", ["MYSQL", "SQLSERVER"])
    def test_ascending_null_is_placed_last_as_the_statement_s_dialect_does(self, engine):
        text = _written_for_engine(WITH_NULL, get_adapter(engine), max_rows=10)

        assert f"OVER (ORDER BY {PLACING} ASC, created_at ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)" in text

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT"])
    def test_an_engine_that_sorts_null_last_itself_is_written_the_key_alone(self, engine):
        text = _written_for_engine(WITH_NULL, get_adapter(engine), max_rows=10)

        assert "OVER (ORDER BY created_at ROWS BETWEEN" in text and "CASE" not in text

    @pytest.mark.parametrize("engine", ["MYSQL", "SQLSERVER"])
    @pytest.mark.parametrize(
        ("order", "written"),
        [
            # Descending, NULL last: the engine's own place, nothing to add.
            ("created_at DESC", "ORDER BY created_at DESC ROWS"),
            # Ascending, NULL first asked for: the engine's own place too.
            ("created_at NULLS FIRST", "ORDER BY created_at ROWS"),
            # Descending, NULL first asked for.
            ("created_at DESC NULLS FIRST", f"ORDER BY {PLACING} DESC, created_at DESC ROWS"),
            # Each key by itself.
            ("status DESC, id", "ORDER BY status DESC, CASE WHEN id IS NULL THEN 1 ELSE 0 END ASC, id ROWS"),
        ],
    )
    def test_each_key_is_placed_only_where_the_engine_s_place_is_another(self, engine, order, written):
        sql = f"SELECT id, sum(amount) OVER (ORDER BY {order} ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM orders"

        assert written in _written_for_engine(sql, get_adapter(engine), max_rows=10)

    def test_a_window_without_a_frame_is_left_to_the_writer_which_places_null_itself(self):
        tree = sqlglot.parse_one("SELECT row_number() OVER (ORDER BY created_at) FROM orders", read="trino")

        assert null_placed_in_framed_windows(tree) == tree
        assert f"ORDER BY {PLACING}, created_at)" in _written_for_engine(tree.sql("trino"), get_adapter("MYSQL"))

    def test_a_range_frame_with_an_offset_takes_one_key_and_is_not_written_for_the_engine(self):
        sql = "SELECT id, sum(amount) OVER (ORDER BY amount RANGE BETWEEN 10 PRECEDING AND CURRENT ROW) FROM orders"
        tree = sqlglot.parse_one(sql, read="trino")

        assert null_placed_in_framed_windows(tree) == tree
        with pytest.raises(sqlglot.errors.UnsupportedError):
            _written_for_engine(sql, get_adapter("SQLSERVER"), max_rows=10)

    def test_no_table_and_no_column_is_added(self):
        tree = sqlglot.parse_one(WITH_NULL, read="trino")
        placed = null_placed_in_framed_windows(tree)

        assert {column.sql() for column in placed.find_all(exp.Column)} == {
            column.sql() for column in tree.find_all(exp.Column)
        }
        assert [table.name for table in placed.find_all(exp.Table)] == ["orders"]
        assert tree.sql("trino") == sqlglot.parse_one(WITH_NULL, read="trino").sql("trino"), (
            "the tree handed in is kept"
        )

    @pytest.mark.parametrize("engine", ["MYSQL", "SQLSERVER"])
    def test_for_a_judged_caller_the_text_holds_nothing_its_tree_does_not(self, engine):
        adapter = get_adapter(engine)
        text, tree = write_for_engine(
            sqlglot.parse_one(WITH_NULL, read="trino"),
            adapter.sqlglot_dialect,
            prepare=adapter.prepare_tree,
            max_rows=10,
            judged=True,
        )

        assert PLACING in text
        assert tree.sql(dialect=adapter.sqlglot_dialect, **writing_options(judged=True)) == text
