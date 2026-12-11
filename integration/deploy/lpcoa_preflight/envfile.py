"""变量文件：一份文件钉住一套环境的全部标识。

格式是 shell 能直接 ``source`` 的一个子集，这样手册里的命令可以原样引用 ``$变量名``：

    名字=值            值里只有字母、数字和 ``_ . / : @ % + , -``
    名字='值'          单引号里可以有空格、双引号、方括号、花括号（JSON 就这样写）

别的写法一律拒绝：``export``、双引号、``$``、反引号、反斜杠、分号、续行。所以这份文件被 ``source`` 时
不会执行任何东西，本工具读到的值与 shell 读到的逐字相同。

没有默认值。模板（env.example.env）里每一项都是 ``<…>`` 占位符；一个步骤要用的变量还留着占位符或是空的，
这个步骤就拒绝运行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path


class EnvFileError(Exception):
    """变量文件读不了，或某一行不是允许的写法。"""


@dataclass(frozen=True)
class Variable:
    name: str
    #: 哪一步产生这个值（步骤编号，或 "环境所有者"、"部署前定" 这类来源）。
    produced_by: str
    #: 哪些步骤使用它；这些步骤运行前它必须已填。
    used_by: tuple[str, ...]
    summary: str
    optional: bool = False
    group: str = ""


# 步骤编号见 steps.py。
_ALL = ("p", "1", "1n", "2", "3", "4a", "4b", "5b", "5c", "5d", "5e", "5p", "5j", "5l", "5m", "5n", "6")
_COA_DEPLOY = ("3", "4a", "5c")
_WIRING = ("5p", "5j", "5l", "5m", "5n")

_ADDRESSES = ("1", "3", "4a", "4b", "5c")
#: 用到环境的 VPC 的步骤：构建主机、数据服务的三次部署、控制台。
_NETWORK = ("1n", "2", "3", "4a", "4b", "5c")

def _group(title: str, *variables: Variable) -> tuple[Variable, ...]:
    return tuple(replace(variable, group=title) for variable in variables)


VARIABLES: tuple[Variable, ...] = (
    _group(
        "整体：这五个决定这套环境的每一个名字，所有步骤都要",
        Variable("LPCOA_REGION", "部署前定", _ALL, "区域（例如 cn-northwest-1）"),
        Variable("LPCOA_INTEGRATION_PREFIX", "部署前定", _ALL, "整合层前缀（例如 lpcoa-v3-）"),
        Variable("SCL_PREFIX", "部署前定", _ALL, "COA 资源前缀（例如 coa3）"),
        Variable("LPCOA_COA_ENV", "部署前定", _ALL, "COA 环境名（例如 v3）"),
        Variable("LPCOA_LAUNCHPAD_ENV", "部署前定", _ALL, "Launchpad 环境名（例如 v3）"),
    )
    + _group(
        "发布的版本",
        Variable("LPCOA_RELEASE_TAG", "P1", ("3", "4a", "4b", "5c"), "发布标签：v 加仓库根目录 VERSION 的内容（例如 v1.0.8），不移动"),
        Variable("SCL_EXPECT_COMMIT", "P1", _COA_DEPLOY, "标签指向的完整提交号（40 位十六进制）"),
    )
    + _group(
        "地址栈（步骤 1 产生；platform/addresses/addresses.py vars 写出的就是这八个名字）",
        Variable("SCL_ENTRY_EIP_ALLOCATION_ID", "1", _ADDRESSES, "COA 入口地址的分配 ID"),
        Variable("SCL_ENTRY_IP_ADDRESS", "1", _ADDRESSES, "COA 入口地址"),
        Variable("SCL_LAUNCHPAD_ORIGIN", "1", _ADDRESSES + ("6",), "Launchpad 控制台的来源 https://<地址>:<端口>"),
        Variable(
            "SCL_LAUNCHPAD_HOST_ADDRESS",
            "1",
            _ADDRESSES,
            "Launchpad 主机自己的地址：地址栈的输出 HostIpAddress，所以 COA 第一次阶段一就带着它，主机建好之后不用为它重做阶段一。COA 入口只接受从这个地址来的、控制台后端替用户带的令牌（别处来的一律 401），把它当作“控制台所有用户共用的来源”给总量一半的连接数（数据页面的请求都经主机转发），控制台那张证书的备用名里也有它；Launchpad 配置的 host_address.ip_address 是同一个值。每次 COA 部署都要带着它。只要地址栈有主机的地址，预检就要求这一项与栈的输出相同，所以从零部署的环境不能不填。写成可选是因为地址栈没有主机的地址时，主机栈自己持有地址，这一项是主机栈的输出 PublicIp（主机建好之后才有；删主机栈或换地址之前，先去掉这一行并重做一次 COA 阶段一，再放地址）",
            optional=True,
        ),
        Variable("LPCOA_CONSOLE_EIP_ALLOCATION_ID", "1", _ADDRESSES, "Launchpad 控制台地址的分配 ID"),
        Variable("LPCOA_CONSOLE_IP_ADDRESS", "1", _ADDRESSES, "Launchpad 控制台地址"),
        Variable("LPCOA_ENTRY_ORIGIN", "1", _ADDRESSES + ("6",), "COA 入口的来源 https://<地址>:<端口>；4b 里原样填进 Launchpad 配置的 CoaEntryOrigin（控制台的数据页面经主机转发到这里）"),
        Variable(
            "LPCOA_HOST_EIP_ALLOCATION_ID",
            "1",
            ("1", "4b"),
            "Launchpad 主机地址的分配 ID：地址栈的输出 HostAllocationId，4b 里填进 Launchpad 配置的 host_address.allocation_id（主机栈把这个地址关联到实例上，自己不分配）。只要地址栈有主机的地址，预检就要求这一项与栈的输出相同。地址栈没有主机的地址时（主机栈自己持有地址）没有这一项，留空",
            optional=True,
        ),
    )
    + _group(
        "网络：操作者定的（都可以不给：不给就建一个 VPC，网段取 LPCOA_VPC_CIDR 的默认值）",
        Variable("LPCOA_VPC_CIDR", "部署前定", ("1n",), "我们建的 VPC 的网段，/16 到 /22，在私有地址段里（例如 10.1.0.0/16）。给了已有的 VPC 时不给", optional=True),
        Variable("LPCOA_GIVEN_VPC_ID", "环境所有者", ("1n",), "装进已有的 VPC：它的 ID。这一项和下面三项要么都给，要么都不给", optional=True),
        Variable("LPCOA_GIVEN_PUBLIC_SUBNET_IDS", "环境所有者", ("1n",), "已有 VPC 的两个公有子网，逗号分隔，在两个可用区", optional=True),
        Variable("LPCOA_GIVEN_PRIVATE_SUBNET_IDS", "环境所有者", ("1n",), "已有 VPC 的两个私有子网，逗号分隔，和公有子网在同样的两个可用区，各有一条经 NAT 出网的默认路由", optional=True),
        Variable("LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID", "环境所有者", ("1n",), "已有 VPC 里开了私有 DNS 的 execute-api 接口端点的 ID", optional=True),
        Variable("LPCOA_GIVEN_VPC_EGRESS_CIDR", "环境所有者", ("1n",), "已有 VPC 的私有子网出网时的公网地址，写成 /32。默认路由指向 NAT 网关时不用给，工具读得出来", optional=True),
    )
    + _group(
        "网络：步骤 1n 记下的（platform/network/network.py 的 vars 和 given 写出的就是这几个名字）。"
        "数据服务的网络栈自己拥有 VPC 的已有环境没有这一组，只有 COA 一组里的 SCL_VPC_CIDR",
        Variable("SCL_VPC_ID", "1n", _NETWORK, "环境的 VPC。数据服务、构建主机、控制台主机都装在它里面", optional=True),
        Variable("SCL_VPC_CIDR_BLOCK", "1n", _NETWORK, "这个 VPC 的主网段", optional=True),
        Variable("SCL_VPC_AZS", "1n", _NETWORK, "两个可用区，逗号分隔", optional=True),
        Variable("SCL_VPC_PUBLIC_SUBNET_IDS", "1n", _NETWORK, "两个公有子网，逗号分隔，顺序同可用区。第一个放两个负载均衡和控制台主机", optional=True),
        Variable("SCL_VPC_PRIVATE_SUBNET_IDS", "1n", _NETWORK, "两个私有子网，逗号分隔，顺序同可用区。第一个放构建主机", optional=True),
        Variable("SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", "1n", _COA_DEPLOY, "私有子网的路由表，逗号分隔。只有我们建的 VPC 才有：给定的 VPC 我们不写它的路由表", optional=True),
        Variable("SCL_EXECUTE_API_VPC_ENDPOINT_ID", "1n", _NETWORK, "这个 VPC 里 execute-api 接口端点的 ID：数据接口只接受经它来的调用", optional=True),
        Variable("LPCOA_S3_PREFIX_LIST_ID", "1n", ("1n", "4b"), "这个区域 S3 的前缀列表（pl-…）：控制台的策略拦截器只许往它出站", optional=True),
    )
    + _group(
        "COA",
        Variable(
            "SCL_VPC_CIDR", "部署前定", _COA_DEPLOY,
            "只属于数据服务的网络栈自己拥有 VPC 的已有环境：那个 VPC 的网段，每次部署原样转发，变了就是替换 VPC。"
            "VPC 不属于任何组件的环境没有这一项",
            optional=True,
        ),
        Variable(
            "SCL_IDENTITY_PROVIDER",
            "环境所有者",
            _COA_DEPLOY,
            "用哪一个身份源：不填或 bundled 是随产品部署的那一个（Keycloak），这份清单和预检按它写。external 是别人运营的 OIDC 身份源：COA 的部署脚本认这个值（coa/docs/cn/interfaces/external-idp.md），但这份联合预检不覆盖那种部署，填了 external 会在第一步就拒绝并说明去哪里看。一个环境部署之后不能换",
            optional=True,
        ),
        Variable(
            "SCL_IDP_ADMIN_USERNAME",
            "环境所有者",
            _COA_DEPLOY + ("6",),
            "身份源第一个管理员的登录名（例如 admin；不是邮箱，3 到 32 位小写字母、数字、点、下划线、连字符）；部署之后不能改",
        ),
        Variable(
            "SCL_IDP_ADMIN_EMAIL",
            "环境所有者",
            _COA_DEPLOY + ("6",),
            "第一个管理员的邮箱；不填时账号的邮箱是 <登录名>@platform.invalid（一个收不到信的占位地址）",
            optional=True,
        ),
        Variable(
            "SCL_ENTRY_CERTIFICATE_GENERATION",
            "操作者",
            _COA_DEPLOY,
            "入口和控制台两张服务器证书的代数，一个自己起的短标记（不填就是 1）。证书有效 397 天、不会自动续期：到期前换一个值（比如 2，或者 2027-11），重做一次 COA 阶段一，两张证书就由原来的 CA 重签，用户不用重新导入任何东西；然后在 Launchpad 主机上跑一次更新取新证书。此后每次 COA 部署都要带着它",
            optional=True,
        ),
        Variable(
            "SCL_ENTRY_CA_GENERATION",
            "操作者",
            _COA_DEPLOY,
            "CA 的代数（不填就是 1）。平时不要动：给服务器证书续期用上一项，不用这一项。换一个值就是换 CA（有效十年）：所有人的浏览器要重新导入 CA 证书，拿着 CA 文件的 MCP 客户端和脚本要换文件，Launchpad 主机要手工写入新 CA 之后才能登录和转发数据页面。部署脚本默认拒绝，除非下一项写着同一个值。此后每次 COA 部署都要带着它，漏掉会被当成要换回 1，同样被拒绝",
            optional=True,
        ),
        Variable(
            "SCL_ENTRY_CA_REPLACE_CONFIRM",
            "操作者",
            _COA_DEPLOY,
            "确认换 CA：只在上一项换了值的那一次部署填，值与上一项相同。之后可以留着，也可以删掉",
            optional=True,
        ),
        Variable("SCL_LLM_BASE_URL", "环境所有者", _COA_DEPLOY, "模型网关地址"),
        Variable("SCL_LLM_API_KEY_SECRET_ARN", "P3", ("p",) + _COA_DEPLOY, "模型网关密钥对象的 ARN。模型网关不属于任何一个环境，所以可以是账号里已有的那个对象（名字带另一套环境的名字也行，只有这一项不查冻结的名字）；部署只给这套环境的角色读它的权限，不改它、不删它"),
        Variable("SCL_DATA_RETENTION", "部署前定", _COA_DEPLOY, "数据保留（例如 retain：删栈时保留数据并开删除保护；ephemeral 只给用完即弃的试验环境）"),
        Variable("SCL_QUERY_TRACE_HISTORY", "部署前定", ("4a", "5c"), "查询轨迹历史开关，每次阶段二都要带（例如 true）"),
    )
    + _group(
        "COA 的区内构建输入（每次部署都要带齐，漏一个镜像指纹就变）",
        Variable("SCL_IMAGE_PIP_INDEX_URL", "2", _COA_DEPLOY, "镜像构建用的 PyPI 镜像源"),
        Variable("SCL_IMAGE_NGINX_IMAGE", "2", _COA_DEPLOY, "nginx 基础镜像（带摘要）"),
        Variable("SCL_IMAGE_TORCH_FIND_LINKS", "2", _COA_DEPLOY, "PyTorch CPU 轮子的地址（构建主机的文件服务，带 sha256）"),
        Variable("SCL_IMAGE_TORCH_INDEX_URL", "2", _COA_DEPLOY, "PyTorch 的索引（通常同 PyPI 镜像源）"),
        Variable("SCL_IMAGE_SPACY_MODEL_URL", "2", _COA_DEPLOY, "spaCy 模型的地址（构建主机的文件服务，带 sha256）"),
        Variable("SCL_IMAGE_ONTOP_BASE", "2", _COA_DEPLOY, "Ontop 压缩包的地址（构建主机的文件服务）"),
        Variable("SCL_IMAGE_MAVEN_BASE", "2", _COA_DEPLOY, "Maven 镜像源"),
        Variable("SCL_BUNDLING_PIP_INDEX_URL", "2", _COA_DEPLOY, "合成时 Lambda 打包用的 PyPI 镜像源"),
    )
    + _group(
        "Launchpad",
        Variable("LPCOA_LAUNCHPAD_STACK_NAME", "部署前定", ("4b", "6"), "主机栈名（例如 launchpad-cn-ec2-v3）"),
        Variable("LPCOA_LAUNCHPAD_RELEASE_BUCKET", "P3", ("p", "4b"), "放模板的私有发布桶"),
        Variable("LPCOA_CONSOLE_PASSWORD_PARAMETER", "P3", ("p", "4b", "5m") + ("6",), "内置管理员密码所在的 SSM 参数名（只要名字）；名字要以 -<Launchpad 环境名> 结尾（例如 …-v3），否则接线工具在登记工具目录那一步拒绝"),
        Variable(
            "LPCOA_MODEL_KEY_PARAMETER", "环境所有者", ("p", "4b", "6"),
            "控制台读模型网关密钥的参数：参数库里一个已有的 SecureString 参数的名字（只要名字，不带斜杠；用账号默认的密钥加密）。"
            "模型网关不属于任何一个环境，可以几套环境共用这一个。给了它，控制台主机的角色只多读这一个参数，不改它、不删它；"
            "不给，控制台读它自己的 launchpad-<提供方名>-<环境名>-api-key，由你另存一份",
            optional=True,
        ),
        Variable("LPCOA_IDP_EGRESS_CIDR", "1n", ("4b",), "身份源出站地址：私有子网出网时的公网地址，已是 /32。网络这一步记下（我们建的 VPC 是 NAT 网关的地址）；数据服务的网络栈自己拥有 VPC 的已有环境里它是那个栈的输出 NatEgressCidr；Launchpad 入口放行它，登出通知才到得了（deploy_cn 的 parameters.IdentityProviderCidr）"),
        Variable("LPCOA_IDP_DIRECTORY_FUNCTION", "3", ("3", "4b"), "身份源的只读函数名：COA 身份栈 <前缀>-<环境>-identity 的输出 DirectoryFunctionName 原样填入（<前缀>-<环境>-idp-directory）。Launchpad 主机只被允许调这一个函数，用它得知一个人在身份源是否已被停用（deploy_cn 的 parameters.IdentityDirectoryFunctionName）；不是管理函数 …-idp-init"),
        Variable("LPCOA_GATEWAY_NAME", "部署前定", ("4b",) + _WIRING + ("6",), "网关名（例如 launchpad-gw-v3）"),
        Variable("LPCOA_GATEWAY_ROLE_ARN", "4b", ("4b", "5c", "5e") + _WIRING, "网关角色 ARN：launchpad-base-<env> 栈输出 GatewayRoleArn"),
    )
    + _group(
        "接入",
        Variable("LPCOA_TARGET_NAME", "部署前定", _WIRING + ("6",), "网关目标名（例如 coa）"),
        Variable("LPCOA_IDENTITY_NAME", "部署前定", ("5b", "5c", "5d", "5e") + _WIRING + ("6",), "服务身份名（例如 launchpad）"),
        Variable("LPCOA_SERVICE_PRINCIPAL", "5b", ("5b", "5c") + _WIRING + ("6",), "服务身份主体：add-service-identity 返回的 principal"),
        # 接线（5j 建目标、5m 登记工具、5n 重放资源策略）不需要数据域：开放哪个数据域是在控制台的数据域页面上做的。
        # 这一项只给读数据的冒烟、独占检查和总验收用（5l、6），以及运维命令那条路（5p）。
        Variable("LPCOA_NAMESPACE_ID", "5a", ("5p", "5l") + ("6",), "一个已经开放给 Agent 的数据域的 ID（在控制台的数据域页面上开放）：读数据的冒烟和总验收查它；运维命令 5p 把它写进服务身份的控制项。不进部署配置"),
        Variable("LPCOA_UNPINNED_NAMESPACE_ID", "5a", ("5l",) + ("6",), "另一个命名空间 ID（专用服务没有固定它）：冒烟里“换命名空间应被拒”用"),
        Variable("LPCOA_CALLS_PER_MINUTE", "部署前定", ("5c", "5l") + ("6",), "每分钟限额（例如 300）"),
        Variable("LPCOA_CALLS_PER_DAY", "部署前定", ("5c", "5l") + ("6",), "每日限额（例如 50000）"),
        Variable("SCL_MCP_SERVICE_IDENTITIES", "5b", ("5c",), "服务身份配置（JSON 数组）：5b 之后拼出，里面没有数据域，此后不再变；从有它起每次阶段二都要带。里面有 userTokenSealerRoleArn、userTokenKeyAlias 两项（数据令牌由谁加密、钥叫什么）"),
        Variable("LPCOA_SERVICE_RUNTIME_NAME", "部署前定", ("5c", "5d", "5e") + _WIRING, "专用 runtime 名（例如 coa3_v3_mcp_svc_launchpad）"),
        Variable("LPCOA_SERVICE_RUNTIME_ARN", "5c", ("5c", "5d", "5e") + _WIRING + ("6",), "专用 runtime 的 ARN：mcp 栈输出 Service<Name>RuntimeArn"),
    )
    + _group(
        "验收（步骤 6）：总验收命令 integration/acceptance/lpcoa-round 从这份文件取全部名字；另外要的文件路径在命令行上给",
        Variable("LPCOA_MODEL_PROVIDER_NAME", "4b", ("6",), "模型提供方在 Launchpad 控制台里的名字（4b 里登记的那个；没登记过时验收会用这个名字登记，凭据名是 launchpad-<这个名字>-<环境名>）"),
        Variable("LPCOA_MODEL_BASE_URL", "环境所有者", ("6",), "这个提供方的地址：Launchpad 一侧登记模型网关时填的 https 地址"),
        Variable("LPCOA_MODEL_NAME", "环境所有者", ("6",), "验收用的模型在模型网关上的名字（要支持工具调用）"),
        Variable("LPCOA_CLASS_SIZE", "环境所有者", ("6",), "一堂课的人数（2 到 100）：验收让这么多个账号从同一个出口地址同时登录，看有没有人被入口限流挡住"),
    )
    + _group(
        "可选",
        Variable("LPCOA_CONSOLE_WORKSPACE_ID", "4b", ("5m",) + ("6",), "登记工具目录用的工作区 ID", optional=True),
        Variable("LPCOA_CONSOLE_ADMIN_USER", "4b", ("5m",) + ("6",), "内置管理员的登录名：固定是 local-admin（admin 是身份源里的第一个管理员）", optional=True),
        Variable("LPCOA_SMOKE_USER_LOGIN", "环境所有者", ("5l",), "读数据的冒烟用的测试账户的登录名：身份源里的一个个人账户（不是内置管理员，它没有用户令牌），登录过控制台、已被批准，在控制台里有“部署”这项权限（经控制台调工具要它，新批准的成员默认没有，由管理员在“用户”页给），并在开放的数据域上有授权。lpcoa-deploy up 用它验“带本人令牌读得到数据”；不给时只验“不带用户令牌被拒”。和下一项要么都给，要么都不给", optional=True),
        Variable("LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "环境所有者", ("5l",), "存着这个测试账户密码的 SSM 参数名（SecureString；只要名字，工具只读取、不输出）", optional=True),
    )
)


BY_NAME = {variable.name: variable for variable in VARIABLES}

_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_BARE = re.compile(r"^[A-Za-z0-9_./:@%+,-]*$")
_PLACEHOLDER = re.compile(r"<[^<>]*>")


def parse(text: str, *, source: str = "变量文件") -> dict[str, str]:
    """名字到值。任何一行不是允许的写法就整份拒绝。"""
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if match is None:
            raise EnvFileError(f"{source} 第 {number} 行不是“名字=值”")
        name, rest = match.group(1), match.group(2)
        if rest.startswith("'"):
            if len(rest) < 2 or not rest.endswith("'") or "'" in rest[1:-1]:
                raise EnvFileError(f"{source} 第 {number} 行（{name}）：单引号要成对，值里不能再有单引号")
            value = rest[1:-1]
        elif _BARE.fullmatch(rest):
            value = rest
        else:
            raise EnvFileError(
                f"{source} 第 {number} 行（{name}）：值里有空格或特殊字符，要用单引号括起来；"
                "不支持双引号、$、反引号、反斜杠"
            )
        if name in values:
            raise EnvFileError(f"{source} 第 {number} 行：{name} 出现了两次")
        values[name] = value
    return values


def load(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise EnvFileError(f"读不了变量文件 {path}：{error.strerror or error}") from error
    return parse(text, source=path.name)


def is_filled(value: str | None) -> bool:
    """有值，并且不是模板里的占位符。"""
    return bool(value) and _PLACEHOLDER.search(value) is None


def unknown_names(values: dict[str, str]) -> list[str]:
    """文件里有、清单里没有的名字：多半是拼错了，拼错的变量等于没给。"""
    return sorted(name for name in values if name not in BY_NAME)


def missing_for(step: str, values: dict[str, str], *, phase: str = "post") -> list[str]:
    """这一步要用、却还没填的变量（可选的不算）。

    这一步自己产生的值，做之前（``pre``）不要求；做之后（``post``）要求已经填进文件，
    因为做之后的验证核对的正是“你填的值与账号里的一致”。
    """
    missing = [
        variable.name
        for variable in VARIABLES
        if step in variable.used_by
        and not variable.optional
        and not (phase == "pre" and variable.produced_by == step)
        and not is_filled(values.get(variable.name))
    ]
    return missing + _network_missing(step, values, phase)


#: 网络这一步记下的值里，有了 VPC 就必须跟着有的几项。
NETWORK_REQUIRED = (
    "SCL_VPC_ID", "SCL_VPC_CIDR_BLOCK", "SCL_VPC_AZS", "SCL_VPC_PUBLIC_SUBNET_IDS", "SCL_VPC_PRIVATE_SUBNET_IDS",
    "SCL_EXECUTE_API_VPC_ENDPOINT_ID", "LPCOA_S3_PREFIX_LIST_ID",
)  # fmt: skip
#: 数据服务的网络栈自己拥有 VPC 的环境靠它定网段；有它就没有上面那一组。
OWN_VPC = "SCL_VPC_CIDR"


def _network_missing(step: str, values: dict[str, str], phase: str) -> list[str]:
    """用到 VPC 的步骤要知道环境的网络是哪一种。

    两种环境的变量不一样，所以这几项在清单里都是可选的，由这里说缺不缺：VPC 不属于任何组件的环境要
    网络这一步记下的一组；数据服务的网络栈自己拥有 VPC 的已有环境只有 ``SCL_VPC_CIDR``。两样都没有时，
    缺的是前一种（新装的环境都是它）。混着有的由静态检查拒绝，不在这里管。
    """
    if step not in _NETWORK or step == "1n":  # 网络这一步自己产生这一组值
        return []
    if is_filled(values.get(OWN_VPC)) and not is_filled(values.get("SCL_VPC_ID")):
        return []
    return [name for name in NETWORK_REQUIRED if not is_filled(values.get(name))]


def filled(values: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in values.items() if is_filled(value)}


_SOURCES = {
    "部署前定": "部署的人在部署之前定",
    "环境所有者": "环境所有者提供",
    "P1": "准备 P1：make release-tag 打出并打印的这两项",
    "P3": "准备 P3：部署前存好的密钥和参数",
    "操作者": "操作者自己定，只在要给证书续期（或换 CA）的时候",
}

TEMPLATE_HEADER = """\
# 一套环境的部署变量。复制到仓库之外再填，填好的文件不进提交（里面有地址和带账号的 ARN）。
#
# 用法：
#   integration/deploy/lpcoa-preflight validate --env-file <这份文件>      # 不连云
#   set -a; . <(grep -v "='<" <这份文件>); set +a                          # 载入已填的项；之后手册里的命令引用 $变量名
#
# 还是占位符的项不要载入 shell（上面的 grep 把它们滤掉了）：deploy.sh 会把载入的每个 SCL_* 原样传给 CDK。
#
# 写法：名字=值，或 名字='值'（值里有空格、引号、括号时）。不支持 export、双引号、$、反引号。
# 每一项都没有默认值：<…> 是占位符，一个步骤要用的变量还留着占位符，预检就拒绝这个步骤。
# 冻结的名字（coa、coa-dev、不带后缀的 launchpad-* 等）出现在任何一项里，预检都拒绝运行。
# 前缀、环境名、身份名进了资源名和签发者地址，部署之后不能改。
#
# 每项的注释：说明（带一个例子）；产生 = 这个值从哪一步来；使用 = 哪些步骤要它（步骤编号见 lpcoa-preflight steps）。
# 本文件由 lpcoa-preflight template 生成，与变量清单逐字一致（有测试）；不要手改，改 lpcoa_preflight/envfile.py。
"""


def render_template(step_titles: dict[str, str]) -> str:
    """变量文件模板：每个变量一项，值都是占位符。"""
    lines = [TEMPLATE_HEADER]
    group = None
    for variable in VARIABLES:
        if variable.group != group:
            group = variable.group
            lines.append(f"# ==== {group} ====\n")
        source = _SOURCES.get(variable.produced_by) or f"步骤 {variable.produced_by}（{step_titles[variable.produced_by]}）"
        lines.append(f"# {variable.summary}{'（可选）' if variable.optional else ''}")
        lines.append(f"#   产生：{source}")
        lines.append(f"#   使用：{'、'.join(variable.used_by)}")
        lines.append(f"{variable.name}='<{variable.name}>'\n")
    return "\n".join(lines)
