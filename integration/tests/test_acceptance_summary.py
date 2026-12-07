"""汇总和结果的格式与 COA 12 项的相同：两边各写一份，逐键比。

COA 的 ``summarize`` 把 12 项的标题写死在模块里，所以驱动有自己的一个；这里保证它不会走样。
COA 那边以后加了键，这里会红，提醒把 ``lpcoa_acceptance/evidence.py`` 跟上。
"""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import acceptance_fakes  # noqa: F401 - 把 integration/acceptance 放进 sys.path
import pytest

from lpcoa_acceptance import evidence, items

TITLES = {21: "first", 22: "second", 23: "third"}


def coa_cfg(directory: pathlib.Path) -> SimpleNamespace:
    return SimpleNamespace(run_id="r1", evidence_dir=directory, base_url="https://entry.example.internal:8443", login="keycloak", tls="ca", ns_language="en")


def run(directory: pathlib.Path) -> evidence.Run:
    return evidence.Run("r1", directory, "https://console.example.internal:8443")


def record(target, number: int, ok: bool = True) -> None:
    with evidence.Item(target, number, "a title", evidence.Masker([])) as it:
        it.check("one check", ok, {"seen": 1})
        it.highlight("fact", "value")
        it.observe("recorded", 3)


def test_the_item_recorder_is_coas_own_class():
    assert evidence.Item is evidence.COA.Item and evidence.Masker is evidence.COA.Masker
    assert (evidence.PASS, evidence.FAIL, evidence.NOT_RUN) == ("pass", "fail", "not-run")


def test_the_summary_has_every_key_coas_summary_has(tmp_path):
    theirs_dir, mine_dir = tmp_path / "coa", tmp_path / "lp"
    record(coa_cfg(theirs_dir), 2)
    record(run(mine_dir), 21)
    theirs = evidence.COA.summarize(coa_cfg(theirs_dir), [2, 3])
    mine = evidence.summarize(run(mine_dir), TITLES, [21, 22])
    assert set(theirs) <= set(mine), set(theirs) - set(mine)
    for their_row, my_row in zip(theirs["items"], mine["items"], strict=True):  # 一行有结果，一行没跑
        assert set(their_row) <= set(my_row), set(their_row) - set(my_row)
        assert their_row["status"] == my_row["status"] and their_row["outcome"] == my_row["outcome"]
    assert {type(theirs[key]) for key in ("ok", "not_run", "expected_items")} == {type(mine[key]) for key in ("ok", "not_run", "expected_items")}


def test_the_result_file_is_the_same_shape_as_coas(tmp_path):
    record(coa_cfg(tmp_path / "coa"), 2)
    record(run(tmp_path / "lp"), 21)
    theirs = json.loads((tmp_path / "coa" / "item02" / "result.json").read_text())
    mine = json.loads((tmp_path / "lp" / "item21" / "result.json").read_text())
    assert set(theirs) == set(mine) and set(theirs["target"]) == set(mine["target"])
    assert set(theirs["checks"][0]) == set(mine["checks"][0]) and set(theirs["attempts"][0]) == set(mine["attempts"][0])


def test_the_summary_adds_what_coas_driver_records_about_a_round(tmp_path):
    record(run(tmp_path), 21)
    extra = {"deployment": {"prefix": "coa3"}, "steps": [{"step": "identify", "status": "done"}], "left_behind": {}, "not a round key": 1}
    summary = evidence.summarize(run(tmp_path), TITLES, [21], extra)
    assert summary["deployment"] == {"prefix": "coa3"} and "not a round key" not in summary
    again = evidence.summarize(run(tmp_path), TITLES, [21])  # 之后重新生成：这一轮记下的还在
    assert again["steps"] == extra["steps"] and again["deployment"] == extra["deployment"]
    assert evidence.ROUND_KEYS == ("deployment", "steps", "left_behind")


def test_only_passes_everywhere_make_the_run_ok(tmp_path):
    record(run(tmp_path), 21)
    assert evidence.summarize(run(tmp_path), TITLES, [21])["ok"] is True
    missing = evidence.summarize(run(tmp_path), TITLES, [21, 22])
    assert missing["ok"] is False and missing["not_run"] == [22]
    assert missing["items"][1] == {"item": 22, "title": "second", "status": "not-run", "attempts": 0, "outcome": "not run",
                                   "reason": "no result for this item in the run directory", "seconds": None, "evidence": None}
    record(run(tmp_path), 23, ok=False)
    outside = evidence.summarize(run(tmp_path), TITLES, [21])  # 期望之外的结果没过，也算这一轮没过
    assert outside["ok"] is False and outside["results_outside_the_expected_items"] == [23]
    assert "not passing outside the expected items: item 23 (fail)" in evidence.verdict_line(outside)


def test_an_item_with_a_part_not_done_is_not_run_never_pass(tmp_path):
    with evidence.Item(run(tmp_path), 21, "t", evidence.Masker([])) as it:
        it.check("did this", True)
        it.incomplete("that part needs a browser")
    summary = evidence.summarize(run(tmp_path), TITLES, [21])
    assert summary["ok"] is False and summary["not_run"] == [21]
    with evidence.Item(run(tmp_path), 22, "t", evidence.Masker([])):
        pass  # 一条检查都没做
    assert evidence.summarize(run(tmp_path), TITLES, [22])["items"][0]["status"] == "not-run"


def test_seconds_and_evidence_of_the_latest_attempt(tmp_path):
    record(run(tmp_path), 21, ok=False)
    record(run(tmp_path), 21)
    row = evidence.summarize(run(tmp_path), TITLES, [21])["items"][0]
    assert row["attempts"] == 2 and row["evidence"] == "item21/attempt-02" and isinstance(row["seconds"], int)
    assert row["earlier_attempts"] == ["attempt 1: fail"] and [a["status"] for a in row["attempt_times"]] == ["fail", "pass"]
    assert row["highlights"] == {"fact": "value"} and row["recorded_not_judged"] == ["recorded"]


def test_item_numbers_do_not_collide_with_coas_twelve():
    assert not set(items.TITLES) & set(evidence.COA.ACCEPTANCE_ITEMS)
    assert sorted(items.TITLES) == list(range(21, 44)) and sorted(items.ROUND) == sorted(items.TITLES) == sorted(items.RUNNERS)
    assert items.ROUND[-3:] == [items.KILLSWITCH, items.LIMITS, items.BUILTIN_ADMIN] and set(items.ROUND[-3:-1]) == items.EXCLUSIVE


@pytest.mark.parametrize("secret", ["hunter2-very-secret", "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"])
def test_secrets_and_tokens_are_masked_in_results(tmp_path, secret):
    with evidence.Item(run(tmp_path), 21, "t", evidence.Masker(["hunter2-very-secret"])) as it:
        it.check("a check", True, {"value": secret})
        it.save_json("answer.json", {"body": f"it said {secret}"})
    written = "".join(path.read_text() for path in tmp_path.rglob("*") if path.is_file())
    assert secret not in written
