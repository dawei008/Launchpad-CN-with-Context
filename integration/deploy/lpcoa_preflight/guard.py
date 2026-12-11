"""拒绝名单和变量之间的一致性。全部不连云，在任何客户端创建之前执行。

同一个账号、同一个区域里的几套环境只靠名字隔离。变量文件里出现冻结的名字，不论出现在哪个变量里，
工具都拒绝运行（退出码 2），没有绕过的参数。

冻结的名字只有一个来源：仓库顶层的 ``platform/guard``。它读两份名单：仓库里的那份是默认部署用的名字
（COA 的默认前缀，Launchpad 不带环境后缀的栈、网关和角色）；操作者自己的那份在仓库之外，写的是他账号里
别的要保护的环境，可以没有。这里另外加的只有按形状比对的资源名：都是不带环境后缀的名字。与接线工具
``integration/scripts/coa_wiring/guard.py``、Launchpad 的 ``launchpad/scripts/env_guard.py`` 的对照在
tests/test_preflight_contract.py。这里只有名字，没有账号 ID、地址或资源 ID。
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .envfile import NETWORK_REQUIRED, filled, is_filled

# ---- 冻结的名字 -------------------------------------------------------------------------


def _frozen_guard() -> ModuleType:
    """仓库唯一的拒绝名单模块，按路径加载（``platform`` 与标准库的模块同名，不能按名字导入）。"""
    source = Path(__file__).resolve().parents[3] / "platform" / "guard" / "frozen_guard.py"
    spec = importlib.util.spec_from_file_location("frozen_guard", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


#: 读不到名单就导入失败：工具不会在“不知道什么是冻结的”情况下运行。
FROZEN_GUARD = _frozen_guard()
FROZEN = FROZEN_GUARD.load()
_ALONE = FROZEN_GUARD.load(operator=None)
_REPOSITORY_COUNT = (len(_ALONE.coa_prefixes) + len(_ALONE.launchpad_env_names) + len(_ALONE.launchpad_stack_names)
                     + len(_ALONE.launchpad_gateway_names) + len(_ALONE.value_sha256))

#: COA 的资源前缀。``/<前缀>/config``、``<前缀>/`` 下的密钥、``<前缀>:namespace`` 标签键只带前缀，所以不论环境名
#: 一律拒绝；以它开头、后面跟 ``-`` 或 ``_`` 的前缀同样拒绝（``FROZEN_GUARD.coa_prefix_frozen``）。
FROZEN_COA_PREFIXES = FROZEN.coa_prefixes
#: Launchpad 的环境名。空就是 default。
FROZEN_LAUNCHPAD_ENVS = FROZEN.launchpad_env_names
RESERVED_LAUNCHPAD_ENVS = frozenset({"kb"})
#: 整个值里按“名字片段”逐个比对的冻结名字（片段 = 被 ``/ : , 空白 引号 括号 =`` 隔开的一段）：
#: Launchpad 不带环境后缀的栈和网关，加操作者自己名单里的名字。
FROZEN_NAMES = FROZEN.launchpad_stack_names | FROZEN.launchpad_gateway_names | FROZEN.names
#: 同样按片段比对的形状：Launchpad 不带环境后缀的资源名。
FROZEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("不带环境后缀的 Launchpad 网关的 ID", re.compile(r"^launchpad-gw-[a-z0-9]{10}$")),
    ("不带环境后缀的 Launchpad 网关角色", re.compile(r"^launchpad-gateway-role-cn-[a-z]+-\d$")),
    ("不带环境后缀的 Launchpad 运维角色", re.compile(r"^launchpad-cn-ops-cn-[a-z]+-\d$")),
    ("不带环境后缀的 Launchpad 搜索域", re.compile(r"^lp-memory-cn-[a-z]+-\d$")),
    ("不带环境后缀的 Launchpad 模型密钥参数", re.compile(r"^launchpad-(litellm|ppio|global-bedrock)(-api-key)?$")),
)
#: 不按片段、按原文比对的：冻结前缀的 SSM 路径，加操作者自己名单里的文字。
FROZEN_SUBSTRINGS: tuple[tuple[str, str], ...] = (
    *((f"冻结的 COA 前缀的 SSM 路径 /{prefix}/…", f"/{prefix}/") for prefix in sorted(FROZEN.coa_prefixes)),
    *(("操作者名单里的文字", text) for text in sorted(FROZEN.substrings)),
)

#: 可以指向与另一套环境共用的同一个对象的变量。只有这两项，不是开关，也没有别的变量能把它们打开。
#:
#: 模型网关（LiteLLM）是独立的，不属于任何一个环境。它的密钥可以几套环境共用一份，名字也就可能以
#: 另一套环境的名字开头。两个产品各读各的：数据服务读 Secrets Manager 的对象，控制台读参数库的参数。
#: 部署对它们只做一件事：给这个环境的角色读它的权限（coa/infra/lib/constructs/scl-stack.ts 里按 ARN 的
#: 一条 IAM 语句；launchpad/infra/ec2/launchpad-cn-ec2.yaml 的 ModelKeyParameter）；不改它，不删它，
#: 这个环境的拆除也不碰它。所以这两项不查冻结的名字；写法（static_problems）和对象是否存在
#: （steps.llm_secret、steps.launchpad_inputs，只看元数据）照查。别的变量一律照旧。
MODEL_KEY_PARAMETER = "LPCOA_MODEL_KEY_PARAMETER"
SHARED_OBJECT_VARIABLES = frozenset({"SCL_LLM_API_KEY_SECRET_ARN", MODEL_KEY_PARAMETER})
SHARED_OBJECT_NOTE = (
    "SCL_LLM_API_KEY_SECRET_ARN 指的模型网关密钥对象与另一套环境共用（名字里有冻结的名字）："
    "部署只给这个环境的角色读它的权限，不改它、不删它。那一套环境退役时不要把这个对象一起删掉；"
    "要删的话先为这个环境另存一份，改这个变量，再部署一次阶段二"
)
#: 给了控制台读密钥的参数就提醒，不论名字里有没有冻结的名字：它是操作者自己的，这个环境从不拥有它。
MODEL_KEY_PARAMETER_NOTE = (
    f"{MODEL_KEY_PARAMETER} 指的参数是你自己存的，不属于这套环境：部署只给控制台主机的角色读它的权限，"
    "不改它、不删它，卸载这套环境也不删它。别的环境退役时不要把这个参数一起删掉"
)

_SPLIT = re.compile(r"[\s/:,=\"'()\[\]{}]+")

# ---- 形状 ---------------------------------------------------------------------------------

_REGION = re.compile(r"cn-[a-z]+-\d")
_INTEGRATION_PREFIX = re.compile(r"lpcoa-[a-z0-9]{1,12}-")
_COA_PREFIX = re.compile(r"[a-z][a-z0-9]{1,15}")
_COA_ENV = re.compile(r"[a-z][a-z0-9]{0,15}")
_LAUNCHPAD_ENV = re.compile(r"[a-z][a-z0-9]{0,2}")
_IDENTITY = re.compile(r"[a-z][a-z0-9]{1,15}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
# 发布标签是 "v" 加仓库根目录 VERSION 的内容（tools/release/tag-release.py 打的就是这个名字）。
_VERSION = re.compile(r"[1-9]\d*\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
_RELEASE_TAG = re.compile("v" + _VERSION.pattern)
# 这份检出的版本号：两个产品共用的那一个，唯一来源。
VERSION_FILE = Path(__file__).resolve().parents[3] / "VERSION"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ALLOCATION = re.compile(r"eipalloc-[0-9a-f]{8,17}")
_VPC = re.compile(r"vpc-[0-9a-f]{8,17}")
_SUBNET = r"subnet-[0-9a-f]{8,17}"
_TWO_SUBNETS = re.compile(rf"{_SUBNET},{_SUBNET}")
_ROUTE_TABLES = re.compile(r"rtb-[0-9a-f]{8,17}(,rtb-[0-9a-f]{8,17})*")
_ENDPOINT = re.compile(r"vpce-[0-9a-f]{8,17}")
_PREFIX_LIST = re.compile(r"pl-[0-9a-f]{8,17}")
_TWO_ZONES = re.compile(r"cn-[a-z]+-\d[a-z],cn-[a-z]+-\d[a-z]")
# 证书的代数：与 coa/infra 的 CERTIFICATE_GENERATION_PATTERN 相同（有对照测试）。没填就是第一代。
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
FIRST_GENERATION = "1"
ORIGIN = re.compile(r"https://(?P<ip>\d{1,3}(?:\.\d{1,3}){3}):(?P<port>\d{4,5})")
_PARAMETER_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_MODEL_KEY_PARAMETER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_ROLE_ARN = re.compile(r"arn:(?P<partition>aws[a-z-]*):iam::(?P<account>\d{12}):role/(?P<name>[\w+=,.@-]+)")
_RUNTIME_ARN = re.compile(
    r"arn:(?P<partition>aws[a-z-]*):bedrock-agentcore:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):"
    r"runtime/(?P<name>[A-Za-z][A-Za-z0-9_]{0,47})-(?P<suffix>[A-Za-z0-9]+)"
)
_SECRET_ARN = re.compile(
    r"arn:(?P<partition>aws[a-z-]*):secretsmanager:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):secret:(?P<name>.+)"
)
_ACCOUNT_IN_ARN = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:(\d{12}):")

RUNTIME_NAME_LIMIT = 48
#: S3 的桶名最多 63 个字符。数据服务里名字最长的桶是入口的站点桶，``<前缀>-<环境>-entry-site-<账号>-<区域>``
#: （coa/infra/lib/constructs/cn/entry/public-entry.ts）：前缀和环境名合起来太长时它就超限，而 S3 要到 identity 栈
#: 建这个桶时才拒绝，整栈回滚。账号 ID 是 12 位数字。
BUCKET_NAME_LIMIT = 63
_ACCOUNT_ID_LENGTH = 12
_LONGEST_BUCKET = "{prefix}-{env}-entry-site-{account}-{region}"


def longest_bucket_name_length(prefix: str, env: str, region: str) -> int:
    """数据服务里名字最长的那个桶，在这个前缀、环境名、区域下有多少个字符。"""
    return len(_LONGEST_BUCKET.format(prefix=prefix, env=env, account="0" * _ACCOUNT_ID_LENGTH, region=region))


class Refused(Exception):  # noqa: N818 - 拒绝是一种结果
    """工具拒绝运行。``problems`` 是每一条原因。"""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("；".join(problems))
        self.problems = problems


def _frozen_name_hits(name: str, value: str) -> list[str]:
    """一个值里出现的冻结的名字。"""
    hits: list[str] = []
    for label, needle in FROZEN_SUBSTRINGS:
        if needle in value.lower():
            hits.append(f"{name} 里有{label}（{needle}）")
    for piece in filter(None, _SPLIT.split(value)):
        if piece.lower() in FROZEN_NAMES:
            hits.append(f"{name} 里有冻结的名字 {piece}")
            continue
        # 冻结前缀下的资源整族（<前缀>-…、<前缀>_…）：与名单的规则一致。
        if FROZEN_GUARD.coa_stack_frozen(piece, FROZEN):
            hits.append(f"{name} 里有冻结的 COA 前缀下的资源名：{piece}")
            continue
        if FROZEN_GUARD.coa_runtime_name_frozen(piece, FROZEN):
            hits.append(f"{name} 里有冻结的 COA 前缀下的 runtime：{piece}")
            continue
        for label, pattern in FROZEN_PATTERNS:
            if pattern.fullmatch(piece):
                hits.append(f"{name} 里有{label}：{piece}")
                break
    return hits


def shared_with_existing(values: dict[str, str]) -> list[str]:
    """``SHARED_OBJECT_VARIABLES`` 里，值确实指向带冻结名字的对象的那几个变量。"""
    v = filled(values)
    return sorted(name for name in SHARED_OBJECT_VARIABLES if name in v and _frozen_name_hits(name, v[name]))


def shared_object_notes(values: dict[str, str]) -> list[str]:
    """要人知道的事：共用的对象不随另一套环境一起删。没有共用时是空的。"""
    notes = [SHARED_OBJECT_NOTE] if "SCL_LLM_API_KEY_SECRET_ARN" in shared_with_existing(values) else []
    if MODEL_KEY_PARAMETER in filled(values):
        notes.append(MODEL_KEY_PARAMETER_NOTE)
    return notes


def frozen_hits(values: dict[str, str]) -> list[str]:
    """变量里出现的冻结的名字，每条说明是哪个变量、命中哪条规则。不回显值的其余部分。

    ``SHARED_OBJECT_VARIABLES`` 里的变量不查名字（理由见那个常量），别的检查照旧。
    """
    hits: list[str] = []
    for name, value in sorted(filled(values).items()):
        if name not in SHARED_OBJECT_VARIABLES:
            hits.extend(_frozen_name_hits(name, value))
    prefix = values.get("SCL_PREFIX", "")
    if is_filled(prefix) and FROZEN_GUARD.coa_prefix_frozen(prefix, FROZEN):
        hits.append(f"SCL_PREFIX 是 {prefix}：这个前缀是冻结的，不论环境名")
    if "LPCOA_LAUNCHPAD_ENV" in values:
        env = values["LPCOA_LAUNCHPAD_ENV"]
        if env.lower() in FROZEN_LAUNCHPAD_ENVS:
            hits.append(f"LPCOA_LAUNCHPAD_ENV 是 {env or '空'}：这是冻结的 Launchpad 环境名")
    return hits


def frozen_sources() -> str:
    """读了哪两份名单，一句话：给人看的，核对操作者自己的名单确实读到了。"""
    if FROZEN.operator_file is None:
        return "冻结的名字来自仓库里的名单；没有操作者自己的名单"
    added = (len(FROZEN.names) + len(FROZEN.substrings) + len(FROZEN.value_sha256)
             + len(FROZEN.coa_prefixes) + len(FROZEN.launchpad_env_names) + len(FROZEN.launchpad_stack_names)
             + len(FROZEN.launchpad_gateway_names) - _REPOSITORY_COUNT)
    return f"冻结的名字来自仓库里的名单和操作者自己的名单 {FROZEN.operator_file}（它加了 {added} 项）"


@dataclass(frozen=True)
class Names:
    """由变量推出来的名字。只在对应的变量已填时才有意义。"""

    values: dict[str, str]

    def get(self, name: str) -> str:
        return self.values.get(name, "")

    @property
    def region(self) -> str:
        return self.get("LPCOA_REGION")

    @property
    def addresses_stack(self) -> str:
        return f"{self.get('LPCOA_INTEGRATION_PREFIX')}addresses"

    @property
    def buildhost_stack(self) -> str:
        return f"{self.get('LPCOA_INTEGRATION_PREFIX')}buildhost"

    @property
    def vpc_stack(self) -> str:
        """环境的 VPC 所在的栈（``platform/network/network.yaml``）。只有我们建 VPC 时才有这个栈。"""
        return f"{self.get('LPCOA_INTEGRATION_PREFIX')}vpc"

    def artifact_bucket(self, account: str) -> str:
        """构建主机栈的制品桶（``platform/buildhost/buildhost.yaml`` 起的名字）。两台主机的代码都从它的 ``bundles/`` 取。"""
        return f"{self.get('LPCOA_INTEGRATION_PREFIX')}artifacts-{account}-{self.region}"

    @property
    def coa(self) -> str:
        """``<前缀>-<环境>``：COA 的栈名和多数物理名的开头。"""
        return f"{self.get('SCL_PREFIX')}-{self.get('LPCOA_COA_ENV')}"

    def coa_stack(self, name: str) -> str:
        return f"{self.coa}-{name}"

    @property
    def coa_runtime_prefix(self) -> str:
        return f"{self.coa}_".replace("-", "_")

    @property
    def coa_config_parameter(self) -> str:
        return f"/{self.get('SCL_PREFIX')}/config"

    @property
    def expected_service_runtime_name(self) -> str:
        return f"{self.coa}-mcp-svc-{self.get('LPCOA_IDENTITY_NAME')}".replace("-", "_")

    @property
    def service_secret(self) -> str:
        return f"{self.coa}-idp/service/{self.get('LPCOA_IDENTITY_NAME')}"

    @property
    def service_parameter_path(self) -> str:
        return f"/{self.get('SCL_PREFIX')}/mcp/service/{self.get('LPCOA_IDENTITY_NAME')}"

    @property
    def service_alarm_prefix(self) -> str:
        return f"{self.coa}-mcp-svc-{self.get('LPCOA_IDENTITY_NAME')}-"

    @property
    def service_output(self) -> str:
        identity = self.get("LPCOA_IDENTITY_NAME")
        return f"Service{identity[:1].upper()}{identity[1:]}RuntimeArn"

    @property
    def rate_table(self) -> str:
        return f"{self.coa}-mcp-service-calls"

    @property
    def service_runtime_id(self) -> str:
        match = _RUNTIME_ARN.fullmatch(self.get("LPCOA_SERVICE_RUNTIME_ARN"))
        return f"{match['name']}-{match['suffix']}" if match else ""

    @property
    def lp_env(self) -> str:
        return self.get("LPCOA_LAUNCHPAD_ENV")

    def lp_stack(self, base: str) -> str:
        return f"{base}-{self.lp_env}"

    @property
    def host_state_stack(self) -> str:
        """主机的状态栈（数据卷和权限边界策略）：deploy_cn.py 先建它，主机栈删了它还在。"""
        return self.lp_stack("launchpad-cn-host-state")

    @property
    def launchpad_stacks(self) -> list[str]:
        return [
            self.host_state_stack,
            self.get("LPCOA_LAUNCHPAD_STACK_NAME"),
            self.lp_stack("launchpad-cn-console-nlb"),
            self.lp_stack("launchpad-base"),
            self.lp_stack("launchpad-memory-domain"),
            self.lp_stack("launchpad-memory"),
        ]

    @property
    def gateway_role_name(self) -> str:
        match = _ROLE_ARN.fullmatch(self.get("LPCOA_GATEWAY_ROLE_ARN"))
        return match["name"] if match else ""

    def account_ids(self) -> set[str]:
        """变量里出现过的账号 ID，只用来从输出里抹掉。"""
        return {account for value in self.values.values() for account in _ACCOUNT_IN_ARN.findall(value)}

    def is_new_environment(self, name: str) -> bool:
        """这个资源名按名字看属于这套环境吗（快照比对里用来区分“预期新增”）。"""
        integration, prefix, coa_env, lp_env = (
            self.get("LPCOA_INTEGRATION_PREFIX"), self.get("SCL_PREFIX"), self.get("LPCOA_COA_ENV"), self.lp_env,
        )  # fmt: skip
        if integration and name.startswith(integration):
            return True
        if prefix and coa_env:
            if name.startswith((f"{prefix}-{coa_env}-", f"{prefix}_{coa_env}_", f"/{prefix}/", f"{prefix}/")):
                return True
        if lp_env and name.startswith(("launchpad-", "lp-", "/launchpad/")):
            return name.endswith(f"-{lp_env}") or f"-{lp_env}-" in name or f"/{lp_env}/" in name
        return bool(lp_env) and eval_worker_runtime_pattern(lp_env).fullmatch(name) is not None


#: Launchpad 的评估 worker 是它自己建的系统 Agent：Agent 名是 ``launchpad-eval-worker-<环境名>``
#: （launchpad/backend/app/system_agents/presets.py，后缀由 core/naming.py 的 suffixed 加）。
EVAL_WORKER_BASE_NAME = "launchpad-eval-worker"
#: runtime 名里随机的那一段：6 位十六进制（launchpad/backend/app/services/agent_iam.py 的 RUNTIME_SUFFIX_HEX_LEN）。
RUNTIME_SUFFIX_HEX_LEN = 6


def eval_worker_runtime_pattern(lp_env: str) -> re.Pattern[str]:
    """这套环境的评估 worker 的 runtime 名，以及以它命名的工作负载身份：正好是这个形状，别的都不算。

    runtime 名不能带连字符，Launchpad 把 Agent 名里字母、数字、下划线之外的字符换成下划线、截到 40 个字符，
    再加 ``_<6 位十六进制>``（``agent_iam.runtime_name_base`` 和 ``runtime_name_pattern``）；平台给这个 runtime
    建的工作负载身份叫 ``<runtime 名>-<10 个字符>``。所以它既不以 ``launchpad-`` 开头，也没有 ``-<环境名>``，
    上面按连字符认名字的规则认不出它。

    只认整串相符的：默认环境的评估 worker 是 ``launchpad_eval_worker_<6 位>``，别的环境的是
    ``launchpad_eval_worker_<它的环境名>_<6 位>``，都以同一串开头，按开头认就会把它们当成这套环境的。
    """
    base = re.sub(r"[^A-Za-z0-9_]", "_", f"{EVAL_WORKER_BASE_NAME}-{lp_env}").strip("_")[:40]
    return re.compile(rf"{re.escape(base)}_[0-9a-f]{{{RUNTIME_SUFFIX_HEX_LEN}}}(-[A-Za-z0-9]{{10}})?")


def checkout_version(path: Path | None = None) -> str | None:
    """这份检出的 VERSION 的内容；读不了或不是 X.Y.Z 时返回 None。"""
    try:
        raw = (VERSION_FILE if path is None else path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw if _VERSION.fullmatch(raw) else None


def release_tag_problems(values: dict[str, str]) -> list[str]:
    """LPCOA_RELEASE_TAG 是不是这份检出的发布标签：v 加 X.Y.Z，并且等于 v 加 VERSION 的内容。

    预检和部署都从同一个提交的检出里跑，所以两者不一致只有两种情形：变量文件里填的是别的版本的标签，
    或者手里的检出不是要发布的那个版本。哪一种都不该往下走。
    """
    tag = values.get("LPCOA_RELEASE_TAG")
    if tag is None:
        return []
    if not _RELEASE_TAG.fullmatch(tag):
        return ["LPCOA_RELEASE_TAG 不是发布标签的写法：v 加 X.Y.Z（例如 v1.0.8），由 make release-tag 打出并打印"]
    version = checkout_version()
    if version is None:
        return [f"读不了这份检出的版本号（{VERSION_FILE}），没法核对 LPCOA_RELEASE_TAG 是不是它的标签"]
    if tag != f"v{version}":
        return [f"LPCOA_RELEASE_TAG 是 {tag}，这份检出的 VERSION 是 {version}（标签应当是 v{version}）："
                "变量文件填的是另一个版本，或者这份检出不是要发布的那个提交"]
    return []


def _shape(problems: list[str], values: dict[str, str], name: str, pattern: re.Pattern[str], what: str) -> None:
    value = values.get(name)
    if value is not None and not pattern.fullmatch(value):
        problems.append(f"{name} 不是{what}")


def network_problems(v: dict[str, str]) -> list[str]:
    """环境的网络是两种里的一种，不能混：VPC 不属于任何组件的（网络这一步记下的一组），
    或者数据服务的网络栈自己拥有 VPC 的已有环境（只有 ``SCL_VPC_CIDR``）。"""
    problems: list[str] = []
    _shape(problems, v, "SCL_VPC_ID", _VPC, "一个 VPC 的 ID（vpc-…）")
    _shape(problems, v, "LPCOA_GIVEN_VPC_ID", _VPC, "一个 VPC 的 ID（vpc-…）")
    for name in ("SCL_VPC_PUBLIC_SUBNET_IDS", "SCL_VPC_PRIVATE_SUBNET_IDS", "LPCOA_GIVEN_PUBLIC_SUBNET_IDS", "LPCOA_GIVEN_PRIVATE_SUBNET_IDS"):
        _shape(problems, v, name, _TWO_SUBNETS, "两个子网的 ID，逗号分隔（subnet-…,subnet-…）")
        if name in v and _TWO_SUBNETS.fullmatch(v[name]) and len(set(v[name].split(","))) != 2:
            problems.append(f"{name} 要是两个不同的子网")
    _shape(problems, v, "SCL_VPC_AZS", _TWO_ZONES, "两个可用区的名字，逗号分隔")
    if "SCL_VPC_AZS" in v and _TWO_ZONES.fullmatch(v["SCL_VPC_AZS"]) and len(set(v["SCL_VPC_AZS"].split(","))) != 2:
        problems.append("SCL_VPC_AZS 要是两个不同的可用区")
    _shape(problems, v, "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", _ROUTE_TABLES, "路由表的 ID，逗号分隔（rtb-…）")
    for name in ("SCL_EXECUTE_API_VPC_ENDPOINT_ID", "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID"):
        _shape(problems, v, name, _ENDPOINT, "接口端点的 ID（vpce-…）")
    _shape(problems, v, "LPCOA_S3_PREFIX_LIST_ID", _PREFIX_LIST, "前缀列表的 ID（pl-…）")
    if "SCL_VPC_ID" in v and "SCL_VPC_CIDR" in v:
        problems.append(
            "SCL_VPC_CIDR 和 SCL_VPC_ID 不能同时有：前一个只属于数据服务的网络栈自己拥有 VPC 的已有环境，"
            "后一个是 VPC 不属于任何组件的环境。两个都带着去部署，数据服务会拒绝"
        )
    if "SCL_VPC_ID" in v:
        absent = [name for name in NETWORK_REQUIRED if name not in v]
        if absent:
            problems.append(f"有 SCL_VPC_ID 而没有 {'、'.join(absent)}：网络这一步记下的值是一组，缺一项就是没记全")
    else:
        stray = sorted(name for name in v if name.startswith("SCL_VPC_") and name != "SCL_VPC_CIDR")
        if stray:
            problems.append(f"没有 SCL_VPC_ID 而有 {'、'.join(stray)}：网络这一步记下的值是一组")
    return problems


def static_problems(values: dict[str, str]) -> list[str]:
    """已填的变量里，形状不对或互相不一致的地方。没填的变量不在这里管。"""
    v = filled(values)
    names = Names(v)
    problems: list[str] = []

    _shape(problems, v, "LPCOA_REGION", _REGION, "中国区的区域（cn-…）；商业区不在本工具的范围里")
    _shape(problems, v, "LPCOA_INTEGRATION_PREFIX", _INTEGRATION_PREFIX, "lpcoa-<环境>- 这种整合层前缀")
    _shape(problems, v, "SCL_PREFIX", _COA_PREFIX, "COA 前缀（小写字母开头，2 到 16 个字母数字）")
    _shape(problems, v, "LPCOA_COA_ENV", _COA_ENV, "COA 环境名（小写字母开头，字母数字）")
    _shape(problems, v, "LPCOA_LAUNCHPAD_ENV", _LAUNCHPAD_ENV, "Launchpad 环境名（1 到 3 个小写字母或数字，第一个是字母）")
    _shape(problems, v, "LPCOA_IDENTITY_NAME", _IDENTITY, "服务身份名（小写字母开头，2 到 16 个字母数字）")
    problems.extend(release_tag_problems(v))
    _shape(problems, v, "SCL_EXPECT_COMMIT", _COMMIT, "完整的提交号（40 位小写十六进制）；分支名和标签会移动")
    _shape(problems, v, "LPCOA_SERVICE_PRINCIPAL", _UUID, "小写的 UUID")
    # 命名空间 ID 是小写的 UUID：接线工具和总验收都按这个形状拒绝（coa_wiring/guard.py 的 namespace_id.shape）。
    # 文字里带上接线工具那条检查的名字：两处是同一条规则，看到其中一个就知道另一个也会拒绝。
    for name, wiring_check in (("LPCOA_NAMESPACE_ID", "namespace_id.shape"), ("LPCOA_UNPINNED_NAMESPACE_ID", "unpinned_namespace_id.shape")):
        _shape(problems, v, name, _UUID, f"命名空间 ID（小写的 UUID；接线工具的 {wiring_check}）")
    if v.get("LPCOA_NAMESPACE_ID") and v.get("LPCOA_NAMESPACE_ID") == v.get("LPCOA_UNPINNED_NAMESPACE_ID"):
        problems.append("LPCOA_UNPINNED_NAMESPACE_ID 与 LPCOA_NAMESPACE_ID 相同：它要是另一个、没有开放给 Launchpad 的命名空间")
    for name in ("SCL_ENTRY_EIP_ALLOCATION_ID", "LPCOA_CONSOLE_EIP_ALLOCATION_ID", "LPCOA_HOST_EIP_ALLOCATION_ID"):
        _shape(problems, v, name, _ALLOCATION, "弹性 IP 的分配 ID（eipalloc-…）")
    _shape(problems, v, "LPCOA_CONSOLE_PASSWORD_PARAMETER", _PARAMETER_NAME, "不带斜杠的 SSM 参数名（只要名字，不要值）")
    # 主机角色得到的是 parameter/<名字> 这一个资源：带斜杠的路径、ARN、通配都不是它；长度与主机模板的参数相同。
    _shape(problems, v, MODEL_KEY_PARAMETER, _MODEL_KEY_PARAMETER_NAME, "不带斜杠的 SSM 参数名（只要名字，不要 ARN，不要值；最长 128 个字符）")
    if v.get(MODEL_KEY_PARAMETER) and v.get(MODEL_KEY_PARAMETER) == v.get("LPCOA_CONSOLE_PASSWORD_PARAMETER"):
        problems.append(f"{MODEL_KEY_PARAMETER} 不能和 LPCOA_CONSOLE_PASSWORD_PARAMETER 是同一个参数：内置管理员的密码不是模型网关的密钥")
    _shape(problems, v, "LPCOA_LAUNCHPAD_RELEASE_BUCKET", _BUCKET, "桶名")
    for name in ("LPCOA_CALLS_PER_MINUTE", "LPCOA_CALLS_PER_DAY"):
        _shape(problems, v, name, re.compile(r"[1-9]\d{0,6}"), "正整数")
    _shape(problems, v, "SCL_QUERY_TRACE_HISTORY", re.compile(r"true|false"), "true 或 false")
    _shape(problems, v, "SCL_DATA_RETENTION", re.compile(r"retain|ephemeral"), "retain 或 ephemeral")
    for name in ("SCL_ENTRY_CERTIFICATE_GENERATION", "SCL_ENTRY_CA_GENERATION", "SCL_ENTRY_CA_REPLACE_CONFIRM"):
        _shape(problems, v, name, _GENERATION, "代数的写法（1 到 32 个字符：字母或数字开头，后面是字母、数字、点、下划线、连字符，例如 2 或 2027-11）")
    confirmed = v.get("SCL_ENTRY_CA_REPLACE_CONFIRM")
    if confirmed is not None and confirmed != v.get("SCL_ENTRY_CA_GENERATION", FIRST_GENERATION):
        # 确认的必须是这次要部署的那一代；确认了别的一代，部署脚本照样拒绝，不如在这里就说清楚。
        problems.append(
            f"SCL_ENTRY_CA_REPLACE_CONFIRM 是 {confirmed}，要部署的 CA 代数（SCL_ENTRY_CA_GENERATION）是 "
            f"{v.get('SCL_ENTRY_CA_GENERATION', FIRST_GENERATION + '（没填）')}：确认的不是这一代"
        )

    if "LPCOA_INTEGRATION_PREFIX" in v and "LPCOA_COA_ENV" in v and v["LPCOA_INTEGRATION_PREFIX"] != f"lpcoa-{v['LPCOA_COA_ENV']}-":
        # 构建主机从栈名 lpcoa-<环境>-buildhost 的中间一段取 COA 的环境名（platform/buildhost/buildhost.py）。
        problems.append("LPCOA_INTEGRATION_PREFIX 不是 lpcoa-<LPCOA_COA_ENV>-：构建主机按栈名中间一段认 COA 的环境")
    if all(name in v for name in ("SCL_PREFIX", "LPCOA_COA_ENV", "LPCOA_REGION")):
        length = longest_bucket_name_length(v["SCL_PREFIX"], v["LPCOA_COA_ENV"], v["LPCOA_REGION"])
        if length > BUCKET_NAME_LIMIT:
            room = len(v["SCL_PREFIX"]) + len(v["LPCOA_COA_ENV"]) - (length - BUCKET_NAME_LIMIT)
            problems.append(
                f"SCL_PREFIX 和 LPCOA_COA_ENV 合起来有 {len(v['SCL_PREFIX']) + len(v['LPCOA_COA_ENV'])} 个字符，在 {v['LPCOA_REGION']} 最多 {room} 个："
                f"数据服务入口的站点桶叫 <前缀>-<环境>-entry-site-<账号>-<区域>，这样有 {length} 个字符，S3 的桶名最多 {BUCKET_NAME_LIMIT} 个。"
                "把前缀或环境名改短"
            )
    if all(name in v for name in ("LPCOA_IDP_DIRECTORY_FUNCTION", "SCL_PREFIX", "LPCOA_COA_ENV")):
        # 主机角色被允许调的就是这个名字的函数：填成管理函数（…-idp-init）或别的环境的，主机就能改账号，或者问错了地方。
        wanted = f"{v['SCL_PREFIX']}-{v['LPCOA_COA_ENV']}-idp-directory"
        if v["LPCOA_IDP_DIRECTORY_FUNCTION"] != wanted:
            problems.append(f"LPCOA_IDP_DIRECTORY_FUNCTION 不是这个环境的只读函数 {wanted}（identity 栈的输出 DirectoryFunctionName）")
    if v.get("LPCOA_LAUNCHPAD_ENV") in RESERVED_LAUNCHPAD_ENVS:
        problems.append("LPCOA_LAUNCHPAD_ENV 是保留名 kb")
    for name in ("SCL_VPC_CIDR", "SCL_VPC_CIDR_BLOCK"):
        if name in v:
            try:
                ipaddress.ip_network(v[name], strict=True)
            except ValueError:
                problems.append(f"{name} 不是网段")
    problems.extend(network_problems(v))

    # ---- 地址：三个地址各不相同；来源里的地址就是对应的地址 ----
    for name in ("SCL_ENTRY_IP_ADDRESS", "LPCOA_CONSOLE_IP_ADDRESS", "SCL_LAUNCHPAD_HOST_ADDRESS"):
        if name in v:
            try:
                ipaddress.IPv4Address(v[name])
            except ValueError:
                problems.append(f"{name} 不是 IPv4 地址")
    entry, console = v.get("SCL_ENTRY_IP_ADDRESS"), v.get("LPCOA_CONSOLE_IP_ADDRESS")
    if entry and console and entry == console:
        problems.append("入口和控制台是同一个地址：地址栈给的是两个")
    host = v.get("SCL_LAUNCHPAD_HOST_ADDRESS")
    if host and host in (entry, console):
        # 入口的地址不该出现在控制台的证书里；控制台的地址证书里本来就有。身份栈合成时同样拒绝。
        problems.append(
            "SCL_LAUNCHPAD_HOST_ADDRESS 是入口或控制台的地址：要填的是 Launchpad 主机自己的地址"
            "（地址栈的输出 HostIpAddress；地址栈没有主机的地址时是主机栈的输出 PublicIp）"
        )
    if v.get("SCL_ENTRY_EIP_ALLOCATION_ID") and v.get("SCL_ENTRY_EIP_ALLOCATION_ID") == v.get("LPCOA_CONSOLE_EIP_ALLOCATION_ID"):
        problems.append("入口和控制台是同一个分配 ID")
    host_allocation = v.get("LPCOA_HOST_EIP_ALLOCATION_ID")
    if host_allocation and host_allocation in (v.get("SCL_ENTRY_EIP_ALLOCATION_ID"), v.get("LPCOA_CONSOLE_EIP_ALLOCATION_ID")):
        problems.append("LPCOA_HOST_EIP_ALLOCATION_ID 是入口或控制台的分配 ID：要填的是地址栈的输出 HostAllocationId")
    if host_allocation and not host:
        # 两个值是 addresses.py vars 一起写出来的；只有分配 ID 的话，COA 部署时不知道主机的地址，数据页面全部 401。
        problems.append("LPCOA_HOST_EIP_ALLOCATION_ID 填了而 SCL_LAUNCHPAD_HOST_ADDRESS 没填：这两个值一起从 addresses.py vars 的输出抄")
    for origin, address in (("LPCOA_ENTRY_ORIGIN", entry), ("SCL_LAUNCHPAD_ORIGIN", console)):
        if origin not in v:
            continue
        match = ORIGIN.fullmatch(v[origin])
        if match is None:
            problems.append(f"{origin} 不是 https://<IPv4 地址>:<端口>")
        elif address and match["ip"] != address:
            problems.append(f"{origin} 里的地址与变量里对应的地址不同")

    # ---- Launchpad：名字都带环境后缀 ----
    env = v.get("LPCOA_LAUNCHPAD_ENV")
    if env:
        # 存控制台密码的参数：不带环境后缀的是默认部署的，接线工具（register-catalog）连云之前就拒绝。
        owned = (
            ("LPCOA_LAUNCHPAD_STACK_NAME", "主机栈名"),
            ("LPCOA_GATEWAY_NAME", "网关名"),
            ("LPCOA_CONSOLE_PASSWORD_PARAMETER", "存控制台密码的参数名"),
        )
        for name, what in owned:
            if name in v and not v[name].endswith(f"-{env}"):
                problems.append(f"{name}（{what}）不以 -{env} 结尾")
    if "LPCOA_GATEWAY_ROLE_ARN" in v:
        match = _ROLE_ARN.fullmatch(v["LPCOA_GATEWAY_ROLE_ARN"])
        if match is None:
            problems.append("LPCOA_GATEWAY_ROLE_ARN 不是一个 IAM 角色的 ARN")
        else:
            if match["partition"] != "aws-cn":
                problems.append("LPCOA_GATEWAY_ROLE_ARN 的分区不是 aws-cn")
            if env and not match["name"].endswith(f"-{env}"):
                problems.append(f"LPCOA_GATEWAY_ROLE_ARN 的角色名不以 -{env} 结尾")

    # ---- COA：密钥对象、专用 runtime ----
    if "SCL_LLM_API_KEY_SECRET_ARN" in v:
        match = _SECRET_ARN.fullmatch(v["SCL_LLM_API_KEY_SECRET_ARN"])
        if match is None:
            problems.append("SCL_LLM_API_KEY_SECRET_ARN 不是 Secrets Manager 密钥的 ARN")
        else:
            if match["partition"] != "aws-cn":
                problems.append("SCL_LLM_API_KEY_SECRET_ARN 的分区不是 aws-cn")
            if "LPCOA_REGION" in v and match["region"] != v["LPCOA_REGION"]:
                problems.append("SCL_LLM_API_KEY_SECRET_ARN 的区域不是 LPCOA_REGION")
    have_coa = "SCL_PREFIX" in v and "LPCOA_COA_ENV" in v and "LPCOA_IDENTITY_NAME" in v
    if have_coa and len(names.expected_service_runtime_name) > RUNTIME_NAME_LIMIT:
        problems.append(f"专用 runtime 名 {names.expected_service_runtime_name} 超过 {RUNTIME_NAME_LIMIT} 个字符")
    if have_coa and "LPCOA_SERVICE_RUNTIME_NAME" in v and v["LPCOA_SERVICE_RUNTIME_NAME"] != names.expected_service_runtime_name:
        problems.append(
            f"LPCOA_SERVICE_RUNTIME_NAME 不等于 <前缀>_<环境>_mcp_svc_<身份名>（{names.expected_service_runtime_name}）"
        )
    if "LPCOA_SERVICE_RUNTIME_ARN" in v:
        match = _RUNTIME_ARN.fullmatch(v["LPCOA_SERVICE_RUNTIME_ARN"])
        if match is None:
            problems.append("LPCOA_SERVICE_RUNTIME_ARN 不是 AgentCore runtime 的 ARN")
        else:
            if match["partition"] != "aws-cn":
                problems.append("LPCOA_SERVICE_RUNTIME_ARN 的分区不是 aws-cn")
            if "LPCOA_REGION" in v and match["region"] != v["LPCOA_REGION"]:
                problems.append("LPCOA_SERVICE_RUNTIME_ARN 的区域不是 LPCOA_REGION")
            if "LPCOA_SERVICE_RUNTIME_NAME" in v and match["name"] != v["LPCOA_SERVICE_RUNTIME_NAME"]:
                problems.append("LPCOA_SERVICE_RUNTIME_ARN 里的 runtime 名不是 LPCOA_SERVICE_RUNTIME_NAME")
    accounts = names.account_ids()
    if len(accounts) > 1:
        problems.append("变量里的 ARN 属于不止一个账号")

    problems.extend(_identity_provider_problems(v))
    problems.extend(_identity_problems(v))
    return problems


def _identity_provider_problems(v: dict[str, str]) -> list[str]:
    """``SCL_IDENTITY_PROVIDER``：这份预检只覆盖随产品部署的身份源；别的值在这里就说清楚，不让后面的检查一条条误报。"""
    provider = v.get("SCL_IDENTITY_PROVIDER")
    if provider is None or provider == "bundled":
        return []
    if provider == "external":
        return [
            "SCL_IDENTITY_PROVIDER 是 external：这份联合预检和部署手册（docs/deployment-guide/）的主流程只覆盖随产品"
            "部署的身份源，身份源服务、只读函数、服务身份和 Launchpad 登录接线的检查都是按它写的，对外部身份源会逐条误报。"
            "外部身份源的部署看 coa/docs/cn/interfaces/external-idp.md：COA 自己的预检（coa/scripts/preflight-deploy.sh）、"
            "coa/scripts/cn_deploy_config.py --check 和合成都有对应的分支"
        ]
    return ["SCL_IDENTITY_PROVIDER 只能是 bundled 或 external（不填就是 bundled）；写错的值不能悄悄当成默认值"]


def user_token_key(v: dict[str, str]) -> dict[str, str] | None:
    """服务身份里说“一个人的数据令牌由谁封给专用服务、那把钥叫什么”的两项（1.0.11 起；COA 的 mcp 栈照它建钥）。

    封的是控制台主机的角色（名字是 ``launchpad/infra/ec2/launchpad-cn-ec2.yaml`` 定的 ``launchpad-cn-ops-<区域>-<控制台环境名>``），
    钥的别名带控制台的环境名，主机角色的那条 ``kms:Encrypt`` 按这个别名限定。算不出来（缺网关角色、区域或控制台环境名）时是 ``None``。
    """
    match = _ROLE_ARN.fullmatch(v.get("LPCOA_GATEWAY_ROLE_ARN", ""))
    region, console = v.get("LPCOA_REGION"), v.get("LPCOA_LAUNCHPAD_ENV")
    if match is None or not region or not console:
        return None
    return {
        "userTokenSealerRoleArn": f"arn:{match['partition']}:iam::{match['account']}:role/launchpad-cn-ops-{region}-{console}",
        "userTokenKeyAlias": f"alias/launchpad-coa-user-token-{console}",
    }


def _identity_problems(v: dict[str, str]) -> list[str]:
    """``SCL_MCP_SERVICE_IDENTITIES`` 与其余变量逐项一致。"""
    if "SCL_MCP_SERVICE_IDENTITIES" not in v:
        return []
    what = "SCL_MCP_SERVICE_IDENTITIES"
    try:
        identities = json.loads(v[what])
    except ValueError:
        return [f"{what} 不是合法的 JSON"]
    if not isinstance(identities, list) or not all(isinstance(item, dict) for item in identities):
        return [f"{what} 不是 JSON 数组"]
    name = v.get("LPCOA_IDENTITY_NAME")
    matching = [item for item in identities if item.get("name") == name]
    if name and len(matching) != 1:
        return [f"{what} 里名为 {name} 的身份应当恰好一个，实际 {len(matching)} 个"]
    if not matching:
        return []
    item = matching[0]
    problems: list[str] = []
    for key, variable in (("principal", "LPCOA_SERVICE_PRINCIPAL"), ("callerRoleArn", "LPCOA_GATEWAY_ROLE_ARN")):
        if variable in v and item.get(key) != v[variable]:
            problems.append(f"{what} 的 {key} 不等于 {variable}")
    if "namespaces" in item:
        # 带着它 COA 合成时就会拒绝；在这里先说清楚。
        problems.append(
            f"{what} 里还有 namespaces：开放哪个数据域不是部署配置，把这一项去掉；数据域由 5p（coa-wiring set-namespaces）"
            "写进服务身份的控制项"
        )
    for key, variable in (("callsPerMinute", "LPCOA_CALLS_PER_MINUTE"), ("callsPerDay", "LPCOA_CALLS_PER_DAY")):
        if variable in v and str(item.get(key)) != v[variable]:
            problems.append(f"{what} 的 {key} 不等于 {variable}（不写就是代码默认值 120 / 10000）")
    wanted = user_token_key(v)
    if wanted is not None and any(item.get(key) != value for key, value in wanted.items()):
        # 1.0.11 起必须有：没有它 COA 不建那把钥，控制台封的是明文令牌，升级命令挂接那一步会停下。
        # 把改好的整行给出来：这是一行 JSON，手改容易错。
        fixed = json.dumps([{**entry, **wanted} if entry is item else entry for entry in identities], separators=(",", ":"))
        problems.append(
            f"{what} 里没有这套环境的 userTokenSealerRoleArn 和 userTokenKeyAlias，或者写的不是这套环境的（1.0.11 起："
            "一个人的数据令牌由控制台主机的角色用 COA 的一把钥加密，只有专用服务解得开；这两项说的是谁加密、钥叫什么）。"
            f"整项应当是：{what}='{fixed}'"
        )
    return problems


def require(values: dict[str, str]) -> Names:
    """拒绝名单和一致性都过了才返回；否则 ``Refused``。拒绝名单的命中排在最前。"""
    problems = frozen_hits(values) + static_problems(values)
    if problems:
        raise Refused(problems)
    return Names(filled(values))
