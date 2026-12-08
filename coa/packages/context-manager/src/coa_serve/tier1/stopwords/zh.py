# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Chinese (simplified) question scaffolding for the Tier-1 residual gate.

Chinese writes its grammar in the same script as its content, so the
script-run segmentation (``iter_word_tokens``) yields one Han run for
everything between the metric's span and the next punctuation: 「月度收入是多少？」
leaves ``是多少`` as one token. Each entry below is a whole token on its own,
and ``metric_resolver._is_stop_scaffolding`` also accepts a Han run that splits
entirely into these entries (``请问一下``, ``是多少元``). A run with anything
else in it survives whole as residual: 「北京的」, 「按地区是多少」.

The split never takes two one-character entries in a row, because that shape
also spells words that are qualifiers (有的 means "some"). A grammatical pair
must be listed whole (none is today). One-character entries are particles, the
copula, 有, 请 and the unit 元 only, all in the first group.

Deliberately absent, per the package curation policy: aggregate modifiers
(平均, 均值, 净, 累计, 最大, 最高, 最低, 同比, 环比 change WHICH aggregate is
asked for) and time words (今天, 昨天, 本月, 上个月, 今年, 去年, 当前, 目前,
现在 are windows a fixed SQL template cannot express). Neither may ever be
added here. 合计/总计/总额/总数/一共/总共 are safe for the same reason
"total" is: they restate the aggregate the metric's SQL already computes.
"""

from __future__ import annotations

GROUPS: tuple[str, ...] = (
    # The one-character entries: particles, the copula, 有, 请, and the unit 元.
    "是 的 呢 吗 啊 呀 吧 了 有 请 元",
    # Question words and the copula forms that carry them.
    "多少 是多少 有多少 多少个 几个 有几个 是几个 什么 是什么 多大 是多大",
    # Request verbs and polite padding.
    "请问 一下 查询 查一下 查下 帮我 帮忙 给我 告诉我 看看 看一下 显示 列出 计算 算一下"
    " 我想知道 想知道 知道 我想 我们 我们的 我的 你好 您好 谢谢 多谢 麻烦 麻烦你",
    # Aggregate restaters and units.
    "合计 总计 总额 总数 一共 总共 数量 数值 金额 人民币 美元 百分比",
)
