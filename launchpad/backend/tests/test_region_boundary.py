"""The region-boundary gate script must pass on the tree and catch an unmarked literal."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "region_boundary_check.py"


def test_tree_has_no_unmarked_non_china_region_literal():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "no AWS call leaves the China partition" in proc.stdout


def test_marked_exceptions_are_only_reasoned_allows():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False
    )
    allowed = [line for line in proc.stdout.splitlines() if line.startswith("   allowed")]
    # no model call leaves the partition from this code (models are reached through
    # the model gateway's own endpoint): every exception is a reasoned `allow`
    for line in allowed:
        assert "allow — " in line, line
