"""预检工具依赖的另一边的名字和规则，仓库里的代码还是那样。

不访问 AWS。那边改了，这里会红，提醒把 lpcoa_preflight 跟上。怎么比，按那边是什么分两种：

- **那边是 Python**（地址栈和构建主机的工具、COA 写部署配置的脚本、Launchpad 的部署脚本和名单）：
  导入它、调用它的规则，比的是行为。它怎么写不管：正则加不加捕获组、常量挪不挪地方，都不该让这里变红。
- **那边是 TypeScript、shell、模板**（导入不了）：只认名字本身，用宽松的模式找，不认引号、空白和所在的表达式。

唯一故意按字面的是文件末尾的 ``OPEN_GAPS``：它钉的是“缺口还开着”，本来就要在那边一改时提醒人来看。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Callable

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import aws, envfile, guard, steps

ROOT = pathlib.Path(__file__).resolve().parents[3]
NAMES = guard.Names(fakes.good_values())


def _source(relative: str) -> str:
    path = ROOT / relative
    if not path.exists():
        pytest.skip(f"{relative} 不在这棵树里")
    return path.read_text(encoding="utf-8")


def _module(relative: str, name: str, *, needs: tuple[str, ...] = ()):
    """按路径导入仓库里的一个脚本。``needs`` 是它在导入时要的第三方包，本机没有就跳过。"""
    path = ROOT / relative
    if not path.exists():
        pytest.skip(f"{relative} 不在这棵树里")
    for package in needs:
        pytest.importorskip(package)
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


def _prefixed(name: str) -> str:
    """COA 的物理名 ``<前缀>-<环境>-<名字>``：源码里是 ``prefixed("<名字>")``。"""
    return rf"prefixed\(\s*{_quoted(name)}\s*\)"


def _has(pattern: str, text: str) -> bool:
    return re.search(pattern, text) is not None


def _quoted(name: str) -> str:
    """名字作为一个字符串字面量出现，单引号、双引号、反引号都算。"""
    return rf"""["'`]{re.escape(name)}["'`]"""


# ---- 拒绝名单与另外三处一致 ----


def test_the_frozen_names_are_read_from_the_repositorys_one_list() -> None:
    """platform/guard 是唯一来源：这里的三组名字就是它的，不是另一份抄件。"""
    central = _module("platform/guard/frozen_guard.py", "lpcoa_contract_frozen_guard").load()
    assert guard.FROZEN_COA_PREFIXES == central.coa_prefixes
    assert guard.FROZEN_LAUNCHPAD_ENVS == central.launchpad_env_names
    assert central.launchpad_stack_names | central.launchpad_gateway_names <= guard.FROZEN_NAMES


def test_every_frozen_coa_prefix_and_its_family_is_refused_here() -> None:
    for prefix in sorted(guard.FROZEN_COA_PREFIXES):
        for variant in (prefix, prefix.upper(), f"{prefix}-v3", f"{prefix}_dev"):
            values = {**fakes.good_values(), "SCL_PREFIX": variant, "LPCOA_COA_ENV": "x1"}
            assert guard.frozen_hits(values), variant
        assert not guard.frozen_hits({**fakes.good_values(), "SCL_PREFIX": f"{prefix}2", "LPCOA_COA_ENV": "x1"})


def test_everything_the_wiring_tool_refuses_is_refused_here() -> None:
    sys.path.insert(0, str(ROOT / "integration" / "scripts"))
    try:
        from coa_wiring import guard as wiring  # noqa: PLC0415
    except ImportError:
        pytest.skip("integration/scripts/coa_wiring 不在这棵树里")
    finally:
        sys.path.pop(0)
    frozen = [("LPCOA_GATEWAY_NAME", name) for name in wiring.LIVE_GATEWAY_NAMES | wiring.LIVE_GATEWAY_IDS]
    frozen += [("SCL_PREFIX", prefix) for prefix in wiring.LIVE_COA_PREFIXES]
    frozen += [("LPCOA_SERVICE_RUNTIME_NAME", name) for name in wiring.LIVE_RUNTIME_NAMES]
    frozen += [("LPCOA_SERVICE_RUNTIME_NAME", f"{prefix}anything") for prefix in wiring.LIVE_RUNTIME_NAME_PREFIXES]
    frozen += [("LPCOA_LAUNCHPAD_ENV", env) for env in wiring.LIVE_LAUNCHPAD_ENV_NAMES]
    frozen += [("LPCOA_GATEWAY_ROLE_ARN", f"arn:aws-cn:iam::{fakes.ACCOUNT}:role/{wiring.LIVE_GATEWAY_ROLE_BASE}-{fakes.REGION}")]
    for name, value in frozen:
        assert guard.frozen_hits({**fakes.good_values(), name: value}), (name, value)


def test_everything_launchpads_own_guard_refuses_is_refused_here() -> None:
    launchpad = _module("launchpad/scripts/env_guard.py", "lpcoa_contract_env_guard")
    for env in launchpad.FROZEN_ENV_NAMES:
        assert guard.frozen_hits({**fakes.good_values(), "LPCOA_LAUNCHPAD_ENV": env}), env
    for stack in launchpad.FROZEN_STACK_NAMES:
        assert guard.frozen_hits({**fakes.good_values(), "LPCOA_LAUNCHPAD_STACK_NAME": stack}), stack
    assert set(launchpad.RESERVED_ENV_NAMES) == set(guard.RESERVED_LAUNCHPAD_ENVS)


# ---- 地址栈 ----


def test_the_evaluation_workers_runtime_name_is_built_as_launchpad_builds_it() -> None:
    """快照比对凭名字认这套环境的评估 worker：名字的三段（Agent 名、换字符和截断、随机段的长度）都是 Launchpad 的那一份。"""
    launchpad = ROOT / "launchpad" / "backend" / "app"
    assert f'EVAL_WORKER_BASE_NAME = "{guard.EVAL_WORKER_BASE_NAME}"' in (launchpad / "system_agents" / "presets.py").read_text(encoding="utf-8")
    assert "name=naming.suffixed(EVAL_WORKER_BASE_NAME, naming.current_env_name())" in (launchpad / "system_agents" / "presets.py").read_text(encoding="utf-8")
    assert 'return f"{base}-{validate_env_name(env_name)}"' in (launchpad / "core" / "naming.py").read_text(encoding="utf-8")
    iam = (launchpad / "services" / "agent_iam.py").read_text(encoding="utf-8")
    assert f"RUNTIME_SUFFIX_HEX_LEN = {guard.RUNTIME_SUFFIX_HEX_LEN}\n" in iam
    assert 'return re.sub(r"[^A-Za-z0-9_]", "_", agent_name).strip("_")[:40] or "agent"' in iam
    assert 'return re.compile(rf"^{base}_[0-9a-f]{{{RUNTIME_SUFFIX_HEX_LEN}}}$")' in iam
    assert guard.eval_worker_runtime_pattern("v3").pattern == r"launchpad_eval_worker_v3_[0-9a-f]{6}(-[A-Za-z0-9]{10})?"
    assert guard.eval_worker_runtime_pattern("a.b-c").fullmatch("launchpad_eval_worker_a_b_c_0123ab")


def test_address_variables_are_the_ones_the_addresses_tool_writes() -> None:
    """``addresses.py vars`` 写出的名字和它们各自取哪个输出，与预检核对的那张表相同。"""
    addresses = _module("platform/addresses/addresses.py", "lpcoa_contract_addresses")
    assert set(addresses.OUTPUTS) == set(steps.ADDRESS_OUTPUT_VARIABLES)
    assert set(addresses.HOST_OUTPUTS) == set(steps.HOST_ADDRESS_OUTPUT_VARIABLES)
    table = {**steps.ADDRESS_OUTPUT_VARIABLES, **steps.HOST_ADDRESS_OUTPUT_VARIABLES}
    stack = {"Outputs": [{"OutputKey": output, "OutputValue": f"value of {output}"} for output in table]}
    written = addresses.variables(stack)
    assert written == {variable: f"value of {output}" for output, variable in table.items()}
    assert set(written) == {v.name for v in envfile.VARIABLES if v.produced_by == "1"}
    # 没有主机地址的地址栈：写出的是六个，少的两个正是变量清单里步骤 1 的两个可选项
    stack_without_host = {"Outputs": [item for item in stack["Outputs"] if item["OutputKey"] in addresses.OUTPUTS]}
    six = addresses.variables(stack_without_host)
    assert six == {variable: f"value of {output}" for output, variable in steps.ADDRESS_OUTPUT_VARIABLES.items()}
    assert set(written) - set(six) == {v.name for v in envfile.VARIABLES if v.produced_by == "1" and v.optional}
    # 两边按同一个数算余量：地址栈模板里的弹性 IP 个数
    template = (ROOT / "platform/addresses/addresses.yaml").read_text(encoding="utf-8")
    assert template.count("Type: AWS::EC2::EIP\n") == steps.ADDRESS_STACK_ELASTIC_IPS


@pytest.mark.parametrize(
    ("stack_name", "environment"),
    [
        (NAMES.addresses_stack, "v3"),  # 整合层前缀 + addresses
        ("lpcoa-s1-addresses", "s1"),
        ("coa-dev-addresses", None),
        ("launchpad-v3-addresses", None),
        ("lpcoa-v3-buildhost", None),
        ("lpcoa--addresses", None),
        ("lpcoa-v3-addresses-x", None),
        ("xlpcoa-v3-addresses", None),
    ],
)
def test_the_addresses_tool_accepts_the_stack_name_this_tool_derives(stack_name: str, environment: str | None) -> None:
    """比的是规则接受什么、拒绝什么、从栈名里认出哪个环境，不是正则怎么写。"""
    addresses = _module("platform/addresses/addresses.py", "lpcoa_contract_addresses")
    match = addresses.STACK_NAME.fullmatch(stack_name)
    assert (match is not None) is (environment is not None)
    if match is not None and match.groups():
        assert match.group(1) == environment


def test_address_name_tags_come_from_the_stack_name() -> None:
    template = _source("platform/addresses/addresses.yaml")
    for suffix in ("coa-entry", "launchpad-console"):
        assert _has(rf"\$\{{AWS::StackName\}}-{suffix}\b", template), suffix


# ---- COA ----


def test_coa_deploy_variables_are_forwarded_by_the_deploy_scripts() -> None:
    """变量文件里的每个 SCL_* 都是 COA 的部署脚本认得的名字：拼错或被改名的变量等于没给。"""
    scripts = _source("coa/scripts/lib/cdk-context.sh") + _source("coa/scripts/deploy.sh") + _source("coa/scripts/lib/deployment-switches.sh")
    missing = {v.name for v in envfile.VARIABLES if v.name.startswith("SCL_") and v.name not in scripts}
    assert not missing, f"部署脚本里找不到 {missing}"


def test_phase_one_checks_the_addresses_against_the_identity_stack() -> None:
    """``pre 3`` 的同一项核对在 deploy.sh 里也有，两处认的是同样三个变量对同样三个输出。"""
    assert "--check-addresses" in _source("coa/scripts/deploy.sh")
    config = _module("coa/scripts/cn_deploy_config.py", "lpcoa_contract_cn_deploy_config")
    given = {name: NAMES.get(name) for name in ("SCL_ENTRY_IP_ADDRESS", "SCL_ENTRY_EIP_ALLOCATION_ID", "SCL_LAUNCHPAD_ORIGIN")}
    deployed = {output: NAMES.get(variable) for output, variable in steps.ADDRESS_OUTPUT_VARIABLES.items()}
    assert config.address_problems(deployed, given) == []
    assert config.address_problems(None, given) == []  # 首次部署：没有可比的
    for output in ("EntryIpAddress", "EntryAllocationId", "LaunchpadOrigin"):
        assert config.address_problems({**deployed, output: "something else"}, given), output


def test_certificate_renewal_is_the_same_rule_here_and_in_the_deploy_script() -> None:
    """代数的写法、默认的第一代、换 CA 要确认：预检、部署脚本、栈三处说的是一回事。"""
    certificate = _source("coa/infra/lib/constructs/cn/entry/entry-certificate.ts")
    assert f"CERTIFICATE_GENERATION_PATTERN = /^{guard._GENERATION.pattern}$/" in certificate.replace("\n  ", " ")
    assert f'DEFAULT_CERTIFICATE_GENERATION = "{guard.FIRST_GENERATION}"' in certificate
    config = _module("coa/scripts/cn_deploy_config.py", "lpcoa_contract_cn_deploy_config_ca")
    assert config.FIRST_GENERATION == guard.FIRST_GENERATION
    assert (config.CA_GENERATION_VARIABLE, config.CA_REPLACE_CONFIRM_VARIABLE) == ("SCL_ENTRY_CA_GENERATION", "SCL_ENTRY_CA_REPLACE_CONFIRM")
    names = {variable.name for variable in envfile.VARIABLES}
    assert {"SCL_ENTRY_CERTIFICATE_GENERATION", config.CA_GENERATION_VARIABLE, config.CA_REPLACE_CONFIRM_VARIABLE} <= names
    # 两个代数经 cdk-context.sh 进合成；确认不进（它只是部署脚本的一问）。
    context = _source("coa/scripts/lib/cdk-context.sh")
    assert '"entry_certificate_generation=$SCL_ENTRY_CERTIFICATE_GENERATION"' in context
    assert '"entry_ca_generation=$SCL_ENTRY_CA_GENERATION"' in context
    assert "$SCL_ENTRY_CA_REPLACE_CONFIRM" not in context and "${SCL_ENTRY_CA_REPLACE_CONFIRM" not in context
    # 栈的输出：部署出来的两个代数、三个到期日。post 3 读的就是这五个。
    stack = _source("coa/infra/lib/stacks/foundation/identity-stack.ts")
    for output in ("EntryCertificateGeneration", config.CA_GENERATION_OUTPUT, *(name for name, _ in steps.CERTIFICATE_EXPIRY_OUTPUTS)):
        assert _has(_quoted(output), stack), output
    # 同一个判断：已部署第 1 代，要第 2 代，没确认就拒绝；确认了、或者没有栈，就放行。
    deployed = {config.CA_GENERATION_OUTPUT: "1"}
    assert config.authority_problem(deployed, {config.CA_GENERATION_VARIABLE: "2"})
    assert config.authority_problem(deployed, {config.CA_GENERATION_VARIABLE: "2", config.CA_REPLACE_CONFIRM_VARIABLE: "2"}) is None
    assert config.authority_problem(None, {config.CA_GENERATION_VARIABLE: "2"}) is None


def test_coa_names_this_tool_derives_are_the_ones_the_stacks_use() -> None:
    """TypeScript 导入不了：只认名字本身出现在该出现的文件里，不认它写在哪个表达式里。"""
    mcp = _source("coa/infra/lib/stacks/services/mcp-stack.ts")
    assert _has(r"\bService\$\{", mcp) and _has(r"\}RuntimeArn\b", mcp)  # 输出名 Service<Name>RuntimeArn
    for alarm in ("refusals", "volume", "namespaces-changed"):
        assert _has(rf"mcp-svc-\$\{{[^}}]+\}}-{alarm}\b", mcp), alarm
    identity = _source("coa/infra/lib/utils/mcp-service-identity.ts")
    assert _has(_quoted("mcp-service-calls"), identity) and "/mcp/service/" in identity
    assert _has(_prefixed("entry-cluster"), _source("coa/infra/lib/constructs/cn/entry/public-entry.ts"))
    idp = _source("coa/infra/lib/constructs/cn/idp/self-hosted-idp.ts")
    assert _has(_prefixed("idp-cluster"), idp) and _has(_prefixed("idp"), idp)
    stack = _source("coa/infra/lib/stacks/foundation/identity-stack.ts")
    for output in ("EntryOrigin", "EntryIpAddress", "EntryAllocationId", "IssuerUrl", "LaunchpadOrigin", "LaunchpadRedirectUri"):
        assert _has(_quoted(output), stack), output
    assert "/launchpad-tls" in stack
    assert steps.LAUNCHPAD_CALLBACK_PATH in _source("coa/infra/lib/constructs/cn/idp/oidc-settings.ts")
    # realm 是定死的：栈不输出它，部署脚本不转发它，三处写的是同一个名字。
    assert not _has(_quoted("IdpRealm"), stack)
    assert "SCL_IDP_REALM" not in _source("coa/scripts/lib/cdk-context.sh")
    assert f'export const IDP_REALM = "{steps.IDP_REALM}";' in _source("coa/infra/lib/constructs/cn/idp/oidc-settings.ts")
    assert f'REALM = "{steps.IDP_REALM}"' in _source("coa/idp/init/idp_init.py").splitlines()


#: mcp-stack.ts 里 ``parameterName:`` 的几种写法：前两种是服务身份路径下的名字（下面逐个认出），
#: ``${ssmPrefix}/…`` 不在这条路径下（mcp/runtime-arn 这些）。认不出的写法让测试红：新参数要先归到一边。
_UNDER_SERVICE_PATH = (re.compile(r"`\$\{parameterPrefix\}/[^`]+`"), re.compile(r"runtimeArnParameter|names\.parameterName"))
_ELSEWHERE = re.compile(r"`\$\{ssmPrefix\}/[^`]+`")


def test_the_service_identity_parameters_are_the_ones_the_mcp_stack_writes(world: fakes.World) -> None:
    """``post 5c`` 按名字认 ``/<前缀>/mcp/service/<身份名>/`` 下的参数：栈里加一个、改一个名字，这里先红。"""
    mcp = _source("coa/infra/lib/stacks/services/mcp-stack.ts")
    forms = re.findall(r"\bparameterName:\s*(?!\s|string\b)([^,\n]+?),?\s*$", mcp, flags=re.M)  # 不算类型注解
    unknown = [form for form in forms if not any(p.fullmatch(form) for p in (*_UNDER_SERVICE_PATH, _ELSEWHERE))]
    assert not unknown, f"mcp-stack.ts 里有认不出的参数名写法，先确定它在不在服务身份的路径下：{unknown}"
    written = set(re.findall(r"`\$\{parameterPrefix\}/([^`]+)`", mcp))
    assert written == {*steps.SERVICE_PARAMETERS, steps.USER_TOKEN_KEY_PARAMETER}
    assert _has(r"\bconst parameterPrefix = `\$\{mcpServiceParameterPrefix\(this\)\}\$\{identity\.name\}`", mcp)
    # 钥的 ARN 只在服务身份带着加密的两项时写；那两项有一项就建钥（预检照同一条判断）
    guarded = re.search(r"if \(identity\.userTokenKey\) \{(.*?)\n    \}", mcp, flags=re.S)
    assert guarded and f"${{parameterPrefix}}/{steps.USER_TOKEN_KEY_PARAMETER}" in guarded.group(1)
    identity = _source("coa/infra/lib/utils/mcp-service-identity.ts")
    assert _has(r'if \("userTokenSealerRoleArn" in entry \|\| "userTokenKeyAlias" in entry\)', identity)
    # 本机的假账户里就是这一版的栈给假变量里的服务身份写下的那几个
    run = steps.Run(reader=aws.Reader(region=fakes.REGION, clients=None, redactor=aws.Redactor()), names=NAMES)
    path = f"{NAMES.service_parameter_path}/"
    held = sorted(row["Name"].removeprefix(path) for row in world.parameters if row["Name"].startswith(path))
    assert held == steps.service_parameters_wanted(run) == sorted(written)


def test_the_service_identity_alarms_are_the_ones_the_mcp_stack_creates() -> None:
    mcp = _source("coa/infra/lib/stacks/services/mcp-stack.ts")
    created = re.findall(r"\balarmName:\s*this\.prefixed\(`mcp-svc-\$\{identity\.name\}-([a-z-]+)`\)", mcp)
    assert len(re.findall(r"\balarmName:", mcp)) == len(created), "mcp-stack.ts 里有别的写法的告警名，先确定它带不带服务身份的前缀"
    assert sorted(created) == list(steps.SERVICE_ALARMS)


def _identity_outputs(**changes: str) -> dict[str, str]:
    origin = NAMES.get("LPCOA_ENTRY_ORIGIN")
    outputs = {
        "EntryOrigin": origin,
        "IssuerUrl": f"{origin}{steps.IDP_REALM_PATH}",
        "InternalJwksUri": f"http://idp.internal:8081{steps.IDP_REALM_PATH}/protocol/openid-connect/certs",
    }
    return {**outputs, **changes}


def test_the_issuer_this_tool_expects_is_the_one_the_config_script_accepts() -> None:
    """``post 3`` 认的签发者（入口的来源 + /idp/realms/platform），写部署配置的脚本同样认，别的它拒绝。"""
    config = _module("coa/scripts/cn_deploy_config.py", "lpcoa_contract_cn_deploy_config")
    built = config.build_config(_identity_outputs(), existing={}, models={})
    assert _identity_outputs()["IssuerUrl"] in json.dumps(built)
    other = f"{NAMES.get('LPCOA_ENTRY_ORIGIN')}/idp/realms/another"
    for wrong in (
        _identity_outputs(IssuerUrl=other),  # 签发者是另一个 realm 的
        _identity_outputs(IssuerUrl=f"https://203.0.113.77:8443{steps.IDP_REALM_PATH}"),  # 不在入口的来源之下
        _identity_outputs(InternalJwksUri="http://idp.internal:8081/idp/realms/another/protocol/openid-connect/certs"),
    ):
        with pytest.raises(ValueError):
            config.build_config(wrong, existing={}, models={})


def test_coa_stack_list_matches_the_app() -> None:
    app = _source("coa/infra/bin/app.ts")
    declared = set(re.findall(r"\$\{stackPrefix\}-([a-z-]+)", app))
    # guardrail 和 edge-waf 在中国区的默认开关下不建
    assert set(steps.COA_ALL) == declared - {"guardrail", "edge-waf"}
    phase_one = set(re.findall(r"\$\{STACK_PREFIX\}-([a-z-]+)", _source("coa/scripts/deploy.sh")))
    assert phase_one == set(steps.COA_PHASE_ONE)
    assert set(steps.COA_PROTECTED) <= set(steps.COA_ALL)


def test_deletion_protection_is_read_where_the_step_after_the_deploy_turns_it_on(world: fakes.World) -> None:
    """``post 3``、``post 4a`` 读回的，就是 ``cn_data_protection.py --enable`` 打开的那些：同样的栈、同样的三类资源、同样的读法。"""
    script = _module("coa/scripts/cn_data_protection.py", "lpcoa_contract_cn_data_protection")
    assert tuple(script.DATA_STACKS) == steps.COA_DATA_STACKS
    assert tuple(script.PHASE_1_STACKS) == ("identity",) and set(script.PHASE_1_STACKS) <= set(steps.COA_PHASE_ONE)
    assert set(script.KINDS) == set(steps.DATA_KINDS)
    # 两边读同一个服务的同一个操作：脚本经 aws 命令行（describe-table），这里经客户端（describe_table）。
    asked: list[tuple[str, ...]] = []

    def record(*arguments: str):
        asked.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "true\n", "")

    real, script._aws = script._aws, record
    try:
        states = [script.protection(kind, "n", fakes.REGION) for kind in steps.DATA_KINDS]
    finally:
        script._aws = real
    assert states == [(True, "")] * len(steps.DATA_KINDS)
    run = steps.Run(
        reader=aws.Reader(region=fakes.REGION, clients=world.clients_for(profile=None, region=fakes.REGION), redactor=aws.Redactor()),
        names=NAMES,
    )
    for kind, name in (("AWS::DynamoDB::Table", "coa3-v3-roles"), ("AWS::Neptune::DBCluster", "coa3-v3-neptune"), ("AWS::RDS::DBInstance", "coa3-v3-idp")):
        assert steps.deletion_protection_of(run, kind, name) is True
    assert [(service, method.replace("_", "-")) for service, method, _ in world.calls] == [arguments[:2] for arguments in asked]


def test_the_stacks_checked_for_termination_protection_are_the_ones_the_app_protects() -> None:
    """``post 3``、``post 4a``、``post 5c`` 核对的八个栈，就是栈定义里写了终止保护的那八个；应用确实调用了它。"""
    policy = _source("coa/infra/lib/utils/environment-policy.ts")
    listed = re.search(r"\bDATA_STACKS\s*=\s*\[([^\]]*)\]", policy)
    assert listed, "environment-policy.ts 里找不到 DATA_STACKS"
    assert tuple(re.findall(r"""["'`]([a-z-]+)["'`]""", listed.group(1))) == steps.COA_PROTECTED
    assert _has(r"\bterminationProtection\s*=", policy)
    assert _has(r"\bapplyStackTerminationProtection\s*\(\s*app\b", _source("coa/infra/bin/app.ts"))
    # 阶段一建的三个栈里，带数据的只有 identity
    assert set(steps.COA_PHASE_ONE) & set(steps.COA_PROTECTED) == {"identity"}


def test_the_frozen_sources_stack_is_a_frozen_name() -> None:
    assert guard.frozen_hits({"LPCOA_TARGET_NAME": steps.FROZEN_SOURCES_STACK})


# ---- Launchpad ----


def _deploy_cn():
    return _module("launchpad/scripts/deploy_cn.py", "lpcoa_contract_deploy_cn", needs=("boto3", "httpx"))


def _read_config(tmp_path: pathlib.Path, config: dict):
    path = tmp_path / "deploy-cn.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return _deploy_cn().read_config(path)


def test_launchpad_names_this_tool_derives_are_the_ones_the_code_uses() -> None:
    assert _has(_quoted("GatewayRoleArn"), _source("launchpad/infra/stacks/base_stack.py"))
    assert _deploy_cn().nlb_stack_name({"environment": NAMES.lp_env}) == NAMES.lp_stack("launchpad-cn-console-nlb")


def test_the_launchpad_config_of_the_runbook_is_accepted_by_deploy_cn(tmp_path: pathlib.Path) -> None:
    """由变量生成的配置（也是 ``validate --launchpad-config`` 放行的那一份），deploy_cn.py 读得进去。"""
    config = _read_config(tmp_path, fakes.launchpad_config())
    assert config["environment"] == NAMES.lp_env and config["console_address"]["allocation_id"] == fakes.CONSOLE_ALLOCATION


@pytest.mark.parametrize(
    "change",
    [
        {"parameters": {"MemoryDomainMode": "dedicated"}},
        {"parameters": {"MemoryDomainMode": "shared"}},
        {"parameters": {"GitBranch": "v1.0.8"}},
        {"environment": "default"},
        {"environment": ""},
        {"stack_name": "launchpad-cn-ec2"},
    ],
)
def test_launchpad_config_this_tool_refuses_is_refused_by_deploy_cn_too(tmp_path: pathlib.Path, change: dict) -> None:
    """``validate --launchpad-config`` 拒绝的写法，deploy_cn.py 自己也拒绝：两边的规则是同一条。"""
    config = fakes.launchpad_config()
    for key, value in change.items():
        if isinstance(value, dict):
            config[key] = {**config[key], **value}
        else:
            config[key] = value
    with pytest.raises(ValueError):
        _read_config(tmp_path, config)
    from lpcoa_preflight import cli  # noqa: PLC0415

    assert cli.launchpad_config_problems(config, fakes.good_values())


def test_the_console_password_parameter_rule_is_the_wiring_tools(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """接线工具拒绝的参数名（不以 -<Launchpad 环境名> 结尾），预检在 validate 时就拒绝；它放行的，预检也放行。"""
    sys.path.insert(0, str(ROOT / "integration" / "scripts"))
    try:
        from coa_wiring import cli as wiring_cli  # noqa: PLC0415
    except ImportError:
        pytest.skip("integration/scripts/coa_wiring 不在这棵树里")
    finally:
        sys.path.pop(0)
    values = fakes.good_values()
    ca = tmp_path / "entry-ca.pem"
    ca.write_text("not read before the names are checked\n", encoding="utf-8")
    monkeypatch.setenv("COA_WIRING_OUTPUT_DIR", str(tmp_path / "wiring"))

    def wiring_refuses(parameter: str) -> bool:
        argv = [
            "register-catalog", "--region", values["LPCOA_REGION"], "--launchpad-env", values["LPCOA_LAUNCHPAD_ENV"],
            "--gateway-name", values["LPCOA_GATEWAY_NAME"], "--target-name", values["LPCOA_TARGET_NAME"],
            "--runtime-arn", values["LPCOA_SERVICE_RUNTIME_ARN"], "--coa-prefix", values["SCL_PREFIX"],
            "--coa-env", values["LPCOA_COA_ENV"], "--identity-name", values["LPCOA_IDENTITY_NAME"],
            "--profile", "none", "--console-url", values["SCL_LAUNCHPAD_ORIGIN"], "--console-ca-file", str(ca),
            "--console-workspace", "w", "--console-user", "local-admin", "--console-password-parameter", parameter,
        ]  # fmt: skip

        def no_cloud(*_: object, **__: object) -> object:
            raise AssertionError("这条规则应当在连云之前就有结论")

        import io  # noqa: PLC0415

        out, err = io.StringIO(), io.StringIO()
        try:
            code = wiring_cli.main(argv, stdout=out, stderr=err, deps_factory=no_cloud)
        except AssertionError:
            return False  # 规则放行了，工具接着要去连云
        return code == 2

    for parameter in ("launchpad-console-password", "lpcoa-v3-console-password", values["LPCOA_CONSOLE_PASSWORD_PARAMETER"]):
        ours = any("LPCOA_CONSOLE_PASSWORD_PARAMETER" in p for p in guard.static_problems({**values, "LPCOA_CONSOLE_PASSWORD_PARAMETER": parameter}))
        ours = ours or bool(guard.frozen_hits({**values, "LPCOA_CONSOLE_PASSWORD_PARAMETER": parameter}))
        assert ours is wiring_refuses(parameter), parameter


# ---- 构建主机 ----


def test_the_buildhost_tool_reads_the_environment_this_tool_assumes() -> None:
    """栈名 = 整合层前缀 + buildhost；构建主机从中间一段认出的环境就是 COA 的环境名。"""
    buildhost = _module("platform/buildhost/buildhost.py", "lpcoa_contract_buildhost")
    assert buildhost.environment_of(NAMES.buildhost_stack) == NAMES.get("LPCOA_COA_ENV")
    for refused in ("coa-builder", "coa-dev-buildhost", "launchpad-v3-buildhost", NAMES.addresses_stack):
        with pytest.raises(Exception, match="stack-name"):
            buildhost.environment_of(refused)
    # 这样的命令行它认得
    args = buildhost.parser().parse_args(
        ["deploy", "--stack-name", NAMES.buildhost_stack, "--region", NAMES.region, "--account-id", fakes.ACCOUNT,
         "--coa-prefix", NAMES.get("SCL_PREFIX"), "--image-id", "ami-0123456789abcdef0"]
    )  # fmt: skip
    assert args.coa_prefix == NAMES.get("SCL_PREFIX")
    assert _has(r"\bAWS::EC2::Instance\b", _source("platform/buildhost/buildhost.yaml"))  # post 2 按栈的标签找实例


# ---- 记着的缺口还开着 ----
#
# 每一条是“这个缺口还在”的证据，故意贴着那边的代码：那边一动就该有人来看一眼。缺口补上之后对应的一条会失败：那时把它从这里删掉，
# 并更新说到它的文档。


# 现在没有这样的缺口。
OPEN_GAPS: dict[str, Callable[[], bool]] = {}


@pytest.mark.parametrize("gap", sorted(OPEN_GAPS))
def test_every_gap_recorded_here_is_open(gap: str) -> None:
    assert OPEN_GAPS[gap](), f"缺口“{gap}”看起来已经补上：从 OPEN_GAPS 里删掉这一条，并更新说到它的文档"
