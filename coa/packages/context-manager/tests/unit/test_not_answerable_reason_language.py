# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A question asked in Chinese is told why it cannot be answered in Chinese, reason included.

"各门店有多少名员工？" was answered "现有的数据答不了这个问题：数据里没有问题要的字段
（no employee count field for stores）。" The sentence is serve's and was in Chinese; the
bracket is the writer's reason, quoted as written, and the writer was given its refusal in
English (``NOT_ANSWERABLE_FIELD: no <measure> field for <entity>``) and wrote the measure
and the entity in English too.

Now the writers are told to name what was asked, the measure and the entity in the words
of the question. In a Chinese sentence serve puts the two English frames of the prompts
into Chinese around those words, and leaves out a reason whose own words are English:
the sentence still says which kind of thing is missing. An English sentence is as before.
"""

from __future__ import annotations

import re

import pytest
from coa_serve import plain_answers
from coa_serve.tier2.nl_to_sql.sql_generator import _build_system_prompt
from coa_serve.tier2.ontop import nl_to_sparql as ontop_nl_to_sparql

pytestmark = pytest.mark.unit

CHINESE = "各门店有多少名员工？"
ENGLISH = "How many employees does each store have?"
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z_]+")


@pytest.mark.parametrize(
    ("kind", "reason", "expected"),
    [
        pytest.param("field", "no 员工人数 field for 门店", "（没有门店的员工人数）", id="field-in-its-words"),
        pytest.param("field", "no 员工人数 field for stores", "", id="field-entity-in-english"),
        pytest.param("field", "no employee count field for stores", "", id="field-as-seen"),
        pytest.param("range", "2031 年 3 月 is outside the data", "（2031 年 3 月不在数据里）", id="range"),
        pytest.param(
            "range",
            "2031 年 3 月 is outside the data; orders covers 2025-06 to 2026-11",
            "（2031 年 3 月不在数据里，orders 覆盖 2025-06 至 2026-11）",
            id="range-with-the-table",
        ),
        pytest.param("range", "2031 is outside the data", "（2031 不在数据里）", id="range-a-year"),
        pytest.param("range", "March 2031 is outside the data; plan covers 2026", "", id="range-in-english"),
        pytest.param(
            "range",
            "2031 年 is outside the data; plan covers 2026-01 through 2029-12",
            "（2031 年不在数据里）",
            id="range-span-in-english",
        ),
        pytest.param("table", "refunds_v 未在 schema 中定义", "（refunds_v 未在 schema 中定义）", id="table"),
        pytest.param("table", "refunds_v is not in the schema", "", id="table-in-english"),
        pytest.param("unknown", "没有 2029 年之后的数据", "（没有 2029 年之后的数据）", id="unknown"),
    ],
)
def test_a_chinese_sentence_holds_a_chinese_reason_or_none(kind, reason, expected):
    sentence = plain_answers.not_answerable(kind, reason, CHINESE)

    without_reason = plain_answers.not_answerable(kind, "", CHINESE)
    if expected:
        assert expected in sentence
    else:
        assert sentence == without_reason
    # Whatever the writer wrote, no English word of its own reaches the Chinese sentence;
    # a table's name and the words "schema" the writer used in Chinese are its words, not a frame.
    words = set(_LATIN_WORD.findall(sentence)) - {"orders", "refunds_v", "schema"}
    assert not words, words


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("field", "no employee count field for stores"),
        ("range", "March 2031 is outside the data; plan covers 2026-01 to 2029-12"),
        ("table", "refunds_v is not in the schema"),
    ],
)
def test_an_english_sentence_is_as_before(kind, reason):
    assert f"({reason})" in plain_answers.not_answerable(kind, reason, ENGLISH)


def test_a_reason_not_shown_is_not_shown_in_either_language():
    for question in (CHINESE, ENGLISH):
        sentence = plain_answers.not_answerable("field", "no 员工人数 field for 门店", question, reason_shown=False)
        assert "员工人数" not in sentence


RULE = "in the words and the language of the question"


@pytest.mark.parametrize("dialect", ["athena", "postgres", "redshift"])
def test_the_sql_writer_is_told_to_use_the_questions_words(dialect):
    assert RULE in " ".join(_build_system_prompt(dialect).split())


def test_the_ontop_writer_is_told_to_use_the_questions_words():
    assert RULE in " ".join(ontop_nl_to_sparql._SYSTEM_PROMPT.split())
