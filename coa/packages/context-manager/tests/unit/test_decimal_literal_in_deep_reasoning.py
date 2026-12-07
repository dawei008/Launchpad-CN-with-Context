# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""In Deep Reasoning "the amount times 1.1" is not answered with the amount times 1.

The question is "每笔已支付订单的金额乘以 1.1 之后的合计是多少？", asked on a
Glue / Athena data domain by its owner (no restriction). Run as
``SELECT SUM(amount * CAST('1.1' AS DECIMAL)) AS sum_amount FROM …`` over a view
of the paid orders it answers 25278.00 where 27805.80 is right: on Athena that
conversion is ``decimal(38,0)``, which is 1.

The model writes ``DECIMAL '1.1'``. Its statement is read and written again
before anything judges or runs it, whenever the alias of a top-level aggregate is
not the regular one (``normalize_aggregate_aliases``: ``total_amount`` becomes
``sum_amount``), and a tree that holds a decimal literal as a conversion without
a precision is written out as that conversion. When the model's alias is already
the regular one the text goes on untouched. Standard mode goes through the same
step; the firewall's repair of an output column named like a table alias
(``alias_collision.py``) is a second place that writes the statement again.

The reading is fixed at the parser (``coa_serve.decimal_literals``); these tests
hold the two rewriting steps and the Deep Reasoning path to the engine to it.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.models import InvokeRequest
from coa_serve.tier2.alias_collision import disambiguate_table_aliases
from coa_serve.tier2.nl_to_sql.sql_generator import _parse_response
from coa_serve.tier3.agentic.tools.structured_tool import NL_TO_SQL_TOOL

from .test_executed_queries_show_their_firewall_step import _deep_reasoning
from .test_not_a_data_query import NS, _profile
from .test_restricted_statements_pass_the_allowlist import _Recorder

pytestmark = pytest.mark.unit

QUESTION = "每笔已支付订单的金额乘以 1.1 之后的合计是多少？"
# What the model answers: a decimal literal, and an alias of its own for the sum.
THE_MODEL_S_REPLY = "```sql\nSELECT SUM(amount * DECIMAL '1.1') AS total_amount FROM orders\n```\nCONFIDENCE: 0.9"
WITH_ITS_SCALE = "SELECT SUM(amount * CAST('1.1' AS DECIMAL(2, 1))) AS sum_amount FROM orders"
# An output column named like a table alias and sorted by both: the firewall renames the table alias.
COLLIDING = (
    "SELECT o.status AS o, SUM(o.amount * DECIMAL '1.1') AS taxed FROM orders AS o "
    "GROUP BY o.status ORDER BY o DESC, o.status"
)


class TestTheStepsThatWriteTheStatementAgain:
    @pytest.mark.parametrize("dialect", ["athena", "trino"])
    def test_naming_the_aggregates_keeps_the_scale_of_the_literal(self, dialect):
        written, _ = _parse_response(THE_MODEL_S_REPLY, dialect)

        assert written == WITH_ITS_SCALE

    def test_a_statement_whose_alias_is_the_regular_one_is_not_written_again(self):
        """The text goes on as the model wrote it."""
        as_written = "SELECT SUM(amount * DECIMAL '1.1') AS sum_amount FROM orders"

        assert _parse_response(f"```sql\n{as_written}\n```", "athena")[0] == as_written

    def test_renaming_a_colliding_table_alias_keeps_the_scale_of_the_literal(self):
        repaired = disambiguate_table_aliases(sqlglot.parse_one(COLLIDING, read="trino"), "trino")

        assert repaired is not None and "FROM orders AS o_t" in repaired
        assert "SUM(o_t.amount * CAST('1.1' AS DECIMAL(2, 1))) AS taxed" in repaired

    def test_the_firewall_authorizes_the_repaired_statement_with_the_scale(self):
        authorized = _Recorder().firewall.evaluate(COLLIDING, _profile("namespace-owner"), NS, "trino").authorized_sql

        assert "CAST('1.1' AS DECIMAL(2, 1))" in authorized
        assert "AS DECIMAL)" not in authorized


class TestDeepReasoningHandsTheEngineTheNumberTheModelWrote:
    """The owner of the data domain, no restriction, Athena's dialect."""

    @pytest.mark.parametrize(
        ("tool", "options"),
        [(None, {}), (NL_TO_SQL_TOOL, {"prefetchMode": "off"})],
        ids=["the prefetch on the whole question", "a step of the loop"],
    )
    async def test_the_statement_that_runs_multiplies_by_one_point_one(self, tool, options):
        recorder = _Recorder()
        # The SQL writer's answer as the real response parsing hands it on (the model call is the stand-in).
        statement, _ = _parse_response(THE_MODEL_S_REPLY, "athena")
        orchestrator = _deep_reasoning(recorder, statement, tool=tool)

        await orchestrator.resolve(
            InvokeRequest(
                query=QUESTION,
                namespace=NS,
                options={"mode": "deep-reasoning", **options},
                profile=_profile("namespace-owner"),
            )
        )

        executed = recorder.executed()
        assert executed, "the statement never reached the engine"
        for sql in executed:
            assert "CAST('1.1' AS DECIMAL(2, 1))" in sql or "DECIMAL '1.1'" in sql
            # decimal(38,0) on Athena: the amount times 1.
            assert "AS DECIMAL)" not in sql
