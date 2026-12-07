"""各版本的一次性步骤清单：文件的写法、哪些版本要过、仓库里现有的清单。"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

import pytest
from lpcoa_deploy import conditions

REPO = pathlib.Path(__file__).resolve().parents[3]
CONFIRM = {"id": "a", "gate": "coa", "kind": "confirm", "title": "t", "why": "w", "how": "h"}
CHECK = {"id": "b", "gate": "start", "kind": "check", "title": "t", "why": "w", "run": ["integration/deploy/lpcoa-preflight", "post", "4b", "--env-file", "{env_file}"]}


def _repo(tmp_path: pathlib.Path, **files: Any) -> pathlib.Path:
    directory = tmp_path / conditions.DIRECTORY
    directory.mkdir(parents=True)
    for version, items in files.items():
        name = version.replace("_", ".")
        (directory / f"{name}.json").write_text(json.dumps({"version": name, "items": items}), encoding="utf-8")
    return tmp_path


def test_a_list_parses_into_items_with_their_keys() -> None:
    items = conditions.parse("1.0.9", {"version": "1.0.9", "items": [CONFIRM, CHECK]}, source="x")
    assert [(item.key, item.gate, item.kind) for item in items] == [("1.0.9:a", "coa", "confirm"), ("1.0.9:b", "start", "check")]
    assert conditions.fill(items[1].run, {"env_file": "/w/e.env"})[-1] == "/w/e.env"


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"gate": "middle"}, "gate"),
        ({"kind": "auto"}, "kind"),
        ({"id": "Has Space"}, "id"),
        ({"title": ""}, "title"),
        ({"why": None}, "why"),
        ({"how": ""}, "how"),
        ({"run": ["x"]}, "confirm 不带 run"),
        ({"surprise": 1}, "只能有"),
    ],
)
def test_a_badly_written_confirm_item_is_refused(change: dict, said: str) -> None:
    with pytest.raises(conditions.ConditionError, match=said):
        conditions.parse("1.0.9", {"version": "1.0.9", "items": [{**CONFIRM, **change}]}, source="x")


@pytest.mark.parametrize(
    ("run", "said"),
    [
        ([], "run"),
        (["/usr/bin/aws", "s3", "rm"], "相对路径"),
        (["../outside.sh"], "相对路径"),
        (["tools/x.py", "{password}"], "占位符"),
        ("tools/x.py", "run"),
    ],
)
def test_a_check_must_be_a_command_of_this_repository(run: Any, said: str) -> None:
    with pytest.raises(conditions.ConditionError, match=said):
        conditions.parse("1.0.9", {"version": "1.0.9", "items": [{**CHECK, "run": run}]}, source="x")


def test_the_file_must_be_for_its_own_version_and_ids_must_not_repeat() -> None:
    with pytest.raises(conditions.ConditionError, match="文件名说的是"):
        conditions.parse("1.0.9", {"version": "1.0.8", "items": []}, source="x")
    with pytest.raises(conditions.ConditionError, match="重复"):
        conditions.parse("1.0.9", {"version": "1.0.9", "items": [CONFIRM, CONFIRM]}, source="x")
    with pytest.raises(conditions.ConditionError, match="items"):
        conditions.parse("1.0.9", {"version": "1.0.9"}, source="x")


def test_an_upgrade_across_versions_takes_every_list_in_between(tmp_path: pathlib.Path) -> None:
    repo = _repo(tmp_path, **{"1_0_9": [CONFIRM], "1_0_10": [], "1_0_11": [CHECK], "1_0_12": [CONFIRM]})
    assert conditions.versions_between(repo, "1.0.8", "1.0.11") == ["1.0.9", "1.0.10", "1.0.11"]
    assert [item.key for item in conditions.collect(repo, "1.0.8", "1.0.11")] == ["1.0.9:a", "1.0.11:b"]
    assert conditions.versions_between(repo, "1.0.10", "1.0.11") == ["1.0.11"]
    # 同一个版本再做一遍：没有清单要过
    assert conditions.collect(repo, "1.0.11", "1.0.11") == []
    # 版本号按数字比，不按文字比
    repo = _repo(tmp_path / "other", **{"1_0_9": [], "1_0_10": [CONFIRM]})
    assert conditions.versions_between(repo, "1.0.9", "1.0.10") == ["1.0.10"]


def test_the_versions_in_between_are_the_ones_the_directory_carries(tmp_path: pathlib.Path) -> None:
    """中间的版本以目录里有的文件为准：没有下限，也不猜哪些版本号发布过。"""
    repo = _repo(tmp_path, **{"1_0_8": [CONFIRM], "1_0_9": [CHECK], "1_0_11": [CONFIRM]})
    # 中间没有文件的版本号（没发布过的）不要求有
    assert conditions.versions_between(repo, "1.0.9", "1.0.11") == ["1.0.11"]
    assert conditions.versions_between(repo, "1.0.8", "1.0.11") == ["1.0.9", "1.0.11"]
    # 现在部署的版本和比它旧的版本的清单不读，留在目录里也一样
    assert [item.key for item in conditions.collect(repo, "1.0.9", "1.0.11")] == ["1.0.11:a"]
    # 版本号多早都一样：带着文件就过，目标没有文件就停
    early = _repo(tmp_path / "early", **{"0_9_1": [], "0_9_2": [CONFIRM]})
    assert [item.key for item in conditions.collect(early, "0.9.1", "0.9.2")] == ["0.9.2:a"]
    with pytest.raises(conditions.ConditionError, match="没有 integration/deploy/upgrades/0.9.3.json"):
        conditions.collect(early, "0.9.2", "0.9.3")


def test_the_target_version_must_have_a_list_even_an_empty_one(tmp_path: pathlib.Path) -> None:
    repo = _repo(tmp_path, **{"1_0_8": []})
    assert conditions.versions_between(repo, "1.0.8", "1.0.9") == ["1.0.9"]  # 没有文件也点到它：读的时候说清楚
    with pytest.raises(conditions.ConditionError, match="没有 integration/deploy/upgrades/1.0.9.json"):
        conditions.collect(repo, "1.0.8", "1.0.9")
    # 中间隔着有文件的版本、唯独目标没有：一样
    with pytest.raises(conditions.ConditionError, match="没有 integration/deploy/upgrades/1.0.11.json"):
        conditions.collect(_repo(tmp_path / "gap", **{"1_0_9": [], "1_0_10": []}), "1.0.8", "1.0.11")


def test_a_checkout_that_carries_no_list_at_all_says_there_is_nothing_to_upgrade_from(tmp_path: pathlib.Path) -> None:
    """一份清单也不带的检出带的是第一个版本：没有更早的版本可以升上来。对着这样的检出，命令说的是“没有可以升上来的版本”，
    不是叫操作者去建一份空清单——那句话是说给忘了建文件的发版的人听的，带着别的版本的清单时照旧。"""
    for repo in (_repo(tmp_path / "empty-directory"), tmp_path / "no-directory"):
        with pytest.raises(conditions.ConditionError) as refusal:
            conditions.collect(repo, "0.9.0", "1.0.8")
        said = str(refusal.value)
        assert "一份升级清单也没有" in said and "没有更早的版本可以升到 1.0.8" in said and "lpcoa-deploy up" in said, said
        assert "建一份" not in said and "没有人写下来过" not in said, said
    # 带着别的版本的清单、唯独缺目标版本的：发版时漏了，照旧
    with pytest.raises(conditions.ConditionError, match="没有人写下来过"):
        conditions.collect(_repo(tmp_path / "one-missing", **{"1_0_8": []}), "1.0.8", "1.0.9")
    # 不是清单的文件不算“带着清单”
    other = _repo(tmp_path / "readme-only")
    (other / conditions.DIRECTORY / "README.md").write_text("x", encoding="utf-8")
    (other / conditions.DIRECTORY / "notes.json").write_text("{}", encoding="utf-8")
    with pytest.raises(conditions.ConditionError, match="一份升级清单也没有"):
        conditions.load_version(other, "1.0.8")


def test_going_back_is_not_an_upgrade(tmp_path: pathlib.Path) -> None:
    with pytest.raises(conditions.ConditionError, match="不做回退"):
        conditions.collect(_repo(tmp_path), "1.0.9", "1.0.8")


# ---- 这个检出带着的清单 ------------------------------------------------------------------
#
# 检出可以一份清单也不带（第一个版本没有更早的版本可以升上来），所以这里的核对都以"检出里有哪些文件"为准。


def _files() -> list[pathlib.Path]:
    return sorted((REPO / conditions.DIRECTORY).glob("*.json"))


def test_every_list_in_the_repository_is_well_formed() -> None:
    for path in _files():
        items = conditions.load_version(REPO, path.stem)
        for item in items:
            if item.kind == "check":
                assert (REPO / item.run[0]).is_file(), f"{path.name} {item.id}：{item.run[0]} 不在仓库里"


#: 条目里叫人改参数库里的部署输入的写法。
_CHANGES_INPUTS = re.compile(r"inputs\s+(set|remove|import)\b")


def test_only_the_start_gate_asks_the_operator_to_change_the_inputs() -> None:
    """升级用的输入在开始关口通过时定下来，之后再变，命令停在读输入那一步。所以要人改输入的条目只能在开始关口：
    放在后面三个关口，照着做的人一定会撞上那个拒绝。"""
    for path in _files():
        for item in conditions.load_version(REPO, path.stem):
            asks = _CHANGES_INPUTS.search(" ".join((item.title, item.why, item.how or "")))
            assert item.gate == "start" or not asks, f"{path.name} {item.id}：{item.gate} 关口的条目要人改部署输入（{asks.group(0)}）"
    assert _CHANGES_INPUTS.search("lpcoa-deploy inputs set --coa-prefix") and not _CHANGES_INPUTS.search("inputs show 里有这一项")


def test_the_version_being_released_has_its_list() -> None:
    """VERSION 到了检出里最早的那份清单的版本或更新，它的清单文件就必须在：发版的人改版本号时会被这里拦住。

    一个清单也没带的检出带的是第一个版本，这一条对它不适用；版本号比检出里最早的那份清单还早的也不适用。
    """
    version = conditions.version_tuple((REPO / "VERSION").read_text(encoding="utf-8").strip())
    carried = [conditions.version_tuple(path.stem) for path in _files()]
    if not carried or version < min(carried):
        return
    conditions.load_version(REPO, (REPO / "VERSION").read_text(encoding="utf-8").strip())


def test_the_readme_names_the_gates_and_kinds_the_code_knows() -> None:
    text = (REPO / conditions.DIRECTORY / "README.md").read_text(encoding="utf-8")
    for word in (*conditions.GATES, *conditions.KINDS):
        assert f"`{word}`" in text, word
    for word in conditions.PLACEHOLDERS:
        assert f"`{{{word}}}`" in text, word


def test_the_id_of_the_diff_review_cannot_be_taken_by_a_version_list() -> None:
    with pytest.raises(conditions.ConditionError, match="留用"):
        conditions.parse("1.0.9", {"version": "1.0.9", "items": [{**CONFIRM, "id": conditions.DIFF_READ}]}, source="x")
    item = conditions.diff_read("1.0.9", "/w/logs/coa-diff.log")
    assert (item.key, item.gate, item.kind) == (f"1.0.9:{conditions.DIFF_READ}", "coa", "confirm") and "/w/logs/coa-diff.log" in item.how
