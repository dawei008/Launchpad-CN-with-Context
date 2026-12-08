# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tier-1 residual gate on Chinese questions.

Chinese has no word spaces and no second script for its grammar, so a question
such as 「月度收入是多少？」 leaves 「是多少」 behind as one Han run after the
metric's span is blanked. Without Chinese scaffolding that run was a qualifier,
and the most common way to ask for a metric in Chinese fell through to Tier 2,
where the model wrote its own SQL instead of the metric's.

The other half matters as much: a Han run that holds a real qualifier (a place,
a time window, an aggregate modifier, a grouping) must survive whole and still
send the question to Tier 2.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.metric_resolver import MetricResolver, _is_stop_scaffolding

_SEED = [
    {
        "metric_id": "m-paid-revenue",
        "name": "paid_revenue",
        "display_name": "已付款收入",
        "description": "已付款订单的金额合计",
        "sql_template": "SELECT SUM(amount) FROM orders WHERE status = 'paid'",
        "dimensions": [],
        "synonyms": ["已付款收入", "月度收入"],
        "namespace": "sales",
        "data_source_id": "ds-orders",
        "columns": ["paid_revenue"],
    }
]


def _match(query: str):
    return MetricResolver(seed=_SEED).exact_name_synonym_match(query, "sales")


@pytest.mark.unit
class TestChineseQuestionsResolveAtTier1:
    @pytest.mark.parametrize(
        "query",
        [
            "月度收入是多少？",
            "已付款收入是多少？",
            "月度收入是多少",
            "月度收入是多少呢？",
            "月度收入有多少",
            "月度收入多少",
            "月度收入一共是多少？",
            "月度收入总共有多少",
            "月度收入的总额是多少",
            "月度收入合计是多少元",
            "请问月度收入是多少？",
            "请问一下月度收入是多少",
            "你好，月度收入是多少？谢谢",
            "帮我查一下月度收入",
            "帮我查询月度收入",
            "告诉我月度收入",
            "查询月度收入",
            "我想知道月度收入是多少",
            "我们的月度收入是多少",
            "月度收入是什么？",
            "月度收入",
        ],
    )
    async def test_scaffolding_only_question_has_no_residual(self, query):
        result = _match(query)

        assert result.found, f"expected a Tier-1 hit for {query!r}"
        assert result.residual == "", f"unexpected residual for {query!r}: {result.residual!r}"


@pytest.mark.unit
class TestChineseQualifiersStillGate:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            # A filter the metric's fixed SQL cannot apply.
            ("北京的月度收入是多少", "北京的"),
            ("华东地区月度收入是多少", "华东地区"),
            # Time windows (a fixed template has none).
            ("上个月的月度收入是多少", "上个月的"),
            ("今天的月度收入是多少", "今天的"),
            ("去年月度收入是多少", "去年"),
            ("本月月度收入", "本月"),
            ("当前月度收入是多少", "当前"),
            ("目前月度收入有多少", "目前"),
            ("现在的月度收入是多少", "现在的"),
            # Aggregate modifiers change which aggregate is asked for.
            ("月度收入的平均值是多少", "的平均值是多少"),
            ("月度收入的最大值", "的最大值"),
            ("累计月度收入是多少", "累计"),
            ("月度收入同比是多少", "同比是多少"),
            # A grouping fused with scaffolding in one run survives whole.
            ("月度收入按地区是多少", "按地区是多少"),
            ("按月的月度收入是多少", "按月的"),
        ],
    )
    async def test_qualifier_survives_as_residual(self, query, expected):
        result = _match(query)

        assert result.found
        assert result.residual == expected, f"{query!r} must leave {expected!r} as residual"

    @pytest.mark.parametrize("run", ["有的", "是的", "了吗的", "的是"])
    def test_two_one_character_pieces_in_a_row_prove_nothing(self, run):
        """有的 ("some") is a determiner built from two listed particles.

        A run of one-character pieces in a row is never decomposed, so such
        words trip the gate unless they are listed whole (的是 is not).
        """
        assert not _is_stop_scaffolding(run)

    def test_oversized_han_run_is_not_decomposed(self):
        from coa_serve.tier1.metric_resolver import _MAX_SCAFFOLDING_RUN

        piece = "是多少"
        assert _is_stop_scaffolding(piece), "precondition: the piece alone is scaffolding"
        run = piece * (_MAX_SCAFFOLDING_RUN // len(piece) + 1)
        assert not _is_stop_scaffolding(run)
