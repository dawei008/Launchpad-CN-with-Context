"""从算出来的动作清单生成策略文件。

三组文件：

- ``lpcoa-deploy-<n>.json``：从零部署和升级要的动作；
- ``lpcoa-uninstall-<n>.json``：只有卸载才要的动作，和卸载时要放宽到的资源（名字里不带环境名的那些）。
  卸载时两组都挂。
- ``lpcoa-acceptance-<n>.json``：只有验收才要的动作。验收之前加挂，验完摘掉。部署身份有意不读任何密钥的值，
  验收要读它自己开的测试账号的临时密码，所以单独一份，不并进部署的策略。

文件里的 ``COA_PREFIX`` 和 ``ENV_NAME`` 是占位：挂到身份上之前换成自己的资源前缀和环境名。
账户号写成 ``*``：身份策略只在本账户里生效。

资源范围的规矩：

1. 动作不支持资源级权限（服务授权参考里它没有资源类型）→ ``*``；
2. 只读的描述和列举 → ``*``（工具要在整个区域里查撞名、拍快照），读内容的那几个（``DATA_READS``）除外；
3. 资源的标识是创建时生成的（``GENERATED``）→ ``*``；
4. 其余的写操作和读内容的操作 → 收到带前缀和环境名的名字上（``NAMED``）。
"""

from __future__ import annotations

import json
import re

P, E = "COA_PREFIX", "ENV_NAME"
REGION = "cn-northwest-1"
PARTITION = "aws-cn"
LIMIT = 6144  # 一份托管策略的上限，不算空白
GROUPS = ("deploy", "uninstall", "acceptance")


def arn(service: str, resource: str, *, region: str = REGION, account: str = "*") -> str:
    return f"arn:{PARTITION}:{service}:{region}:{account}:{resource}"


def _iam(resource: str) -> str:
    return arn("iam", resource, region="")


#: AgentCore Identity 在密钥库里放凭据的地方（服务保留的名字前缀，``default`` 是账户的那一个凭据库）。
IDENTITY_SECRETS = "bedrock-agentcore-identity!default"

#: 服务 → 部署时的资源范围、卸载时多出来的资源范围。
NAMED: dict[str, dict[str, list[str]]] = {
    "cloudformation": {
        "deploy": [arn("cloudformation", f"stack/{name}/*") for name in (f"lpcoa-{E}-*", f"launchpad-*-{E}", f"{P}-{E}-*")],
    },
    "iam": {
        "deploy": [
            _iam(f"role/lpcoa-{E}-*"),
            _iam(f"role/launchpad-*-{E}"),
            _iam(f"role/launchpad-*-{E}-*"),
            _iam(f"policy/launchpad-*-{E}"),
            _iam(f"policy/launchpad-*-{E}-*"),
            _iam(f"instance-profile/lpcoa-{E}-*"),
            _iam(f"instance-profile/launchpad-*-{E}-*"),
            _iam("role/aws-service-role/opensearchservice.amazonaws.com/*"),
            _iam("role/aws-service-role/elasticloadbalancing.amazonaws.com/*"),
        ],
        # 每个 Agent 的角色（launchpad-agent-<名字>-<编号>）和代码评估器的角色（launchpad-evalfn-<编号>）
        # 名字不带环境名，拆除脚本按标签认
        "uninstall": [_iam("role/launchpad-agent-*"), _iam("role/launchpad-evalfn-*")],
    },
    "s3": {
        # 第二条是控制台的制品桶（控制台的基础栈建的，部署把策略引擎的制品传进去）：只放它里面的对象，
        # 桶一级的写操作落不到它上面
        "deploy": [f"arn:{PARTITION}:s3:::lpcoa-{E}-*", f"arn:{PARTITION}:s3:::launchpad-artifacts-*-{REGION}-{E}/*"],
        "uninstall": [f"arn:{PARTITION}:s3:::{P}-{E}-*"],
    },
    "ssm": {
        "deploy": [
            arn("ssm", f"parameter/{P}/*"),
            arn("ssm", f"parameter/launchpad/{E}/*"),
            arn("ssm", f"parameter/launchpad-*-{E}"),
            arn("ssm", f"parameter/launchpad-*-{E}-*"),
            arn("ssm", "parameter/cdk-bootstrap/*"),
            arn("ssm", "parameter/aws/service/*", account=""),
            arn("ssm", "document/AWS-RunShellScript", account=""),
            arn("ssm", "document/SSM-SessionManagerRunShell"),
            arn("ec2", "instance/*"),
        ],
    },
    "dynamodb": {"deploy": [arn("dynamodb", f"table/{P}-{E}-*")]},
    "lambda": {
        "deploy": [arn("lambda", f"function:{P}-{E}-*")],
        "uninstall": [arn("lambda", "function:launchpad-*")],
    },
    "logs": {
        "deploy": [arn("logs", f"log-group:/aws/bedrock-agentcore/runtimes/{P}_{E}_*")],
        # 拆除脚本删的日志组：函数的、策略决定的（/launchpad/policy/…）、评估用运行时的。
        # 后四条是手册最后一步让读者删的、名字里带 <前缀>-<环境> 的：每个数据域的查询服务的（/ecs/…-vkg-…）、
        # 文档构建集群的（Container Insights 起的名字）、事件的、栈有意留下的那一个（名字是 CloudFormation 生成的）
        "uninstall": [
            arn("logs", f"log-group:/aws/lambda/{P}-{E}-*"),
            arn("logs", "log-group:/aws/lambda/launchpad-*"),
            arn("logs", "log-group:/launchpad/*"),
            arn("logs", "log-group:/aws/bedrock-agentcore/runtimes/launchpad_*"),
            arn("logs", f"log-group:/ecs/{P}-{E}-*"),
            arn("logs", f"log-group:/aws/ecs/containerinsights/{P}-{E}-*"),
            arn("logs", f"log-group:/aws/events/{P}-{E}-*"),
            arn("logs", f"log-group:{P}-{E}-*"),
        ],
    },
    "secretsmanager": {
        "deploy": [arn("secretsmanager", f"secret:{P}-{E}-*")],
        # 凭据提供方背后的对象：AgentCore Identity 起的名字 bedrock-agentcore-identity!default/<apikey|oauth2>/<提供方的名字>-<随机>，
        # 删提供方时它拿调用者的身份去删。只到这套环境的提供方：模型凭据 launchpad-<提供方>-<环境>、连接 lpconn-<环境>-<名字>、
        # 网关的 launchpad-gw-m2m-<环境>（名字的规矩在控制台的 model_credential_names.py、connection_names.py 里）
        "uninstall": [
            arn("secretsmanager", f"secret:{IDENTITY_SECRETS}/apikey/launchpad-*-{E}-*"),
            arn("secretsmanager", f"secret:{IDENTITY_SECRETS}/apikey/lpconn-{E}-*"),
            arn("secretsmanager", f"secret:{IDENTITY_SECRETS}/oauth2/lpconn-{E}-*"),
            arn("secretsmanager", f"secret:{IDENTITY_SECRETS}/oauth2/launchpad-gw-m2m-{E}-*"),
        ],
        # 验收只读统一登录那一组密钥：它自己开的测试账号的临时密码、第一个管理员的初始密码、服务身份的凭据
        "acceptance": [arn("secretsmanager", f"secret:{P}-{E}-idp/*")],
    },
    "rds": {"deploy": [arn("rds", f"{kind}:{P}-{E}-*") for kind in ("db", "cluster", "subgrp")]},
    "ecs": {"deploy": [arn("ecs", f"service/{P}-{E}-*/*")]},
    "bedrock-agentcore": {
        "deploy": [arn("bedrock-agentcore", f"gateway/launchpad-gw-{E}-*"), arn("bedrock-agentcore", f"runtime/{P}_{E}_*")],
        # 评估用的运行时（launchpad_eval_…）、凭据提供方和工作负载身份的名字不带环境名。
        # 运行时的端点在运行时的 ARN 下面（runtime/<编号>/runtime-endpoint/<名字>），两条运行时的范围盖着它
        "uninstall": [
            arn("bedrock-agentcore", "runtime/launchpad_*"),
            arn("bedrock-agentcore", "token-vault/*"),
            arn("bedrock-agentcore", "workload-identity-directory/*"),
        ],
    },
    "sts": {"deploy": [_iam(f"role/cdk-*-role-*-{REGION}")]},
    # 运行中的服务在栈之外建的两样，卸载时由 destroy.sh 删：每个数据域的 Athena 工作组（<前缀>-<环境>-<数据域编号>），
    # 开了事件触发重扫的 Glue 数据源的事件规则（<前缀>-<环境>-glue-rescan-<数据源编号>）。部署和升级不碰这两个服务
    "athena": {"deploy": [arn("athena", f"workgroup/{P}-{E}-*")]},
    "events": {"deploy": [arn("events", f"rule/{P}-{E}-glue-rescan-*")]},
}

#: 部署和卸载都要的动作里，卸载时资源范围要放宽的：删除类的（Delete、Detach、Remove 开头）之外的这几个。
WIDENED = frozenset({"s3:ListBucket", "s3:PutBucketTagging"})

#: 读内容的操作：虽然是只读，也收到名字上。
DATA_READS = frozenset(
    {
        "ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "s3:GetObject", "s3:ListBucket",
        "s3:ListBucketVersions", "dynamodb:GetItem", "dynamodb:Scan", "logs:FilterLogEvents", "lambda:GetFunction", "cloudformation:GetTemplate",
        "secretsmanager:GetSecretValue", "dynamodb:DescribeContinuousBackups",
    }
)  # fmt: skip

#: 资源的标识是创建时生成的，名字不在 ARN 里：这些服务的写操作只能写 ``*``。
GENERATED = {
    "ec2": "VPC、子网、安全组、实例、卷、地址、网卡的标识都是创建时生成的",
    "elasticloadbalancing": "负载均衡器、目标组、监听器的 ARN 带生成的标识",
    "kms": "密钥的标识是创建时生成的（别名只是指向它）",
    "servicediscovery": "服务和命名空间的标识是生成的",
    "route53": "托管区的标识是生成的",
    "glue": "连接和目录的名字由 COA 按数据源生成，不以前缀开头",
    "es": "搜索域的名字由 CDK 生成",
    "lakeformation": "授权的对象是数据目录里的资源，不是 ARN",
}

#: 模板里没用到的功能：资源类型定义把它们列进了阶段要的动作，这里去掉。键是动作的正则，
#: 值是（为什么不要，模板里出现了就说明用到了的字样；IAM 的那两个是策略资源属性一级的键，带着缩进）。
UNUSED = {
    r"iam:.*(Group|User)Policy": ("模板里的策略只挂在角色上，没有用户和用户组", ("\n      Users:", "\n      Groups:")),
    r"s3tables:.*|s3:.*BucketMetadata.*": ("模板里的桶没有元数据表", ("MetadataTableConfiguration", "MetadataConfiguration")),
    r"cognito-idp:.*": ("模板里的监听器不做 Cognito 认证", ("AuthenticateCognitoConfig",)),
    r"vpc-lattice:.*|vpce:.*": ("模板里的 VPC 端点不接服务网络、不跨区域", ("ServiceNetworkArn", "ServiceRegion")),
    r"ssm:(Create|Delete|Describe|List)Associations?": ("模板里的实例没有 SSM 关联", ("SsmAssociations",)),
}


#: 公开的服务授权参考里有、IAM 的策略校验接口（宁夏区域）说不存在的动作：逐个写进策略会被判成不合法。
#: 写的那个模板用不到，去掉；读的那个 CloudFormation 读桶时会调，由 ``WILDCARDS`` 里的通配盖住。
ABSENT = frozenset({"s3:GetBucketDefaultStorageClass", "s3:PutBucketDefaultStorageClass"})

#: 只读动作里写成通配的：(通配, 为什么)。落在通配里的动作不再逐个列出。
WILDCARDS = {
    "s3:GetBucket*": "CloudFormation 读一个桶时把桶的每一项设置都读一遍（二十多个动作，其中一个策略校验还不认识）",
    "ec2:Describe*": "CloudFormation 建、读、删网络和实例时逐样描述，工具自己也查（三十多个动作，都只读）",
    "elasticloadbalancing:Describe*": "同上，负载均衡栈的",
}
#: 生成的文件给名字留的余量：占位比常见的前缀和环境名长，这里再留一些。
HEADROOM = 250


def unused(action: str, level: str) -> str | None:
    """这个动作为什么不进策略。只去掉会改东西的：读的那些，CloudFormation 不管模板写没写都会调。"""
    if level in ("read", "list"):
        return None
    if action in ABSENT:
        return "IAM 的策略校验说中国区没有这个动作，模板也用不到"
    for pattern, (reason, _) in UNUSED.items():
        if re.fullmatch(pattern, action):
            return reason
    return None


def _matches(pattern: str, action: str) -> bool:
    return re.fullmatch(re.escape(pattern).replace(r"\*", ".*").replace(r"\?", "."), action, flags=re.I) is not None


def placement(action: str, level: str, kinds: list[str]) -> tuple[str, str]:
    """一个动作放在哪：``("named", 服务)`` 或 ``("star", 原因)``。"""
    service = action.partition(":")[0]
    if not kinds:
        return "star", "动作不支持资源级权限"
    writes = level in ("write", "permissions", "tagging")
    if service in NAMED and (writes or action in DATA_READS):
        return "named", service
    if writes:
        return "star", GENERATED.get(service) or f"{service} 没有定名字范围"
    return "star", "只读的描述和列举"


def groups_of(tasks: set[str] | list[str]) -> tuple[str, ...]:
    """一个动作进哪几组文件。部署要的只进部署那一组：卸载和验收时那一组都挂着。"""
    if set(tasks) & {"up", "upgrade"}:
        return ("deploy",)
    return tuple(group for group, task in (("uninstall", "down"), ("acceptance", "acceptance")) if task in tasks)


def statements(required: dict[str, dict], actions: dict[str, list[str]], arns: dict[str, dict[str, list[str]]]) -> dict[str, list[dict]]:
    """每组文件的语句。``required``：动作 → {"tasks": […]}；``actions``：动作 → [级别, 资源类型…]。"""
    result: dict[str, list[dict]] = {group: [] for group in GROUPS}
    star: dict[str, dict[str, list[str]]] = {group: {} for group in GROUPS}
    named: dict[str, dict[str, list[str]]] = {group: {} for group in GROUPS}
    widened: dict[str, list[str]] = {}
    for action in sorted(required):
        tasks = set(required[action]["tasks"])
        kind, detail = placement(action, actions[action][0], actions[action][1:])
        for group in groups_of(tasks):
            if kind == "star":
                label = "Read" if actions[action][0] in ("read", "list") else "Any" + _camel(action.partition(":")[0])
                wildcard = next((pattern for pattern in WILDCARDS if label == "Read" and _matches(pattern, action)), action)
                if wildcard not in star[group].setdefault(label, []) and not (group != "deploy" and wildcard in star["deploy"].get("Read", [])):
                    star[group][label].append(wildcard)
            else:
                named[group].setdefault(detail, []).append(action)
                extra = NAMED[detail].get("uninstall", [])
                formats = [arns[detail][kind] for kind in actions[action][1:]]
                removes = re.match(r"(Delete|Detach|Remove)", action.partition(":")[2]) or action in WIDENED
                if group == "deploy" and "down" in tasks and removes and any(_fits(pattern, layout) for pattern in extra for layout in formats):
                    widened.setdefault(detail, []).append(action)
    for group in GROUPS:
        for service, names in named[group].items():
            if group == "acceptance":
                scope = NAMED[service].get("acceptance", NAMED[service]["deploy"])
            else:
                scope = NAMED[service]["deploy"] + (NAMED[service].get("uninstall", []) if group == "uninstall" else [])
            result[group].append({"Sid": _camel(service), "Effect": "Allow", "Action": names, "Resource": scope})
        for label, names in star[group].items():
            result[group].append({"Sid": label, "Effect": "Allow", "Action": names, "Resource": "*"})
    for service, names in widened.items():
        result["uninstall"].append({"Sid": _camel(service) + "Wider", "Effect": "Allow", "Action": names, "Resource": NAMED[service]["uninstall"]})
    return result


def _camel(text: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", text) if part)


def size(document: dict) -> int:
    return len(re.sub(r"\s", "", json.dumps(document, ensure_ascii=False)))


def pack(parts: list[dict]) -> list[dict]:
    """把语句装进尽量少的策略文件，每份不超过上限。一条语句自己就超的，按动作切开。"""
    documents: list[dict] = []
    for statement in sorted(parts, key=lambda item: item["Sid"]):
        pieces = [statement]
        while size({"Version": "2012-10-17", "Statement": [pieces[-1]]}) > LIMIT - HEADROOM:
            last = pieces.pop()
            half = len(last["Action"]) // 2
            pieces.append({**last, "Action": last["Action"][:half]})
            pieces.append({**last, "Action": last["Action"][half:]})
        for number, piece in enumerate(pieces, 1):
            if len(pieces) > 1:
                piece = {**piece, "Sid": f"{statement['Sid']}{number}"}
            if documents and size({**documents[-1], "Statement": [*documents[-1]["Statement"], piece]}) <= LIMIT - HEADROOM:
                documents[-1]["Statement"].append(piece)
            else:
                documents.append({"Version": "2012-10-17", "Statement": [piece]})
    return documents


def render(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def allows(documents: list[dict], action: str) -> bool:
    """这几份策略里有没有哪条语句放行这个动作（只看动作，不看资源）。"""
    for document in documents:
        for statement in document.get("Statement", []):
            if statement.get("Effect") != "Allow":
                continue
            listed = statement.get("Action", [])
            if any(_matches(pattern, action) for pattern in ([listed] if isinstance(listed, str) else listed)):
                return True
    return False


def problems(document: dict, known: dict[str, list[str]], arns: dict[str, dict[str, list[str]]]) -> list[str]:
    """一份策略文件不合规矩的地方：格式、大小、不认识的动作、放不到任何资源类型上的资源范围。"""
    found: list[str] = []
    if document.get("Version") != "2012-10-17" or not isinstance(document.get("Statement"), list):
        return ["不是 2012-10-17 版的策略文档"]
    if size(document) > LIMIT:
        found.append(f"{size(document)} 个字符，超过托管策略的上限 {LIMIT}")
    sids = [statement.get("Sid") for statement in document["Statement"]]
    if len(set(sids)) != len(sids) or not all(isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9]+", sid) for sid in sids):
        found.append("Sid 要是只含字母数字的字符串，并且不重复")
    for statement in document["Statement"]:
        if set(statement) != {"Sid", "Effect", "Action", "Resource"} or statement["Effect"] != "Allow":
            found.append(f"{statement.get('Sid')}: 只应有 Sid、Effect=Allow、Action、Resource")
            continue
        scope = statement["Resource"]
        for action in statement["Action"]:
            if "*" in action:
                if action not in WILDCARDS or scope != "*" or not any(_matches(action, name) for name in known):
                    found.append(f"{statement['Sid']}: 通配 {action} 不在 WILDCARDS 里，或者不在只读的语句里")
            elif action in ABSENT:
                found.append(f"{action}: IAM 的策略校验说没有这个动作")
            elif action not in known:
                found.append(f"{action}: 服务授权参考里没有这个动作")
            elif scope != "*" and not any(_fits(pattern, formats) for kind in known[action][1:] for formats in [arns[action.partition(':')[0]][kind]] for pattern in scope):
                found.append(f"{statement['Sid']}: {action} 的资源类型 {known[action][1:]} 一个都对不上这条语句的资源范围")
    return found


def _fits(pattern: str, formats: list[str]) -> bool:
    """资源范围 ``pattern`` 能不能落在某个 ARN 格式上：比服务名和资源部分开头的固定字样。"""
    for layout in formats:
        ours, theirs = pattern.split(":", 5), layout.split(":", 5)
        if len(ours) < 6 or len(theirs) < 6 or ours[2] != theirs[2]:
            continue
        fixed = theirs[5].split("${", 1)[0]
        given = ours[5].split("*", 1)[0]
        if given.startswith(fixed) or fixed.startswith(given):
            return True
    return False
