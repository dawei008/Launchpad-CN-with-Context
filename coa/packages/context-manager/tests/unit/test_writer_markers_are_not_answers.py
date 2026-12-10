# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A marker a writer and a layer agreed on is never the answer an asker reads.

The SQL and SPARQL writers are told to refuse with a row that starts
``NOT_ANSWERABLE_RANGE:`` or ``NOT_ANSWERABLE_FIELD:``. Serve reads the prefix to
decide where the question goes next; when the refusal is the final answer, the
asker is given a sentence in the question's language and the marker stays where
a manager reads how the answer came about (the statement the record keeps).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from coa_serve import plain_answers
from coa_serve.models import InvokeRequest
from coa_serve.tier2 import strategy as tier2_strategy
from coa_serve.tier2.strategy import NOT_ANSWERABLE_FIELD, NOT_ANSWERABLE_RANGE, StrategyOption, StrategyResult
from coa_serve.tier3.knowledge_retriever import Tier3Result

from .test_orchestrator import _make_orchestrator, _registry_with_composition

pytestmark = pytest.mark.unit

FIELD_REASON = "no employee count field for store"
FIELD_SQL = f"SELECT 'NOT_ANSWERABLE_FIELD: {FIELD_REASON}' AS answer"
FIELD_ROW = [{"answer": f"NOT_ANSWERABLE_FIELD: {FIELD_REASON}"}]
RANGE_REASON = "March 2031 is outside the data; the plan covers 2026-01 to 2029-12"
RANGE_SQL = f"SELECT 'NOT_ANSWERABLE_RANGE: {RANGE_REASON}' AS answer"
RANGE_ROW = [{"answer": f"NOT_ANSWERABLE_RANGE: {RANGE_REASON}"}]

_HAN = re.compile(r"[一-鿿]")
_SERVE = Path(tier2_strategy.__file__).resolve().parents[1]


def _refusal(rows, sql, *, ontop=False, confidence=0.9):
    return StrategyResult(
        sql=sql,
        sparql="SELECT ?answer WHERE { }" if ontop else "",
        rows=rows,
        columns=["answer"],
        confidence=confidence,
        strategy_name=StrategyOption.ONTOP if ontop else StrategyOption.NL_TO_SQL,
        trace_steps=[],
        row_count=len(rows),
        truncated=False,
        retrieved_tables=["store"],
        expanded_tables=["store"],
        ontop_assembly=ontop,
    )


async def _answer(question, rows, sql, *, documents=False, options=None, ontop=False):
    registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=documents)
    orch, parts = _make_orchestrator(sources_registry=registry, return_parts=True)
    parts["strategy_resolve"].return_value = _refusal(rows, sql, ontop=ontop)
    response = await orch.resolve(InvokeRequest(query=question, namespace="demo", options=options or {}))
    return response.result


def _everything_an_asker_reads(result) -> str:
    return " ".join([result.synthesized_answer or "", repr(result.result_rows or []), repr(result.metadata or {})])


@pytest.mark.asyncio
@pytest.mark.parametrize("ontop", [False, True], ids=["sql-writer", "sparql-writer"])
@pytest.mark.parametrize(
    "rows, sql, kind, reason",
    [
        (FIELD_ROW, FIELD_SQL, NOT_ANSWERABLE_FIELD, FIELD_REASON),
        (RANGE_ROW, RANGE_SQL, NOT_ANSWERABLE_RANGE, RANGE_REASON),
    ],
    ids=["field", "range"],
)
async def test_a_final_refusal_is_a_sentence_and_not_the_marker(rows, sql, kind, reason, ontop):
    result = await _answer("How many employees does each store have?", rows, sql, ontop=ontop)

    assert result.tier == 2
    assert "NOT_ANSWERABLE" not in _everything_an_asker_reads(result)
    # No row is left for a page to print as "Answer is …".
    assert not result.result_rows
    # What the writer said is missing is still told, in words.
    assert reason in result.synthesized_answer
    assert result.synthesized_answer == plain_answers.not_answerable(kind, reason, "How many employees?")
    assert result.metadata["notAnswerable"] == kind


@pytest.mark.asyncio
async def test_the_marker_stays_in_the_statement_the_record_keeps():
    result = await _answer("How many employees does each store have?", FIELD_ROW, FIELD_SQL)

    # The trace history keeps this statement (``kept_query_used``): a manager who opens
    # the record reads which refusal the writer gave.
    assert result.kept_query_used == FIELD_SQL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question, chinese",
    [
        ("每家门店有多少员工？", True),
        ("store 的员工数是多少", True),
        ("How many employees does each store have?", False),
        ("各店舗の従業員数は？", False),  # Japanese: not answered in Chinese
    ],
)
async def test_the_sentence_is_in_the_language_of_the_question(question, chinese):
    result = await _answer(question, FIELD_ROW, FIELD_SQL)

    assert bool(_HAN.search(result.synthesized_answer.replace(FIELD_REASON, ""))) is chinese
    # The writer's reason is in English: a Chinese sentence leaves it out
    # (test_not_answerable_reason_language.py), an English one quotes it.
    assert (FIELD_REASON in result.synthesized_answer) is not chinese


@pytest.mark.asyncio
async def test_a_refusal_kept_because_tier_2_was_pinned_is_a_sentence_too():
    # With documents a FIELD refusal goes on to Tier 3, unless the caller pinned Tier 2.
    result = await _answer(
        "How many employees does each store have?", FIELD_ROW, FIELD_SQL, documents=True, options={"tierOverride": 2}
    )

    assert result.tier == 2
    assert "NOT_ANSWERABLE" not in _everything_an_asker_reads(result)


@pytest.mark.asyncio
async def test_an_ordinary_row_that_starts_like_the_marker_is_left_alone():
    # A value read from a table is data, whatever it starts with.
    rows = [{"answer": "NOT_ANSWERABLE_FIELD: stored in a notes table"}]
    result = await _answer("What does the note say?", rows, "SELECT answer FROM notes")

    assert result.result_rows == rows
    assert result.synthesized_answer is None


@pytest.mark.asyncio
async def test_an_answer_a_model_wrote_around_the_marker_leaves_without_it():
    # Deep reasoning and Tier 3 hand a writer's refusal row to the model that writes the
    # answer; a model that copies the row copies the marker.
    registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=True)
    orch, parts = _make_orchestrator(sources_registry=registry, tier2_success=False, return_parts=True)
    parts["knowledge_retriever"].resolve.return_value = Tier3Result(
        synthesized_answer=f"The query returned NOT_ANSWERABLE_FIELD: {FIELD_REASON}, so there is no figure.",
        supporting_content=(),
        graph_context=(),
        confidence=0.6,
        trace_steps=(),
    )
    response = await orch.resolve(InvokeRequest(query="How many employees does each store have?", namespace="demo"))

    assert response.result.tier == 3
    assert response.result.synthesized_answer == f"The query returned {FIELD_REASON}, so there is no figure."


def test_every_marker_a_writer_is_told_to_use_has_a_sentence_in_both_languages():
    # The census: every ``NOT_ANSWERABLE_<KIND>:`` that opens a string literal in serve
    # (the prompts' refusal rows, and the table that recognises them). A new kind added
    # to a prompt fails here until it is recognised and has its words.
    named = set()
    for path in _SERVE.rglob("*.py"):
        named |= set(re.findall(r"""['"]NOT_ANSWERABLE_([A-Z]+):""", path.read_text(encoding="utf-8")))
    recognised = {
        prefix.removeprefix("NOT_ANSWERABLE_").removesuffix(":") for prefix in tier2_strategy.NOT_ANSWERABLE_PREFIXES
    }

    assert recognised == {"RANGE", "FIELD"}
    # WRITE is the one marker that is no answer: a request to change data, refused with
    # ReadOnlyRequestError and its own sentence (test_write_request_in_words.py).
    assert tier2_strategy.NOT_ANSWERABLE_WRITE_MARKER == "NOT_ANSWERABLE_WRITE"
    assert named == recognised | {"WRITE"}
    for kind in tier2_strategy.NOT_ANSWERABLE_PREFIXES.values():
        english = plain_answers.not_answerable(kind, "the reason", "What is it?")
        chinese = plain_answers.not_answerable(kind, "the reason", "是多少？")
        assert english != chinese
        assert _HAN.search(chinese) and not _HAN.search(english)
        assert "NOT_ANSWERABLE" not in english + chinese


@pytest.mark.parametrize(
    "text, expected",
    [
        ("NOT_ANSWERABLE_FIELD: no cost field", "no cost field"),
        ("结果为 NOT_ANSWERABLE_RANGE: 2031 年不在数据范围内。", "结果为 2031 年不在数据范围内。"),
        ("NOT_ANSWERABLE_FIELD:no cost field", "no cost field"),
        ("An ordinary answer.", "An ordinary answer."),
        ("", ""),
    ],
)
def test_the_marker_is_taken_out_of_a_text_and_its_reason_kept(text, expected):
    assert plain_answers.without_writer_markers(text) == expected
