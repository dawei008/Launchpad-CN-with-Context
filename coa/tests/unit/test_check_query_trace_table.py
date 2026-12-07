# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""coa_query_trace_guard (scripts/lib/deployment-switches.sh): the query trace history switch against what is deployed.

The switch is not remembered between deployments. The guard refuses to turn the
history off by omission, to create its table over one kept from before, and to
turn it on or off through deploy-serve.sh (which deploys one stack of three).
A deployment that never used the feature is not affected.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX

_ROOT = Path(__file__).parents[2]
_LIB = _ROOT / "scripts" / "lib" / "deployment-switches.sh"
_CALL = ["bash", "-c", f'source "{_LIB}"; coa_query_trace_guard "$@"', "guard"]
_SENSITIVE_MARKER = "AKIA_DO_NOT_ECHO"

# What the stand-in `aws` answers. stack: is the table a resource of the serve
# stack (yes / no / nostack / denied); table: does a table of that name exist
# (yes / no / denied).
_STUB = f"""#!/usr/bin/env bash
set -u
printf '%s\\n' "$*" >>"$AWS_STUB_LOG"
if [ "$1 $2" = "cloudformation list-stack-resources" ]; then
  case "$AWS_STUB_STACK" in
    yes) echo 1; exit 0 ;;
    odd) echo "192.0.2.1"; exit 0 ;;
    no) echo 0; exit 0 ;;
    nostack)
      echo "An error occurred (ValidationError) when calling the ListStackResources operation:" \\
        "Stack with id coa3-dev-serve does not exist" >&2
      exit 254 ;;
    *)
      echo "An error occurred (AccessDenied) when calling the ListStackResources operation: denied" >&2
      echo "{_SENSITIVE_MARKER}" >&2
      exit 254 ;;
  esac
fi
if [ "$1 $2" = "dynamodb describe-table" ]; then
  case "$AWS_STUB_TABLE" in
    yes) echo ACTIVE; exit 0 ;;
    no)
      echo "An error occurred (ResourceNotFoundException) when calling the DescribeTable operation:" \\
        "Requested resource not found" >&2
      exit 254 ;;
    *)
      echo "An error occurred (AccessDeniedException) when calling the DescribeTable operation: denied" >&2
      echo "{_SENSITIVE_MARKER}" >&2
      exit 254 ;;
  esac
fi
echo "unexpected aws invocation: $*" >&2
exit 2
"""


@pytest.fixture
def aws_stub(tmp_path: Path) -> tuple[Path, Path]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    (stub_dir / "aws").write_text(_STUB)
    (stub_dir / "aws").chmod(0o755)
    return stub_dir, tmp_path / "aws-calls.log"


def _run(
    aws_stub: tuple[Path, Path],
    mode: str,
    *,
    stack: str,
    table: str = "no",
    switch: str | None = None,
    env_name: str = "dev",
    region: str = "cn-northwest-1",
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    stub_dir, call_log = aws_stub
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    env.update(
        PATH=f"{stub_dir}:{os.environ['PATH']}", AWS_STUB_LOG=str(call_log), AWS_STUB_STACK=stack, AWS_STUB_TABLE=table
    )
    env["SCL_PREFIX"] = PREFIX  # no default prefix: the scripts that call the guard have named the deployment
    if switch is not None:
        env["SCL_QUERY_TRACE_HISTORY"] = switch
    env.update(extra)
    return subprocess.run(
        [*_CALL, env_name, region, mode], cwd=_ROOT, env=env, capture_output=True, text=True, check=False
    )


def _calls(aws_stub: tuple[Path, Path]) -> list[str]:
    return aws_stub[1].read_text().splitlines() if aws_stub[1].exists() else []


# ── A deployment that never used the feature ────────────────────────────────


@pytest.mark.parametrize("mode", ["full", "serve"])
@pytest.mark.parametrize("stack", ["no", "nostack"])
@pytest.mark.parametrize("region", ["cn-northwest-1", "us-east-1"])
def test_switch_never_set_and_no_table_goes_on_silently_with_one_read(aws_stub, mode, stack, region) -> None:
    result = _run(aws_stub, mode, stack=stack, region=region)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    (call,) = _calls(aws_stub)
    assert call.startswith("cloudformation list-stack-resources --stack-name coa3-dev-serve")
    assert f"--region {region}" in call


@pytest.mark.parametrize("mode", ["full", "serve"])
@pytest.mark.parametrize("stack", ["denied", "odd"])
@pytest.mark.parametrize("switch", [None, "false"])
def test_a_state_that_cannot_be_read_goes_on_but_never_silently(aws_stub, mode, stack, switch) -> None:
    """The one case the guard exists for and cannot judge: it says so, whatever the variable is."""
    result = _run(aws_stub, mode, stack=stack, switch=switch)

    assert result.returncode == 0
    assert result.stdout == ""
    note = result.stderr
    assert "NOTE: query trace history: could not read the resources of stack coa3-dev-serve" in note
    assert "cloudformation:ListStackResources" in note  # the permission that is missing
    assert "dev-setup.md section 6.5" in note
    # The risk, for a deployment that does not ask for the history.
    assert "turns it off without further notice" in note
    assert "leaves the table coa3-dev-query-traces" in note
    assert f"SCL_QUERY_TRACE_HISTORY is {switch or 'not set'}" in note
    assert _SENSITIVE_MARKER not in note
    assert len(_calls(aws_stub)) == 1


@pytest.mark.parametrize("mode", ["full", "serve"])
def test_a_state_that_cannot_be_read_with_the_switch_on_names_the_other_risk(aws_stub, mode) -> None:
    result = _run(aws_stub, mode, stack="denied", switch="true")

    assert result.returncode == 0
    assert "could not read the resources of stack coa3-dev-serve" in result.stderr
    assert "the serve stack will fail to create it" in result.stderr
    assert "turns it off" not in result.stderr
    assert _SENSITIVE_MARKER not in result.stderr + result.stdout


_ANSWERING_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$AWS_STUB_LOG"
printf '%b\\n' "$AWS_STUB_ANSWER"
"""


@pytest.mark.parametrize(
    ("answer", "deployed"),
    [
        ("0", False),
        ("1", True),
        ("0\\n0\\n0", False),  # a stack of three pages of resources, the table on none
        ("0\\n1\\n0", True),  # ... on the second
        (" 0 \\n\\n 0 ", False),
        ("0\\t1", True),  # or a column each
        ("0 0", False),
    ],
)
def test_the_count_is_read_from_every_page_of_the_answer(aws_stub, answer, deployed) -> None:
    """With text output the CLI applies the query per page: one count a line."""
    (aws_stub[0] / "aws").write_text(_ANSWERING_STUB)
    result = _run(aws_stub, "full", stack="unused", AWS_STUB_ANSWER=answer)

    assert result.returncode == (1 if deployed else 0)
    if deployed:
        assert "SCL_QUERY_TRACE_HISTORY is not set" in result.stderr
    else:
        assert (result.stdout, result.stderr) == ("", "")


@pytest.mark.parametrize("answer", ["", "None", "0\\nNone", "1\\n192.0.2.1", "-1", "0 x"])
def test_an_answer_with_anything_but_counts_is_unknown_not_a_guess(aws_stub, answer) -> None:
    (aws_stub[0] / "aws").write_text(_ANSWERING_STUB)
    result = _run(aws_stub, "full", stack="unused", AWS_STUB_ANSWER=answer)
    assert result.returncode == 0
    assert "could not read the resources of stack coa3-dev-serve" in result.stderr


@pytest.mark.parametrize("mode", ["full", "serve"])
def test_an_explicit_false_without_a_table_goes_on_silently(aws_stub, mode) -> None:
    result = _run(aws_stub, mode, stack="no", switch="false")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


# ── deploy.sh ───────────────────────────────────────────────────────────────


def test_full_refuses_to_turn_the_history_off_by_omission(aws_stub) -> None:
    result = _run(aws_stub, "full", stack="yes")

    assert result.returncode == 1
    assert "coa3-dev-query-traces" in result.stderr
    assert "SCL_QUERY_TRACE_HISTORY is not set" in result.stderr
    assert "SCL_QUERY_TRACE_HISTORY=true to keep it" in result.stderr
    assert "SCL_QUERY_TRACE_HISTORY=false to turn it off on purpose" in result.stderr


def test_full_a_blank_value_counts_as_not_set(aws_stub) -> None:
    assert _run(aws_stub, "full", stack="yes", switch="  ").returncode == 1


@pytest.mark.parametrize("value", ["true", "on", "YES", "1"])
def test_full_keeps_the_history_when_told_to(aws_stub, value) -> None:
    result = _run(aws_stub, "full", stack="yes", switch=value)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert len(_calls(aws_stub)) == 1  # the table is in the stack: nothing else to ask


@pytest.mark.parametrize("value", ["false", "off", "0"])
def test_full_an_explicit_false_turns_it_off_and_says_the_table_stays(aws_stub, value) -> None:
    result = _run(aws_stub, "full", stack="yes", switch=value)

    assert result.returncode == 0
    assert "turned off" in result.stdout
    assert "coa3-dev-query-traces" in result.stdout
    assert "kept" in result.stdout


@pytest.mark.parametrize("stack", ["no", "nostack"])
def test_full_turning_it_on_for_the_first_time_goes_on(aws_stub, stack) -> None:
    result = _run(aws_stub, "full", stack=stack, table="no", switch="true")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert [c.split(" --")[0] for c in _calls(aws_stub)] == [
        "cloudformation list-stack-resources",
        "dynamodb describe-table",
    ]
    assert "--table-name coa3-dev-query-traces" in _calls(aws_stub)[1]


def test_full_refuses_to_create_the_table_over_one_kept_from_before(aws_stub) -> None:
    result = _run(aws_stub, "full", stack="no", table="yes", switch="true")

    assert result.returncode == 1
    assert "already exists outside stack coa3-dev-serve" in result.stderr
    # Both ways such a table comes to be.
    assert "kept from an earlier deployment" in result.stderr
    assert "first deployment of the history that rolled back" in result.stderr
    assert "cdk import" in result.stderr
    assert "deletion protection" in result.stderr


def test_full_goes_on_with_a_note_when_it_cannot_tell_whether_a_table_was_kept(aws_stub) -> None:
    result = _run(aws_stub, "full", stack="no", table="denied", switch="true")

    assert result.returncode == 0
    assert "could not check whether a table coa3-dev-query-traces already exists" in result.stderr
    assert _SENSITIVE_MARKER not in result.stderr + result.stdout


# ── deploy-serve.sh ─────────────────────────────────────────────────────────


def test_serve_refuses_to_turn_the_history_on(aws_stub) -> None:
    result = _run(aws_stub, "serve", stack="no", switch="true")

    assert result.returncode == 1
    assert "deploy-serve.sh updates the serve stack alone" in result.stderr
    assert "scripts/deploy.sh dev" in result.stderr
    assert len(_calls(aws_stub)) == 1


@pytest.mark.parametrize("switch", [None, "false"])
def test_serve_refuses_to_turn_the_history_off(aws_stub, switch) -> None:
    result = _run(aws_stub, "serve", stack="yes", switch=switch)

    assert result.returncode == 1
    assert "is deployed (table coa3-dev-query-traces)" in result.stderr
    assert "SCL_QUERY_TRACE_HISTORY=true to keep it" in result.stderr


def test_serve_goes_on_when_the_switch_is_what_is_deployed(aws_stub) -> None:
    on = _run(aws_stub, "serve", stack="yes", switch="true")
    assert (on.returncode, on.stdout, on.stderr) == (0, "", "")


# ── Names, arguments ────────────────────────────────────────────────────────


def test_the_table_and_stack_names_follow_the_prefix_and_the_environment(aws_stub) -> None:
    result = _run(aws_stub, "full", stack="yes", env_name="staging", SCL_PREFIX="acme")

    assert result.returncode == 1
    assert "acme-staging-query-traces" in result.stderr
    assert "--stack-name acme-staging-serve" in _calls(aws_stub)[0]
    assert "PhysicalResourceId=='acme-staging-query-traces'" in _calls(aws_stub)[0]


@pytest.mark.parametrize("args", [[], ["dev"], ["dev", "cn-northwest-1"], ["dev", "cn-northwest-1", "everything"]])
def test_usage_errors(aws_stub, args) -> None:
    stub_dir, _ = aws_stub
    env = {**os.environ, "PATH": f"{stub_dir}:{os.environ['PATH']}", "AWS_STUB_LOG": str(aws_stub[1])}
    result = subprocess.run([*_CALL, *args], cwd=_ROOT, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert _calls(aws_stub) == []


def test_an_invalid_switch_value_is_an_error_not_a_guess(aws_stub) -> None:
    result = _run(aws_stub, "full", stack="yes", switch="maybe")
    assert result.returncode == 2
    assert _calls(aws_stub) == []


# ── Where the deploy scripts call it ────────────────────────────────────────


def _line_of(script: str, needle: str) -> int:
    lines = (_ROOT / "scripts" / script).read_text().splitlines()
    (index,) = [i for i, line in enumerate(lines) if needle in line and not line.lstrip().startswith("#")]
    return index


def test_deploy_sh_runs_the_guard_before_preflight_build_and_cdk_and_not_in_phase_1() -> None:
    text = (_ROOT / "scripts" / "deploy.sh").read_text()
    guard = _line_of("deploy.sh", 'coa_query_trace_guard "$ENV" "$DEPLOY_REGION" full || exit 1')
    assert guard > _line_of("deploy.sh", 'coa_validate_switches "$DEPLOY_REGION" || exit 1')
    assert guard < _line_of("deploy.sh", './scripts/preflight-deploy.sh "$ENV"')
    lines = text.splitlines()
    assert lines[guard - 1].strip() == 'if [ "$DEPLOY_PHASE" != "1" ]; then'
    first_cdk = min(i for i, line in enumerate(lines) if "exec cdk " in line and not line.lstrip().startswith("#"))
    assert guard < first_cdk


def test_deploy_serve_sh_runs_the_guard_before_the_image_is_built() -> None:
    guard = _line_of("deploy-serve.sh", 'coa_query_trace_guard "$ENV" "$REGION" serve || exit 1')
    assert guard > _line_of("deploy-serve.sh", 'coa_validate_switches "$REGION" || exit 1')
    assert guard < _line_of("deploy-serve.sh", "ACCOUNT=$(aws sts get-caller-identity")


@pytest.mark.parametrize("mode", ["full", "serve"])
def test_without_a_prefix_the_guard_stops_instead_of_reading_a_default_deployment(aws_stub, mode) -> None:
    stub_dir, call_log = aws_stub
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    env.update(PATH=f"{stub_dir}:{os.environ['PATH']}", AWS_STUB_LOG=str(call_log), AWS_STUB_STACK="yes")

    result = subprocess.run(
        [*_CALL, "dev", "cn-northwest-1", mode], cwd=_ROOT, env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 2
    assert "SCL_PREFIX is not set and there is no default prefix" in result.stderr
    assert _calls(aws_stub) == []
