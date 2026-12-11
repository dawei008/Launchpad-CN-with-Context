"""部署身份发出的 AWS 调用，从仓库里算出来。

三个来源，都只读文件：

- 操作机上跑的 Python 工具里的 boto3 调用和 ``aws`` 命令行调用（``SOURCES`` 列着每件事用到哪些文件）；
- 操作机上跑的 shell 脚本里的 ``aws <服务> <命令>``，和部署手册里带着部署身份配置名的 ``aws`` 命令；
- 由部署身份直接建的 CloudFormation 栈（不经 CDK 的执行角色）的模板里的资源类型，
  每个类型要的动作取自 CloudFormation 公开的资源类型定义（``reference.json`` 里存着用到的那些）。

不连 AWS。botocore 只用来查“这个方法名、这条命令是哪个服务的哪个操作”。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

import botocore.session
from botocore import xform_name

REPO = Path(__file__).resolve().parents[4]
TASKS = ("up", "upgrade", "down", "acceptance")

#: 每件事在操作机上以部署身份跑的文件。新加一个下层工具要加在这里（有测试核对三条命令引用的工具都在）。
SOURCES: dict[str, dict[str, tuple[str, ...]]] = {
    "up": {
        "python": (
            "integration/deploy/lpcoa_deploy/*.py",
            "integration/deploy/lpcoa_preflight/*.py",
            "integration/scripts/coa_wiring/*.py",
            "platform/addresses/addresses.py",
            "platform/network/network.py",
            "platform/buildhost/buildhost.py",
            "coa/scripts/cn_data_protection.py",
            "coa/scripts/cn_deploy_config.py",
            "coa/scripts/cn_service_runtime_policy.py",
            "coa/scripts/cn_serve_runtime_policy.py",
            "launchpad/scripts/deploy_cn.py",
            "launchpad/scripts/deploy_cn_host_state.py",
        ),
        "shell": (),
    },
    "upgrade": {
        "python": (
            "integration/deploy/lpcoa_deploy/cli.py",
            "integration/deploy/lpcoa_deploy/engine.py",
            "integration/deploy/lpcoa_deploy/remote.py",
            "integration/deploy/lpcoa_deploy/store.py",
            "integration/deploy/lpcoa_deploy/upgrade.py",
            "integration/deploy/lpcoa_preflight/*.py",
            "integration/scripts/coa_wiring/*.py",
            "platform/buildhost/buildhost.py",
            "coa/scripts/cn_data_protection.py",
            "coa/scripts/cn_serve_runtime_policy.py",
            "coa/scripts/cn_service_runtime_policy.py",
            "launchpad/scripts/host_stack_update.py",
            "launchpad/scripts/host_interceptor_network.py",
            "launchpad/scripts/deploy_cn_host_state.py",
        ),
        "shell": (),
    },
    "down": {
        "python": (
            "integration/deploy/lpcoa_deploy/cli.py",
            "integration/deploy/lpcoa_deploy/down.py",
            "integration/deploy/lpcoa_deploy/store.py",
            "integration/deploy/lpcoa_preflight/*.py",
            "integration/scripts/coa_wiring/*.py",
            "platform/buildhost/buildhost.py",
            "coa/scripts/cn_data_protection.py",
            "coa/scripts/lib/*.py",
            "launchpad/scripts/delete_console_nlb.py",
            "launchpad/scripts/teardown.py",
        ),
        "shell": ("coa/scripts/destroy.sh", "coa/scripts/lib/*.sh"),
    },
    # 验收：部署身份另挂一份策略才做得了的那一轮（integration/acceptance）。27、29、30 项和第一步经接线工具发调用。
    "acceptance": {
        "python": (
            "integration/acceptance/lpcoa_acceptance/*.py",
            "integration/scripts/coa_wiring/*.py",
        ),
        "shell": (),
    },
}

#: 部署手册的每一篇都扫。篇名里带 upgrade 或 release-notes 的算升级，带 uninstall 的算卸载，其余算从零部署；
#: 一篇里分了组的（常见问题），“升级”“卸载”两组各归各的。手册重排、改名之后不用改这里。
GUIDE = "docs/deployment-guide/*.md"


def guide_task(name: str, group: str = "") -> str:
    """手册里一条命令算哪件事的：``name`` 是篇名，``group`` 是它上面最近的二级标题。"""
    if "uninstall" in name or group == "卸载":
        return "down"
    return "upgrade" if "upgrade" in name or "release-notes" in name or group == "升级" else "up"


#: 由部署身份直接建的栈（CloudFormation 用调用者自己的权限建资源），和每件事里它们经过的阶段。
#: 升级只动控制台主机栈（``host_stack_update.py``，哪个版本要做写在那个版本的升级清单里）。
#: 从零部署五个阶段都算：失败时 CloudFormation 回滚要删；重跑 ``up`` 时地址栈和负载均衡栈走的是更新。
TEMPLATES: dict[str, tuple[str, ...]] = {
    "platform/addresses/addresses.yaml": ("up", "down"),
    # 环境的 VPC：只在新建 VPC 时有这个栈；装进已有的 VPC 时这些动作用不到
    "platform/network/network.yaml": ("up", "down"),
    "platform/buildhost/buildhost.yaml": ("up", "down"),
    "launchpad/infra/ec2/launchpad-host-state.yaml": ("up", "down"),
    "launchpad/infra/ec2/launchpad-cn-ec2.yaml": ("up", "upgrade", "down"),
    "launchpad/infra/ec2/launchpad-console-nlb.yaml": ("up", "down"),
}
ALL_STAGES = ("create", "read", "list", "update", "delete")
HANDLERS = {"up": ALL_STAGES, "upgrade": ALL_STAGES, "down": ("read", "list", "delete")}

#: 三条命令在主机上跑的脚本：用的是主机角色的权限，不是部署身份的，所以不扫。
ON_HOSTS = (
    "coa/scripts/deploy.sh",
    "coa/scripts/cn-inregion-setup.sh",
    "coa/scripts/lib/cdk-context.sh",
    "launchpad/scripts/host-update.sh",
    "launchpad/scripts/attach-interceptor.sh",
    "platform/buildhost/host/fetch-bundle.sh",
    "platform/buildhost/host/fetch-build-inputs.sh",
    "platform/buildhost/host/install-toolchain.sh",
)

#: 三条命令提到、但不算在这三件事里的工具，和原因。
NOT_SCANNED = {
    "coa/e2e-cn/tools/fixtures.py": "验收用的测试数据夹具：只有装过测试数据的环境在卸载前用它删，它自己建的栈按它自己的说明要权限",
}

#: 工具用到的服务（botocore 的名字）。方法名属于哪个服务，只在这些里面找：
#: botocore 以后加了同名操作的新服务，结果不变。客户端写明了服务名的调用不受这张表限制。
UNIVERSE = (
    "apigateway", "bedrock-agentcore", "bedrock-agentcore-control", "cloudformation", "cloudtrail", "cloudwatch", "dynamodb",
    "ec2", "ecr", "ecs", "elbv2", "glue", "iam", "kms", "lakeformation", "lambda", "logs", "neptune", "opensearch", "ram", "rds",
    "s3", "secretsmanager", "service-quotas", "servicediscovery", "ssm", "sts",
)  # fmt: skip

#: 在 Python 里从哪些模块跟进去（只跟被调用的那个函数，不是整个文件）：模块名的根 → 目录。
MODULE_ROOTS = {"app": "launchpad/backend/app", "scripts": "launchpad/scripts"}

#: 变量名 → 服务。只在一个方法名属于几个服务、又看不出客户端是哪来的时候用。
RECEIVERS = {
    "cfn": "cloudformation", "cloudformation": "cloudformation", "ec2": "ec2", "ssm": "ssm", "iam": "iam", "s3": "s3",
    "sts": "sts", "kms": "kms", "logs": "logs", "lam": "lambda", "lambda_": "lambda", "_lambda": "lambda",
    "dynamodb": "dynamodb", "_dynamodb": "dynamodb", "control": "bedrock-agentcore-control", "runtime": "bedrock-agentcore",
    "elb": "elbv2", "secrets": "secretsmanager", "manager": "secretsmanager", "client": "",
}  # fmt: skip

#: 客户端看不出是哪个服务时，按文件定：这个目录下的客户端都是这个服务的。
FILE_SERVICES = {"launchpad/backend/app/services/agentcore/": "bedrock-agentcore-control"}

#: boto3 给 S3 加的传输方法 → 操作。
TRANSFERS = {"upload_file": "PutObject", "upload_fileobj": "PutObject", "download_file": "GetObject", "download_fileobj": "GetObject"}

#: 一个动作带出来的动作：服务拿调用者的身份接着发的调用，代码里看不见。每一条在部署的 CloudTrail 里都看得到。
IMPLIED = {
    "bedrock-agentcore:DeleteGateway": ("bedrock-agentcore:DeleteWorkloadIdentity",),
    "bedrock-agentcore:DeleteAgentRuntime": ("bedrock-agentcore:DeleteWorkloadIdentity",),
    "servicediscovery:DeregisterInstance": ("route53:ChangeResourceRecordSets", "route53:ListResourceRecordSets"),
    "servicediscovery:DeleteService": ("route53:ChangeResourceRecordSets", "route53:ListResourceRecordSets"),
    "elasticloadbalancing:CreateLoadBalancer": ("ec2:DescribeAvailabilityZones", "ec2:GetSecurityGroupsForVpc"),
}

#: 同一类，出处不同：拆除工具自己删（不经栈）的资源里，服务删它时拿调用者的身份接着删的东西。
#: 动作 → (CloudFormation 里同一种资源的类型, 带出来的动作)。类型定义的删除阶段列着这些动作（``reference.json`` 里存着，
#: 有测试对着）；服务授权参考不列这种依赖，只读代码也看不出来。它们落到的东西名字是服务起的，范围在
#: ``policy.NAMED`` 的 ``uninstall`` 里。删除阶段里读的那几个（Get…）是 CloudFormation 自己等资源删完用的，不算。
#: 两种在真实的卸载里都撞到过，被拒的原话里点着带出来的那个动作：删凭据提供方带出删密钥；删运行时带出删端点，
#: 这一次 IAM 判的资源是运行时自己的 ARN。
IMPLIED_BY_TYPE = {
    "bedrock-agentcore:DeleteAgentRuntime": ("AWS::BedrockAgentCore::Runtime", ("bedrock-agentcore:DeleteAgentRuntimeEndpoint",)),
    "bedrock-agentcore:DeleteApiKeyCredentialProvider": ("AWS::BedrockAgentCore::ApiKeyCredentialProvider", ("secretsmanager:DeleteSecret",)),
    "bedrock-agentcore:DeleteOauth2CredentialProvider": ("AWS::BedrockAgentCore::OAuth2CredentialProvider", ("secretsmanager:DeleteSecret",)),
}

#: 一个操作带着（True）或不带（False）某个参数时，IAM 另外要的动作：
#: (服务, 操作) → [(参数, 命令行里的选项, 带着还是不带, 另外要的动作)]。
#: 出处是 AWS 的接口说明里那个参数的文字（botocore 带着这份说明，有测试对着它）。
#: 看不出参数给没给的调用（参数是 ``**`` 展开的、方法被当作可调用对象交出去、翻页器）按“不带”算。
BY_PARAMETER: dict[tuple[str, str], tuple[tuple[str, str, bool, str], ...]] = {
    # 不带栈名就是列出区域里全部的栈：查撞名、拍快照都这么读
    ("cloudformation", "DescribeStacks"): (("StackName", "--stack-name", False, "cloudformation:ListStacks"),),
    ("logs", "CreateLogGroup"): (("tags", "--tags", True, "logs:TagResource"),),
    ("kms", "CreateKey"): (("Tags", "--tags", True, "kms:TagResource"),),
    ("s3", "GetObject"): (("VersionId", "--version-id", True, "s3:GetObjectVersion"),),
}

#: 手写签名的请求（不经 boto3，也不是 ``aws`` 命令）：(文件, 签名用的服务名) → (动作, 发的是什么)。
#: 扫描认得出“这里手签了一个请求”，认不出它是哪个动作，所以每一处都登记在这里；没有登记的会被报出来。
SIGNED = {
    ("integration/scripts/coa_wiring/mcp.py", "bedrock-agentcore"): ("bedrock-agentcore:InvokeGateway", "向网关的 MCP 地址发 JSON-RPC 请求"),
}
#: botocore 里给请求签名的类。
SIGNERS = frozenset({"SigV4Auth", "SigV4QueryAuth", "S3SigV4Auth", "S3SigV4QueryAuth"})

#: 模板里的写法 → CloudFormation 自己替调用者发的查询。
TEMPLATE_LOOKUPS = {
    "AWS::EC2::Image::Id": "ec2:DescribeImages",
    "GetAZs": "ec2:DescribeAvailabilityZones",
    "AWS::SSM::Parameter::Value": "ssm:GetParameters",
    # 参数的类型写成 VPC 或子网的标识时，CloudFormation 建栈、更新之前先查它们在不在
    "AWS::EC2::VPC::Id": "ec2:DescribeVpcs",
    "AWS::EC2::Subnet::Id": "ec2:DescribeSubnets",
}

#: 手册里部署身份的配置名：命令行选项、环境变量、Python 代码块里的三种写法。
DEPLOY_PROFILE = re.compile(r"""(--profile |AWS_PROFILE=|profile_name=["'])lpcoa(?![\w-])""")

#: 手册代码块里用 boto3 资源接口写的几句 → 它们发出的动作。
DOC_SNIPPETS = {
    "object_versions.delete()": ("s3:ListBucketVersions", "s3:DeleteObjectVersion", "s3:DeleteObject"),
    "bucket.delete()": ("s3:DeleteBucket",),
}

#: 脚本里出现这些命令，就要能扮演 CDK 引导栈的角色（部署、查找、发布文件）。
CDK_COMMANDS = re.compile(r"\bcdk\s+(destroy|deploy|ls|diff|synth)\b")

#: 与某个服务的操作同名的日常方法（正则的 ``search``、各处自己的 ``verify``）：接收者认不出时不报。
EVERYDAY = frozenset({"search", "verify"})

#: 方法名恰好和某个服务的操作同名、但不是 AWS 调用的：(文件, 方法名) → 是什么。
NOT_AWS = {
    ("launchpad/backend/app/core/secret_mask.py", "get_secret_value"): "pydantic 的 SecretStr，不是 Secrets Manager",
    ("integration/deploy/lpcoa_deploy/up.py", "search"): "正则",
    ("integration/deploy/lpcoa_deploy/upgrade.py", "verify"): "步骤自己的核对函数",
    ("integration/scripts/coa_wiring/steps.py", "search"): "正则",
    ("integration/scripts/coa_wiring/steps.py", "disable"): "接线工具自己的初始化函数封装",
    ("integration/scripts/coa_wiring/steps.py", "list_targets"): "接线工具自己的封装（调用在 gateway.py 里）",
    ("integration/acceptance/lpcoa_acceptance/identity.py", "get_user"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items.py", "get_user"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items.py", "delete_user"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items.py", "get_account"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items.py", "invoke"): "验收工具对控制台接口的封装（HTTP 请求，不是 AWS 调用）",
    ("integration/acceptance/lpcoa_acceptance/items.py", "create_model"): "验收工具对控制台接口的封装（HTTP 请求，不是 AWS 调用）",
    ("integration/acceptance/lpcoa_acceptance/items_more.py", "delete_user"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items_more.py", "invoke"): "验收工具对控制台接口的封装（HTTP 请求，不是 AWS 调用）",
    ("integration/acceptance/lpcoa_acceptance/items_sso.py", "get_account"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
    ("integration/acceptance/lpcoa_acceptance/items_sso.py", "get_user"): "验收工具对统一登录管理函数的封装（调用在它的 aws.py 里，是 lambda:InvokeFunction）",
}

#: 命令行的高层命令 → 它发出的操作。
CLI_HIGH_LEVEL = {
    # 大文件分段上传，中断时要放弃已传的段
    ("s3", "cp"): ("s3", ("GetObject", "PutObject", "ListBucket", "AbortMultipartUpload")),
    ("s3", "sync"): ("s3", ("GetObject", "PutObject", "ListBucket", "AbortMultipartUpload")),
    ("s3", "ls"): ("s3", ("ListBucket",)),
    ("s3", "rm"): ("s3", ("DeleteObject", "ListBucket")),
    ("s3", "rb"): ("s3", ("DeleteBucket",)),
    ("s3", "mb"): ("s3", ("CreateBucket",)),
    ("cloudformation", "deploy"): (
        "cloudformation",
        ("CreateChangeSet", "DescribeChangeSet", "ExecuteChangeSet", "DescribeStacks", "GetTemplateSummary"),
    ),
    ("ecr", "get-login-password"): ("ecr", ("GetAuthorizationToken",)),
}
CLI_SERVICES = {"s3api": "s3"}

#: 操作 → IAM 动作，名字不一样的那些。
ACTION_NAMES = {
    ("s3", "HeadBucket"): "ListBucket",
    ("s3", "HeadObject"): "GetObject",
    ("s3", "ListObjectsV2"): "ListBucket",
    ("s3", "ListObjects"): "ListBucket",
    ("s3", "ListObjectVersions"): "ListBucketVersions",
    ("s3", "DeleteObjects"): "DeleteObject",
    ("s3", "PutPublicAccessBlock"): "PutBucketPublicAccessBlock",
    ("s3", "GetPublicAccessBlock"): "GetBucketPublicAccessBlock",
    ("s3", "PutBucketEncryption"): "PutEncryptionConfiguration",
    ("s3", "GetBucketEncryption"): "GetEncryptionConfiguration",
    ("s3", "PutBucketLifecycleConfiguration"): "PutLifecycleConfiguration",
    ("lambda", "Invoke"): "InvokeFunction",
    ("apigateway", "GetAccount"): "GET",
}
#: 服务 → IAM 动作的前缀，和签名用的名字不一样的那些。
PREFIXES = {"cloudwatch": "cloudwatch", "resourcegroupstaggingapi": "tag"}


@dataclass
class Found:
    """一个动作：哪几件事要它，哪里看出来的。"""

    tasks: set[str] = field(default_factory=set)
    evidence: set[str] = field(default_factory=set)


class Catalog:
    """botocore 的服务定义：方法名、命令名 → 操作。"""

    def __init__(self) -> None:
        self._session = botocore.session.get_session()
        self.services = set(self._session.get_available_services())
        self._models: dict[str, object] = {}
        self._methods: dict[str, dict[str, str]] | None = None

    def model(self, service: str):
        if service not in self._models:
            self._models[service] = self._session.get_service_model(service)
        return self._models[service]

    def operation(self, service: str, name: str) -> str | None:
        """``name`` 可以是操作名、方法名或命令行的命令名。"""
        wanted = name.replace("-", "").replace("_", "").lower()
        for operation in self.model(service).operation_names:
            if operation.lower() == wanted:
                return operation
        return None

    def method(self, service: str, name: str) -> str | None:
        """``service`` 的客户端方法 ``name`` 对应的操作。"""
        if service not in self.services:
            return None
        return next((operation for operation in self.model(service).operation_names if xform_name(operation) == name), None)

    def waiter(self, service: str, name: str) -> str | None:
        try:
            waiters = self._session.get_waiter_model(service)
        except Exception:  # noqa: BLE001 - 这个服务没有等待器
            return None
        wanted = name.replace("-", "").replace("_", "").lower()
        for waiter in waiters.waiter_names:
            if waiter.lower() == wanted:
                return waiters.get_waiter(waiter).operation
        return None

    def services_with(self, method: str) -> dict[str, str]:
        if self._methods is None:
            self._methods = {}
            for service in UNIVERSE:
                for operation in self.model(service).operation_names:
                    self._methods.setdefault(xform_name(operation), {})[service] = operation
        return self._methods.get(method, {})

    def action(self, service: str, operation: str) -> str:
        prefix = PREFIXES.get(service) or self.model(service).metadata.get("signingName") or self.model(service).endpoint_prefix
        return f"{prefix}:{ACTION_NAMES.get((service, operation), operation)}"


class Scan:
    def __init__(self, repo: Path = REPO) -> None:
        self.repo = repo
        self.catalog = Catalog()
        self.found: dict[str, Found] = {}
        #: 认不出是哪个服务的调用：(文件, 行, 方法名, 候选服务)。应当是空的。
        self.unresolved: list[tuple[str, int, str, tuple[str, ...]]] = []
        self._modules: dict[Path, ast.Module] = {}

    # ---- 记一笔 -----------------------------------------------------------------------------------

    def add(self, task: str, service: str, operation: str, where: str, given: frozenset[str] | set[str] | None = None, *, waits: bool = False) -> None:
        """记下一次调用。``given``：这次调用带着的参数名或命令行选项；``None`` 是看不出来。

        ``waits``：这个操作是等待器替调用者发的。等待器等的是点了名的那一个资源，按参数另外要的动作不算。
        """
        entry = self.found.setdefault(self.catalog.action(service, operation), Found())
        entry.tasks.add(task)
        entry.evidence.add(where)
        for parameter, option, when_given, action in () if waits else BY_PARAMETER.get((service, operation), ()):
            has = None if given is None else parameter in given or option in given
            if has is when_given or (has is None and not when_given):
                # 来源不带行号：清单只记到文件
                self.add_action(task, action, f"{where.rsplit(':', 1)[0] if re.search(r':\d+$', where) else where} {operation} {'带着' if when_given else '不带'} {parameter}")

    def add_action(self, task: str, action: str, where: str) -> None:
        entry = self.found.setdefault(action, Found())
        entry.tasks.add(task)
        entry.evidence.add(where)

    def _name(self, path: Path) -> str:
        return path.relative_to(self.repo).as_posix() if path.is_relative_to(self.repo) else path.as_posix()

    def files(self, patterns: tuple[str, ...]) -> list[Path]:
        paths: list[Path] = []
        for pattern in patterns:
            matched = sorted(self.repo.glob(pattern))
            if not matched:
                raise SystemExit(f"{pattern}: 没有匹配到文件（SOURCES 要跟着仓库改）")
            paths.extend(matched)
        return paths

    # ---- 命令行 ------------------------------------------------------------------------------------

    def cli(self, task: str, service: str, command: str, rest: tuple[str, ...], where: str, given: frozenset[str] | set[str] | None = None) -> bool:
        """``aws <service> <command>``。认得就记下并返回 True。``given``：这条命令带着的选项或参数名。"""
        if (service, command) in CLI_HIGH_LEVEL:
            target, operations = CLI_HIGH_LEVEL[(service, command)]
            for operation in operations:
                self.add(task, target, operation, where, given)
            return True
        service = CLI_SERVICES.get(service, service)
        if service not in self.catalog.services:
            return False
        waits = command == "wait" and bool(rest)
        operation = self.catalog.waiter(service, rest[0]) if waits else self.catalog.operation(service, command)
        if not operation:
            return False
        self.add(task, service, operation, where, given, waits=waits)
        return True

    _CLI_TEXT = re.compile(r"(?<![\w./-])aws\s+([a-z0-9-]+)\s+([a-z0-9-]+)(?:\s+([a-z0-9-]+))?")
    _OPTION = re.compile(r"(?<![\w-])--[a-z0-9][a-z0-9-]*")

    def cli_text(self, task: str, text: str, where: str) -> None:
        """文字里的 ``aws <服务> <命令>``。一条命令带着的选项：从它起到下一条 ``aws`` 命令或这一行结束。"""
        matches = list(self._CLI_TEXT.finditer(text))
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            line_end = text.find("\n", match.end(2), end)
            options = frozenset(self._OPTION.findall(text[match.end(2) : end if line_end < 0 else line_end]))
            self.cli(task, match.group(1), match.group(2), (match.group(3) or "",), where, options)

    def shell(self, task: str, path: Path) -> None:
        relative = self._name(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            if not line.lstrip().startswith("#"):
                # 一条命令用反斜杠折了行：选项可能在下面几行
                whole, following = line, number
                while whole.rstrip().endswith("\\") and following < len(lines):
                    whole = whole.rstrip()[:-1] + " " + lines[following].strip()
                    following += 1
                command = self._CLI_TEXT.search(line)
                self.cli_text(task, whole if command else line, f"{relative}:{number}")
                if CDK_COMMANDS.search(line):
                    self.add_action(task, "sts:AssumeRole", f"{relative}:{number} cdk")

    _BLOCK = re.compile(r"^```sh\n(.*?)^```", re.M | re.S)

    def doc(self, path: Path, task: str | None = None) -> None:
        """手册里以部署身份敲的命令：带着 ``--profile lpcoa`` 的 ``aws …``。

        别的配置名（管理员的 ``lpcoa-admin``）和不带配置名的（在主机上敲的，用主机的角色）不算。
        算哪件事的，由篇名和命令上面最近的二级标题定（``guide_task``）；给了 ``task`` 就都算它的。
        """
        relative = self._name(path)
        text = path.read_text(encoding="utf-8")
        blocks = [(block.start(), block.end()) for block in self._BLOCK.finditer(text)]
        groups = [
            (match.start(), match.group(1).strip())
            for match in re.finditer(r"^## (.+)$", text, re.M)
            if not any(start <= match.start() < end for start, end in blocks)  # 代码块里的 ## 是注释
        ]

        def owner(position: int) -> str:
            title = next((title for offset, title in reversed(groups) if offset < position), "")
            return task or guide_task(path.name, title)

        for block in self._BLOCK.finditer(text):
            line = text.count("\n", 0, block.start()) + 2
            for command in block.group(1).replace("\\\n", " ").splitlines():
                if DEPLOY_PROFILE.search(command):
                    self.cli_text(owner(block.start()), command, f"{relative}:{line}")
            for snippet, implied in DOC_SNIPPETS.items():
                if snippet in block.group(1) and DEPLOY_PROFILE.search(block.group(1)):
                    for action in implied:
                        self.add_action(owner(block.start()), action, f"{relative}:{line}")
        for match in re.finditer(r"`(aws [^`]+)`", text):
            if DEPLOY_PROFILE.search(match.group(1)):
                self.cli_text(owner(match.start()), match.group(1), f"{relative}:{text.count(chr(10), 0, match.start()) + 1}")

    # ---- Python ------------------------------------------------------------------------------------

    def module(self, path: Path) -> ast.Module:
        if path not in self._modules:
            self._modules[path] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        return self._modules[path]

    def python(self, task: str, path: Path) -> None:
        tree = self.module(path)
        self._body(task, path, tree, tree, set())

    def _imports(self, tree: ast.Module) -> dict[str, tuple[Path, str | None]]:
        """本文件里的名字 → (仓库里的模块文件, 模块里的名字或 None 表示整个模块)。只认 MODULE_ROOTS 下的。"""
        names: dict[str, tuple[Path, str | None]] = {}

        def locate(dotted: str) -> Path | None:
            root, _, rest = dotted.partition(".")
            if root not in MODULE_ROOTS:
                return None
            base = self.repo / MODULE_ROOTS[root] / rest.replace(".", "/") if rest else self.repo / MODULE_ROOTS[root]
            for candidate in (base.with_suffix(".py"), base / "__init__.py"):
                if candidate.is_file():
                    return candidate
            return None

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    whole = locate(f"{node.module}.{alias.name}")
                    if whole:
                        names[alias.asname or alias.name] = (whole, None)
                    elif locate(node.module):
                        names[alias.asname or alias.name] = (locate(node.module), alias.name)  # type: ignore[assignment]
        return names

    def _body(self, task: str, path: Path, tree: ast.Module, scope: ast.AST, seen: set[tuple[Path, str]]) -> None:
        relative = self._name(path)
        imports = self._imports(tree)
        functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        clients = self._clients(tree) | self._clients(scope)

        def follow(target: Path, name: str) -> None:
            if (target, name) in seen:
                return
            seen.add((target, name))
            other = self.module(target)
            for node in other.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    self._body(task, target, other, node, seen)

        dynamic: set[str] = set()
        for node in ast.walk(scope):
            if isinstance(node, ast.List) and len(node.elts) >= 2:
                # ["aws", "s3", "cp", …] 和 ["rds", "describe-db-instances", …]
                words = []
                for item in node.elts[:4]:
                    if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
                        break
                    words.append(item.value)
                if words[:1] == ["aws"]:
                    words = words[1:]
                if len(words) >= 2 and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)+|cp|ls|rm|rb|mb|sync|wait", words[1]):
                    options = {item.value for item in node.elts if isinstance(item, ast.Constant) and isinstance(item.value, str) and item.value.startswith("--")}
                    self.cli(task, words[0], words[1], tuple(words[2:]), f"{relative}:{node.lineno}", options)
            if isinstance(node, ast.Dict):
                # 只读调用的允许清单：{"服务": frozenset({"操作", …}), …}
                for key, value in zip(node.keys, node.values):
                    names = value.args[0] if isinstance(value, ast.Call) and value.args else value
                    if isinstance(key, ast.Constant) and key.value in self.catalog.services and isinstance(names, ast.Set):
                        for item in names.elts:
                            if isinstance(item, ast.Constant) and self.catalog.operation(str(key.value), str(item.value)):
                                self.add(task, str(key.value), str(self.catalog.operation(str(key.value), str(item.value))), f"{relative}:{item.lineno}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "aws " in node.value:
                self.cli_text(task, node.value, f"{relative}:{node.lineno}")
            if not isinstance(node, ast.Call):
                continue
            where = f"{relative}:{node.lineno}"
            # 这次调用带着哪些参数：关键字的名字，和字面量里的命令行选项。有 ** 展开的看不出来
            given: set[str] | None = {keyword.arg for keyword in node.keywords if keyword.arg}
            given |= {item.value for item in node.args if isinstance(item, ast.Constant) and isinstance(item.value, str) and item.value.startswith("--")}
            if any(keyword.arg is None for keyword in node.keywords):
                given = None
            # SigV4Auth(凭证, "服务", 区域)：手写签名的请求
            signer = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if signer in SIGNERS:
                signed = next((item.value for item in node.args[1:2] if isinstance(item, ast.Constant) and isinstance(item.value, str)), "?")
                if (relative, signed) in SIGNED:
                    self.add_action(task, SIGNED[(relative, signed)][0], f"{relative} 手写签名的请求")
                else:
                    self.unresolved.append((relative, node.lineno, f"手写签名的请求（{signed}）", ()))
                continue
            # pages(cfn.describe_stacks, "Stacks")：方法被当作可调用对象交出去，由别的函数来调
            for item in [*node.args, *(keyword.value for keyword in node.keywords)]:
                if isinstance(item, ast.Attribute):
                    owner = self._service(item.value, clients)
                    handed = self.catalog.method(owner, item.attr) if owner else None
                    if owner and handed:
                        self.add(task, owner, handed, where)
            # aws("cloudformation", "describe-stacks", …)、_json(aws, "ec2", "describe-addresses", …)、
            # reader.call("ec2", "DescribeVpcs", …)：服务和命令是挨着的两个字面量，在第一或第二个参数起
            texts = [item.value if isinstance(item, ast.Constant) and isinstance(item.value, str) else None for item in node.args[:5]]
            start = next((index for index in (0, 1) if index < len(texts) and texts[index] is not None), None)
            # read("stacks", "cloudformation", "DescribeStacks", …)：前面先有一个不是服务名的字面量
            if start is not None and start + 2 < len(texts) and texts[start + 1] in self.catalog.services and str(texts[start]) not in self.catalog.services:
                start += 1
            if start is not None and start + 1 < len(texts):
                service, command = str(texts[start]), texts[start + 1]
                if command is None and CLI_SERVICES.get(service, service) in self.catalog.services and start + 1 < len(node.args):
                    dynamic.add(CLI_SERVICES.get(service, service))  # aws("ec2", operation, …)：命令是变量
                elif command is not None and self.cli(task, service, command, tuple(text or "" for text in texts[start + 2 :]), where, given):
                    continue
            # _paginate(client, "list_gateways", …)：方法名是字符串参数，前一个参数是客户端
            for index in range(1, min(len(node.args), 3)):
                item = node.args[index]
                if isinstance(item, ast.Constant) and isinstance(item.value, str) and "_" in item.value:
                    named = self.catalog.services_with(item.value)
                    hint = self._service(node.args[index - 1], clients)
                    if hint == "":
                        hint = next((name for prefix, name in FILE_SERVICES.items() if relative.startswith(prefix)), "")
                    if named and hint in named:
                        self.add(task, hint, named[hint], where)
                    elif named and hint == "" and len(named) == 1:
                        self.add(task, next(iter(named)), next(iter(named.values())), where)
                    elif named and hint is not None:
                        self.unresolved.append((relative, node.lineno, item.value, tuple(sorted(named))[:6]))
            function = node.func
            if isinstance(function, ast.Name) and scope is not tree and function.id in functions:
                follow(path, function.id)
            if isinstance(function, ast.Name) and function.id in imports and imports[function.id][1]:
                follow(imports[function.id][0], str(imports[function.id][1]))
            if not isinstance(function, ast.Attribute):
                continue
            if isinstance(function.value, ast.Name) and function.value.id in imports:
                target, inner = imports[function.value.id]
                if inner is None:
                    follow(target, function.attr)
                    continue
            method = function.attr
            receiver: ast.AST = function.value
            if method in ("get_paginator", "get_waiter", "can_paginate") and node.args and isinstance(node.args[0], ast.Constant):
                method = str(node.args[0].value)
                waits = function.attr == "get_waiter"
            else:
                waits = False
            if method in TRANSFERS:
                self.add(task, "s3", TRANSFERS[method], where)
                continue
            candidates = self.catalog.services_with(method)
            service = self._service(receiver, clients)
            if service == "":
                service = next((name for prefix, name in FILE_SERVICES.items() if relative.startswith(prefix)), "")
            if waits:
                operation = self.catalog.waiter(service, method) if service else None
                if service and operation:
                    self.add(task, service, operation, where, waits=True)
                else:
                    self.unresolved.append((relative, node.lineno, f"waiter {method}", ()))
                continue
            if (relative, method) in NOT_AWS:
                continue
            direct = self.catalog.method(service, method) if service else None
            passed = None if function.attr in ("get_paginator", "get_waiter", "can_paginate") else given
            if service and direct:
                self.add(task, service, direct, where, passed)  # 客户端写明了服务：不受 UNIVERSE 限制
            elif not candidates:
                continue
            elif len(candidates) == 1 and service is not None:
                only = next(iter(candidates))
                self.add(task, only, candidates[only], where, passed)
            elif method not in EVERYDAY:
                # 看不出接收者是不是客户端，方法名却是某个服务的操作：报出来，由人登记在 NOT_AWS 或 RECEIVERS 里
                self.unresolved.append((relative, node.lineno, method, tuple(sorted(candidates))[:6]))

        # 命令是变量的调用：这个范围里凡是这个服务的命令名或等待器名的字面量都算
        for node in ast.walk(scope) if dynamic else ():
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"[a-z]+(-[a-z0-9]+)+", node.value):
                for service in dynamic:
                    operation = self.catalog.operation(service, node.value) or self.catalog.waiter(service, node.value)
                    if operation:
                        self.add(task, service, operation, f"{relative}:{node.lineno}")

    def _clients(self, scope: ast.AST) -> dict[str, str]:
        """``名字 = …client("服务")…`` 这样的赋值：名字 → 服务。"""
        names: dict[str, str] = {}
        for node in ast.walk(scope):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target, value = node.targets[0], node.value
            if isinstance(target, ast.Name):
                service = self._literal_service(value)
                if service:
                    names[target.id] = service
            elif isinstance(target, ast.Tuple) and isinstance(value, ast.GeneratorExp):
                source = value.generators[0].iter
                if isinstance(source, ast.Tuple) and len(source.elts) == len(target.elts):
                    for name, item in zip(target.elts, source.elts):
                        if isinstance(name, ast.Name) and isinstance(item, ast.Constant) and item.value in self.catalog.services:
                            names[name.id] = item.value
        return names

    def _literal_service(self, node: ast.AST) -> str | None:
        """表达式是一次带着服务名字面量的调用（``session.client("ssm")``、``_client(options, "ssm")``）时，那个服务。"""
        if isinstance(node, ast.Call):
            for argument in node.args:
                if isinstance(argument, ast.Constant) and argument.value in self.catalog.services:
                    return argument.value
        return None

    def _service(self, receiver: ast.AST, clients: dict[str, str]) -> str | None:
        """方法的接收者是哪个服务的客户端。``""`` 表示是客户端但看不出服务，``None`` 表示看不出是客户端。"""
        literal = self._literal_service(receiver)
        if literal:
            return literal
        name = receiver.id if isinstance(receiver, ast.Name) else receiver.attr if isinstance(receiver, ast.Attribute) else None
        if name is None:
            return None
        if name in clients:
            return clients[name]
        return RECEIVERS.get(name, RECEIVERS.get(name.lstrip("_")))

    # ---- 模板 --------------------------------------------------------------------------------------

    _TYPE = re.compile(r"^\s+Type:\s*[\"']?((?:AWS|Custom)::[A-Za-z0-9]+::[A-Za-z0-9]+)[\"']?\s*$", re.M)

    def resource_types(self, template: str) -> list[str]:
        text = (self.repo / template).read_text(encoding="utf-8")
        # 参数的类型（AWS::EC2::Image::Id 之类）有四段，正则只认三段的资源类型
        return sorted(set(self._TYPE.findall(text)))

    def templates(self, handlers: dict[str, dict[str, list[str]]]) -> list[str]:
        """模板里的资源类型要的动作。返回 ``reference.json`` 里没有的类型（应当是空的）。"""
        missing: list[str] = []
        for template, tasks in TEMPLATES.items():
            text = (self.repo / template).read_text(encoding="utf-8")
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            for marker, action in TEMPLATE_LOOKUPS.items():
                if marker in code:
                    for task in tasks:
                        self.add_action(task, action, f"{template} {marker}")
            for kind in self.resource_types(template):
                if kind not in handlers:
                    missing.append(kind)
                    continue
                for task in tasks:
                    for handler in HANDLERS[task]:
                        for action in handlers[kind].get(handler, ()):
                            self.add_action(task, action, f"{template} {kind} {handler}")
        return sorted(set(missing))

    # ---- 全部 --------------------------------------------------------------------------------------

    def run(self, handlers: dict[str, dict[str, list[str]]]) -> list[str]:
        for task in TASKS:
            for path in self.files(SOURCES[task]["python"]):
                self.python(task, path)
            for path in self.files(SOURCES[task]["shell"]):
                self.shell(task, path)
        for path in self.files((GUIDE,)):
            self.doc(path)
        missing = self.templates(handlers)
        for action, implied in IMPLIED.items():
            for task in sorted(self.found[action].tasks) if action in self.found else ():
                for other in implied:
                    self.add_action(task, other, f"随 {action}（真实部署的 CloudTrail）")
        for action, (kind, implied) in IMPLIED_BY_TYPE.items():
            for task in sorted(self.found[action].tasks) if action in self.found else ():
                for other in implied:
                    self.add_action(task, other, f"随 {action}（{kind} 的删除阶段）")
        return missing
