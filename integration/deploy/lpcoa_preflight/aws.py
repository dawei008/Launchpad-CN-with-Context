"""只读调用：允许清单、演练与执行、输出里抹掉账号 ID。

本工具对账号只做读取。能发出的调用是下面这张封闭的清单，清单之外的调用在发出之前就被拒绝；
清单里每个操作都以 Describe、List 或 Get 开头，并且不是读取密钥值、参数值、对象内容或日志内容的那几个
（测试里钉住了这两条）。演练模式（不带 ``--execute``）下不创建任何客户端，只把将要发出的调用记下来。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable
from typing import Any

#: 服务 → 允许的操作。新增一项之前先确认它不返回任何密钥的值。
READ_ONLY_OPERATIONS: dict[str, frozenset[str]] = {
    "sts": frozenset({"GetCallerIdentity"}),
    # ListStackResources 只有逻辑名、物理名、类型、状态；GetTemplate 不在清单里
    "cloudformation": frozenset({"DescribeStacks", "ListStackResources"}),
    # DescribeVolumes：卷的设置和挂在哪台实例上。DescribeInstanceAttribute 在这里只问终止保护这一项
    # （steps.py 里写死 Attribute=disableApiTermination）；它也能读启动脚本，新加用法之前先想清楚
    "ec2": frozenset(
        {
            "DescribeAddresses", "DescribeInstances", "DescribeVpcs", "DescribeVolumes", "DescribeInstanceAttribute",
            "DescribeVpcAttribute", "DescribeSubnets", "DescribeVpcEndpoints", "DescribeAvailabilityZones", "DescribeNatGateways",
        }
    ),  # fmt: skip
    "ecs": frozenset({"DescribeServices"}),
    "service-quotas": frozenset({"GetServiceQuota"}),
    # DescribeDeliverySources、DescribeDeliveries：日志投递的配置（哪个资源、哪种日志、投到哪）；不返回任何一行日志
    "logs": frozenset({"DescribeResourcePolicies", "DescribeLogGroups", "DescribeDeliverySources", "DescribeDeliveries"}),
    # 只有元数据（名字、类型、修改时间）；GetParameter 一类不在清单里
    "ssm": frozenset({"DescribeParameters", "DescribeInstanceInformation"}),
    # 只有元数据；GetSecretValue 不在清单里
    "secretsmanager": frozenset({"DescribeSecret"}),
    # 桶在不在、在哪个区域；GetObject、ListObjectsV2 不在清单里
    "s3": frozenset({"GetBucketLocation"}),
    "iam": frozenset({"GetRole"}),
    "dynamodb": frozenset({"DescribeTable"}),
    # 只读设置（这里用到的是删除保护）；应答里有主用户名和口令密钥的 ARN，没有口令
    "rds": frozenset({"DescribeDBInstances"}),
    "neptune": frozenset({"DescribeDBClusters"}),
    "cloudwatch": frozenset({"DescribeAlarms"}),
    "apigateway": frozenset({"GetAccount"}),
    "lakeformation": frozenset({"GetDataLakeSettings"}),
    "bedrock-agentcore-control": frozenset(
        {
            "ListAgentRuntimes",
            "ListGateways",
            "GetGateway",
            "ListGatewayTargets",
            "ListApiKeyCredentialProviders",
            "ListWorkloadIdentities",
            "GetResourcePolicy",
        }
    ),
}

#: 即使以 Get/List/Describe 开头也永远不进清单的：它们返回密钥、参数、对象或日志的内容。
NEVER = frozenset(
    {
        "GetSecretValue", "BatchGetSecretValue", "GetParameter", "GetParameters", "GetParametersByPath",
        "GetParameterHistory", "GetObject", "GetLogEvents", "GetFunction", "GetFunctionConfiguration",
        "ListFunctions", "GetAuthorizationToken", "GetSessionToken", "GetItem", "GetPasswordData",
        "GetResourceApiKey", "GetWorkloadAccessToken", "GetAgentRuntime",
    }
)  # fmt: skip

_READ_PREFIX = re.compile(r"^(Describe|List|Get)[A-Z]")
_TWELVE_DIGITS = re.compile(r"(?<!\d)\d{12}(?!\d)")
ACCOUNT_PLACEHOLDER = "<ACCOUNT_ID>"


class NotReadOnly(Exception):  # noqa: N818
    """试图发出允许清单之外的调用。这是本工具自己的缺陷，不是运行环境的问题。"""


class AwsError(Exception):
    """一次只读调用报错。``code`` 是服务给的错误码。"""

    def __init__(self, service: str, operation: str, code: str, message: str) -> None:
        super().__init__(f"{service}:{operation} 报错 {code}: {message}")
        self.service, self.operation, self.code, self.message = service, operation, code, message


class Redactor:
    """输出前抹掉账号 ID：已知的账号逐字替换，另外任何单独成段的 12 位数字也替换。"""

    def __init__(self, accounts: set[str] | None = None) -> None:
        self.accounts: set[str] = set(accounts or ())

    def add(self, account: str | None) -> None:
        if account and re.fullmatch(r"\d{12}", account):
            self.accounts.add(account)

    def text(self, text: str) -> str:
        for account in self.accounts:
            text = text.replace(account, ACCOUNT_PLACEHOLDER)
        return _TWELVE_DIGITS.sub(ACCOUNT_PLACEHOLDER, text)

    def data(self, value: Any) -> Any:
        """把任意 JSON 样的数据抹一遍（键和值都抹）。"""
        return json.loads(self.text(json.dumps(plain(value), ensure_ascii=False)))


def plain(value: Any) -> Any:
    """把调用结果变成只含 JSON 类型的数据（时间变成 ISO 字符串）。"""
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(item) for item in value]
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if value.tzinfo else value.isoformat(timespec="seconds")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def require_read_only(service: str, operation: str) -> None:
    if operation in NEVER or not _READ_PREFIX.match(operation) or operation not in READ_ONLY_OPERATIONS.get(service, ()):
        raise NotReadOnly(f"{service}:{operation} 不在只读调用的允许清单里")


def snake(operation: str) -> str:
    """操作名 → 客户端的方法名，连写的大写缩写算一个词（``DescribeDBInstances`` → ``describe_db_instances``）。"""
    words = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", operation)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", words).lower()


ClientFactory = Callable[[str], Any]


class Reader:
    """发出只读调用，或者（演练）只记下将要发出的调用。

    ``clients`` 是“服务名 → 客户端”的工厂，只有执行模式才会被调用；演练模式下它是 ``None``。
    """

    def __init__(self, *, region: str, clients: ClientFactory | None, redactor: Redactor) -> None:
        self.region = region
        self.planning = clients is None
        self._clients = clients
        self._cache: dict[str, Any] = {}
        self.redactor = redactor
        #: 每次调用一行：``服务:操作 {参数}``。演练时是计划，执行时是实际发出的。
        self.calls: list[str] = []
        #: 演练时说明“还会有哪些依赖前一次结果的调用”。
        self.notes: list[str] = []

    def describe(self, service: str, operation: str, params: dict[str, Any]) -> str:
        return self.redactor.text(f"{service}:{operation} {json.dumps(params, ensure_ascii=False, sort_keys=True)}")

    def follow_up(self, note: str) -> None:
        if self.planning:
            self.notes.append(note)

    def call(self, service: str, operation: str, *, key: str | None = None, **params: Any) -> Any:
        """发一次只读调用。演练时返回 ``None``。

        给了 ``key`` 就把所有分页里这个键下的列表接起来返回；不给就返回整个应答。
        """
        require_read_only(service, operation)
        self.calls.append(self.describe(service, operation, params))
        if self._clients is None:
            return None
        client = self._cache.get(service)
        if client is None:
            client = self._cache[service] = self._clients(service)
        method = snake(operation)
        try:
            if key is not None and client.can_paginate(method):
                rows: list[Any] = []
                for page in client.get_paginator(method).paginate(**params):
                    rows.extend(page.get(key) or [])
                return plain(rows)
            response = getattr(client, method)(**params)
        except Exception as error:  # noqa: BLE001 - botocore 的错误类型只在执行模式下才导入
            details = getattr(error, "response", None)
            if not isinstance(details, dict):
                raise AwsError(service, operation, type(error).__name__, self.redactor.text(str(error))) from error
            failure = details.get("Error") or {}
            raise AwsError(
                service, operation, str(failure.get("Code", "?")), self.redactor.text(str(failure.get("Message", "")))
            ) from error
        response = plain(response)
        return (response.get(key) or []) if key is not None else response

    def optional(self, service: str, operation: str, *, missing: tuple[str, ...], key: str | None = None, **params: Any) -> Any:
        """同 ``call``，但错误码或错误文字命中 ``missing`` 时返回 ``None``（表示“没有这个东西”）。"""
        try:
            return self.call(service, operation, key=key, **params)
        except AwsError as error:
            if error.code in missing or any(marker in error.message for marker in missing):
                return None
            raise


def boto3_clients(*, profile: str | None, region: str) -> ClientFactory:
    """真实的客户端工厂。只有执行模式会走到这里，所以 boto3 在这里才导入。"""
    import boto3  # noqa: PLC0415

    session = boto3.Session(profile_name=profile, region_name=region) if profile else boto3.Session(region_name=region)
    return lambda service: session.client(service, region_name=region)
