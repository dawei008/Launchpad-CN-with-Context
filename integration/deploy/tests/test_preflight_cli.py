"""命令行：参数、拒绝、演练不发起任何调用、输出里没有账号 ID。"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import EXIT_ERROR, EXIT_FAILED, EXIT_OK, EXIT_REFUSED, cli, steps

TOOL = pathlib.Path(__file__).resolve().parents[1] / "lpcoa-preflight"
TWELVE_DIGITS = re.compile(r"\d{12}")
CHECKS = [(step.id, phase) for step in steps.STEPS for phase in ("pre", "post")]


# ---- 参数 ----


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["pre", "3"],  # 没有变量文件：没有默认环境
        ["post", "4a"],
        ["snapshot", "--output", "/tmp/x.json"],
        ["validate"],
        ["pre", "9", "--env-file", "x"],  # 没有这一步
        ["pre", "--env-file", "x"],
        ["snapshot", "--env-file", "x"],  # 快照必须给输出文件
        ["compare", "--before", "a"],
        ["pre", "3", "--env-file", "x", "--profile", "p", "--ambient-credentials"],  # 两种凭证只能选一种
        ["deploy", "--env-file", "x"],  # 没有会改东西的子命令
    ],
)
def test_arguments_that_do_not_name_what_to_check_are_usage_errors(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.build_parser().parse_args(argv)
    assert stop.value.code == 2


def test_the_help_speaks_of_this_environment_and_of_what_the_account_already_had() -> None:
    parser = cli.build_parser()
    commands = next(action for action in parser._actions if getattr(action, "choices", None))
    text = parser.format_help() + "".join(sub.format_help() for sub in commands.choices.values())
    assert "部署的只读预检与快照。" in text and "只读：给账户里原有的东西和账号级共享项拍一张快照" in text
    assert [word for word in ("新环境", "现有环境") if word in text] == []


def test_execute_is_off_unless_asked_for() -> None:
    assert cli.build_parser().parse_args(["pre", "3", "--env-file", "x"]).execute is False
    assert cli.build_parser().parse_args(["snapshot", "--env-file", "x", "--output", "y"]).execute is False
    assert cli.build_parser().parse_args(["post", "3", "--env-file", "x", "--execute", "--profile", "p"]).execute is True


def test_there_is_no_environment_variable_or_default_file(invoke, monkeypatch, tmp_path) -> None:
    """环境里摆着同名变量也不算数：只认显式给出的文件。"""
    for name, value in fakes.good_values().items():
        monkeypatch.setenv(name, value)
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    code, result, _ = invoke("pre", "3", "--env-file", empty)
    assert code == EXIT_REFUSED and "SCL_PREFIX" in result["refused"][0]


def test_a_missing_env_file_is_refused(invoke, tmp_path) -> None:
    code, result, _ = invoke("pre", "3", "--env-file", tmp_path / "nope.env")
    assert code == EXIT_REFUSED and "读不了变量文件" in result["refused"][0]


def test_a_misspelt_variable_is_refused(invoke, env_file) -> None:
    code, result, _ = invoke("validate", "--env-file", env_file(SCL_PREFIXX="coa3"))
    assert code == EXIT_REFUSED and "SCL_PREFIXX" in result["refused"][0]


def test_execute_needs_credentials_named(invoke, env_file) -> None:
    code, result, _ = invoke("pre", "3", "--env-file", env_file(), "--execute")
    assert code == EXIT_REFUSED and "--profile" in result["refused"][0]


# ---- 拒绝名单 ----


@pytest.mark.parametrize(
    "changes",
    [
        {"SCL_PREFIX": "coa"},
        {"SCL_PREFIX": "coa", "LPCOA_COA_ENV": "dev"},
        {"LPCOA_LAUNCHPAD_ENV": ""},
        {"LPCOA_LAUNCHPAD_ENV": "default"},
        {"LPCOA_GATEWAY_NAME": "launchpad-gw"},
        {"LPCOA_SERVICE_RUNTIME_NAME": "coa_dev_mcp_svc_launchpad"},
        {"LPCOA_LAUNCHPAD_STACK_NAME": "launchpad-cn-ec2"},
        {"LPCOA_REGION": "us-east-1"},
    ],
)
@pytest.mark.parametrize("command", [("validate",), ("pre", "3"), ("post", "4b"), ("snapshot",)])
def test_a_frozen_name_stops_every_command_before_any_call(invoke, env_file, tmp_path, world, changes, command) -> None:
    argv = [*command, "--env-file", env_file(**changes)]
    if command == ("snapshot",):
        argv += ["--output", tmp_path / "snap.json"]
    if command != ("validate",):
        argv += ["--execute", "--profile", "p"]
    code, result, stderr = invoke(*argv)  # cloud=False：创建客户端就是测试失败
    assert code == EXIT_REFUSED
    assert result["ok"] is False and result["refused"]
    assert "拒绝运行" in stderr
    assert world.calls == []
    assert not (tmp_path / "snap.json").exists()


def test_a_step_refuses_while_its_variables_are_placeholders(invoke, env_file) -> None:
    code, result, _ = invoke("pre", "3", "--env-file", env_file(SCL_ENTRY_IP_ADDRESS="<SCL_ENTRY_IP_ADDRESS>", SCL_EXPECT_COMMIT=None))
    assert code == EXIT_REFUSED
    assert "SCL_ENTRY_IP_ADDRESS" in result["refused"][0] and "SCL_EXPECT_COMMIT" in result["refused"][0]


def test_a_step_does_not_ask_for_values_of_later_steps(invoke, env_file) -> None:
    """地址栈之前，文件里只有五个名字。"""
    later = {name: None for name in fakes.good_values() if name not in ("LPCOA_REGION", "LPCOA_INTEGRATION_PREFIX", "SCL_PREFIX", "LPCOA_COA_ENV", "LPCOA_LAUNCHPAD_ENV")}
    code, result, _ = invoke("pre", "1", "--env-file", env_file(**later))
    assert code == EXIT_OK and result["mode"] == "plan"
    code, result, _ = invoke("post", "1", "--env-file", env_file(**later))
    assert code == EXIT_REFUSED and "SCL_ENTRY_EIP_ALLOCATION_ID" in result["refused"][0]


def test_credentials_of_another_account_are_refused_after_the_identity_check(invoke, env_file, world) -> None:
    world.account = "111122223333"
    code, result, _ = invoke("pre", "3", "--env-file", env_file(), "--execute", "--profile", "p", cloud=True)
    assert code == EXIT_REFUSED and "账号" in result["refused"][0]
    assert [(service, method) for service, method, _ in world.calls] == [("sts", "get_caller_identity")]


# ---- 演练 ----


@pytest.mark.parametrize(("step", "phase"), CHECKS)
def test_without_execute_no_call_is_made(invoke, env_file, world, step, phase) -> None:
    code, result, stderr = invoke(phase, step, "--env-file", env_file())  # cloud=False
    assert code == EXIT_OK
    assert result["mode"] == "plan" and result["ok"] is None and result["checks"] == []
    assert world.calls == []
    assert "没有访问 AWS" in stderr
    function = getattr(steps.BY_ID[step], phase)
    # 有检查的步骤，计划里列出了将要发出的调用；每一条都是只读的
    assert bool(result["calls"]) is (function is not None)
    for call in result["calls"]:
        assert re.match(r"[a-z0-9-]+:(Describe|List|Get)[A-Z]", call), call
    if function is None:
        assert result["manual"] or result["delegated"]


def test_snapshot_without_execute_makes_no_call_and_writes_nothing(invoke, env_file, world, tmp_path) -> None:
    target = tmp_path / "before.json"
    code, result, _ = invoke("snapshot", "--env-file", env_file(), "--output", target)
    assert code == EXIT_OK and result["mode"] == "plan" and len(result["calls"]) >= 10
    assert world.calls == [] and not target.exists()


def test_a_dry_run_does_not_even_import_boto3(tmp_path) -> None:
    """用真实的入口脚本、默认的客户端工厂跑一遍演练：不带 --execute 时 boto3 没有被导入。"""
    env = tmp_path / "v3.env"
    env.write_text(fakes.render(fakes.good_values()), encoding="utf-8")
    probe = (
        "import runpy, sys\n"
        f"sys.argv = [{str(TOOL)!r}, 'pre', '4b', '--env-file', {str(env)!r}]\n"
        "try:\n"
        f"    runpy.run_path({str(TOOL)!r}, run_name='__main__')\n"
        "except SystemExit as stop:\n"
        "    assert stop.code == 0, stop.code\n"
        "assert 'boto3' not in sys.modules and 'botocore' not in sys.modules\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["mode"] == "plan"


# ---- 输出里没有账号 ID ----


@pytest.mark.parametrize(("step", "phase"), CHECKS)
def test_executed_checks_pass_on_the_finished_environment_and_print_no_account(invoke, env_file, world, step, phase) -> None:
    code, result, _ = invoke(phase, step, "--env-file", env_file(), "--execute", "--profile", "p", cloud=True)
    assert code == EXIT_OK, [check for check in result["checks"] if not check["ok"]]
    assert result["mode"] == "execute" and result["ok"] is True
    assert not TWELVE_DIGITS.search(invoke.raw), TWELVE_DIGITS.search(invoke.raw)
    # 发出去的每一个调用都以 describe、list、get 开头
    assert all(re.match(r"(describe|list|get)_", method) for _, method, _ in world.calls)


def test_planned_output_prints_no_account_either(invoke, env_file) -> None:
    for step, phase in CHECKS:
        invoke(phase, step, "--env-file", env_file())
        assert not TWELVE_DIGITS.search(invoke.raw), (step, phase)


def test_refusals_and_errors_print_no_account(invoke, env_file, world) -> None:
    code, _, _ = invoke("validate", "--env-file", env_file(LPCOA_GATEWAY_ROLE_ARN=f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1"))
    assert code == EXIT_REFUSED and not TWELVE_DIGITS.search(invoke.raw)
    world.failing[("cloudformation", "describe_stacks")] = "AccessDenied"
    code, result, _ = invoke("post", "1", "--env-file", env_file(), "--execute", "--profile", "p", cloud=True)
    assert code == EXIT_ERROR and "AccessDenied" in result["error"]
    assert not TWELVE_DIGITS.search(invoke.raw)


def test_a_result_file_is_refused_inside_the_repository(invoke, env_file, world) -> None:
    inside = pathlib.Path(__file__).resolve().parent / "result.json"
    code, result, _ = invoke("post", "1", "--env-file", env_file(), "--output", inside, "--execute", "--profile", "p")
    assert code == EXIT_REFUSED and "仓库" in result["refused"][0]
    assert not inside.exists() and world.calls == []


def test_a_saved_result_has_no_account(invoke, env_file, tmp_path) -> None:
    target = tmp_path / "out" / "post-4b.json"
    code, _, _ = invoke("post", "4b", "--env-file", env_file(), "--output", target, "--execute", "--ambient-credentials", cloud=True)
    assert code == EXIT_OK
    assert json.loads(target.read_text(encoding="utf-8"))["step"] == "4b"
    assert not TWELVE_DIGITS.search(target.read_text(encoding="utf-8"))


def test_a_saved_snapshot_and_result_are_readable_by_their_owner_only(invoke, env_file, tmp_path) -> None:
    """快照里有账户里的资源名和公网地址：别的用户在共用的操作机上读不到它，不管调用者的 umask。"""
    old = os.umask(0o022)
    try:
        snapshot_file = tmp_path / "work" / "snapshot-before.json"
        code, _, _ = invoke("snapshot", "--env-file", env_file(), "--output", snapshot_file, "--execute", "--profile", "p", cloud=True)
        assert code == EXIT_OK
        result_file = tmp_path / "out" / "post-4b.json"
        assert invoke("post", "4b", "--env-file", env_file(), "--output", result_file, "--execute", "--ambient-credentials", cloud=True)[0] == EXIT_OK
    finally:
        os.umask(old)
    for path in (snapshot_file, result_file):
        assert path.stat().st_mode & 0o777 == 0o600, path
        assert path.parent.stat().st_mode & 0o777 == 0o700, path.parent


# ---- validate、steps、variables、template ----


def test_validate_reports_what_a_step_still_needs(invoke, env_file) -> None:
    code, result, stderr = invoke("validate", "--env-file", env_file(), "--step", "5c")
    assert code == EXIT_OK and result["ok"] is True and "没有访问 AWS" in stderr
    # 带服务身份的部署不需要知道开放哪个数据域：它由 5p 写进控制项。
    code, result, _ = invoke("validate", "--env-file", env_file(LPCOA_NAMESPACE_ID=None), "--step", "5c")
    assert code == EXIT_OK and result["ok"] is True
    code, result, _ = invoke("validate", "--env-file", env_file(LPCOA_NAMESPACE_ID=None), "--step", "5p")
    assert code == EXIT_REFUSED and "LPCOA_NAMESPACE_ID" in result["refused"][0]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (None, None),
        (("environment", "s1"), "environment"),
        (("stack_name", "launchpad-cn-ec2"), "launchpad-cn-ec2"),
        (("console_entry", "direct"), "console_entry"),
        (("console_address", {"allocation_id": fakes.ENTRY_ALLOCATION, "ip_address": fakes.ENTRY_IP}), "console_address"),
        # 主机检出的提交、取代码的桶：与 COA 部署的那个提交、这套环境的制品桶不是同一个就拒绝
        (("parameters", {**fakes.launchpad_config()["parameters"], "GitCommit": "f" * 40}), "parameters.GitCommit"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "CodeBucket": f"lpcoa-s1-artifacts-{fakes.ACCOUNT}-cn-northwest-1"}), "parameters.CodeBucket"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "CodeBucket": "lpcoa-v3-release"}), "parameters.CodeBucket"),
        # 克隆过仓库的主机才有的三个键
        (("parameters", {**fakes.launchpad_config()["parameters"], "GitRepoUrl": "git@git.example.com:owner/Launchpad-CN-with-Context.git"}), "parameters.GitRepoUrl"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "GitRef": "v1.0.8"}), "parameters.GitRef"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "GitDeployKeyParameter": "lpcoa-v3-deploy-key"}), "parameters.GitDeployKeyParameter"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "MemoryDomainMode": "dedicated"}), "MemoryDomainMode"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "GitBranch": "v1.0.8"}), "GitBranch"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "AuthPasswordPolicy": "relaxed"}), "AuthPasswordPolicy"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "IdentityProviderCidr": "198.51.100.7/32"}), "parameters.IdentityProviderCidr"),
        # 别的环境（这里的前缀是 other）的证书密钥：主机不能去读它
        (("parameters", {**fakes.launchpad_config()["parameters"], "ConsoleTlsSecretName": "other-v3-entry/launchpad-tls"}), "parameters.ConsoleTlsSecretName"),
        (("parameters", {k: v for k, v in fakes.launchpad_config()["parameters"].items() if k != "UnifiedSignInSecretName"}), "parameters.UnifiedSignInSecretName"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "EntryCaCertificateParameter": "/other/v3/entry/ca-certificate"}), "parameters.EntryCaCertificateParameter"),
        # 数据页面转发的目标必须是这个环境的 COA 入口：别的地址不行，缺了也不行
        (("parameters", {**fakes.launchpad_config()["parameters"], "CoaEntryOrigin": "https://198.51.100.9:8443"}), "parameters.CoaEntryOrigin"),
        (("parameters", {k: v for k, v in fakes.launchpad_config()["parameters"].items() if k != "CoaEntryOrigin"}), "parameters.CoaEntryOrigin"),
        # 控制台端口：NLB 监听的端口要与地址栈给的来源里的端口相同，没给时按 deploy_cn.py 的默认 8443 算
        (("parameters", {**fakes.launchpad_config()["parameters"], "ConsolePort": "9443"}), "parameters.ConsolePort"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "ConsolePort": 9443}), "parameters.ConsolePort"),
        # 身份源的只读函数：别的环境的不行，管理函数不行（主机不该能改账号），缺了也不行（缺了就没人去问"这个人还能不能登录"）
        (("parameters", {**fakes.launchpad_config()["parameters"], "IdentityDirectoryFunctionName": "other-v3-idp-directory"}), "parameters.IdentityDirectoryFunctionName"),
        (("parameters", {**fakes.launchpad_config()["parameters"], "IdentityDirectoryFunctionName": "coa3-v3-idp-init"}), "parameters.IdentityDirectoryFunctionName"),
        (("parameters", {k: v for k, v in fakes.launchpad_config()["parameters"].items() if k != "IdentityDirectoryFunctionName"}), "parameters.IdentityDirectoryFunctionName"),
        # 主机自己的地址：必须就是地址栈给的、COA 被告知的那一个（一半的连接数、控制台带的令牌只认从它来的）；
        # 换成别的地址、只给一半、整项不给都不行
        (("host_address", {"allocation_id": fakes.HOST_ALLOCATION, "ip_address": "203.0.113.99"}), "host_address.ip_address"),
        (("host_address", {"allocation_id": "eipalloc-0ffffffffffffffff", "ip_address": fakes.HOST_IP}), "host_address.allocation_id"),
        (("host_address", {"allocation_id": fakes.CONSOLE_ALLOCATION, "ip_address": fakes.CONSOLE_IP}), "host_address.allocation_id"),
        (("host_address", {"ip_address": fakes.HOST_IP}), "host_address.allocation_id"),
        (("host_address", fakes.HOST_IP), "host_address.allocation_id"),
        (("host_address", None), "host_address.allocation_id"),
    ],
)
def test_validate_checks_the_launchpad_config_against_the_variables(invoke, env_file, tmp_path, change, expected) -> None:
    config = fakes.launchpad_config()
    if change:
        config[change[0]] = change[1]
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    code, result, _ = invoke("validate", "--env-file", env_file(), "--launchpad-config", path)
    if expected is None:
        assert code == EXIT_OK, result
    else:
        assert code == EXIT_REFUSED and any(expected in problem for problem in result["refused"]), result
    assert not TWELVE_DIGITS.search(invoke.raw)


def test_a_config_without_the_host_address_is_refused_for_an_environment_that_was_given_one(invoke, env_file, tmp_path) -> None:
    config = fakes.launchpad_config()
    del config["host_address"]
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    code, result, _ = invoke("validate", "--env-file", env_file(), "--launchpad-config", path)
    assert code == EXIT_REFUSED
    assert [p for p in result["refused"] if "host_address" in p] == [
        "配置的 host_address.allocation_id 不等于变量 LPCOA_HOST_EIP_ALLOCATION_ID",
        "配置的 host_address.ip_address 不等于变量 SCL_LAUNCHPAD_HOST_ADDRESS",
    ]


def test_a_host_stack_that_owns_its_address_has_neither_the_variable_nor_the_config_key(invoke, env_file, tmp_path) -> None:
    """自己持有地址的主机栈：变量里没有主机地址的分配 ID，配置里没有 host_address，照常通过；
    只有一边有就是不一致。这样的环境的配置不能改（状态文件按它的校验值认它）。"""
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(fakes.launchpad_config_without_host_address()), encoding="utf-8")
    code, result, _ = invoke("validate", "--env-file", env_file(LPCOA_HOST_EIP_ALLOCATION_ID=None), "--launchpad-config", path)
    assert code == EXIT_OK, result
    # 配置给了地址，变量里却没有分配 ID
    path.write_text(json.dumps(fakes.launchpad_config()), encoding="utf-8")
    code, result, _ = invoke("validate", "--env-file", env_file(LPCOA_HOST_EIP_ALLOCATION_ID=None), "--launchpad-config", path)
    assert code == EXIT_REFUSED and any("host_address.allocation_id" in p for p in result["refused"]), result
    # AllocateElasticIp 不是预检认的键：deploy_cn.py 读配置时会说它不是主机模板的参数
    assert "AllocateElasticIp" not in (pathlib.Path(cli.__file__).parent / "cli.py").read_text(encoding="utf-8")


# ---- 与另一套环境共用的模型网关密钥对象 ----

SHARED_SECRET = f"arn:aws-cn:secretsmanager:{fakes.REGION}:{fakes.ACCOUNT}:secret:coa-dev-example-shared-key-AbCdEf"


def test_validate_passes_with_the_shared_secret_and_says_what_to_remember(invoke, env_file) -> None:
    code, result, stderr = invoke("validate", "--env-file", env_file(SCL_LLM_API_KEY_SECRET_ARN=SHARED_SECRET), "--step", "3", "--phase", "pre")
    assert code == EXIT_OK and result["ok"] is True
    assert len(result["notes"]) == 1 and "退役时不要把这个对象一起删掉" in result["notes"][0]
    assert "提示：" in stderr
    assert not TWELVE_DIGITS.search(invoke.raw)
    code, result, stderr = invoke("validate", "--env-file", env_file())
    assert code == EXIT_OK and result["notes"] == [] and "提示：" not in stderr


@pytest.mark.parametrize(("step", "phase"), CHECKS)
def test_every_check_runs_with_the_shared_secret(invoke, env_file, world, step, phase) -> None:
    """带着共用的密钥对象，每一步的 pre、post 都照常做完；提醒只出现在说好的那几步。"""
    world.secrets[SHARED_SECRET] = {"Name": "an-existing-object"}
    code, result, _ = invoke(phase, step, "--env-file", env_file(SCL_LLM_API_KEY_SECRET_ARN=SHARED_SECRET), "--execute", "--profile", "p", cloud=True)
    assert code == EXIT_OK, [check for check in result["checks"] if not check["ok"]]
    reminded = any("退役时不要把这个对象一起删掉" in line for line in result["manual"])
    assert reminded is ((step, phase) in cli.SHARED_OBJECT_REMINDERS)
    assert not TWELVE_DIGITS.search(invoke.raw)


def test_no_reminder_when_the_secret_is_the_environments_own(invoke, env_file) -> None:
    for step, phase in sorted(cli.SHARED_OBJECT_REMINDERS):
        _, result, _ = invoke(phase, step, "--env-file", env_file())
        assert not any("退役" in line for line in result["manual"]), (step, phase)


def test_the_shared_secret_must_still_exist(invoke, env_file, world) -> None:
    """放开的只是名字；对象不存在照样不通过（只看元数据）。"""
    code, result, _ = invoke("post", "p", "--env-file", env_file(SCL_LLM_API_KEY_SECRET_ARN=SHARED_SECRET), "--execute", "--profile", "p", cloud=True)
    assert code == EXIT_FAILED
    assert [check["id"] for check in result["checks"] if not check["ok"]] == ["secret.llm_gateway_key"]
    assert not {method for _, method, _ in world.calls} & {"get_secret_value", "batch_get_secret_value"}


def test_snapshot_and_compare_run_with_the_shared_secret(invoke, env_file, tmp_path, world) -> None:
    shared = env_file(SCL_LLM_API_KEY_SECRET_ARN=SHARED_SECRET)
    for name in ("a.json", "b.json"):
        code, _, _ = invoke("snapshot", "--env-file", shared, "--output", tmp_path / name, "--execute", "--profile", "p", cloud=True)
        assert code == EXIT_OK
    # 快照不读任何密钥对象：这套环境读共用的那个对象，不会让比对出差异
    assert not [call for call in world.calls if call[0] == "secretsmanager"]
    code, result, _ = invoke("compare", "--before", tmp_path / "a.json", "--after", tmp_path / "b.json")
    assert code == EXIT_OK and result["ok"] is True


def test_steps_and_variables_list_without_any_file(invoke) -> None:
    code, result, _ = invoke("steps")
    assert code == EXIT_OK and [s["id"] for s in result["steps"]][:7] == ["p", "1", "1n", "2", "3", "4a", "4b"]
    code, result, _ = invoke("variables")
    assert code == EXIT_OK and {"name", "produced_by", "used_by", "optional", "summary"} <= set(result["variables"][0])
    code, text, _ = invoke("template")
    assert code == EXIT_OK and "SCL_PREFIX='<SCL_PREFIX>'" in text


def test_exit_codes_are_distinct() -> None:
    assert (EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_ERROR) == (0, 1, 2, 3)
