"""``--calibration`` without a pair set: the workbench says where the sets are and stops.

The calibration sets are built from recorded sessions and are kept outside the repository;
``LAUNCHPAD_EVAL_CORPUS_DIR`` names the directory that holds them. Without one the run ends
with a message that says so, not with a traceback.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND / "scripts"))

import eval_workbench  # noqa: E402


def _args(pairs: Path, tier: str) -> argparse.Namespace:
    return argparse.Namespace(calibration=pairs, calibration_tier=tier, self_preference=False)


def test_a_missing_pair_set_stops_the_calibration_with_a_message(tmp_path, capsys):
    missing = tmp_path / "pairs.json"
    code = eval_workbench.run_calibration(_args(missing, "easy"), BACKEND, None, None, None)
    assert code == 2
    err = capsys.readouterr().err
    assert str(missing) in err
    assert eval_workbench.CORPUS_ENV in err and "--calibration <file>" in err


def test_the_hard_tier_looks_for_the_hard_set_beside_the_default(tmp_path, capsys, monkeypatch):
    easy, hard = tmp_path / "pairs.json", tmp_path / "hard_pairs.json"
    easy.write_text('{"version": 1, "pairs": []}', encoding="utf-8")
    monkeypatch.setattr(eval_workbench, "CALIBRATION_PAIRS", easy)
    monkeypatch.setattr(eval_workbench, "HARD_CALIBRATION_PAIRS", hard)
    code = eval_workbench.run_calibration(_args(easy, "hard"), BACKEND, None, None, None)
    assert code == 2
    assert str(hard) in capsys.readouterr().err


def test_the_default_set_is_under_the_directory_the_variable_names(tmp_path):
    named = eval_workbench.default_calibration_pairs({eval_workbench.CORPUS_ENV: str(tmp_path)})
    assert named == tmp_path / "judge_calibration" / "pairs.json"
    assert eval_workbench.HARD_CALIBRATION_PAIRS.name == "hard_pairs.json"
    assert eval_workbench.HARD_CALIBRATION_PAIRS.parent == eval_workbench.CALIBRATION_PAIRS.parent


def test_without_the_variable_the_default_names_it_and_is_not_in_the_repository():
    unset = eval_workbench.default_calibration_pairs({})
    assert eval_workbench.CORPUS_ENV in str(unset)
    assert not unset.is_file()
    assert not (BACKEND / "tests" / "fixtures" / "judge_calibration" / "pairs.json").exists()


def test_the_records_stay_in_the_repository():
    records = BACKEND / eval_workbench.CALIBRATION_RECORDS
    assert records.is_dir() and any(records.glob("*.json"))
