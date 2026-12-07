"""账户的部署前后快照与比对。全部只读。

快照记下区域里全部的栈、网关及其目标、runtime，以及账号级共享项。每一项按名字归到
“这套环境的”（名字带变量文件里的前缀或环境名；CDK 生成的 Logs 资源策略名没有分隔符，按建它的栈归，见
``GENERATED_NAME_SECTIONS``）或“原有的”（其余全部）。部署后再拍一次，``compare`` 的标准是：

- 原有的每一项逐项相同，一项不少；
- 多出来的每一项都归得到这套环境名下。

VPC 一节不按名字归：一个 VPC 属于这套环境，当且仅当它带着 CloudFormation 写的栈名标签、那个栈是这套环境的
（环境的 VPC 栈建的那一个）。装进已有的 VPC 时那个 VPC 是“原有的”，部署之后一个 VPC 都不该多出来。

快照文件里没有账号 ID（写之前抹掉），也不记公网地址；它仍然含账户里别的资源的名字，所以拒绝写进 git 仓库。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from . import TOOL
from .aws import AwsError, Reader
from .guard import Names
from .steps import CP

#: 默认部署的 COA 的告警名前缀。只读它们的状态，只作参考：这套环境出故障时它们可能跟着变，不算“原有的被改动”。
FROZEN_ALARM_PREFIX = "coa-dev-"
#: 只作参考、有差异不算失败的那几节。
INFORMATIONAL = frozenset({"frozen_alarm_states"})
#: Launchpad 环境的模型密钥参数：名字里含这一段的 SSM 参数，只记元数据。
MODEL_KEY_PARAMETER_MARK = "-api-key"

#: 名字由 CDK 生成、不带分隔符的那几节。CDK 给没有显式名字的资源起名（``Names.uniqueId``）是把构造路径的每一段
#: 去掉字母数字以外的字符后连写，再加 8 位哈希；路径的第一段是栈的名字。所以 ``coa3-v3-ontology`` 栈建的
#: Logs 资源策略叫 ``coa3v3ontology…``，按“名字以 <前缀>-<环境>- 开头”的规则归不到这套环境名下，
#: compare 会把它列进“说不清归属”。
GENERATED_NAME_SECTIONS = frozenset({"logs_resource_policies"})
_NOT_ALPHANUMERIC = re.compile(r"[^A-Za-z0-9]")
#: CloudFormation 给它建的资源写的标签：``aws:`` 开头的标签用户写不了，Name 标签谁都写得了。
STACK_TAG = "aws:cloudformation:stack-name"
#: 部署前的快照里可以没有的节 → 说明。部署前的快照没有这一节时（拍它的工具不记这一节），
#: 这一节不比，在结果里说明；别的节照比。部署后的快照里没有它，或者部署前读它失败过，仍然算没读到。
MAY_BE_ABSENT_BEFORE = {"vpcs": "部署前的快照里没有这一节：拍它的工具不记这一节"}

FORMAT = 1


def _name(arn: str | None) -> str | None:
    """ARN 的最后一段。快照里不留整条 ARN。"""
    return None if not arn else str(arn).rsplit("/", 1)[-1]


class _Sections:
    def __init__(self, reader: Reader) -> None:
        self.reader = reader
        self.sections: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, str] = {}

    def read(self, section: str, service: str, operation: str, *, key: str | None = None, **params: Any) -> Any:
        """读一次；出错时记进 ``errors`` 并返回 ``None``，不中断整张快照。"""
        try:
            return self.reader.call(service, operation, key=key, **params)
        except AwsError as error:
            self.errors[section] = f"{error.service}:{error.operation} {error.code}"
            return None


def take(reader: Reader, names: Names) -> dict[str, Any]:
    """拍一张快照。演练模式下只把调用记进 ``reader``，返回的快照是空的。"""
    s = _Sections(reader)

    stacks = s.read("stacks", "cloudformation", "DescribeStacks", key="Stacks")
    gateways = s.read("gateways", CP, "ListGateways", key="items")
    reader.follow_up(f"{CP}:GetGateway 和 {CP}:ListGatewayTargets，对上一条列出的每一个网关各一次")
    runtimes = s.read("runtimes", CP, "ListAgentRuntimes", key="agentRuntimes")
    workloads = s.read("workload_identities", CP, "ListWorkloadIdentities", key="workloadIdentities")
    providers = s.read("api_key_credential_providers", CP, "ListApiKeyCredentialProviders", key="credentialProviders")
    parameters = s.read(
        "model_key_parameters", "ssm", "DescribeParameters", key="Parameters",
        ParameterFilters=[{"Key": "Name", "Option": "Contains", "Values": [MODEL_KEY_PARAMETER_MARK]}],
    )  # fmt: skip
    api_account = s.read("apigateway_account", "apigateway", "GetAccount")
    addresses = s.read("elastic_ips", "ec2", "DescribeAddresses", key="Addresses")
    policies = s.read("logs_resource_policies", "logs", "DescribeResourcePolicies", key="resourcePolicies")
    lake = s.read("lakeformation_admins", "lakeformation", "GetDataLakeSettings")
    vpcs = s.read("vpcs", "ec2", "DescribeVpcs", key="Vpcs")
    alarms = s.read("frozen_alarm_states", "cloudwatch", "DescribeAlarms", key="MetricAlarms", AlarmNamePrefix=FROZEN_ALARM_PREFIX)

    header = {
        "tool": TOOL,
        "format": FORMAT,
        "taken_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "region": names.region,
        "new_environment": {
            name: names.get(name)
            for name in ("LPCOA_INTEGRATION_PREFIX", "SCL_PREFIX", "LPCOA_COA_ENV", "LPCOA_LAUNCHPAD_ENV")
        },
    }
    if reader.planning:
        return {**header, "sections": {}, "errors": {}}

    out = s.sections
    if stacks is not None:
        out["stacks"] = {
            row["StackName"]: {
                "status": row.get("StackStatus"),
                "last_updated": row.get("LastUpdatedTime") or row.get("CreationTime"),
                "termination_protection": bool(row.get("EnableTerminationProtection")),
            }
            for row in stacks
        }
        toolkit = next((row for row in stacks if row["StackName"] == "CDKToolkit"), None)
        out["cdk_bootstrap"] = {
            "CDKToolkit": {
                "exists": toolkit is not None,
                "bootstrap_version": next(
                    (item["OutputValue"] for item in (toolkit or {}).get("Outputs") or [] if item["OutputKey"] == "BootstrapVersion"),
                    None,
                ),
            }
        }
    if gateways is not None:
        out["gateways"], out["gateway_targets"] = {}, {}
        for row in gateways:
            name, identifier = row.get("name", "?"), row.get("gatewayId")
            detail = s.read("gateways", CP, "GetGateway", gatewayIdentifier=identifier) or {}
            out["gateways"][name] = {
                "status": row.get("status"),
                "updated_at": row.get("updatedAt"),
                "role": _name(detail.get("roleArn")),
            }
            for target in s.read("gateway_targets", CP, "ListGatewayTargets", key="items", gatewayIdentifier=identifier) or []:
                out["gateway_targets"][f"{name}/{target.get('name', '?')}"] = {
                    "status": target.get("status"),
                    "updated_at": target.get("updatedAt"),
                }
    if runtimes is not None:
        out["runtimes"] = {
            row.get("agentRuntimeName", "?"): {
                "status": row.get("status"),
                "version": row.get("agentRuntimeVersion"),
                "last_updated_at": row.get("lastUpdatedAt"),
            }
            for row in runtimes
        }
    if workloads is not None:
        out["workload_identities"] = {row.get("name", "?"): {} for row in workloads}
    if providers is not None:
        out["api_key_credential_providers"] = {
            row.get("name", "?"): {"last_updated": row.get("lastUpdatedTime")} for row in providers
        }
    if parameters is not None:
        # 只有元数据：名字、类型、版本号、最后修改时间。值从来不读。
        out["model_key_parameters"] = {
            row["Name"]: {"type": row.get("Type"), "version": row.get("Version"), "last_modified": row.get("LastModifiedDate")}
            for row in parameters
        }
    if api_account is not None:
        out["apigateway_account"] = {"account": {"cloudwatch_role": _name(api_account.get("cloudwatchRoleArn"))}}
    if addresses is not None:
        out["elastic_ips"] = {
            row.get("AllocationId", "?"): {
                "name": next((tag["Value"] for tag in row.get("Tags") or [] if tag["Key"] == "Name"), None),
                "associated": bool(row.get("AssociationId")),
            }
            for row in addresses
        }
    if policies is not None:
        out["logs_resource_policies"] = {
            row.get("policyName", "?"): {"last_updated": row.get("lastUpdatedTime")} for row in policies
        }
    if lake is not None:
        admins = (lake.get("DataLakeSettings") or {}).get("DataLakeAdmins") or []
        out["lakeformation_admins"] = {_name(admin.get("DataLakePrincipalIdentifier")) or "?": {} for admin in admins}
    if alarms is not None:
        out["frozen_alarm_states"] = {row["AlarmName"]: {"state": row.get("StateValue")} for row in alarms}
    if vpcs is not None:
        out["vpcs"] = {}
        for row in vpcs:
            tags = {tag["Key"]: tag["Value"] for tag in row.get("Tags") or []}
            associated = [
                item["CidrBlock"] for item in row.get("CidrBlockAssociationSet") or []
                if (item.get("CidrBlockState") or {}).get("State", "associated") == "associated"
            ]  # fmt: skip
            if not associated and row.get("CidrBlock"):
                associated = [row["CidrBlock"]]
            out["vpcs"][row.get("VpcId", "?")] = {
                "cidrs": sorted(associated),
                "name": tags.get("Name"),
                "stack": tags.get(STACK_TAG),
            }

    return reader.redactor.data({**header, "sections": out, "errors": s.errors})


def _generated_by_a_new_stack(snapshot: dict[str, Any], names: Names, name: str) -> bool:
    """这个 CDK 生成的名字是不是这套环境的某个栈建的。

    不按“以 <前缀><环境名> 连写开头”这样的裸前缀判断：去掉分隔符之后 ``coa3`` 加 ``v3`` 与 ``coa`` 加 ``3v3``
    连写出来是同一串，而默认部署的 COA 的前缀 ``coa`` 是连同它的每一个环境名一起冻结的。这里对的是**同一张快照里
    实际存在的栈**：名字要以某个栈名去掉分隔符后的那一串开头，并且这样对得上的栈每一个都属于这套环境。
    一个也对不上（栈不在快照里），或者对得上的栈里有别的环境的（两边连写出来一样，分不清），都不算这套环境的，
    照旧列进“说不清归属”让人来认。
    """
    owners = [
        stack
        for stack in (snapshot.get("sections") or {}).get("stacks") or {}
        if (joined := _NOT_ALPHANUMERIC.sub("", stack)) and name.startswith(joined)
    ]
    return bool(owners) and all(names.is_new_environment(stack) for stack in owners)


def _is_new(snapshot: dict[str, Any], section: str, name: str) -> bool:
    names = Names(dict(snapshot.get("new_environment") or {}))
    if section in GENERATED_NAME_SECTIONS and _generated_by_a_new_stack(snapshot, names, name):
        return True
    if section == "elastic_ips":
        # 分配 ID 不带环境名，按 Name 标签归类。
        name = (snapshot["sections"][section].get(name) or {}).get("name") or ""
    if section == "vpcs":
        # VPC 的标识不带环境名，Name 标签谁都写得了：按建它的栈归。
        name = (snapshot["sections"][section].get(name) or {}).get("stack") or ""
    if section == "gateway_targets":
        name = name.split("/", 1)[0]
    return names.is_new_environment(name)


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """两张快照的差异。返回的 ``ok`` 为真当且仅当原有的逐项相同、多出来的都属于这套环境、两张都没有读取失败。

    ``new_environment_changed`` 和 ``new_environment_removed`` 是按名字归到这套环境名下的项里变了的、没了的：只列出来，
    **不进 ``ok``**（部署、升级改的就是它们）。``lpcoa-deploy`` 的比对读这两项——按名字归属在有些节里会认错，见
    ``lpcoa_deploy/upgrade.py`` 的 ``own_differences``。
    """
    problems: list[str] = []
    for label, snapshot in (("部署前", before), ("部署后", after)):
        if snapshot.get("tool") != TOOL or snapshot.get("format") != FORMAT or not isinstance(snapshot.get("sections"), dict):
            problems.append(f"{label}的文件不是本工具拍的快照")
    if problems:
        return {"ok": False, "refused": problems}
    for key in ("region", "new_environment"):
        if before.get(key) != after.get(key):
            problems.append(f"两张快照的 {key} 不同：不是同一个区域或同一套环境的快照")
    if problems:
        return {"ok": False, "refused": problems}

    changed: dict[str, Any] = {}
    removed: dict[str, list[str]] = {}
    unexplained: dict[str, list[str]] = {}
    expected: dict[str, list[str]] = {}
    informational: dict[str, Any] = {}
    own_changed: dict[str, Any] = {}
    own_removed: dict[str, list[str]] = {}
    not_compared = {
        section: note
        for section, note in MAY_BE_ABSENT_BEFORE.items()
        if section in after["sections"] and section not in before["sections"] and section not in (before.get("errors") or {})
    }
    unread = sorted((set(before["sections"]) ^ set(after["sections"])) - set(not_compared))
    for section in sorted(set(before["sections"]) & set(after["sections"])):
        old, new = before["sections"][section], after["sections"][section]
        differing = {name: {"before": old[name], "after": new[name]} for name in sorted(set(old) & set(new)) if old[name] != new[name]}
        own_diff = {name: detail for name, detail in differing.items() if _is_new(after, section, name)}
        diff = {name: detail for name, detail in differing.items() if name not in own_diff}
        missing = sorted(set(old) - set(new))
        own_gone = [name for name in missing if _is_new(before, section, name)]
        gone = [name for name in missing if name not in own_gone]
        added = sorted(set(new) - set(old))
        if section in INFORMATIONAL:
            if diff or gone or added:
                informational[section] = {"changed": diff, "removed": gone, "added": added}
            continue
        if own_diff:
            own_changed[section] = own_diff
        if own_gone:
            own_removed[section] = own_gone
        if diff:
            changed[section] = diff
        if gone:
            removed[section] = gone
        mine = [name for name in added if _is_new(after, section, name)]
        other = [name for name in added if name not in mine]
        if mine:
            expected[section] = mine
        if other:
            unexplained[section] = other

    incomplete = {"部署前": before.get("errors") or {}, "部署后": after.get("errors") or {}}
    has_errors = bool(incomplete["部署前"] or incomplete["部署后"] or unread)
    return {
        "ok": not (changed or removed or unexplained or has_errors),
        "before_taken_at": before.get("taken_at"),
        "after_taken_at": after.get("taken_at"),
        "existing_changed": changed,
        "existing_removed": removed,
        "added_not_attributable_to_new_environment": unexplained,
        "added_by_new_environment": expected,
        "new_environment_changed": own_changed,
        "new_environment_removed": own_removed,
        "informational": informational,
        "not_compared": not_compared,
        # 两次都读不到的项会“相同”，那不是没有变化的证据。
        "incomplete": {**incomplete, "只在一张快照里有的节": unread} if has_errors else {},
    }


def refuse_inside_repository(path: Path) -> str | None:
    """快照含账户里别的资源的名字，不进提交：路径在 git 仓库里就拒绝。"""
    resolved = path.resolve()
    if any((parent / ".git").exists() for parent in resolved.parents):
        return f"{path} 在 git 仓库里。快照含账户里别的资源的名字，写到仓库之外。"
    return None


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
