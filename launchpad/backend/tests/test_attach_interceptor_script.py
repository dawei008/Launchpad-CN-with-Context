"""``scripts/attach-interceptor.sh`` — the console-host wrapper around
``backend/scripts/attach_policy_interceptor.py`` (contract amendment 18). Hermetic: a fake
``uv`` records how it was called and answers what the test tells it to."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "attach-interceptor.sh"

FAKE_UV = """#!/bin/sh
{
  printf 'cwd=%s\\n' "$(pwd)"
  printf 'argv=%s\\n' "$*"
  printf 'env_name=%s\\n' "${LAUNCHPAD_ENV_NAME:-}"
} >> "$FAKE_UV_LOG"
cat "$FAKE_UV_ANSWER"
exit "$(cat "$FAKE_UV_EXIT")"
"""


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "launchpad"
    (root / "backend" / "scripts").mkdir(parents=True)
    uv = tmp_path / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text("LAUNCHPAD_ENV_NAME=t9\n")
    (tmp_path / "answer").write_text("{}")
    (tmp_path / "exit").write_text("0")
    return tmp_path


def _run(host: Path, *args: str, answer: dict | None = None, exit_code: int = 0):
    (host / "answer").write_text(json.dumps(answer if answer is not None else {}))
    (host / "exit").write_text(str(exit_code))
    log = host / "uv.log"
    log.unlink(missing_ok=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(host), "UV": str(host / "uv"),
           "LAUNCHPAD_ENV_FILE": str(host / "env"), "LAUNCHPAD_OWNER_HOME": str(host),
           "FAKE_UV_LOG": str(log), "FAKE_UV_ANSWER": str(host / "answer"),
           "FAKE_UV_EXIT": str(host / "exit")}
    done = subprocess.run(["bash", str(SCRIPT), "--root", str(host / "launchpad"), *args],
                          env=env, capture_output=True, text=True, timeout=60, check=False)
    return done, (log.read_text() if log.exists() else "")


def test_the_default_is_a_dry_run_in_the_backend_with_the_hosts_environment(host):
    done, log = _run(host, answer={"apply": False})
    assert done.returncode == 0, done.stderr
    assert f"cwd={host}/launchpad/backend\n" in log
    assert "argv=run --frozen python scripts/attach_policy_interceptor.py\n" in log
    assert "env_name=t9\n" in log  # read from the host's environment file
    assert "nothing is changed" in done.stderr and json.loads(done.stdout) == {"apply": False}


def test_apply_attaches_and_passes_a_failure_on(host):
    done, log = _run(host, "--apply", answer={"action": "attached"})
    assert done.returncode == 0
    assert "argv=run --frozen python scripts/attach_policy_interceptor.py --apply\n" in log
    done, _log = _run(host, "--apply", exit_code=1)
    assert done.returncode == 1


def test_check_is_the_read_only_verification_and_its_verdict_is_the_scripts(host):
    """``--check`` is the backend's ``--verify`` — whether the sealed path is whole, not only
    whether the function is attached — and nothing else decides: its exit status is this
    script's."""
    done, log = _run(host, "--check", answer={"ok": True, "problems": []})
    assert done.returncode == 0, done.stderr
    assert "argv=run --frozen python scripts/attach_policy_interceptor.py --verify\n" in log
    assert "--apply" not in log and "the sealed path is whole" in done.stderr
    done, log = _run(host, "--check", answer={"ok": False, "problems": ["x"]}, exit_code=1)
    assert done.returncode == 1 and "not whole" in done.stderr
    assert "the sealed path is whole" not in done.stderr


def test_check_hands_on_the_runtime_the_data_target_must_point_at(host):
    arn = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/svc-1"
    done, log = _run(host, "--check", "--coa-runtime-arn", arn, answer={"ok": True})
    assert done.returncode == 0, done.stderr
    assert ("argv=run --frozen python scripts/attach_policy_interceptor.py --verify "
            f"--coa-runtime-arn {arn}\n") in log
    # the verdict of THIS branch is the script's too (the deployment tool always uses it)
    done, log = _run(host, "--check", "--coa-runtime-arn", arn,
                     answer={"ok": False, "problems": ["x"]}, exit_code=1)
    assert done.returncode == 1 and "not whole" in done.stderr
    assert "the sealed path is whole" not in done.stderr and "--verify" in log
    # no value, or an empty one, is refused: it would mean "do not compare the runtime"
    for arguments in (("--check", "--coa-runtime-arn"), ("--check", "--coa-runtime-arn", "")):
        done, log = _run(host, *arguments)
        assert done.returncode == 1 and "needs an ARN" in done.stderr and log == ""


def test_it_refuses_what_it_does_not_know_and_a_place_without_a_backend(host, tmp_path):
    done, log = _run(host, "--detach")
    assert done.returncode == 1 and "unknown argument" in done.stderr and log == ""
    (host / "env").unlink()
    done, log = _run(host)
    assert done.returncode == 1 and "not readable" in done.stderr and log == ""


# ── the data service's key (contract amendment 20) ────────────────────────────

KEY = "arn:aws-cn:kms:cn-northwest-1:111122223333:key/11111111-2222-4333-8444-555555555555"
STEP = "argv=run --frozen python scripts/attach_policy_interceptor.py"


def test_the_key_goes_with_the_dry_run_and_with_the_attach(host):
    done, log = _run(host, "--coa-user-token-key", KEY)
    assert done.returncode == 0 and f"{STEP} --coa-user-token-key {KEY}\n" in log
    assert "dry run" in done.stderr
    done, log = _run(host, "--apply", "--coa-user-token-key", KEY)
    assert done.returncode == 0 and f"{STEP} --apply --coa-user-token-key {KEY}\n" in log
    # the order of the two options does not matter
    done, log = _run(host, "--coa-user-token-key", KEY, "--apply")
    assert f"{STEP} --apply --coa-user-token-key {KEY}\n" in log


def test_check_may_require_the_key_and_names_the_runtime_as_before(host):
    done, log = _run(host, "--check", "--require-data-key")
    assert done.returncode == 0 and f"{STEP} --verify --require-data-key\n" in log
    done, log = _run(host, "--check", "--coa-runtime-arn", "arn:x", "--require-data-key")
    assert f"{STEP} --verify --coa-runtime-arn arn:x --require-data-key\n" in log
    # with the key the deployment tool read from the data service's stack: compared, not recorded
    done, log = _run(host, "--check", "--require-data-key", "--coa-user-token-key", KEY)
    assert done.returncode == 0
    assert f"{STEP} --verify --require-data-key --coa-user-token-key {KEY}\n" in log
    done, log = _run(host, "--check", "--require-data-key", exit_code=1)
    assert done.returncode == 1 and "the sealed path is not whole" in done.stderr


def test_forgetting_the_key_is_a_dry_run_unless_told_to_apply(host):
    done, log = _run(host, "--forget-data-key")
    assert done.returncode == 0 and f"{STEP} --forget-data-key\n" in log
    assert "dry run" in done.stderr
    done, log = _run(host, "--forget-data-key", "--apply")
    assert done.returncode == 0 and f"{STEP} --forget-data-key --apply\n" in log
    assert "dry run" not in done.stderr


def test_forgetting_passes_on_that_the_operator_looked_at_the_logs(host):
    done, log = _run(host, "--forget-data-key", "--application-logs-checked")
    assert done.returncode == 0
    assert f"{STEP} --forget-data-key --application-logs-checked\n" in log
    done, log = _run(host, "--application-logs-checked", "--apply", "--forget-data-key")
    assert done.returncode == 0
    assert f"{STEP} --forget-data-key --apply --application-logs-checked\n" in log


@pytest.mark.parametrize("args", [
    ("--coa-user-token-key",),
    ("--coa-user-token-key", ""),
    ("--check", "--apply"),
    ("--require-data-key",),
    ("--apply", "--require-data-key"),
    ("--forget-data-key", "--coa-user-token-key", KEY),
    ("--forget-data-key", "--require-data-key"),
    ("--forget-data-key", "--coa-runtime-arn", "arn:x"),
    ("--application-logs-checked",),
    ("--apply", "--application-logs-checked"),
    ("--check", "--application-logs-checked"),
])
def test_options_that_do_not_go_together_run_nothing(host, args):
    done, log = _run(host, *args)
    assert done.returncode == 1 and done.stderr.startswith("attach-interceptor: ")
    assert log == ""


def test_the_help_is_the_whole_header(host):
    done, _log = _run(host, "--help")
    assert done.returncode == 0
    assert done.stdout.splitlines()[0].startswith("attach-interceptor.sh — on the console host")
    assert "--forget-data-key takes the gateway back to sealing the clear token" in done.stdout
    assert done.stdout.rstrip().endswith("LAUNCHPAD_OWNER_HOME.")
    assert "set -euo pipefail" not in done.stdout
