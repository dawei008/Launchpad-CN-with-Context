"""拒绝名单和变量之间的一致性。"""

from __future__ import annotations

import importlib
import json
import pathlib

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import envfile, guard


def test_the_filled_example_passes(values: dict[str, str]) -> None:
    names = guard.require(values)
    assert names.addresses_stack == "lpcoa-v3-addresses"
    assert names.buildhost_stack == "lpcoa-v3-buildhost"
    assert names.coa_stack("identity") == "coa3-v3-identity"
    assert names.expected_service_runtime_name == "coa3_v3_mcp_svc_launchpad"
    assert names.service_output == "ServiceLaunchpadRuntimeArn"
    assert names.service_runtime_id == "coa3_v3_mcp_svc_launchpad-AbCdEf1234"
    assert names.gateway_role_name == "launchpad-gateway-role-cn-northwest-1-v3"
    assert names.account_ids() == {fakes.ACCOUNT}


def test_an_untouched_template_is_not_refused() -> None:
    """占位符不是冻结环境的名字；没填只在具体步骤要用时才拒绝。"""
    assert guard.frozen_hits({"SCL_PREFIX": "<SCL_PREFIX>", "LPCOA_LAUNCHPAD_ENV": "<LPCOA_LAUNCHPAD_ENV>"}) == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        # COA：前缀 coa，不论环境名
        ("SCL_PREFIX", "coa"),
        ("SCL_PREFIX", "COA"),
        ("SCL_PREFIX", "coa-x"),
        ("SCL_PREFIX", "coa_x"),
        ("LPCOA_SERVICE_RUNTIME_NAME", "coa_dev_mcp_svc_launchpad"),
        # 冻结前缀下的 runtime 整族，不只是 coa_dev_…（名单的规则 coa_runtime_name_frozen）
        ("LPCOA_SERVICE_RUNTIME_NAME", "coa_v2_mcp_svc_launchpad"),
        ("LPCOA_SERVICE_RUNTIME_NAME", "COA_x_context_manager"),
        ("LPCOA_SERVICE_RUNTIME_ARN", f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:{fakes.ACCOUNT}:runtime/coa_v9_mcp_svc_launchpad-AbCdEf1234"),
        ("LPCOA_SERVICE_RUNTIME_ARN", f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:{fakes.ACCOUNT}:runtime/coa_dev_mcp_svc_launchpad-AbCdEf1234"),
        ("LPCOA_LAUNCHPAD_RELEASE_BUCKET", "coa-testdata-bucket"),
        ("LPCOA_INTEGRATION_PREFIX", "coa-builder"),
        ("SCL_LLM_BASE_URL", "https://x.example.com/coa/config"),
        # Launchpad：空环境名、default，不带后缀的名字
        ("LPCOA_LAUNCHPAD_ENV", ""),
        ("LPCOA_LAUNCHPAD_ENV", "default"),
        ("LPCOA_GATEWAY_NAME", "launchpad-gw"),
        ("LPCOA_GATEWAY_NAME", "launchpad-gw-abcdefghij"),
        ("LPCOA_LAUNCHPAD_STACK_NAME", "launchpad-cn-ec2"),
        ("LPCOA_LAUNCHPAD_STACK_NAME", "launchpad-base"),
        ("LPCOA_LAUNCHPAD_STACK_NAME", "launchpad-memory-domain"),
        ("LPCOA_GATEWAY_ROLE_ARN", f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1"),
        ("LPCOA_CONSOLE_PASSWORD_PARAMETER", "launchpad-litellm-api-key"),
    ],
)
def test_a_frozen_name_in_any_variable_is_refused(values: dict[str, str], name: str, value: str) -> None:
    values[name] = value
    hits = guard.frozen_hits(values)
    assert hits and any(name in hit for hit in hits)
    with pytest.raises(guard.Refused) as refusal:
        guard.require(values)
    assert refusal.value.problems[0] == hits[0]  # 拒绝名单的命中排在最前


# 编的名字：形状像另一套 COA 环境的一个密钥对象。
SHARED_SECRET = f"arn:aws-cn:secretsmanager:{fakes.REGION}:{fakes.ACCOUNT}:secret:coa-dev-example-shared-key-AbCdEf"


def test_the_model_gateway_secret_may_be_another_environments_object(values: dict[str, str]) -> None:
    """模型网关不属于任何一个环境：只有这一项可以指向名字带别的环境名字的对象。"""
    values["SCL_LLM_API_KEY_SECRET_ARN"] = SHARED_SECRET
    assert guard.frozen_hits(values) == []
    assert guard.static_problems(values) == []
    assert guard.require(values).get("SCL_LLM_API_KEY_SECRET_ARN") == SHARED_SECRET
    assert guard.shared_with_existing(values) == ["SCL_LLM_API_KEY_SECRET_ARN"]
    assert guard.shared_object_notes(values) == [guard.SHARED_OBJECT_NOTE]
    assert fakes.ACCOUNT not in guard.SHARED_OBJECT_NOTE and "example-shared" not in guard.SHARED_OBJECT_NOTE


def test_a_secret_of_its_own_needs_no_reminder(values: dict[str, str]) -> None:
    assert guard.shared_with_existing(values) == [] and guard.shared_object_notes(values) == []


def test_the_exception_is_the_model_gateways_key_only(values: dict[str, str]) -> None:
    """同一个名字放进别的任何变量，照旧拒绝。可以共用的只有模型网关的密钥：数据服务读的对象，和控制台读的参数。"""
    assert guard.SHARED_OBJECT_VARIABLES == {"SCL_LLM_API_KEY_SECRET_ARN", "LPCOA_MODEL_KEY_PARAMETER"}
    name = SHARED_SECRET.rsplit(":", 1)[-1]
    from lpcoa_preflight import envfile  # noqa: PLC0415

    for variable in envfile.VARIABLES:
        if variable.name in guard.SHARED_OBJECT_VARIABLES:
            continue
        for value in (SHARED_SECRET, name):
            hits = guard.frozen_hits({**values, variable.name: value})
            assert any(variable.name in hit for hit in hits), (variable.name, value)
    # 带着共用的密钥对象，别的变量里的冻结名字仍然排在拒绝的最前面
    with pytest.raises(guard.Refused) as refusal:
        guard.require({**values, "SCL_LLM_API_KEY_SECRET_ARN": SHARED_SECRET, "LPCOA_GATEWAY_NAME": "launchpad-gw"})
    assert "LPCOA_GATEWAY_NAME" in refusal.value.problems[0]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("coa-dev-example-shared-key", "不是 Secrets Manager 密钥的 ARN"),  # 只有名字，不是 ARN
        (SHARED_SECRET.replace("arn:aws-cn:", "arn:aws:"), "分区"),
        (SHARED_SECRET.replace(fakes.REGION, "cn-north-1"), "区域"),
        (SHARED_SECRET.replace(":secretsmanager:", ":ssm:"), "不是 Secrets Manager 密钥的 ARN"),
        (SHARED_SECRET.replace(fakes.ACCOUNT, "111122223333"), "不止一个账号"),
    ],
)
def test_the_shared_secret_is_still_checked_for_everything_else(values: dict[str, str], value: str, expected: str) -> None:
    values["SCL_LLM_API_KEY_SECRET_ARN"] = value
    assert guard.frozen_hits(values) == []
    assert any(expected in problem for problem in guard.static_problems(values)), guard.static_problems(values)


@pytest.fixture
def own_list(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    """操作者自己的名单，名字都是编的。读它的是导入时的那一次，所以换了名单要重新导入。"""
    path = tmp_path / "own.json"
    path.write_text(json.dumps({
        "launchpad": {"env_names": ["x9"]},
        "names": ["acme-lab-gateway"],
        "substrings": ["acme/old-branch"],
    }), encoding="utf-8")
    monkeypatch.setenv("LPCOA_FROZEN_ENVIRONMENTS", str(path))
    importlib.reload(guard)
    yield path
    monkeypatch.undo()
    importlib.reload(guard)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LPCOA_LAUNCHPAD_ENV", "x9"),
        ("LPCOA_GATEWAY_NAME", "acme-lab-gateway"),
        ("LPCOA_GATEWAY_NAME", "ACME-Lab-Gateway"),
        ("LPCOA_RELEASE_TAG", "acme/old-branch"),
    ],
)
def test_what_the_operators_own_list_names_is_refused_and_only_with_that_list(values: dict[str, str], name: str, value: str, request) -> None:
    values[name] = value
    assert guard.frozen_hits(values) == []                     # 仓库里的名单不认得这些名字
    assert "没有操作者自己的名单" not in guard.frozen_sources() and "frozen-environments.example.json" in guard.frozen_sources()
    path = request.getfixturevalue("own_list")
    hits = guard.frozen_hits(values)
    assert hits and any(name in hit for hit in hits)
    assert str(path) in guard.frozen_sources() and "它加了 3 项" in guard.frozen_sources()


def test_the_service_identity_json_is_searched_too(values: dict[str, str]) -> None:
    identities = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    identities[0]["callerRoleArn"] = f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1"
    values["SCL_MCP_SERVICE_IDENTITIES"] = json.dumps(identities)
    assert any("SCL_MCP_SERVICE_IDENTITIES" in hit for hit in guard.frozen_hits(values))


@pytest.mark.parametrize(
    ("value", "frozen"),
    [
        ("coa", False),  # 网关目标名就叫 coa
        ("coa3-v3-identity", False),
        ("coa3_v3_mcp_svc_launchpad", False),
        ("launchpad-gw-v3", False),
        ("launchpad-base-v3", False),
        ("launchpad-gateway-role-cn-northwest-1-v3", False),
        ("launchpad-litellm-v3-api-key", False),
        ("launchpad-coa-cn.git", False),
        ("coa-dev", True),
        ("coa-dev-sources", True),
        ("lp-memory-cn-northwest-1", True),
        ("launchpad-cn-ops-cn-northwest-1", True),
    ],
)
def test_names_of_the_new_environment_are_not_mistaken_for_frozen_ones(value: str, frozen: bool) -> None:
    assert bool(guard.frozen_hits({"LPCOA_TARGET_NAME": value})) is frozen


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"LPCOA_REGION": "us-east-1"}, "LPCOA_REGION"),
        ({"LPCOA_INTEGRATION_PREFIX": "lpcoa-v3"}, "LPCOA_INTEGRATION_PREFIX"),
        ({"LPCOA_INTEGRATION_PREFIX": "lpcoa-x9-"}, "构建主机"),
        ({"SCL_DATA_RETENTION": "keep"}, "SCL_DATA_RETENTION"),
        # 身份源（可选）：这份预检只覆盖随产品部署的那一个；external 明说不覆盖，写错的值不当默认值
        ({"SCL_IDENTITY_PROVIDER": "external"}, "只覆盖随产品部署的身份源"),
        ({"SCL_IDENTITY_PROVIDER": "external"}, "coa/docs/cn/interfaces/external-idp.md"),
        ({"SCL_IDENTITY_PROVIDER": "External"}, "只能是 bundled 或 external"),
        ({"SCL_IDENTITY_PROVIDER": "keycloak"}, "只能是 bundled 或 external"),
        # 主机自己的地址（可选）：是个 IPv4 地址，不是入口的，也不是控制台的
        ({"SCL_LAUNCHPAD_HOST_ADDRESS": "console.example.com"}, "SCL_LAUNCHPAD_HOST_ADDRESS"),
        ({"SCL_LAUNCHPAD_HOST_ADDRESS": fakes.ENTRY_IP}, "SCL_LAUNCHPAD_HOST_ADDRESS"),
        ({"SCL_LAUNCHPAD_HOST_ADDRESS": fakes.good_values()["LPCOA_CONSOLE_IP_ADDRESS"]}, "SCL_LAUNCHPAD_HOST_ADDRESS"),
        # 主机能调的只能是本环境的只读函数：管理函数、别的环境的、带 ARN 的都不行
        ({"LPCOA_IDP_DIRECTORY_FUNCTION": "coa3-v3-idp-init"}, "LPCOA_IDP_DIRECTORY_FUNCTION"),
        ({"LPCOA_IDP_DIRECTORY_FUNCTION": "other-v3-idp-directory"}, "LPCOA_IDP_DIRECTORY_FUNCTION"),
        ({"LPCOA_IDP_DIRECTORY_FUNCTION": "arn:aws-cn:lambda:cn-northwest-1:111122223333:function:coa3-v3-idp-directory"}, "LPCOA_IDP_DIRECTORY_FUNCTION"),
        # 证书的两个代数和换 CA 的确认（都可选）：短标记；确认的必须是要部署的那一代
        ({"SCL_ENTRY_CERTIFICATE_GENERATION": "second one"}, "SCL_ENTRY_CERTIFICATE_GENERATION"),
        ({"SCL_ENTRY_CERTIFICATE_GENERATION": "-2"}, "SCL_ENTRY_CERTIFICATE_GENERATION"),
        ({"SCL_ENTRY_CA_GENERATION": "x" * 33}, "SCL_ENTRY_CA_GENERATION"),
        ({"SCL_ENTRY_CA_REPLACE_CONFIRM": "yes!"}, "SCL_ENTRY_CA_REPLACE_CONFIRM"),
        ({"SCL_ENTRY_CA_GENERATION": "2", "SCL_ENTRY_CA_REPLACE_CONFIRM": "3"}, "确认的不是这一代"),
        ({"SCL_ENTRY_CA_REPLACE_CONFIRM": "2"}, "确认的不是这一代"),  # 没填代数就是 1
        ({"SCL_EXPECT_COMMIT": "v1.0.8"}, "SCL_EXPECT_COMMIT"),
        # 发布标签：v 加 X.Y.Z，按日期的写法、分支名、提交号、不带 v 的版本号都不是
        ({"LPCOA_RELEASE_TAG": "cn-v2026.11.30"}, "LPCOA_RELEASE_TAG 不是发布标签的写法"),
        ({"LPCOA_RELEASE_TAG": "main"}, "LPCOA_RELEASE_TAG 不是发布标签的写法：v 加 X.Y.Z（例如 v1.0.8），由 make release-tag 打出并打印"),
        ({"LPCOA_RELEASE_TAG": fakes.RELEASE_TAG[1:]}, "LPCOA_RELEASE_TAG 不是发布标签的写法"),
        ({"LPCOA_RELEASE_TAG": fakes.RELEASE_TAG + "-rc1"}, "LPCOA_RELEASE_TAG 不是发布标签的写法"),
        ({"LPCOA_RELEASE_TAG": "0123456789abcdef0123456789abcdef01234567"}, "LPCOA_RELEASE_TAG 不是发布标签的写法"),
        ({"LPCOA_RELEASE_TAG": "v0.3.11"}, "LPCOA_RELEASE_TAG 不是发布标签的写法"),
        # 写法对，但不是这份检出的版本
        ({"LPCOA_RELEASE_TAG": "v999.0.0"}, "这份检出的 VERSION 是"),
        ({"SCL_EXPECT_COMMIT": "0123456"}, "SCL_EXPECT_COMMIT"),
        ({"LPCOA_LAUNCHPAD_ENV": "kb"}, "保留名"),
        ({"LPCOA_LAUNCHPAD_ENV": "prod"}, "LPCOA_LAUNCHPAD_ENV"),
        ({"SCL_VPC_CIDR": "10.1.0.1/16"}, "SCL_VPC_CIDR"),
        ({"LPCOA_CONSOLE_IP_ADDRESS": fakes.ENTRY_IP}, "同一个地址"),
        ({"LPCOA_CONSOLE_EIP_ALLOCATION_ID": fakes.ENTRY_ALLOCATION}, "同一个分配 ID"),
        ({"SCL_LAUNCHPAD_ORIGIN": f"https://{fakes.ENTRY_IP}:8443"}, "SCL_LAUNCHPAD_ORIGIN"),
        ({"LPCOA_ENTRY_ORIGIN": "http://entry.example.com"}, "LPCOA_ENTRY_ORIGIN"),
        ({"LPCOA_GATEWAY_NAME": "launchpad-gw-x9"}, "LPCOA_GATEWAY_NAME"),
        ({"LPCOA_CONSOLE_PASSWORD_PARAMETER": "lpcoa-v3-console-password"}, "LPCOA_CONSOLE_PASSWORD_PARAMETER"),
        ({"LPCOA_CONSOLE_PASSWORD_PARAMETER": "launchpad-console-password"}, "LPCOA_CONSOLE_PASSWORD_PARAMETER"),
        ({"LPCOA_LAUNCHPAD_STACK_NAME": "launchpad-cn-ec2-s1"}, "LPCOA_LAUNCHPAD_STACK_NAME"),
        ({"LPCOA_GATEWAY_ROLE_ARN": f"arn:aws:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1-v3"}, "分区"),
        ({"LPCOA_GATEWAY_ROLE_ARN": f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1-s1"}, "角色名"),
        ({"LPCOA_GATEWAY_ROLE_ARN": "arn:aws-cn:iam::111122223333:role/launchpad-gateway-role-cn-northwest-1-v3"}, "不止一个账号"),
        ({"LPCOA_SERVICE_RUNTIME_NAME": "coa3_v3_mcp_svc_other"}, "LPCOA_SERVICE_RUNTIME_NAME"),
        ({"LPCOA_SERVICE_RUNTIME_ARN": fakes.RUNTIME_ARN.replace("cn-northwest-1", "cn-north-1")}, "区域"),
        ({"LPCOA_SERVICE_PRINCIPAL": "not-a-uuid"}, "LPCOA_SERVICE_PRINCIPAL"),
        ({"LPCOA_CALLS_PER_MINUTE": "0"}, "LPCOA_CALLS_PER_MINUTE"),
        ({"LPCOA_CALLS_PER_MINUTE": "120"}, "callsPerMinute"),
        # 开放哪个数据域不是部署配置：配置里带着它就拒绝，并说数据域写在哪里。
        ({"SCL_MCP_SERVICE_IDENTITIES": fakes.good_values()["SCL_MCP_SERVICE_IDENTITIES"].replace('"principal"', f'"namespaces":["{fakes.NAMESPACE}"],"principal"')}, "把这一项去掉；数据域由 5p（coa-wiring set-namespaces）写进服务身份的控制项"),
        ({"LPCOA_NAMESPACE_ID": "ns-demo"}, "LPCOA_NAMESPACE_ID"),
        ({"LPCOA_UNPINNED_NAMESPACE_ID": "ns-other"}, "LPCOA_UNPINNED_NAMESPACE_ID"),
        ({"LPCOA_UNPINNED_NAMESPACE_ID": fakes.NAMESPACE}, "LPCOA_UNPINNED_NAMESPACE_ID"),
        ({"LPCOA_SERVICE_PRINCIPAL": "99999999-2222-3333-4444-5555aaaa6666"}, "principal"),
        ({"SCL_MCP_SERVICE_IDENTITIES": "[{]"}, "JSON"),
        ({"SCL_MCP_SERVICE_IDENTITIES": "[]"}, "恰好一个"),
        ({"SCL_QUERY_TRACE_HISTORY": "on"}, "SCL_QUERY_TRACE_HISTORY"),
        ({"LPCOA_CONSOLE_PASSWORD_PARAMETER": "/path/with/slash-v3"}, "LPCOA_CONSOLE_PASSWORD_PARAMETER"),
    ],
)
def test_inconsistent_or_malformed_values_are_refused(values: dict[str, str], changes: dict[str, str], expected: str) -> None:
    values.update(changes)
    problems = guard.static_problems(values)
    assert any(expected in problem for problem in problems), problems


def test_the_refusal_of_namespaces_ends_with_where_they_are_written(values: dict[str, str]) -> None:
    values["SCL_MCP_SERVICE_IDENTITIES"] = values["SCL_MCP_SERVICE_IDENTITIES"].replace('"principal"', f'"namespaces":["{fakes.NAMESPACE}"],"principal"')
    (problem,) = [problem for problem in guard.static_problems(values) if "namespaces" in problem]
    assert problem.endswith("写进服务身份的控制项") and "阶段" not in problem
    assert "开放哪个数据域不是部署配置，把这一项去掉" in problem


def _identity(values: dict[str, str], **changes: object) -> str:
    (item,) = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    item = {key: value for key, value in {**item, **changes}.items() if value is not None}
    return json.dumps([item], separators=(",", ":"))


def test_who_seals_a_persons_token_and_the_keys_alias_come_from_the_environments_names(values: dict[str, str]) -> None:
    """1.0.11 起服务身份里的两项不用人起名：加密的是控制台主机的角色（名字是主机栈的模板定的），别名带控制台的环境名。"""
    assert guard.user_token_key(values) == {
        "userTokenSealerRoleArn": f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-cn-ops-{fakes.REGION}-v3",
        "userTokenKeyAlias": "alias/launchpad-coa-user-token-v3",
    }
    # 控制台的环境名另起时跟着它，不跟数据服务的环境名
    other = {**values, "LPCOA_LAUNCHPAD_ENV": "c2"}
    assert guard.user_token_key(other)["userTokenKeyAlias"] == "alias/launchpad-coa-user-token-c2"
    assert guard.user_token_key(other)["userTokenSealerRoleArn"].endswith(f"role/launchpad-cn-ops-{fakes.REGION}-c2")
    for missing in ("LPCOA_GATEWAY_ROLE_ARN", "LPCOA_REGION", "LPCOA_LAUNCHPAD_ENV"):
        assert guard.user_token_key({name: value for name, value in values.items() if name != missing}) is None
    assert guard.static_problems(values) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"userTokenSealerRoleArn": None, "userTokenKeyAlias": None},  # 1.0.10 及以前的部署输入
        {"userTokenKeyAlias": None},
        {"userTokenSealerRoleArn": None},
        {"userTokenSealerRoleArn": fakes.GATEWAY_ROLE},  # 网关角色不是加密的那个角色
        {"userTokenSealerRoleArn": fakes.HOST_ROLE.replace("-v3", "-v4")},  # 另一套环境的主机
        {"userTokenSealerRoleArn": fakes.HOST_ROLE.replace(fakes.ACCOUNT, "111122223333")},
        {"userTokenKeyAlias": "alias/launchpad-coa-user-token-v4"},
        {"userTokenKeyAlias": "alias/aws/ssm"},
    ],
)
def test_a_service_identity_without_this_environments_sealer_and_alias_is_refused_with_the_whole_line(
    values: dict[str, str], changes: dict[str, object]
) -> None:
    """没有这两项 COA 不建那把钥，控制台封的还是明文令牌。拒绝里带着改好的整行：一行 JSON 手改容易错。"""
    good = values["SCL_MCP_SERVICE_IDENTITIES"]
    values["SCL_MCP_SERVICE_IDENTITIES"] = _identity(values, **changes)
    (problem,) = [problem for problem in guard.static_problems(values) if "userTokenSealerRoleArn" in problem]
    assert "userTokenSealerRoleArn 和 userTokenKeyAlias" in problem and "1.0.11" in problem
    head, _, line = problem.partition("整项应当是：SCL_MCP_SERVICE_IDENTITIES='")
    assert head and line.endswith("'") and "\n" not in line
    # 给出的是一整行 JSON，内容就是这套环境该有的那一项；照着改，就过了
    assert json.loads(line[:-1]) == json.loads(good)
    values["SCL_MCP_SERVICE_IDENTITIES"] = line[:-1]
    assert guard.static_problems(values) == []


def test_the_corrected_line_keeps_everything_else_of_the_identity(values: dict[str, str]) -> None:
    values["SCL_MCP_SERVICE_IDENTITIES"] = _identity(values, userTokenKeyAlias=None, maxResults=40, allowedModes=["sql"])
    (problem,) = guard.static_problems(values)
    (fixed,) = json.loads(problem.split("='", 1)[1][:-1])
    assert fixed["maxResults"] == 40 and fixed["allowedModes"] == ["sql"]
    assert fixed["userTokenKeyAlias"] == "alias/launchpad-coa-user-token-v3"


def test_a_host_address_that_is_the_entrys_is_told_where_the_hosts_own_comes_from(values: dict[str, str]) -> None:
    """主机的地址填成了入口的：说主机自己的地址从哪里来。地址栈有主机的地址时是它的输出，没有时是主机栈的输出。"""
    values["SCL_LAUNCHPAD_HOST_ADDRESS"] = fakes.ENTRY_IP
    (problem,) = [problem for problem in guard.static_problems(values) if problem.startswith("SCL_LAUNCHPAD_HOST_ADDRESS 是入口或控制台的地址")]
    assert problem.endswith("（地址栈的输出 HostIpAddress；地址栈没有主机的地址时是主机栈的输出 PublicIp）")


def test_the_long_runtime_name_limit(values: dict[str, str]) -> None:
    values.update({"SCL_PREFIX": "a" * 16, "LPCOA_COA_ENV": "b" * 16, "LPCOA_IDENTITY_NAME": "c" * 16})
    assert any("48" in problem for problem in guard.static_problems(values))


@pytest.mark.parametrize(
    "region, prefix, env, refused",
    [
        ("cn-northwest-1", 16, 7, False), ("cn-northwest-1", 11, 12, False), ("cn-northwest-1", 16, 8, True), ("cn-northwest-1", 12, 12, True),
        ("cn-north-1", 16, 11, False), ("cn-north-1", 15, 12, False), ("cn-north-1", 16, 12, True),
    ],
)  # fmt: skip
def test_the_prefix_and_the_environment_name_together_leave_room_for_the_longest_bucket_name(region: str, prefix: int, env: int, refused: bool) -> None:
    """S3 取 63 个字符；入口的站点桶 <前缀>-<环境>-entry-site-<账号>-<区域> 是数据服务里名字最长的桶。"""
    names = {"SCL_PREFIX": "p" * prefix, "LPCOA_COA_ENV": "e" * env, "LPCOA_REGION": region}
    problems = guard.static_problems(names)
    assert (guard.longest_bucket_name_length(*names.values()) > 63) is refused
    if not refused:
        assert problems == []
    else:
        [problem] = problems
        room = 63 - len(f"--entry-site-{'0' * 12}-{region}")
        assert f"合起来有 {prefix + env} 个字符，在 {region} 最多 {room} 个" in problem and "S3 的桶名最多 63 个" in problem


def test_the_bucket_name_rule_waits_for_all_three_names(values: dict[str, str]) -> None:
    assert guard.static_problems({"SCL_PREFIX": "p" * 16, "LPCOA_COA_ENV": "e" * 12}) == []
    assert guard.static_problems(values) == []


def test_refusals_do_not_echo_account_numbers(values: dict[str, str]) -> None:
    values["LPCOA_GATEWAY_ROLE_ARN"] = f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/launchpad-gateway-role-cn-northwest-1"
    assert fakes.ACCOUNT not in " ".join(guard.frozen_hits(values) + guard.static_problems(values))


@pytest.mark.parametrize(
    ("name", "new"),
    [
        ("lpcoa-v3-addresses", True),
        ("coa3-v3-identity", True),
        ("coa3_v3_mcp_server", True),
        ("/coa3/config", True),
        ("launchpad-base-v3", True),
        ("launchpad-litellm-v3-api-key", True),
        ("lp-memory-cn-northwest-1-v3", True),
        ("coa-dev-identity", False),
        ("launchpad-base", False),
        ("launchpad-gw", False),
        ("CDKToolkit", False),
        ("someagent_ab12cd", False),
        ("coa3-v20-identity", False),
        # Launchpad 的评估 worker：runtime 名不带连字符，环境名夹在中间。只认整串正好是这个形状的
        ("launchpad_eval_worker_v3_ea8921", True),
        ("launchpad_eval_worker_v3_ea8921-AbCdEf0123", True),  # 平台以 runtime 名给它建的工作负载身份
        ("launchpad_eval_worker_ea8921", False),  # 默认环境的
        ("launchpad_eval_worker_p9_ea8921", False),  # 另一个环境的
        ("launchpad_eval_worker_v20_ea8921", False),
        ("launchpad_eval_worker_v3_x_ea8921", False),  # 环境名是 v3_x 的另一套
        ("launchpad_eval_worker_v3_abcdef_ea8921", False),
        ("launchpad_eval_worker_v3", False),
        ("launchpad_eval_worker_v3_EA8921", False),
        ("launchpad_eval_worker_v3_ea89210", False),
        ("launchpad_eval_worker_v3_ea8921-short", False),
        ("my_launchpad_eval_worker_v3_ea8921", False),
        ("launchpad_other_agent_v3_ea8921", False),  # 用户自己的 Agent 不带环境名，名字碰巧这样也不认
    ],
)
def test_which_names_belong_to_the_new_environment(values: dict[str, str], name: str, new: bool) -> None:
    assert guard.Names(values).is_new_environment(name) is new


# ---- 发布标签与检出里的 VERSION ----


def test_the_release_tag_is_the_checkouts_version() -> None:
    """变量文件里的标签就是 v 加仓库根目录 VERSION 的内容；预检读的是那个文件，不是另一个数。"""
    repo = pathlib.Path(__file__).resolve().parents[3]
    version = (repo / "VERSION").read_text(encoding="utf-8").strip()
    assert guard.VERSION_FILE == repo / "VERSION"
    assert guard.checkout_version() == version
    assert guard.release_tag_problems({"LPCOA_RELEASE_TAG": f"v{version}"}) == []
    assert guard.static_problems(fakes.good_values()) == []


def test_a_tag_of_another_version_names_both(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.4.2\n", encoding="utf-8")
    monkeypatch.setattr(guard, "VERSION_FILE", version_file)
    assert guard.release_tag_problems({"LPCOA_RELEASE_TAG": "v1.4.2"}) == []
    [problem] = guard.release_tag_problems({"LPCOA_RELEASE_TAG": "v1.4.1"})
    assert "v1.4.1" in problem and "VERSION 是 1.4.2" in problem and "v1.4.2" in problem


@pytest.mark.parametrize("content", [None, "", "v1.4.2", "1.4", "0.3.11", "1.4.2-rc1"])
def test_a_checkout_without_a_usable_version_cannot_vouch_for_the_tag(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    version_file = tmp_path / "VERSION"
    if content is not None:
        version_file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(guard, "VERSION_FILE", version_file)
    assert guard.checkout_version() is None
    [problem] = guard.release_tag_problems({"LPCOA_RELEASE_TAG": "v1.4.2"})
    assert "读不了这份检出的版本号" in problem


def test_an_unfilled_tag_is_not_this_checks_business() -> None:
    values = fakes.good_values()
    del values["LPCOA_RELEASE_TAG"]
    assert not [p for p in guard.static_problems(values) if "LPCOA_RELEASE_TAG" in p]
    values["LPCOA_RELEASE_TAG"] = "<LPCOA_RELEASE_TAG>"          # 模板里的占位符：算没填
    assert not [p for p in guard.static_problems(values) if "LPCOA_RELEASE_TAG" in p]


def test_the_tag_accepted_here_is_the_one_the_release_script_makes() -> None:
    """tools/release 认的版本号写法和这里认的是同一个：那边打得出来的标签，这边都接受，反过来也一样。"""
    import importlib.util

    source = pathlib.Path(__file__).resolve().parents[3] / "tools" / "release" / "version.py"
    spec = importlib.util.spec_from_file_location("release_version_for_preflight", source)
    assert spec is not None and spec.loader is not None
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    for candidate in ("1.0.0", "1.2.3", "12.0.34", "0.3.11", "1.0", "v1.2.3", "1.0.0-rc1", "01.0.0", "1.00.0", "1.0.0.0", ""):
        assert bool(release.VERSION_RE.fullmatch(candidate)) == bool(guard._VERSION.fullmatch(candidate)), candidate
    assert release.read_version() == guard.checkout_version()


@pytest.mark.parametrize(
    "changes",
    [
        {},  # 都不填：两个代数都是 1，没有什么要确认
        {"SCL_ENTRY_CERTIFICATE_GENERATION": "2027-11"},
        {"SCL_ENTRY_CERTIFICATE_GENERATION": "2", "SCL_ENTRY_CA_GENERATION": "1"},
        {"SCL_ENTRY_CA_GENERATION": "2"},  # 形状没问题；换不换得成由 pre 3 对着已部署的栈判断
        {"SCL_ENTRY_CA_GENERATION": "2", "SCL_ENTRY_CA_REPLACE_CONFIRM": "2"},
        {"SCL_ENTRY_CA_REPLACE_CONFIRM": "1"},  # 换回第一代，写明了
    ],
)
def test_certificate_generations_that_are_well_formed_pass(changes: dict[str, str]) -> None:
    assert guard.static_problems({**fakes.good_values(), **changes}) == []


@pytest.mark.parametrize("given", [None, "bundled", "<bundled 或 external>", ""])
def test_the_bundled_identity_provider_is_the_default_and_passes(values: dict[str, str], given: str | None) -> None:
    """不填、留着占位符、明写 bundled 都是随产品部署的身份源：与没有这个变量时一样通过。"""
    if given is not None:
        values = {**values, "SCL_IDENTITY_PROVIDER": given}
    assert guard.static_problems(values) == []
    assert "SCL_IDENTITY_PROVIDER" in envfile.BY_NAME and envfile.BY_NAME["SCL_IDENTITY_PROVIDER"].optional


def test_an_external_identity_provider_stops_every_step_with_one_reason(values: dict[str, str]) -> None:
    with pytest.raises(guard.Refused) as refused:
        guard.require({**values, "SCL_IDENTITY_PROVIDER": "external"})
    (problem,) = refused.value.problems
    assert "cn_deploy_config.py --check" in problem and "preflight-deploy.sh" in problem


def test_the_hosts_code_is_a_bundle_in_the_artifact_bucket() -> None:
    """主机的代码是制品桶里的代码包；桶的名字由前缀、环境、账户和区域定。"""
    assert guard.Names(fakes.good_values()).artifact_bucket(fakes.ACCOUNT) == f"lpcoa-v3-artifacts-{fakes.ACCOUNT}-cn-northwest-1"
