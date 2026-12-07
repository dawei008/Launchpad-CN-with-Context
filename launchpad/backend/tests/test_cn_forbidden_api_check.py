"""`scripts/cn_forbidden_api_check.py` — the China-region gate on AgentCore APIs that do
not exist in aws-cn (evaluation / optimization / datasets / AB tests / configuration
bundles / Gateway rules). It must find a call in every scanned root, stay quiet on our own
route handlers, and FAIL when it scanned nothing (no git checkout, wrong root) rather than
report OK over zero files.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "cn_forbidden_api_check.py"


def _module():
    spec = importlib.util.spec_from_file_location("cn_forbidden_api_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


check = _module()


def _repo(tmp_path: Path, files: dict[str, str], *, commit: bool = True) -> Path:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if commit:
        subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


def test_the_shipped_tree_is_clean_and_really_scanned(capsys):
    scanned, hits = check.scan(ROOT)
    assert hits == []
    # backend/app alone is several hundred files: a scan that saw a handful is broken
    assert scanned > 300, scanned
    assert check.main(["--root", str(ROOT)]) == 0
    assert f"OK ({scanned} files scanned)" in capsys.readouterr().out


@pytest.mark.parametrize("scope", check.SCOPES)
@pytest.mark.parametrize("call", [
    "client.start_batch_evaluation(name='x')",
    "control.create_evaluator(**body)",
    "ac.create_dataset(name='d')",
    'client.call("CreateOnlineEvaluationConfig")',
    "from app.evaluation import agentcore_eval",
])
def test_a_forbidden_call_fails_in_every_scope(tmp_path, capsys, scope, call):
    root = _repo(tmp_path, {f"{scope}/mod.py": f"x = 1\n{call}\n", "scripts/ok.py": "y = 2\n"})
    scanned, hits = check.scan(root)
    assert scanned == 2
    assert hits == [f"{scope}/mod.py:2: {call}"]
    assert check.main(["--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert f"{scope}/mod.py:2" in out and "FAIL — 1 call(s)" in out


def test_an_untracked_new_file_is_scanned_before_it_is_committed(tmp_path):
    root = _repo(tmp_path, {"backend/app/new.py": "c.create_ab_test()\n"}, commit=False)
    assert check.scan(root) == (1, ["backend/app/new.py:1: c.create_ab_test()"])


def test_our_own_handler_and_files_outside_the_scopes_are_not_hits(tmp_path):
    root = _repo(tmp_path, {
        # the FastAPI handler is ours; only the client-call shape is forbidden
        "backend/app/routers.py": "def create_dataset(req):\n    return create_dataset_row(req)\n",
        "frontend/src/api.ts": "export const createEvaluator = () => post('create_evaluator')\n",
        "backend/tests/test_x.py": "client.create_evaluator()\n",
    })
    assert check.scan(root) == (1, [])


def test_a_scan_that_reads_no_file_fails_instead_of_passing(tmp_path, capsys, monkeypatch):
    # not a git checkout at all (the ceiling stops discovery at tmp_path)
    plain = tmp_path / "plain"
    (plain / "backend" / "app").mkdir(parents=True)
    (plain / "backend" / "app" / "mod.py").write_text("client.create_evaluator()\n")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert check.scan(plain) == (0, [])
    assert check.main(["--root", str(plain)]) == 1
    assert "0 files scanned" in capsys.readouterr().out
    # a git checkout whose scopes are empty is the same failure
    empty = _repo(tmp_path / "empty", {"README.md": "x\n"})
    assert check.main(["--root", str(empty)]) == 1


def test_verify_runs_the_check():
    verify = (ROOT / "scripts" / "verify.sh").read_text(encoding="utf-8")
    assert 'python3 "$ROOT/scripts/cn_forbidden_api_check.py"' in verify
