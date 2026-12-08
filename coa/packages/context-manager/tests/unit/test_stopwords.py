# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the per-language stop-word modules (tier1/stopwords)."""

from __future__ import annotations

import pytest
from coa_serve.tier1 import metric_resolver, stopwords
from coa_serve.tier1.metric_resolver import _RESIDUAL_STOP_WORDS
from coa_serve.tier1.stopwords import en, ja, ko, zh


@pytest.mark.unit
class TestMergedSet:
    def test_merge_is_the_union_of_all_language_modules(self):
        expected = frozenset(w for g in (*en.GROUPS, *ko.GROUPS, *ja.GROUPS, *zh.GROUPS) for w in g.split())
        assert expected == stopwords.RESIDUAL_STOP_WORDS

    def test_resolver_consumes_the_merged_set(self):
        assert _RESIDUAL_STOP_WORDS is stopwords.RESIDUAL_STOP_WORDS

    def test_every_language_contributes(self):
        assert "please" in stopwords.RESIDUAL_STOP_WORDS  # en
        assert "알려줘" in stopwords.RESIDUAL_STOP_WORDS  # ko
        assert "いくら" in stopwords.RESIDUAL_STOP_WORDS  # ja
        assert "是多少" in stopwords.RESIDUAL_STOP_WORDS  # zh

    def test_han_runs_split_into_chinese_entries_only(self):
        assert frozenset(w for g in zh.GROUPS for w in g.split()) == stopwords.HAN_SCAFFOLDING
        assert {"総", "数", "合計"}.isdisjoint(stopwords.HAN_SCAFFOLDING)

    def test_chinese_one_character_entries_are_the_reviewed_group(self):
        # The split may take a one-character entry after a longer one, so each
        # of them is a reviewed particle, the copula, 有, 请 or the unit 元.
        singles = {w for w in stopwords.HAN_SCAFFOLDING if len(w) == 1}
        assert singles == set(zh.GROUPS[0].split())

    @pytest.mark.parametrize("word", ["何台", "何件", "何名", "何社", "いくつ", "どれくらい", "どのくらい"])
    def test_japanese_quantity_questions_are_scaffolding(self, word):
        assert word in stopwords.RESIDUAL_STOP_WORDS

    def test_groups_are_nonempty(self):
        for group in stopwords.RESIDUAL_STOP_WORD_GROUPS:
            assert group.split(), "empty stop-word group"


@pytest.mark.unit
class TestCurationPolicy:
    """Qualifier-bearing words must NEVER be stop-listed, in any language.

    A wrongly added stop word makes the gate blind to a real constraint: a
    fixed metric then answers a question it cannot express, at confidence 1.0.
    These canaries encode the policy so a future addition trips a test, not a
    customer.
    """

    @pytest.mark.parametrize(
        "word",
        # Aggregate modifiers change WHICH aggregate is asked for; time words
        # are windows a fixed SQL template cannot express.
        ["average", "avg", "mean", "net", "gross", "cumulative", "today", "current", "now", "yesterday"],
    )
    def test_english_qualifier_words_are_absent(self, word):
        assert word not in stopwords.RESIDUAL_STOP_WORDS

    @pytest.mark.parametrize(
        "word",
        ["평균", "누적", "순", "오늘", "어제", "지난주", "지난달", "올해", "작년"],
    )
    def test_korean_qualifier_words_are_absent(self, word):
        assert word not in stopwords.RESIDUAL_STOP_WORDS

    @pytest.mark.parametrize(
        "word",
        # 平均/純 change which aggregate is asked for; the rest are time
        # windows. きのう also guards the hiragana DP decomposition: it must
        # fail decomposition and survive as residual, so it may never be
        # stop-listed.
        ["平均", "純", "今日", "昨日", "先月", "きのう"],
    )
    def test_japanese_qualifier_words_are_absent(self, word):
        assert word not in stopwords.RESIDUAL_STOP_WORDS

    @pytest.mark.parametrize(
        "word",
        # 平均/均值/净/累计/最大/最高/最低/同比/环比 change which aggregate is
        # asked for; the rest are time windows.
        [
            "平均",
            "均值",
            "平均值",
            "净",
            "累计",
            "最大",
            "最高",
            "最低",
            "同比",
            "环比",
            "今天",
            "昨天",
            "本月",
            "上个月",
            "上月",
            "今年",
            "去年",
            "当前",
            "目前",
            "现在",
            "最近",
        ],
    )
    def test_chinese_qualifier_words_are_absent(self, word):
        assert word not in stopwords.RESIDUAL_STOP_WORDS
        assert not metric_resolver._is_stop_scaffolding(word)

    @pytest.mark.parametrize("run", sorted(ja.SAFE_PARTICLE_RUNS))
    def test_safe_particle_run_is_a_pair_of_listed_particles(self, run):
        # Every entry is two hiragana scalars, each a listed stop word, and the
        # pair itself is not a stop word (else the entry would be redundant).
        assert len(run) == 2
        assert all("\u3041" <= char <= "\u3096" for char in run)
        assert all(char in stopwords.RESIDUAL_STOP_WORDS for char in run)
        assert run not in stopwords.RESIDUAL_STOP_WORDS

    def test_safe_particle_runs_exclude_content_words(self):
        assert {"ごご", "もも", "かが", "もの", "ので", "とも"}.isdisjoint(ja.SAFE_PARTICLE_RUNS)

    def test_resolver_consumes_the_merged_safe_particle_runs(self):
        assert stopwords.SAFE_PARTICLE_RUNS is metric_resolver.SAFE_PARTICLE_RUNS
        assert ja.SAFE_PARTICLE_RUNS <= stopwords.SAFE_PARTICLE_RUNS
