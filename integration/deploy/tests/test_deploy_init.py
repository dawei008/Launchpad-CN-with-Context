"""从零部署的输入：``init`` 生成的模板、读进来之后怎么推出其余的变量、仓库里的常数有没有跟着出处走。不连云。"""

from __future__ import annotations

import io
import pathlib
import re
from typing import Any

import pytest
from lpcoa_deploy import cli as deploy_cli
from lpcoa_deploy import upinput
from lpcoa_preflight import envfile, guard

REPO = pathlib.Path(__file__).resolve().parents[3]
DEPLOY_DIR = REPO / "integration" / "deploy"


def _forbidden(**_: Any) -> Any:
    raise AssertionError("这条命令不应当创建任何客户端")


def _run(*argv: Any, repo: pathlib.Path = REPO) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = deploy_cli.main([str(a) for a in argv], stdout=stdout, stderr=stderr, clients_for=_forbidden, repo=repo)
    return code, stdout.getvalue(), stderr.getvalue()


def test_the_committed_template_is_what_init_writes() -> None:
    assert (DEPLOY_DIR / "up.example.env").read_text(encoding="utf-8") == upinput.render_template()


def test_the_template_asks_for_about_ten_things_and_nothing_a_step_produces() -> None:
    asked = [key.name for key in upinput.REQUIRED]
    assert len(asked) == 7 and len(asked) + len(upinput.DEFAULTED) <= 16
    for key in (*upinput.REQUIRED, *upinput.DEFAULTED, *upinput.LATER):
        # 每一项要么是变量清单里的同名项，要么是 UP_ 开头的；不会是一步产生的或由名字推出的
        assert (key.name in envfile.BY_NAME) != key.name.startswith("UP_"), key.name
        assert key.name not in upinput.NOT_GIVEN, key.name
    # 变量清单里的每一项，要么可以给，要么写明了为什么不用给
    assert set(upinput.NOT_GIVEN) <= set(envfile.BY_NAME)


def test_init_writes_a_private_file_and_says_what_to_store(tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    code, out, err = _run("init", "--coa-prefix", "coa3", "--env", "v3", "--work", work)
    assert code == 0, err
    target = work / "up.env"
    assert oct(target.stat().st_mode & 0o777) == "0o600" and oct(work.stat().st_mode & 0o777) == "0o700"
    text = target.read_text(encoding="utf-8")
    assert "SCL_PREFIX='coa3'" in text and "LPCOA_COA_ENV='v3'" in text
    # 参数的名字是确定的，两样密钥各是什么类型写在文件开头和屏幕上
    for where in (text, out):
        assert "launchpad-console-password-v3" in where and "SecureString" in where and "Secrets Manager" in where
    assert f"up --coa-prefix coa3 --env v3 --tag v$(cat VERSION) --work {work}" in out
    # 再跑一次不覆盖填了一半的文件
    code, _, err = _run("init", "--coa-prefix", "coa3", "--env", "v3", "--work", work)
    assert code == 2 and "已经存在" in err
    assert _run("init", "--coa-prefix", "coa3", "--env", "v3", "--work", work, "--overwrite")[0] == 0


def test_init_refuses_a_frozen_name_and_a_file_inside_the_checkout(tmp_path: pathlib.Path) -> None:
    code, _, err = _run("init", "--coa-prefix", "coa", "--env", "v3", "--work", tmp_path / "w")
    assert code == 2 and "冻结" in err and not (tmp_path / "w").exists()
    code, _, err = _run("init", "--coa-prefix", "coa3", "--env", "v3", "--work", REPO / "integration" / "deploy" / "w")
    assert code == 2 and "仓库之外" in err and not (REPO / "integration" / "deploy" / "w").exists()


def test_a_long_environment_name_needs_a_console_name_given_to_init(tmp_path: pathlib.Path) -> None:
    # 环境名放不进控制台的环境名：init 就拒绝（不写出一份 up 会拒绝的文件），并说怎么给
    code, out, err = _run("init", "--coa-prefix", "coa3", "--env", "prod1", "--work", tmp_path / "w")
    assert code == 2 and out == "" and not (tmp_path / "w").exists()
    assert "LPCOA_LAUNCHPAD_ENV 不是" in err and "1 到 3 个小写字母或数字" in err and "--launchpad-env" in err and "--env 给的 prod1" in err
    # 另给了：那一行是生效的（不带 #），存密码的参数名随它
    code, out, err = _run("init", "--coa-prefix", "coa3", "--env", "prod1", "--launchpad-env", "p3", "--work", tmp_path / "w")
    assert code == 0, err
    text = (tmp_path / "w" / "up.env").read_text(encoding="utf-8")
    assert "\nLPCOA_LAUNCHPAD_ENV='p3'\n" in text and "LPCOA_COA_ENV='prod1'" in text
    assert "launchpad-console-password-<控制台的环境名>" not in text + out
    for where in (text, out):
        assert "launchpad-console-password-p3" in where and "launchpad-console-password-prod1" not in where
    assert f"up --coa-prefix coa3 --env prod1 --tag v$(cat VERSION) --work {tmp_path / 'w'}" in out
    # 生成的文件读进来，控制台的环境名就是另给的那个
    filled = text
    for name, value in (("SCL_LLM_BASE_URL", "https://llm.example.com/v1"), ("UP_LLM_API_KEY_SECRET", "coa3-prod1-llm-api-key"),
                        ("UP_MODEL_LLM", "strong"), ("UP_MODEL_EMBEDDING", "embed"), ("UP_OPERATOR_CIDR", "203.0.113.7/32")):  # fmt: skip
        filled = filled.replace(f"{name}='<{name}>'", f"{name}='{value}'")
    assert upinput.parse(filled).launchpad_env == "p3"
    # 给的和环境名相同：和没给一样，那一行留作注释
    assert upinput.render_template("coa3", "v3", "v3") == upinput.render_template("coa3", "v3")


#: 环境名、另给的控制台环境名（没有就是 None）、拒绝的话里必须有的一句。
REFUSED_NAMES = [
    ("default", None, "LPCOA_LAUNCHPAD_ENV 是 default：这是冻结的 Launchpad 环境名"),
    ("kb", None, "LPCOA_LAUNCHPAD_ENV 是保留名 kb"),
    ("prod1", None, "LPCOA_LAUNCHPAD_ENV 不是"),
    ("prod1", "kb", "LPCOA_LAUNCHPAD_ENV 是保留名 kb"),
    ("prod1", "default", "LPCOA_LAUNCHPAD_ENV 是 default：这是冻结的 Launchpad 环境名"),
    ("prod1", "p3x4", "LPCOA_LAUNCHPAD_ENV 不是"),
    ("abcdefghijklm", "p3", "LPCOA_INTEGRATION_PREFIX 不是"),  # 整合层前缀 lpcoa-<环境名>- 里环境名最多 12 个字符
]


@pytest.mark.parametrize(("env", "console", "said"), REFUSED_NAMES)
def test_init_refuses_a_name_up_would_refuse_with_the_words_up_uses(tmp_path: pathlib.Path, env: str, console: str | None, said: str) -> None:
    extra = ["--launchpad-env", console] if console else []
    code, out, err = _run("init", "--coa-prefix", "coa3", "--env", env, *extra, "--work", tmp_path / "w")
    assert code == 2 and out == "" and not (tmp_path / "w").exists(), out
    assert said in err
    # 同样的名字写进输入文件，up 的那条校验说的是同样的话（逐条相同；init 只在后面多一句怎么办）
    given = {"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": env, **({"LPCOA_LAUNCHPAD_ENV": console} if console else {})}
    values = upinput.seed(upinput.Settings(given=given, up={}), repo=REPO, tag=f"v{(REPO / 'VERSION').read_text().strip()}", commit=COMMIT, account=None)
    by_up = guard.frozen_hits(values) + guard.static_problems(values)
    said_by_init = [line[4:] for line in err.splitlines() if line.startswith("  - ")]
    assert by_up and said_by_init[: len(by_up)] == by_up
    hints = said_by_init[len(by_up) :]
    assert len(hints) == (0 if console else 1) and all("--launchpad-env" in hint for hint in hints)


def test_the_last_group_of_the_template_is_only_for_the_data_smoke() -> None:
    text = upinput.render_template("coa3", "v3")
    heading, _, rest = text.partition(upinput.LATER_HEADING)
    assert rest, "模板里没有末尾那一组的标题"
    # 标题说的是：接线第一次运行就做完，这三项只为读数据的冒烟，可以不填
    assert "只为读数据的冒烟" in upinput.LATER_HEADING and "可以一直不填" in upinput.LATER_HEADING
    assert "接线（建网关目标、通道冒烟、登记工具目录）在第一次运行里就做完" in upinput.LATER_HEADING
    # 标题下面恰好是那三项，都注释着；别的项都在标题之前
    assert [line.split("=")[0] for line in rest.splitlines() if line.startswith("#") and "='<" in line] == [f"#{key.name}" for key in upinput.LATER]
    assert len(upinput.LATER) == 3 and not [key.name for key in upinput.LATER if f"{key.name}=" in heading]
    # 标题的每一行都是注释：生成的文件照旧读得进来
    assert all(line.startswith("#") for line in upinput.LATER_HEADING.splitlines())


def test_the_tool_s_own_description_counts_the_inputs_the_tool_asks_for() -> None:
    """``lpcoa-deploy.md`` 的“输入”一段：说的数目、列的项数和工具一致。"""
    text = (DEPLOY_DIR / "lpcoa-deploy.md").read_text(encoding="utf-8")
    numerals = {3: "三", 7: "七"}
    paragraph = next(block for block in text.split("\n\n") if block.startswith("**输入**"))
    assert f"必填{numerals[len(upinput.REQUIRED)]}项" in paragraph and f"有默认值的{numerals[len(upinput.DEFAULTED)]}项" in paragraph
    assert f"另有{numerals[len(upinput.LATER)]}项只为读数据的冒烟" in paragraph
    required = paragraph.split("必填", 1)[1].split("。", 1)[0]
    assert required.count("、") + 2 == len(upinput.REQUIRED)  # “两个模型名”是两项
    defaulted = paragraph.split("有默认值的", 1)[1].split("。", 1)[0]
    assert defaulted.count("、") + 1 == len(upinput.DEFAULTED)
    assert set(upinput.ADDRESSES_WITHOUT_CREDENTIALS) == {"SCL_LLM_BASE_URL", "LPCOA_MODEL_BASE_URL"} and "模型网关地址里不能带凭证" in paragraph
    # 说明里提到的 up 自己的确认条目，都是工具认的
    from lpcoa_deploy import up as up_module  # noqa: PLC0415

    assert set(re.findall(r"`(up:[a-z-]+)`", text)) == set(up_module.CONFIRMABLE)
    assert "`--launchpad-env`" in text


def _help_of(command: str) -> str:
    [subparsers] = [action for action in deploy_cli.build_parser()._actions if getattr(action, "choices", None) and command in action.choices]  # noqa: SLF001
    return " ".join(subparsers.choices[command].format_help().split())


def test_the_help_of_up_confirm_names_the_items_up_accepts() -> None:
    from lpcoa_deploy import up as up_module  # noqa: PLC0415

    text = _help_of("up")
    confirm = text[text.index("--confirm 条目 ") : text.index("--retry-lost 步骤 ")]
    assert up_module.CONFIRMABLE == ("up:diff-read",)
    for item in up_module.CONFIRMABLE:
        assert item in confirm
    assert "<版本>:<id>" in confirm and "换标签续跑" in confirm
    assert set(re.findall(r"\bup:[a-z-]+", text)) == set(up_module.CONFIRMABLE)  # 帮助里点到的 up 自己的条目只有工具认的这些
    assert "--launchpad-env" in _help_of("init")


def test_the_file_as_generated_is_refused_with_every_missing_item_named() -> None:
    with pytest.raises(guard.Refused) as refused:
        upinput.parse(upinput.render_template("coa3", "v3"))
    missing = [problem for problem in refused.value.problems if problem.startswith("缺 ")]
    assert [problem.split("：")[0] for problem in missing] == [
        "缺 SCL_LLM_BASE_URL", "缺 UP_LLM_API_KEY_SECRET", "缺 UP_MODEL_LLM", "缺 UP_MODEL_EMBEDDING", "缺 UP_OPERATOR_CIDR",
    ]  # fmt: skip
    assert len(refused.value.problems) == 5


FILLED = (
    "SCL_PREFIX='coa3'\nLPCOA_COA_ENV='v3'\nSCL_LLM_BASE_URL='https://llm.example.com/v1'\nUP_LLM_API_KEY_SECRET='coa3-v3-llm-api-key'\n"
    "UP_MODEL_LLM='strong'\nUP_MODEL_EMBEDDING='embed'\nUP_OPERATOR_CIDR='203.0.113.7/32'\n"
)
ACCOUNT, COMMIT = "123456789012", "0123456789abcdef0123456789abcdef01234567"


def _seed(text: str = FILLED, account: str | None = ACCOUNT) -> dict[str, str]:
    return upinput.seed(upinput.parse(text), repo=REPO, tag=f"v{(REPO / 'VERSION').read_text().strip()}", commit=COMMIT, account=account)


def test_seven_inputs_become_every_variable_no_step_has_to_produce() -> None:
    values = _seed()
    # 整组过预检的同一套检查：冻结名单、写法、互相一致
    assert guard.frozen_hits(values) == [] and guard.static_problems(values) == []
    produced = {
        *(name for name, why in upinput.NOT_GIVEN.items() if why in ("由地址栈产生", "由网络这一步产生", "由部署的某一步产生")), "SCL_LLM_API_KEY_SECRET_ARN",
    }  # fmt: skip
    later = {"LPCOA_NAMESPACE_ID", "LPCOA_UNPINNED_NAMESPACE_ID", "LPCOA_MODEL_PROVIDER_NAME", "LPCOA_MODEL_BASE_URL", "LPCOA_MODEL_NAME", "LPCOA_CLASS_SIZE"}
    optional = {variable.name for variable in envfile.VARIABLES if variable.optional}
    missing = set(envfile.BY_NAME) - set(values) - produced - later
    assert missing <= optional and "LPCOA_CONSOLE_WORKSPACE_ID" in values, sorted(missing)
    assert values["LPCOA_INTEGRATION_PREFIX"] == "lpcoa-v3-" and values["LPCOA_LAUNCHPAD_ENV"] == "v3"
    assert values["LPCOA_SERVICE_RUNTIME_NAME"] == "coa3_v3_mcp_svc_launchpad" == guard.Names(values).expected_service_runtime_name
    assert values["LPCOA_GATEWAY_ROLE_ARN"] == f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1-v3"
    assert values["LPCOA_LAUNCHPAD_RELEASE_BUCKET"] == f"lpcoa-v3-release-{ACCOUNT}-cn-northwest-1"
    assert values["LPCOA_IDP_DIRECTORY_FUNCTION"] == "coa3-v3-idp-directory"
    assert (values["SCL_DATA_RETENTION"], values["SCL_QUERY_TRACE_HISTORY"], values["LPCOA_CONSOLE_ADMIN_USER"]) == ("retain", "true", "local-admin")
    # 不连云时（--plan）不含要账号 ID 才写得出的两项，别的相同
    offline = _seed(account=None)
    assert set(values) - set(offline) == {"LPCOA_GATEWAY_ROLE_ARN", "LPCOA_LAUNCHPAD_RELEASE_BUCKET"}


def test_a_default_can_be_overridden_and_a_produced_value_cannot() -> None:
    values = _seed(FILLED + "LPCOA_CALLS_PER_MINUTE='60'\nLPCOA_LAUNCHPAD_ENV='p3'\nSCL_IDP_ADMIN_USERNAME='root.admin'\nLPCOA_IDENTITY_NAME='console'\n")
    assert values["LPCOA_CALLS_PER_MINUTE"] == "60" and values["LPCOA_GATEWAY_NAME"] == "launchpad-gw-p3"
    assert values["LPCOA_CONSOLE_PASSWORD_PARAMETER"] == "launchpad-console-password-p3" and values["SCL_IDP_ADMIN_USERNAME"] == "root.admin"
    assert values["LPCOA_SERVICE_RUNTIME_NAME"] == "coa3_v3_mcp_svc_console" and guard.static_problems(values) == []
    for name in sorted(upinput.NOT_GIVEN):
        with pytest.raises(guard.Refused) as refused:
            upinput.parse(FILLED + f"{name}='x'\n")
        assert f"{name} 不用给" in refused.value.problems[0]


def test_the_file_named_in_a_refusal_stands_apart_from_the_chinese_around_it() -> None:
    """文件名两边各空一格（“从 old-up.env 里”）；没有文件名时说“从输入文件里”，不空格。"""
    name = sorted(upinput.NOT_GIVEN)[0]
    for source, expected in (("old-up.env", "从 old-up.env 里去掉这一行"), (None, "从输入文件里去掉这一行")):
        for line in (f"{name}='x'\n", "LPCOA_NO_SUCH_INPUT='x'\n"):
            with pytest.raises(guard.Refused) as refused:
                upinput.parse(FILLED + line, **({"source": source} if source else {}))
            assert refused.value.problems[0].endswith(expected), refused.value.problems[0]


def test_the_secret_is_named_never_given() -> None:
    for bad in ("sk-live-0123456789 abcdef", "arn:aws-cn:s3:::bucket"):
        with pytest.raises(guard.Refused) as refused:
            upinput.parse(FILLED.replace("coa3-v3-llm-api-key", bad))
        assert "不是 Secrets Manager 对象的名字或 ARN" in refused.value.problems[0]
    arn = f"arn:aws-cn:secretsmanager:cn-northwest-1:{ACCOUNT}:secret:shared/llm-key-AbCdEf"
    settings = upinput.parse(FILLED.replace("coa3-v3-llm-api-key", arn))
    kinds = [(secret.kind, secret.name) for secret in upinput.secrets(settings, _seed())]
    assert kinds == [("secret", arn), ("parameter", "launchpad-console-password-v3")]


def test_the_models_file_has_the_keys_the_config_script_requires() -> None:
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("cn_deploy_config", REPO / "coa" / "scripts" / "cn_deploy_config.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    models = upinput.parse(FILLED + "UP_MODEL_FAST='cheap'\nUP_MODEL_EMBEDDING_DIMENSIONS='768'\n").models
    assert module.validate_models(dict(models)) == models and set(module.REQUIRED_MODEL_KEYS) <= set(models)
    assert (models["bedrockLlmModelId"], models["bedrockChatModelId"], models["bedrockEmbedDimensions"]) == ("strong", "cheap", 768)


# ---- 仓库里的常数：出处改了，这里要跟着红 ---------------------------------------------------


def test_every_build_input_of_this_release_has_a_known_source() -> None:
    readme = (REPO / "platform" / "buildhost" / "README.md").read_text(encoding="utf-8")
    rows = upinput.build_inputs(REPO)
    assert len(rows) == len((REPO / upinput.BUILD_INPUTS_SUMS).read_text(encoding="utf-8").split("\n")) - 1 == 3
    for relative, digest, url in rows:
        assert url in readme, url  # 下载地址就是构建主机说明里那一条 curl 的地址
        assert f"{digest}  {relative}" in (REPO / upinput.BUILD_INPUTS_SUMS).read_text(encoding="utf-8")


def test_the_image_variables_are_the_ones_the_documents_give() -> None:
    readme = (REPO / "platform" / "buildhost" / "README.md").read_text(encoding="utf-8")
    setup = (REPO / "coa" / "docs" / "cn" / "interfaces" / "dev-setup.md").read_text(encoding="utf-8")
    values = upinput.image_variables(REPO)
    assert set(values) == {variable.name for variable in envfile.VARIABLES if variable.group.startswith("COA 的区内构建输入")}
    for name in ("SCL_IMAGE_SPACY_MODEL_URL", "SCL_IMAGE_TORCH_FIND_LINKS"):
        assert f'export {name}="{values[name]}"' in readme, name
    assert f"export SCL_IMAGE_ONTOP_BASE={values['SCL_IMAGE_ONTOP_BASE']}" in readme
    for name in ("SCL_IMAGE_PIP_INDEX_URL", "SCL_IMAGE_NGINX_IMAGE", "SCL_IMAGE_MAVEN_BASE", "SCL_BUNDLING_PIP_INDEX_URL"):
        assert f"export {name}={values[name]}" in setup, name
    assert values["SCL_IMAGE_TORCH_INDEX_URL"] == values["SCL_IMAGE_PIP_INDEX_URL"]


def test_the_gateway_role_name_is_the_one_the_base_stack_gives() -> None:
    source = (REPO / "launchpad" / "infra" / "stacks" / "base_stack.py").read_text(encoding="utf-8")
    assert 'role_name=name(regional_role_name("launchpad-gateway-role", self.region))' in source


# ---- 推出来的东西过真的下层校验（不是桩）---------------------------------------------------


def _complete() -> tuple[upinput.Settings, dict[str, str]]:
    """部署走到 Launchpad 之前的那一刻知道的全部变量：种子，加地址栈、网络这一步、阶段一和建服务身份各自产生的。"""
    settings = upinput.parse(FILLED)
    values = _seed()
    values.update(
        {
            "SCL_ENTRY_EIP_ALLOCATION_ID": "eipalloc-0123456789abcdef0", "SCL_ENTRY_IP_ADDRESS": "203.0.113.10",
            "SCL_LAUNCHPAD_ORIGIN": "https://203.0.113.11:8443", "SCL_LAUNCHPAD_HOST_ADDRESS": "203.0.113.12",
            "LPCOA_CONSOLE_EIP_ALLOCATION_ID": "eipalloc-0aaaabbbbccccdddd", "LPCOA_CONSOLE_IP_ADDRESS": "203.0.113.11",
            "LPCOA_ENTRY_ORIGIN": "https://203.0.113.10:8443", "LPCOA_HOST_EIP_ALLOCATION_ID": "eipalloc-0ccccdddd00001111",
            "SCL_LLM_API_KEY_SECRET_ARN": f"arn:aws-cn:secretsmanager:cn-northwest-1:{ACCOUNT}:secret:coa3-v3-llm-api-key-AbCdEf",
            "LPCOA_IDP_EGRESS_CIDR": "203.0.113.50/32", "LPCOA_SERVICE_PRINCIPAL": "11111111-2222-3333-4444-5555aaaa6666",
            "SCL_VPC_ID": "vpc-0123456789abcdef0", "SCL_VPC_CIDR_BLOCK": "10.1.0.0/16", "SCL_VPC_AZS": "cn-northwest-1a,cn-northwest-1b",
            "SCL_VPC_PUBLIC_SUBNET_IDS": "subnet-0aaaaaaaaaaaaaaa1,subnet-0aaaaaaaaaaaaaaa2",
            "SCL_VPC_PRIVATE_SUBNET_IDS": "subnet-0bbbbbbbbbbbbbbb1,subnet-0bbbbbbbbbbbbbbb2",
            "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS": "rtb-0ccccccccccccccc1,rtb-0ccccccccccccccc2",
            "SCL_EXECUTE_API_VPC_ENDPOINT_ID": "vpce-0123456789abcdef0", "LPCOA_S3_PREFIX_LIST_ID": "pl-0123456789abcdef0",
        }
    )  # fmt: skip
    values["SCL_MCP_SERVICE_IDENTITIES"] = upinput.service_identities(values)
    return settings, values


def _preflight(*argv: Any) -> tuple[int, str]:
    from lpcoa_preflight import cli as preflight_cli  # noqa: PLC0415

    stdout, stderr = io.StringIO(), io.StringIO()
    code = preflight_cli.main([str(a) for a in argv], stdout=stdout, stderr=stderr, clients_for=_forbidden)
    return code, stdout.getvalue() + stderr.getvalue()


def test_what_is_derived_passes_the_real_preflight_validation_at_every_step_before_the_wiring(tmp_path: pathlib.Path) -> None:
    from lpcoa_deploy import hostenv  # noqa: PLC0415

    settings, values = _complete()
    env_file = tmp_path / "inputs.env"
    env_file.write_text(hostenv.render(values, "/coa3/v3/deploy/inputs"), encoding="utf-8")
    for step, phase in (("p", "post"), ("1", "post"), ("2", "pre"), ("2", "post"), ("3", "post"), ("5b", "post"), ("4a", "pre"), ("5c", "pre"), ("4b", "pre"), ("4b", "post"), ("4a", "post")):
        code, said = _preflight("validate", "--env-file", env_file, "--step", step, "--phase", phase)
        assert code == 0, (step, phase, said)
    # 专用 runtime 的 ARN 是阶段二产生的：有了它，之后的每一步也都齐了
    values["LPCOA_SERVICE_RUNTIME_ARN"] = f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:{ACCOUNT}:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234"
    env_file.write_text(hostenv.render(values, "/coa3/v3/deploy/inputs"), encoding="utf-8")
    for step, phase in (("5c", "post"), ("5d", "post"), ("5e", "pre"), ("5e", "post")):
        code, said = _preflight("validate", "--env-file", env_file, "--step", step, "--phase", phase)
        assert code == 0, (step, phase, said)
    # 接线要数据域：没有给之前，预检自己也说还缺它
    code, said = _preflight("validate", "--env-file", env_file, "--step", "5p", "--phase", "pre")
    assert code == 2 and "LPCOA_NAMESPACE_ID" in said


def test_the_generated_launchpad_config_passes_the_real_validators(tmp_path: pathlib.Path) -> None:
    import importlib.util  # noqa: PLC0415
    import json  # noqa: PLC0415

    from lpcoa_deploy import hostenv  # noqa: PLC0415

    settings, values = _complete()
    engine = tmp_path / "launchpad-policy-engine-0.1.0-aarch64.tar.gz"
    config = upinput.launchpad_config(values, settings, account=ACCOUNT, profile="operator", engine=str(engine))
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    env_file = tmp_path / "inputs.env"
    env_file.write_text(hostenv.render(values, "/coa3/v3/deploy/inputs"), encoding="utf-8")
    # 预检：配置与变量逐项一致
    code, said = _preflight("validate", "--env-file", env_file, "--step", "4b", "--phase", "pre", "--launchpad-config", path)
    assert code == 0, said
    # Launchpad 的部署脚本自己读配置时的全部检查（主机模板的参数名、统一登录的四个名字、两个地址）
    spec = importlib.util.spec_from_file_location("deploy_cn_for_test", REPO / "launchpad" / "scripts" / "deploy_cn.py")
    assert spec and spec.loader
    try:
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except ImportError as error:
        pytest.skip(f"这个解释器里没有 Launchpad 部署脚本的依赖：{error}")
    read = module.read_config(path)
    assert read["environment"] == "v3" and read["engine_artifact"] == str(engine) and "profile" in read
    # 没有给配置名（用环境里的凭证）时不写 profile：脚本用默认的凭证链
    assert "profile" not in upinput.launchpad_config(values, settings, account=ACCOUNT, profile=None, engine=str(engine))
