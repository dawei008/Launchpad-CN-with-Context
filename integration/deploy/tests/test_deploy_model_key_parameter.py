"""控制台读模型网关的密钥：部署输入可以指向参数库里一个已有的参数（``LPCOA_MODEL_KEY_PARAMETER``）。

模型网关不属于任何一个环境，它的密钥不必为每套环境再存一份。这一项不填时，部署工具写出的配置、查的东西、
说的话里都没有它；填了，名字进控制台的部署配置（主机角色只多读这一个参数），开始之前只读核对这个参数
存在、是 SecureString、用的是账号默认的密钥，从不读它的值；卸载不删它。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from lpcoa_deploy import down as down_module
from lpcoa_deploy import upinput
from lpcoa_preflight import cli, envfile, guard
from test_deploy_init import ACCOUNT, FILLED, REPO, _complete, _seed
from test_deploy_up import PASSWORD, _steps, _untouched, fresh, up, work, write_input  # noqa: F401 - 夹具

NAME = "LPCOA_MODEL_KEY_PARAMETER"
#: 别的环境已经在用的那一个：名字不带这套环境的后缀，别的变量里出现它会被冻结名单拒绝。
GIVEN = "launchpad-litellm-api-key"


def _filled(name: str = GIVEN) -> str:
    return FILLED + f"{NAME}='{name}'\n"


def _config(text: str = FILLED) -> dict[str, Any]:
    settings, values = _complete()
    given = upinput.parse(text)
    values.update(given.given)
    return upinput.launchpad_config(values, given, account=ACCOUNT, profile=None, engine="e.tar.gz")


# ---- 不填：变量、配置、密钥清单里都没有它 ---------------------------------------------------


def test_left_unset_it_is_in_neither_the_variables_the_config_nor_the_secrets() -> None:
    assert NAME not in _seed()
    assert "ModelKeyParameter" not in _config()["parameters"]
    settings = upinput.parse(FILLED)
    assert [(secret.kind, secret.name) for secret in upinput.secrets(settings, _seed())] == [
        ("secret", "coa3-v3-llm-api-key"), ("parameter", "launchpad-console-password-v3"),
    ]  # fmt: skip
    assert guard.shared_object_notes(_seed()) == []
    # 变量清单里它是可选的：一步都不等它
    variable = envfile.BY_NAME[NAME]
    assert variable.optional and variable.produced_by == "环境所有者"


def test_the_template_offers_it_commented_out_and_says_what_it_spares() -> None:
    text = upinput.render_template("coa3", "v3")
    assert f"#{NAME}='<{NAME}>'" in text
    assert text.index("==== 有默认值") < text.index(NAME) < text.index("==== 网络：装进已有的 VPC")
    heading = upinput.MODEL_KEY_HEADING
    assert heading in text and "不改它、不删它" in heading and "launchpad-<提供方名>-v3-api-key" not in heading
    # 模板原样读进来：没填的这一项不算给了
    filled = text
    for key in upinput.REQUIRED:
        filled = filled.replace(f"<{key.name}>", {"SCL_LLM_BASE_URL": "https://llm.example.com/v1", "UP_OPERATOR_CIDR": "203.0.113.7/32"}.get(key.name, "x1"))
    assert NAME not in upinput.parse(filled).given


# ---- 填了：名字进配置，密钥清单多一项 ------------------------------------------------------


def test_the_name_reaches_the_console_config_and_nothing_else_changes() -> None:
    without, named = _config(), _config(_filled())
    assert named["parameters"]["ModelKeyParameter"] == GIVEN
    named["parameters"].pop("ModelKeyParameter")
    assert named == without
    assert _seed(_filled())[NAME] == GIVEN


def test_the_generated_config_and_the_variables_are_checked_against_each_other() -> None:
    settings, values = _complete()
    plain, named = _config(), _config(_filled())
    assert cli.launchpad_config_problems(plain, values) == []
    assert cli.launchpad_config_problems(named, {**values, NAME: GIVEN}) == []
    for config, variables in ((named, values), (plain, {**values, NAME: GIVEN}), (named, {**values, NAME: "another-key"})):
        problems = cli.launchpad_config_problems(config, variables)
        assert problems == [f"配置的 parameters.ModelKeyParameter 不等于变量 {NAME}"], problems


def test_the_real_deploy_script_reads_the_generated_config(tmp_path: pathlib.Path) -> None:
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("deploy_cn_for_model_key", REPO / "launchpad" / "scripts" / "deploy_cn.py")
    assert spec and spec.loader
    try:
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except ImportError as error:
        pytest.skip(f"这个解释器里没有 Launchpad 部署脚本的依赖：{error}")
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(_config(_filled())), encoding="utf-8")
    read = module.read_config(path)
    assert {p["ParameterKey"]: p["ParameterValue"] for p in module.parameters(read)}["ModelKeyParameter"] == GIVEN
    assert module.model_key_settings(read) == {"model_key_parameter": GIVEN}


def test_it_is_a_third_thing_the_operator_stored_and_the_tool_only_looks_at() -> None:
    settings = upinput.parse(_filled())
    secrets = upinput.secrets(settings, _seed(_filled()))
    assert [(secret.kind, secret.name) for secret in secrets] == [
        ("secret", "coa3-v3-llm-api-key"), ("parameter", "launchpad-console-password-v3"), ("parameter", GIVEN),
    ]  # fmt: skip
    assert secrets[2].default_key and not secrets[1].default_key
    assert "默认" in secrets[2].wanted and "默认" not in secrets[1].wanted


# ---- 写法 ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/shared/litellm/key", "不带斜杠的 SSM 参数名"),
        ("a b", "不带斜杠的 SSM 参数名"),
        (f"arn:aws-cn:ssm:cn-northwest-1:{ACCOUNT}:parameter/k", "不带斜杠的 SSM 参数名"),
        ("k" * 129, "不带斜杠的 SSM 参数名"),
        ("launchpad-console-password-v3", "不能和 LPCOA_CONSOLE_PASSWORD_PARAMETER 是同一个参数"),
    ],
)
def test_a_name_the_role_could_not_be_given_is_refused_when_the_input_is_read(value: str, expected: str) -> None:
    problems = guard.static_problems(_seed(_filled(value)))
    assert any(NAME in problem and expected in problem for problem in problems), problems


# ---- 冻结名单：这一项可以指向别的环境在用的参数 ----------------------------------------------


def test_it_may_name_a_parameter_another_environment_uses(values: dict[str, str]) -> None:
    """模型网关不属于任何一个环境：和 COA 一侧的密钥对象一样，这一项不查冻结的名字。同一个名字放进别的变量照旧拒绝。"""
    assert guard.SHARED_OBJECT_VARIABLES == {"SCL_LLM_API_KEY_SECRET_ARN", NAME}
    assert any("LPCOA_CONSOLE_PASSWORD_PARAMETER" in hit for hit in guard.frozen_hits({**values, "LPCOA_CONSOLE_PASSWORD_PARAMETER": GIVEN}))
    values[NAME] = GIVEN
    assert guard.frozen_hits(values) == [] and guard.static_problems(values) == []
    assert guard.require(values).get(NAME) == GIVEN
    assert guard.shared_with_existing(values) == [NAME]


@pytest.mark.parametrize("name", [GIVEN, "litellm-gateway-key", "launchpad-litellm-v3-api-key"])
def test_whatever_it_names_the_operator_is_reminded_the_parameter_is_theirs(values: dict[str, str], name: str) -> None:
    """不论名字里有没有冻结的名字：这个参数是操作者自己的，卸载不删，别的环境在用时也不要删。"""
    values[NAME] = name
    [note] = guard.shared_object_notes(values)
    assert NAME in note and "不改它、不删它" in note and name not in note
    assert note != guard.SHARED_OBJECT_NOTE


# ---- up：开始之前只读核对 ------------------------------------------------------------------


def _stored(account: Any, **changed: str) -> None:
    account.parameters[GIVEN] = {"Value": "（密钥的值：本工具不应当读到它）", "Type": "SecureString", "KeyId": "alias/aws/ssm", **changed}


KEY_PROBLEMS = {
    "it is not there": (lambda a: a.parameters.pop(GIVEN), f"缺少控制台用的模型网关密钥：要一个 SSM 参数，类型 SecureString，用账号默认的密钥 alias/aws/ssm 加密，名字 {GIVEN}"),
    "it is a plain parameter": (lambda a: a.parameters[GIVEN].update(Type="String"), f"控制台用的模型网关密钥的类型不对：参数 {GIVEN} 是 String，应当是 SecureString"),
    "it is under a key of the operator's": (
        lambda a: a.parameters[GIVEN].update(KeyId="alias/team-key"),
        f"控制台用的模型网关密钥：参数 {GIVEN} 是用 alias/team-key 加密的，不是账号默认的密钥 alias/aws/ssm",
    ),
}  # fmt: skip


@pytest.mark.parametrize("problem", sorted(KEY_PROBLEMS))
def test_a_parameter_the_console_could_not_read_is_named_before_anything_is_changed(problem: str, up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:  # noqa: F811
    spoil, message = KEY_PROBLEMS[problem]
    _stored(fresh)
    spoil(fresh)
    write_input(**{NAME: GIVEN})
    code, out, _ = up()
    assert code == 1 and "停在第 2 步 inputs：开始之前的核对没有通过，什么都没有动" in out
    assert message in out
    assert _untouched(fresh) and "store-inputs" not in _steps(work, release)
    assert f"ssm:GetParameter {GIVEN}" not in fresh.calls


def test_a_parameter_that_is_there_passes_and_only_its_metadata_was_asked_for(up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:  # noqa: F811
    _stored(fresh)
    write_input(**{NAME: GIVEN})
    code, out, err = up("--plan")
    assert code == 0, err
    code, out, _ = up()
    assert "开始之前的核对没有通过" not in out
    assert f"ssm:DescribeParameters {GIVEN}" in fresh.calls and f"ssm:GetParameter {GIVEN}" not in fresh.calls
    assert not [call for call in fresh.calls if call.startswith(("ssm:PutParameter", "ssm:DeleteParameter")) and GIVEN in call]
    config = json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))
    assert config["parameters"]["ModelKeyParameter"] == GIVEN


def test_without_it_no_parameter_but_the_password_is_looked_at(up: Any, fresh: Any, work: pathlib.Path) -> None:  # noqa: F811
    up()
    described = [call for call in fresh.calls if call.startswith("ssm:DescribeParameters ") and not call.split(" ", 1)[1].startswith("/")]
    assert set(described) == {f"ssm:DescribeParameters {PASSWORD}"}
    assert "ModelKeyParameter" not in json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))["parameters"]


# ---- 卸载：操作者自己的参数不删 --------------------------------------------------------------


def test_the_uninstall_notice_says_the_named_parameter_is_the_operators_to_keep() -> None:
    plain = down_module.not_to_touch({"LPCOA_CONSOLE_PASSWORD_PARAMETER": PASSWORD})
    named = down_module.not_to_touch({"LPCOA_CONSOLE_PASSWORD_PARAMETER": PASSWORD, NAME: GIVEN})
    assert GIVEN not in "".join(plain) and "名字带着提供方的名字和环境名，以 -api-key 结尾" in plain[2]
    # 填了：多一行，别的几行一字不差
    assert named[:-1] == plain
    assert f"{GIVEN}（{NAME}）" in named[-1] and "卸载不删它" in named[-1] and "别的环境" in named[-1]
    # 整份方案里就是这几行，顺序不变
    from lpcoa_deploy import store  # noqa: PLC0415

    values = {**_seed(_filled()), "SCL_VPC_ID": "vpc-0123456789abcdef0"}
    text = "\n".join(down_module.plan(values, store.Location("coa3", "v3", "cn-northwest-1")))
    assert "\n".join(["不要动的：", *named]) in text


# ---- 预检：只看元数据；主机栈拿到的就是变量里的那个名字 ---------------------------------------


@pytest.fixture
def check(invoke: Any, env_file: Any) -> Any:
    def _check(phase: str, step: str, **changes: str | None) -> tuple[int, list[str], Any]:
        code, result, _ = invoke(phase, step, "--env-file", env_file(**changes), "--execute", "--profile", "p", cloud=True)
        return code, [item["id"] for item in result.get("checks", []) if not item["ok"]], result

    return _check


def _parameter(world: Any, **changed: Any) -> dict[str, Any]:
    return next(row for row in world.parameters if row["Name"] == GIVEN) | changed


def test_prepare_looks_at_the_named_parameters_metadata(check: Any, world: Any) -> None:
    for row in world.parameters:
        if row["Name"] == GIVEN:
            row["KeyId"] = "alias/aws/ssm"
    code, failed, result = check("post", "p", **{NAME: GIVEN})
    assert code == 0 and failed == [], result
    assert "launchpad.model_key_parameter" in [item["id"] for item in result["checks"]]
    methods = {method for _, method, _ in world.calls}
    assert not methods & {"get_secret_value", "get_parameter", "get_parameters", "get_object"}
    # 不给这一项：没有这一条检查
    assert "launchpad.model_key_parameter" not in [item["id"] for item in check("post", "p")[2]["checks"]]


@pytest.mark.parametrize(
    "spoil",
    [
        lambda rows: [row for row in rows if row["Name"] != GIVEN],
        lambda rows: [row | {"Type": "String"} if row["Name"] == GIVEN else row for row in rows],
        lambda rows: [row | {"KeyId": "alias/team-key"} if row["Name"] == GIVEN else row for row in rows],
        lambda rows: [{k: v for k, v in row.items() if k != "KeyId"} if row["Name"] == GIVEN else row for row in rows],
    ],
    ids=["absent", "a plain parameter", "under another key", "no key reported"],
)
def test_a_named_parameter_the_host_could_not_read_fails_prepare(check: Any, world: Any, spoil: Any) -> None:
    world.parameters = spoil([row | {"KeyId": "alias/aws/ssm"} if row["Name"] == GIVEN else row for row in world.parameters])
    code, failed, _ = check("post", "p", **{NAME: GIVEN})
    assert code != 0 and failed == ["launchpad.model_key_parameter"]


HOST_STACK = "launchpad-cn-ec2-v3"


def test_the_host_stack_was_given_the_name_the_variables_hold(check: Any, world: Any) -> None:
    """主机角色读哪个参数是建主机栈时定的。装好之后才往变量里加这一项，栈上没有：说出来，不让它带着一半往下走。"""
    code, failed, result = check("post", "4b")
    assert code == 0 and failed == [], result
    assert "launchpad.host_stack_model_key_parameter" in [item["id"] for item in result["checks"]]
    # 变量里有、栈上没有
    code, failed, result = check("post", "4b", **{NAME: GIVEN})
    assert code != 0 and failed == ["launchpad.host_stack_model_key_parameter"]
    said = next(item for item in result["checks"] if item["id"] == failed[0])
    assert GIVEN in str(said) and "建主机栈时定" in str(said)
    # 栈上有、变量里是同一个
    world.stacks[HOST_STACK]["Parameters"].append({"ParameterKey": "ModelKeyParameter", "ParameterValue": GIVEN})
    assert check("post", "4b", **{NAME: GIVEN})[1] == []
    # 栈上有、变量里没有
    assert check("post", "4b")[1] == ["launchpad.host_stack_model_key_parameter"]
    # 模板带着这个参数、值是空的：就是没给
    world.stacks[HOST_STACK]["Parameters"][-1]["ParameterValue"] = ""
    assert check("post", "4b")[1] == []
