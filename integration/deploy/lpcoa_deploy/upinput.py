"""从零部署的输入：操作者只给十来项，其余的变量由这里推出来，或者由部署的各步产生。

输入文件的写法就是变量文件的写法（``名字='值'``，``lpcoa_preflight.envfile`` 认的那一种）。里面有两类名字：

- 变量清单里的同名项（``SCL_PREFIX``、``SCL_LLM_BASE_URL`` 这些）：原样成为部署变量。清单里有默认值或能
  推出来的项可以不写；想改默认值就写上。由部署的某一步产生的项（地址、服务主体等）不能写。
- ``UP_`` 开头的几项：只有从零部署用，不是部署变量（密钥对象的名字、模型名、操作者的出口地址）。

两样密钥（模型网关的密钥、内置管理员的密码）不在这里：这里只有存它们的对象的
**名字**。本工具只看这些对象在不在、类型对不对，不读、不打印、不生成它们的值。
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from lpcoa_preflight import envfile, guard

from .hostenv import InputError

DEFAULT_REGION = "cn-northwest-1"
PARTITION = "aws-cn"

# ---- 构建主机的常数（值是镜像指纹的一部分，各次部署之间不能变；出处有测试对着）-----------------
#: 构建主机上的文件服务：docker 网桥的地址，只有本机的构建容器够得着（platform/buildhost/README.md）。
FILE_SERVICE = "http://172.17.0.1:8765"
#: 构建主机上 docker 网桥的网段（platform/buildhost/buildhost.yaml 把它钉在这里）。VPC 的网段不能和它重叠：
#: 重叠的那一段从构建主机上够不着。文件服务的地址不在网桥上，单独在主机的一个接口上。
DOCKER_BRIDGE = ipaddress.ip_network("192.0.2.0/24")
#: 我们建的 VPC 的网段：两个可用区各一个公有、一个私有子网，各 /24。
VPC_PREFIXES = (16, 22)
#: 新建的 VPC 的网段要落在哪：RFC 1918 的三段和共享地址段（RFC 6598）。与 ``platform/network/network.py`` 的同名常量相同
VPC_RANGES = tuple(ipaddress.ip_network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))
#: 区内的镜像源（coa/docs/cn/interfaces/dev-setup.md §6.4）。
PYPI_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
MAVEN_MIRROR = "https://maven.aliyun.com/repository/public"
NGINX_IMAGE = "public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8"
#: 清单文件：三个构建输入的校验值和它们在制品桶 build-inputs/ 下的相对路径。
BUILD_INPUTS_SUMS = "platform/buildhost/host/build-inputs.sha256"
#: 相对路径的第一段 → 从哪里下载（platform/buildhost/README.md"放进制品桶"）。下载之后按清单校验。
BUILD_INPUT_SOURCES = {
    "spacy": "https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/",
    "ontop-5.5.0": "https://github.com/ontop/ontop/releases/download/ontop-5.5.0/",
    "torch": "https://download.pytorch.org/whl/cpu/",
}

# ---- 输入项 -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Key:
    name: str
    summary: str
    #: 不写时的值（给人看的写法）；``None`` 是必填。
    default: str | None = None


REQUIRED: tuple[Key, ...] = (
    Key("SCL_PREFIX", "COA 资源前缀：小写字母开头，2 到 16 个字母数字，例如 coa3。进了资源名，部署之后不能改"),
    Key("LPCOA_COA_ENV", "环境名：小写字母开头，例如 v3。进了资源名和登录的签发者地址，部署之后不能改"),
    Key("SCL_LLM_BASE_URL", "模型网关的地址（https://…/v1）"),
    Key("UP_LLM_API_KEY_SECRET", "存着模型网关密钥的 Secrets Manager 对象：名字或 ARN。由你先存好（见文件开头）"),
    Key("UP_MODEL_LLM", "COA 问数、生成 SQL、归纳本体用的模型：模型网关上的名字"),
    Key("UP_MODEL_EMBEDDING", "COA 的向量模型：模型网关上的名字。建成之后不要换"),
    Key("UP_OPERATOR_CIDR", "你自己的出口地址，写成 /32：只有它能访问控制台主机的应急直连入口"),
)

DEFAULTED: tuple[Key, ...] = (
    Key("LPCOA_REGION", "区域", DEFAULT_REGION),
    Key("LPCOA_LAUNCHPAD_ENV", "控制台的环境名：1 到 3 个小写字母或数字。环境名超过 3 个字符时必须另给（init 的 --launchpad-env）", "同 LPCOA_COA_ENV"),
    Key("SCL_IDP_ADMIN_USERNAME", "第一个管理员的登录名。部署之后不能改", "admin"),
    Key("LPCOA_VPC_CIDR", "新建的 VPC 的网段，/16 到 /22，在私有地址段里（10/8、172.16/12、192.168/16、100.64/10）；与账号里已有的 VPC 重叠时预检会停下。给了已有的 VPC 时不给", "10.1.0.0/16"),
    Key("LPCOA_CONSOLE_PASSWORD_PARAMETER", "存内置管理员密码的 SSM 参数名，必须以 -<控制台的环境名> 结尾", "launchpad-console-password-<控制台的环境名>"),
    Key("UP_MODEL_FAST", "COA 数据增强、检索重排用的模型（可以用便宜、快的）", "同 UP_MODEL_LLM"),
    Key("UP_MODEL_EMBEDDING_DIMENSIONS", "向量模型输出的维度。建成之后不要改", "1024"),
)

#: 控制台读模型网关密钥的参数：可以不给。不给时控制台读它自己的参数，由操作者照安装手册另存一份。
MODEL_KEY = Key(
    guard.MODEL_KEY_PARAMETER,
    "参数库里一个已有的 SecureString 参数的名字：里面存着模型网关的密钥（只要名字，不带斜杠；用账号默认的密钥加密）",
)

LATER: tuple[Key, ...] = (
    Key(
        "LPCOA_NAMESPACE_ID",
        "读数据的冒烟查的数据域的 ID：一个已经在控制台的数据域页面上开放给 Agent 的数据域。可以不给：接线不需要它，"
        "开放哪个数据域也不在这条命令里（新建数据域时“开放给 Agent”默认勾着）。不给时 up 不做读数据的冒烟",
    ),
    Key(
        "LPCOA_SMOKE_USER_LOGIN",
        "读数据的冒烟用的测试账户的登录名：身份源里的一个个人账户（不是内置管理员），登录过控制台、已被批准，在控制台里有“部署”这项权限（经控制台调工具要它，新批准的成员默认没有，由管理员在“用户”页给），并在上面那个数据域上有授权。"
        "不给时 up 只验“不带用户令牌被拒”，不验“带本人令牌读得到数据”",
    ),
    Key("LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "存着这个测试账户密码的 SSM 参数名（SecureString，由你先存好；只要名字）。和上一项要么都给，要么都不给"),
)
#: 装进已有的 VPC：这四项要么都给，要么都不给。要求见部署手册“网络：新建还是用已有的 VPC”。
GIVEN_VPC: tuple[Key, ...] = (
    Key("LPCOA_GIVEN_VPC_ID", "已有的 VPC 的 ID。给了它，就不新建 VPC，环境装进这个 VPC"),
    Key("LPCOA_GIVEN_PUBLIC_SUBNET_IDS", "它的两个公有子网，逗号分隔，在两个可用区。两个负载均衡和控制台主机放在第一个可用区的那个里"),
    Key("LPCOA_GIVEN_PRIVATE_SUBNET_IDS", "它的两个私有子网，逗号分隔，和公有子网在同样的两个可用区，各有一条经 NAT 出网的默认路由"),
    Key("LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID", "它里面开了私有 DNS 的 execute-api 接口端点的 ID"),
)
#: 只能和上面四项一起给：私有子网出网时的公网地址。默认路由指向 NAT 网关时工具读得出来，不用给。
GIVEN_VPC_EGRESS = Key("LPCOA_GIVEN_VPC_EGRESS_CIDR", "已有 VPC 的私有子网出网时的公网地址，写成 /32。默认路由指向 NAT 网关时不用给")
#: 读数据的冒烟里“带本人令牌”那一半要的两项：要么都给，要么都不给。
SMOKE_USER: tuple[str, str] = ("LPCOA_SMOKE_USER_LOGIN", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER")

UP_KEYS = frozenset(key.name for key in (*REQUIRED, *DEFAULTED, *LATER) if key.name.startswith("UP_"))
#: 网络这一步记下的一组（lpcoa_deploy/up.py 的 NETWORK_VARIABLES 是同一组，有测试）。
RECORDED_NETWORK = (*envfile.NETWORK_REQUIRED, "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", "LPCOA_IDP_EGRESS_CIDR")

#: 变量清单里不能由操作者给的项，和原因。
NOT_GIVEN: dict[str, str] = {
    **dict.fromkeys(("LPCOA_INTEGRATION_PREFIX", "LPCOA_SERVICE_RUNTIME_NAME", "LPCOA_GATEWAY_ROLE_ARN", "LPCOA_IDP_DIRECTORY_FUNCTION"), "由别的名字推出"),
    **dict.fromkeys(("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT"), "取自 --tag 和这份检出"),
    **dict.fromkeys(
        (
            "SCL_ENTRY_EIP_ALLOCATION_ID", "SCL_ENTRY_IP_ADDRESS", "SCL_LAUNCHPAD_ORIGIN", "SCL_LAUNCHPAD_HOST_ADDRESS",
            "LPCOA_CONSOLE_EIP_ALLOCATION_ID", "LPCOA_CONSOLE_IP_ADDRESS", "LPCOA_ENTRY_ORIGIN", "LPCOA_HOST_EIP_ALLOCATION_ID",
        ),
        "由地址栈产生",
    ),
    **dict.fromkeys(RECORDED_NETWORK, "由网络这一步产生"),
    "SCL_VPC_CIDR": "只属于数据服务的网络栈自己拥有 VPC 的已有环境；新建的 VPC 的网段是 LPCOA_VPC_CIDR",
    **dict.fromkeys(("LPCOA_SERVICE_PRINCIPAL", "SCL_MCP_SERVICE_IDENTITIES", "LPCOA_SERVICE_RUNTIME_ARN"), "由部署的某一步产生"),
    "SCL_LLM_API_KEY_SECRET_ARN": "由 UP_LLM_API_KEY_SECRET 查出",
    **dict.fromkeys(("SCL_IMAGE_SPACY_MODEL_URL", "SCL_IMAGE_ONTOP_BASE", "SCL_IMAGE_TORCH_FIND_LINKS"), "构建主机文件服务上的固定地址，值在仓库里"),
    "SCL_QUERY_TRACE_HISTORY": "固定是 true",
    "LPCOA_CONSOLE_ADMIN_USER": "固定是 local-admin",
    "SCL_IDENTITY_PROVIDER": "从零部署只覆盖随产品部署的身份源",
    **dict.fromkeys(
        ("SCL_ENTRY_CERTIFICATE_GENERATION", "SCL_ENTRY_CA_GENERATION", "SCL_ENTRY_CA_REPLACE_CONFIRM"),
        "第一次部署都是第 1 代；续期是建成之后的事",
    ),
}  # fmt: skip

_SECRET_NAME = re.compile(r"[A-Za-z0-9/_+=.@-]{1,512}")
_MODEL_NAME = re.compile(r"[^\s'\"<>]{1,200}")


#: 会原样进参数库（明文）、导出物、主机栈的参数和作业日志的地址：里面不能带凭证。
ADDRESSES_WITHOUT_CREDENTIALS = ("SCL_LLM_BASE_URL", "LPCOA_MODEL_BASE_URL")


def credential_in_address(value: str) -> list[str]:
    """地址里像是带着凭证的地方。``git@主机:路径`` 这种只有用户名的 SSH 写法不算。"""
    problems: list[str] = []
    if "://" in value:
        parts = urlsplit(value)
        if parts.password is not None or (parts.username is not None and parts.scheme in ("http", "https")):
            problems.append("里带着用户名或密码（@ 之前的那一段）：凭证不写在地址里，这个值会明文进参数库和日志")
        if parts.query or parts.fragment:
            problems.append("里带着查询串或片段（? 或 # 之后）：密钥不能当作地址的参数给，这个值会明文进参数库和日志")
    elif ":" in value.partition("@")[0]:
        problems.append("里 @ 之前带着密码：凭证不写在地址里")
    return problems


@dataclass(frozen=True)
class Settings:
    """读进来、查过写法的输入。``given`` 是变量清单里的项，``up`` 是 ``UP_`` 开头的项。"""

    given: dict[str, str]
    up: dict[str, str]

    @property
    def coa_prefix(self) -> str:
        return self.given["SCL_PREFIX"]

    @property
    def env(self) -> str:
        return self.given["LPCOA_COA_ENV"]

    @property
    def region(self) -> str:
        return self.given.get("LPCOA_REGION", DEFAULT_REGION)

    @property
    def launchpad_env(self) -> str:
        return self.given.get("LPCOA_LAUNCHPAD_ENV", self.env)

    @property
    def gives_a_vpc(self) -> bool:
        """装进已有的 VPC（四项都给了；只给一部分在读输入时就被拒）。"""
        return GIVEN_VPC[0].name in self.given

    @property
    def opens_a_namespace(self) -> bool:
        return "LPCOA_NAMESPACE_ID" in self.given

    @property
    def names_a_smoke_user(self) -> bool:
        """给了读数据冒烟用的测试账户（两项都给了；只给一项在读输入时就被拒）。"""
        return all(name in self.given for name in SMOKE_USER)

    @property
    def models(self) -> dict[str, Any]:
        """``cn_deploy_config.py --models`` 要的那份 JSON（键见 coa/docs/cn/interfaces/model-provider.md §4）。"""
        strong, fast = self.up["UP_MODEL_LLM"], self.up.get("UP_MODEL_FAST", self.up["UP_MODEL_LLM"])
        return {
            "bedrockLlmModelId": strong,
            "bedrockInductionLlmModelId": strong,
            "bedrockChatModelId": fast,
            "bedrockGroundingLlmModelId": fast,
            "bedrockEmbedModelId": self.up["UP_MODEL_EMBEDDING"],
            "bedrockEmbedDimensions": int(self.up.get("UP_MODEL_EMBEDDING_DIMENSIONS", "1024")),
        }


def _from(source: str) -> str:
    """“从 up.env 里”：文件名和中文之间各空一格；“从输入文件里”：中文的名字不空。"""
    return f"从{source}里" if re.fullmatch(r"[\u4e00-\u9fff]+", source) else f"从 {source} 里"


def parse(text: str, *, source: str = "输入文件") -> Settings:
    """输入文件 → ``Settings``。写法不对、缺项、有不该给的项，一次全部列出来（``guard.Refused``）。"""
    try:
        raw = envfile.parse(text, source=source)
    except envfile.EnvFileError as error:
        raise guard.Refused([str(error)]) from error
    values = envfile.filled(raw)
    problems: list[str] = []
    for name in sorted(raw):
        if name in NOT_GIVEN:
            problems.append(f"{name} 不用给：{NOT_GIVEN[name]}。{_from(source)}去掉这一行")
        elif name not in envfile.BY_NAME and name not in UP_KEYS:
            problems.append(
                f"{name} 不是输入项，也不在这一版的变量清单里。拼错了就改对；是这一版去掉了的输入项（用更新的标签续跑时会遇到），"
                f"先看这一版的升级清单和版本说明里说到它的那一条（有的值后面还要用，要先记下来），再{_from(source)}去掉这一行"
            )
    for key in REQUIRED:
        if key.name not in values:
            problems.append(f"缺 {key.name}：{key.summary}")
    up = {name: value for name, value in values.items() if name in UP_KEYS}
    given = {name: value for name, value in values.items() if name in envfile.BY_NAME and name not in NOT_GIVEN}

    secret = up.get("UP_LLM_API_KEY_SECRET")
    if secret is not None and not (
        guard._SECRET_ARN.fullmatch(secret) if secret.startswith("arn:") else _SECRET_NAME.fullmatch(secret)  # noqa: SLF001
    ):
        problems.append("UP_LLM_API_KEY_SECRET 不是 Secrets Manager 对象的名字或 ARN（这里只要名字，不是密钥本身）")
    for name in ("UP_MODEL_LLM", "UP_MODEL_EMBEDDING", "UP_MODEL_FAST"):
        if name in up and not _MODEL_NAME.fullmatch(up[name]):
            problems.append(f"{name} 不是一个模型名")
    if "UP_MODEL_EMBEDDING_DIMENSIONS" in up and not re.fullmatch(r"[1-9]\d{1,4}", up["UP_MODEL_EMBEDDING_DIMENSIONS"]):
        problems.append("UP_MODEL_EMBEDDING_DIMENSIONS 不是向量的维度（正整数）")
    if "UP_OPERATOR_CIDR" in up:
        try:
            ipaddress.IPv4Network(up["UP_OPERATOR_CIDR"], strict=True)
        except ValueError:
            problems.append("UP_OPERATOR_CIDR 不是 IPv4 网段（你的出口地址写成 203.0.113.7/32 这样）")
    for name in ADDRESSES_WITHOUT_CREDENTIALS:
        if name in given:
            problems += [f"{name} {problem}" for problem in credential_in_address(given[name])]
    problems += _network_input_problems(given)
    if len([name for name in SMOKE_USER if name in given]) == 1:
        problems.append(f"{SMOKE_USER[0]} 和 {SMOKE_USER[1]} 要么都给，要么都不给（读数据的冒烟以这个测试账户登录控制台取本人的令牌）")
    if given.get(SMOKE_USER[0]) in ("local-admin", given.get("LPCOA_CONSOLE_ADMIN_USER", "local-admin")):
        problems.append(f"{SMOKE_USER[0]} 不能是内置管理员：它不在身份源里，没有用户令牌，带着它的查数调用会被拒")
    if problems:
        raise guard.Refused(problems)
    return Settings(given=given, up=up)


def _network_input_problems(given: dict[str, str]) -> list[str]:
    """操作者关于网络的输入：要么什么都不给（建一个 VPC），要么给全一个已有的。写法由静态检查管，这里管“给没给全”和网段。"""
    problems: list[str] = []
    names = [key.name for key in GIVEN_VPC]
    present = [name for name in names if name in given]
    if present and len(present) != len(names):
        absent = "、".join(name for name in names if name not in given)
        problems.append(f"{'、'.join(names)} 要么都给，要么都不给（装进已有的 VPC 要这四项）。现在缺 {absent}")
    if GIVEN_VPC_EGRESS.name in given:
        if not present:
            problems.append(f"{GIVEN_VPC_EGRESS.name} 只在装进已有的 VPC 时给：新建的 VPC 的出网地址由工具读出来")
        elif not re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}/32", given[GIVEN_VPC_EGRESS.name]):
            problems.append(f"{GIVEN_VPC_EGRESS.name} 要写成一个地址加 /32（198.51.100.9/32 这样）")
    if "LPCOA_VPC_CIDR" in given:
        if present:
            problems.append("LPCOA_VPC_CIDR 是新建的 VPC 的网段：给了已有的 VPC 就不要给它")
        try:
            wanted = ipaddress.IPv4Network(given["LPCOA_VPC_CIDR"], strict=True)
        except ValueError:
            problems.append("LPCOA_VPC_CIDR 不是 IPv4 网段（10.1.0.0/16 这样，写网段的起始地址）")
        else:
            if not VPC_PREFIXES[0] <= wanted.prefixlen <= VPC_PREFIXES[1]:
                problems.append(f"LPCOA_VPC_CIDR 要在 /{VPC_PREFIXES[0]} 到 /{VPC_PREFIXES[1]} 之间：里面要放四个 /24 的子网")
            if not any(wanted.subnet_of(block) for block in VPC_RANGES):
                problems.append(f"LPCOA_VPC_CIDR（{wanted}）要在 {'、'.join(str(block) for block in VPC_RANGES)} 之内：VPC 用私有地址段")
            if wanted.overlaps(DOCKER_BRIDGE):
                problems.append(
                    f"LPCOA_VPC_CIDR（{wanted}）和 {DOCKER_BRIDGE} 重叠：那是构建主机上 docker 网桥的网段，VPC 里落在这一段的地址从构建主机上够不着"
                )
    problems += guard.network_problems(given)
    return problems


def load(path: Path) -> Settings:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise guard.Refused([f"读不了输入文件 {path}：{error.strerror or error}。先用 lpcoa-deploy init 生成一份"]) from error
    return parse(text, source=path.name)


# ---- 推导 -------------------------------------------------------------------------------


def build_inputs(repo: Path) -> list[tuple[str, str, str]]:
    """这个版本的构建输入：（制品桶 build-inputs/ 下的相对路径，SHA-256，下载地址）。取自检出里的清单文件。"""
    rows: list[tuple[str, str, str]] = []
    try:
        lines = (repo / BUILD_INPUTS_SUMS).read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise InputError(f"读不了构建输入的清单 {BUILD_INPUTS_SUMS}：{error.strerror or error}") from error
    for line in lines:
        if not line.strip():
            continue
        digest, _, relative = line.partition("  ")
        folder, _, name = relative.partition("/")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not name or folder not in BUILD_INPUT_SOURCES:
            raise InputError(
                f"{BUILD_INPUTS_SUMS} 里有本工具不认识的一行：{line!r}。这个版本的构建输入变了，"
                "lpcoa_deploy/upinput.py 的 BUILD_INPUT_SOURCES 要跟着加上它的下载地址"
            )
        rows.append((relative, digest, BUILD_INPUT_SOURCES[folder] + quote(name)))
    return rows


def image_variables(repo: Path) -> dict[str, str]:
    """八个构建变量。前三个指向构建主机的文件服务，带着清单里的校验值。"""
    by_folder = {relative.partition("/")[0]: (relative, digest) for relative, digest, _ in build_inputs(repo)}
    missing = sorted({"spacy", "torch"} - set(by_folder))
    if missing:
        raise InputError(f"{BUILD_INPUTS_SUMS} 里没有 {'、'.join(missing)} 的那一行")

    def served(folder: str) -> str:
        relative, digest = by_folder[folder]
        return f"{FILE_SERVICE}/{quote(relative)}#sha256={digest}"

    return {
        "SCL_IMAGE_SPACY_MODEL_URL": served("spacy"),
        "SCL_IMAGE_ONTOP_BASE": FILE_SERVICE,
        "SCL_IMAGE_TORCH_FIND_LINKS": served("torch"),
        "SCL_IMAGE_PIP_INDEX_URL": PYPI_MIRROR,
        "SCL_IMAGE_TORCH_INDEX_URL": PYPI_MIRROR,
        "SCL_BUNDLING_PIP_INDEX_URL": PYPI_MIRROR,
        "SCL_IMAGE_MAVEN_BASE": MAVEN_MIRROR,
        "SCL_IMAGE_NGINX_IMAGE": NGINX_IMAGE,
    }


def seed(settings: Settings, *, repo: Path, tag: str | None, commit: str | None, account: str | None) -> dict[str, str]:
    """不靠部署的任何一步就能定下来的变量：输入里给的、默认值、由名字推出的、仓库里的常数。

    ``account`` 是 ``None`` 时（``--plan``：不连云）不含要账号 ID 才写得出的两项。``tag`` 是 ``None`` 时
    （``init``：还没有说要部署哪个标签）不含标签和提交那两项。
    """
    prefix, env, region, console = settings.coa_prefix, settings.env, settings.region, settings.launchpad_env
    identity = settings.given.get("LPCOA_IDENTITY_NAME", "launchpad")
    values = {
        "LPCOA_REGION": region,
        "LPCOA_INTEGRATION_PREFIX": f"lpcoa-{env}-",
        "LPCOA_LAUNCHPAD_ENV": console,
        **({"LPCOA_RELEASE_TAG": tag, "SCL_EXPECT_COMMIT": commit} if tag is not None and commit is not None else {}),
        # 新建的 VPC 的网段；给了已有的 VPC 时没有这一项。SCL_VPC_CIDR 不在这里：它会被原样转发给数据服务，
        # 只属于数据服务的网络栈自己拥有 VPC 的已有环境。
        **({} if settings.gives_a_vpc else {"LPCOA_VPC_CIDR": "10.1.0.0/16"}),
        "SCL_IDP_ADMIN_USERNAME": "admin",
        "SCL_DATA_RETENTION": "retain",
        "SCL_QUERY_TRACE_HISTORY": "true",
        **image_variables(repo),
        "LPCOA_LAUNCHPAD_STACK_NAME": f"launchpad-cn-ec2-{console}",
        "LPCOA_GATEWAY_NAME": f"launchpad-gw-{console}",
        "LPCOA_CONSOLE_PASSWORD_PARAMETER": f"launchpad-console-password-{console}",
        "LPCOA_IDP_DIRECTORY_FUNCTION": f"{prefix}-{env}-idp-directory",
        "LPCOA_TARGET_NAME": "coa",
        "LPCOA_IDENTITY_NAME": identity,
        "LPCOA_CALLS_PER_MINUTE": "300",
        "LPCOA_CALLS_PER_DAY": "50000",
        "LPCOA_SERVICE_RUNTIME_NAME": f"{prefix}_{env}_mcp_svc_{identity}",
        "LPCOA_CONSOLE_WORKSPACE_ID": "default",
        "LPCOA_CONSOLE_ADMIN_USER": "local-admin",
    }
    if account is not None:
        # 桶名和构建主机的制品桶同一个形状（lpcoa-<环境>-artifacts-<账号>-<区域>）；网关角色的名字是
        # launchpad/infra/stacks/base_stack.py 定的，Launchpad 建好之后 post 4b 拿它和栈的输出逐字比。
        values["LPCOA_LAUNCHPAD_RELEASE_BUCKET"] = f"lpcoa-{env}-release-{account}-{region}"
        values["LPCOA_GATEWAY_ROLE_ARN"] = f"arn:{PARTITION}:iam::{account}:role/launchpad-gateway-role-{region}-{console}"
    values.update(settings.given)
    return values


def service_identities(values: dict[str, str]) -> str:
    """``SCL_MCP_SERVICE_IDENTITIES``：一行 JSON。里面没有数据域（它在服务身份的控制项里），所以从此不再变。"""
    identity = {
        "name": values["LPCOA_IDENTITY_NAME"],
        "principal": values["LPCOA_SERVICE_PRINCIPAL"],
        "callerRoleArn": values["LPCOA_GATEWAY_ROLE_ARN"],
        "callsPerMinute": int(values["LPCOA_CALLS_PER_MINUTE"]),
        "callsPerDay": int(values["LPCOA_CALLS_PER_DAY"]),
        "defaultMaxResults": 25,
        "defaultIncludeProperties": False,
        # 一个人的数据令牌封给专用服务用的那把钥：谁加密、叫什么（mcp 栈照它建钥；1.0.11 起）
        **(guard.user_token_key(values) or {}),
    }
    return json.dumps([identity], separators=(",", ":"))


def launchpad_config(
    values: dict[str, str], settings: Settings, *, account: str, profile: str | None, engine: str, host_rebuild: bool = False
) -> dict[str, Any]:
    """``deploy_cn.py`` 的配置（键照 launchpad/config/deploy-cn.example.json）。里面只有名字，没有任何密钥。"""
    coa = f"{values['SCL_PREFIX']}-{values['LPCOA_COA_ENV']}"
    config: dict[str, Any] = {
        "account_id": account,
        "region": values["LPCOA_REGION"],
        "stack_name": values["LPCOA_LAUNCHPAD_STACK_NAME"],
        "environment": values["LPCOA_LAUNCHPAD_ENV"],
        "console_entry": "public_nlb",
        "console_address": {"allocation_id": values["LPCOA_CONSOLE_EIP_ALLOCATION_ID"], "ip_address": values["LPCOA_CONSOLE_IP_ADDRESS"]},
        "host_address": {"allocation_id": values["LPCOA_HOST_EIP_ALLOCATION_ID"], "ip_address": values["SCL_LAUNCHPAD_HOST_ADDRESS"]},
        "release_bucket": values["LPCOA_LAUNCHPAD_RELEASE_BUCKET"],
        "engine_artifact": engine,
        "parameters": {
            # 主机的代码：构建主机栈的制品桶里、按提交号命名的代码包（send-bundle 一步放进去的那一个）
            "CodeBucket": guard.Names(values).artifact_bucket(account),
            "GitCommit": values["SCL_EXPECT_COMMIT"],
            "ConsolePasswordParameter": values["LPCOA_CONSOLE_PASSWORD_PARAMETER"],
            "AllowedCidr": settings.up["UP_OPERATOR_CIDR"],
            "InstanceType": "m7g.large",
            "ConsoleTlsSecretName": f"{coa}-entry/launchpad-tls",
            "UnifiedSignInSecretName": f"{coa}-idp/login/launchpad-web",
            "EntryCaCertificateParameter": f"/{values['SCL_PREFIX']}/{values['LPCOA_COA_ENV']}/entry/ca-certificate",
            "IdentityDirectoryFunctionName": values["LPCOA_IDP_DIRECTORY_FUNCTION"],
            "CoaEntryOrigin": values["LPCOA_ENTRY_ORIGIN"],
            "IdentityProviderCidr": values["LPCOA_IDP_EGRESS_CIDR"],
            # 环境的 VPC：主机和两个负载均衡在第一个公有子网，策略拦截器在两个私有子网
            "VpcId": values["SCL_VPC_ID"],
            "PublicSubnetId": values["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")[0],
            "PrivateSubnetIds": values["SCL_VPC_PRIVATE_SUBNET_IDS"],
            "S3PrefixListId": values["LPCOA_S3_PREFIX_LIST_ID"],
            "ConsolePort": "8443",
            "TlsMode": "selfsigned",
        },
    }
    if guard.MODEL_KEY_PARAMETER in values:
        # 操作者自己的参数：主机角色只多读这一个。没给就没有这一项，配置里别的不变
        config["parameters"]["ModelKeyParameter"] = values[guard.MODEL_KEY_PARAMETER]
    if profile:
        config["profile"] = profile
    if host_rebuild:
        config["host_rebuild"] = True  # 在这套环境留下的数据卷上建一台新主机（deploy_cn.py 不默认认领已有的状态栈）
    return config


# ---- 两样密钥 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Secret:
    """操作者自己存的一个对象。``kind`` 是 ``secret``（Secrets Manager）或 ``parameter``（SSM 的 SecureString）。"""

    what: str
    kind: str
    name: str
    read_by: str
    #: 要用账号默认的密钥加密：读它的角色只有读这个参数的权限，没有任何 kms:Decrypt。
    default_key: bool = False

    @property
    def wanted(self) -> str:
        if self.kind == "secret":
            return f"Secrets Manager 的密钥对象，名字 {self.name}"
        if self.default_key:
            return f"SSM 参数，类型 SecureString，用账号默认的密钥 {DEFAULT_PARAMETER_KEY} 加密，名字 {self.name}"
        return f"SSM 参数，类型 SecureString，名字 {self.name}"


#: 参数库给 SecureString 用的账号默认密钥。用它加密的参数，有读参数的权限就读得出来。
DEFAULT_PARAMETER_KEY = "alias/aws/ssm"


def secrets(settings: Settings, values: dict[str, str]) -> tuple[Secret, ...]:
    given = values.get(guard.MODEL_KEY_PARAMETER)
    return (
        Secret("模型网关的密钥", "secret", settings.up["UP_LLM_API_KEY_SECRET"], "COA 的服务"),
        Secret("控制台内置管理员 local-admin 的密码", "parameter", values["LPCOA_CONSOLE_PASSWORD_PARAMETER"], "控制台主机，开机时"),
        *((Secret("控制台用的模型网关密钥", "parameter", given, "控制台主机，登记模型时", default_key=True),) if given else ()),
    )


SECRETS_HOW = (
    "两样都由管理员本人存，值不经过本工具；写入的命令在 docs/deployment-guide/install.md 的第 5 步。"
    "密码要随机生成、20 位以上"
)


# ---- 模板 -------------------------------------------------------------------------------

TEMPLATE_HEADER = """\
# 从零部署一套环境的输入。由 lpcoa-deploy init 生成；填好之后放在仓库之外，不进提交。
#
# 写法：名字='值'。不支持 export、双引号、$、反引号。<…> 是占位符，必填的项还是占位符时命令拒绝运行。
# 这里没有任何密钥的值，只有存它们的对象的名字。
#
# 两样密钥由你自己先存好（命令见 docs/deployment-guide/install.md 第 5 步）。本工具只看它们在不在、类型对不对：
#   1. 模型网关的密钥    Secrets Manager 的密钥对象，名字填在下面的 UP_LLM_API_KEY_SECRET
#   2. 内置管理员的密码  SSM 参数，SecureString，名字 {password}（随机生成，20 位以上）
#
# 代码不用另外准备：这条命令把你这份检出里的发布标签打成代码包放进这套环境的制品桶，两台主机都从桶里取。
"""


#: 控制台读模型网关密钥的参数那一项的标题。
MODEL_KEY_HEADING = (
    "# ==== 模型网关的密钥：控制台读一个已有的参数（不填就照安装手册第 5 步为这套环境另存一份）====\n"
    "# 模型网关不属于任何一个环境。参数库里已经有一个存着它密钥的参数时（比如另一套环境在用的那一个），把名字填在\n"
    "# 这里，就不用再存一份。部署只给控制台主机的角色读这一个参数的权限，不改它、不删它，卸载这套环境也不删它。\n"
    "# 命令在建任何东西之前只读核对它存在、是 SecureString、用的是账号默认的密钥；它的值本工具从不读。\n"
)

#: 装进已有的 VPC 那一组的标题。
GIVEN_VPC_HEADING = (
    "# ==== 网络：装进已有的 VPC（不填就新建一个 VPC，网段是上面的 LPCOA_VPC_CIDR）====\n"
    "# 前四项要么都填，要么都不填。对这个 VPC 的要求见 docs/deployment-guide/faq.md 的“装进已有的 VPC 要满足什么”：\n"
    "# 两个可用区各一个公有子网和一个经 NAT 出网的私有子网，DNS 两项都开，一个开了私有 DNS 的 execute-api 接口端点。\n"
    "# 命令在建任何东西之前只读核对这些；它不改这个 VPC 的子网、路由、网关和端点，卸载时也不删它们。\n"
)

#: 模板末尾那一组的标题。这三项只为读数据的冒烟；接线不等它们。
LATER_HEADING = (
    "# ==== 部署之后才有：只为读数据的冒烟，可以一直不填 ====\n"
    "# 接线（建网关目标、通道冒烟、登记工具目录）在第一次运行里就做完，不等这三项。要做读数据的冒烟：控制台里有了\n"
    "# 开放给 Agent 的数据域和一个有授权的测试账户之后填上，在第一次升级之前再跑同一条 up，它只补冒烟的那两步。\n"
)


def render_template(coa_prefix: str | None = None, env: str | None = None, launchpad_env: str | None = None) -> str:
    """带注释的最小模板。给了前缀和环境名就填上，并把存密码的参数的默认名字写成确定的。

    ``launchpad_env`` 是另给控制台的环境名（环境名超过 3 个字符时）。名字的写法不在这里查：``init`` 先过
    和 ``up`` 相同的那一条校验，过了才生成。
    """
    console = launchpad_env or env
    suffix = console or "<控制台的环境名>"
    filled = {"SCL_PREFIX": coa_prefix, "LPCOA_COA_ENV": env}
    lines = [TEMPLATE_HEADER.format(password=f"launchpad-console-password-{suffix}")]
    lines.append("# ==== 必填 ====\n")
    for key in REQUIRED:
        lines.append(f"# {key.summary}")
        lines.append(f"{key.name}='{filled.get(key.name) or '<' + key.name + '>'}'\n")
    lines.append("# ==== 有默认值：要改才去掉行首的 # ====\n")
    for key in DEFAULTED:
        default = (key.default or "").replace("<控制台的环境名>", suffix)
        lines.append(f"# {key.summary}。不写就是：{default}")
        if key.name == "LPCOA_LAUNCHPAD_ENV" and launchpad_env and launchpad_env != env:
            lines.append(f"{key.name}='{launchpad_env}'\n")  # 另给了控制台的环境名：这一行是生效的，不能再注释掉
        else:
            lines.append(f"#{key.name}='{default if '同 ' not in default else '<' + key.name + '>'}'\n")
    lines.append(MODEL_KEY_HEADING)
    lines.append(f"# {MODEL_KEY.summary}")
    lines.append(f"#{MODEL_KEY.name}='<{MODEL_KEY.name}>'\n")
    lines.append(GIVEN_VPC_HEADING)
    for key in (*GIVEN_VPC, GIVEN_VPC_EGRESS):
        lines.append(f"# {key.summary}")
        lines.append(f"#{key.name}='<{key.name}>'\n")
    lines.append(LATER_HEADING)
    for key in LATER:
        lines.append(f"# {key.summary}")
        lines.append(f"#{key.name}='<{key.name}>'\n")
    lines.append("# 变量清单里别的有默认值的项（限额、栈名、镜像源、验收用的几项）也可以写在这里，见 integration/deploy/lpcoa-deploy.md。")
    return "\n".join(lines) + "\n"
