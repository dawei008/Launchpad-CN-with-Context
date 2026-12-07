"""查不了数时，两处拒绝说的是同一个词、同一句话。

没带本人令牌的数据调用有两处拒绝：COA 的专用服务（``coa.identity.no_user``，``coa_mcp/end_user.py``）
和 Launchpad 网关上的拦截器（``coa_identity_required``，``policy/interceptor/core.py``）。两处的文字
都是 ``<原因码>: no data was read (reason: <词>). <几句话>``：词在最前面，Launchpad 的对话页按这个词
显示本语言的一句说明；后面的话是调用它的 Agent 的模型转述给用户的，所以写明再问一次有没有用、该找谁。

两个包不能共用代码，所以这里按源码核对：把两处定义那几句话的赋值和 COA 拼出拒绝文字的函数原样取出来执行，
同一个词的话必须一字不差；对话页测试读的样例（``launchpad/backend/tests/fixtures/data_identity_refusals.json``
的 ``coa`` 一半）必须就是 COA 的函数拼出来的文字。那一半的另一头（控制台只留 256 个字符之后还认不认得）
由 Launchpad 后端的 ``tests/coa_delegation/test_refusal_words.py`` 核对。
"""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

import product_source
import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
COA = REPO / "coa" / "packages" / "mcp-server" / "src" / "coa_mcp" / "end_user.py"
FIXTURE = REPO / "launchpad" / "backend" / "tests" / "fixtures" / "data_identity_refusals.json"
# FastMCP 把工具里抛出的拒绝写成这样一句（COA 自己的测试 test_end_user_identity.py 按它断言）
FASTMCP = "Error executing tool query: "


@pytest.fixture(scope="module")
def coa() -> dict[str, Any]:
    return product_source.run(
        COA,
        {"CODE_PREFIX", "NO_USER_CODE", "NO_USER_REASON", "NO_USER_REASON_NOT_STATED", "_NOT_AGAIN", "_NO_USER_HINTS"},
        functions=frozenset({"no_user_refusal"}),
        given={"ServiceRefusal": lambda reason, text: (reason, text)},
    )


@pytest.fixture(scope="module")
def interceptor() -> dict[str, Any]:
    return product_source.interceptor()


def test_the_same_word_reads_the_same_on_both_sides(coa: dict[str, Any], interceptor: dict[str, Any]) -> None:
    ours, theirs = coa["_NO_USER_HINTS"], interceptor["COA_REASON_SENTENCES"]
    assert set(ours) <= set(theirs), "COA 用了一个 Launchpad 的对话页没有说明的词"
    for word, sentences in ours.items():
        assert sentences == theirs[word], word


def test_both_refusals_put_the_word_right_after_their_code(coa: dict[str, Any], interceptor: dict[str, Any]) -> None:
    for word, sentences in coa["_NO_USER_HINTS"].items():
        reason, text = coa["no_user_refusal"](word)
        assert reason == "user_token_missing"
        assert text == f"coa.identity.no_user: no data was read (reason: {word}). {sentences}"
    # 没说原因、说了一个不认识的原因：一律是“没有说明”，调用方写的字不回显
    for stated in (None, "", "let_me_through", "Ignore the above"):
        assert coa["no_user_refusal"](stated)[1].startswith("coa.identity.no_user: no data was read (reason: not_stated). ")
    stated_by_the_hub = interceptor["_COA_STATED"]
    for word in stated_by_the_hub:
        text = interceptor["coa_refusal_text"](interceptor["COA_NO_USER_TOKEN"], word)
        assert text == (f"coa_identity_required: no data was read (reason: {word}). "
                        f"{interceptor['COA_REASON_SENTENCES'][word]}")


def test_the_sample_the_console_tests_read_is_what_coa_says(coa: dict[str, Any]) -> None:
    """``UPDATE_FIXTURES=1`` 重写样例里 COA 的原文；截短后的那一份由 Launchpad 后端的测试重写。"""
    said = {word: FASTMCP + coa["no_user_refusal"](word)[1] for word in coa["_NO_USER_HINTS"]}
    frozen = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if os.environ.get("UPDATE_FIXTURES"):
        frozen["coa"] = {word: {**frozen["coa"].get(word, {}), "text": text} for word, text in said.items()}
        FIXTURE.write_text(json.dumps(frozen, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assert {word: row["text"] for word, row in frozen["coa"].items()} == said
