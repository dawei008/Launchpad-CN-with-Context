# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table-less string-literal SELECT is a refusal without its marker.

The SQL writer is told to refuse with ``SELECT 'NOT_ANSWERABLE_FIELD: …' AS answer``. A
model behind the OpenAI-compatible provider can copy the shape but not the prefix, and
rate itself 1.0: ``SELECT 'Cannot determine: …' AS answer``. Unrecognised, that sentence
would be returned as a Tier-2 answer and Tier 3 would never run. It is treated like a
``NOT_ANSWERABLE_FIELD`` refusal.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from coa_serve.models import InvokeRequest
from coa_serve.tier2.strategy import (
    NOT_ANSWERABLE_FIELD,
    NOT_ANSWERABLE_RANGE,
    NOT_ANSWERABLE_UNMARKED,
    StrategyContext,
    StrategyOption,
    StrategyResult,
    StructuredQueryTier,
    is_not_answerable_result,
    is_unmarked_literal_refusal_sql,
    not_answerable_kind,
)
from coa_serve.trace import TraceCollector

from .test_orchestrator import _make_orchestrator, _registry_with_composition

pytestmark = pytest.mark.unit

# Two such refusals as a model wrote them.
REFUSAL_EN = "SELECT 'Cannot determine: the provided schema contains no Frost Room or warehouse data' AS answer"
REFUSAL_EN_ROW = [{"answer": "Cannot determine: the provided schema contains no Frost Room or warehouse data"}]
REFUSAL_ZH = "SELECT '无法回答：提供的表中没有黄签流程或其启动条件的信息' AS answer"
REFUSAL_ZH_ROW = [{"answer": "无法回答：提供的表中没有黄签流程或其启动条件的信息"}]
REFUSALS = [(REFUSAL_EN, REFUSAL_EN_ROW), (REFUSAL_ZH, REFUSAL_ZH_ROW)]

QUESTION = "What is the Frost Room and which warehouse has it?"


def _result(rows, sql, confidence=1.0, strategy=StrategyOption.NL_TO_SQL):
    return StrategyResult(
        sql=sql,
        rows=rows,
        columns=list(rows[0]) if rows and isinstance(rows[0], dict) else [],
        confidence=confidence,
        strategy_name=strategy,
        trace_steps=[],
        row_count=len(rows),
        truncated=False,
        retrieved_tables=["products"],
        expanded_tables=["products"],
    )


# ── The statement shape ─────────────────────────────────────────────────────

UNMARKED_SHAPES = [
    REFUSAL_EN,
    REFUSAL_ZH,
    "select 'no such data' as answer",
    "SELECT 'no such data' AS answer;",
    "SELECT 'no such data'",
    "SELECT 'no such data' AS \"answer\"",
    "SELECT 'It''s not in the schema' AS answer",
    "SELECT 'not available' AS note, 'ask the warehouse team' AS suggestion",
    "-- cannot answer\nSELECT 'no such data' AS answer",
    "SELECT\n  'no such data'\n  AS answer\n",
]

NOT_UNMARKED_SHAPES = [
    # Constant queries that compute something: not a sentence standing in for an answer.
    "SELECT 1",
    "SELECT 1 AS answer",
    "SELECT 2 + 2 AS answer",
    "SELECT CURRENT_DATE AS today",
    "SELECT 'a' || 'b' AS answer",
    "SELECT UPPER('no such data') AS answer",
    "SELECT CAST('2026-01-01' AS DATE) AS d",
    "SELECT NULL AS answer",
    "SELECT TRUE AS answer",
    "SELECT 'no such data' AS answer, 1 AS n",
    # Anything that reads a table, or could.
    "SELECT 'no such data' AS answer FROM products",
    "SELECT 'x' AS answer FROM products WHERE 1 = 0",
    "SELECT product_name FROM products",
    "SELECT (SELECT MAX(price) FROM products) AS answer",
    "SELECT 'x' AS answer WHERE EXISTS (SELECT 1 FROM products)",
    "WITH t AS (SELECT 'x' AS answer) SELECT answer FROM t",
    "SELECT * FROM (SELECT 'x' AS answer)",
    "SELECT 'x' AS answer FROM UNNEST(ARRAY[1])",
    # More than one statement or branch.
    "SELECT 'a' AS answer UNION ALL SELECT 'b'",
    "SELECT 'a' AS answer; SELECT 'b' AS answer",
    "VALUES ('no such data')",
    # Not SQL at all.
    "",
    "   ",
    "I cannot answer this question.",
    "SELECT 'unterminated",
    None,
]


@pytest.mark.parametrize("sql", UNMARKED_SHAPES)
def test_table_less_string_literal_select_is_the_unmarked_shape(sql):
    assert is_unmarked_literal_refusal_sql(sql) is True


@pytest.mark.parametrize("sql", NOT_UNMARKED_SHAPES)
def test_everything_else_is_not(sql):
    assert is_unmarked_literal_refusal_sql(sql) is False


# ── The kind ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("sql", "rows"), REFUSALS)
def test_statements_a_model_wrote_are_unmarked_refusals(sql, rows):
    assert not_answerable_kind(_result(rows, sql)) == NOT_ANSWERABLE_UNMARKED
    assert is_not_answerable_result(_result(rows, sql)) is True


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"answer": "a"}, {"answer": "b"}],
    ],
)
def test_an_unmarked_refusal_is_exactly_one_row(rows):
    assert not_answerable_kind(_result(rows, REFUSAL_EN)) is None


@pytest.mark.parametrize("sql", [s for s in NOT_UNMARKED_SHAPES if s])
def test_other_statements_keep_their_meaning(sql):
    assert not_answerable_kind(_result([{"answer": "x"}], sql)) is None


def test_marked_refusals_keep_their_kind():
    field_sql = "SELECT 'NOT_ANSWERABLE_FIELD: no cost field for service job' AS answer"
    range_sql = "SELECT 'NOT_ANSWERABLE_RANGE: 2031 is outside the data; plan covers 2026 to 2029' AS answer"
    field = _result([{"answer": "NOT_ANSWERABLE_FIELD: no cost field for service job"}], field_sql)
    ranged = _result(
        [{"answer": "NOT_ANSWERABLE_RANGE: 2031 is outside the data; plan covers 2026 to 2029"}], range_sql
    )
    assert not_answerable_kind(field) == NOT_ANSWERABLE_FIELD
    assert not_answerable_kind(ranged) == NOT_ANSWERABLE_RANGE


# ── The orchestrator's Tier-2 gate ──────────────────────────────────────────


async def _ask(result, *, has_unstructured_source=True, with_registry=True, options=None):
    registry = (
        _registry_with_composition(has_structured_source=True, has_unstructured_source=has_unstructured_source)
        if with_registry
        else None
    )
    orch, parts = _make_orchestrator(sources_registry=registry, return_parts=True)
    parts["strategy_resolve"].return_value = result
    request = InvokeRequest(query=QUESTION, namespace="demo", options=options or {})
    response = await orch.resolve(request)
    return response, parts


@pytest.mark.asyncio
@pytest.mark.parametrize(("sql", "rows"), REFUSALS)
@pytest.mark.parametrize("confidence", [1.0, 0.95, 0.5, 0.1])
@pytest.mark.parametrize("with_registry", [True, False])
async def test_an_unmarked_refusal_falls_through_to_tier_3(sql, rows, confidence, with_registry):
    response, parts = await _ask(_result(rows, sql, confidence=confidence), with_registry=with_registry)

    assert response.result.tier == 3
    assert parts["knowledge_retriever"].resolve.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("sql", "rows"), REFUSALS)
async def test_without_a_document_source_the_row_stays_a_tier_2_answer(sql, rows):
    response, parts = await _ask(_result(rows, sql, confidence=1.0), has_unstructured_source=False)

    assert response.result.tier == 2
    assert response.result.result_rows == rows
    assert parts["knowledge_retriever"].resolve.await_count == 0


@pytest.mark.asyncio
async def test_a_pinned_tier_2_keeps_the_row():
    response, parts = await _ask(_result(REFUSAL_EN_ROW, REFUSAL_EN), options={"tierOverride": 2})

    assert response.result.tier == 2
    assert response.result.result_rows == REFUSAL_EN_ROW
    assert parts["knowledge_retriever"].resolve.await_count == 0


@pytest.mark.asyncio
async def test_unmarked_low_confidence_row_without_documents_is_held_to_the_confidence_floor():
    # A marked refusal is final below the confidence floor; an unmarked one is not promoted
    # to that: without a document source it is an ordinary row, and the floor applies.
    response, parts = await _ask(_result(REFUSAL_EN_ROW, REFUSAL_EN, confidence=0.1), has_unstructured_source=False)

    assert response.result.tier == 3
    assert parts["knowledge_retriever"].resolve.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "rows"),
    [
        ("SELECT 1 AS answer", [{"answer": 1}]),
        ("SELECT 2 + 2 AS answer", [{"answer": 4}]),
        ("SELECT CURRENT_DATE AS today", [{"today": "2026-11-28"}]),
        ("SELECT 'a' || 'b' AS answer", [{"answer": "ab"}]),
        ("SELECT COUNT(*) AS n FROM products", [{"n": 12}]),
        ("SELECT product_name FROM products LIMIT 1", [{"product_name": "Frost Room"}]),
    ],
)
async def test_constant_and_data_queries_are_still_tier_2_answers(sql, rows):
    response, parts = await _ask(_result(rows, sql, confidence=0.9))

    assert response.result.tier == 2
    assert parts["knowledge_retriever"].resolve.await_count == 0


@pytest.mark.asyncio
async def test_the_fall_through_is_logged_with_its_own_reason_and_no_question_text():
    with structlog.testing.capture_logs() as events:
        await _ask(_result(REFUSAL_EN_ROW, REFUSAL_EN))

    named = [e for e in events if e.get("event") == "tier2_unmarked_refusal_fallthrough"]
    assert len(named) == 1
    assert set(named[0]) == {"event", "log_level", "tier2_confidence", "row_count", "strategy", "namespace"}
    assert not [e for e in events if e.get("event") == "tier2_not_answerable_field_fallthrough"]
    text = repr(events)
    assert "Frost Room" not in text, "neither the question nor the model's sentence is logged"
    assert "Cannot determine" not in text


@pytest.mark.asyncio
async def test_a_marked_field_refusal_keeps_its_own_log_reason():
    sql = "SELECT 'NOT_ANSWERABLE_FIELD: no cost field for service job' AS answer"
    with structlog.testing.capture_logs() as events:
        await _ask(_result([{"answer": "NOT_ANSWERABLE_FIELD: no cost field for service job"}], sql))

    assert [e for e in events if e.get("event") == "tier2_not_answerable_field_fallthrough"]
    assert not [e for e in events if "unmarked" in str(e.get("event"))]


# ── Parallel strategies ─────────────────────────────────────────────────────


def _make_strategy(name, result):
    strategy = MagicMock()
    strategy.name = name
    strategy.resolve = AsyncMock(return_value=result)
    return strategy


@pytest.mark.asyncio
async def test_another_strategy_s_real_rows_beat_an_unmarked_refusal():
    refusal = _result(REFUSAL_EN_ROW, REFUSAL_EN, confidence=1.0)
    real = _result([{"total": 42}], "SELECT 42 AS total", confidence=0.5, strategy=StrategyOption.ONTOP)
    tier = StructuredQueryTier(
        strategies=[_make_strategy(StrategyOption.NL_TO_SQL, refusal), _make_strategy(StrategyOption.ONTOP, real)]
    )
    winner = await tier.resolve("q", "ns", StrategyContext(trace=TraceCollector()), option="best")
    assert winner is real
