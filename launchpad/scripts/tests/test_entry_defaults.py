"""Entry points that must not default to an environment: the Makefile's evaluation
workbench targets, the e2e smoke script and the e2e configs.

Hermetic: `make -n` never runs a recipe, the smoke script is stopped before its first
request (a fake `curl` on PATH records any call).
    cd backend && uv run pytest ../scripts/tests/test_entry_defaults.py -q
"""

from __future__ import annotations

import re
import stat
import subprocess
from pathlib import Path

import pytest

LAUNCHPAD = Path(__file__).resolve().parents[2]
SMOKE = LAUNCHPAD / "tests/e2e/cn/api-smoke.sh"


def _make(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["make", "-n", "-C", str(LAUNCHPAD), *args], capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "MAKEFLAGS": ""},
    )


@pytest.mark.parametrize("target", ["eval-local"])
def test_the_eval_targets_have_no_default_host(target):
    out = _make(target, "RUN=abc")
    assert out.returncode != 0
    assert "HOST is required" in out.stderr and "no default host" in out.stderr
    assert "eval_workbench.py" not in out.stdout


@pytest.mark.parametrize("target", ["eval-local"])
@pytest.mark.parametrize("host", ["default"])
def test_the_eval_targets_refuse_a_frozen_host(target, host):
    out = _make(target, "RUN=abc", f"HOST={host}")
    assert out.returncode != 0
    assert f"HOST={host} is a frozen environment" in out.stderr
    assert "eval_workbench.py" not in out.stdout


def test_the_eval_targets_pass_a_named_host_through():
    out = _make("eval-local", "RUN=abc", "HOST=v3")
    assert out.returncode == 0, out.stderr
    assert re.search(r"eval_workbench\.py --run abc\s+--env v3\b", out.stdout)


def test_targets_that_touch_no_environment_work_without_a_host():
    for target in ("verify", "dev", "lint-cn"):
        assert _make(target).returncode == 0, target


@pytest.fixture
def smoke(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "curl-calls.log"
    log.write_text("")
    fake = bin_dir / "curl"
    fake.write_text(f'#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "{log}"\nexit 7\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    def _run(**env: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        run_env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "LAUNCHPAD_E2E_PASSWORD": "not-a-real-one"}
        run_env.update(env)
        out = subprocess.run(["bash", str(SMOKE)], capture_output=True, text=True, env=run_env)
        return out, log.read_text().splitlines()

    return _run


def test_the_smoke_script_has_no_default_target(smoke):
    out, calls = smoke()
    assert out.returncode != 0
    assert "there is no default target" in out.stderr
    assert calls == []


@pytest.mark.parametrize("env", [
    {"LAUNCHPAD_E2E_BASE_URL": "https://198.51.100.10:8443"},
    {"LAUNCHPAD_E2E_BASE_URL": "https://192.0.2.50:8443",
     "LAUNCHPAD_E2E_FROZEN_HOSTS": "192.0.2.50"},
    {"LAUNCHPAD_E2E_BASE_URL": "https://192.0.2.50:8443/",
     "LAUNCHPAD_E2E_FROZEN_HOSTS": "old.example,192.0.2.50"},
    {"LAUNCHPAD_E2E_BASE_URL": "https://Old.Example:8443",
     "LAUNCHPAD_E2E_FROZEN_HOSTS": "192.0.2.50 old.example"},
])
def test_the_smoke_script_refuses_a_placeholder_or_frozen_target_before_any_request(smoke, env):
    out, calls = smoke(**env)
    assert out.returncode == 2
    assert "refused" in out.stderr
    assert calls == []


@pytest.mark.parametrize("env_name", [None, "", "default", "V3", "abcd"])
def test_the_smoke_script_refuses_an_unnamed_or_frozen_environment_before_any_request(
        smoke, env_name):
    env = {"LAUNCHPAD_E2E_BASE_URL": "https://203.0.113.7:8443/"}
    if env_name is not None:
        env["LAUNCHPAD_E2E_ENV_NAME"] = env_name
    out, calls = smoke(**env)
    assert out.returncode == 2
    assert "LAUNCHPAD_E2E_ENV_NAME" in out.stderr
    assert calls == []


@pytest.mark.parametrize("provider", [None, "", "LiteLLM", "lite llm"])
def test_the_smoke_script_refuses_an_unnamed_model_provider_before_any_request(smoke, provider):
    """No provider is built in: the credential the script looks for is the registered
    gateway's, and the run has to say which one that is."""
    env = {"LAUNCHPAD_E2E_BASE_URL": "https://203.0.113.7:8443/", "LAUNCHPAD_E2E_ENV_NAME": "v3"}
    if provider is not None:
        env["LAUNCHPAD_E2E_MODEL_PROVIDER"] = provider
    out, calls = smoke(**env)
    assert out.returncode == 2
    assert "LAUNCHPAD_E2E_MODEL_PROVIDER" in out.stderr
    assert calls == []


def test_the_smoke_script_reaches_a_named_target(smoke):
    out, calls = smoke(LAUNCHPAD_E2E_BASE_URL="https://203.0.113.7:8443/",
                       LAUNCHPAD_E2E_FROZEN_HOSTS="192.0.2.50", LAUNCHPAD_E2E_ENV_NAME="v3",
                       LAUNCHPAD_E2E_MODEL_PROVIDER="litellm")
    assert calls, out.stderr          # it got as far as its first request
    assert all("203.0.113.7:8443" in call for call in calls if "http" in call)
    assert "198.51.100.10" not in "\n".join(calls)


def test_no_e2e_entry_carries_a_fallback_address():
    e2e = LAUNCHPAD / "tests/e2e"
    for name in ("playwright.config.ts", "scenario.config.ts", "targeted.config.ts",
                 "combinations.config.ts", "cn/combinations/lib.ts"):
        text = (e2e / name).read_text()
        assert "requireBaseUrl()" in text, name
        assert not re.search(r"LAUNCHPAD_E2E_BASE_URL\s*(\?\?|\|\|)", text), name
    assert "LAUNCHPAD_E2E_BASE_URL:-" not in SMOKE.read_text()
    assert "EVIDENCE_BUCKET_DEFAULT" not in (e2e / "cn/log-export-core.ts").read_text()
    assert "EVIDENCE_BUCKET_DEFAULT" not in (e2e / "cn/log-export.ts").read_text()
