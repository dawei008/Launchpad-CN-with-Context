"""The judge gate and the drift watch (per judge model).

A calibration vouches for a PAIR: the builtin judge prompts of this build
(``judge_fingerprint.fingerprint()`` — prompts and temperature, nothing else) and the model
that read them. No model id is written in the code: which model judges is the environment's
`judge` model role, and the pairs that were measured are the index
``app/evaluation/judge_calibrations.json``.

What ``make verify`` holds here:

* a change to a judge prompt (``global_templates``, a strands-evals bump) changes the
  fingerprint, and then no model is calibrated any more — the gate fails until ``make
  judge-calibration JUDGES=<model id>`` recorded both tiers at the new fingerprint;
* the index cannot say more than the record files do: every entry is backed by its
  ``backend/tests/fixtures/judge_calibration/records/<record>.{json,md}``, the full pair set, three
  repetitions, the entry's model, and the same numbers;
* a result under the calibration's κ bar is never waved through and the bar is never moved:
  the row is listed in the entry with an acceptance in words, or the gate fails;
* a judge model without a record is caught where the judge is chosen: the `judge` role
  answers ``uncalibrated`` and refuses the change until it is accepted
  (``tests/test_model_roles.py``); the question it asks is tested here.

``make judge-drift`` is the daily mini-run against the record (``calibration.mini`` /
``calibration.drift``).

The record files hold the judges' cases; this module reads their ``meta`` and the numbers
of their ``summary`` only.
"""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from app.evaluation import judge_calibration, judge_fingerprint
from app.evaluation.judge_budget import JUDGE_TEMPERATURE
from app.services.strands_eval import global_templates

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND / "scripts"))
from evalwb import calibration  # noqa: E402

from tests.evaluation import recorded_corpus  # noqa: E402

RECORDS = BACKEND / "tests" / "fixtures" / "judge_calibration" / "records"
PAIRS = recorded_corpus.Lazy(
    lambda: calibration.load(recorded_corpus.file("judge_calibration", "pairs.json")))
HARD_PAIRS = recorded_corpus.Lazy(
    lambda: calibration.load(recorded_corpus.file("judge_calibration", "hard_pairs.json")))


def _pair_set_size(tier: str) -> int | None:
    """The size of the pair set kept outside the repository, when one is named."""
    base = recorded_corpus.root()
    path = base / "judge_calibration" / ("hard_pairs.json" if tier == "hard" else "pairs.json") \
        if base else None
    return len(calibration.load(path)) if path is not None and path.is_file() else None


# the gate reads the index this build ships, not the suite's stand-in
pytestmark = pytest.mark.committed_judge_calibrations


@pytest.fixture(autouse=True)
def _fresh_caches():
    judge_calibration.reset()
    yield
    judge_calibration.reset()


def _record(name: str) -> dict:
    path = RECORDS / f"{name}.json"
    assert path.is_file(), f"the index names the record {name} and {path} does not exist"
    assert (RECORDS / f"{name}.md").is_file(), f"{name}.md is missing next to {name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _tiers(entry: dict):
    for tier in judge_calibration.TIERS:
        yield tier, entry["tiers"][tier], _record(entry["tiers"][tier]["record"])


# ── a prompt change needs a new calibration ─────────────────────────────────────────────
def test_the_judge_prompts_of_this_build_are_calibrated_with_a_model():
    fp = judge_fingerprint.fingerprint()
    assert judge_calibration.current_fingerprint() == fp
    assert judge_calibration.calibrated_models(), (
        f"the judge fingerprint is {fp} and the index (app/evaluation/judge_calibrations.json) "
        "holds no complete calibration at it: a judge prompt changed. Run `make "
        "judge-calibration JUDGES=<the judge role's model id>` (both tiers, the full set, 3 "
        "reps) and commit the index with the record files under "
        "backend/tests/fixtures/judge_calibration/records/")


def test_a_prompt_change_leaves_no_model_calibrated(monkeypatch):
    [model, *_] = judge_calibration.calibrated_models()
    assert judge_calibration.status(model)["state"] == "calibrated"
    before = judge_fingerprint.fingerprint()
    monkeypatch.setitem(global_templates.SYSTEM_PROMPTS, "Builtin.Helpfulness",
                        global_templates.SYSTEM_PROMPTS["Builtin.Helpfulness"] + "\n- extra")
    judge_calibration.reset()
    assert judge_fingerprint.fingerprint() != before
    assert judge_calibration.calibrated_models() == []
    assert judge_calibration.status(model) == {
        "state": "uncalibrated", "fingerprint": judge_fingerprint.fingerprint(),
        "model_id": model, "recorded_at": None, "below_bar": []}
    monkeypatch.undo()
    judge_calibration.reset()
    assert judge_fingerprint.fingerprint() == before


def test_the_fingerprint_is_the_prompts_and_the_temperature_and_names_no_model():
    inputs = judge_fingerprint.fingerprint_inputs()
    assert set(inputs) == {"scheme", "prompts", "judge_temperature"}
    assert inputs["scheme"] == judge_fingerprint.SCHEME == 2
    # no model the index knows is spelled in the code that decides or reads a calibration
    sources = "".join(Path(module.__file__).read_text(encoding="utf-8")
                      for module in (judge_fingerprint, judge_calibration))
    for entry in judge_calibration.entries():
        assert entry["model"] not in sources, entry["model"]


def test_the_fingerprint_covers_every_llm_builtin_prompt():
    prompts = judge_fingerprint.judge_prompts()
    assert len(prompts) == 16 and all(prompts.values())
    assert set(prompts["Builtin.Correctness"]) == {"system_prompt", "reference_system_prompt"}
    assert "Fully Relevant" in prompts["Builtin.ContextRelevance"]["system_prompt"]


# ── a judge model without a record is not calibrated ────────────────────────────────────
def test_a_model_without_a_record_at_this_fingerprint_is_uncalibrated(monkeypatch):
    """Changing the judge model without a calibration record: nothing in the index for the
    new model, a record of it under other prompts, half a record — none of them counts."""
    fp = judge_calibration.current_fingerprint()
    assert judge_calibration.status("")["state"] == "unset"
    assert judge_calibration.status("gateway.some-new-model")["state"] == "uncalibrated"

    def entry(**over):
        tier = {"record": "r", "generated_at": "2026-12-01T00:00:00+00:00", "pairs": 1,
                "reps": 3, "kappa": {}}
        return {"fingerprint": fp, "model": "gateway.some-new-model",
                "tiers": {"easy": dict(tier), "hard": dict(tier)}, "below_bar": [], **over}

    for stale in (entry(fingerprint="0" * 16), entry(tiers={"easy": {"record": "r"}}),
                  entry(tiers={"easy": {"record": "r"}, "hard": {"record": ""}}),
                  entry(model="gateway.another-model")):
        monkeypatch.setattr(judge_calibration, "entries", lambda stale=stale: [stale])
        assert judge_calibration.status("gateway.some-new-model")["state"] == "uncalibrated"
        assert "gateway.some-new-model" not in judge_calibration.calibrated_models()
    monkeypatch.setattr(judge_calibration, "entries", lambda: [entry()])
    assert judge_calibration.status("gateway.some-new-model")["state"] == "calibrated"


# ── the index says what the records say ─────────────────────────────────────────────────
def test_every_indexed_calibration_is_backed_by_its_record_files():
    entries = judge_calibration.entries()
    keys = [(e["fingerprint"], e["model"]) for e in entries]
    assert len(keys) == len(set(keys)), "one index entry per (fingerprint, model)"
    for entry in entries:
        assert judge_calibration.complete(entry), (entry["model"], "both tiers are recorded")
        fingerprints = {entry["fingerprint"], entry.get("recorded_fingerprint")} - {None}
        for tier, indexed, record in _tiers(entry):
            meta = record["meta"]
            where = (entry["model"], tier, indexed["record"])
            assert record["fingerprint"] == meta["fingerprint"], where
            assert meta["fingerprint"] in fingerprints, where
            assert (meta.get("tier") or "easy") == tier, where
            assert not meta["mini"] and not meta.get("evaluators"), where
            assert meta["pairs"] == meta["pair_set"], where
            assert meta["reps"] >= judge_fingerprint.MIN_REPORT_REPS, where
            assert entry["model"] in meta["models"], where
            assert indexed == judge_calibration.tier_summary(
                record, entry["model"], indexed["record"]), where
            assert indexed["kappa"], where
            size = _pair_set_size(tier)
            if size is not None and entry["fingerprint"] == judge_calibration.current_fingerprint():
                # the record judged the whole of the pair set kept outside the repository
                assert meta["pairs"] == size, where


def test_a_result_under_the_bar_is_accepted_in_words_and_the_bar_is_not_moved():
    assert calibration.KAPPA_BAR == 0.7
    for entry in judge_calibration.entries():
        measured = []
        for _tier, _indexed, record in _tiers(entry):
            assert record["summary"]["kappa_bar"] == calibration.KAPPA_BAR
            for row in record["summary"]["per_evaluator"]:
                kappa = row.get("kappa")
                assert row["meets_bar"] == (kappa is not None
                                            and kappa >= calibration.KAPPA_BAR), row["evaluator"]
            measured += judge_calibration.below_bar(record, entry["model"])
        listed = entry.get("below_bar") or []
        assert [{k: row[k] for k in ("tier", "evaluator", "kappa", "false_pass_rate",
                                     "false_fail_rate")} for row in listed] == measured, (
            f"{entry['model']}: the index must list exactly the evaluators its records "
            "show under the κ bar")
        for row in listed:
            assert row.get("decision") == judge_calibration.DECISION_ACCEPTED and \
                len(str(row.get("note") or "")) >= 120, (
                f"{entry['model']} · {row['tier']} · {row['evaluator']}: κ {row['kappa']} is "
                f"under the bar {calibration.KAPPA_BAR}. Fix the judge (prompt or model) and "
                "calibrate again, or accept the result in the index entry: decision "
                "`accepted` and a note saying what it means for a user. Do not move the bar.")


def test_a_record_made_under_the_earlier_digest_is_for_the_prompts_of_this_build():
    """The scheme-1 digest also hashes two judge model ids.
    A record made under it carries that digest; the index entry may vouch for
    this build's fingerprint only while the scheme-1 digest of TODAY's prompts and
    temperature is the one the record carries — i.e. the prompts are the ones it judged."""
    scheme_1 = hashlib.sha256(json.dumps({
        "prompts": judge_fingerprint.judge_prompts(),
        "default_judge": "global.zai.glm-5.3",
        "judge_temperature": JUDGE_TEMPERATURE,
        "calibrated_judges": ["global.zai.glm-5.3", "global.moonshotai.kimi-k3"],
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    current = judge_calibration.current_fingerprint()
    for entry in judge_calibration.entries():
        recorded = entry.get("recorded_fingerprint")
        if entry["fingerprint"] != current or recorded is None:
            continue
        assert recorded == scheme_1, (entry["model"], recorded, scheme_1)
        for _tier, _indexed, record in _tiers(entry):
            assert record["fingerprint"] == recorded


# ── recording writes the index ──────────────────────────────────────────────────────────
def _fake_record(tier, *, kappa, model="gateway.m", meets=None):
    return {"fingerprint": "f" * 16,
            "meta": {"fingerprint": "f" * 16, "tier": tier, "mini": False, "pairs": 4,
                     "pair_set": 4, "reps": 3, "models": [model], "evaluators": None,
                     "generated_at": f"2026-12-0{1 if tier == 'easy' else 2}T00:00:00+00:00"},
            "summary": {"kappa_bar": 0.7, "per_evaluator": [
                {"evaluator": "Builtin.Coherence", "model": model, "kappa": kappa,
                 "meets_bar": kappa >= 0.7 if meets is None else meets,
                 "false_pass_rate": 0.0, "false_fail_rate": round(1 - kappa, 2)},
                {"evaluator": "Builtin.Refusal", "model": model, "kappa": 1.0,
                 "meets_bar": True, "false_pass_rate": 0.0, "false_fail_rate": 0.0}]}}


def test_recording_a_run_writes_the_entry_and_asks_for_a_decision_on_what_is_under_the_bar(
        tmp_path):
    index = tmp_path / "index.json"
    assert judge_calibration.read_index(index) == []
    name = judge_calibration.record_name("f" * 16, ["Gateway.Org/M 1"], "hard")
    assert name == "ffffffffffffffff--gateway.org-m-1-hard"
    judge_calibration.record_calibration(_fake_record("easy", kappa=1.0), "rec",
                                         fingerprint="f" * 16, path=index)
    [entry] = judge_calibration.read_index(index)
    assert not judge_calibration.complete(entry) and entry["below_bar"] == []
    judge_calibration.record_calibration(_fake_record("hard", kappa=0.6), "rec-hard",
                                         fingerprint="f" * 16, path=index)
    [entry] = judge_calibration.read_index(index)
    assert judge_calibration.complete(entry)
    assert entry["tiers"]["hard"] == {
        "record": "rec-hard", "generated_at": "2026-12-02T00:00:00+00:00", "pairs": 4,
        "reps": 3, "kappa": {"Builtin.Coherence": 0.6, "Builtin.Refusal": 1.0}}
    # under the bar: listed, and NOT decided — the gate fails until somebody writes it
    assert entry["below_bar"] == [{
        "tier": "hard", "evaluator": "Builtin.Coherence", "kappa": 0.6,
        "false_pass_rate": 0.0, "false_fail_rate": 0.4, "decision": "", "note": ""}]
    # an acceptance survives a re-recording with the same numbers and not one with others
    stored = json.loads(index.read_text(encoding="utf-8"))
    stored["calibrations"][0]["below_bar"][0].update(decision="accepted", note="because")
    index.write_text(json.dumps(stored), encoding="utf-8")
    judge_calibration.record_calibration(_fake_record("hard", kappa=0.6), "rec-hard",
                                         fingerprint="f" * 16, path=index)
    assert judge_calibration.read_index(index)[0]["below_bar"][0]["note"] == "because"
    judge_calibration.record_calibration(_fake_record("hard", kappa=0.5), "rec-hard",
                                         fingerprint="f" * 16, path=index)
    [row] = judge_calibration.read_index(index)[0]["below_bar"]
    assert (row["kappa"], row["decision"], row["note"]) == (0.5, "", "")
    # a second model at the same fingerprint is its own entry
    judge_calibration.record_calibration(_fake_record("easy", kappa=1.0, model="gateway.n"),
                                         "rec-n", fingerprint="f" * 16, path=index)
    assert [e["model"] for e in judge_calibration.read_index(index)] == [
        "gateway.m", "gateway.n"]


def test_the_workbench_records_a_run_per_model_and_the_drift_watch_reads_it_back(
        tmp_path, monkeypatch, capsys):
    """`make judge-calibration` = two workbench runs with --calibration-record: each writes
    its record files (summary only) and its tier in the index; `make judge-drift` then finds
    the record of each judged model through the index."""
    import eval_workbench

    monkeypatch.setattr(judge_calibration, "INDEX_PATH", tmp_path / "index.json")
    judge_calibration.reset()
    records, fp = tmp_path / "records", "f" * 16
    for tier, kappa in (("easy", 1.0), ("hard", 0.6)):
        record = _fake_record(tier, kappa=kappa)
        eval_workbench.write_calibration_record(records, fp, record["meta"],
                                                record["summary"], f"# {tier}\n")
    assert sorted(p.name for p in records.iterdir()) == [
        f"{fp}--gateway.m-hard.json", f"{fp}--gateway.m-hard.md",
        f"{fp}--gateway.m.json", f"{fp}--gateway.m.md"]
    stored = json.loads((records / f"{fp}--gateway.m-hard.json").read_text(encoding="utf-8"))
    assert set(stored) == {"fingerprint", "meta", "summary"}  # never the judged rows
    out = capsys.readouterr().out
    assert "one tier recorded" in out and "both tiers recorded" in out
    assert "UNDER THE BAR: Builtin.Coherence κ 0.6" in out
    assert judge_calibration.calibrated_models(fp) == ["gateway.m"]

    baseline, source = eval_workbench.drift_baseline(records, fp, ["gateway.m"])
    assert source == f"{fp}--gateway.m"
    assert [(r["evaluator"], r["kappa"]) for r in baseline["per_evaluator"]] == [
        ("Builtin.Coherence", 1.0), ("Builtin.Refusal", 1.0)]  # the EASY tier's rows
    # a judged model without a record at this fingerprint: nothing to compare with
    for models, fingerprint in ((["gateway.m", "gateway.new"], fp), (["gateway.m"], "0" * 16)):
        baseline, why = eval_workbench.drift_baseline(records, fingerprint, models)
        assert baseline is None and "make judge-calibration JUDGES=" in why
    assert "gateway.new" in eval_workbench.drift_baseline(
        records, fp, ["gateway.m", "gateway.new"])[1]


# ── the drift watch ─────────────────────────────────────────────────────────────────────
def test_the_mini_set_covers_every_evaluator_in_both_languages():
    mini = calibration.mini(PAIRS)
    assert mini == calibration.mini(PAIRS) and len(mini) < len(PAIRS) / 2
    for evaluator_id in {e for p in PAIRS for e in p["labels"]}:
        assert {p["lang"] for p in mini if evaluator_id in p["labels"]} == {"zh", "en"}
    work = calibration.items(mini, probes=False)
    assert {w["variant"] for w in work} == {"base"}


def _entry(evaluator, model, *, graded, value, errors=0):
    return {"evaluator": evaluator, "model": model, "graded": graded, "errors": errors,
            "discrimination": {"rate": value} if graded else None,
            "kappa": None if graded else value}


@pytest.mark.parametrize("now,recorded,drifted", [
    (0.75, 0.9, False),    # within the tolerance
    (0.5, 0.9, True),      # fell more than the tolerance
    (0.45, 0.5, True),     # under the graded floor
    (None, 0.9, True),     # only judge errors
])
def test_drift_flags_a_drop_against_the_record(now, recorded, drifted):
    summary = {"per_evaluator": [_entry("Builtin.Faithfulness", "m", graded=True, value=now)]}
    base = {"per_evaluator": [_entry("Builtin.Faithfulness", "m", graded=True, value=recorded)]}
    result = calibration.drift(summary, base)
    assert result["drift"] is drifted and result["rows"][0]["recorded"] == recorded
    assert ("DRIFT" in calibration.drift_markdown(result, {})) is drifted


def test_drift_reads_kappa_for_a_binary_judge():
    summary = {"per_evaluator": [_entry("Builtin.Refusal", "m", graded=False, value=0.8)]}
    base = {"per_evaluator": [_entry("Builtin.Refusal", "m", graded=False, value=1.0)]}
    [row] = calibration.drift(summary, base)["rows"]
    assert (row["metric"], row["now"], row["drift"]) == ("kappa", 0.8, False)
