"""环境标识的校验和拒绝名单。

同一个账号、同一个区域里的几套环境只靠名字隔离。这里的规则在创建任何客户端之前执行：
标识不合法、互相不一致，或者落在冻结的名单里，工具就拒绝运行（退出码 2）。

冻结的名字只有一个来源：仓库顶层的 ``platform/guard``（``frozen-environments.json``、操作者自己的那一份和读它们的
``frozen_guard.py``，规则在那个模块的文档字符串里）。这里不存名单，只问它；读不到名单，这个模块导入就失败，
工具不会在"不知道什么是冻结的"情况下运行。

必须认得出、又不能写下来的标识（例如另一套环境的网关 ID）原值不进仓库：名单里只有它的 sha256（``hashed.sha256``），
比较时由 ``frozen_guard.value_frozen`` 对输入取哈希。这里连哈希也不另存一份。
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import urllib.parse
from dataclasses import dataclass, fields
from types import ModuleType
from typing import Any

from .report import Check

# ---- 冻结的名字：唯一来源是 platform/guard -------------------------------------------------

#: <检出>/platform/guard：这个文件是 <检出>/integration/scripts/coa_wiring/guard.py。
GUARD_DIR = pathlib.Path(__file__).resolve().parents[3] / "platform" / "guard"


def _frozen_guard() -> ModuleType:
    """仓库唯一的拒绝名单模块，按路径加载（``platform`` 与标准库的模块同名，不能按名字导入）。"""
    source = GUARD_DIR / "frozen_guard.py"
    spec = importlib.util.spec_from_file_location("frozen_guard", source)
    if spec is None or spec.loader is None or not source.is_file():
        raise OSError(f"{source} 不在：没有它就分不清哪些环境是冻结的")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 按名字找自己的模块
    spec.loader.exec_module(module)
    return module


#: 读不到名单就导入失败（OSError / ValueError）；入口把它变成"拒绝运行"。
FROZEN_GUARD = _frozen_guard()
FROZEN = FROZEN_GUARD.load()

# 下面这几个名字都是从名单读出来的，不是抄件：预检工具的对照测试
# （integration/deploy/tests/test_preflight_contract.py）按这些名字核对"接线工具拒绝的，预检也拒绝"。
LIVE_GATEWAY_NAMES = FROZEN.launchpad_gateway_names
LIVE_GATEWAY_IDS: frozenset[str] = frozenset()  # 原值不进仓库；ID 按形状和名单里的 sha256 拦
LIVE_COA_PREFIXES = FROZEN.coa_prefixes
# 冻结前缀下的 runtime 由名单的规则整族拦住（``coa_runtime_name_frozen``）：``<前缀>_…``，不单列名字。
LIVE_RUNTIME_NAME_PREFIXES = tuple(sorted(f"{prefix}_" for prefix in FROZEN.coa_prefixes))
LIVE_RUNTIME_NAMES: frozenset[str] = frozenset()
LIVE_LAUNCHPAD_ENV_NAMES = FROZEN.launchpad_env_names
LIVE_GATEWAY_ROLE_BASE = FROZEN.launchpad_gateway_role_base

# ---- 形状 ---------------------------------------------------------------------------------
# 一律用 fullmatch，模式里不写 ``$``：``$`` 在末尾的换行之前也匹配，``coa\n`` 那样的值会混过去。

_REGION = re.compile(r"cn-[a-z]+-\d")
_LAUNCHPAD_ENV = re.compile(r"[a-z][a-z0-9]{0,2}")
_RESERVED_LAUNCHPAD_ENVS = frozenset({"kb"})
_GATEWAY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}")
_TARGET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}")
_COA_PREFIX = FROZEN_GUARD.COA_PREFIX  # 可部署的 COA 名字在所有工具里是同一个形状
_COA_ENV = FROZEN_GUARD.COA_ENV
_IDENTITY_NAME = re.compile(r"[a-z][a-z0-9]{1,15}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RUNTIME_ARN = re.compile(
    r"arn:(?P<partition>aws[a-z-]*):bedrock-agentcore:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):"
    r"runtime/(?P<name>[A-Za-z][A-Za-z0-9_]{0,47})-(?P<suffix>[A-Za-z0-9]+)"
)

#: COA 专用服务读数据的六个工具（接口文档 mcp-service-identity.md）。
SERVICE_TOOLS = ("query", "translate_sparql", "list_metrics", "describe_schema", "rag_retrieval", "graph_traversal")
#: 第七个工具：列出“已开放给 Agent、而且提问人本人有授权”的数据域。它不带数据域参数，不读数据。
LIST_TOOL = "list_data_domains"
#: 专用服务发布的全部工具：网关 tools/list 里这个目标应当恰好是这七个，工具目录里登记的也是这七个。
PUBLISHED_TOOLS = (*SERVICE_TOOLS, LIST_TOOL)
#: 网关给工具名加的前缀分隔符：``<目标名>___<工具名>``。
TOOL_SEPARATOR = "___"


class Refused(Exception):  # noqa: N818 - 拒绝是一种结果
    """工具拒绝运行：标识不合法、不一致，或在拒绝名单里。``checks`` 是全部规则的结果。"""

    def __init__(self, message: str, checks: list[Check] | None = None) -> None:
        super().__init__(message)
        self.checks = checks or []


@dataclass(frozen=True)
class Identifiers:
    """一次运行的全部环境标识。没有任何一项有默认值。

    ``principal``、``namespace_id`` 只有用到它们的步骤才要求，其余步骤里是 ``None``。
    """

    region: str
    launchpad_env: str
    gateway_name: str
    target_name: str
    runtime_arn: str
    coa_prefix: str
    coa_env: str
    identity_name: str
    principal: str | None = None
    namespace_id: str | None = None

    # ---- 由显式标识推出来的名字（公式取自 COA 的栈和接口文档） ----

    @property
    def _arn(self) -> re.Match[str]:
        match = _RUNTIME_ARN.fullmatch(self.runtime_arn)
        if match is None:  # static_checks 先报过了；这里只为类型
            raise Refused("runtime ARN 形状不对")
        return match

    @property
    def account_id(self) -> str:
        return self._arn["account"]

    @property
    def runtime_id(self) -> str:
        return f"{self._arn['name']}-{self._arn['suffix']}"

    @property
    def runtime_name(self) -> str:
        return self._arn["name"]

    @property
    def expected_runtime_name(self) -> str:
        """``<前缀>_<环境>_mcp_svc_<身份名>``（COA:infra/lib/stacks/services/mcp-stack.ts）。"""
        return f"{self.coa_prefix}-{self.coa_env}-mcp-svc-{self.identity_name}".replace("-", "_")

    @property
    def runtime_endpoint(self) -> str:
        """网关目标指向的调用地址：runtime 的 DEFAULT 端点。"""
        quoted = urllib.parse.quote(self.runtime_arn, safe="")
        return f"https://bedrock-agentcore.{self.region}.amazonaws.com.cn/runtimes/{quoted}/invocations?qualifier=DEFAULT"

    @property
    def runtime_endpoint_arn(self) -> str:
        """DEFAULT 端点的 ARN；COA 的资源策略在 runtime 和它上面各放一份。"""
        return f"{self.runtime_arn}/runtime-endpoint/DEFAULT"

    @property
    def initializer_function(self) -> str:
        return f"{self.coa_prefix}-{self.coa_env}-idp-init"

    @property
    def rate_table(self) -> str:
        return f"{self.coa_prefix}-{self.coa_env}-mcp-service-calls"

    @property
    def runtime_log_group(self) -> str:
        return f"/aws/bedrock-agentcore/runtimes/{self.runtime_id}-DEFAULT"

    @property
    def tool_names(self) -> list[str]:
        return [f"{self.target_name}{TOOL_SEPARATOR}{tool}" for tool in PUBLISHED_TOOLS]

    def tool(self, name: str) -> str:
        return f"{self.target_name}{TOOL_SEPARATOR}{name}"

    def as_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name) is not None}


def is_uuid(value: str) -> bool:
    return bool(_UUID.fullmatch(value))


def is_live_gateway_id(value: str) -> bool:
    """``value`` 是不是名单里只存哈希的标识（例如另一套环境的网关 ID）。"""
    return FROZEN_GUARD.value_frozen(value, FROZEN)


def is_live_gateway(name_or_id: str) -> bool:
    """名单里的网关名、它加 10 位后缀的 ID，或者哈希对得上的 ID。"""
    return FROZEN_GUARD.launchpad_gateway_frozen(name_or_id, FROZEN) or is_live_gateway_id(name_or_id)


def _shape(check_id: str, pattern: re.Pattern[str], value: str, what: str) -> Check:
    return Check(check_id, bool(pattern.fullmatch(value)), expected=what, actual=value)


def static_checks(ids: Identifiers) -> list[Check]:
    """不连云的全部规则。每条规则一项结果，失败不抛异常；``enforce`` 负责拒绝。"""
    checks = [
        _shape("region.shape", _REGION, ids.region, "中国区的区域名，如 cn-northwest-1"),
        Check(
            "launchpad_env.shape",
            bool(_LAUNCHPAD_ENV.fullmatch(ids.launchpad_env)) and ids.launchpad_env not in _RESERVED_LAUNCHPAD_ENVS,
            expected="1 到 3 位小写字母或数字，第一位是字母，不是保留名",
            actual=ids.launchpad_env,
        ),
        Check(
            "launchpad_env.not_live",
            not FROZEN_GUARD.launchpad_env_frozen(ids.launchpad_env, FROZEN),
            expected="不是冻结的 Launchpad 环境（空环境名就是 default）",
            actual=ids.launchpad_env,
        ),
        _shape("gateway_name.shape", _GATEWAY_NAME, ids.gateway_name, "网关名"),
        Check(
            "gateway_name.not_live",
            not is_live_gateway(ids.gateway_name),
            expected="不是冻结的网关",
            actual=ids.gateway_name,
        ),
        Check(
            "gateway_name.env_suffix",
            ids.gateway_name.endswith(f"-{ids.launchpad_env}"),
            expected=f"以 -{ids.launchpad_env} 结尾",
            actual=ids.gateway_name,
        ),
        _shape("target_name.shape", _TARGET_NAME, ids.target_name, "目标名"),
        _shape("coa_prefix.shape", _COA_PREFIX, ids.coa_prefix, "COA 资源前缀"),
        _shape("coa_env.shape", _COA_ENV, ids.coa_env, "COA 环境名"),
        Check(
            "coa_prefix.not_live",
            not FROZEN_GUARD.coa_prefix_frozen(ids.coa_prefix, FROZEN),
            expected="不是冻结的 COA 前缀，也不是它的一族（<前缀>-…、<前缀>_…），不论环境名",
            actual=f"{ids.coa_prefix} / {ids.coa_env}",
        ),
        _shape("identity_name.shape", _IDENTITY_NAME, ids.identity_name, "服务身份名"),
    ]
    arn = _RUNTIME_ARN.fullmatch(ids.runtime_arn)
    checks.append(Check("runtime_arn.shape", arn is not None, expected="AgentCore runtime 的 ARN", actual=ids.runtime_arn))
    if arn is not None:
        name = arn["name"]
        checks += [
            Check("runtime_arn.partition", arn["partition"] == "aws-cn", expected="aws-cn", actual=arn["partition"]),
            Check("runtime_arn.region", arn["region"] == ids.region, expected=ids.region, actual=arn["region"]),
            Check(
                "runtime_name.not_live",
                not FROZEN_GUARD.coa_runtime_name_frozen(name, FROZEN),
                expected="不是冻结的 COA 前缀下的 runtime",
                actual=name,
            ),
            Check(
                "runtime_name.matches_identifiers",
                name == ids.expected_runtime_name,
                expected=ids.expected_runtime_name,
                actual=name,
                detail="runtime 名应当由显式给出的 COA 前缀、环境名和服务身份名拼成",
            ),
        ]
    if ids.principal is not None:
        checks.append(_shape("principal.shape", _UUID, ids.principal, "小写 UUID"))
    if ids.namespace_id is not None:
        checks.append(_shape("namespace_id.shape", _UUID, ids.namespace_id, "小写 UUID"))
    return checks


def gateway_checks(ids: Identifiers, gateway: dict[str, Any]) -> list[Check]:
    """按名字查到网关之后再核对一次：查到的确实是它，而且不是冻结的。"""
    gateway_id = str(gateway.get("gatewayId") or "")
    name = str(gateway.get("name") or "")
    role_name = str(gateway.get("roleArn") or "").rsplit("/", 1)[-1]
    return [
        Check("gateway.name_matches", name == ids.gateway_name, expected=ids.gateway_name, actual=name),
        Check(
            "gateway.id_not_live",
            # 网关 ID 与名字同形；带空白或换行的值不拿去比
            bool(_GATEWAY_NAME.fullmatch(gateway_id)) and not is_live_gateway(gateway_id) and not is_live_gateway(name),
            expected="不是冻结的网关",
            actual=gateway_id,
        ),
        Check(
            "gateway.role_not_live",
            bool(role_name) and not FROZEN_GUARD.launchpad_gateway_role_frozen(role_name, FROZEN),
            expected="不是冻结的网关角色（不带环境后缀的那个）",
            actual=role_name,
        ),
        Check(
            "gateway.role_env_suffix",
            role_name.endswith(f"-{ids.launchpad_env}"),
            expected=f"角色名以 -{ids.launchpad_env} 结尾",
            actual=role_name,
        ),
    ]


def enforce(checks: list[Check]) -> list[Check]:
    """有任何一条规则不过就拒绝。"""
    failed = [check for check in checks if not check.ok]
    if failed:
        summary = "; ".join(f"{check.id}: 期望 {check.expected}，实际 {check.actual!r}" for check in failed)
        raise Refused(f"拒绝运行：{summary}", checks)
    return checks
