# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``DECIMAL '1.1'`` is the number 1.1 wherever a statement is read and written again.

Read as ``CAST('1.1' AS DECIMAL)`` it is left to each engine's reading of a
``DECIMAL`` without a precision: 1 on MySQL, Redshift and SQL Server, and 1 on
Athena too once any step rewrites the statement. ``SUM(amount) * DECIMAL
'1.1'`` then answers 18644.50 where 20508.95 is right, without an error.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor
from coa_serve.decimal_literals import decimal_type_of
from coa_serve.sql_execution import SqlExecutionStatus
from coa_serve.tier2.nl_to_sql.aggregate_aliases import normalize_aggregate_aliases
from sqlglot import exp

from .registered_relations_lab import Lab

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

EVERYONE: dict = {}
RESTRICTED = {"tableAllowlist": ["orders"]}
TAXED = "SELECT SUM(o.amount) * DECIMAL '1.1' AS taxed FROM orders AS o WHERE o.status = 'paid'"
EVERY_DIALECT = pytest.mark.parametrize(
    "dialect", ["trino", "athena", "presto", "postgres", "redshift", "mysql", "tsql", None]
)


class TestTheTypeOfTheDigits:
    @pytest.mark.parametrize(
        ("text", "precision", "scale"),
        [
            ("1.1", 2, 1),
            ("-1.1", 2, 1),
            ("+1.1", 2, 1),
            # As a real Trino answers typeof(): zeros at the end are digits of the type, zeros in front are not.
            ("-01.10", 3, 2),
            ("0000012345.1234500000", 15, 10),
            ("0.5", 1, 1),
            ("00", 1, 0),
            ("5", 1, 0),
            ("0", 1, 0),
            (".5", 1, 1),
            ("5.", 1, 0),
            ("0.000123456789", 12, 12),
            ("12345678901234567890.123456789012345678", 38, 18),
        ],
    )
    def test_a_decimal(self, text, precision, scale):
        assert decimal_type_of(text).sql() == f"DECIMAL({precision}, {scale})"

    @pytest.mark.parametrize("text", ["", ".", "-", "1e2", "1.1.1", "abc", " 1.1", "1,1", "0x10", "1_000", "１.１"])
    def test_a_text_trino_does_not_read_as_a_decimal(self, text):
        assert decimal_type_of(text) is None


class TestTheParser:
    @EVERY_DIALECT
    def test_a_literal_is_read_with_the_type_of_its_digits(self, dialect):
        tree = sqlglot.parse_one("SELECT x * DECIMAL '1.1' AS a, decimal '-01.10' AS b, NUMERIC '5' AS c", read=dialect)

        casts = {item.alias: item.find(exp.Cast) for item in tree.expressions}
        assert {name: cast.to.sql() for name, cast in casts.items()} == {
            "a": "DECIMAL(2, 1)",
            "b": "DECIMAL(3, 2)",
            "c": "DECIMAL(1, 0)",
        }
        assert {name: cast.this.name for name, cast in casts.items()} == {"a": "1.1", "b": "-01.10", "c": "5"}

    @EVERY_DIALECT
    def test_a_conversion_the_statement_writes_out_is_left_alone(self, dialect):
        written = "SELECT CAST('1.1' AS DECIMAL), CAST(x AS DECIMAL), CAST(x AS DECIMAL(10, 2)), TRY_CAST(y AS DECIMAL)"
        tree = sqlglot.parse_one(written, read=dialect)

        assert [item.to.sql() for item in tree.expressions] == ["DECIMAL", "DECIMAL", "DECIMAL(10, 2)", "DECIMAL"]

    @pytest.mark.parametrize("text", ["1e2", "abc", ""])
    def test_a_text_that_is_no_decimal_is_left_as_the_parser_read_it(self, text):
        tree = sqlglot.parse_one(f"SELECT DECIMAL '{text}'", read="trino")

        assert tree.find(exp.Cast).to.sql() == "DECIMAL"

    def test_the_other_typed_literals_keep_their_types(self):
        tree = sqlglot.parse_one("SELECT DATE '2026-01-05', DOUBLE '1.5', BIGINT '5', JSON '{}'", read="trino")

        assert tree.sql(dialect="trino") == (
            "SELECT CAST('2026-01-05' AS DATE), CAST('1.5' AS DOUBLE), CAST('5' AS BIGINT), JSON_PARSE('{}')"
        )

    @pytest.mark.parametrize(
        ("engine", "written"),
        [
            ("trino", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("mysql", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("redshift", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("postgres", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("tsql", "CAST('1.1' AS NUMERIC(2, 1))"),
        ],
    )
    def test_written_again_it_keeps_its_scale_in_every_dialect_and_after_a_second_reading(self, engine, written):
        once = sqlglot.parse_one(TAXED, read="trino").sql(dialect=engine)
        twice = sqlglot.parse_one(once, read=engine).sql(dialect=engine)

        assert written in once
        assert twice == once


class TestWhatTheEnginesAreHanded:
    """Both ways a statement comes in: a question (the model's statement) and a metric asked by its name."""

    @pytest.fixture
    def lab(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.delenv("ATHENA_DATABASE", raising=False)
        with mock_metadata_store_table():
            yield Lab()

    @pytest.mark.parametrize(
        ("engine", "written"),
        [
            ("MYSQL", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("REDSHIFT", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("POSTGRESQL", "CAST('1.1' AS DECIMAL(2, 1))"),
            ("SQLSERVER", "CAST('1.1' AS NUMERIC(2, 1))"),
        ],
    )
    @pytest.mark.parametrize("grant", [EVERYONE, RESTRICTED], ids=["everyone", "a table allowlist"])
    async def test_a_directly_connected_database(self, lab, engine, written, grant):
        lab.source("ds-1", engine=engine, databaseName="sales", discoveredSchemas=["sales"])
        lab.approve("ds-1", "sales", "orders")

        out = await lab.service(TAXED, grant, "ds-1")
        await lab.metric(TAXED, grant, "ds-1")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert len(lab.runs) == 2
        for run in lab.runs:
            assert written in run["sql"]
        assert lab.reads() == [("direct:ds-1", "sales", "orders")] * 2

    @pytest.mark.parametrize("grant", [EVERYONE, RESTRICTED], ids=["everyone", "a table allowlist"])
    async def test_athena_is_never_handed_the_conversion_without_a_precision(self, lab, grant):
        """Athena runs the text: ``CAST('1.1' AS DECIMAL)`` is ``decimal(38,0)`` there, which is 1."""
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "orders")

        out = await lab.service(TAXED, grant, "ds-a")
        await lab.metric(TAXED, grant, "ds-a")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert len(lab.runs) == 2
        for run in lab.runs:
            assert "DECIMAL '1.1'" in run["sql"] or "CAST('1.1' AS DECIMAL(2, 1))" in run["sql"]
            assert "AS DECIMAL)" not in run["sql"]

    @pytest.mark.parametrize("grant", [EVERYONE, RESTRICTED], ids=["everyone", "a table allowlist"])
    async def test_athena_a_statement_rewritten_for_the_row_limit_keeps_the_scale(self, lab, grant):
        """An outer LIMIT above the row limit is rewritten: the text Athena gets is not ``CAST('1.1' AS DECIMAL)``."""
        lab.source("ds-a", athenaDatabase="sales")
        lab.approve("ds-a", "sales", "orders")

        out = await lab.service("SELECT amount * DECIMAL '1.1' AS taxed FROM orders LIMIT 5000", grant, "ds-a")

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert lab.runs[0]["sql"] == "SELECT amount * CAST('1.1' AS DECIMAL(2, 1)) AS taxed FROM orders LIMIT 1000"

    @pytest.mark.parametrize("dialect", ["athena", "mysql", "postgresql", "redshift", "tsql"])
    def test_the_statement_of_the_model_after_its_aggregates_are_named(self, dialect):
        """The first rewriting of a question's statement, before the firewall, in the dialect the model was given."""
        written = normalize_aggregate_aliases("SELECT SUM(amount) FROM orders WHERE rate > DECIMAL '0.5'", dialect)

        assert "sum_amount" in written
        assert "DECIMAL(1, 1)" in written or "NUMERIC(1, 1)" in written

    def test_the_redshift_data_api(self):
        written = RedshiftDataAPIExecutor._transpile_to_redshift(TAXED)

        assert "CAST('1.1' AS DECIMAL(2, 1))" in written
