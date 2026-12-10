"""拆掉一套由 ``up`` 建起来的环境：**只有方案**。

``lpcoa-deploy down --plan`` 打印按什么顺序拆、哪些保护要由人先解除、哪些数据会丢。真正的删除没有实现：
拆环境不可逆，怎么做由环境所有者另定。顺序取自部署手册的卸载一篇（``docs/deployment-guide/uninstall.md``）。
"""

from __future__ import annotations

from lpcoa_preflight import guard
from lpcoa_preflight import steps as preflight_steps

from . import store

OWN_VPC = "数据服务的网络栈自己拥有 VPC 的环境"
NOT_IMPLEMENTED = "down 只有方案，没有实现删除：拆环境不可逆，怎么做由环境所有者另定。加 --plan 看方案"


def _numbered(steps: list[list[str]]) -> list[str]:
    """每一步的第一行带上编号，其余各行对齐在编号之后。``{名字}`` 换成那一步的编号。"""
    numbers = {step[0].split("|", 1)[0]: index for index, step in enumerate(steps, start=1)}
    lines = []
    for index, step in enumerate(steps, start=1):
        first, *rest = step
        lines.append(f" {index:>2}. {first.split('|', 1)[1]}")
        lines.extend(f"     {line}" for line in rest)
    return [line.format(**numbers) for line in lines]


def not_to_touch(values: dict[str, str]) -> list[str]:
    """“不要动的”里说密钥的那几行：都是操作者自己存的，这套环境的卸载不删。"""
    lines = [
        "  两样密钥是你存的：模型网关的密钥对象可能与别的环境共用，不要顺手删；",
        f"  {values.get('LPCOA_CONSOLE_PASSWORD_PARAMETER', '内置管理员的密码')} 这个参数确认不再用之后由你删。",
        "  控制台调模型用的那一份模型网关密钥也是你存进参数库的（名字带着提供方的名字和环境名，以 -api-key 结尾）：",
        "  拆除脚本只删控制台自己写的参数，这一个它留着并打印出来，同样由你删。别的环境也能读它：",
        "  删之前看账户里别的环境的部署输入 LPCOA_MODEL_KEY_PARAMETER 有没有指着它，有就留着。",
    ]
    given = values.get(guard.MODEL_KEY_PARAMETER)
    if given and guard.is_filled(given):
        lines.append(f"  {given}（{guard.MODEL_KEY_PARAMETER}）是你原来就有的参数，卸载不删它，拆除脚本也不列它：别的环境还在读它时不要删。")
    return lines


def plan(values: dict[str, str], location: store.Location) -> list[str]:
    """``values`` 至少有决定名字的那几项（``upinput.seed`` 的结果）。不连云。

    环境的 VPC 是谁的，决定最后几步：输入里给了 VPC（``LPCOA_GIVEN_VPC_ID``）的，那个 VPC 不动；
    没给的按“部署建了 VPC 栈”写，并说明怎么只读地确认，和数据服务的网络栈自己拥有 VPC 的环境差在哪。
    """
    names = guard.Names(values)
    console = names.lp_env
    host_state, host, nlb, base, memory_domain, memory = names.launchpad_stacks
    protected = "、".join(names.coa_stack(stack) for stack in preflight_steps.COA_PROTECTED)
    given = values.get("LPCOA_GIVEN_VPC_ID", "")
    vpc_stack = names.vpc_stack
    network_stack = names.coa_stack("network")
    owns_vpc = f"aws cloudformation list-stack-resources --stack-name {{stack}} --region {location.region} --query \"StackResourceSummaries[?ResourceType=='AWS::EC2::VPC'].PhysicalResourceId\" --output text"

    if given:
        whose = [
            f"环境的 VPC：这份方案按“装在你给的 VPC {given} 里”写。这个 VPC 和它的子网、路由、NAT、端点都是你的，",
            "任何一步都不删、不改；拆完之后它里面不该剩下这套环境的东西，怎么看在顺序之后。",
        ]
        buildhost_first = []
        destroy_vpc = [
            "不要带 SCL_DESTROY_VPC_STACK：这个 VPC 不属于这套环境的任何栈，脚本删掉网络栈就结束，不到 VPC 里找",
            "GuardDuty 运行时监控留下的端点和安全组。",
        ]
    else:
        whose = [
            f"环境的 VPC：这份方案按“VPC 在 {vpc_stack} 栈里，是部署建的”写。先用一条只读的命令确认：",
            f"  {owns_vpc.format(stack=vpc_stack)}",
            "输出一个 vpc- 开头的 ID 就是。没有这个栈的两种情形：VPC 是部署时你给的，带上当初的输入文件（--input）重新打印方案；",
            f"或者这是{OWN_VPC}，差在哪见末尾。",
        ]
        buildhost_first = [
            "构建主机在环境的 VPC 里：它还在时，卸载脚本见到 VPC 里有这套环境之外的网卡，就不清 GuardDuty 留在那里的东西，",
            "VPC 栈随后删不掉。",
        ]
        destroy_vpc = [
            f"带 SCL_DESTROY_VPC_STACK={vpc_stack}：网络栈删掉之后，它到这个栈的 VPC 里找 GuardDuty 运行时监控留下的端点和安全组",
            "（它们会挡住 VPC 栈的删除）。再带 SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 它才删；不带时以退出码 1 结束并说明怎么删。",
            "VPC 里还有这套环境之外的网卡时它不动并说明原因：照它打印的那一行（带着 SCL_DESTROY_VPC_STACK 和 SCL_VPC_ID）",
            "等 VPC 空了原样再跑。它自己从不删 VPC。",
        ]

    steps = [
        [
            "agents|人：在控制台里删掉所有 Agent。记着每个 Agent 的 runtime 在哪的台账在控制台主机上，",
            "主机一删就找不回这些 runtime 了。用过测试数据的：coa/e2e-cn/tools/fixtures.py delete。",
            "数据源不用在控制台里删：数据库数据源留下的联邦目录、登记和连接由第 {destroy} 步的脚本删。",
        ],
        ["wiring|切断数据通路：disable-service-identity → coa-wiring delete-target → delete-service-identity。"],
        [f"nlb|控制台的负载均衡栈 {nlb}（launchpad/scripts/delete_console_nlb.py）。从这一刻起控制台不可用。"],
        [f"unprotect|人：解除主机栈 {host} 和实例的终止保护。"],
        [
            f"console|launchpad/scripts/teardown.py：网关和目标、凭据提供方、策略拦截器、主机栈、{memory}、{base}、{memory_domain}。",
            "它等主机栈删完；有一步没做成就以退出码 1 结束并列出是哪几步，原样再跑一次。",
        ],
        [
            f"state|人：主机状态栈 {host_state}。解除终止保护、删栈，再删掉它保留下来的数据卷和权限边界策略。",
        ],
        [
            "data|人决定数据要不要：不要的，把 SCL_DATA_RETENTION 改成 ephemeral、去掉 SCL_LAUNCHPAD_HOST_ADDRESS，",
            "重做一次 COA 阶段一和阶段二——这次部署关掉八个带数据的栈的终止保护和两个数据库的删除保护。",
            "表的删除保护它关不掉，由第 {destroy} 步的脚本在删任何东西之前关。重做部署要用构建主机，所以排在删它之前。",
        ],
        [
            f"buildhost|人：构建主机栈 {names.buildhost_stack}。解除终止保护、删栈，再清空并删除它保留下来的制品桶",
            "（桶开着版本管理，旧版本和删除标记要一起清）。排在第 {destroy} 步之前：之后的步骤都不用它。",
            *buildhost_first,
        ],
        [
            "destroy|coa/scripts/destroy.sh（在操作者的机器上，要 COA 的工具链）。退出码 3 是有东西要稍后才能删",
            "（runtime 的网卡由平台释放，官方说最长 8 小时，实测见过略超过 8 小时的）：过一段时间原样再跑。",
            f"它在删任何栈之前，调用数据服务的函数 {names.coa}-sources-federation-provisioner 删掉数据库数据源留下的",
            "联邦目录、Lake Formation 登记和 Glue 连接，撤掉这个函数在 Glue 库上发给查询角色的授权（只有创建它们的",
            "角色做得了，操作身份不用是数据湖管理员）。有一项没做成就以退出码 1 停在这里，一个栈都不删：照它列出的",
            "原因处理后原样再跑。连接删掉约 20 分钟后 Glue 才放掉网卡，脚本在最后等。",
            *destroy_vpc,
            f"它结束时列出没有栈管的日志组和 {location.inputs}、{location.record} 下的参数；",
            "带 SCL_DESTROY_DELETE_LEFTOVERS=true 再跑一次，由它删。",
        ],
        [
            f"leftovers|不属于任何栈、脚本不删的：/{location.coa_prefix}/config；{names.coa}-idp/ 下用户、登录客户端、服务身份的凭据；",
            "查询轨迹表（数据保留是 ephemeral 时也留下）；私有发布桶；主机栈保留的签名密钥。",
        ],
    ]
    if not given:
        steps.append([
            f"vpc|人：VPC 栈 {vpc_stack}。解除终止保护、删栈。VPC、子网、NAT 网关和它的弹性 IP、端点都只随这个栈删。",
            "删不掉多半是 VPC 里还有网卡：runtime 的网卡由平台释放，官方说最长 8 小时（实测见过一个多小时的，也见过略超过 8 小时的），Glue 连接的约 20 分钟。",
            "等它们没了再删一次，不要手工删 VPC 或它里面的东西。",
        ])
    steps += [
        [f"addresses|人：地址栈 {names.addresses_stack}。解除终止保护、删栈，再只对它的三个分配 ID 逐个释放。"],
        ["check|核对：按前缀和环境名列栈、列弹性 IP；拍过部署前快照的再拍一张比对。"],
    ]

    lines = [
        f"拆掉 {names.coa}（COA）和 Launchpad 的 {console} 环境。只打印方案，什么都不动。",
        "每一步先演练，逐行读它列出的目标，名字都带着这个前缀和环境名才执行。",
        "",
        *whose,
        "",
        f"顺序（反过来拆：先接线，再控制台，再构建主机和 COA，最后{'' if given else ' VPC 和'}地址）：",
        *_numbered(steps),
        "",
    ]
    if given:
        lines += [
            f"{given} 里不该剩下这套环境的东西。做完上面的顺序之后只读地看三样：",
            "  网卡（aws ec2 describe-network-interfaces，按 vpc-id 过滤）：没有描述或安全组的名字带这个前缀和环境名的。",
            "    类型是 agentic_ai 的是 runtime 的网卡，平台放掉它们官方说最长 8 小时（实测见过略超过 8 小时的）；Glue 连接的约 20 分钟。等它们没了再看下一样。",
            "  安全组（aws ec2 describe-security-groups，按 vpc-id 过滤）：没有 aws:cloudformation:stack-name 标签是这套环境的栈的。",
            f"  私有域名（aws route53 list-hosted-zones-by-vpc）：没有 {names.coa}-services.local。",
            "  有剩下的：先找它属于哪个栈、哪一步没做完，重做那一步。名字不带这个前缀和环境名的不是这套环境的，不要动。",
            "",
        ]
    lines += [
        "有保护、要人先解除的（本工具从不解除任何保护，将来实现了删除也不会）：",
        f"  终止保护：{host} 和它的实例、{host_state}、{names.buildhost_stack}、{'' if given else vpc_stack + '、'}{names.addresses_stack}；",
        f"            COA 八个带数据的栈（{protected}）。",
        "  删除保护：COA 的每张表、图数据库集群、身份源的数据库。",
        f"  删栈时保留的：{host_state} 的数据卷和权限边界策略；构建主机的制品桶；数据保留是 retain 时 COA 的全部数据资源。",
        "",
        "会丢的数据（没有任何办法恢复）：",
        "  身份源：所有账户和密码、登录客户端、CA（重建之后每个浏览器要重新导入新的 CA）。",
        "  COA：数据域、数据源的登记、本体、指标、授权、查询轨迹；图数据库和搜索域里的内容；上传的文件。",
        "  控制台：账户的批准和权限、Agent 的记录、全部对话、记忆。",
        "  三个公网地址：释放之后拿不回来。登录的签发者地址、两张证书、发给用户的控制台地址随之作废。",
    ]
    if not given:
        lines.append("  出网的那个公网地址：随 VPC 栈释放。在别处按它放行过的规则（比如模型网关的来源名单）随之作废。")
    lines += [
        "",
        "不要动的：",
        *not_to_touch(values),
        "  账号的 CDK 引导栈、OpenSearch 的服务关联角色，和任何名字不带这个前缀和环境名的资源。",
    ]
    if given:
        lines.append(f"  你给的 VPC {given}，和它里面不属于这套环境的一切。")
    else:
        numbers = {step[0].split("|", 1)[0]: index for index, step in enumerate(steps, start=1)}
        lines += [
            "",
            f"{OWN_VPC}（只读地确认：把上面那条命令的栈名换成 {network_stack}，",
            "输出一个 vpc- 开头的 ID，就是资源里有 AWS::EC2::VPC）：",
            "  先用 lpcoa-deploy upgrade 把它升级到这份检出的版本，再照这份方案卸。不要拿这份检出的脚本去卸没有升级的环境：",
            "  destroy.sh 到它自己的第 5 步才认出没有升级的函数并停下，这时它前四步已经把 runtime 删掉了。",
            f"  没有 {vpc_stack} 这个栈：跳过第 {numbers['vpc']} 步，第 {numbers['destroy']} 步不带 SCL_DESTROY_VPC_STACK。",
            f"  三个 VPC 随各自的栈删（{network_stack}、{host}、{names.buildhost_stack}），"
            f"第 {numbers['buildhost']} 步放在第 {numbers['destroy']} 步之后也可以。",
            f"  主机栈交出过自己的网络的：它原来的 VPC 和另外 12 个网络资源不属于任何栈，第 {numbers['console']} 步之后由人删。",
            "  它们的 ID 记在这套环境的 Launchpad 状态文件里（network_left_behind），每一个上面还带着主机栈的名字做标签；",
            "  两样都对得上才删，先删端点和子网，再删路由表和网关，最后删 VPC。",
        ]
    lines += ["", "每一步的命令在 docs/deployment-guide/uninstall.md。"]
    return lines
