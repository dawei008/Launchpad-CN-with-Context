"""从零部署的步骤表：一条命令把一套环境从地址栈建到两个产品起来、服务身份接好；给了数据域再接着做接线。

顺序是定死的：

    核对输入和两样密钥 → 地址栈 → 构建主机（构建输入、代码、工具链）→ COA 阶段一 → 服务身份 →
    COA 阶段二（在构建主机上后台跑）‖ Launchpad → 专用 runtime 的资源策略和启用 → 核对 →（给了数据域）接线

与升级（``upgrade.py``）用同一套机制：状态文件、失败即停、重跑跳过已通过的、主机上的后台作业。多出来的三样：

- **已通过的步骤跳过之前核对结果还在**（``verify``）：栈还是完成状态、值还在参数库里、文件还在工作目录里。
- **撞名**：账号里已经有这个前缀和环境名的栈，而状态文件里没有"这是这次部署建的"的记录，就停下。
- **部署产生的值不用人回填**：每一步读到的输出直接写进参数库，后面的步骤和构建主机都从那里读。

这里每一步要么调用一个已有的下层工具，要么是手册里操作者本来要敲的那一条 AWS 调用；不含任何部署逻辑。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from lpcoa_preflight import envfile, guard
from lpcoa_preflight import steps as preflight_steps

from . import conditions, hostenv, remote, state as state_module, store, upinput
from .engine import BUILD_HOST, CONSOLE_HOST, LOCAL, STORE, Run, Step, StepFailed, StepSkipped, python_tool
from .upgrade import (
    DEPLOY_TOOL, PREFLIGHT, RUNTIME_POLICY, START_GATE, STEPS_BY_ID, USER_TOKEN_FORM, USER_TOKEN_FORM_TITLE, Options, Spec,
    _bash, _build_inputs, _buildhost, _client, _coa_diff, _console_plan, _console_update, _describe_interceptor, _do_tag, _gate,
    _interceptor, _interceptor_check, _keep, _preflight, _send_bundle,
    _protect, _snapshot, _snapshot_path, _version, arm_override, compare_with_before, describe_compare, override_problems, skipped_summary,
    _do_serve_policy_put, _do_serve_policy_verify, serve_policy,
    wiring_argv,
)  # fmt: skip
from .upgrade import PER_ENVIRONMENT_SECTIONS as PER_ENVIRONMENT_SECTIONS  # 快照比对的界线两条命令共用，定义在 upgrade.py；这三个名字从这里也拿得到
from .upgrade import SHARED_SECTIONS as SHARED_SECTIONS
from .upgrade import build as _bind_all
from .upgrade import own_differences as own_differences

ACCOUNT = "账号"
#: ``--override`` 被拒绝时说的：从零部署里可以放行的是哪几类步骤。
UP_CHECK_KINDS = "各项预检、差异、健康检查、快照比对"
ADDRESSES_TOOL = "platform/addresses/addresses.py"
NETWORK_TOOL = "platform/network/network.py"
DEPLOY_CONFIG = "coa/scripts/cn_deploy_config.py"
LAUNCHPAD_DEPLOY = "../scripts/deploy_cn.py"
#: 账号的 CDK 引导栈：两个产品都经它部署。
ACCOUNT_BOOTSTRAP = "CDKToolkit"
#: AWS 公开的参数：Amazon Linux 2023 x86_64 当前的镜像 ID（不是密钥）。只读一次，记进状态文件。
BUILD_HOST_IMAGE = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
#: 专用 runtime 的日志组保留期（审计行在里面）。
LOG_RETENTION_DAYS = preflight_steps.SERVICE_LOG_RETENTION_DAYS
#: 操作者的机器上要有的命令：下层工具用它们，策略引擎要在这里交叉编译。
LOCAL_TOOLS = ("git", "aws", "curl", "uv", "make", "rustup", "cargo", "aarch64-linux-gnu-gcc")
ADDRESS_VARIABLES = frozenset(
    {
        "SCL_ENTRY_EIP_ALLOCATION_ID", "SCL_ENTRY_IP_ADDRESS", "SCL_LAUNCHPAD_ORIGIN", "SCL_LAUNCHPAD_HOST_ADDRESS",
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID", "LPCOA_CONSOLE_IP_ADDRESS", "LPCOA_ENTRY_ORIGIN", "LPCOA_HOST_EIP_ALLOCATION_ID",
    }
)  # fmt: skip


#: 网络这一步记下的一组值：``network.py`` 的 ``vars`` 和 ``given --output`` 写出的名字。之后的每一步只读这一组，
#: 不再关心 VPC 是我们建的还是操作者给的。路由表那一项只有我们建的 VPC 才有：给定的 VPC 我们不写它的路由表。
NETWORK_OPTIONAL = frozenset({"SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"})
NETWORK_VARIABLES = frozenset(upinput.RECORDED_NETWORK)


def _settings(options: Options) -> upinput.Settings:
    assert options.settings is not None  # noqa: S101 - 命令行在建步骤表之前就读了输入文件
    return options.settings


def _names(run: Run) -> guard.Names:
    return guard.Names(run.values)


def _code(error: Exception) -> str:
    details = getattr(error, "response", None)
    return str((details.get("Error") or {}).get("Code", "")) if isinstance(details, dict) else ""


# ---- 输入、参数库、导出物 --------------------------------------------------------------------


def _render(run: Run, options: Options) -> None:
    """把这次运行现在知道的全部变量写成导出物；预检和别的下层工具读的是它。"""
    text = hostenv.render(run.values, options.location.inputs)
    hostenv.write_private(run.env_file, text, overwrite=True)
    run.extras["inputs_sha256"] = hostenv.digest(text)


def _learn(run: Run, options: Options, **values: str) -> None:
    """一步产生的值：写进参数库，并入这次运行的变量，重写导出物。手工部署时由人抄回变量文件的那一下。

    参数库里已经有同名而值不同的，停下：一个环境的地址、主体、ARN 不会自己变，变了就是对不上，
    不能悄悄用新的盖掉旧的（已经建好的栈是按旧值建的）。
    """
    stored = run.extras["stored"]
    different = sorted(name for name, value in values.items() if name in stored and stored[name] != value)
    if different:
        raise StepFailed(
            f"这一步读到的 {'、'.join(different)} 与参数库里已经记下的不同。已经建好的栈用的是记下的那个值；"
            "先弄清为什么变了（lpcoa-deploy inputs show --values 看记下的），没有往参数库里写"
        )
    candidate = {**run.values, **values}
    try:
        store.require_valid(candidate, options.location)
    except guard.Refused as refusal:
        raise StepFailed("这一步读到的值没过静态检查：\n  " + "\n  ".join(refusal.problems)) from refusal
    new = {name: value for name, value in values.items() if name not in stored}
    if new:
        parameters = store.Boto3Parameters(_client(options, "ssm"), options.location.inputs)
        run.extras["stored"] = store.write(parameters, options.location, new)
    run.values = candidate
    _render(run, options)
    run.echo(f"记进参数库：{'、'.join(sorted(new)) or '没有新的'}\n")


def _outputs(options: Options, stack: str) -> dict[str, str]:
    try:
        found = _client(options, "cloudformation").describe_stacks(StackName=stack)["Stacks"]
    except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行时才导入
        if "does not exist" in str(error):
            raise StepFailed(f"栈 {stack} 不存在") from error
        raise
    return {row["OutputKey"]: row["OutputValue"] for row in (found[0].get("Outputs") or [])}


def _output(options: Options, stack: str, key: str) -> str:
    value = _outputs(options, stack).get(key)
    if not value:
        raise StepFailed(f"栈 {stack} 没有输出 {key}")
    return value


def _list_stacks(options: Options) -> dict[str, str]:
    """区域里现有的每一个栈和它的状态（删掉了的不在里面）。一次只读调用，撞名和"结果还在不在"都靠它。"""
    client = _client(options, "cloudformation")
    stacks: dict[str, str] = {}
    arguments: dict[str, Any] = {}
    while True:
        page = client.describe_stacks(**arguments)
        for row in page.get("Stacks") or []:
            stacks[str(row["StackName"])] = str(row.get("StackStatus", ""))
        token = page.get("NextToken")
        if not token:
            return stacks
        arguments["NextToken"] = token


def _group(names: guard.Names, stack: str) -> str | None:
    """这个栈按名字属于这套环境的哪一组；不属于就是 ``None``。"""
    if stack == names.addresses_stack:
        return "addresses"
    if stack == names.buildhost_stack:
        return "buildhost"
    if stack == names.vpc_stack:
        return "network"
    if stack.startswith(f"{names.coa}-"):
        return "coa"
    if stack in names.launchpad_stacks:
        return "launchpad"
    return None


def _described_parameters(options: Options, key: str, option: str, value: str) -> list[dict]:
    """参数的元数据（名字、类型），没有值。带过滤条件时这个接口会回空页加续页标记，要翻到底。"""
    ssm = _client(options, "ssm")
    rows: list[dict] = []
    arguments: dict[str, Any] = {"ParameterFilters": [{"Key": key, "Option": option, "Values": [value]}]}
    while True:
        page = ssm.describe_parameters(**arguments)
        rows += page.get("Parameters") or []
        if not page.get("NextToken"):
            return rows
        arguments["NextToken"] = page["NextToken"]


def _other_environments_of_the_prefix(names: guard.Names, stacks: dict[str, str]) -> list[str]:
    """同一个 COA 前缀、另一个环境名的 COA 栈（``<前缀>-<别的环境>-<COA 的栈名>``）。"""
    prefix, env = names.get("SCL_PREFIX"), names.get("LPCOA_COA_ENV")
    found = []
    for stack in sorted(stacks):
        if not stack.startswith(f"{prefix}-"):
            continue
        other, _, rest = stack[len(prefix) + 1 :].partition("-")
        if other != env and rest in preflight_steps.COA_ALL:
            found.append(stack)
    return found


def _prefix_parameters(options: Options) -> list[str]:
    """``/<前缀>/`` 下不是这次部署自己那条路径（``…/<环境>/deploy/``）的参数名。只读元数据。

    COA 有一批东西只按前缀命名、不带环境名：部署配置 ``/<前缀>/config``（``cn_deploy_config.py`` 覆盖写它），
    和阶段二的栈建的十几个参数（``/<前缀>/issuer``、``/<前缀>/mcp/…`` 等）。一个前缀只能有一套环境。
    """
    location = options.location
    own = f"/{location.coa_prefix}/{location.env}/deploy/"
    rows = _described_parameters(options, "Path", "Recursive", f"/{location.coa_prefix}")
    return sorted(name for row in rows if not (name := str(row.get("Name", ""))).startswith(own))


def _collisions(run: Run, options: Options, names: guard.Names, stacks: dict[str, str], stored: dict[str, str], record: dict[str, str] | None) -> list[str]:
    location = options.location
    unclaimed = sorted(stack for stack in stacks if (group := _group(names, stack)) and not run.state.claimed(group))
    problems: list[str] = []
    # 只按前缀命名的东西：这个前缀下已经有另一套环境，或者留着它的参数，就不能再用这个前缀。
    others = _other_environments_of_the_prefix(names, stacks)
    if others:
        problems.append(
            f"COA 前缀 {location.coa_prefix} 已经被另一个环境用着：{'、'.join(others[:6])}{' 等' if len(others) > 6 else ''}。"
            f"COA 的部署配置 /{location.coa_prefix}/config 和一批参数只按前缀命名，一个前缀只能有一套环境；"
            "在这个前缀下再部署会改写那个环境的配置。换一个这个账号里没用过的前缀"
        )
    if not run.state.claimed("coa"):
        leftovers = _prefix_parameters(options)
        if leftovers:
            problems.append(
                f"参数库的 /{location.coa_prefix}/ 下已经有不是这次部署写的参数：{'、'.join(leftovers[:6])}{' 等' if len(leftovers) > 6 else ''}。"
                "这个前缀有过（或正有）一套环境。换一个没用过的前缀；确实是一套已经拆掉的环境留下的，由人先删掉它们"
            )
    if unclaimed:
        problems.append(
            f"账号里已经有这个前缀和环境名的栈，而这个工作目录的状态文件里没有它们的记录：{'、'.join(unclaimed)}。"
            "要么这个名字已经被另一套环境用了（换一个前缀或环境名），要么这套环境是用另一个工作目录部署的"
            "（回到那个工作目录接着做）。没有往上部署"
        )
    mine = run.state.claimed("inputs")
    if (stored or record) and not mine:
        problems.append(
            f"参数库的 {location.inputs} 或 {location.record} 下已经有东西，而这个工作目录没有写过它们："
            "这个前缀和环境名已经有一套环境的部署输入"
        )
    elif record and record.get("run_id") != run.state.fact("run_id"):
        problems.append(f"参数库的部署记录是另一次运行写的（编号 {record.get('run_id')}，{record.get('tag')}，{record.get('state')}）")
    return problems


def _check_secrets(options: Options, values: dict[str, str]) -> tuple[list[str], str | None]:
    """两样密钥在不在、类型对不对。只读元数据：从不读值。返回（问题，模型网关密钥对象的 ARN）。"""
    manager = _client(options, "secretsmanager")
    problems: list[str] = []
    arn: str | None = None
    for secret in upinput.secrets(_settings(options), values):
        if secret.kind == "parameter":
            rows = _described_parameters(options, "Name", "Equals", secret.name)
            kind = rows[0].get("Type") if rows else None
            if kind is None:
                problems.append(f"缺少{secret.what}：要一个 {secret.wanted}（{secret.read_by}读它）")
            elif kind != "SecureString":
                problems.append(f"{secret.what}的类型不对：参数 {secret.name} 是 {kind}，应当是 SecureString（删掉重建）")
            elif secret.default_key and rows[0].get("KeyId") != upinput.DEFAULT_PARAMETER_KEY:
                problems.append(
                    f"{secret.what}：参数 {secret.name} 是用 {rows[0].get('KeyId')} 加密的，不是账号默认的密钥 {upinput.DEFAULT_PARAMETER_KEY}。"
                    f"{secret.read_by}的角色只有读这个参数的权限，没有 kms:Decrypt，读不出来。"
                    f"换一个用默认密钥加密的参数，或者去掉 {guard.MODEL_KEY_PARAMETER}、照安装手册第 5 步为这套环境另存一份"
                )
            continue
        try:
            found = manager.describe_secret(SecretId=secret.name)
        except Exception as error:  # noqa: BLE001
            if _code(error) != "ResourceNotFoundException":
                raise
            problems.append(f"缺少{secret.what}：要一个 {secret.wanted}（{secret.read_by}读它）")
            continue
        if found.get("DeletedDate"):
            problems.append(f"{secret.what}：密钥对象 {secret.name} 已经被安排删除")
        else:
            arn = str(found["ARN"])
    if problems:
        problems.append(upinput.SECRETS_HOW)
    return problems, arn


#: 每个区域的 VPC 配额（Service Quotas 里的代码）。一套环境一个 VPC；装进已有的 VPC 时一个都不建。
VPC_QUOTA = ("vpc", "L-F678F1CE")
#: 每个可用区的 NAT 网关配额。新建的 VPC 建一个，在区域列出的第一个可用区；装进已有的 VPC 时一个都不建。
NAT_QUOTA = ("vpc", preflight_steps.NAT_QUOTA)


def _every(method: Callable[..., dict[str, Any]], key: str, **arguments: Any) -> list[dict[str, Any]]:
    """一个分页的 EC2 列表接口的全部行。"""
    rows: list[dict[str, Any]] = []
    while True:
        page = method(**arguments)
        rows += page.get(key) or []
        if not page.get("NextToken"):
            return rows
        arguments["NextToken"] = page["NextToken"]


def _nat_zone_problems(options: Options) -> list[str]:
    """NAT 网关要落的那个可用区放不放得下它（数法和预检的 quota.nat_gateways_per_zone 是同一处）。"""
    ec2 = _client(options, "ec2")
    zone = preflight_steps.nat_zone(
        ec2.describe_availability_zones().get("AvailabilityZones") or [],
        _every(ec2.describe_subnets, "Subnets", Filters=[{"Name": "default-for-az", "Values": ["true"]}]),
    )
    if zone is None:
        return ["读不出这个区域的可用区，算不出新建的 VPC 的 NAT 网关落在哪里：看部署身份能不能调 ec2:DescribeAvailabilityZones"]
    gateways = _every(ec2.describe_nat_gateways, "NatGateways", Filter=[{"Name": "state", "Values": list(preflight_steps.NAT_COUNTED_STATES)}])
    ids = sorted({row["SubnetId"] for row in gateways if row.get("SubnetId")})
    used = preflight_steps.nat_gateways_in(zone, gateways, _every(ec2.describe_subnets, "Subnets", SubnetIds=ids) if ids else [])
    service, code = NAT_QUOTA
    quota = int(_client(options, "service-quotas").get_service_quota(ServiceCode=service, QuotaCode=code)["Quota"]["Value"])
    if used + 1 <= quota:
        return []
    return [
        f"新建的 VPC 把 NAT 网关放在可用区 {zone}（区域列出的第一个可用区，不能选）。这个可用区的 NAT 网关配额是 {quota}，"
        f"已经有 {used} 个；这次部署还要建 1 个。先提额（Service Quotas，代码 {code}），或者装进一个已有的 VPC（输入文件里“网络”那一组）"
    ]


def _local_python_problems() -> list[str]:
    """跑本工具和下层 Python 工具的这个解释器：要有 boto3，并且新到认得 AgentCore 的控制面。

    旧的 boto3 要到第一个用到这个服务的步骤才报错，最坏是阶段二做完之后的预检。
    """
    try:
        import boto3  # noqa: PLC0415
    except ImportError:
        return ["这个 python3 里没有 boto3：本工具和几个下层工具都要它"]
    if "bedrock-agentcore-control" not in boto3.Session().get_available_services():
        return [f"这个 python3 里的 boto3（{boto3.__version__}）不认得 bedrock-agentcore-control：太旧了，预检和接线工具要它。升级 boto3"]
    return []


def _network_problems(run: Run, options: Options, values: dict[str, str], stored: dict[str, str]) -> list[str]:
    """新建 VPC 之前能查的三样：网段和账号里已有的 VPC 重叠、VPC 的配额、NAT 网关那个可用区的配额。装进已有的 VPC 时都不查
    （那个 VPC 合不合要求由网络这一步只读核对）；VPC 已经建过也不查。"""
    if run.state.claimed("network") or _settings(options).gives_a_vpc:
        return []
    ec2 = _client(options, "ec2")
    vpcs: list[dict] = []
    arguments: dict[str, Any] = {}
    while True:
        page = ec2.describe_vpcs(**arguments)
        vpcs += page.get("Vpcs") or []
        if not page.get("NextToken"):
            break
        arguments["NextToken"] = page["NextToken"]
    problems: list[str] = []
    wanted = ipaddress.ip_network(values["LPCOA_VPC_CIDR"])
    blocks = {row.get("CidrBlock") for row in vpcs} | {a.get("CidrBlock") for row in vpcs for a in row.get("CidrBlockAssociationSet") or []}
    overlapping = sorted(block for block in blocks if block and ipaddress.ip_network(block).overlaps(wanted))
    if overlapping:
        # 输入已经记进参数库之后（账号里后来才多出这个 VPC）：只改输入文件会被“与记下的不同”再拦一次，所以两处一起说。
        also = f"；这一项已经记在参数库里，同时改参数库——{_inputs_set(options, {'LPCOA_VPC_CIDR': '<新网段>'})}" if "LPCOA_VPC_CIDR" in stored else ""
        problems.append(
            f"LPCOA_VPC_CIDR（{values['LPCOA_VPC_CIDR']}）与账号里已有的 VPC 的网段重叠：{'、'.join(overlapping)}。在输入文件里另给一个网段{also}"
        )
    service, code = VPC_QUOTA
    quota = int(_client(options, "service-quotas").get_service_quota(ServiceCode=service, QuotaCode=code)["Quota"]["Value"])
    if len(vpcs) + 1 > quota:
        problems.append(
            f"这个区域的 VPC 配额是 {quota}，已经有 {len(vpcs)} 个；这次部署还要建 1 个。"
            f"先提额（Service Quotas，代码 {code}），或者装进一个已有的 VPC（输入文件里“网络”那一组）"
        )
    return problems + _nat_zone_problems(options)


def _owns_a_vpc(options: Options, stack: str) -> bool:
    """这个栈的资源里有没有 VPC。分辨两种环境只看这一条事实，不看版本号。"""
    cloudformation = _client(options, "cloudformation")
    arguments: dict[str, Any] = {"StackName": stack}
    while True:
        page = cloudformation.list_stack_resources(**arguments)
        if any(row.get("ResourceType") == "AWS::EC2::VPC" for row in page.get("StackResourceSummaries") or []):
            return True
        if not page.get("NextToken"):
            return False
        arguments["NextToken"] = page["NextToken"]


def _own_vpc_problems(options: Options, names: guard.Names, stacks: dict[str, str], stored: dict[str, str]) -> list[str]:
    """这条命令只把环境装进一个不属于任何组件的 VPC。数据服务的网络栈或构建主机栈自己拥有 VPC 的环境，
    不是这条命令开始装的：它没装完时不能由这条命令接着装，装完了的用升级命令。"""
    owners = [stack for stack in (names.coa_stack("network"), names.buildhost_stack) if stack in stacks and _owns_a_vpc(options, stack)]
    if not owners and not ("SCL_VPC_CIDR" in stored and "SCL_VPC_ID" not in stored):
        return []
    what = f"{'、'.join(owners)} 自己拥有 VPC" if owners else "参数库里记的是 SCL_VPC_CIDR，没有 SCL_VPC_ID"
    return [
        f"{what}：这套环境每个组件各有一个 VPC。从零部署把环境装进一个不属于任何组件的 VPC，"
        "不能接着装这样的环境。还没装完：用开始装它的那个发布标签把它装完；已经装完：用 lpcoa-deploy upgrade，升级不动它的网络"
    ]


def _do_inputs(run: Run, options: Options) -> None:
    location, settings = options.location, _settings(options)
    problems: list[str] = []
    absent = [tool for tool in LOCAL_TOOLS if shutil.which(tool, path=run.environment.get("PATH")) is None]
    if absent:
        problems.append(
            f"这台机器上没有：{'、'.join(absent)}。下层工具要用它们，控制台的策略引擎要在这里交叉编译"
            "（docs/deployment-guide/install.md 第 2 步）"
        )
    if run.state.fact("account") is None:
        run.state.remember(account=_client(options, "sts").get_caller_identity()["Account"])
    if run.state.fact("run_id") is None:
        run.state.remember(run_id=secrets.token_hex(3))
    seed = upinput.seed(settings, repo=run.repo, tag=run.tag, commit=run.commit, account=run.fact("account"))
    names = guard.Names(seed)

    ssm = _client(options, "ssm")
    # 换标签续跑、开始关口还没过：参数库里留着这一版的变量清单去掉了的名字（按旧标签记下的）不在这里拦——去掉它们是开始关口的
    # 条目，去掉之前值要不要先记下来写在条目里。记下来，什么都不动，由开始关口连同它的全部条目一起说（``upgrade._gate``）。
    # 不是续跑，或者过了开始关口：照旧整份拒绝。
    not_ready: list[str] = []
    if run.state.fact("continued_from") and run.state.status(START_GATE) != state_module.PASSED:
        stored, outside = store.read_known(store.Boto3Parameters(ssm, location.inputs), location)
        if outside:
            not_ready.append(f"参数库里有这一版的变量清单里没有的名字：{'、'.join(outside)}。{hostenv.RETIRED_NAME_HINT}")
    else:
        stored = store.read(store.Boto3Parameters(ssm, location.inputs), location)
    record = store.read_record(store.record_parameters(ssm, location), location)
    stacks = _list_stacks(options)
    problems += _local_python_problems()
    problems += _collisions(run, options, names, stacks, stored, record)

    changed = sorted(name for name, value in seed.items() if name in stored and stored[name] != value)
    if run.state.fact("continued_from"):
        # 用更新的标签续跑：参数库里的标签和提交还是旧的那一对，由 store-inputs 那一步换成新的。连着换标签时，
        # 中间那个标签也许没走到 store-inputs：参数库里记的是这条链上更早的某一个标签。
        chain = run.state.fact("continued_chain") or [run.state.fact("continued_from")]
        moved = {"LPCOA_RELEASE_TAG": {entry["tag"] for entry in chain}, "SCL_EXPECT_COMMIT": {entry["commit"] for entry in chain}}
        changed = [name for name in changed if stored[name] not in moved.get(name, ())]
    problems += _continuation_problems(run, options, names, stacks)
    problems += _own_vpc_problems(options, names, stacks, stored)
    problems += _changed_problems(run, options, changed, seed)
    secret_problems, arn = _check_secrets(options, seed)
    problems += secret_problems
    values = {**stored, **seed}
    if arn is not None:
        if stored.get("SCL_LLM_API_KEY_SECRET_ARN", arn) != arn:
            problems.append(
                "UP_LLM_API_KEY_SECRET 指的密钥对象不是参数库里已经记下的那一个（SCL_LLM_API_KEY_SECRET_ARN）。不是有意换的，把输入文件改回去。"
                f"有意要换：先改参数库再重跑——{_inputs_set(options, {'SCL_LLM_API_KEY_SECRET_ARN': arn})}；"
                "已经建好的栈是按旧值建的，改之前确认这一项还没有被用上"
            )
        values["SCL_LLM_API_KEY_SECRET_ARN"] = seed["SCL_LLM_API_KEY_SECRET_ARN"] = arn
    try:
        store.require_valid(values, location)
    except guard.Refused as refusal:
        problems += refusal.problems
    else:
        problems += _network_problems(run, options, values, stored)
    items, more = _gate_items(run)
    problems += more
    unknown = sorted(set(options.confirm) - {item.key for item in items if item.kind == "confirm"})
    if unknown:
        problems.append("--confirm 给的不是这次部署要确认的条目：" + "、".join(unknown))
    for item in items:
        # 确认和放行一样不能预先给：这一关停过一次、人看到它问的是什么之后才认。
        gate = f"gate-{item.gate}"
        if item.key in options.confirm and not run.state.confirmed(item.key) and run.state.status(gate) != state_module.FAILED:
            problems.append(f"--confirm {item.key} 给早了：{gate} 这一关还没有停下来问过。先不带它跑，到那一关看清它问的是什么")
    problems += override_problems(run, options, SPECS, UP_CHECK_KINDS)
    if not problems and settings.gives_a_vpc and run.state.status("network") != state_module.PASSED:
        # 操作者给的 VPC 合不合要求，现在就只读地核对：等到网络那一步才说，发布桶和三个公网地址已经建了。
        # 网络那一步过了之后不再在这里查：记下的 VPC 由之后每一步的预检各看各的。
        if run.local(STEPS_BY_ID["inputs"], _network(run, options, "given", *_given_vpc(run, options)), check=False) != 0:
            problems.append(
                "你给的 VPC 没有过只读核对：哪几条不满足，上面逐条说了。什么都还没有建。改好这个 VPC 或输入文件里的那几项再跑；"
                "对它的要求见 docs/deployment-guide/faq.md 的“装进已有的 VPC 要满足什么”"
            )
    if problems:
        raise StepFailed("开始之前的核对没有通过，什么都没有动：\n  - " + "\n  - ".join(problems))
    if not_ready:
        # 不看旧标签的作业（那一眼会开构建主机）、不取环境锁、不导出：这次运行到开始关口就停，关口把条目全打出来。
        _take_over(run)
        run.values = values
        run.extras.update(stored=stored, stacks=stacks, seed=seed, conditions=items, record=record, inputs_not_ready=not_ready)
        run.echo("参数库里的部署输入还不是这一版要的样子。这里不拦：到开始关口，连同它的条目一起说\n")
        return
    # 别的都过了才看旧标签的作业：这一眼要经命令通道，构建主机关着时会被开起来——反正要被拒绝的运行不为它开机。
    running = _earlier_jobs_running(run, options, guard.Names(values).buildhost_stack in stacks)
    if running:
        raise StepFailed(
            "开始之前的核对没有通过。为了看旧标签的作业，构建主机现在开着（原来关着的话是这一步开的）；别的什么都没有动：\n  - "
            + "\n  - ".join(running)
        )

    take_lock(run, options, "up")
    _take_over(run)
    arm_override(run, options)
    run.values = values
    run.extras.update(stored=stored, stacks=stacks, seed=seed)
    run.extras["conditions"] = items
    if items:
        run.echo("换标签续跑等于一次升级，这次要过的关口：" + "；".join(f"{item.key}（gate-{item.gate}）{item.title}" for item in items) + "\n")
    run.extras["record"] = record
    _render(run, options)
    run.echo(
        f"输入 {len(seed)} 项（其中操作者给的 {len(settings.given) + len(settings.up)} 项），参数库里已有 {len(stored)} 项；"
        f"两样密钥都在、类型对；这个前缀和环境名在账号里的栈：{len([s for s in stacks if _group(names, s)])} 个，都是这个工作目录建的\n"
    )


def _inputs_set(options: Options, values: dict[str, str]) -> str:
    """改参数库里这几项的整条命令，照抄就能跑（部署输入里没有密钥，值不带单引号）。"""
    location = options.location
    return (
        f"{DEPLOY_TOOL} inputs set --coa-prefix {location.coa_prefix} --env {location.env} --region {location.region}"
        + (f" --profile {options.profile}" if options.profile else "")
        + "".join(f" {name}='{value}'" for name, value in sorted(values.items()))
        + " --execute"
    )


def _changed_problems(run: Run, options: Options, changed: list[str], seed: dict[str, str]) -> list[str]:
    """这次推出的值与参数库里已经记下的不同：分开说是谁给的，各自怎么办。本命令不替人改已经记下的值。

    - 输入文件里写着的：多半是文件被改了，改回去；有意要改，先改参数库。
    - 输入文件里没有写的（默认值、由别的项或这份检出推出的）：换标签续跑时是新标签换了构建输入或默认值——这样的项有的不能
      写进输入文件，值也只有检出知道；不是续跑时，是输入文件里写着它（或推出它的那一项）的那一行被改了或去掉了。

    每一种都把改参数库的整条命令连同新值打出来：照着做完重跑，这一条就过去了。
    """
    if not changed:
        return []
    given = _settings(options).given
    written = [name for name in changed if name in given]
    derived = [name for name in changed if name not in given]
    caution = "已经建好的栈是按旧值建的，改之前确认这一项还没有被用上"
    problems: list[str] = []
    if written:
        problems.append(
            f"输入文件给出的 {'、'.join(written)} 与参数库里已经记下的不同。本命令不替人改已经记下的值："
            "不是有意改的，把输入文件改回去。有意要改（比如网段与已有的 VPC 重叠、用到它的栈还没有建）：输入文件留着新值，"
            f"先改参数库再重跑——{_inputs_set(options, {name: seed[name] for name in written})}；{caution}"
        )
    earlier = run.state.fact("continued_from")
    if derived and earlier:
        also = "（上面那几项改了的话，也可能是由它们推出来的）" if written else ""
        problems.append(
            f"这份检出（{run.tag}）推出的 {'、'.join(derived)} 与参数库里已经记下的不同（那是按 {earlier['tag']} 记的）：新标签换了构建输入或默认值{also}。"
            "本命令不替人改已经记下的值；这几项不用写进输入文件（由检出里的清单推出的那几项写了会被拒）。要用新标签的值，先改参数库再重跑——"
            f"{_inputs_set(options, {name: seed[name] for name in derived})}；{caution}"
        )
    elif derived:
        problems.append(
            f"输入文件里没有写、取默认值或由别的项推出的 {'、'.join(derived)} 与参数库里已经记下的不同：多半是输入文件里原来写着它"
            "（或推出它的那一项）的那一行被改了或去掉了。不是有意改的，把输入文件改回去。有意要改：先改参数库再重跑——"
            f"{_inputs_set(options, {name: seed[name] for name in derived})}；{caution}"
        )
    return problems


def _take_over(run: Run) -> None:
    """换标签续跑从这里起作数：把旧标签的状态文件记为“已经由这个标签接着做”，旧标签从此不能再跑。

    开始之前的核对通过之前不记：那时这次续跑什么都没有动，核对让人“回到旧标签把那一步做完”时旧标签要还能跑
    （``continuation`` 只建新标签的状态文件；没接手的续跑每次运行都按旧标签现在的状态文件重建，再打一个标签时
    接的也是旧标签，见 ``taken_over``、``_deployment_behind``）。
    """
    earlier = run.state.fact("continued_from")
    if not earlier:
        return
    try:
        old = state_module.State.load(run.work / f"up-{earlier['tag']}.json")
    except state_module.StateError:
        return  # 旧标签的状态文件不在了：没有可以再跑的旧标签
    taken = old.data.get("superseded_by")
    if taken not in (None, run.tag):
        raise StepFailed(f"{earlier['tag']} 的那次部署已经用 {taken} 续跑过：接着用 {taken}")
    if taken is None:
        old.data["superseded_by"] = run.tag
        old.save()


def taken_over(state: state_module.State) -> bool:
    """这份状态文件是换标签续跑的、而且已经接手（旧标签的状态文件记着由它接着做）。不是续跑的也算：没有要接手的。"""
    earlier = state.fact("continued_from")
    if not earlier:
        return True
    try:
        old = state_module.State.load(state.path.parent / f"up-{earlier['tag']}.json")
    except state_module.StateError:
        return True  # 旧标签的状态文件不在了：没法重建，照这一份接着做
    return old.data.get("superseded_by") == state.data["identity"]["tag"]


def _deployment_behind(state: state_module.State) -> state_module.State:
    """这份状态文件说的那次部署现在做到哪：它自己是一次没接手的续跑时（什么都没做），是它前面那个标签的状态文件。"""
    while not taken_over(state):
        state = state_module.State.load(state.path.parent / f"up-{state.fact('continued_from')['tag']}.json")
    return state


def continued_tag(work: Path, tag: str) -> str:
    """``--continue-from <标签>`` 实际接的是哪个标签的部署。给的标签自己是一次没接手的续跑时，是它前面那个。"""
    try:
        return str(_deployment_behind(state_module.State.load(work / f"up-{tag}.json")).data["identity"]["tag"])
    except state_module.StateError:
        return tag


def _diff_item(run: Run) -> conditions.Item:
    earlier = run.state.fact("continued_from") or {}
    return conditions.Item(
        version="up", id="diff-read", gate="coa", kind="confirm",
        title=f"读过 COA 的只读差异：从 {earlier.get('tag')} 到 {run.tag}，已经建好的栈会被改成什么",
        why=(
            "这次是用更新的标签续跑，COA 的一部分栈已经按旧标签建好：差异不再是“全部新建”，脚本判断不了它该不该有。"
            "带数据的资源被替换或删除，部署下去就来不及了"
        ),
        how=(
            f"差异的全文在 {run.work / 'logs' / run.tag / 'coa-diff.log'}，末尾列出了删除和替换的行。对着两个标签之间的改动读；"
            "身份源的数据库、图数据库集群、搜索域、任何一张表或桶被替换或删除，证书或 CA 的资源有变化，就不要确认"
        ),
        who="操作者", run=(),
    )  # fmt: skip


def _gate_items(run: Run) -> tuple[list[conditions.Item], list[str]]:
    """这次运行的关口要问的条目。从零部署没有；用更新的标签续跑是把已经部署的东西升一次级，和升级命令问同样的事：

    每个关口各有一个起点（``gates_from``，见 ``_gates_from``）：（起点的版本，新版本] 每个版本的一次性步骤清单
    （``upgrades/<版本>.json``）里属于这个关口的条目；COA 已经有栈时再加“读过差异”。连着换几次标签时，起点不是上一个标签，
    是那个关口守着的东西现在所在的版本——中间那个标签没走到的关口，它的条目这一次照样问。
    新版本没有清单文件时拒绝，和升级一样（续跑开始时已经查过一次；这里是每次运行都重读）。
    """
    earlier = run.state.fact("continued_from")
    if not earlier:
        return [], []
    starts = run.state.fact("gates_from") or {}
    items: list[conditions.Item] = []
    try:
        for gate in conditions.GATES:
            since = _version(str(starts.get(gate) or earlier["tag"]))
            items += [item for item in conditions.collect(run.repo, since, _version(run.tag)) if item.gate == gate]
    except conditions.ConditionError as error:
        return [], [str(error)]
    if run.state.fact("diff_is_an_update"):
        items.append(_diff_item(run))
    return items, []


def _gates_from(earlier: state_module.State) -> dict[str, str]:
    """换标签续跑时，每个关口的清单从哪个标签（不含）数起。``earlier`` 是被接着做的那个标签的状态文件。

    - 旧标签是从零开始的：四个关口都从它数起——已经有的东西都是它建的。
    - 旧标签自己也是续跑（连着换标签）：它没走到的关口，它那个版本的条目没人问过，所以起点不能简单地挪到它身上。
      * ``start``、``finish``：沿用它的起点。它问过并确认了的条目，确认随状态文件带过来，不再问。
      * ``coa``：它开始时 COA 还没有栈——现在有的都是它自己建的——从它数起；否则沿用它的起点。
      * ``console``：从控制台主机**现在所在的标签**数起（建它的标签，或者上一次把它更新到的标签）。
    """
    tag = str(earlier.data["identity"]["tag"])
    if not earlier.fact("continued_from"):
        return dict.fromkeys(conditions.GATES, tag)
    before = earlier.fact("gates_from") or dict.fromkeys(conditions.GATES, str(earlier.fact("continued_from")["tag"]))
    return {
        "start": before["start"],
        "coa": before["coa"] if earlier.fact("diff_is_an_update") else tag,
        "console": str(earlier.fact("launchpad_tag") or tag),
        "finish": before["finish"],
    }


def _earlier_jobs_running(run: Run, options: Options, build_host_exists: bool) -> list[str]:
    """用更新的标签续跑之前：旧标签留在构建主机上的作业还在跑吗。在跑就不开始——不在它旁边对同一批栈再起一遍。

    看的是旧标签的状态文件里构建主机上**每一个启动过、没有记着成功的作业**：先启动的阶段二，和步骤自己的作业——不管那一步
    记的是“进行中”还是“失败”（记成失败的作业也可能还活着：通道出过错、记录写在作业结束之前）。旧标签自己也是续跑、
    而且还没看完它前面那个标签的作业时，顺着往前一起看。都结束过一次之后记下来，以后不再看。
    """
    earlier = run.state.fact("continued_from")
    if not earlier or run.state.fact("earlier_jobs_settled"):
        return []
    names: list[str] = []
    tag: str | None = str(earlier["tag"])
    seen: set[str] = set()
    while tag and tag not in seen:
        seen.add(tag)
        try:
            old = state_module.State.load(run.work / f"up-{tag}.json")
        except state_module.StateError as error:
            return [f"读不了 {tag} 的状态文件，没法确认它的作业是不是都结束了：{error}"]
        for record in old.data.get("steps", {}).values():
            job = record.get("job")
            if job and job.get("started") and record.get("status") != state_module.PASSED and job.get("host") == BUILD_HOST:
                names.append(str(job["name"]))
        for job in old.data.get("prestarted", {}).values():
            if job.get("started") and job.get("host") == BUILD_HOST:
                names.append(str(job["name"]))
        before = old.fact("continued_from")
        tag = str(before["tag"]) if before and not old.fact("earlier_jobs_settled") else None
    alive = []
    if names and build_host_exists:  # 构建主机的栈不在了：上面不会有在跑的作业
        channel = run.channel(BUILD_HOST)
        alive = [name for name in dict.fromkeys(names) if channel.view(name, 1 << 40).state == "running"]
    if alive:
        return [
            f"{'、'.join(sorted(seen))} 的作业还在构建主机上跑：{'、'.join(alive)}。新标签不在它旁边对同一批栈再部署一遍。"
            f"等它结束再续跑（日志在主机的 {options.build_host.job_root}/<作业名>/log）；确实不要它了，由人到主机上停掉它"
        ]
    run.state.remember(earlier_jobs_settled=True)
    return []


def _continuation_problems(run: Run, options: Options, names: guard.Names, stacks: dict[str, str]) -> list[str]:
    """用更新的标签续跑时，Launchpad 能不能接着做。它的主机是按配置里的标签建的，``deploy_cn.py`` 不会把它换到新标签。"""
    if not run.state.fact("continued_from") or run.state.status("launchpad-apply") == state_module.PASSED:
        return []  # 不是续跑；或者 Launchpad 已经整个建好：留着，后面用升级的那一段把控制台更新到新标签
    if run.state.fact("launchpad_tag") == run.tag:
        return []  # 配置已经按新标签写过：现在账号里的 Launchpad 栈是这个标签自己这一次建的
    existing = sorted(stack for stack in stacks if _group(names, stack) == "launchpad")
    if not existing:
        return []
    host, nlb = names.get("LPCOA_LAUNCHPAD_STACK_NAME"), names.lp_stack("launchpad-cn-console-nlb")
    earlier = run.state.fact("continued_from")["tag"]
    if host in stacks or nlb in stacks:
        there = "、".join(f"{stack}（{stacks[stack]}）" for stack in (host, nlb) if stack in stacks)
        return [
            f"Launchpad 按 {earlier} 建到一半（{there}），deploy_cn.py 不能换一个标签接着做它。两条路："
            f"失败不是工具或产品的缺陷时，回到 {earlier} 的检出重跑 {earlier} 的那条命令把 Launchpad 这一步做完"
            f"（这次续跑还什么都没有动，{earlier} 可以接着跑；它过了这一步会接着往下做，停在哪里都行），再回到这份检出续跑；"
            "否则照卸载一篇的第 4 步（docs/deployment-guide/uninstall.md）把主机栈和负载均衡栈删掉（终止保护由人先解除；数据卷留下），再带 --launchpad-host-rebuild 续跑"
        ]
    if not (options.launchpad_host_rebuild or run.state.fact("host_rebuild")):
        return [
            f"Launchpad 按 {earlier} 建过一部分，留下了 {'、'.join(existing)}（主机栈不在）。在留下的数据卷上重新建主机，"
            "要明说：续跑时加 --launchpad-host-rebuild（deploy_cn.py 的 host_rebuild；这条路没有在真实环境上演练过）"
        ]
    return []


def take_lock(run: Run, options: Options, command: str) -> None:
    """同一套环境同一时间只有一次 up 或 upgrade：参数库里的一把锁（条件写入，谁先写上是谁的），命令结束时放掉。

    工作目录另有一把文件锁（命令行里拿）；这一把管的是两个工作目录、两台机器。进程被杀掉来不及放时锁会留下：
    同一次运行（编号相同）重跑直接接着用；别的运行要人确认那一次已经不在跑，带 ``--break-lock <编号>``。
    """
    client, location, mine = _client(options, "ssm"), options.location, run.fact("run_id")
    holder = {"run_id": mine, "command": command, "tag": run.tag, "at": state_module.now()}
    found = store.acquire_lock(client, location, holder)
    if found is not None and found.get("run_id") not in (mine, options.break_lock):
        raise StepFailed(
            f"这套环境上另有一次 {found.get('command')}（编号 {found.get('run_id')}，{found.get('tag')}，{found.get('at')} 拿的锁）还没有结束。"
            f"等它做完。确认它已经不在跑了（进程被杀、机器断了，没来得及放锁），重跑时加 --break-lock {found.get('run_id')}"
        )
    if found is not None:
        store.acquire_lock(client, location, holder, replace=True)
    run.extras["unlock"] = lambda: store.release_lock(client, location, mine)


def _do_bootstrap(run: Run, options: Options) -> None:
    status = run.extras["stacks"].get(ACCOUNT_BOOTSTRAP)
    if status is None:
        raise StepFailed(
            f"账号里没有 CDK 引导栈 {ACCOUNT_BOOTSTRAP}。两个产品现在都经它部署；"
            "先在这个账号和区域做一次 cdk bootstrap（docs/deployment-guide/faq.md 的“账户里的前置不满足怎么办”）"
        )
    if status not in preflight_steps.READY:
        raise StepFailed(
            f"账号的 CDK 引导栈 {ACCOUNT_BOOTSTRAP} 是 {status}，不是完成状态。它是账号里别的环境也在用的栈："
            "先看清它为什么停在这个状态（栈事件），不要为了这次部署随手重做 bootstrap"
        )
    run.echo(f"{ACCOUNT_BOOTSTRAP}：{status}。用账号现有的引导栈\n")


def _record(run: Run, options: Options, state: str) -> None:
    record = {
        "tag": run.tag, "commit": run.commit, "state": state, "at": state_module.now(),
        "previous_tag": "", "previous_commit": "", "run_id": run.fact("run_id"),
    }  # fmt: skip
    earlier = run.state.fact("continued_from")
    if earlier:
        record["continued_from"] = f"{earlier['tag']}@{earlier['commit']}"
    store.write_record(store.record_parameters(_client(options, "ssm"), options.location), record)


def _do_store_inputs(run: Run, options: Options) -> None:
    run.state.claim("inputs")  # 先记下"这条路径是这次部署写的"，再写
    stored, seed, record = run.extras["stored"], run.extras["seed"], run.extras.get("record")
    if not stored or (record or {}).get("tag") != run.tag:
        _record(run, options, "deploying")  # 第一次；或者用更新的标签续跑：记录里换成新标签，带上是从哪个标签续的
    new = {name: value for name, value in seed.items() if stored.get(name) != value}
    if new:
        parameters = store.Boto3Parameters(_client(options, "ssm"), options.location.inputs)
        run.extras["stored"] = store.write(parameters, options.location, new)
    run.echo(f"参数库：记下这次部署；写了 {len(new)} 项输入\n")
    run.local(STEPS_BY_ID["store-inputs"], _preflight(run, options, "validate", "--env-file", str(run.env_file), cloud=False))


def _inputs_not_stored(run: Run, options: Options) -> str | None:
    missing = sorted(name for name, value in run.extras["seed"].items() if run.extras["stored"].get(name) != value)
    return f"输入里的 {'、'.join(missing)} 还没有写进参数库" if missing else None


def _do_finish_record(run: Run, options: Options) -> None:
    _record(run, options, "done")
    run.echo(f"参数库：{run.tag} 部署完成。以后升级用 lpcoa-deploy upgrade，输入从参数库读\n")


# ---- "结果还在不在" ------------------------------------------------------------------------

Verify = Callable[[Run, Options], "str | None"]


#: 栈在、而且稳定：完成状态，和"上一次更新失败后回滚完了"（资源都在，是更新之前的样子，可以再更新）。
PRESENT = (*preflight_steps.READY, "UPDATE_ROLLBACK_COMPLETE")


def _stacks_ready(pick: Callable[[guard.Names], list[str]]) -> Verify:
    """一步建的栈还在不在。三种情形分开：不存在才是"结果不在了"（重做）；正在变的等它停下；停在失败状态的让人看。

    不分的话，阶段二在构建主机上后台跑着、正好更新到阶段一的某个栈时重跑，会在它旁边再起一个阶段一的作业。
    """

    def verify(run: Run, options: Options) -> str | None:
        if run.extras.get("stacks_stale"):
            # 这次运行里已经有步骤改过账号（比如前面一步刚重做过）：开头读的那张栈的清单不作数了，重读。
            run.extras["stacks"] = _list_stacks(options)
            run.extras["stacks_stale"] = False
        stacks = run.extras["stacks"]
        wanted = pick(_names(run))
        moving = [f"{stack}（{stacks[stack]}）" for stack in wanted if stacks.get(stack, "").endswith("_IN_PROGRESS")]
        if moving:
            raise StepFailed(
                f"栈 {'、'.join(moving)} 正在变（多半是阶段二的作业正更新到它）。没有重做任何东西；等它停下来，再跑同一条命令"
            )
        broken = [f"{stack}（{stacks[stack]}）" for stack in wanted if stack in stacks and stacks[stack] not in PRESENT]
        if broken:
            raise StepFailed(
                f"栈 {'、'.join(broken)} 停在失败状态。这一步原来是通过的，是之后坏的：先看栈事件弄清原因。"
                "本工具不重做这一步，也不清理失败的栈"
            )
        missing = [stack for stack in wanted if stack not in stacks]
        return f"栈 {'、'.join(missing)} 不存在" if missing else None

    return verify


def _early_job_running(run: Run) -> str | None:
    """先启动、还没被认领的阶段二作业如果还在构建主机上跑，返回它的名字。"""
    early = run.state.data.get("prestarted", {}).get("coa-phase-2")
    if not early or not early.get("started") or early.get("adopted") or early.get("failed"):
        return None
    view = run.channel(BUILD_HOST).view(early["name"], 1 << 40)
    return early["name"] if view.state == "running" else None


def _not_beside_phase_two(verify: Callable[[Run], "str | None"]) -> Callable[[Run], "str | None"]:
    """构建主机上的步骤要重做时：阶段二的作业还在跑就不做（同一份检出里并排装依赖、构建、重写合成结果）。"""

    def wrapped(run: Run) -> str | None:
        gone = verify(run)
        if not gone:
            return None
        running = _early_job_running(run)
        if running:
            raise StepFailed(
                f"{gone}，这一步本来要重做；但阶段二的作业 {running} 正在构建主机上跑，不在它旁边重做构建主机上的步骤。"
                "等它结束再跑同一条命令（停在这里不会动那个作业）"
            )
        return gone

    return wrapped


def _stored(*variables: str) -> Verify:
    def verify(run: Run, options: Options) -> str | None:
        missing = [name for name in variables if name not in run.extras["stored"]]
        return f"参数库里没有 {'、'.join(missing)}" if missing else None

    return verify


def _all(*checks: Verify) -> Verify:
    def verify(run: Run, options: Options) -> str | None:
        return next((found for check in checks if (found := check(run, options))), None)

    return verify


def _file(pick: Callable[[Run], Path]) -> Verify:
    def verify(run: Run, options: Options) -> str | None:
        return None if pick(run).is_file() else f"{pick(run)} 不在了"

    return verify


def _on_build_host(needed_until: str, script: Callable[[Run, Options], str], what: str) -> Verify:
    """构建主机上的结果：只在还用得着的时候（``needed_until`` 那一步通过之前）经命令通道看一眼。"""

    def verify(run: Run, options: Options) -> str | None:
        if run.state.status(needed_until) == state_module.PASSED:
            return None
        result = run.channel(BUILD_HOST).command(script(run, options), comment=f"lpcoa-deploy check {what}")
        return None if result.status == "Success" and result.exit_code == 0 else f"构建主机上{what}"

    return verify


# ---- 快照比对；日志里要人看的行 -------------------------------------------------------------

#: 部署日志里要人看的词：只有首次部署才走到的语句（主机角色的权限等）出错时，日志里是这些词。
LOG_MARKS = re.compile(r"AccessDenied|Could not|incomplete|_FAILED|ROLLBACK")


def _log_notes(step_id: str) -> Callable[[Run, Options], None]:
    def do(run: Run, options: Options) -> None:
        try:
            lines = run.log_path(step_id).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        found = [f"{number}: {line.strip()[:200]}" for number, line in enumerate(lines, start=1) if LOG_MARKS.search(line)]
        if not found:
            run.echo(f"{step_id} 的日志里没有 {LOG_MARKS.pattern}\n")
            return
        run.echo(
            f"{step_id} 的日志（{run.log_path(step_id)}）里有 {len(found)} 行要人看一眼。这一步是通过的，这些不算失败；"
            "逐行看一眼：\n" + "".join(f"  {line}\n" for line in found[:20]) + ("  ……\n" if len(found) > 20 else "")
        )

    return do


def _with_leftovers_hint(call: Callable[[Run], Any], options: Options) -> Callable[[Run], Any]:
    """COA 的两个阶段失败时，说清重跑之前要人做的那一步（本工具不清理、不关保护）。"""

    def wrapped(run: Run) -> Any:
        try:
            return call(run)
        except StepFailed as failure:
            location = options.location
            raise StepFailed(
                f"{failure}\n重跑之前：看失败的栈停在什么状态；按固定名字查回滚有没有留下东西（只读）——"
                f"python3 coa/scripts/lib/retained_resources.py leftovers --prefix {location.coa_prefix} --env {location.env} "
                f"--region {location.region} --stack <失败的栈>，退出 0 再重跑。失败的是带数据的栈时，要人先关掉这个失败的栈的终止保护",
                exit_code=failure.exit_code,
            ) from failure

    return wrapped


# ---- 账号里的前置：引导、发布桶 ------------------------------------------------------------


def _bucket_state(options: Options, bucket: str, account: str) -> str:
    try:
        _client(options, "s3").head_bucket(Bucket=bucket, ExpectedBucketOwner=account)
    except Exception as error:  # noqa: BLE001
        code = _code(error)
        if code in ("404", "NoSuchBucket", "NotFound"):
            return "absent"
        if code in ("403", "AccessDenied"):
            return "foreign"
        raise
    return "present"


def _do_release_bucket(run: Run, options: Options) -> None:
    bucket, account, region = run.value("LPCOA_LAUNCHPAD_RELEASE_BUCKET"), run.fact("account"), options.location.region
    found = _bucket_state(options, bucket, account)
    if found == "foreign":
        raise StepFailed(f"桶名 {bucket} 已经被别的账号占用。在输入文件里用 LPCOA_LAUNCHPAD_RELEASE_BUCKET 另给一个名字")
    if found == "present":
        run.echo(f"发布桶 {bucket} 已经在这个账号里，直接用（没有改它）\n")
        return
    s3 = _client(options, "s3")
    s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": region})
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True},
    )
    run.echo(f"建了私有发布桶 {bucket}（禁止一切公开访问）\n")


def _release_bucket_gone(run: Run, options: Options) -> str | None:
    bucket = run.value("LPCOA_LAUNCHPAD_RELEASE_BUCKET")
    return None if _bucket_state(options, bucket, run.fact("account")) == "present" else f"发布桶 {bucket} 不在了"


# ---- 地址栈 -----------------------------------------------------------------------------


def _addresses(run: Run, options: Options, command: str, *extra: str) -> list[str]:
    location = options.location
    return [
        *python_tool(run, ADDRESSES_TOOL), command, "--stack-name", f"lpcoa-{location.env}-addresses",
        "--region", location.region, "--account-id", run.fact("account"), *extra,
    ]  # fmt: skip


def _addresses_file(run: Run) -> Path:
    return run.work / "addresses.env"


def _do_addresses(run: Run, options: Options) -> None:
    step = STEPS_BY_ID["addresses"]
    run.state.claim("addresses")
    # 不先跑 plan：deploy 自己就是"没有才建、有就核对并把终止保护打开"。建栈被打断过（栈建成了、保护还没开）时，
    # plan 会因为保护没开而失败，永远轮不到会把它打开的 deploy。
    run.local(step, _addresses(run, options, "deploy"))
    # 两个产品的栈都还没有时，三个地址都应当未关联；这一步是后来重做的（栈还在、值丢了）就不要求。
    fresh = not any(_group(_names(run), stack) in ("coa", "launchpad") for stack in run.extras["stacks"])
    run.local(step, _addresses(run, options, "verify", *(["--expect-unassociated"] if fresh else [])))
    run.local(step, _addresses(run, options, "vars", "--output", str(_addresses_file(run))))
    written = envfile.load(_addresses_file(run))
    if set(written) != ADDRESS_VARIABLES:
        raise StepFailed(
            f"{_addresses_file(run)} 里不是预期的八项（多了或少了：{'、'.join(sorted(set(written) ^ ADDRESS_VARIABLES))}）。"
            "地址栈是按旧模板建的（没有主机的地址）时不能用本命令从零部署"
        )
    _learn(run, options, **written)


# ---- 网络 -------------------------------------------------------------------------------


def _network(run: Run, options: Options, command: str, *extra: str) -> list[str]:
    location = options.location
    stack = [] if command == "given" else ["--stack-name", _names(run).vpc_stack]  # 给定的 VPC 没有栈
    return [*python_tool(run, NETWORK_TOOL), command, *stack, "--region", location.region, "--account-id", run.fact("account"), *extra]


def _network_file(run: Run) -> Path:
    return run.work / "network.env"


def _given_vpc(run: Run, options: Options) -> list[str]:
    """``network.py given`` 的参数：操作者给的那个 VPC。"""
    given = _settings(options).given
    arguments = [
        "--vpc-id", given["LPCOA_GIVEN_VPC_ID"], "--public-subnet-ids", given["LPCOA_GIVEN_PUBLIC_SUBNET_IDS"],
        "--private-subnet-ids", given["LPCOA_GIVEN_PRIVATE_SUBNET_IDS"],
        "--execute-api-vpc-endpoint-id", given["LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID"],
    ]  # fmt: skip
    if "LPCOA_GIVEN_VPC_EGRESS_CIDR" in given:
        arguments += ["--egress-cidr", given["LPCOA_GIVEN_VPC_EGRESS_CIDR"]]
    return arguments


def _network_commands(run: Run, options: Options) -> list[list[str]]:
    target = str(_network_file(run))
    if _settings(options).gives_a_vpc:
        # 只读：一条不满足就以 1 退出并逐条说明，什么都不建
        return [_network(run, options, "given", *_given_vpc(run, options), "--output", target)]
    return [
        _network(run, options, "deploy", "--vpc-cidr", run.value("LPCOA_VPC_CIDR")),  # 不先跑 plan，理由同地址栈
        _network(run, options, "verify"),
        _network(run, options, "vars", "--output", target),
    ]


def _network_values_line(options: Options) -> str:
    """方案里网络这一步写进参数库的值：给了 VPC 时没有路由表那一项（那是它的，这里不读）。"""
    given = _settings(options).gives_a_vpc
    count = len(NETWORK_VARIABLES - NETWORK_OPTIONAL if given else NETWORK_VARIABLES)
    tables = "" if given else "、私有子网的路由表"
    return f"{count} 个值写进参数库：VPC、网段、两个可用区、四个子网{tables}、出网地址、execute-api 端点、S3 的前缀列表"


def _do_network(run: Run, options: Options) -> None:
    step = STEPS_BY_ID["network"]
    run.state.claim("network")
    given = _settings(options).gives_a_vpc
    for argv in _network_commands(run, options):
        run.local(step, argv)
    written = envfile.load(_network_file(run))
    wanted = NETWORK_VARIABLES - NETWORK_OPTIONAL if given else NETWORK_VARIABLES
    if set(written) != wanted:
        raise StepFailed(
            f"{_network_file(run)} 里不是预期的 {len(wanted)} 项（多了或少了：{'、'.join(sorted(set(written) ^ wanted))}）。"
            + ("给定的 VPC 不应当有路由表那一项：我们不写它的路由表" if given else "")
        )
    if given:
        # 写出来的就是操作者给的那个 VPC：子网可以被按可用区重排，所以按集合比
        asked = _settings(options).given
        pairs = (
            ("SCL_VPC_ID", "LPCOA_GIVEN_VPC_ID"), ("SCL_VPC_PUBLIC_SUBNET_IDS", "LPCOA_GIVEN_PUBLIC_SUBNET_IDS"),
            ("SCL_VPC_PRIVATE_SUBNET_IDS", "LPCOA_GIVEN_PRIVATE_SUBNET_IDS"), ("SCL_EXECUTE_API_VPC_ENDPOINT_ID", "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID"),
        )  # fmt: skip
        different = [f"{recorded}（{written[recorded]}）不是 {given_name}（{asked[given_name]}）" for recorded, given_name in pairs
                     if set(written[recorded].split(",")) != set(asked[given_name].split(","))]  # fmt: skip
        if different:
            raise StepFailed("网络工具写出的不是输入里给的那个 VPC：" + "；".join(different))
    _learn(run, options, **written)


def _network_still_there(run: Run, options: Options) -> str | None:
    """做过的这一步还作数吗：那一组值都记着；我们建的，VPC 栈还在并且就是记下的那个 VPC。"""
    stored = run.extras["stored"]
    absent = sorted(name for name in NETWORK_VARIABLES - NETWORK_OPTIONAL if name not in stored)
    if absent:
        return f"参数库里没有 {'、'.join(absent)}"
    if _settings(options).gives_a_vpc:
        return None  # 给定的 VPC 没有栈；它还合不合要求，后面每一步的预检各看各的
    stack = _names(run).vpc_stack
    if run.extras["stacks"].get(stack) not in PRESENT:
        return f"栈 {stack} 不在了，或者不是完成状态"
    if _outputs(options, stack).get("VpcId") != stored["SCL_VPC_ID"]:
        return f"栈 {stack} 的 VPC 不是参数库里记下的那一个"
    return None


# ---- 构建主机 ---------------------------------------------------------------------------


def _build_host_network(run: Run) -> list[str]:
    """构建主机放在环境的 VPC 的第一个私有子网里，经 NAT 出网，没有公网地址。"""
    return ["--vpc-id", run.value("SCL_VPC_ID"), "--subnet-id", run.value("SCL_VPC_PRIVATE_SUBNET_IDS").split(",")[0]]


def _do_buildhost(run: Run, options: Options) -> None:
    step = STEPS_BY_ID["buildhost"]
    run.state.claim("buildhost")
    if run.state.fact("build_host_image") is None:
        # 给一个具体的镜像 ID，不给"最新镜像"的参数：否则以后每次更新栈都会替换实例。
        found = _client(options, "ssm").get_parameter(Name=BUILD_HOST_IMAGE)["Parameter"]["Value"]
        run.state.remember(build_host_image=found)
    coa = ["--coa-prefix", options.location.coa_prefix]
    run.local(step, _buildhost(run, options, "deploy", *coa, "--image-id", run.fact("build_host_image"), *_build_host_network(run)))  # 不先跑 plan，理由同地址栈
    run.local(step, _buildhost(run, options, "verify"))


#: 开构建主机不是步骤表里的一步：哪一步第一次要用命令通道，就在那时开（已经开着就什么都不做）。
_START = Step("buildhost-start", "开构建主机并等命令通道在线", LOCAL, True, lambda run: None)


#: 云上说“调用太频繁”的几种错误码。限流是暂时的。
THROTTLED = frozenset({"Throttling", "ThrottlingException", "RequestLimitExceeded", "TooManyRequestsException", "RequestThrottled", "RequestThrottledException"})
#: 被限流之后各等多久再试（秒）。
BACKOFF_SECONDS = (2.0, 5.0, 10.0)


def _own_call(options: Options, what: str, call: Callable[[], Any]) -> Any:
    """取命令通道时本工具自己的只读调用（读主机栈的实例号）。

    被限流：退避重试。还是不成，或者是别的调用错误（凭证刚过期）：算作“通道没开起来”（``RemoteError``），不算这一步失败——
    这一步的作业也许正在主机上跑，记了失败下次就会在它旁边另起一个。栈不在、没有这个输出是事实，照旧是失败。
    """
    sleep = options.channel_sleep or time.sleep
    for attempt, pause in enumerate((*BACKOFF_SECONDS, None)):
        try:
            return call()
        except StepFailed:
            raise
        except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行时才导入
            code = str(((getattr(error, "response", None) or {}).get("Error") or {}).get("Code", ""))
            if code in THROTTLED and pause is not None:
                sleep(pause)
                continue
            tried = f"被限流，重试了 {attempt} 次仍然不成" if code in THROTTLED else "调用出错"
            raise remote.RemoteError(f"{what}（{tried}）：{error}") from error
    raise AssertionError("unreachable")


def _connect(options: Options) -> Callable[[Run, str], remote.Channel]:
    def connect(run: Run, host: str) -> remote.Channel:
        if host == CONSOLE_HOST:
            # 只有用更新的标签续跑时才上控制台主机（把它更新到新标签）。它一直开着，不用开机。
            console = options.console_host
            instance = _own_call(options, "读控制台主机的实例号", lambda: _output(options, run.value("LPCOA_LAUNCHPAD_STACK_NAME"), "InstanceId"))
            arguments: dict[str, Any] = {"job_root": console.job_root, "login": console.login}
            if options.channel_sleep is not None:
                arguments["sleep"] = options.channel_sleep
            return remote.Channel(_client(options, "ssm"), instance, **arguments)
        layout = options.build_host
        # start 等到实例在运行就返回；verify 另外等 Systems Manager 在线（最多 300 秒）。停过机之后的第一条命令靠它。
        run.echo("[构建主机] 开机（已经开着就不动），等命令通道在线\n")
        run.local(_START, _buildhost(run, options, "start"))
        run.local(_START, _buildhost(run, options, "verify"))
        instance = _own_call(options, "读构建主机的实例号", lambda: _output(options, f"lpcoa-{options.location.env}-buildhost", "InstanceId"))
        arguments = {"job_root": layout.job_root, "login": layout.login}
        if options.channel_sleep is not None:
            arguments["sleep"] = options.channel_sleep
        return remote.Channel(_client(options, "ssm"), instance, **arguments)

    return connect


def _build_inputs_dir(run: Run) -> Path:
    return run.work / "build-inputs"


def _do_upload_build_inputs(run: Run, options: Options) -> None:
    """三个构建输入：下载到工作目录 → 按检出里的清单校验 → 放进构建主机的制品桶。没有国内镜像的那几样。"""
    step = STEPS_BY_ID["build-inputs-upload"]
    bucket = _output(options, f"lpcoa-{options.location.env}-buildhost", "ArtifactBucketName")
    for relative, digest, url in upinput.build_inputs(run.repo):
        target = _build_inputs_dir(run) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not (target.is_file() and _sha256(target) == digest):
            run.local(step, ["curl", "-fsSL", "--retry", "3", "-o", str(target), url])
        actual = _sha256(target)
        if actual != digest:
            raise StepFailed(f"{relative} 下载下来的校验值是 {actual}，清单（{upinput.BUILD_INPUTS_SUMS}）里是 {digest}。没有上传")
        run.echo(f"{relative}：校验值与清单相同\n")
        folder = relative.rpartition("/")[0]
        run.local(step, ["aws", "s3", "cp", str(target), f"s3://{bucket}/build-inputs/{folder}/", "--region", options.location.region])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _host_setup(run: Run, options: Options) -> str:
    layout = options.build_host
    checkout = layout.checkout(run.commit)
    return _bash(
        f". {layout.host_env}",
        f'aws s3 cp "s3://$LPCOA_ARTIFACT_BUCKET/host/fetch-bundle.sh" {layout.fetch_bundle} --region "$LPCOA_REGION"',
        f"bash {layout.fetch_bundle} --commit {run.commit}",
        f"cd {checkout}",
        "platform/buildhost/host/install-toolchain.sh",
        # 这个 shell 是装工具链之前起的，没有读到它写的那份 profile（以后的作业是新的登录 shell，自己会带上）。
        'export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"',
        "platform/buildhost/host/install-toolchain.sh --check",
        f"cd {checkout}/coa",
        "scripts/cn-inregion-setup.sh",
        "scripts/cn-inregion-setup.sh --check",
    )


def _checkout_there(run: Run, options: Options) -> str:
    return f"test -f {options.build_host.checkout(run.commit)}/coa/scripts/deploy.sh"


def _host_inputs(step: str) -> Callable[[Run, Options], str]:
    def body(run: Run, options: Options) -> str:
        layout, location = options.build_host, options.location
        target = layout.inputs(location.env)
        expected = run.extras.get("inputs_sha256", "<本机导出物的 SHA-256>")
        return _bash(
            f"cd {layout.checkout(run.commit)}",
            f"{layout.python} {DEPLOY_TOOL} host-env --coa-prefix {location.coa_prefix} --env {location.env} "
            f"--region {location.region} --output {target} --expect-sha256 {expected}",
            f"{layout.python} {PREFLIGHT} validate --env-file {target} --step {step} --phase pre",
        )

    return body


def _host_inputs_current(run: Run, options: Options) -> str:
    target = options.build_host.inputs(options.location.env)
    return f'echo "{run.extras["inputs_sha256"]}  {target}" | sha256sum -c - >/dev/null 2>&1'


def _first_diff(run: Run, options: Options) -> str:
    """只读的差异，再加一条从零部署才有的自动核对：差异里只应当有新建。

    升级时这一眼要人看（部署脚本不判断差异该不该有）；从零部署时该有什么是确定的——全部新建——所以由脚本看。
    """
    return _coa_diff(run, options) + "\n".join(
        [
            "if grep -qE '\\[-\\]|\\[~\\]' \"$diff\"; then",
            '  echo "a from-scratch diff must hold additions only; this one removes or modifies something: these names are already in use" >&2; exit 1',
            "fi",
            "",
        ]
    )


def _diff(run: Run, options: Options) -> str:
    """没有 COA 的栈时差异只应当有新建，由脚本核对；用更新的标签续跑、栈已经在时它是一次更新的差异，由人读（gate-coa）。"""
    return _coa_diff(run, options) if run.state.fact("diff_is_an_update") else _first_diff(run, options)


def _not_continuing(run: Run, options: Options) -> str | None:
    if run.planning:
        return "只在用更新的标签续跑时才有这一关"
    return None if run.state.fact("continued_from") else "不是用更新的标签续跑：没有要升级的东西，也就没有升级的一次性步骤"


def _no_coa_to_upgrade(run: Run, options: Options) -> str | None:
    if run.planning or not run.state.fact("continued_from"):
        return _not_continuing(run, options)
    return None if run.state.fact("diff_is_an_update") else "续跑开始时 COA 还没有栈：差异只有新建（脚本已经核对），没有“升级 COA 之前”的事"


def _no_console_to_upgrade(run: Run, options: Options) -> str | None:
    if run.planning or not run.state.fact("continued_from"):
        return _not_continuing(run, options)
    return _console_current(run, options)


def _phase(phase: int) -> Callable[[Run, Options], str]:
    def body(run: Run, options: Options) -> str:
        layout, location = options.build_host, options.location
        checkout = layout.checkout(run.commit)
        return _bash(
            f"set -a; . {layout.inputs(location.env)}; set +a",
            'export AWS_REGION="$LPCOA_REGION"',
            f"{checkout}/platform/buildhost/host/fetch-build-inputs.sh --check",  # 文件服务在这次开机后是起着的
            f"cd {checkout}/coa",
            f"scripts/deploy.sh {location.env} --phase {phase} --publish-assets-first",
        )

    return body


def _do_phase_one(run: Run, options: Options) -> None:
    run.state.claim("coa")


def _do_start_phase_two(run: Run, options: Options) -> None:
    run.remote_start(STEPS_BY_ID["coa-phase-2-start"], "coa-phase-2", BUILD_HOST, _phase(2)(run, options), watch_seconds=options.watch_seconds)


# ---- COA 阶段一之后：两个输出、CA 证书 ----------------------------------------------------


def _ca_file(run: Run) -> Path:
    return run.work / "entry-ca.pem"


def _do_coa_outputs(run: Run, options: Options) -> None:
    names, location = _names(run), options.location
    directory = _output(options, names.coa_stack("identity"), "DirectoryFunctionName")
    if directory != run.value("LPCOA_IDP_DIRECTORY_FUNCTION"):
        raise StepFailed(f"identity 栈输出的只读函数名是 {directory}，不是按名字推出的 {run.value('LPCOA_IDP_DIRECTORY_FUNCTION')}")
    # 入口的 CA 证书：公开的证书，存成明文参数。接线、验收和用户的浏览器都要它。
    name = f"/{location.coa_prefix}/{location.env}/entry/ca-certificate"
    parameter = _client(options, "ssm").get_parameter(Name=name)["Parameter"]
    if parameter.get("Type") != "String" or "BEGIN CERTIFICATE" not in str(parameter.get("Value", "")):
        raise StepFailed(f"参数 {name} 不是一张明文存放的证书")
    hostenv.write_private(_ca_file(run), str(parameter["Value"]).rstrip("\n") + "\n", overwrite=True)


def _health(target: Callable[[Run], Path], url: Callable[[Run], str]) -> Callable[[Run, Options], list[str]]:
    def argv(run: Run, options: Options) -> list[str]:
        return ["curl", "-fsS", "--max-time", "20", "--cacert", str(_ca_file(run)), "-o", str(target(run)), url(run)]

    return argv


def _do_console_health(run: Run, options: Options) -> None:
    target = run.work / "console-health.json"
    run.local(STEPS_BY_ID["console-health"], _health(lambda r: target, lambda r: f"{r.value('SCL_LAUNCHPAD_ORIGIN')}/api/health")(run, options))
    try:
        health = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise StepFailed(f"控制台的健康检查答的不是 JSON：{error}") from error
    build = health.get("build") or {}
    wrong = [
        text
        for text, good in (
            (f"status 是 {health.get('status')}", health.get("status") == "ok"),
            (f"version 是 {health.get('version')}，不是 {_version(run.tag)}", health.get("version") == _version(run.tag)),
            (f"正在运行的提交是 {build.get('sha')}，不是 {run.commit}", build.get("sha") == run.commit),
        )
        if not good
    ]
    if wrong:
        raise StepFailed("控制台的健康检查：" + "；".join(wrong))
    run.echo(f"控制台：status ok，version {health['version']}，提交 {run.commit[:12]}\n")


# ---- 服务身份、COA 的部署配置 ------------------------------------------------------------


def _init(run: Run, options: Options, action: str) -> dict[str, Any]:
    """调身份源的初始化函数做一个服务身份的动作（手册里操作者敲的那条 aws lambda invoke）。"""
    function = f"{_names(run).coa}-idp-init"
    event = {"action": action, "name": run.value("LPCOA_IDENTITY_NAME")}
    response = _client(options, "lambda").invoke(FunctionName=function, Payload=json.dumps(event).encode())
    payload = response.get("Payload")
    raw = payload.read() if hasattr(payload, "read") else payload
    try:
        document = json.loads(raw or b"null")
    except ValueError as error:
        raise StepFailed(f"{function} {action}：应答不是 JSON") from error
    if response.get("FunctionError") or not isinstance(document, dict):
        message = document.get("errorMessage") if isinstance(document, dict) else document
        raise StepFailed(f"{function} {action}：{message}")
    return document


def _do_service_identity(run: Run, options: Options) -> None:
    answer = _init(run, options, "add-service-identity")  # 重复调用回答同一个主体，不会建第二个
    principal = str(answer.get("principal", ""))
    run.echo(f"服务身份 {answer.get('name')}：{'新建的' if answer.get('created') else '已经有'}；客户端此时是停用的\n")
    values = {**run.values, "LPCOA_SERVICE_PRINCIPAL": principal}
    _learn(run, options, LPCOA_SERVICE_PRINCIPAL=principal, SCL_MCP_SERVICE_IDENTITIES=upinput.service_identities(values))


def _models_file(run: Run) -> Path:
    return run.work / "models.json"


def _deploy_config(run: Run, options: Options, *extra: str) -> list[str]:
    location = options.location
    return [
        *python_tool(run, DEPLOY_CONFIG), "--prefix", location.coa_prefix, "--env", location.env,
        "--region", location.region, "--models", str(_models_file(run)), *extra,
    ]  # fmt: skip


def _do_coa_config(run: Run, options: Options) -> None:
    step = STEPS_BY_ID["coa-config"]
    # /<前缀>/config 只按前缀命名，下面是覆盖写：写之前确认它要么不存在，要么是这次部署自己写过的。
    name = _names(run).coa_config_parameter
    if run.state.fact("coa_config_written") is None:
        if _described_parameters(options, "Name", "Equals", name):
            raise StepFailed(f"{name} 已经存在，不是这次部署写的（这个前缀有另一套环境在用它）。没有覆盖它")
        run.state.remember(coa_config_written=state_module.now())
    text = json.dumps(_settings(options).models, ensure_ascii=False, indent=2) + "\n"
    hostenv.write_private(_models_file(run), text, overwrite=True)
    run.local(step, _deploy_config(run, options))  # 只打印将要写入的内容
    run.local(step, _deploy_config(run, options, "--write"))


# ---- Launchpad --------------------------------------------------------------------------


def _engine_artifact(run: Run) -> Path:
    found = sorted((run.repo / "launchpad/policy-engine/dist").glob("launchpad-policy-engine-*-aarch64.tar.gz"))
    if len(found) != 1 or not Path(str(found[0]) + ".sha256").is_file():
        raise StepFailed(
            f"launchpad/policy-engine/dist 里应当恰好有一份策略引擎制品和它的 .sha256，现在有 {len(found)} 份。"
            "有旧版本留下的就挪走，再重跑"
        )
    return found[0]


def _do_engine(run: Run, options: Options) -> None:
    step = STEPS_BY_ID["engine-artifact"]
    run.local(step, ["uv", "sync", "--frozen"], cwd=run.repo / "launchpad/backend")
    run.local(step, ["make", "policy-engine-artifact"], cwd=run.repo / "launchpad")
    run.echo(f"策略引擎制品：{_engine_artifact(run).name}\n")


def _engine_gone(run: Run, options: Options) -> str | None:
    try:
        _engine_artifact(run)
    except StepFailed as failure:
        return str(failure)
    return None


def _launchpad_config(run: Run) -> Path:
    return run.work / "deploy-cn.json"


def _launchpad_state(run: Run) -> Path:
    return run.work / "launchpad-deployment.json"


def _aside(path: Path, mark: str) -> None:
    if path.exists():
        path.rename(path.with_name(f"{path.name}.{mark}"))


def _do_launchpad_config(run: Run, options: Options) -> None:
    target = _launchpad_config(run)
    if options.launchpad_host_rebuild and not run.state.fact("host_rebuild"):
        # 在留下的数据卷上重新建主机（主机栈 CREATE_FAILED 之后重新部署）：由人明说，主机栈必须已经不在。
        host = run.value("LPCOA_LAUNCHPAD_STACK_NAME")
        if host in run.extras["stacks"]:
            raise StepFailed(f"--launchpad-host-rebuild：主机栈 {host} 还在（{run.extras['stacks'][host]}）。先由人删掉它（它的终止保护由人解除），再重跑")
        mark = f"before-rebuild-{state_module.now().replace(':', '')}"
        _aside(target, mark)
        _aside(_launchpad_state(run), mark)
        run.state.remember(host_rebuild=True)
        run.echo(f"原来的 Launchpad 配置和状态文件改名留档（.{mark}）；新的配置带 host_rebuild\n")
    elif run.state.fact("continued_from") and run.state.fact("launchpad_tag") not in (None, run.tag):
        # 用更新的标签续跑、Launchpad 还一个栈都没有：旧标签那一次写的配置和状态文件不再作数。
        mark = f"from-{run.state.fact('launchpad_tag')}"
        _aside(target, mark)
        _aside(_launchpad_state(run), mark)
    config = upinput.launchpad_config(
        run.values, _settings(options), account=run.fact("account"), profile=options.profile, engine=str(_engine_artifact(run)),
        host_rebuild=bool(run.state.fact("host_rebuild")),
    )
    text = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    if target.exists() and target.read_text(encoding="utf-8") != text:
        # deploy_cn.py 的状态文件记着配置的校验值：配置变了，它就不认已经建到一半的栈。
        raise StepFailed(
            f"{target} 已经存在，内容与现在的输入推出来的不一样。Launchpad 的部署是按那一份开始的，没有覆盖它；"
            "先看清差在哪（多半是输入或凭证的配置名改了）"
        )
    hostenv.write_private(target, text, overwrite=True)
    run.state.remember(launchpad_tag=run.tag)  # 主机会按这个标签建；以后换标签续跑时靠它知道控制台要不要更新
    run.local(
        STEPS_BY_ID["launchpad-config"],
        _preflight(run, options, "validate", "--env-file", str(run.env_file), "--step", "4b", "--phase", "pre", "--launchpad-config", str(target), cloud=False),
    )


def _launchpad_config_stale(run: Run, options: Options) -> str | None:
    if not _launchpad_config(run).is_file():
        return f"{_launchpad_config(run)} 不在了"
    if options.launchpad_host_rebuild and not run.state.fact("host_rebuild"):
        return "给了 --launchpad-host-rebuild：配置要按“在留下的数据卷上重新建主机”重写"
    return None


# ---- 用更新的标签续跑时：控制台主机是按旧标签建的，用升级的那一段把它更新到新标签 -------------------


def _console_current(run: Run, options: Options) -> str | None:
    if run.planning:
        return "只在用更新的标签续跑、控制台主机是按旧标签建的时候才做"
    built = run.state.fact("launchpad_tag")
    return None if built not in (None, run.tag) else "控制台主机就是按这个标签建的"


def _do_console_updated(run: Run, options: Options) -> None:
    run.state.remember(launchpad_tag=run.tag)


def _launchpad(operation: str) -> Callable[[Run, Options], list[str]]:
    def argv(run: Run, options: Options) -> list[str]:
        return ["uv", "run", "python", LAUNCHPAD_DEPLOY, operation, "--config", str(_launchpad_config(run)), "--state", str(_launchpad_state(run))]

    return argv


def _look_at_phase_two(run: Run, options: Options) -> Callable[[], None]:
    """这一步做着的时候，隔一阵看一眼先启动的阶段二作业；它失败了就当时说。返回“不用再看了”。

    阶段二在构建主机上后台跑约 75 分钟，部署 Launchpad 的这一步要半小时以上。阶段二中途失败时，等这一步做完、
    回头去等它才发现，就白等了这半小时。这里只说，不做别的：这一步照常做完（中途打断一次建栈更糟），之后
    ``coa-phase-2`` 那一步照旧认领这个作业、照旧在它上面失败；重做是下一次运行的事。看不到（命令通道出错）不等于
    失败，不说话。
    """
    early = run.state.data.get("prestarted", {}).get("coa-phase-2")
    if not early or not early.get("started") or early.get("adopted") or early.get("failed"):
        return lambda: None
    done = threading.Event()

    def look() -> None:
        while not done.wait(options.look_seconds):
            try:
                view = run.channel(BUILD_HOST).view(early["name"], 1 << 40)
            except remote.RemoteError:
                continue
            if view.state == "running":
                continue
            if not (view.state == "done" and view.exit_code == 0):
                run.echo(
                    f"\n注意：阶段二在构建主机上已经失败了（作业 {early['name']}：{view.state}，退出码 {view.exit_code}）。\n"
                    f"  控制台这一步照常做完，之后本命令会停在 coa-phase-2，把它的输出取回到 {run.log_path('coa-phase-2')}。\n"
                    "  不用等：现在就可以去看原因。处理完之后重跑同一条命令，阶段二会另起一个新的作业。\n\n"
                )
            return

    thread = threading.Thread(target=look, name="look-at-phase-two", daemon=True)
    thread.start()

    def stop() -> None:
        done.set()
        thread.join(timeout=30)

    return stop


def _do_launchpad(operation: str, step_id: str) -> Callable[[Run, Options], None]:
    def do(run: Run, options: Options) -> None:
        if operation == "apply":
            run.state.claim("launchpad")
        stop = _look_at_phase_two(run, options) if operation == "apply" else (lambda: None)
        try:
            run.local(STEPS_BY_ID[step_id], _launchpad(operation)(run, options), cwd=run.repo / "launchpad/backend")
        finally:
            stop()
        if operation != "apply":
            return
        try:
            status = json.loads(_launchpad_state(run).read_text(encoding="utf-8")).get("status")
        except (OSError, ValueError) as error:
            raise StepFailed(f"读不了 Launchpad 部署的状态文件 {_launchpad_state(run)}：{error}") from error
        if status != "platform_ready":
            raise StepFailed(f"deploy_cn.py apply 结束了，状态是 {status}，不是 platform_ready")

    return do


# ---- 专用 runtime：ARN、日志保留期、资源策略、启用 ------------------------------------------


def _do_service_runtime(run: Run, options: Options) -> None:
    names = _names(run)
    _learn(run, options, LPCOA_SERVICE_RUNTIME_ARN=_output(options, names.coa_stack("mcp"), names.service_output))


def _do_log_retention(run: Run, options: Options) -> None:
    group = f"/aws/bedrock-agentcore/runtimes/{_names(run).service_runtime_id}-DEFAULT"
    logs = _client(options, "logs")
    try:
        logs.put_retention_policy(logGroupName=group, retentionInDays=LOG_RETENTION_DAYS)
    except Exception as error:  # noqa: BLE001
        if _code(error) != "ResourceNotFoundException":
            raise
        # 日志组是 AgentCore 在 runtime 第一次被调到时建的；到这一步之前没有任何一步会调到它（资源策略的验证
        # 是被挡在外面的），所以它可能还不在，重跑多少次都一样。先按这个名字建好再设保留期，runtime 之后往里写。
        try:
            logs.create_log_group(logGroupName=group)
        except Exception as again:  # noqa: BLE001
            if _code(again) != "ResourceAlreadyExistsException":
                raise
        logs.put_retention_policy(logGroupName=group, retentionInDays=LOG_RETENTION_DAYS)
        run.echo(f"{group} 还不存在（runtime 还没有被调用过）：先建了它\n")
    run.echo(f"{group}：保留 {LOG_RETENTION_DAYS} 天\n")


def _policy(command: str) -> Callable[[Run, Options], list[str]]:
    def argv(run: Run, options: Options) -> list[str]:
        location = options.location
        return [
            *python_tool(run, RUNTIME_POLICY), command, "--name", run.value("LPCOA_IDENTITY_NAME"),
            "--region", location.region, "--resource-prefix", location.coa_prefix, "--env", location.env,
        ]  # fmt: skip

    return argv


def _do_policy_put(run: Run, options: Options) -> None:
    run.local(STEPS_BY_ID["service-policy-put"], _policy("put")(run, options))
    run.state.remember(policy_put_at=time.time())


def _do_policy_verify(run: Run, options: Options) -> None:
    waited = time.time() - float(run.state.fact("policy_put_at") or 0)
    if waited < options.settle_seconds:
        run.echo(f"放了资源策略之后至少等一分钟再验证：再等 {options.settle_seconds - waited:.0f} 秒\n")
        run.sleep(options.settle_seconds - waited)
    run.local(STEPS_BY_ID["service-policy-verify"], _policy("verify")(run, options))


def _do_enable(run: Run, options: Options) -> None:
    off = _init(run, options, "disable-service-identity")
    if off.get("control") != "disabled":
        raise StepFailed(f"停用服务身份的应答里 control 是 {off.get('control')}，不是 disabled。没有去启用")
    on = _init(run, options, "enable-service-identity")  # 资源策略没有验证过时，初始化函数自己拒绝
    if on.get("enabled") is not True:
        raise StepFailed(f"启用服务身份的应答不是“已启用”：{json.dumps(on, ensure_ascii=False)}")
    run.echo("服务身份：停用一次、再启用，都成功。还没有写入开放的数据域，专用服务此时拒绝一切调用\n")


# ---- 接线（部署时一次做完，不需要数据域）---------------------------------------------------
#
# 建网关目标、通道冒烟、登记工具目录都不看数据域。开放哪个数据域不在这条命令里：在控制台的数据语义中心建数据域时
# “开放给 Agent”默认勾着，已有的数据域在它的页面上开放或收回（COA 的 agent-access 接口，写的是同一个控制项）。
# 网关的拦截器跟着数据目标走：有数据目标就挂，也不看数据域。
# 只有读数据的两步要一个已经开放的数据域——读数据的冒烟（data-smoke），和挂接之后经密封路再读一次（interceptor-smoke）；
# 没给 LPCOA_NAMESPACE_ID 时它们记为“跳过”（不记为通过），并写明没有做的是什么。

NO_DATA_SMOKE = (
    "输入里没有用来读数据的数据域（LPCOA_NAMESPACE_ID）：读数据的冒烟没有做，接线不受影响。要做的话，"
    "在数据语义中心建好数据域并开放给 Agent，把它的 ID 填进输入文件，再跑同一条命令；总验收也做这一项"
)


def _wiring(command: str, *extra: str, extra_values: Callable[[Run, Options], list[str]] | None = None) -> Callable[[Run, Options], list[str]]:
    """接线工具的一个子命令。

    带不带主体和数据域由子命令决定，与升级命令从同一处拼（``upgrade.wiring_argv`` 的 ``WIRING_NEEDS``）：只有读数据的
    冒烟带数据域，它查的是一个已经开放的数据域。
    """

    def argv(run: Run, options: Options) -> list[str]:
        return [*wiring_argv(run, options, command, *extra), *(extra_values(run, options) if extra_values else [])]

    return argv


def _as_smoke_user(run: Run, options: Options) -> list[str]:
    """以测试账户登录控制台取本人的令牌（接线工具自己读密码的参数，不输出）。签发者地址是入口的来源加固定的路径。"""
    return [
        "--user-granted", "yes", "--console-url", run.value("SCL_LAUNCHPAD_ORIGIN"), "--console-ca-file", str(_ca_file(run)),
        "--console-workspace", run.value("LPCOA_CONSOLE_WORKSPACE_ID"), "--idp-issuer", run.value("LPCOA_ENTRY_ORIGIN") + preflight_steps.IDP_REALM_PATH,
        "--user-login", run.value(upinput.SMOKE_USER[0]), "--user-password-parameter", run.value(upinput.SMOKE_USER[1]),
    ]  # fmt: skip


#: 读数据的冒烟。没带提问人本人令牌的查数调用一律拒绝，不按服务身份回答；强制点在 COA 的
#: 专用 MCP 服务。所以这里没有"把只读角色授给服务主体、以服务身份读到数据"，只有两半：
#:
#: * ``DATA_SMOKE``：不带用户令牌的调用被拒，原因是"没有点名用户"，COA 的审计行对得上。要一个已经开放的数据域
#:   （``LPCOA_NAMESPACE_ID``：在控制台的数据域页面上开放的；这条命令不写开放的数据域）。
#: * ``DATA_SMOKE_AS_USER``：以一个测试账户登录控制台取本人的令牌——不带令牌两次被拒、无效令牌被拒、带本人令牌读得到数据、
#:   审计行记在这个人名下。要两项输入（``upinput.SMOKE_USER``）；没给就不做，并在这一步和收尾里写明没有做。
#:
#: 每一项和步骤表里别的 ``local`` 一样，是"运行、选项 → 命令行"。三项独占检查（切断开关、限额、数据域的开关）不在这里：
#: 它们会改服务身份的控制项，由人做。
DATA_SMOKE: tuple[Callable[[Run, Options], list[str]], ...] = (_wiring("smoke-ungranted", "--execute", "--coa-checks"),)
DATA_SMOKE_AS_USER: tuple[Callable[[Run, Options], list[str]], ...] = (
    _wiring("smoke-user-token", "--execute", "--coa-checks", extra_values=_as_smoke_user),
)
NO_SMOKE_USER = (
    f"带本人令牌读数据的那一半没有做：输入里没有测试账户（{upinput.SMOKE_USER[0]}、{upinput.SMOKE_USER[1]}）。"
    "在身份源里建一个个人账户、登录一次控制台并批准、在数据域上给它授权，把两项填进输入文件，再跑同一条命令"
)
#: 本工具自己的、可以用 ``--confirm`` 确认的条目：只有一条，只在用更新的标签续跑时出现
#: （那时另有新版本清单里的条目，名字是 ``<版本>:<id>``）。
CONFIRMABLE: tuple[str, ...] = ("up:diff-read",)


def _smoke_as_user(run: Run, options: Options) -> bool:
    return run.planning or _settings(options).names_a_smoke_user


def _do_data_smoke(run: Run, options: Options) -> None:
    if not _settings(options).opens_a_namespace:
        raise StepSkipped(NO_DATA_SMOKE)  # 记为“跳过”，不记为通过
    step = STEPS_BY_ID["data-smoke"]
    for argv in DATA_SMOKE:
        run.local(step, argv(run, options))
    if not _smoke_as_user(run, options):
        run.echo(NO_SMOKE_USER + "\n")
        return
    for argv in DATA_SMOKE_AS_USER:
        run.local(step, argv(run, options))


#: 挂接之后再做一次“按本人读数据”：这一次网关上必须挂着拦截器（接线工具核对），读到的数据只可能是经密封路来的。
SEALED_SMOKE: Callable[[Run, Options], list[str]] = _wiring(
    "smoke-user-token", "--execute", "--coa-checks", "--require-interceptor", extra_values=_as_smoke_user)
NO_SEALED_SMOKE = (
    f"挂接之后“以测试账户本人经控制台读一次数据、确认走的是密封路”这一次没有做：输入里没有测试账户（{upinput.SMOKE_USER[0]}、{upinput.SMOKE_USER[1]}）。"
    "interceptor-check 已经核对过函数的代码和配置、密封钥和网关包、数据目标的地址；真的走一遍留给人做，或者把这两项填进输入文件之后再跑同一条命令。"
)


#: 没有数据域时同一步也不做：拦截器已经挂上并核对过，只是没有一个开放的数据域可读。
NO_SEALED_SMOKE_WITHOUT_NAMESPACE = (
    "挂接之后“以测试账户本人经控制台读一次数据、确认走的是密封路”这一次没有做：输入里没有用来读数据的数据域（LPCOA_NAMESPACE_ID）。"
    "interceptor-check 已经核对过函数的代码和配置、密封钥和网关包、数据目标的地址；真的走一遍留给人做，"
    f"或者在数据语义中心建好数据域并开放给 Agent，把它的 ID 和测试账户（{upinput.SMOKE_USER[0]}、{upinput.SMOKE_USER[1]}）填进输入文件之后再跑同一条命令。"
)


def _do_interceptor_smoke(run: Run, options: Options) -> None:
    if not _settings(options).opens_a_namespace:
        raise StepSkipped(NO_SEALED_SMOKE_WITHOUT_NAMESPACE)  # 记为“跳过”，不记为通过
    if not _smoke_as_user(run, options):
        raise StepSkipped(NO_SEALED_SMOKE)  # 记为“跳过”，不记为通过
    run.local(STEPS_BY_ID["interceptor-smoke"], SEALED_SMOKE(run, options))


def _catalog_extra(run: Run, options: Options) -> list[str]:
    return [
        "--console-url", run.value("SCL_LAUNCHPAD_ORIGIN"), "--console-ca-file", str(_ca_file(run)),
        "--console-workspace", run.value("LPCOA_CONSOLE_WORKSPACE_ID"), "--console-user", run.value("LPCOA_CONSOLE_ADMIN_USER"),
        "--console-password-parameter", run.value("LPCOA_CONSOLE_PASSWORD_PARAMETER"),
    ]  # fmt: skip


# ---- 做完之后说什么 -----------------------------------------------------------------------


def next_steps(run: Run, options: Options) -> list[str]:
    location, names = options.location, _names(run)
    show = f"{DEPLOY_TOOL} inputs show --coa-prefix {location.coa_prefix} --env {location.env}" + (f" --profile {options.profile}" if options.profile else "") + " --values"
    reads_data = run.planning or _settings(options).opens_a_namespace
    lines = [
        "两个产品都起来了，COA 入口认得控制台主机，服务身份已经启用。这不等于“可以用了”：还没有登记模型，没有人登录过。",
        f"  控制台地址      {show} 里的 SCL_LAUNCHPAD_ORIGIN（COA 入口是 LPCOA_ENTRY_ORIGIN）",
        f"  CA 证书         {_ca_file(run)}；用户从 <控制台地址>/downloads/coa-entry-ca.pem 下载，导入之前核对指纹：",
        f"                  栈 {names.coa_stack('identity')} 的输出 EntryCaFingerprintSha256",
        f"  第一个管理员    登录名 {run.value('SCL_IDP_ADMIN_USERNAME')}。打开控制台就是统一登录的登录页，用临时密码登录后改成自己的；",
        f"                  临时密码在密钥对象 {names.coa}-idp/initial-admin-password 里，由本人去读",
        f"  应急管理员      local-admin，密码在你存的参数 {run.value('LPCOA_CONSOLE_PASSWORD_PARAMETER')} 里",
        f"  这次的文件      {run.work}（状态文件、每一步的输出、Launchpad 的配置和状态文件：以后改主机栈要这一对，留着）",
        "接下来（docs/deployment-guide/install.md）：",
        "  第 7 步 登录控制台，登记模型网关：导入 CA 证书，第一个管理员登录，登记模型，建一个 Agent",
    ]
    lines += [
        "  Agent 查数据的通道已经接好：网关目标建好，七个工具登记进了工具目录，通道冒烟通过（没有用户令牌的调用读不到任何东西）。",
        "  把数据域开放给 Agent 不用再跑命令：在数据语义中心新建数据域时“开放给 Agent”默认勾着；已有的数据域，",
        "  在它的页面上开放或收回（数据域的所有者、维护者和平台管理员可以做）。用户要读得到数据，由数据域的所有者把角色授给用户组（faq.md 的“怎么让 Agent 查业务数据”）。",
    ]
    if reads_data:
        lines += [
            "  读数据的冒烟（查的是输入里的 LPCOA_NAMESPACE_ID）：不带用户令牌的调用被拒，已验；"
            + ("带测试账户本人的令牌读得到数据，已验。" if _smoke_as_user(run, options) else "带本人令牌读得到数据，没有验。"),
            *(() if _smoke_as_user(run, options) else ("  " + NO_SMOKE_USER + "；或者由人做按用户身份的核对（faq.md 的“交给别人用之前验收什么”第 4 条）。",)),
        ]
    else:
        lines += [
            "  读数据的冒烟没有做（它要一个已经开放的数据域）：数据域建好、开放之后，把它的 ID（LPCOA_NAMESPACE_ID）",
            f"  填进 {options.input_path or '输入文件'}，再跑同一条命令；或者由总验收去做。",
        ]
    lines += [
        "  三项独占检查（切断开关、限额、数据域的开关，integration/README.md）由人做；",
        "  验收：integration/acceptance/lpcoa-round（变量文件用 lpcoa-deploy inputs export 导出）",
    ]
    return lines


def _do_finish(run: Run, options: Options) -> None:
    run.echo("\n" + "\n".join(next_steps(run, options)) + "\n")
    for line in skipped_summary(run.state):
        run.echo(line + "\n")
    overridden = [record["overridden"] for record in run.state.data["steps"].values() if record.get("overridden")]
    if overridden:
        run.echo("这次部署里人工放行过的只读核对（也记在参数库的部署记录里）：\n")
        for entry in overridden:
            run.echo(f"  {entry['step']}（{entry['who']}，{entry['at']}）：{entry['reason']}\n")


# ---- 步骤表 -----------------------------------------------------------------------------


#: 预检的步骤号在这张表里叫什么。
PREFLIGHT_TITLES = {
    "p": "账号里的前置（配额、引导栈、两样密钥、发布桶）", "1": "地址栈", "1n": "网络", "2": "构建主机", "3": "COA 阶段一", "4a": "COA 阶段二",
    "4b": "Launchpad", "5b": "建服务身份", "5c": "带服务身份的阶段二", "5d": "专用 runtime 的日志保留期", "5e": "专用 runtime 的资源策略",
}  # fmt: skip


def _pre(step: str) -> Spec:
    return Spec(f"pre-{step}", f"预检：{PREFLIGHT_TITLES[step]}，之前", LOCAL, False, local=(lambda run, options: _preflight(run, options, "pre", step),), overridable=True)


def _post(step: str) -> Spec:
    return Spec(f"post-{step}", f"预检：{PREFLIGHT_TITLES[step]}，之后", LOCAL, False, local=(lambda run, options: _preflight(run, options, "post", step),), overridable=True)


def _validate(step: str) -> Callable[[Run, Options], list[str]]:
    return lambda run, options: _preflight(run, options, "validate", "--env-file", str(run.env_file), "--step", step, "--phase", "pre", cloud=False)


SPECS: tuple[Spec, ...] = (
    # ---- 开始之前：只读，什么都不动 ----
    Spec("tag", "核对发布标签、提交和这份检出", LOCAL, False, do=_do_tag, always=True,
         describe=lambda run, options: [f"git：{run.tag} = {run.commit}，检出干净，VERSION 对得上"]),
    Spec("inputs", "核对输入、两样密钥、撞名；读参数库里已经记下的", ACCOUNT, False, do=_do_inputs, always=True,
         describe=lambda run, options: [
             f"读输入文件 {options.input_path}，推出其余的变量，过冻结名单和静态检查；本机要有 {'、'.join(LOCAL_TOOLS)}",
             "sts:GetCallerIdentity；cloudformation:DescribeStacks（区域里全部的栈：撞名、已通过的步骤的结果还在不在）",
             f"ssm:GetParametersByPath {options.location.inputs}、{options.location.record}（只读）",
             "ssm:DescribeParameters、secretsmanager:DescribeSecret：两样密钥在不在、类型对不对（只读元数据，不读值）",
             *(
                 [f"{' '.join(_network(run, options, 'given', *_given_vpc(run, options)))}（只读：你给的 VPC 合不合要求。不满足就停在这里，什么都还没有建）"]
                 if _settings(options).gives_a_vpc else []
             ),
             f"导出成 {run.env_file}（600）",
         ]),
    Spec("bootstrap", "CDK 引导：用账号现有的引导栈（只读核对它在）", ACCOUNT, False, do=_do_bootstrap,
         describe=lambda run, options: [f"{ACCOUNT_BOOTSTRAP} 是完成状态。本产品专用的引导栈合入之后，在这一步建它并把限定符交给两个产品"]),
    Spec("gate-start", "关口（只在换标签续跑时）：新版本在开始之前的一次性步骤", LOCAL, False, skip=_not_continuing, do=_gate("start"),
         describe=lambda run, options: ["upgrades/<版本>.json 里 start 关口的条目：和升级命令问的是同一份清单"]),
    Spec("engine-artifact", "在本机交叉编译控制台的策略引擎制品（先做：它不通过就什么都不建）", LOCAL, True, do=_do_engine, verify=_engine_gone,
         minutes="3–10", describe=lambda run, options: ["(cd launchpad/backend && uv sync --frozen)", "(cd launchpad && make policy-engine-artifact)"]),
    # ---- 从这里起动账号 ----
    # 账号里的前置先查完（弹性 IP 的余量、引导栈、发布桶），再往参数库里记：查不过时不留下部署记录，换名字重来不用先清理。
    Spec("release-bucket", "私有发布桶（Launchpad 的部署脚本往里放主机栈的模板）：没有就建", ACCOUNT, True, do=_do_release_bucket, verify=_release_bucket_gone,
         describe=lambda run, options: [f"s3:HeadBucket {run.value('LPCOA_LAUNCHPAD_RELEASE_BUCKET')}；不存在时 s3:CreateBucket、s3:PutPublicAccessBlock（四项全开）"]),
    Spec("snapshot-before", "给账号里现有的资源拍部署前的快照", LOCAL, False, do=_snapshot("before", "snapshot-before"),
         describe=lambda run, options: [" ".join(_preflight(run, options, "snapshot", "--output", str(_snapshot_path(run, "before"))))]),
    _post("p"),
    Spec("store-inputs", "把这次部署记进参数库，写入不靠部署就能定下来的输入", STORE, True, do=_do_store_inputs, verify=_inputs_not_stored,
         describe=lambda run, options: [
             f"ssm:PutParameter {options.location.record}/release（部署记录：进行中）",
             f"ssm:PutParameter {options.location.inputs}/<变量名>（明文 String；没有任何密钥的值）",
             " ".join(_preflight(run, options, "validate", "--env-file", str(run.env_file), cloud=False)),
         ]),
    # ---- 地址栈 ----
    _pre("1"),
    Spec("addresses", "地址栈：三个固定公网地址（COA 入口、控制台、控制台主机）", LOCAL, True, do=_do_addresses,
         verify=_all(_stacks_ready(lambda names: [names.addresses_stack]), _stored(*sorted(ADDRESS_VARIABLES))),
         minutes="5", cost="三个弹性 IP 从建成起计费",
         describe=lambda run, options: [
             " ".join(_addresses(run, options, "deploy")),
             " ".join(_addresses(run, options, "verify", "--expect-unassociated")),
             " ".join(_addresses(run, options, "vars", "--output", str(_addresses_file(run)))),
             "八个值写进参数库",
         ]),
    _post("1"),
    # ---- 网络：环境的 VPC。之后的每一步只读这一步记下的一组值 ----
    _pre("1n"),
    Spec("network", "网络：新建一个 VPC，或者只读核对你给的那个；一组值进参数库", LOCAL, True, do=_do_network, verify=_network_still_there,
         minutes="新建约 8，给了 VPC 约 1", cost="新建时：NAT 网关和一个接口端点从建成起计费，经 NAT 出去的流量另计",
         describe=lambda run, options: [
             *(" ".join(argv) for argv in _network_commands(run, options)),
             _network_values_line(options),
         ]),
    # 网络没有单独的“之后”：记下的那一组值和账号里的对不对，是下面 pre 2 的头几项（构建主机是第一个往这个 VPC 里放东西的）
    # ---- 构建主机 ----
    _pre("2"),
    Spec("buildhost", "构建主机栈：一台只用于构建和部署 COA 的实例，和制品桶", LOCAL, True, do=_do_buildhost,
         verify=_stacks_ready(lambda names: [names.buildhost_stack]), minutes="5", cost="一台 EC2 实例和它的磁盘；做完自动停机，之后只计磁盘",
         describe=lambda run, options: [
             f"ssm:GetParameter {BUILD_HOST_IMAGE}（AWS 公开的参数：镜像 ID，读一次记进状态文件）",
             " ".join(_buildhost(run, options, "deploy", "--coa-prefix", options.location.coa_prefix, "--image-id", "<镜像 ID>", *_build_host_network(run))),
             " ".join(_buildhost(run, options, "verify")),
         ]),
    _post("2"),
    Spec("build-inputs-upload", "三个构建输入：下载、按清单校验、放进制品桶", LOCAL, True, do=_do_upload_build_inputs, minutes="1–5",
         describe=lambda run, options: [
             line
             for relative, digest, url in upinput.build_inputs(run.repo)
             for line in (f"curl -fsSL -o {_build_inputs_dir(run) / relative} {url}", f"  sha256 {digest}（{upinput.BUILD_INPUTS_SUMS}）",
                          f"aws s3 cp … s3://<制品桶>/build-inputs/{relative.rpartition('/')[0]}/")
         ]),
    Spec("send-bundle", "把标签的完整代码包送进制品桶", LOCAL, True, local=(_send_bundle,), minutes="2–6"),
    Spec("host-setup", "构建主机：取代码成一个干净的检出，装工具链，装 COA 的依赖", BUILD_HOST, True, job=_host_setup, host=BUILD_HOST, wait_minutes=60,
         verify=_on_build_host("coa-phase-2", _checkout_there, "这个提交的检出不在了"), minutes="3–8"),
    Spec("build-inputs", "构建主机：取构建输入并校验，核对文件服务", BUILD_HOST, True, job=_build_inputs, host=BUILD_HOST, wait_minutes=30, minutes="1"),
    Spec("host-inputs-1", "构建主机：从参数库读部署输入，与本机的逐字相同", BUILD_HOST, True, job=_host_inputs("3"), host=BUILD_HOST, wait_minutes=10,
         verify=_on_build_host("coa-phase-1", _host_inputs_current, "那份部署输入不是现在这一份")),
    # ---- COA 阶段一 ----
    _pre("3"),
    Spec("coa-diff", "构建主机：COA 的只读差异；从零部署只应当有新建，由脚本核对", BUILD_HOST, False, job=_diff, host=BUILD_HOST, wait_minutes=30, minutes="2–6",
         overridable=True),
    Spec("gate-coa", "关口（只在换标签续跑、COA 已经有栈时）：人读过差异；新版本在更新 COA 之前的一次性步骤", LOCAL, False, skip=_no_coa_to_upgrade,
         do=_gate("coa"), describe=lambda run, options: ["up:diff-read（人工确认），加 upgrades/<版本>.json 里 coa 关口的条目"]),
    Spec("coa-phase-1", "COA 阶段一：网络、网卡预热、身份源和入口（带着控制台主机的地址，只做这一次）", BUILD_HOST, True, do=_do_phase_one,
         job=_phase(1), host=BUILD_HOST, wait_minutes=90, verify=_stacks_ready(lambda names: [names.coa_stack(s) for s in preflight_steps.COA_PHASE_ONE]),
         minutes="约 30", cost="NAT 网关、身份源的数据库、两个 Fargate 服务等"),
    Spec("coa-phase-1-log", "阶段一的日志里要人看一眼的行（不算失败）", LOCAL, False, do=_log_notes("coa-phase-1"),
         describe=lambda run, options: [f"在 logs/{run.tag}/coa-phase-1.log 里搜 {LOG_MARKS.pattern}，列出来"]),
    Spec("protect-1", "打开身份源数据的删除保护并读回（只开不关）", LOCAL, True, local=(lambda run, options: _protect(run, options, "--phase", "1"),)),
    Spec("coa-outputs", "读阶段一的输出：核对身份源的只读函数名，入口的 CA 证书存到工作目录", STORE, True, do=_do_coa_outputs,
         verify=_file(_ca_file),
         describe=lambda run, options: [
             "cloudformation:DescribeStacks：identity 栈的 DirectoryFunctionName（与按名字推出的逐字比）",
             f"ssm:GetParameter /{options.location.coa_prefix}/{options.location.env}/entry/ca-certificate（公开的证书，明文参数）→ {_ca_file(run)}",
         ]),
    _post("3"),
    Spec("snapshot-phase-1", "阶段一之后先比对一次快照：动了别人的东西现在就知道，不等两小时之后", LOCAL, False,
         do=compare_with_before("phase1", "snapshot-phase-1", "部署"), overridable=True, describe=describe_compare("phase1")),
    Spec("entry-health", "用入口的 CA 校验入口的健康检查", LOCAL, False, overridable=True,
         local=(_health(lambda run: run.work / "entry-health.txt", lambda run: f"{run.value('LPCOA_ENTRY_ORIGIN')}/healthz"),)),
    # ---- 服务身份排在阶段二之前：阶段二一次就把专用 runtime 建好 ----
    _pre("5b"),
    Spec("service-identity", "建服务身份；主体和它的配置进参数库", ACCOUNT, True, do=_do_service_identity,
         verify=_stored("LPCOA_SERVICE_PRINCIPAL", "SCL_MCP_SERVICE_IDENTITIES"),
         describe=lambda run, options: [
             f"lambda:Invoke {options.location.coa_prefix}-{options.location.env}-idp-init：add-service-identity（重复调用回答同一个主体）",
             "拼出 SCL_MCP_SERVICE_IDENTITIES（里面没有数据域；网关角色的 ARN 按名字写出，Launchpad 建好之后 post 4b 逐字核对）",
         ]),
    _post("5b"),
    Spec("coa-config", "写 COA 的部署配置：登录的签发者取自身份源栈，模型名取自输入", LOCAL, True, do=_do_coa_config,
         describe=lambda run, options: [" ".join(_deploy_config(run, options)), " ".join(_deploy_config(run, options, "--write")),
                                        "部署脚本在阶段二开头自己核对它与身份源栈一致"]),
    Spec("host-inputs-2", "构建主机：重新读部署输入（多了服务身份的配置）", BUILD_HOST, True, job=_host_inputs("5c"), host=BUILD_HOST, wait_minutes=10,
         verify=_on_build_host("coa-phase-2", _host_inputs_current, "那份部署输入不是现在这一份")),
    Spec("validate-5c", "不连云：服务身份的配置与其余变量逐项相同", LOCAL, False, local=(_validate("5c"),)),
    _pre("4a"),
    # ---- Launchpad 的只读步骤先做：配置、预检、plan 不依赖阶段二；它们有问题，应当在起 75 分钟的作业之前知道 ----
    Spec("launchpad-config", "从变量生成 Launchpad 的部署配置，与变量逐项核对", LOCAL, True, do=_do_launchpad_config, verify=_launchpad_config_stale,
         describe=lambda run, options: [f"写 {_launchpad_config(run)}（600；只有名字）", " ".join(
             _preflight(run, options, "validate", "--env-file", str(run.env_file), "--step", "4b", "--phase", "pre", "--launchpad-config", str(_launchpad_config(run)), cloud=False))]),
    _pre("4b"),
    Spec("launchpad-plan", "Launchpad：只读的 plan", LOCAL, False, do=_do_launchpad("plan", "launchpad-plan"),
         describe=lambda run, options: ["(cd launchpad/backend) " + " ".join(_launchpad("plan")(run, options))]),
    Spec("coa-phase-2-start", "COA 阶段二：在构建主机上启动，看它过了开头的检查，然后不等它（约 75 分钟），先去部署 Launchpad", BUILD_HOST, True, do=_do_start_phase_two,
         minutes="3",
         cost="图数据库、搜索域、AgentCore runtime、数据接口等",
         describe=lambda run, options: [line for line in _phase(2)(run, options).splitlines() if line and line != "set -euo pipefail"]),
    # ---- Launchpad：阶段二在跑的时候部署 ----
    Spec("launchpad-apply", "Launchpad：主机状态栈、主机栈（主机自己建三个支撑栈和网关）、负载均衡栈、策略引擎、主机验收", LOCAL, True,
         do=_do_launchpad("apply", "launchpad-apply"), verify=_stacks_ready(lambda names: names.launchpad_stacks),
         minutes="约 45", cost="控制台主机、负载均衡、搜索域、数据卷",
         describe=lambda run, options: ["(cd launchpad/backend) " + " ".join(_launchpad("apply")(run, options)), f"之后 {_launchpad_state(run)} 里的 status 必须是 platform_ready"]),
    _post("4b"),
    # ---- 回来等阶段二 ----
    Spec("coa-phase-2", "COA 阶段二：接着跟前面启动的那个作业，直到它结束", BUILD_HOST, True, job=_phase(2), host=BUILD_HOST, wait_minutes=240,
         verify=_stacks_ready(lambda names: [names.coa_stack(s) for s in preflight_steps.COA_ALL]), minutes="约 75（与 Launchpad 重叠约 45）",
         describe=lambda run, options: ["认领 coa-phase-2-start 启动的作业；它失败之后的重做是一个新的作业"]),
    Spec("coa-phase-2-log", "阶段二的日志里要人看一眼的行（不算失败）", LOCAL, False, do=_log_notes("coa-phase-2"),
         describe=lambda run, options: [f"在 logs/{run.tag}/coa-phase-2.log 里搜 {LOG_MARKS.pattern}，列出来"]),
    Spec("protect-2", "打开每张表、图数据库集群、身份源数据库的删除保护并读回（只开不关）", LOCAL, True, local=(lambda run, options: _protect(run, options),)),
    _post("4a"),
    Spec("gate-console", "关口（只在换标签续跑、控制台主机是按旧标签建的时候）：新版本在更新控制台之前的一次性步骤", LOCAL, False,
         skip=_no_console_to_upgrade, do=_gate("console"), describe=lambda run, options: ["upgrades/<版本>.json 里 console 关口的条目"]),
    Spec("console-plan", "控制台主机（只在换标签续跑时）：取回新标签，把新版更新脚本取到检出之外并核对，只演练", CONSOLE_HOST, True, skip=_console_current,
         job=_console_plan, host=CONSOLE_HOST, wait_minutes=45),
    Spec("console-update", "控制台主机（只在换标签续跑时）：更新到这个标签", CONSOLE_HOST, True, skip=_console_current, do=None,
         job=_console_update, host=CONSOLE_HOST, wait_minutes=90),
    Spec("console-updated", "记下控制台主机现在在这个标签上", LOCAL, False, skip=_console_current, do=_do_console_updated),
    Spec("console-health", "用入口的 CA 校验控制台的健康检查：版本和正在运行的提交", LOCAL, False, do=_do_console_health, overridable=True,
         describe=lambda run, options: [f"curl --cacert {_ca_file(run)} {run.value('SCL_LAUNCHPAD_ORIGIN')}/api/health：status ok，version {_version(run.tag)}，build.sha {run.commit}"]),
    # 预检的 5c 是"带服务身份的阶段二"：服务身份排在阶段二之前之后，它的"之前"检查（16 个栈都在、凭据在、
    # COA 用上了主机的地址）是在这唯一的一次阶段二之后做的，手工流程也是这个顺序。
    _pre("5c"),
    Spec("service-runtime", "专用 runtime 的 ARN 进参数库", STORE, True, do=_do_service_runtime, verify=_stored("LPCOA_SERVICE_RUNTIME_ARN"),
         describe=lambda run, options: ["cloudformation:DescribeStacks：mcp 栈的输出 Service<身份名>RuntimeArn"]),
    _post("5c"),
    Spec("log-retention", f"专用 runtime 的日志组保留 {LOG_RETENTION_DAYS} 天（审计行在里面）", ACCOUNT, True, do=_do_log_retention,
         describe=lambda run, options: [f"logs:PutRetentionPolicy /aws/bedrock-agentcore/runtimes/<专用 runtime>-DEFAULT {LOG_RETENTION_DAYS}（日志组还不在就先 logs:CreateLogGroup）"]),
    _post("5d"),
    _pre("5e"),
    Spec("service-policy-put", "专用 runtime 的资源策略：只放行控制台的网关角色", LOCAL, True, do=_do_policy_put,
         describe=lambda run, options: [" ".join(_policy("put")(run, options))]),
    _post("5e"),
    Spec("service-policy-verify", "等一分钟，验证资源策略确实挡住了别人", LOCAL, False, do=_do_policy_verify, minutes="3",
         describe=lambda run, options: [" ".join(_policy("verify")(run, options))]),
    Spec("service-policy-show", "把资源策略打出来存档", LOCAL, False, local=(_policy("show"),)),
    # serve 的资源策略：排在接线和各个冒烟之前，冒烟证明调用方照常读得到。
    Spec("serve-policy-put", "serve runtime 的资源策略：只放行各个栈记下来的调用方（入口、数据层函数、MCP 的各个 runtime）", LOCAL, True,
         do=_do_serve_policy_put, describe=lambda run, options: [" ".join(serve_policy("put")(run, options))]),
    Spec("serve-policy-verify", "等一分钟，验证 serve 的资源策略确实挡住了别人", LOCAL, False, do=_do_serve_policy_verify, minutes="3",
         describe=lambda run, options: [" ".join(serve_policy("verify")(run, options))]),
    Spec("serve-policy-show", "把 serve 的资源策略和记下来的调用方打出来存档", LOCAL, False, local=(serve_policy("show"),)),
    Spec("service-enable", "停用一次再启用服务身份", ACCOUNT, True, do=_do_enable,
         describe=lambda run, options: [
             f"lambda:Invoke {options.location.coa_prefix}-{options.location.env}-idp-init：disable-service-identity，然后 enable-service-identity",
             "启用之后专用服务仍然拒绝一切调用，直到写入开放的数据域",
         ]),
    Spec("snapshot-after", "再拍一张快照，与部署前的比对：账号级共享的东西没有变，多出来的都是这套环境自己的", LOCAL, False,
         do=compare_with_before("after", "snapshot-after", "部署"), overridable=True, describe=describe_compare("after")),
    Spec("gate-finish", "关口（只在换标签续跑时）：新版本在做完之后的一次性步骤", LOCAL, False, skip=_not_continuing, do=_gate("finish"),
         describe=lambda run, options: ["upgrades/<版本>.json 里 finish 关口的条目"]),
    Spec("record", "在参数库里记下这次部署完成", STORE, True, do=_do_finish_record,
         describe=lambda run, options: [f"ssm:PutParameter {options.location.record}/release（部署记录：完成）"]),
    Spec("buildhost-stop", "关构建主机（每次运行到这里都做：中途为了重做某一步开过它）", LOCAL, True, skip=_keep, always=True, local=(lambda run, options: _buildhost(run, options, "stop"),)),
    # ---- 接线：部署时一次做完，不需要数据域（开放哪个数据域在控制台的数据域页面上做）----
    Spec("pre-5j", "预检：建网关目标之前（网关、网关角色、专用 runtime）", LOCAL, False, overridable=True,
         local=(lambda run, options: _preflight(run, options, "pre", "5j"),)),
    Spec("gateway-target", "建网关目标并等到就绪", LOCAL, True,
         local=(_wiring("validate"), _wiring("precheck"), _wiring("create-target", "--execute"))),
    Spec("channel-smoke", "通道冒烟：七个工具列得出来；没有用户令牌的调用被拒（一个数据域都没开放时，原因是“没有数据域开放”）", LOCAL, False,
         local=(_wiring("smoke-channel", "--execute"),)),
    Spec("register-catalog", "把七个工具登记进控制台的工具目录并核对", LOCAL, True,
         local=(lambda run, options: _preflight(run, options, "pre", "5m"), _wiring("register-catalog", "--execute", extra_values=_catalog_extra))),
    Spec("data-smoke", "读数据的冒烟（只在输入里给了一个已经开放的数据域时）：不带用户令牌的调用被拒；给了测试账户时，带它本人的令牌读得到数据", LOCAL, True, do=_do_data_smoke,
         describe=lambda run, options: [
             *(" ".join(argv(run, options)) for argv in DATA_SMOKE),
             *(" ".join(argv(run, options)) + "（给了测试账户的两项输入才做）" for argv in DATA_SMOKE_AS_USER),
         ],
         human="之前：在数据语义中心建好数据域并开放给 Agent，把它的 ID 填进输入文件。带本人令牌的那一半之前：身份源里有一个测试账户，登录过控制台、已被批准、在数据域上有授权，密码存在一个 SSM 参数里；没有就只做前一半"),
    # 排在冒烟之后：接线工具直接打网关的那几条核对（不带用户令牌的调用、开关、限额）等的是 COA 自己的拒绝和计数，
    # 拦截器挂上之后这样的调用到不了 COA。这套环境这时还没有 Agent，“有目标、没有拦截器”的这几步里没有人查数。
    # 挂接跟着数据目标走，不看数据域（目标在第一次运行就建了）；只有经密封路读数据的那一步和 data-smoke 一样，要一个已经开放的数据域。
    # 输入里后来才补上数据域时，data-smoke 是在拦截器后面做的：接线工具认得拦截器，COA 一侧的那两项记为跳过。
    Spec("interceptor-plan", "控制台主机：给网关挂拦截器的演练（什么都不改）", CONSOLE_HOST, False,
         job=_interceptor(), host=CONSOLE_HOST, wait_minutes=10, describe=_describe_interceptor, minutes="1"),
    Spec("interceptor-attach", "控制台主机：给网关挂上拦截器并读回（密封钥、网关包、UpdateGateway）；已经挂着时什么也不改", CONSOLE_HOST, True,
         job=_interceptor("--apply"), host=CONSOLE_HOST, wait_minutes=15, minutes="1"),
    Spec("interceptor-check", "控制台主机：只读核对密封路是完整的——挂着、函数是这一版的代码并配着数据目标、密封钥已列进网关包、数据目标指向专用 runtime",
         CONSOLE_HOST, False, job=_interceptor_check, host=CONSOLE_HOST, wait_minutes=10, minutes="1"),
    Spec("interceptor-smoke", "以测试账户本人经控制台再读一次数据，确认走的是密封路（输入里没有数据域或测试账户时不做，记为跳过并说明）", LOCAL, True,
         do=_do_interceptor_smoke, minutes="1"),
    # 排在最后：前面的读数据冒烟（data-smoke）是不经拦截器、直接带令牌打网关的，那时专用服务还认明文；
    # 挂接、核对、经密封路读过一次之后，才让它只认封给它的。
    Spec("user-token-form", USER_TOKEN_FORM_TITLE, LOCAL, True, local=USER_TOKEN_FORM, minutes="1"),
    Spec("finish", "做完了：控制台怎么打开、第一个管理员怎么登录、下一步", LOCAL, False, do=_do_finish, always=True,
         describe=lambda run, options: next_steps(run, options)),
)  # fmt: skip


def _api_errors_are_failures(call: Callable[[Run], Any]) -> Callable[[Run], Any]:
    """本工具自己发的调用（建桶、调初始化函数、读栈的输出）报错，就是这一步没过：记进状态文件，原样说出来。"""

    def wrapped(run: Run) -> Any:
        try:
            return call(run)
        except (StepFailed, remote.RemoteError):
            raise
        except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行时才导入
            details = getattr(error, "response", None)
            if not isinstance(details, dict):
                raise
            failure = details.get("Error") or {}
            raise StepFailed(f"调用出错：{failure.get('Code', '?')}: {failure.get('Message', '')}") from error

    return wrapped


def _marks_the_stack_list_stale(call: Callable[[Run], Any]) -> Callable[[Run], Any]:
    def wrapped(run: Run) -> Any:
        run.extras["stacks_stale"] = True
        return call(run)

    return wrapped


def build(options: Options) -> list[Step]:
    steps = _bind_all(options, SPECS)
    on_build_host = {spec.id for spec in SPECS if spec.host == BUILD_HOST}
    for step in steps:
        if step.id in ("coa-phase-1", "coa-phase-2", "coa-phase-2-start"):
            step.run = _with_leftovers_hint(step.run, options)
        step.run = _api_errors_are_failures(_marks_the_stack_list_stale(step.run) if step.changes else step.run)
        step.verify = _api_errors_are_failures(_not_beside_phase_two(step.verify) if step.id in on_build_host else step.verify)
    return steps


def connect(options: Options) -> Callable[[Run, str], remote.Channel]:
    return _connect(options)


# ---- 用更新的标签续跑 ---------------------------------------------------------------------

#: 部署记录写成“完成”之后才做的接线三步：部署做完、接线没做完时，``continuation`` 的拒绝里点它们的名字。
WIRING_STEPS = ("gateway-target", "channel-smoke", "register-catalog")
KEEP, REDO, WITH_LAUNCHPAD, IF_SAME_BUILD_INPUTS = "留着", "重做", "Launchpad 整个建好了才留着", "构建输入的清单没变才留着"
#: 换了标签（修了工具或产品）之后接着做：每一步已通过的结果还作不作数。步骤表里的每一步都在这里，没有默认。
#:
#: 留着的：结果与标签无关，或者下层工具对已有的东西只核对不更新。重做的：只读的核对（重做一遍没有代价），
#: 和从检出里出来的东西——COA 的两个阶段原地更新到新提交，构建主机上每个提交一个检出。
#: Launchpad 的主机是按配置里的标签建的，``deploy_cn.py`` 不会把它换到新标签：整个建好了就留着，后面用升级的那一段
#: （console-plan、console-update）把控制台更新到新标签；没建好的见 ``_continuation_problems``。
ON_NEW_TAG: dict[str, str] = {
    "tag": REDO, "inputs": REDO, "bootstrap": REDO, "gate-start": REDO, "engine-artifact": REDO,
    "release-bucket": KEEP, "snapshot-before": KEEP, "post-p": REDO, "store-inputs": REDO,
    "pre-1": KEEP, "addresses": KEEP, "post-1": REDO,
    # 环境的 VPC 和标签无关：网络工具对已有的 VPC 栈只核对不更新，记下的那一组值不换
    "pre-1n": KEEP, "network": KEEP,
    "pre-2": KEEP, "buildhost": KEEP, "post-2": REDO,
    "build-inputs-upload": IF_SAME_BUILD_INPUTS, "send-bundle": REDO, "host-setup": REDO, "build-inputs": REDO, "host-inputs-1": REDO,
    "pre-3": REDO, "coa-diff": REDO, "gate-coa": REDO, "coa-phase-1": REDO, "coa-phase-1-log": REDO, "protect-1": REDO, "coa-outputs": REDO,
    "post-3": REDO, "snapshot-phase-1": REDO, "entry-health": REDO,
    "pre-5b": KEEP, "service-identity": KEEP, "post-5b": REDO, "coa-config": REDO, "host-inputs-2": REDO, "validate-5c": REDO, "pre-4a": REDO,
    "launchpad-config": WITH_LAUNCHPAD, "pre-4b": WITH_LAUNCHPAD, "launchpad-plan": WITH_LAUNCHPAD,
    "coa-phase-2-start": REDO, "launchpad-apply": WITH_LAUNCHPAD, "post-4b": REDO,
    "coa-phase-2": REDO, "coa-phase-2-log": REDO, "protect-2": REDO, "post-4a": REDO,
    "gate-console": REDO, "console-plan": REDO, "console-update": REDO, "console-updated": REDO, "console-health": REDO,
    # 绑在专用 runtime 上的几步：新标签的阶段二可能把它换掉（ARN 变），那之后资源策略、验证、启用和日志保留期要重做。
    # 它们都可以重做、几分钟、环境这时还没交付，所以不去判断“是不是原地更新”，一律重做。
    "pre-5c": REDO, "service-runtime": REDO, "post-5c": REDO, "log-retention": REDO, "post-5d": REDO,
    "pre-5e": REDO, "service-policy-put": REDO, "post-5e": REDO, "service-policy-verify": REDO, "service-policy-show": REDO,
    # serve 的资源策略同理：新标签的阶段二可能换掉 serve 的 runtime，也可能多记一个调用方。
    "serve-policy-put": REDO, "serve-policy-verify": REDO, "serve-policy-show": REDO,
    "service-enable": REDO,
    "snapshot-after": REDO, "gate-finish": REDO, "record": REDO, "buildhost-stop": REDO,
    # 接线的几步带不过来：它们排在 record 之后，通过过就意味着部署记录是完成，而那时不能续跑（要升级）。写“重做”只是如实。
    "pre-5j": REDO, "gateway-target": REDO, "channel-smoke": REDO, "register-catalog": REDO, "data-smoke": REDO,
    # 挂拦截器的三步同上；重做没有代价（已经挂着时什么也不改）。
    "interceptor-plan": REDO, "interceptor-attach": REDO, "interceptor-check": REDO, "interceptor-smoke": REDO,
    # 重做就是再写一遍同一个值、再读回。
    "user-token-form": REDO,
    "finish": REDO,
}  # fmt: skip
#: 续跑时带到新状态文件里的事实。
_CARRIED_FACTS = ("account", "run_id", "build_host_image", "coa_config_written", "policy_put_at", "launchpad_tag", "host_rebuild")


def _git(repo: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=False)  # noqa: S603


def continuation(earlier: state_module.State, path: Path, identity: dict[str, str], repo: Path) -> state_module.State:
    """用更新的标签续跑：从旧标签的状态文件建出新标签的那一份。不连云；不对就 ``guard.Refused``。

    已通过的步骤按 ``ON_NEW_TAG`` 逐个定：留着的原样带过来（跳过之前照旧核对结果还在），其余的在新标签下重做。
    认领过的栈、运行编号、放行的记录都带过来——这是同一次部署。旧标签在新标签开始之前的核对通过之前还能跑（``_take_over``）。
    """
    earlier = _deployment_behind(earlier)  # 给的那个标签自己是一次没接手的续跑：它什么都没做，接的是它前面那个标签的部署
    old, new = earlier.data["identity"], identity
    problems: list[str] = []
    for key in ("coa_prefix", "env", "region"):
        if old.get(key) != new.get(key):
            problems.append(f"{earlier.path} 是另一套环境的（{key} 不同）")
    if earlier.data.get("superseded_by"):
        problems.append(f"{old.get('tag')} 的那次部署已经用 {earlier.data['superseded_by']} 续跑过：接着用 {earlier.data['superseded_by']}")
    if earlier.status("record") == state_module.PASSED:
        problems.append(
            f"{old.get('tag')} 的部署已经做完（部署记录是完成）：换版本用 lpcoa-deploy upgrade，不是续跑。"
            f"接线那一段（建网关目标、通道冒烟、登记工具目录）还没做完的：{old.get('tag')} 做得完的，先在它的检出里重跑它的那条命令"
            f"把它做完，再升级。{old.get('tag')} 做不完的（要修的就是接线那一步），升级到新标签之后 up 接不上，剩下的几条由人用 integration/scripts/coa-wiring 做——"
            "create-target、smoke-channel、register-catalog，参数就是 lpcoa-deploy up --plan 在 "
            + "、".join(WIRING_STEPS) + " 三步下面打出的那几行"
        )
    try:
        older = conditions.version_tuple(_version(str(old.get("tag")))) < conditions.version_tuple(_version(str(new.get("tag"))))
    except conditions.ConditionError:
        older = False
    if not older:
        problems.append(f"--continue-from 给的 {old.get('tag')} 不比 {new.get('tag')} 旧：只能用更新的标签接着做")
    elif _git(repo, "merge-base", "--is-ancestor", str(old.get("commit")), str(new.get("commit"))).returncode != 0:
        problems.append(f"{new.get('tag')} 不是在 {old.get('tag')}（{str(old.get('commit'))[:12]}）之上的提交：已经部署的东西不是它的前身")
    if not problems:
        try:
            for since in sorted(set(_gates_from(earlier).values())):
                conditions.collect(repo, _version(since), _version(str(new.get("tag"))))
        except conditions.ConditionError as error:
            problems.append(f"换标签续跑等于一次升级，要这个版本的一次性步骤清单：{error}")
    if problems:
        raise guard.Refused(problems)

    apply_done = earlier.status("launchpad-apply") == state_module.PASSED
    listed = _git(repo, "show", f"{old.get('commit')}:{upinput.BUILD_INPUTS_SUMS}")
    same_inputs = listed.returncode == 0 and listed.stdout == (repo / upinput.BUILD_INPUTS_SUMS).read_text(encoding="utf-8")
    kept: dict[str, Any] = {}
    for spec in SPECS:
        record = earlier.data["steps"].get(spec.id) or {}
        policy = ON_NEW_TAG[spec.id]
        stays = policy == KEEP or (policy == WITH_LAUNCHPAD and apply_done) or (policy == IF_SAME_BUILD_INPUTS and same_inputs)
        if stays and record.get("status") == state_module.PASSED:
            kept[spec.id] = {key: value for key, value in record.items() if key != "job"}
    facts = {name: earlier.fact(name) for name in _CARRIED_FACTS if earlier.fact(name) is not None}
    facts["continued_from"] = {"tag": old.get("tag"), "commit": old.get("commit")}
    facts["continued_chain"] = [*(earlier.fact("continued_chain") or ([earlier.fact("continued_from")] if earlier.fact("continued_from") else [])), facts["continued_from"]]
    facts["gates_from"] = _gates_from(earlier)
    facts["diff_is_an_update"] = earlier.claimed("coa")  # COA 已经有栈：差异是一次更新，要人读
    data = {
        "schema": state_module.SCHEMA, "identity": dict(identity), "created_at": state_module.now(), "steps": kept,
        # 清单里的条目（<版本>:<条目>）确认过的带过来：同一件一次性的事不问第二遍。“读过差异”不带——每个标签的差异不同。
        "confirmations": {key: value for key, value in (earlier.data.get("confirmations") or {}).items() if key not in CONFIRMABLE},
        "facts": facts, "claims": dict(earlier.data.get("claims", {})), "overrides": list(earlier.data.get("overrides", [])),
    }  # fmt: skip
    before = earlier.path.parent / f"snapshot-{old.get('tag')}-before.json"
    if "snapshot-before" in kept and before.is_file():
        shutil.copyfile(before, path.parent / f"snapshot-{new.get('tag')}-before.json")  # 部署前的那张快照只有一张
    state = state_module.State(path, data)
    state.save()  # 旧标签的状态文件这时不动：新标签开始之前的核对通过时才记为“已经由它接着做”（``_take_over``）
    return state


def continuation_summary(state: state_module.State) -> list[str]:
    earlier = state.fact("continued_from")
    kept = [spec.id for spec in SPECS if spec.id in state.data["steps"]]
    return [
        f"用 {state.data['identity']['tag']} 接着做 {earlier['tag']}（{str(earlier['commit'])[:12]}）没做完的部署。",
        f"留着、不重做的 {len(kept)} 步（跳过之前照旧核对结果还在）：{'、'.join(kept) or '没有'}",
        "其余的在新标签下重做：只读的核对；代码包、构建主机上的检出和输入；COA 的两个阶段（原地更新到新提交）。"
        + ("COA 已经有栈，差异要人读过（gate-coa）。" if state.fact("diff_is_an_update") else ""),
        "和升级一样，新版本的一次性步骤清单（upgrades/<版本>.json）在四个关口问；确认要等那一关停下来问过才给。",
        "Launchpad 已经建好时：控制台的代码和主机自己管的栈更新到新标签；主机栈的模板和参数（GitCommit 还是旧标签的提交）、主机上的策略引擎程序"
        "不动，与对这个环境做一次升级的结果相同。",
    ]


# ---- --plan 开头的那一段 ------------------------------------------------------------------


def stacks(values: dict[str, str]) -> list[str]:
    names = guard.Names(values)
    # 装进已有的 VPC 时没有 VPC 栈：那个 VPC 不是我们的
    network = [] if "LPCOA_GIVEN_VPC_ID" in values else [names.vpc_stack]
    return [
        names.addresses_stack, *network, names.buildhost_stack,
        *(names.coa_stack(stack) for stack in preflight_steps.COA_ALL),
        *names.launchpad_stacks,
    ]  # fmt: skip


def overview(run: Run, options: Options) -> list[str]:
    """``--plan`` 开头：会建哪些栈、大致多久、哪些步骤开始计费、哪些地方要人。"""
    names = stacks(run.values)
    first = names[: names.index(guard.Names(run.values).coa_stack(preflight_steps.COA_ALL[0]))]
    given = _settings(options).gives_a_vpc
    lines = [
        f"会建 {len(names)} 个栈：",
        f"  {'、'.join(first)}",
        "  网络：装进你给的 VPC，只读核对它，不建 VPC 栈，不改它的子网、路由、网关和端点" if given else f"  网络：新建一个 VPC（{first[1]}），数据服务、构建主机、控制台主机都装在它里面",
        f"  COA {len(preflight_steps.COA_ALL)} 个：{names[len(first)].rsplit('-', 1)[0]}-{{{'、'.join(preflight_steps.COA_ALL)}}}",
        f"  Launchpad 6 个：{'、'.join(names[-6:])}",
        "另外：一个私有发布桶；参数库里这个环境自己的部署输入；主机自己建的网关。",
        # 数字和预检查余量时用的是同一处
        "要空出的配额：" + ("" if given else "1 个 VPC；区域列出的第一个可用区里 1 个 NAT 网关；")
        + f"{preflight_steps.ELASTIC_IPS_NEEDED - (1 if given else 0)} 个弹性 IP"
        + ("（地址栈的三个；NAT 网关是你那个 VPC 的）。" if given else "（地址栈三个，NAT 网关一个）。") + "预检在建之前查余量，不够就停。",
        "大致要多久：不出错约 2 小时到 2 小时 15 分。阶段二（约 75 分）在构建主机上后台跑，同时部署 Launchpad（约 45 分）；",
        "  其余：地址栈、网络和构建主机约 20 分，阶段一约 30 分，专用 runtime 的策略、启用和各项核对约 15 分。",
        "  各步：" + "；".join(f"{spec.id} {spec.minutes} 分" for spec in SPECS if spec.minutes) + "。",
        "从哪一步起开始计费：",
        *(f"  {spec.id}：{spec.cost}" for spec in SPECS if spec.cost),
        "要人的地方：",
        "  开始之前：两样密钥由你存好。",
        "  中途：没有。读差异、抄输出、核对网关角色这几处都由脚本核对（依据见每一步的说明）。",
        "  一条只读的核对（预检、差异、健康检查、快照比对）没过而你看过认为可以放行：--override <步骤> --reason <理由>，会记下来。",
        "  两个产品起来之后（不挡着命令做完）：用户导入 CA 证书；第一个管理员登录改密码；登记模型。",
        *(f"  {spec.id}：{spec.human}" for spec in SPECS if spec.human),
        "停在半路时：构建主机开着（在计费）；已经建好的栈留着。处理完原因重跑同一条；修了工具或产品、打了新标签，用 --continue-from。",
        "不会做的：不重试、不回滚、不解除任何保护、不删除任何东西；不读两样密钥的值。",
        "  一处要知道：接线那一段登记工具目录时，接线工具会带解密读内置管理员的密码去登录控制台（不打印、不落盘）。",
        "",
    ]
    return lines
