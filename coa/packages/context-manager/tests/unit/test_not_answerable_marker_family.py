# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A writer's refusal marker is recognised as a family, not by a list of two.

The owner of a data domain asks about a table that is not registered,
"refunds_v 里一共有多少行？". Left as a row, the reply reads
"结果：Answer 为 NOT_ANSWERABLE_TABLE: refunds_v 未在提供的 schema 中定义。" or
"结果：Answer 为 NOT_ANSWERABLE: …". The prompts name
``NOT_ANSWERABLE_RANGE:`` and ``NOT_ANSWERABLE_FIELD:``; the model also writes a
suffix of its own, or none.

The rule: a row a writer produced with a statement that reads no table, whose
one cell starts with ``NOT_ANSWERABLE``, with whatever suffix or none, is given
to the asker as a sentence when it is the final answer. The kinds serve knows
say what is missing (a field, a range, a table); any other says the data cannot
answer. A caller whose grant restricts tables or columns reads the sentence
without the writer's reason: the reason names tables.
"""

from __future__ import annotations

import re

import pytest
from coa_serve import plain_answers
from coa_serve.models import InvokeRequest
from coa_serve.tier2.strategy import StrategyOption, StrategyResult, not_answerable_marker
from coa_serve.tier3.knowledge_retriever import Tier3Result

from .test_orchestrator import _make_orchestrator, _registry_with_composition

pytestmark = pytest.mark.unit

QUESTION = "refunds_v 里一共有多少行？"
_MARKER = re.compile("not_answerable", re.IGNORECASE)

# (what the writer's row says, the kind serve names, the writer's reason)
SEEN = [
    pytest.param(
        "NOT_ANSWERABLE_TABLE: refunds_v 未在提供的 schema 中定义",
        "table",
        "refunds_v 未在提供的 schema 中定义",
        id="table",
    ),
    pytest.param(
        "NOT_ANSWERABLE: refunds_v 不在提供的数据库架构中，无法统计行数",
        "unknown",
        "refunds_v 不在提供的数据库架构中，无法统计行数",
        id="no-suffix",
    ),
    pytest.param(
        "NOT_ANSWERABLE_FIELD: no employee count field for store", "field", "no employee count field for store"
    ),
    pytest.param("NOT_ANSWERABLE_RANGE: 2031 is outside the data", "range", "2031 is outside the data"),
    pytest.param("NOT_ANSWERABLE_SCHEMA: refunds_v is not in the schema", "unknown", "refunds_v is not in the schema"),
    pytest.param(
        "NOT_ANSWERABLE_TIME_RANGE: nothing after 2029", "unknown", "nothing after 2029", id="two-word-suffix"
    ),
    pytest.param("NOT_ANSWERABLE_TABLE：refunds_v 没有登记", "table", "refunds_v 没有登记", id="full-width-colon"),
    pytest.param("  not_answerable_table: refunds_v is unknown", "table", "refunds_v is unknown", id="lower-case"),
    pytest.param("NOT_ANSWERABLE_TABLE refunds_v is unknown", "table", "refunds_v is unknown", id="no-colon"),
    pytest.param("NOT_ANSWERABLE_TABLE:", "table", "", id="no-reason"),
]


def _sql(text: str) -> str:
    escaped = text.replace("'", "''")
    return f"SELECT '{escaped}' AS answer"


def _row(text: str, sql: str | None = None, *, confidence: float = 0.9, column: str = "answer") -> StrategyResult:
    return StrategyResult(
        sql=_sql(text) if sql is None else sql,
        rows=[{column: text}],
        columns=[column],
        confidence=confidence,
        strategy_name=StrategyOption.NL_TO_SQL,
        trace_steps=[],
        row_count=1,
        truncated=False,
        retrieved_tables=["orders"],
        expanded_tables=["orders"],
    )


async def _ask(result: StrategyResult, *, profile: dict | None = None, question: str = QUESTION, options=None):
    registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=False)
    orchestrator, parts = _make_orchestrator(sources_registry=registry, return_parts=True)
    parts["strategy_resolve"].return_value = result
    request = InvokeRequest(query=question, namespace="demo", options=options or {}, profile=profile or {})
    return (await orchestrator.resolve(request)).result


def _everything_an_asker_reads(result) -> str:
    return " ".join([result.synthesized_answer or "", repr(result.result_rows or []), repr(result.metadata or {})])


class TestTheFamilyIsRecognised:
    @pytest.mark.parametrize("text, kind, reason", SEEN)
    def test_the_marker_is_read_with_any_suffix_or_none(self, text, kind, reason):
        marker = not_answerable_marker(_row(text))

        assert marker is not None
        assert (marker.kind, marker.reason) == (kind, reason)

    @pytest.mark.parametrize("suffix", ["", "_TABLE", "_COLUMN", "_VIEW", "_PERMISSION", "_X", "_A_B_C", "_2"])
    def test_no_suffix_a_writer_makes_up_is_left_unrecognised(self, suffix):
        marker = not_answerable_marker(_row(f"NOT_ANSWERABLE{suffix}: because"))

        assert marker is not None and marker.reason == "because"
        assert marker.kind in {"field", "range", "table", "unknown"}

    @pytest.mark.parametrize(
        "result",
        [
            # Read from a table: data, whatever it starts with.
            pytest.param(_row("NOT_ANSWERABLE_TABLE: a note", "SELECT answer FROM notes"), id="read-from-a-table"),
            pytest.param(
                _row("NOT_ANSWERABLE: a note", "SELECT 'NOT_ANSWERABLE: a note' AS answer FROM notes"),
                id="a-constant-over-a-table",
            ),
            pytest.param(_row("The note said NOT_ANSWERABLE_TABLE: in the middle"), id="not-at-the-start"),
            pytest.param(_row("NOT_ANSWERABLEX: one word"), id="another-word"),
            pytest.param(_row("无法回答：提供的数据库架构中没有 refunds 表。"), id="a-sentence-without-the-marker"),
            pytest.param(_row("42"), id="an-ordinary-value"),
        ],
    )
    def test_anything_else_is_not_the_marker(self, result):
        assert not_answerable_marker(result) is None

    def test_more_than_one_row_or_cell_is_not_the_marker(self):
        two_rows = _row("NOT_ANSWERABLE: x")
        two_rows.rows.append({"answer": "42"})
        two_cells = _row("NOT_ANSWERABLE: x")
        two_cells.rows[0]["other"] = 1

        assert not_answerable_marker(two_rows) is None
        assert not_answerable_marker(two_cells) is None

    def test_the_column_the_writer_named_does_not_matter(self):
        marker = not_answerable_marker(
            _row("NOT_ANSWERABLE_TABLE: x", "SELECT 'NOT_ANSWERABLE_TABLE: x' AS result", column="result")
        )

        assert marker is not None and marker.kind == "table"


class TestTheFinalAnswerIsASentence:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("text, kind, reason", SEEN)
    async def test_the_owner_reads_a_sentence_with_the_reason_and_no_marker(self, text, kind, reason):
        result = await _ask(_row(text))

        assert result.tier == 2
        assert not _MARKER.search(_everything_an_asker_reads(result))
        # No row is left for a page to print as "Answer is …", or to draw as a one-cell table.
        assert not result.result_rows
        assert "columns" not in result.metadata
        assert result.synthesized_answer == plain_answers.not_answerable(kind, reason, QUESTION)
        # The question is in Chinese: a reason the writer wrote in Chinese is quoted as written,
        # one in English is not (test_not_answerable_reason_language.py).
        if reason:
            assert (reason in result.synthesized_answer) is bool(re.search(r"[一-鿿]", reason))
        assert result.metadata["notAnswerable"] == kind
        # The marker stays where a manager reads how the answer came about.
        assert result.kept_query_used == _sql(text)

    @pytest.mark.asyncio
    async def test_three_answers_as_a_model_wrote_them_are_rewritten(self):
        # Three answers as a model wrote them.
        for text in (
            "NOT_ANSWERABLE_TABLE: refunds_v 未在提供的 schema 中定义",
            "NOT_ANSWERABLE: refunds_v 不在提供的数据库架构中，无法统计行数",
            "NOT_ANSWERABLE: refunds_v 未在提供的数据库架构中定义，无法统计行数",
        ):
            result = await _ask(_row(text))

            assert result.synthesized_answer.startswith("现有的数据答不了这个问题")
            assert not _MARKER.search(_everything_an_asker_reads(result))

    @pytest.mark.asyncio
    async def test_a_table_refusal_says_it_is_about_a_table(self):
        chinese = await _ask(_row("NOT_ANSWERABLE_TABLE: refunds_v 没有登记"))
        english = await _ask(
            _row("NOT_ANSWERABLE_TABLE: refunds_v is not registered"), question="How many rows in refunds_v?"
        )

        assert "表或视图" in chinese.synthesized_answer
        assert "table or view" in english.synthesized_answer
        assert not re.search(r"[一-鿿]", english.synthesized_answer)

    @pytest.mark.asyncio
    async def test_a_refusal_kept_because_tier_2_was_pinned_is_a_sentence_too(self):
        result = await _ask(
            _row("NOT_ANSWERABLE_TABLE: refunds_v 没有登记", confidence=0.1), options={"tierOverride": 2}
        )

        assert result.tier == 2
        assert result.metadata["notAnswerable"] == "table"
        assert not _MARKER.search(_everything_an_asker_reads(result))

    @pytest.mark.asyncio
    async def test_a_row_read_from_a_table_is_left_alone(self):
        rows = [{"answer": "NOT_ANSWERABLE_TABLE: stored in a notes table"}]
        result = await _ask(_row(rows[0]["answer"], "SELECT answer FROM notes"))

        assert result.result_rows == rows
        assert result.synthesized_answer is None
        assert "notAnswerable" not in (result.metadata or {})


RESTRICTED = [
    pytest.param({"tableAllowlist": ["orders"]}, id="table-allowlist"),
    pytest.param({"tableAllowlist": []}, id="empty-table-allowlist"),
    pytest.param({"columnDenylist": {"customers": ["ssn"]}}, id="column-denylist"),
]


class TestARestrictedCallerIsToldNoTableName:
    """Whether a table exists is not confirmed to a caller whose grant restricts tables or columns."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("profile", RESTRICTED)
    @pytest.mark.parametrize("text, kind, reason", SEEN)
    async def test_the_sentence_carries_nothing_the_writer_wrote(self, text, kind, reason, profile):
        result = await _ask(_row(text), profile={"userId": "u", **profile})

        read = _everything_an_asker_reads(result)
        assert not _MARKER.search(read)
        assert "refunds" not in read and "employee" not in read and "2031" not in read
        assert result.synthesized_answer == plain_answers.not_answerable(kind, reason, QUESTION, reason_shown=False)
        assert not result.result_rows
        assert result.metadata["notAnswerable"] == kind

    @pytest.mark.parametrize("kind", ["field", "range", "table", "unknown"])
    @pytest.mark.parametrize("question", [QUESTION, "How many rows in refunds_v?"])
    def test_without_the_reason_the_sentence_is_the_same_whatever_the_writer_said(self, kind, question):
        one = plain_answers.not_answerable(kind, "refunds_v is not registered", question, reason_shown=False)
        other = plain_answers.not_answerable(kind, "orders has no such column", question, reason_shown=False)

        assert one == other
        assert "refunds_v" not in one

    def test_the_table_sentence_does_not_say_whether_the_table_exists(self):
        chinese = plain_answers.not_answerable("table", "x", QUESTION, reason_shown=False)
        english = plain_answers.not_answerable("table", "x", "How many rows?", reason_shown=False)

        for sentence in (chinese, english):
            assert not re.search(r"不存在|没有这张|does not exist|no such table|is not registered", sentence)
        assert "你可以提问的范围" in chinese
        assert "you can ask about" in english


class TestEveryKindHasItsWords:
    @pytest.mark.parametrize("kind", ["field", "range", "table", "unknown"])
    def test_in_both_languages_with_and_without_the_reason(self, kind):
        told = set()
        for question, reason in ((QUESTION, "那个原因"), ("How many rows in refunds_v?", "the reason")):
            for shown in (True, False):
                sentence = plain_answers.not_answerable(kind, reason, question, reason_shown=shown)
                assert not _MARKER.search(sentence)
                assert (reason in sentence) is shown
                assert bool(re.search(r"[一-鿿]", sentence)) is (question == QUESTION)
                told.add(sentence)
        assert len(told) == 4

    def test_the_stop_the_writer_ended_its_reason_with_is_not_doubled(self):
        chinese = plain_answers.not_answerable("table", "refunds_v 未在提供的 schema 中定义。", QUESTION)
        english = plain_answers.not_answerable("table", "refunds_v is not in the schema.", "How many rows?")

        assert "定义）。" in chinese and "。）" not in chinese
        assert "schema)." in english and ".)" not in english

    def test_a_kind_nobody_knows_gets_the_general_sentence(self):
        assert plain_answers.not_answerable("something_new", "r", QUESTION) == plain_answers.not_answerable(
            "unknown", "r", QUESTION
        )


class TestAMarkerAModelCopied:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("NOT_ANSWERABLE_TABLE: refunds_v 未登记", "refunds_v 未登记"),
            ("NOT_ANSWERABLE: refunds_v 未登记", "refunds_v 未登记"),
            ("结果为 NOT_ANSWERABLE_TABLE：refunds_v 未登记。", "结果为 refunds_v 未登记。"),
            (
                "The query returned NOT_ANSWERABLE_SCHEMA: no such view, so no count.",
                "The query returned no such view, so no count.",
            ),
            ("It answered not_answerable_table: unknown view.", "It answered unknown view."),
            ("Two: NOT_ANSWERABLE: a and NOT_ANSWERABLE_FIELD: b", "Two: a and b"),
            ("The row said NOT_ANSWERABLE_TABLE and nothing else.", "The row said and nothing else."),
            ("An ordinary answer about answerable questions.", "An ordinary answer about answerable questions."),
            ("", ""),
        ],
    )
    def test_the_marker_is_taken_out_of_a_text_and_what_followed_stays(self, text, expected):
        assert plain_answers.without_writer_markers(text) == expected

    @pytest.mark.asyncio
    async def test_an_answer_a_model_wrote_leaves_without_any_of_the_family(self):
        registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=True)
        orchestrator, parts = _make_orchestrator(sources_registry=registry, tier2_success=False, return_parts=True)
        parts["knowledge_retriever"].resolve.return_value = Tier3Result(
            synthesized_answer="最后一条 SQL 返回 NOT_ANSWERABLE_TABLE: refunds_v 未登记，所以没有行数。",
            supporting_content=(),
            graph_context=(),
            confidence=0.6,
            trace_steps=(),
        )
        response = await orchestrator.resolve(InvokeRequest(query=QUESTION, namespace="demo"))

        assert response.result.tier == 3
        assert response.result.synthesized_answer == "最后一条 SQL 返回 refunds_v 未登记，所以没有行数。"
