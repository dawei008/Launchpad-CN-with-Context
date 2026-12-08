"""The memory domain stack in `scripts/bootstrap.py` and `scripts/teardown.py`.

Every environment owns its OpenSearch domain: `launchpad-memory-domain-<env>`. The
unsuffixed `launchpad-memory-domain` is no named environment's and no script
deploys, reads or deletes it. Both scripts refuse to run without a named environment
(scripts/env_guard.py) before their first AWS call.

bootstrap: the domain stack is part of the "deploy the CDK app when a stack is missing"
check. teardown: per-environment stacks first (memory, then base), the
environment's own domain stack last.
"""

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

from tests.test_teardown_script import StubCloudFormation, StubControl, StubIam

SCRIPTS = Path(__file__).parents[2] / "scripts"


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"launchpad_{name}_script", SCRIPTS / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _configure(monkeypatch, env_name: str) -> None:
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "env_name", env_name)


@pytest.fixture
def env_t1(monkeypatch):
    """A named environment that owns its domain — the only layout the scripts accept."""
    _configure(monkeypatch, "t1")


def _no_aws(script, monkeypatch) -> None:
    """Any AWS client, subprocess or CLI install fails the test."""
    monkeypatch.setattr(script.bs, "_client",
                        lambda *a, **kw: pytest.fail("AWS client built for a refused run"))
    monkeypatch.setattr(script.subprocess, "run",
                        lambda *a, **kw: pytest.fail("subprocess started for a refused run"))


# ── bootstrap ────────────────────────────────────────────────────────────────


def test_bootstrap_expects_base_domain_and_memory_in_deploy_order(env_t1):
    script = _load_script("bootstrap")
    assert script.expected_stacks() == (
        "launchpad-base-t1", "launchpad-memory-domain-t1", "launchpad-memory-t1",
    )


def test_bootstrap_deploys_when_only_the_domain_stack_is_missing(env_t1, monkeypatch, capsys):
    script = _load_script("bootstrap")
    present = {"launchpad-base-t1", "launchpad-memory-t1"}
    monkeypatch.setattr(
        script, "stack_exists", lambda region, name=None: (name or "launchpad-base-t1") in present
    )
    assert script.missing_stacks("cn-northwest-1") == ["launchpad-memory-domain-t1"]
    calls = []
    monkeypatch.setattr(script.subprocess, "run", lambda *a, **kw: calls.append(a[0]))
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    script.deploy_cdk(script.missing_stacks("cn-northwest-1"))
    assert calls == [[
        "uv", "run", "cdk", "deploy", "--all", "--require-approval", "never",
        "--context", "env_name=t1",
    ]]
    assert "launchpad-memory-domain-t1 not found" in capsys.readouterr().out


def test_bootstrap_never_counts_unsuffixed_stacks_as_its_own(env_t1, monkeypatch):
    """Beside an environment whose stacks carry no suffix, a named one deploys all three of
    its own stacks: the unsuffixed domain is not found "already there" and reused."""
    script = _load_script("bootstrap")
    present = {"launchpad-base", "launchpad-memory", "launchpad-memory-domain"}
    monkeypatch.setattr(
        script, "stack_exists",
        lambda region, name=None: (name or "launchpad-base-t1") in present,
    )
    assert script.missing_stacks("cn-northwest-1") == [
        "launchpad-base-t1", "launchpad-memory-domain-t1", "launchpad-memory-t1",
    ]


def test_bootstrap_nothing_missing_skips_cdk(env_t1, monkeypatch):
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "stack_exists", lambda region, name=None: True)
    assert script.missing_stacks("cn-northwest-1") == []


@pytest.mark.parametrize("env_name,reason", [
    ("", "LAUNCHPAD_ENV_NAME is empty"),
    ("default", "frozen environment"),
    ("kb", "reserved"),
])
@pytest.mark.parametrize("flags", [[], ["--skip-cdk"], ["--check-memory-admin"]])
def test_bootstrap_refuses_an_empty_or_reserved_environment_name_before_any_aws_call(
    monkeypatch, capsys, env_name, reason, flags,
):
    """No LAUNCHPAD_ENV_NAME would mean the unsuffixed stacks: `make bootstrap` would
    deploy and update them. Exit 2, nothing installed, built or called."""
    _configure(monkeypatch, env_name)
    script = _load_script("bootstrap")
    _no_aws(script, monkeypatch)
    monkeypatch.setattr(script, "ensure_agentcore_cli",
                        lambda: pytest.fail("CLI installed for a refused run"))
    monkeypatch.setattr(script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1", *flags])
    assert script.main() == 2
    captured = capsys.readouterr()
    assert "bootstrap refused" in captured.err and reason in captured.err
    assert captured.out == ""


# ── the --with-cdk precondition in scripts/bootstrap.py ─────────


def _wire_precheck(script, monkeypatch, *, status: str, detail: str = "d", domain_exists=True):
    """Stub the AWS clients the precondition reads and the check's verdict; returns the
    recorder of what `check_memory_admin_assume` was asked."""
    asked: list[dict] = []
    sts = type("Sts", (), {"get_caller_identity": staticmethod(lambda: {
        "Account": "111",
        "Arn": "arn:aws-cn:sts::111:assumed-role/launchpad-cn-ops-cn-northwest-1-t1/i-0",
    })})()
    iam = object()
    clients = {"sts": sts, "iam": iam}
    monkeypatch.setattr(script.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(
        script, "stack_exists",
        lambda region, name=None: domain_exists if name == "launchpad-memory-domain-t1" else True,
    )

    def fake_check(sts_, iam_, **kwargs):
        assert sts_ is sts and iam_ is iam
        asked.append(kwargs)
        return status, detail

    monkeypatch.setattr(script.mb, "check_memory_admin_assume", fake_check)
    return asked


def test_bootstrap_check_memory_admin_flag_denied_exits_1_with_the_reason(
    env_t1, monkeypatch, capsys
):
    """`host-update.sh --with-cdk` runs exactly this before `cdk deploy`."""
    script = _load_script("bootstrap")
    reason = "cannot assume the memory admin role arn:aws-cn:iam::111:role/x (AccessDenied …)"
    asked = _wire_precheck(script, monkeypatch, status="denied", detail=reason)
    monkeypatch.setattr(script, "ensure_agentcore_cli",
                        lambda: pytest.fail("the flag must not install the CLI"))
    monkeypatch.setattr(script.subprocess, "run", lambda *a, **kw: pytest.fail("no cdk"))
    monkeypatch.setattr(script.sys, "argv",
                        ["bootstrap.py", "--region", "cn-northwest-1", "--check-memory-admin"])
    assert script.main() == 1
    out = capsys.readouterr().out
    assert f"memory-admin precondition: denied — {reason}" in out
    assert "aborting before cdk deploy" in out and out.rstrip().endswith("then re-run")
    assert asked == [{
        "admin_role_arn": "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1-t1",
        "caller_arn": "arn:aws-cn:sts::111:assumed-role/launchpad-cn-ops-cn-northwest-1-t1/i-0",
        "domain_exists": True,
    }]


def test_bootstrap_check_memory_admin_flag_ok_exits_0(env_t1, monkeypatch, capsys):
    script = _load_script("bootstrap")
    _wire_precheck(script, monkeypatch, status="ok", detail="assumed arn:x", domain_exists=False)
    monkeypatch.setattr(script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1",
                                             "--check-memory-admin"])
    assert script.main() == 0
    assert "memory-admin precondition: ok — assumed arn:x" in capsys.readouterr().out


def test_bootstrap_aborts_before_cdk_deploy_when_the_precondition_is_denied(
    env_t1, monkeypatch, capsys
):
    """Domain stack missing, no --skip-cdk: the deploy that would end in a degraded
    memory stage 16 min later is not started."""
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    _wire_precheck(script, monkeypatch, status="denied", detail="reason", domain_exists=False)
    monkeypatch.setattr(script.subprocess, "run", lambda *a, **kw: pytest.fail("cdk must not run"))
    monkeypatch.setattr(script.bs, "run_bootstrap",
                        lambda region: pytest.fail("the stages must not run"))
    monkeypatch.setattr(script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1"])
    assert script.main() == 1
    out = capsys.readouterr().out
    assert "memory-admin precondition: denied — reason" in out
    assert "aborting before cdk deploy" in out


@pytest.mark.parametrize("status", ["ok", "unknown"])
def test_bootstrap_deploys_after_an_ok_or_undecided_precondition(
    env_t1, monkeypatch, capsys, status
):
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    _wire_precheck(script, monkeypatch, status=status, detail="d", domain_exists=False)
    ran: list[list[str]] = []
    monkeypatch.setattr(script.subprocess, "run", lambda *a, **kw: ran.append(a[0]))
    monkeypatch.delenv("LAUNCHPAD_CDK_CONTEXT", raising=False)
    monkeypatch.setattr(script.bs, "run_bootstrap", lambda region: _minimal_summary())
    monkeypatch.setattr(script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1"])
    assert script.main() == 0
    out = capsys.readouterr().out
    assert ran and ran[0][:4] == ["uv", "run", "cdk", "deploy"]
    assert out.index("memory-admin precondition") < out.index("running cdk deploy --all")
    assert ("WARNING: memory-admin precondition undecided" in out) == (status == "unknown")


def test_bootstrap_skip_cdk_never_runs_the_precondition(env_t1, monkeypatch):
    """Code-only updates (host-update step 10) deploy nothing, so nothing to pre-check."""
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    monkeypatch.setattr(script, "stack_exists", lambda region, name=None: True)
    monkeypatch.setattr(script, "precheck_memory_admin",
                        lambda region: pytest.fail("no precheck with --skip-cdk"))
    monkeypatch.setattr(script.bs, "run_bootstrap", lambda region: _minimal_summary())
    monkeypatch.setattr(script.sys, "argv",
                        ["bootstrap.py", "--region", "cn-northwest-1", "--skip-cdk"])
    assert script.main() == 0


def _minimal_summary():
    return {
        "account_id": "111", "region": "cn-northwest-1",
        "stack_outputs": {
            "ArtifactsBucketName": "b", "EcrRepoUri": "e", "CodeBuildProjectName": "c",
        },
    }


def test_bootstrap_skip_cdk_aborts_when_only_the_domain_stack_is_missing(
    env_t1, monkeypatch, capsys
):
    """There is no other layout to fall back to: a missing domain stack is a missing
    stack, even when the environment's memory stack exists."""
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    monkeypatch.setattr(
        script, "stack_exists",
        lambda region, name=None: (name or "launchpad-base-t1") != "launchpad-memory-domain-t1",
    )
    monkeypatch.setattr(script.bs, "run_bootstrap",
                        lambda region: pytest.fail("the stages must not run"))
    monkeypatch.setattr(
        script.subprocess, "run", lambda *a, **kw: pytest.fail("cdk must not run")
    )
    monkeypatch.setattr(
        script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1", "--skip-cdk"]
    )
    assert script.main() == 1
    out = capsys.readouterr().out
    assert "launchpad-memory-domain-t1 missing and --skip-cdk given" in out
    assert "legacy" not in out


def _run_main_with_summary(script, monkeypatch, summary):
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    monkeypatch.setattr(script, "stack_exists", lambda region, name=None: True)
    monkeypatch.setattr(script.bs, "run_bootstrap", lambda region: summary)
    monkeypatch.setattr(
        script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1", "--skip-cdk"]
    )
    assert script.main() == 0


def test_bootstrap_summary_lists_a_reused_eval_worker(env_t1, monkeypatch, capsys):
    """On the "already installed on the current release" branch the stage result reaches
    the CLI table as well as launchpad.yaml: an operator sees the worker ARN and release
    of a healthy re-run."""
    script = _load_script("bootstrap")
    summary = _minimal_summary() | {"evaluation": {
        "installed": True, "created": False, "changed": False, "agent_id": "a1",
        "runtime_arn": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111:runtime/w-1",
        "runtime_id": "w-1", "release": "2026.10.1", "unavailable_reason": "",
    }}
    _run_main_with_summary(script, monkeypatch, summary)
    out = capsys.readouterr().out
    assert "eval worker          arn:aws-cn:bedrock-agentcore:cn-northwest-1:111:runtime/w-1" in out
    assert "eval worker release  2026.10.1" in out
    assert "eval worker state    reused" in out


def test_bootstrap_summary_states_why_the_eval_worker_is_unavailable(
    env_t1, monkeypatch, capsys
):
    script = _load_script("bootstrap")
    summary = _minimal_summary() | {"evaluation": {
        "installed": False, "created": False, "changed": False,
        "unavailable_reason": "ValueError: no deploy method registered for 'zip_runtime'",
    }}
    _run_main_with_summary(script, monkeypatch, summary)
    out = capsys.readouterr().out
    assert re.search(
        r"eval worker\s+unavailable · ValueError: no deploy method registered", out
    )
    assert "eval worker release" not in out


def test_bootstrap_summary_surfaces_the_memory_stage_warning(env_t1, monkeypatch, capsys):
    """When the memory stage skipped a provisioning step on a healthy
    substrate, the operator sees it in the CLI table next to the (empty) reason — not
    only in the stage's stdout scroll-back."""
    script = _load_script("bootstrap")
    summary = _minimal_summary() | {"memory": {
        "endpoint": "search-lp.cn-northwest-1.es.example", "created": [], "reused": [],
        "unavailable_reason": "",
        "warning": "substrate healthy, provisioning step skipped: ReadTimeoutError",
    }}
    _run_main_with_summary(script, monkeypatch, summary)
    out = capsys.readouterr().out
    assert re.search(r"memory domain\s+search-lp.cn-northwest-1.es.example", out)
    assert re.search(r"memory stage\s+0 created · 0 reused", out)
    assert re.search(
        r"memory stage WARN\s+substrate healthy, provisioning step skipped: ReadTimeoutError",
        out,
    )


def test_bootstrap_summary_has_no_warning_row_on_a_clean_memory_stage(
    env_t1, monkeypatch, capsys
):
    script = _load_script("bootstrap")
    summary = _minimal_summary() | {"memory": {
        "endpoint": "search-lp.cn-northwest-1.es.example", "created": [],
        "reused": ["index launchpad-memory"], "unavailable_reason": "",
    }}
    _run_main_with_summary(script, monkeypatch, summary)
    assert "memory stage WARN" not in capsys.readouterr().out


def test_bootstrap_summary_marks_a_degraded_memory_stage_and_still_exits_0(
    env_t1, monkeypatch, capsys
):
    """a degraded memory stage (unhealthy probe, or a refused
    AssumeRole) is a `memory stage DEGRADED` row and exit code 0 — host-update's step 10
    does not abort before the restart; the row says what to do."""
    script = _load_script("bootstrap")
    reason = ("cannot assume the memory admin role arn:aws-cn:iam::111:role/"
              "launchpad-memory-admin-cn-northwest-1 (AccessDenied on sts:AssumeRole) — …")
    summary = _minimal_summary() | {"memory": {
        "endpoint": "", "created": [], "reused": [], "unavailable_reason": reason,
    }}
    _run_main_with_summary(script, monkeypatch, summary)   # asserts main() == 0
    out = capsys.readouterr().out
    assert re.search(r"memory domain\s+cannot assume the memory admin role", out)
    assert re.search(r"memory stage DEGRADED\s+cannot assume the memory admin role", out)
    assert "the stages after memory ran; fix the cause and re-run `make bootstrap`" in out
    assert "memory stage WARN" not in out


def test_bootstrap_skip_cdk_aborts_when_the_environments_stacks_are_missing(
    env_t1, monkeypatch, capsys
):
    script = _load_script("bootstrap")
    monkeypatch.setattr(script, "ensure_agentcore_cli", lambda: "0.21.1")
    present = {"launchpad-memory-domain-t1"}  # base and memory both missing
    monkeypatch.setattr(
        script, "stack_exists", lambda region, name=None: (name or "launchpad-base-t1") in present
    )
    monkeypatch.setattr(
        script.sys, "argv", ["bootstrap.py", "--region", "cn-northwest-1", "--skip-cdk"]
    )
    assert script.main() == 1
    assert "missing and --skip-cdk given" in capsys.readouterr().out


# ── teardown ─────────────────────────────────────────────────────────────────


def _wire(monkeypatch, teardown, cfn, *, existing: set[str]):
    clients = {"bedrock-agentcore-control": StubControl(), "iam": StubIam(), "cloudformation": cfn}
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: clients[service])

    def get_stack_outputs(region, name=None):
        name = name or teardown.bs.base_stack_name()
        if name not in existing:
            raise Exception("ValidationError: Stack does not exist")
        return {}

    monkeypatch.setattr(teardown.bs, "get_stack_outputs", get_stack_outputs)
    monkeypatch.delenv(teardown.EC2_STACK_NAME_ENV, raising=False)


def _stacks(targets):
    return [ident for kind, ident, _ in targets if kind == "cdk-stack"]


def test_teardown_lists_the_environments_own_domain_last(env_t1, monkeypatch, capsys):
    teardown = _load_script("teardown")
    cfn = StubCloudFormation()
    _wire(monkeypatch, teardown, cfn, existing={
        "launchpad-base-t1", "launchpad-memory-t1", "launchpad-memory-domain-t1",
        # an environment whose stacks carry no suffix is deployed next to it
        "launchpad-base", "launchpad-memory", "launchpad-memory-domain",
    })
    monkeypatch.setattr(
        teardown.sys, "argv",
        ["teardown.py", "--env", "t1", "--dry-run", "--region", "cn-northwest-1"],
    )
    assert teardown.main() == 0
    out = capsys.readouterr().out
    listed = re.findall(r"\[cdk-stack\] (\S+)", out)
    assert listed == ["launchpad-memory-t1", "launchpad-base-t1", "launchpad-memory-domain-t1"]
    assert "teardown targets of environment t1" in out
    assert cfn.ops("delete_stack") == []


def test_teardown_domain_target_is_the_suffixed_stack_or_nothing(env_t1, monkeypatch):
    teardown = _load_script("teardown")
    cfn = StubCloudFormation()
    # only the unsuffixed domain exists
    _wire(monkeypatch, teardown, cfn, existing={"launchpad-memory-domain"})
    assert teardown.memory_domain_target("cn-northwest-1", "t1") is None
    _wire(monkeypatch, teardown, cfn, existing={"launchpad-memory-domain-t1"})
    assert teardown.memory_domain_target("cn-northwest-1", "t1")[:2] == (
        "cdk-stack", "launchpad-memory-domain-t1",
    )


@pytest.mark.parametrize("env_name", ["", "default", "kb"])
def test_teardown_cannot_name_a_domain_stack_without_a_named_environment(env_name):
    teardown = _load_script("teardown")
    with pytest.raises(ValueError):
        teardown.memory_domain_stack_name(env_name)


@pytest.mark.parametrize("argv,configured,reason", [
    (["--env", ""], "", "--env is empty"),
    (["--env", "default"], "", "frozen environment"),
    (["--env", "kb"], "kb", "reserved"),
    (["--env", "t1"], "", "LAUNCHPAD_ENV_NAME is ''"),
    (["--env", "t1"], "t2", "LAUNCHPAD_ENV_NAME is 't2'"),
])
@pytest.mark.parametrize("mode_flags", [["--dry-run"], ["--yes"], []])
def test_teardown_refuses_before_any_aws_call(
    monkeypatch, capsys, argv, configured, reason, mode_flags,
):
    """A teardown that cannot prove which environment it is in (run by
    hand on a host as a user who cannot read /etc/launchpad/env) deletes nothing and does
    not even list: without LAUNCHPAD_ENV_NAME every selector would match the unsuffixed names."""
    _configure(monkeypatch, configured)
    teardown = _load_script("teardown")
    _no_aws(teardown, monkeypatch)
    monkeypatch.setattr(teardown, "collect_targets",
                        lambda *a, **kw: pytest.fail("discovery ran for a refused run"))
    monkeypatch.setattr(teardown.sys, "argv", ["teardown.py", *argv, *mode_flags])
    assert teardown.main() == 2
    captured = capsys.readouterr()
    assert "teardown refused" in captured.err and reason in captured.err
    assert captured.out == ""


def test_teardown_requires_the_env_flag(env_t1, monkeypatch, capsys):
    """LAUNCHPAD_ENV_NAME alone is not enough: the operator names the environment."""
    teardown = _load_script("teardown")
    _no_aws(teardown, monkeypatch)
    monkeypatch.setattr(teardown.sys, "argv", ["teardown.py", "--yes"])
    with pytest.raises(SystemExit) as refused:
        teardown.main()
    assert refused.value.code == 2
    assert "--env" in capsys.readouterr().err


@pytest.mark.parametrize("stack,reason", [
    ("launchpad-cn-ec2", "no named environment owns it"),
    ("launchpad-cn-ec2-t2", "must end in '-t1'"),
])
def test_teardown_refuses_a_host_stack_of_another_environment(
    env_t1, monkeypatch, capsys, stack, reason,
):
    teardown = _load_script("teardown")
    _no_aws(teardown, monkeypatch)
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, stack)
    monkeypatch.setattr(teardown.sys, "argv", ["teardown.py", "--env", "t1", "--yes"])
    assert teardown.main() == 2
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["cdk-stack", "ec2-stack"])
@pytest.mark.parametrize("stack", [
    "launchpad-base", "launchpad-memory", "launchpad-memory-domain",
    "launchpad-cn-ec2", "launchpad-cn-console-nlb",
])
def test_delete_target_never_deletes_an_unsuffixed_stack(
    monkeypatch, kind, stack,
):
    """Last line of defence, whatever the configured environment is."""
    teardown = _load_script("teardown")
    _no_aws(teardown, monkeypatch)
    with pytest.raises(ValueError, match="no named environment owns it"):
        teardown.delete_target(kind, stack, "cn-northwest-1")


def test_collect_targets_refuses_an_unsuffixed_host_stack_name(env_t1, monkeypatch):
    teardown = _load_script("teardown")
    cfn = StubCloudFormation()
    _wire(monkeypatch, teardown, cfn, existing=set())
    monkeypatch.setenv(teardown.EC2_STACK_NAME_ENV, "launchpad-cn-ec2")
    with pytest.raises(ValueError, match="no named environment owns it"):
        teardown.collect_targets("cn-northwest-1")
    assert cfn.ops("describe_stacks") == []


def test_delete_domain_stack_uses_the_waited_cloudformation_path(env_t1, monkeypatch):
    teardown = _load_script("teardown")
    cfn = StubCloudFormation()
    monkeypatch.setattr(teardown.bs, "_client", lambda service, region: cfn)
    calls = []
    monkeypatch.setattr(teardown.subprocess, "run", lambda *a, **kw: calls.append(a[0]))
    teardown.delete_target("cdk-stack", "launchpad-memory-domain-t1", "cn-northwest-1")
    assert cfn.ops("delete_stack") == [{"StackName": "launchpad-memory-domain-t1"}]
    assert cfn.waiters == [("stack_delete_complete", {
        "StackName": "launchpad-memory-domain-t1",
        "WaiterConfig": teardown.MEMORY_STACK_DELETE_WAITER_CONFIG,
    })]
    assert calls == []  # not `cdk destroy`


def test_bootstrap_abort_line_for_a_non_host_caller_names_the_grant(
    env_t1, monkeypatch, capsys
):
    """An off-host operator running `--check-memory-admin` as an
    IAM user has no EC2 stack to update — the abort line names the AssumeRole grant."""
    script = _load_script("bootstrap")
    user = "arn:aws-cn:iam::111:user/operator"
    sts = type("Sts", (), {"get_caller_identity": staticmethod(
        lambda: {"Account": "111", "Arn": user})})()
    clients = {"sts": sts, "iam": object()}
    monkeypatch.setattr(script.bs, "_client", lambda service, region: clients[service])
    monkeypatch.setattr(script, "stack_exists", lambda region, name=None: True)
    monkeypatch.setattr(script.mb, "check_memory_admin_assume",
                        lambda *_a, **_kw: ("denied", "reason"))
    monkeypatch.setattr(script.sys, "argv",
                        ["bootstrap.py", "--region", "cn-northwest-1", "--check-memory-admin"])
    assert script.main() == 1
    out = capsys.readouterr().out
    assert (
        "aborting before cdk deploy: grant sts:AssumeRole on "
        f"role/launchpad-memory-admin-cn-northwest-1-t1 to {user} (deploy.md §8.3)"
    ) in out
    assert "update the EC2 stack" not in out
