"""Evidence rules: attempts are kept, the summary is about the expected items (no browser)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.evidence import Item, Masker, summarize


def _cfg(tmp_path):
    return SimpleNamespace(
        run_id="t", evidence_dir=tmp_path / "t", base_url="https://x", login="keycloak", tls="ca", ns_language="en"
    )


def _run(cfg, number, ok, boom=False):
    with Item(cfg, number, f"item {number}", Masker([])) as it:
        it.check("first", ok, "detail")
        it.observe("page text", "One or more systems degraded")
        it.highlight("Tier 1 hit", "no")
        if boom:
            raise ValueError("broke")
    return it


def test_a_rerun_keeps_the_failed_attempt(tmp_path):
    cfg = _cfg(tmp_path)
    first = _run(cfg, 3, ok=False, boom=True)
    second = _run(cfg, 3, ok=True)
    base = cfg.evidence_dir / "item03"
    result = json.loads((base / "result.json").read_text())
    assert result["status"] == "pass" and result["attempt"] == 2
    assert [(a["attempt"], a["status"]) for a in result["attempts"]] == [(1, "fail"), (2, "pass")]
    assert result["attempts"][0]["failed_checks"] == ["first"]
    # each attempt has its own directory; the failed attempt's error text is not beside the passing result
    assert (first.dir / "error.txt").exists() and first.dir.name == "attempt-01"
    assert not (second.dir / "error.txt").exists() and not (base / "error.txt").exists()
    assert json.loads((first.dir / "result.json").read_text())["status"] == "fail"


def test_observations_are_listed_as_recorded_not_judged(tmp_path):
    cfg = _cfg(tmp_path)
    _run(cfg, 9, ok=True)
    result = json.loads((cfg.evidence_dir / "item09" / "result.json").read_text())
    assert result["recorded_not_judged"] == ["page text"]
    assert result["highlights"] == {"Tier 1 hit": "no"}


def test_summary_lists_all_twelve_and_is_not_ok_with_items_missing(tmp_path):
    cfg = _cfg(tmp_path)
    for n in (2, 3, 4):
        _run(cfg, n, ok=True)
    s = summarize(cfg)
    assert [r["item"] for r in s["items"]] == list(range(1, 13))
    assert s["not_run"] == [1, 5, 6, 7, 8, 9, 10, 11, 12] and s["ok"] is False
    assert all(r["outcome"] == "not run" for r in s["items"] if r["item"] in s["not_run"])


def test_summary_of_a_named_subset(tmp_path):
    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=False)
    _run(cfg, 2, ok=True)
    _run(cfg, 3, ok=True)
    s = summarize(cfg, [2, 3])
    assert s["ok"] is True and s["expected_items"] == [2, 3]
    row = s["items"][0]
    assert row["outcome"] == "pass on attempt 2 of 2" and row["earlier_attempts"] == ["attempt 1: fail"]
    assert row["highlights"] == {"Tier 1 hit": "no"} and row["recorded_not_judged"] == ["page text"]
    assert summarize(cfg, [2, 3, 4])["ok"] is False  # an expected item with no result


def test_a_result_without_attempts_counts_as_attempt_one(tmp_path):
    cfg = _cfg(tmp_path)
    base = cfg.evidence_dir / "item05"
    base.mkdir(parents=True)
    stored = {"item": 5, "title": "x", "status": "fail", "reason": "r", "checks": [{"name": "c", "status": "fail"}]}
    (base / "result.json").write_text(json.dumps(stored))
    _run(cfg, 5, ok=True)
    result = json.loads((base / "result.json").read_text())
    assert [(a["attempt"], a["status"]) for a in result["attempts"]] == [(1, "fail"), (2, "pass")]


def test_an_attempt_that_dies_is_on_record(tmp_path):
    """A pass, then a rerun killed inside the item: the summary must not still say "pass"."""
    cfg = _cfg(tmp_path)
    _run(cfg, 4, ok=True)
    killed = Item(cfg, 4, "item 4", Masker([]))  # entered, never left: the process was killed
    killed.check("first", True)
    result = json.loads((cfg.evidence_dir / "item04" / "result.json").read_text())
    assert result["status"] == "started" and result["attempt"] == 2
    assert [(a["attempt"], a["status"]) for a in result["attempts"]] == [(1, "pass"), (2, "started")]
    s = summarize(cfg, [4])
    row = s["items"][0]
    assert s["ok"] is False and row["status"] == "started"
    assert row["outcome"] == "attempt 2 of 2 started and did not finish"
    assert row["earlier_attempts"] == ["attempt 1: pass"]
    # a third attempt that finishes takes over, and the killed one stays in the history
    _run(cfg, 4, ok=True)
    s = summarize(cfg, [4])
    assert s["ok"] is True and s["items"][0]["outcome"] == "pass on attempt 3 of 3"
    assert s["items"][0]["earlier_attempts"] == ["attempt 1: pass", "attempt 2: started"]


def test_summary_carries_each_attempts_times(tmp_path):
    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=False)
    _run(cfg, 2, ok=True)
    times = summarize(cfg, [2])["items"][0]["attempt_times"]
    assert [(t["attempt"], t["status"]) for t in times] == [(1, "fail"), (2, "pass")]
    assert all(t["started"] and t["finished"] for t in times)


def test_a_stand_alone_item_regenerates_the_summary(tmp_path):
    """run.py writes the summary before items 10 and 1 run from their own scripts, so it says
    "expected but not run: [1, 10]" until each stand-alone item refreshes it."""
    from lib.evidence import refresh_summary

    cfg = _cfg(tmp_path)
    for n in (2, 3):
        _run(cfg, n, ok=True)
    first = summarize(cfg, [1, 2, 3, 10])
    assert first["not_run"] == [1, 10] and first["ok"] is False
    other = SimpleNamespace(
        run_id="t", evidence_dir=cfg.evidence_dir, base_url="aws cn-northwest-1 coa-dev", login="n/a", tls="n/a",
        ns_language="n/a",
    )  # fmt: skip
    _run(other, 10, ok=True)
    after = refresh_summary(other)
    on_disk = json.loads((cfg.evidence_dir / "summary.json").read_text())
    assert after == on_disk
    assert on_disk["not_run"] == [1] and on_disk["expected_items"] == [1, 2, 3, 10]  # expectation kept
    assert on_disk["base_url"] == "https://x"  # the deployment's address, not the item's target note
    _run(other, 1, ok=True)
    assert refresh_summary(other)["ok"] is True


def test_refresh_without_an_earlier_summary_is_about_all_twelve(tmp_path):
    from lib.evidence import refresh_summary

    cfg = _cfg(tmp_path)
    _run(cfg, 10, ok=True)
    out = refresh_summary(cfg)
    assert out["expected_items"] == list(range(1, 13)) and out["ok"] is False


def test_a_failing_result_outside_a_named_subset_makes_the_run_not_ok(tmp_path):
    """An earlier summary was about items 2 and 3; item 10 then fails from its own script.
    The regenerated summary must not say ok, and must name item 10."""
    from lib.evidence import refresh_summary, verdict_line

    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=True)
    _run(cfg, 3, ok=True)
    assert summarize(cfg, [2, 3])["ok"] is True
    _run(cfg, 10, ok=False)
    out = refresh_summary(cfg)
    assert out["expected_items"] == [2, 3] and out["ok"] is False
    assert [(o["item"], o["status"]) for o in out["not_passing_outside_the_expected_items"]] == [(10, "fail")]
    line = verdict_line(out)
    assert line.startswith("RUN NOT OK") and "item 10 (fail)" in line
    # a passing result outside the subset does not count against it; an unfinished one does
    _run(cfg, 10, ok=True)
    assert refresh_summary(cfg)["ok"] is True
    Item(cfg, 11, "item 11", Masker([]))  # started, never finished
    out = summarize(cfg, [2, 3])
    assert out["ok"] is False and "item 11 (started)" in verdict_line(out)


def test_verdict_line_names_what_stands_against_the_run(tmp_path):
    from lib.evidence import verdict_line

    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=True)
    _run(cfg, 3, ok=False)
    line = verdict_line(summarize(cfg, [2, 3, 4]))
    assert "expected items not passing: [3]" in line and "expected but not run: [4]" in line
    assert summarize(cfg, [2])["ok"] is False  # item 3 failed, outside the subset: it counts
    Path(cfg.evidence_dir / "item03" / "result.json").unlink()
    assert verdict_line(summarize(cfg, [2])) == "ALL EXPECTED ITEMS PASS (expected: [2])"


def test_an_unreadable_result_outside_the_subset_counts(tmp_path):
    from lib.evidence import verdict_line

    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=True)
    broken = cfg.evidence_dir / "item10"
    broken.mkdir(parents=True)
    (broken / "result.json").write_text("{ not json", encoding="utf-8")
    out = summarize(cfg, [2])
    assert out["ok"] is False
    assert out["not_passing_outside_the_expected_items"] == [
        {"item": 10, "status": "unreadable", "reason": "result.json could not be read"}
    ]
    assert "item 10 (unreadable)" in verdict_line(out)


def test_summary_says_how_long_each_item_took_and_where_its_evidence_is(tmp_path):
    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=False)
    _run(cfg, 2, ok=True)
    result = cfg.evidence_dir / "item02" / "result.json"
    recorded = json.loads(result.read_text())
    recorded["attempts"][-1].update(started="2026-11-30T10:00:00Z", finished="2026-11-30T10:02:05Z")
    result.write_text(json.dumps(recorded))

    s = summarize(cfg, [2, 3])

    two, three = s["items"]
    assert two["seconds"] == 125 and two["evidence"] == "item02/attempt-02"
    assert (cfg.evidence_dir / two["evidence"] / "result.json").is_file()
    assert three["seconds"] is None and three["evidence"] is None
    assert s["evidence_dir"] == str(cfg.evidence_dir)


def test_an_item_whose_result_says_not_run_is_in_not_run(tmp_path):
    """Not only an item without any result: a part that was skipped makes the item not-run."""
    from lib.evidence import verdict_line

    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=True)
    with Item(cfg, 3, "item 3", Masker([])) as it:
        it.check("first", True)
        it.incomplete("the JDBC source was not given")
    _run(cfg, 4, ok=False)

    s = summarize(cfg, [2, 3, 4, 5])

    assert s["not_run"] == [3, 5] and s["ok"] is False
    line = verdict_line(s)
    assert "expected items not passing: [4]" in line and "expected but not run: [3, 5]" in line


def test_what_the_runner_recorded_about_the_round_survives_a_later_summary(tmp_path):
    from lib.evidence import refresh_summary

    cfg = _cfg(tmp_path)
    _run(cfg, 2, ok=True)
    steps = [{"step": "bind the run's namespace to the test data", "status": "done"}]
    summarize(cfg, [2, 10], {"steps": steps, "deployment": {"prefix": "coa3"}, "something else": 1})
    _run(cfg, 10, ok=True)

    out = refresh_summary(cfg)  # as a stand-alone item does when it ends

    assert out["steps"] == steps and out["deployment"] == {"prefix": "coa3"}
    assert "something else" not in out and out["ok"] is True
