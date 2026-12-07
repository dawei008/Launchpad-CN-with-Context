"""命令行：退出码、默认演练、拒绝名单在创建客户端之前生效、输出。"""

from __future__ import annotations

import json

import pytest
from wiring_fakes import ACCOUNT, AWS_ARGS, BASE_ARGS, PRINCIPAL_ARGS, REGION, check, make_deps

from coa_wiring import cli


def no_clients(args, ids):
    raise AssertionError("不应当创建任何客户端")


def replaced(flag: str, value: str) -> list[str]:
    args = list(BASE_ARGS)
    args[args.index(flag) + 1] = value
    return args


def test_validate_runs_offline(invoke):
    code, document, err = invoke("validate", *BASE_ARGS, deps_factory=no_clients)
    assert code == 0 and document["ok"] and document["mode"] == "read-only" and document["step"] == "validate"
    assert check(document, "gateway_name.not_live")["ok"]
    assert check(document, "gateway_name.not_live")["expected"] == "不是冻结的网关"
    assert "ok=True exit=0" in err


def test_the_help_speaks_of_this_environment_and_names_no_other():
    commands = next(action for action in cli.build_parser()._actions if getattr(action, "choices", None))
    text = "".join(parser.format_help() for parser in commands.choices.values())
    assert "这套环境的数据集上每个工具的参数和期望" in text
    assert not [word for word in ("新环境", "现有环境") if word in text]


LIVE = [
    replaced("--gateway-name", "launchpad-gw"),
    replaced("--coa-prefix", "coa"),
    replaced("--launchpad-env", ""),
    replaced("--runtime-arn", f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa_dev_mcp_svc_launchpad-AbCdEf1234"),
]


@pytest.mark.parametrize("args", LIVE)
@pytest.mark.parametrize("step", ["validate", "precheck", "create-target", "delete-target", "check-killswitch"])
def test_live_identifiers_are_refused_before_any_client_exists(invoke, world, step, args):
    extra = [] if step == "validate" else [*AWS_ARGS, "--execute"] if step not in ("precheck",) else AWS_ARGS
    if step == "delete-target":
        extra += ["--confirm-target-id", "TARGET0001"]
    if step in ("check-killswitch", "create-target"):
        extra += PRINCIPAL_ARGS
    code, document, err = invoke(step, *args, *extra, deps_factory=no_clients)
    assert code == 2 and not document["ok"]
    assert "拒绝运行" in document["error"] and "拒绝运行" in err
    assert world.mutations() == [] and world.mcp_requests == []


def test_default_mode_is_dry_run(invoke, world):
    code, document, _ = invoke("create-target", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS)
    assert code == 0 and document["mode"] == "dry-run" and document["planned"]
    assert world.mutations() == []
    code, document, _ = invoke("create-target", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == 0 and document["mode"] == "execute" and "planned" not in document
    assert world.mutations() == ["create_gateway_target"]


def test_failed_check_exits_1_and_names_the_check(invoke, world):
    world.create_statuses = ["CREATING", "FAILED"]
    code, document, err = invoke("create-target", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == 1 and not document["ok"] and "error" not in document
    assert "target.ready" in err


def test_resolved_live_gateway_exits_2(invoke, world):
    world.gateways[0]["gatewayId"] = "launchpad-gw-0123456789"
    code, document, _ = invoke("create-target", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute")
    assert code == 2 and not check(document, "gateway.id_not_live")["ok"]
    assert world.mutations() == []


def test_cloud_error_exits_3(invoke, world):
    def broken(args, ids):
        deps = make_deps(world)
        deps.sts.get_caller_identity = lambda: (_ for _ in ()).throw(RuntimeError("ExpiredToken"))
        return deps

    code, document, _ = invoke("precheck", *BASE_ARGS, *AWS_ARGS, deps_factory=broken)
    assert code == 3 and document["error"] == "RuntimeError: ExpiredToken" and not document["ok"]


def test_credentials_must_be_chosen_explicitly(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(["precheck", *BASE_ARGS])
    assert exit_info.value.code == 2 and "--profile" in capsys.readouterr().err
    assert cli.build_parser().parse_args(["precheck", *BASE_ARGS, "--profile", "ops"]).profile == "ops"


def test_output_file_and_argument_file(invoke, tmp_path):
    arguments = tmp_path / "v3.args"
    arguments.write_text("\n".join(BASE_ARGS) + "\n", encoding="utf-8")
    output = tmp_path / "result.json"
    code, document, _ = invoke("validate", f"@{arguments}", "--output", str(output), deps_factory=no_clients)
    assert code == 0 and json.loads(output.read_text(encoding="utf-8")) == document


def test_result_lists_inputs_without_optional_ones(invoke):
    _, document, _ = invoke("validate", *BASE_ARGS, deps_factory=no_clients)
    assert set(document["inputs"]) == {"region", "launchpad_env", "gateway_name", "target_name", "runtime_arn", "coa_prefix", "coa_env", "identity_name"}
    _, document, _ = invoke("validate", *BASE_ARGS, *PRINCIPAL_ARGS, deps_factory=no_clients)
    assert {"principal", "namespace_id"} <= set(document["inputs"])


def test_real_client_factory_is_the_default_and_imports_boto3_lazily():
    assert cli.main.__kwdefaults__["deps_factory"] is cli.real_deps
    source = open(cli.__file__, encoding="utf-8").read()
    assert "\nimport boto3" not in source and "    import boto3" in source


# ---- 文件都在检出之外 ----


@pytest.fixture
def checkout(tmp_path):
    """一个假的 git 检出（工作树的 .git 是文件，主检出的是目录；两种都算）。"""
    root = tmp_path / "checkout"
    (root / "integration" / "scripts").mkdir(parents=True)
    (root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    return root


def test_results_are_saved_outside_the_repository_by_default(invoke, output_dir):
    code, document, err = invoke("validate", *BASE_ARGS, deps_factory=no_clients)
    [saved] = list(output_dir.iterdir())
    assert code == 0 and saved.name == "validate-20261201T080002Z.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == document
    assert saved.stat().st_mode & 0o777 == 0o600 and output_dir.stat().st_mode & 0o777 == 0o700
    assert f"结果已存 {saved}" in err
    assert cli.repository_of(saved) is None


def test_the_tool_itself_lives_in_a_checkout(checkout):
    assert cli.repository_of(cli.__file__) is not None
    assert cli.repository_of(checkout / "integration" / "scripts" / "v3.args") == checkout
    assert not cli.DEFAULT_OUTPUT_DIR.startswith(".")  # 默认目录不是相对路径，不会落在当前目录（也就是检出）里


def test_an_output_file_inside_a_checkout_is_refused(invoke, checkout, world):
    target = checkout / "integration" / "scripts" / "create-target.json"
    code, document, err = invoke("create-target", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--execute", "--output", str(target), deps_factory=no_clients)
    assert code == 2 and "git 检出" in document["error"] and "结果没有存成文件" in err
    assert not target.exists() and world.mutations() == []


def test_a_default_output_directory_inside_a_checkout_is_refused(invoke, checkout, monkeypatch):
    monkeypatch.setenv(cli.OUTPUT_DIR_VARIABLE, str(checkout / "results"))
    code, document, _ = invoke("validate", *BASE_ARGS, deps_factory=no_clients)
    assert code == 2 and "git 检出" in document["error"] and not (checkout / "results").exists()


def test_an_argument_file_inside_a_checkout_is_refused_before_it_is_read(invoke, checkout, capsys):
    arguments = checkout / "integration" / "scripts" / "v3.args"
    arguments.write_text("\n".join(BASE_ARGS) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exit_info:
        invoke("validate", f"@{arguments}", deps_factory=no_clients)
    assert exit_info.value.code == 2 and "git 检出" in capsys.readouterr().err


def test_a_fixture_inside_a_checkout_is_refused(invoke, checkout):
    fixture = checkout / "fixture.json"
    fixture.write_text("{}", encoding="utf-8")
    code, document, _ = invoke("smoke-granted", *BASE_ARGS, *PRINCIPAL_ARGS, *AWS_ARGS, "--fixture", str(fixture),
                               "--unpinned-namespace-id", "99999999-8888-4777-8666-555555555555",
                               "--console-url", "https://console.example.internal:8443", "--console-ca-file", "/outside/ca.pem",
                               "--console-workspace", "default", "--idp-issuer", "https://entry.example.internal:8443/idp/realms/platform",
                               "--user-login", "smoke-analyst", "--user-password-parameter", "smoke-analyst-password-v3",
                               deps_factory=no_clients)
    assert code == 2 and "夹具文件" in document["error"] and "git 检出" in document["error"]
