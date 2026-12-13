"""Repository-managed AgentCore CLI bootstrap behavior."""

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from tests import bootstrap_world
from tests.bootstrap_world import host_environment  # noqa: F401

SCRIPT = Path(__file__).parents[2] / "scripts" / "bootstrap.py"


def _load_bootstrap_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("launchpad_bootstrap_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bootstrap_script = _load_bootstrap_script()


def _proc(stdout: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


def test_managed_cli_current_version_skips_install(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bootstrap_script.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs))
        or _proc(f"{bootstrap_script.AGENTCORE_CLI_VERSION}\n"),
    )

    version = bootstrap_script.ensure_agentcore_cli()

    assert version == bootstrap_script.AGENTCORE_CLI_VERSION
    assert calls == [
        (
            ([str(bootstrap_script.AGENTCORE_CLI), "--version"],),
            {
                "cwd": bootstrap_script.REPO_ROOT,
                "capture_output": True,
                "text": True,
                "check": False,
            },
        )
    ]


def test_managed_cli_probe_returns_none_when_binary_is_absent(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(bootstrap_script.subprocess, "run", missing)

    assert bootstrap_script._managed_agentcore_cli_version() is None


def test_managed_cli_install_is_pinned_and_verified(monkeypatch):
    calls = []
    responses = iter(
        [
            _proc("0.20.0\n"),
            _proc(),
            _proc(f"{bootstrap_script.AGENTCORE_CLI_VERSION}\n"),
        ]
    )

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return next(responses)

    monkeypatch.setattr(bootstrap_script.subprocess, "run", fake_run)

    assert (
        bootstrap_script.ensure_agentcore_cli()
        == bootstrap_script.AGENTCORE_CLI_VERSION
    )
    assert calls[1] == (
        (
            [
                "npm",
                "install",
                "--prefix",
                str(bootstrap_script.AGENTCORE_CLI_PREFIX),
                "--no-save",
                "--package-lock=false",
                "@aws/agentcore@0.21.1",
            ],
        ),
        {"cwd": bootstrap_script.REPO_ROOT, "check": True},
    )


def test_managed_cli_failed_verification_aborts(monkeypatch):
    responses = iter([_proc("", returncode=1), _proc(), _proc("0.22.0\n")])
    monkeypatch.setattr(
        bootstrap_script.subprocess,
        "run",
        lambda *args, **kwargs: next(responses),
    )

    with pytest.raises(RuntimeError, match=r"expected 0\.21\.1, got 0\.22\.0"):
        bootstrap_script.ensure_agentcore_cli()


def test_managed_cli_npm_failure_is_not_suppressed(monkeypatch):
    failure = subprocess.CalledProcessError(1, ["npm", "install"])
    responses = iter([_proc("", returncode=1), failure])

    def fake_run(*args, **kwargs):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(bootstrap_script.subprocess, "run", fake_run)

    with pytest.raises(subprocess.CalledProcessError):
        bootstrap_script.ensure_agentcore_cli()


def _real_summary(monkeypatch, **stages: dict) -> dict:
    """The summary a REAL hub bootstrap returns (`tests/bootstrap_world.py`), with the named
    stages' parts replaced by the outcome a test is about. A replacement must carry exactly
    the keys the stage really returns — these tests never hand `main()` a key that no
    longer exists, or miss one it gained."""
    summary = bootstrap_world.World().run(monkeypatch)
    for name, outcome in stages.items():
        assert set(outcome) == set(summary[name]), (
            f"{name}: the fixture's keys differ from the stage's real return value: "
            f"{sorted(set(outcome) ^ set(summary[name]))}")
        summary[name] = outcome
    return summary


def _print_summary(monkeypatch, capsys, summary: dict) -> str:
    monkeypatch.setattr(bootstrap_script, "ensure_agentcore_cli", lambda: "0.21.1")
    monkeypatch.setattr(bootstrap_script, "stack_exists", lambda _region, _name=None: True)
    monkeypatch.setattr(bootstrap_script.bs, "run_bootstrap", lambda _region: summary)
    monkeypatch.setattr(bootstrap_script.sys, "argv",
                        ["bootstrap.py", "--region", bootstrap_world.REGION])
    capsys.readouterr()
    assert bootstrap_script.main() == 0
    return capsys.readouterr().out


def test_bootstrap_summary_omits_policy_resources(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    summary = _real_summary(
        monkeypatch,
        memory={
            "endpoint": "search-lp-memory.cn-northwest-1.es.example",
            "unavailable_reason": "",
            "created": [],
            "reused": ["domain", "queue", "lambda"],
            "senders": {"registered": 0, "unchanged": 0, "failed": 0},
        },
        # the self-hosted policy stage
        policy={
            "engine": "cedarpy", "active_policies": 2,
            "log_group": "/launchpad/policy/decisions-t1", "created": False,
            "retention_days": 90, "unavailable_reason": "", "skipped": False,
        },
    )

    output = _print_summary(monkeypatch, capsys, summary)

    assert "memory domain" in output and "search-lp-memory.cn-northwest-1.es.example" in output
    assert "memory stage" in output and "0 created" in output and "3 reused" in output
    assert "gateway state" in output
    assert "transaction search" in output
    assert "policy engine" not in output
    assert "gateway policy" not in output
    assert "gateway traces" not in output
    assert "api-key provider" not in output  # the gateway stage registers no API-key credential
    # the self-hosted stage prints engine / mode / ACTIVE count + the log group
    assert "engine cedarpy · 2 active" in output
    assert "policy decisions log" in output
    assert "/launchpad/policy/decisions-t1 · reused · retention 90 d" in output


def test_bootstrap_summary_warns_when_the_policy_log_group_was_not_ensured(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    summary = _real_summary(monkeypatch, policy={
        "engine": "cedarpy", "active_policies": 0,
        "log_group": "/launchpad/policy/decisions-t1", "created": False, "retention_days": 90,
        "unavailable_reason": "AccessDeniedException", "skipped": False})
    output = _print_summary(monkeypatch, capsys, summary)
    assert "engine cedarpy · 0 active" in output
    assert "policy decisions log WARN" in output
    assert "/launchpad/policy/decisions-t1 not ensured (AccessDeniedException)" in output


def test_bootstrap_summary_says_skipped_when_the_policy_feature_is_off(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    summary = _real_summary(monkeypatch, policy={
        "engine": "", "active_policies": 0, "log_group": "",
        "created": False, "retention_days": 90, "unavailable_reason": "policy feature off",
        "skipped": True})
    output = _print_summary(monkeypatch, capsys, summary)
    assert "skipped · feature off" in output and "policy decisions log" not in output


ENV_CONTEXT = ["--context", "env_name=t1"]   # always there: the suite's environment


def test_cdk_context_args_always_name_the_environment(monkeypatch):
    """The CDK app refuses to synthesize without `env_name`, so it is passed even when the
    variable carries nothing."""
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    assert bootstrap_script.cdk_context_args() == ENV_CONTEXT
    monkeypatch.setenv("LAUNCHPAD_CDK_CONTEXT", "   ")
    assert bootstrap_script.cdk_context_args() == ENV_CONTEXT


def test_cdk_context_args_parses_comma_separated_pairs_into_repeated_context_flags(monkeypatch):
    monkeypatch.setenv(
        "LAUNCHPAD_CDK_CONTEXT",
        "memory_master_arn=arn:aws-cn:iam::111122223333:role/ops,"
        " opensearch_version=OpenSearch_2.19,,",
    )
    assert bootstrap_script.cdk_context_args() == [
        "--context",
        "memory_master_arn=arn:aws-cn:iam::111122223333:role/ops",
        "--context",
        "opensearch_version=OpenSearch_2.19",
        *ENV_CONTEXT,
    ]


def test_deploy_cdk_appends_the_context_args_to_the_cdk_deploy_command(monkeypatch):
    monkeypatch.setenv(
        "LAUNCHPAD_CDK_CONTEXT", "memory_master_arn=arn:aws-cn:iam::111122223333:role/ops"
    )
    calls = []
    monkeypatch.setattr(
        bootstrap_script.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)) or _proc(),
    )

    bootstrap_script.deploy_cdk()

    (call,) = calls
    (cmd,) = call[0]
    assert cmd == [
        "uv",
        "run",
        "cdk",
        "deploy",
        "--all",
        "--require-approval",
        "never",
        "--context",
        "memory_master_arn=arn:aws-cn:iam::111122223333:role/ops",
        *ENV_CONTEXT,
    ]


def test_deploy_cdk_names_the_environment_when_the_env_var_is_unset(monkeypatch):
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    calls = []
    monkeypatch.setattr(
        bootstrap_script.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)) or _proc(),
    )

    bootstrap_script.deploy_cdk()

    (call,) = calls
    (cmd,) = call[0]
    assert cmd == ["uv", "run", "cdk", "deploy", "--all", "--require-approval", "never",
                   *ENV_CONTEXT]
