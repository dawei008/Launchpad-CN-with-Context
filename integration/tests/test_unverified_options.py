"""“添加数据源”表单上标着“未验证”的选项，和手册说的是同一张表。

表是 ``launchpad/frontend/src/coa/unverified-options.json``，只有这一处定义：表单按它在选项的名字后面加“（未验证）”
（``src/coa/utils/unverified-options.ts``，页面的测试在 ``ConnectSource*.test.tsx``），这里按它核对手册。
一个选项在真实的实例上验过之后，去掉标记就是删掉表里的那一项；这里的测试随即指出手册里要一起删的那句话。

手册的正文不写“未验证”三个字（``test_deployment_guide.py`` 的用词检查），所以手册里的说法是下面的 ``MARK``。
"""

from __future__ import annotations

import json
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[2]
TABLE = REPO / "launchpad" / "frontend" / "src" / "coa" / "unverified-options.json"
FORM = REPO / "launchpad" / "frontend" / "src" / "coa" / "pages" / "ConnectSource.tsx"
FAQ = REPO / "docs" / "deployment-guide" / "faq.md"

#: 手册里说一个引擎没有验证过的那句话。
MARK = "没有在真实的实例上验证过"
ENGINE_ID = "jdbc.engine."

OPTIONS: list[dict[str, str]] = json.loads(TABLE.read_text(encoding="utf-8"))["options"]


def engine_rows() -> dict[str, str]:
    """手册“怎么准备一个 JDBC 数据源”一节里各引擎的那张表：第一栏 → 整行。"""
    section = FAQ.read_text(encoding="utf-8").split("### 怎么准备一个 JDBC 数据源", 1)[1].split("\n### ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| ") and not line.startswith(("| 引擎", "|---"))]
    assert rows, "手册里各引擎要授什么权限的那张表不见了"
    return {row.split("|")[1].strip(): row for row in rows}


def test_the_table_is_well_formed() -> None:
    ids = [option["id"] for option in OPTIONS]
    assert len(ids) == len(set(ids)), ids
    for option in OPTIONS:
        assert set(option) <= {"id", "guide"}, option
        assert re.fullmatch(r"[a-z]+(\.[A-Za-z]+)+", option["id"]), option


def test_every_entry_is_an_option_the_form_has() -> None:
    """表里的一项要是表单上真有的选项：引擎在引擎清单里，别的栏在表单里按这个名字问过表。"""
    form = FORM.read_text(encoding="utf-8")
    offered = set(re.findall(r'\{ value: "([A-Z]+)", label: "[^"]+" \}', form.split("const ENGINE_OPTIONS", 1)[1].split("];", 1)[0]))
    assert offered, "没有从表单里读出引擎清单"
    for option in OPTIONS:
        if option["id"].startswith(ENGINE_ID):
            assert option["id"][len(ENGINE_ID) :] in offered, f"{option['id']} 不是表单上的引擎：{sorted(offered)}"
        else:
            assert f'"{option["id"]}"' in form, f"表单里没有哪一栏用 {option['id']} 这个名字问过这张表"


def test_the_guide_marks_the_engines_the_table_lists_and_no_other() -> None:
    rows = engine_rows()
    listed = [option for option in OPTIONS if option["id"].startswith(ENGINE_ID)]
    for option in listed:
        assert "guide" in option, f"{option['id']} 要写明手册里怎么叫它（guide）"
        named = [cell for cell in rows if option["guide"] in cell]
        assert len(named) == 1, f"手册的引擎表里没有（或不止一行）{option['guide']}：{sorted(rows)}"
    names = [option["guide"] for option in listed]
    for cell, row in rows.items():
        unverified = any(name in cell for name in names)
        assert (MARK in row) == unverified, (
            f"手册里 {cell} 一行{'要写上' if unverified else '要删掉'}“{MARK}”：表（{TABLE.relative_to(REPO)}）"
            f"{'列着' if unverified else '没有列'}这个引擎"
        )
