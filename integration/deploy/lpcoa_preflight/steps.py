"""每一步“做之前要成立的条件”和“做之后的验证”。全部只读。

步骤的代号列在部署手册附录 A 的“预检步骤代号”里（``docs/deployment-guide/appendix-a-variables.md``），顺序是部署的顺序。
检查函数的写法：先把这一步要发的只读调用全部发出（演练时它们只被记下、返回 ``None``），
然后 ``if run.planning: return``，再下结论。脚本判断不了、要人确认的事项列在 ``manual`` 里，随结果一起打印。
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .aws import AwsError, Reader
from .guard import FIRST_GENERATION, MODEL_KEY_PARAMETER, Names, is_filled

READY = ("CREATE_COMPLETE", "UPDATE_COMPLETE")
#: 这套环境的弹性 IP：地址栈 3 个（COA 入口、Launchpad 控制台、Launchpad 主机自己），COA 的 NAT 1 个。
#: Launchpad 的主机栈自己不分配（主机的地址由地址栈给）。
ELASTIC_IPS_NEEDED = 4
#: 其中地址栈自己分配的。
ADDRESS_STACK_ELASTIC_IPS = 3
#: COA 阶段二会加的 CloudWatch Logs 资源策略个数（账号上限 10，不可调）。
#: 只有 ontology 栈建 1 个。
LOGS_POLICIES_NEEDED = 1
#: 建这个资源策略的栈：它建好之后，这一个已经在已用数里。
LOGS_POLICY_STACK = "ontology"
EIP_QUOTA, LOGS_POLICY_QUOTA = "L-0263D0A3", "L-89892494"
CP = "bedrock-agentcore-control"

COA_PHASE_ONE = ("network", "eni-warm", "identity")
#: 阶段二之后应有的栈（中国区、默认开关）。
COA_ALL = COA_PHASE_ONE + (
    "auth", "authnz", "storage", "vkg", "namespace", "sources", "metric-service",
    "ontology", "serve", "mcp", "data-layer", "api", "web",
)  # fmt: skip
#: 带数据、开着终止保护的栈。保护写在栈定义里，由部署自己设：
#: coa/infra/lib/utils/environment-policy.ts 的 DATA_STACKS，有对照测试。
COA_PROTECTED = ("identity", "storage", "authnz", "namespace", "sources", "serve", "metric-service", "ontology")
#: 可能有表或数据库、要逐个核对删除保护的栈：上面八个，加上配了服务身份才有计数表的 mcp
#: （与 coa/scripts/cn_data_protection.py 的 DATA_STACKS 相同，有对照测试）。
COA_DATA_STACKS = COA_PROTECTED + ("mcp",)
#: 有“删除保护”这个设置的三类数据资源（同一个脚本的 KINDS）。
DATA_KINDS = {
    "AWS::DynamoDB::Table": "表",
    "AWS::Neptune::DBCluster": "图数据库集群",
    "AWS::RDS::DBInstance": "身份源数据库",
}
DELETION_PROTECTION_CHECK = "coa.data_deletion_protection"
TERMINATION_PROTECTION_CHECK = "coa.data_stacks_protected"
#: 默认部署里与这套环境的 sources 栈不能同时部署的那个栈（Lake Formation 设置是整份写回的）。
FROZEN_SOURCES_STACK = "coa-dev-sources"
#: 地址栈的输出 → 变量文件里的名字（platform/addresses/addresses.py vars 写出的就是这些）。
ADDRESS_OUTPUT_VARIABLES = {
    "EntryAllocationId": "SCL_ENTRY_EIP_ALLOCATION_ID",
    "EntryIpAddress": "SCL_ENTRY_IP_ADDRESS",
    "EntryOrigin": "LPCOA_ENTRY_ORIGIN",
    "ConsoleAllocationId": "LPCOA_CONSOLE_EIP_ALLOCATION_ID",
    "ConsoleIpAddress": "LPCOA_CONSOLE_IP_ADDRESS",
    "LaunchpadOrigin": "SCL_LAUNCHPAD_ORIGIN",
}
#: Launchpad 主机自己的地址，也在地址栈里：COA 第一次阶段一就带着它，主机栈只关联、不分配。
#: 没有主机地址的地址栈没有这两个输出（主机栈自己持有地址，主机建好后把它的输出 PublicIp
#: 填进 SCL_LAUNCHPAD_HOST_ADDRESS、重做一次 COA 阶段一）。预检按地址栈有没有这两个输出分辨两种环境；
#: 没有任何环境的主机栈自己持有地址之后，这一处分辨连同 addresses() 里那一支一起删。
HOST_ADDRESS_OUTPUT_VARIABLES = {
    "HostAllocationId": "LPCOA_HOST_EIP_ALLOCATION_ID",
    "HostIpAddress": "SCL_LAUNCHPAD_HOST_ADDRESS",
}
LAUNCHPAD_CALLBACK_PATH = "/api/auth/oidc/callback"
# 身份源只有一个 realm，名字是定死的（coa/idp/init/idp_init.py 的 REALM），不是变量。
IDP_REALM = "platform"
IDP_REALM_PATH = f"/idp/realms/{IDP_REALM}"
SERVICE_LOG_RETENTION_DAYS = 90
# identity 栈给出的三个到期日：两张服务器证书（397 天）和签它们的 CA（十年）。都不会自动续期。
CERTIFICATE_EXPIRY_OUTPUTS = (
    ("EntryServerCertificateNotAfter", "入口的服务器证书"),
    ("LaunchpadCertificateNotAfter", "控制台的服务器证书"),
    ("EntryCaNotAfter", "CA"),
)
# 离到期不到这么多天，检查就不通过：重签要重做一次 COA 阶段一，主机还要取新证书。
CERTIFICATE_RENEW_DAYS = 30


@dataclass
class Run:
    """一次检查的上下文和结果。"""

    reader: Reader
    names: Names
    checks: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    #: 该查而没能读到的：不算过，也不算不过；摘要里单独说“没能确认”，不能被读成“没有问题”。
    unconfirmed: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    #: 这次检查的"现在"，只用来算证书还剩多少天。
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))
    _stacks: dict[str, dict[str, Any]] | None = None

    @property
    def planning(self) -> bool:
        return self.reader.planning

    def var(self, name: str) -> str:
        return self.names.get(name)

    def check(self, check_id: str, ok: bool, expected: Any, actual: Any) -> bool:
        self.checks.append({"id": check_id, "ok": bool(ok), "expected": expected, "actual": actual})
        return bool(ok)

    def skip(self, check_id: str, reason: str) -> None:
        self.skipped.append({"id": check_id, "reason": reason})

    def unconfirm(self, check_id: str, reason: str) -> None:
        self.unconfirmed.append({"id": check_id, "reason": reason})

    def stacks(self) -> dict[str, dict[str, Any]]:
        """区域里全部未删除的栈，按名字。一次检查里只读一遍。"""
        if self._stacks is None:
            rows = self.reader.call("cloudformation", "DescribeStacks", key="Stacks") or []
            self._stacks = {row["StackName"]: row for row in rows}
        return self._stacks

    def stack(self, name: str) -> dict[str, Any] | None:
        return self.stacks().get(name)

    def stack_ready(self, check_id: str, name: str) -> dict[str, Any] | None:
        stack = self.stack(name)
        if self.planning:
            return None
        status = stack["StackStatus"] if stack else "不存在"
        self.check(check_id, status in READY, f"{name} 是 {' 或 '.join(READY)}", status)
        return stack if status in READY else None

    def stack_deployable(self, check_id: str, name: str, *, cdk: bool) -> None:
        """可以对它发起一次部署：不存在，或处于稳定状态。"""
        stack = self.stack(name)
        if self.planning:
            return
        status = stack["StackStatus"] if stack else "不存在"
        ok = stack is None or status in READY or status == "UPDATE_ROLLBACK_COMPLETE"
        # CDK 会自己删掉 ROLLBACK_COMPLETE 的栈再建；直接用 CloudFormation 建的栈要先手工删。
        ok = ok or (cdk and status == "ROLLBACK_COMPLETE")
        self.check(check_id, ok, f"{name} 不存在，或处于稳定状态（没有进行中的操作，不是 *_FAILED）", status)


def outputs(stack: dict[str, Any] | None) -> dict[str, str]:
    return {item["OutputKey"]: item["OutputValue"] for item in (stack or {}).get("Outputs") or []}


# ---- 共用的检查 -------------------------------------------------------------------------


def quota_headroom(run: Run, check_id: str, *, service: str, code: str, used: int | None, need: int, what: str) -> None:
    quota = run.reader.call("service-quotas", "GetServiceQuota", ServiceCode=service, QuotaCode=code)
    if run.planning or used is None:
        return
    limit = int(quota["Quota"]["Value"])
    run.check(check_id, limit - used >= need, f"{what}余量不少于 {need}", {"limit": limit, "used": used, "left": limit - used})


def elastic_ip_headroom(run: Run, need: int, why: str = "") -> None:
    rows = run.reader.call("ec2", "DescribeAddresses", key="Addresses")
    quota_headroom(
        run, "quota.elastic_ip", service="ec2", code=EIP_QUOTA,
        used=None if rows is None else len(rows), need=need, what=f"弹性 IP{why}",
    )  # fmt: skip


def elastic_ips_still_needed(run: Run) -> int:
    """整套环境还要新分配几个弹性 IP。已经建好的栈，它们的地址已经算在已用数里。

    地址栈按它该有的三个算：没有主机地址的地址栈只有两个，但那种环境的主机栈也已经建好、自己占着一个。
    """
    names = run.names
    if given_vpc(run):
        # 装进已有的 VPC：NAT 是那个 VPC 的，不由这套环境分配
        return ADDRESS_STACK_ELASTIC_IPS if run.stack(names.addresses_stack) is None else 0
    # NAT 网关的那一个在 VPC 栈里；数据服务的网络栈自己拥有 VPC 的已有环境里，它在那个栈里
    nat = any(run.stack(stack) is not None for stack in (names.vpc_stack, names.coa_stack("network")))
    taken = [(run.stack(names.addresses_stack) is not None, ADDRESS_STACK_ELASTIC_IPS), (nat, 1)]
    return ELASTIC_IPS_NEEDED - sum(count for there, count in taken if there)


def given_vpc(run: Run) -> bool:
    """这套环境装进操作者给的 VPC（输入里的 ``LPCOA_GIVEN_VPC_ID``），不新建。"""
    return bool(run.var("LPCOA_GIVEN_VPC_ID"))


#: 余量检查不过时，人最先看到的那句话：一共要几个、谁要、不够怎么办。
ELASTIC_IPS_WHY = (
    f"（整套环境共要 {ELASTIC_IPS_NEEDED} 个：地址栈 {ADDRESS_STACK_ELASTIC_IPS} 个——COA 入口、Launchpad 控制台、"
    f"Launchpad 主机各一个——加新建的 VPC 的 NAT 网关 1 个（装进已有的 VPC 时没有这一个）；已经建好的不重复算。不够就现在提额，配额 {EIP_QUOTA}，"
    "不要等到中途）"
)


def logs_policy_headroom(run: Run, need: int) -> None:
    rows = run.reader.call("logs", "DescribeResourcePolicies", key="resourcePolicies")
    quota_headroom(
        run, "quota.logs_resource_policies", service="logs", code=LOGS_POLICY_QUOTA,
        used=None if rows is None else len(rows), need=need, what="CloudWatch Logs 资源策略",
    )  # fmt: skip


def llm_secret(run: Run) -> None:
    """模型网关的密钥对象存在、没有被计划删除。只读元数据，不读值。"""
    secret = run.reader.optional(
        "secretsmanager", "DescribeSecret", missing=("ResourceNotFoundException",), SecretId=run.var("SCL_LLM_API_KEY_SECRET_ARN")
    )
    if run.planning:
        return
    state = "不存在" if secret is None else ("已计划删除" if secret.get("DeletedDate") else "存在")
    run.check("secret.llm_gateway_key", state == "存在", "SCL_LLM_API_KEY_SECRET_ARN 指的密钥对象存在（只看元数据）", state)


def launchpad_inputs(run: Run) -> None:
    """Launchpad 主机模板要的 SSM 参数（内置管理员的密码）和发布桶都在。只读元数据，不读值。

    给了控制台读模型网关密钥的参数（``LPCOA_MODEL_KEY_PARAMETER``）时多看这一个：存在、是 SecureString、
    用的是账号默认的密钥（主机角色只有读这个参数的权限，没有 kms:Decrypt）。
    """
    wanted = [run.var("LPCOA_CONSOLE_PASSWORD_PARAMETER")]
    model_key = value if is_filled(value := run.names.values.get(MODEL_KEY_PARAMETER, "")) else None
    rows = run.reader.call(
        "ssm", "DescribeParameters", key="Parameters",
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [*wanted, *([model_key] if model_key else [])]}],
    )  # fmt: skip
    bucket = run.reader.optional(
        "s3", "GetBucketLocation", missing=("NoSuchBucket",), Bucket=run.var("LPCOA_LAUNCHPAD_RELEASE_BUCKET")
    )
    if run.planning:
        return
    found = {row["Name"]: row.get("Type") for row in rows}
    run.check(
        "launchpad.ssm_parameters", all(found.get(name) == "SecureString" for name in wanted),
        "存内置管理员密码的参数存在且是 SecureString（只看元数据）", {name: found.get(name, "不存在") for name in wanted},
    )  # fmt: skip
    if model_key:
        row = next((row for row in rows if row["Name"] == model_key), None)
        seen = "不存在" if row is None else f"{row.get('Type')}，密钥 {row.get('KeyId')}"
        run.check(
            "launchpad.model_key_parameter", row is not None and row.get("Type") == "SecureString" and row.get("KeyId") == "alias/aws/ssm",
            f"{MODEL_KEY_PARAMETER} 指的参数存在、是 SecureString、用账号默认的密钥 alias/aws/ssm 加密（只看元数据）", seen,
        )  # fmt: skip
    location = None if bucket is None else (bucket.get("LocationConstraint") or "us-east-1")
    run.check("launchpad.release_bucket", location == run.names.region, f"发布桶在 {run.names.region}", location or "不存在")


def cdk_bootstrap(run: Run) -> None:
    stack = run.stack_ready("cdk.bootstrap_stack", "CDKToolkit")
    if run.planning or stack is None:
        return
    run.data["cdk_bootstrap_version"] = outputs(stack).get("BootstrapVersion")


def addresses(run: Run, *, ready_required: bool = True) -> None:
    """地址栈完成、开了终止保护，它的输出与变量文件逐项相同，地址确实是这些分配 ID。

    地址栈有三个地址、八个输出。没有主机地址的地址栈只有入口和控制台两个、六个输出，主机的
    地址在主机栈里：那时 LPCOA_HOST_EIP_ALLOCATION_ID 必须是空的，SCL_LAUNCHPAD_HOST_ADDRESS 由
    ``launchpad_host_address`` 对照主机栈的输出。
    """
    names = run.names
    wanted = {output: run.var(variable) for output, variable in ADDRESS_OUTPUT_VARIABLES.items()}
    host_allocation = run.var("LPCOA_HOST_EIP_ALLOCATION_ID")
    stack = run.stack(names.addresses_stack)
    identity, nlb = run.stack(names.coa_stack("identity")), run.stack(names.lp_stack("launchpad-cn-console-nlb"))
    host = run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME")) if run.var("LPCOA_LAUNCHPAD_STACK_NAME") else None
    rows = run.reader.optional(
        "ec2", "DescribeAddresses", key="Addresses", missing=("InvalidAllocationID.NotFound", "InvalidAddressID.NotFound"),
        AllocationIds=[wanted["EntryAllocationId"], wanted["ConsoleAllocationId"], *([host_allocation] if host_allocation else [])],
    )  # fmt: skip
    if run.planning:
        return
    if not ready_required and stack is None:
        return
    status = stack["StackStatus"] if stack else "不存在"
    # UPDATE_ROLLBACK_COMPLETE：给没有主机地址的地址栈加主机地址（addresses.py add-host-address）失败后回滚了。
    # 栈和原来一样（新地址已释放，原有的地址没动），下面照常逐项核对它的输出和地址。
    settled = (*READY, "UPDATE_ROLLBACK_COMPLETE")
    if not run.check("addresses.stack_ready", status in settled, f"{names.addresses_stack} 是 {' 或 '.join(settled)}", status):
        return
    run.check("addresses.termination_protection", bool(stack.get("EnableTerminationProtection")), "终止保护已开", bool(stack.get("EnableTerminationProtection")))
    actual = outputs(stack)
    holds_host_address = bool(actual.get("HostAllocationId") or actual.get("HostIpAddress"))
    if holds_host_address:
        wanted.update({output: run.var(variable) for output, variable in HOST_ADDRESS_OUTPUT_VARIABLES.items()})
    different = sorted(key for key, value in wanted.items() if actual.get(key) != value)
    run.check("addresses.outputs_match_variables", not different, f"{len(wanted)} 个输出与变量文件逐项相同", {"不同的输出": different})
    owners = [
        ("entry", wanted["EntryAllocationId"], wanted["EntryIpAddress"], "coa-entry", identity),
        ("console", wanted["ConsoleAllocationId"], wanted["ConsoleIpAddress"], "launchpad-console", nlb),
    ]
    if holds_host_address:
        owners.append(("host", wanted["HostAllocationId"], wanted["HostIpAddress"], "launchpad-host", host))
    else:
        # 这个地址栈没有主机的地址。变量里若填了分配 ID，它指的就不是这个栈的东西。
        run.check(
            "addresses.host_allocation_empty", not host_allocation,
            f"{names.addresses_stack} 没有主机的地址（主机栈自己持有地址）：LPCOA_HOST_EIP_ALLOCATION_ID 应当是空的",
            host_allocation or "空的",
        )  # fmt: skip
    found = {row.get("AllocationId"): row for row in rows or []}
    for label, allocation, address, suffix, owner in owners:
        row = found.get(allocation)
        tags = {tag["Key"]: tag["Value"] for tag in (row or {}).get("Tags") or []}
        run.check(
            f"addresses.{label}_allocation", bool(row) and row.get("PublicIp") == address and tags.get("Name") == f"{names.addresses_stack}-{suffix}",
            "分配 ID 在本账号本区域，地址相符，名字标签正确",
            {"found": bool(row), "address_matches": bool(row) and row.get("PublicIp") == address, "name_tag": tags.get("Name")},
        )  # fmt: skip
        if row and owner is None:
            # 用它的那个栈还不存在：地址若已被占用，就不是被本环境占用的。
            run.check(f"addresses.{label}_unassociated", not row.get("AssociationId"), "还没有被任何资源关联", bool(row.get("AssociationId")))


def coa_stacks_ready(run: Run, stacks: tuple[str, ...], check_id: str) -> bool:
    found = {name: (run.stack(run.names.coa_stack(name)) or {}).get("StackStatus", "不存在") for name in stacks}
    if run.planning:
        return False
    bad = {name: status for name, status in found.items() if status not in READY}
    return run.check(check_id, not bad, f"{len(stacks)} 个栈都是 {' 或 '.join(READY)}", {"不是的": bad})


def coa_stacks_deployable(run: Run) -> None:
    """这套环境的 COA 栈里没有进行中的操作，也没有停在 *_FAILED 的。"""
    prefix = f"{run.names.coa}-"
    stuck = {
        name: row["StackStatus"] for name, row in run.stacks().items()
        if name.startswith(prefix) and (row["StackStatus"].endswith("_IN_PROGRESS") or row["StackStatus"].endswith("_FAILED"))
    }  # fmt: skip
    if run.planning:
        return
    run.check("coa.stacks_stable", not stuck, f"{prefix}* 没有进行中或停在 *_FAILED 的栈", stuck)
    # CDK 重跑时会先删掉首次创建失败的栈再建。带数据的栈从创建那一刻起就开着终止保护，
    # 而开着终止保护的栈 CloudFormation 不让删：先由人把这个失败的栈的保护关掉，这里不代劳。
    undeletable = sorted(
        name for name, row in run.stacks().items()
        if name.startswith(prefix) and row["StackStatus"] == "ROLLBACK_COMPLETE" and row.get("EnableTerminationProtection")
    )  # fmt: skip
    run.check(
        "coa.failed_stacks_deletable", not undeletable,
        "首次创建失败（ROLLBACK_COMPLETE）的栈没有开着终止保护：重跑部署时 CDK 要先删掉它", undeletable,
    )  # fmt: skip


def data_stacks_termination_protection(run: Run, stacks: tuple[str, ...]) -> None:
    """保留数据的部署里，这几个带数据的栈都开着终止保护。在“这些栈都已完成”之后调用。

    保护写在栈定义里，CDK 每次部署都按定义设一遍，不用手工开。这里只核对，不改。
    声明为 ephemeral 的部署按定义是关（那种环境要能直接拆），不查。
    """
    if run.var("SCL_DATA_RETENTION") == "ephemeral":
        run.skip(TERMINATION_PROTECTION_CHECK, "SCL_DATA_RETENTION 是 ephemeral：这种环境要能直接拆，栈定义里写的是关")
        return
    off = sorted(name for name in stacks if not (run.stack(run.names.coa_stack(name)) or {}).get("EnableTerminationProtection"))
    run.check(
        TERMINATION_PROTECTION_CHECK, not off,
        f"{len(stacks)} 个带数据的栈都开着终止保护（部署按栈定义设的，不用手工开）", {"没开的": off},
    )  # fmt: skip


def data_resources(run: Run, stacks: tuple[str, ...]) -> dict[str, list[dict[str, Any]] | None]:
    """这几个栈各自的资源清单（逻辑名、物理名、类型、状态；不读模板）。栈不存在是 ``None``。

    声明为 ephemeral 的部署不查：它的数据随栈删除，模板里显式写着“关”。
    """
    if run.var("SCL_DATA_RETENTION") == "ephemeral":
        run.skip(DELETION_PROTECTION_CHECK, "SCL_DATA_RETENTION 是 ephemeral：数据随栈删除，不开删除保护")
        return {}
    listed = {
        name: run.reader.optional(
            "cloudformation", "ListStackResources", key="StackResourceSummaries", missing=("does not exist",),
            StackName=run.names.coa_stack(name),
        )
        for name in stacks
    }  # fmt: skip
    run.reader.follow_up("dynamodb:DescribeTable、neptune:DescribeDBClusters、rds:DescribeDBInstances，对上面这些栈里的每张表、图数据库集群和数据库实例")
    return listed


def deletion_protection_of(run: Run, kind: str, name: str) -> bool | None:
    """这个资源的删除保护开没开；``None`` 是账号里没有它。"""
    if kind == "AWS::DynamoDB::Table":
        response = run.reader.optional("dynamodb", "DescribeTable", missing=("ResourceNotFoundException",), TableName=name)
        return None if response is None else bool(response.get("Table", {}).get("DeletionProtectionEnabled"))
    if kind == "AWS::Neptune::DBCluster":
        rows = run.reader.optional(
            "neptune", "DescribeDBClusters", key="DBClusters", missing=("DBClusterNotFoundFault",), DBClusterIdentifier=name
        )
    else:
        rows = run.reader.optional(
            "rds", "DescribeDBInstances", key="DBInstances", missing=("DBInstanceNotFound",), DBInstanceIdentifier=name
        )
    return bool(rows[0].get("DeletionProtection")) if rows else None


def data_deletion_protection(
    run: Run, listed: dict[str, list[dict[str, Any]] | None], *, kinds: tuple[str, ...], must_have: tuple[str, ...] = ()
) -> None:
    """保留数据的部署里，每张表、图数据库集群和身份源数据库的删除保护都开着。

    删除保护不在模板里：带保护的资源连首次创建失败的回滚也删不掉，栈会停在 ROLLBACK_FAILED。
    它由部署之后的一步 coa/scripts/cn_data_protection.py --enable 打开；这里只读回，不改任何东西。
    ``kinds`` 是这一步必须找得到的种类：一个也没找到不算“都开着”。
    ``must_have`` 是这一步新建的、必须在这些栈的资源清单里的物理名：清单里没有它，就没有人读过它的设置。
    """
    if run.planning or run.var("SCL_DATA_RETENTION") == "ephemeral":
        return
    found = [
        (stack, row["ResourceType"], row.get("PhysicalResourceId") or "")
        for stack, rows in listed.items()
        for row in rows or []
        if row.get("ResourceType") in DATA_KINDS and row.get("ResourceStatus") != "DELETE_COMPLETE"
    ]
    not_on: dict[str, str] = {}
    for stack, kind, name in found:
        state = deletion_protection_of(run, kind, name) if name else None
        if state is not True:
            not_on[f"{stack}: {DATA_KINDS[kind]} {name or '（没有物理名）'}"] = "没开" if state is False else "不存在"
    for name in sorted(set(must_have) - {name for _, _, name in found}):
        not_on[name] = "不在这些栈的资源清单里"
    missing = sorted(DATA_KINDS[kind] for kind in set(kinds) - {kind for _, kind, _ in found})
    run.check(
        DELETION_PROTECTION_CHECK, not not_on and not missing,
        "每张表、图数据库集群和身份源数据库的删除保护都开着（cn_data_protection.py --enable 之后）",
        {"查了": len(found), "没开的": not_on, "没找到的种类": missing},
    )  # fmt: skip


def runtimes_ready(run: Run, check_id: str, wanted: list[str]) -> dict[str, dict[str, Any]]:
    rows = run.reader.call(CP, "ListAgentRuntimes", key="agentRuntimes")
    if run.planning:
        return {}
    found = {row.get("agentRuntimeName"): row for row in rows}
    status = {name: (found.get(name) or {}).get("status", "不存在") for name in wanted}
    run.check(check_id, all(value == "READY" for value in status.values()), "都是 READY", status)
    return found


def gateway(run: Run) -> dict[str, Any] | None:
    """按名字找到恰好一个网关，读它的状态和角色。"""
    name = run.var("LPCOA_GATEWAY_NAME")
    rows = run.reader.call(CP, "ListGateways", key="items")
    run.reader.follow_up(f"{CP}:GetGateway，对名为 {name} 的那一个网关")
    if run.planning:
        return None
    matches = [row for row in rows if row.get("name") == name]
    if not run.check("gateway.exists_once", len(matches) == 1, f"名为 {name} 的网关恰好一个", len(matches)):
        return None
    detail = run.reader.call(CP, "GetGateway", gatewayIdentifier=matches[0]["gatewayId"])
    run.check("gateway.ready", detail.get("status") == "READY", "READY", detail.get("status"))
    return detail


def gateway_role(run: Run, *, detail: dict[str, Any] | None = None, check_gateway: bool = False) -> None:
    """网关角色存在，ARN 与变量文件逐字相同。放资源策略之前它必须已经存在。"""
    wanted = run.var("LPCOA_GATEWAY_ROLE_ARN")
    role = run.reader.optional("iam", "GetRole", missing=("NoSuchEntity",), RoleName=run.names.gateway_role_name)
    if run.planning:
        return
    arn = (role or {}).get("Role", {}).get("Arn")
    run.check("gateway_role.exists", arn == wanted, "LPCOA_GATEWAY_ROLE_ARN 指的角色存在", "存在" if arn == wanted else "不存在或 ARN 不同")
    if role:
        # 资源策略要在这个时间之后放并验证过才算数（角色同名重建后 ARN 不变，只有这个时间看得出来）。
        run.data["gateway_role_created"] = role["Role"].get("CreateDate")
    if check_gateway and detail is not None:
        run.check("gateway.role_matches_variable", detail.get("roleArn") == wanted, "网关用的角色就是 LPCOA_GATEWAY_ROLE_ARN", detail.get("roleArn") == wanted)


APPLICATION_LOGS = "APPLICATION_LOGS"


def gateway_application_logs(run: Run, detail: dict[str, Any] | None) -> None:
    """AgentCore 没有在投递这套环境的网关（和专用 runtime）的应用日志。

    拦截器把提问人的数据令牌写在发给数据服务的请求上。网关的应用日志逐条记下它发出去的请求，连请求体
    （``body.requestBody``），令牌就在里面；AgentCore 的文档写明 runtime 的应用日志也带请求体（``request_payload``）。
    这种投递默认没有，产品也不建；有人在 AgentCore 控制台或用 ``logs:PutDeliverySource``、``CreateDelivery`` 开了才有。

    读的是投递的配置（两个列举操作），不读任何一行日志。读不到（没有这两个动作的权限、接口一时不可用）不是“没有开”：
    记成没能确认，这一步不因此不过。只有投递源、没有投递的不算：那样什么都没有记。
    """
    try:
        sources = run.reader.call("logs", "DescribeDeliverySources", key="deliverySources")
        run.reader.follow_up("logs:DescribeDeliveries，只在有投递源点了这套环境的网关或专用 runtime 的应用日志时")
        if run.planning or detail is None:
            return
        # 资源本身，或者它下面的东西（runtime 的端点）；只是开头相同的另一个网关不算
        watched = {f":gateway/{detail.get('gatewayId')}": "网关"}
        runtime = run.var("LPCOA_SERVICE_RUNTIME_ARN")
        if is_filled(runtime):
            watched[runtime] = "专用 runtime"
        named: dict[str, str] = {}
        for row in sources:
            if row.get("logType") != APPLICATION_LOGS:
                continue
            for arn in map(str, row.get("resourceArns") or []):
                for tail, what in watched.items():
                    if arn.endswith(tail) or f"{tail}/" in arn:
                        named[str(row.get("name"))] = what
        deliveries = run.reader.call("logs", "DescribeDeliveries", key="deliveries") if named else []
    except AwsError as error:
        run.unconfirm(
            "gateway.application_logs_not_delivered",
            f"没能确认 AgentCore 有没有在投递这套环境的网关或专用 runtime 的应用日志（{error.service}:{error.operation} 报错 {error.code}）。"
            "这不等于没有开：开着的话，每一次查数调用的请求连同提问人的数据令牌都会被记进日志目标。"
            "换一个读得到的身份自己看：aws logs describe-delivery-sources，列出的投递源里有没有 logType 是 APPLICATION_LOGS、"
            "resourceArns 是这个网关或专用 runtime 的；部署身份挂的是最小权限策略时，换成这一版生成的两份就读得到",
        )  # fmt: skip
        return
    found = [
        {"资源": named[str(row.get("deliverySourceName"))], "投递": row.get("id"), "投递源": row.get("deliverySourceName"),
         "目标类型": row.get("deliveryDestinationType"), "投递目标": str(row.get("deliveryDestinationArn") or "").rsplit(":", 1)[-1]}
        for row in deliveries
        if str(row.get("deliverySourceName")) in named
    ]  # fmt: skip
    run.check(
        "gateway.application_logs_not_delivered", not found,
        "AgentCore 没有在投递这套环境的网关或专用 runtime 的应用日志（那份日志逐条记下查数调用的请求，提问人的数据令牌在请求里，15 分钟内有效）。"
        "开着的先由账户的管理员删掉这项投递和它的投递源（下面列着它们的名字）；"
        "删的命令、已经记下的日志怎么处理，见部署手册常见问题的“网关的应用日志”",
        found,
    )  # fmt: skip


# ---- 各步骤 -----------------------------------------------------------------------------


def post_prepare(run: Run) -> None:
    # 余量按“还没建的那部分”算：地址栈、COA 的网络栈已经在了，它们的地址就已经算在已用数里。
    names = run.names
    elastic_ip_headroom(run, elastic_ips_still_needed(run), ELASTIC_IPS_WHY)
    logs_policy_headroom(run, 0 if run.stack(names.coa_stack(LOGS_POLICY_STACK)) is not None else LOGS_POLICIES_NEEDED)
    cdk_bootstrap(run)
    llm_secret(run)
    launchpad_inputs(run)


def pre_addresses(run: Run) -> None:
    stack = run.stack(run.names.addresses_stack)
    run.stack_deployable("addresses.stack_absent_or_stable", run.names.addresses_stack, cdk=False)
    if run.planning or stack is None:
        # 第一个栈之前就把整套环境的地址算清：地址栈自己的三个，加上之后新建的 VPC 的 NAT 网关那一个。
        # 只够建地址栈的话，会在一个多小时之后的阶段一才失败。
        elastic_ip_headroom(run, elastic_ips_still_needed(run), ELASTIC_IPS_WHY)


def post_addresses(run: Run) -> None:
    addresses(run)


#: VPC 栈的输出 → 变量文件里的名字（platform/network/network.py vars 写出的就是这些）。
NETWORK_OUTPUT_VARIABLES = {
    "VpcId": "SCL_VPC_ID",
    "VpcCidr": "SCL_VPC_CIDR_BLOCK",
    "AvailabilityZones": "SCL_VPC_AZS",
    "PublicSubnetIds": "SCL_VPC_PUBLIC_SUBNET_IDS",
    "PrivateSubnetIds": "SCL_VPC_PRIVATE_SUBNET_IDS",
    "PrivateRouteTableIds": "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS",
    "NatEgressCidr": "LPCOA_IDP_EGRESS_CIDR",
    "ExecuteApiVpcEndpointId": "SCL_EXECUTE_API_VPC_ENDPOINT_ID",
}
VPC_QUOTA = "L-F678F1CE"
#: 每个可用区的 NAT 网关（可调）。处在这三种状态的 NAT 网关都占这个配额。
NAT_QUOTA = "L-FE5A380F"
NAT_COUNTED_STATES = ("pending", "available", "deleting")


def nat_zone(zones: list[dict[str, Any]], default_subnets: list[dict[str, Any]]) -> str | None:
    """新建的 VPC 把它唯一的 NAT 网关放在哪个可用区。

    ``platform/network/network.yaml`` 把 NAT 网关放在第一个公有子网，那个子网在 ``Fn::GetAZs`` 的第一个可用区。
    ``Fn::GetAZs`` 按字母排；账户里有默认子网时只列有默认子网的可用区，一个都没有时列全部。
    """
    available = sorted(
        row["ZoneName"] for row in zones if row.get("State") == "available" and row.get("ZoneType", "availability-zone") == "availability-zone"
    )
    with_default = sorted({row.get("AvailabilityZone") for row in default_subnets} & set(available))
    chosen = with_default or available
    return chosen[0] if chosen else None


def nat_gateways_in(zone: str, gateways: list[dict[str, Any]], subnets: list[dict[str, Any]]) -> int:
    """``gateways`` 里有几个在 ``zone``：NAT 网关的应答里只有子网，``subnets`` 是这些子网的描述。"""
    where = {row["SubnetId"]: row.get("AvailabilityZone") for row in subnets}
    return sum(1 for row in gateways if where.get(row.get("SubnetId")) == zone)


def nat_zone_headroom(run: Run) -> None:
    """NAT 网关要落的那个可用区里还放得下一个。放不下时 VPC 栈建到 NAT 网关就回滚，那时地址栈已经建好。"""
    zones = run.reader.call("ec2", "DescribeAvailabilityZones", key="AvailabilityZones")
    defaults = run.reader.call("ec2", "DescribeSubnets", key="Subnets", Filters=[{"Name": "default-for-az", "Values": ["true"]}])
    gateways = run.reader.call("ec2", "DescribeNatGateways", key="NatGateways", Filter=[{"Name": "state", "Values": list(NAT_COUNTED_STATES)}])
    run.reader.follow_up("ec2:DescribeSubnets：这些 NAT 网关所在的子网，按可用区数")
    zone = None if run.planning else nat_zone(zones or [], defaults or [])
    used = None
    if zone is not None:
        ids = sorted({row["SubnetId"] for row in gateways or [] if row.get("SubnetId")})
        subnets = run.reader.call("ec2", "DescribeSubnets", key="Subnets", SubnetIds=ids) if ids else []
        used = nat_gateways_in(zone, gateways or [], subnets or [])
    elif not run.planning:
        run.check("quota.nat_gateways_per_zone", False, "读得出新建的 VPC 的 NAT 网关落在哪个可用区", "这个区域没有列出可用的可用区")
        return
    quota_headroom(
        run, "quota.nat_gateways_per_zone", service="vpc", code=NAT_QUOTA, used=used, need=1,
        what=f"可用区 {zone} 的 NAT 网关（新建的 VPC 把它唯一的 NAT 网关放在区域列出的第一个可用区，不能选；不够就提额，配额 {NAT_QUOTA}，或者装进已有的 VPC）",
    )  # fmt: skip


def pre_network(run: Run) -> None:
    names = run.names
    if given_vpc(run):
        # 给定的 VPC 合不合要求，由网络这一步自己只读核对（platform/network/network.py given）：一条不满足它就停下，什么都不建。
        run.skip("network.vpc_stack", "装进已有的 VPC：不建 VPC 栈，那个 VPC 的每一项要求由 network.py given 核对")
        return
    stack = run.stack(names.vpc_stack)
    run.stack_deployable("network.stack_absent_or_stable", names.vpc_stack, cdk=False)
    vpcs = run.reader.call("ec2", "DescribeVpcs", key="Vpcs")
    if run.planning or stack is None:
        quota_headroom(run, "quota.vpc", service="vpc", code=VPC_QUOTA, used=None if vpcs is None else len(vpcs), need=1, what="VPC（一套环境一个）")
        nat_zone_headroom(run)
        elastic_ip_headroom(run, 1, "（新建的 VPC 的 NAT 网关要一个）")


def recorded_network(run: Run) -> None:
    """记下的那个 VPC 还是部署可以依赖的样子：它在，DNS 两项开着，四个子网都是它的、可用区对得上，端点可用。
    我们建的和操作者给的都查：之后的每一步都按这一组值放东西。"""
    vpc_id = run.var("SCL_VPC_ID")
    subnet_ids = [*run.var("SCL_VPC_PUBLIC_SUBNET_IDS").split(","), *run.var("SCL_VPC_PRIVATE_SUBNET_IDS").split(",")]
    vpcs = run.reader.optional("ec2", "DescribeVpcs", key="Vpcs", missing=("InvalidVpcID.NotFound",), VpcIds=[vpc_id])
    dns = {
        attribute: run.reader.optional("ec2", "DescribeVpcAttribute", missing=("InvalidVpcID.NotFound",), VpcId=vpc_id, Attribute=attribute)
        for attribute in ("enableDnsSupport", "enableDnsHostnames")
    }
    subnets = run.reader.optional("ec2", "DescribeSubnets", key="Subnets", missing=("InvalidSubnetID.NotFound",), SubnetIds=subnet_ids)
    endpoints = run.reader.optional(
        "ec2", "DescribeVpcEndpoints", key="VpcEndpoints", missing=("InvalidVpcEndpointId.NotFound",),
        VpcEndpointIds=[run.var("SCL_EXECUTE_API_VPC_ENDPOINT_ID")],
    )  # fmt: skip
    if run.planning:
        return
    blocks = {row.get("CidrBlock") for row in vpcs or []} | {a.get("CidrBlock") for row in vpcs or [] for a in row.get("CidrBlockAssociationSet") or []}
    run.check("network.vpc_exists", bool(vpcs) and run.var("SCL_VPC_CIDR_BLOCK") in blocks, "SCL_VPC_ID 的 VPC 在，SCL_VPC_CIDR_BLOCK 是它的网段", sorted(filter(None, blocks)) or "不存在")
    off = sorted(name for name, response in dns.items() if not ((response or {}).get(name[0].upper() + name[1:]) or {}).get("Value"))
    run.check("network.vpc_dns", not off, "VPC 的 enableDnsSupport 和 enableDnsHostnames 都开着", {"没开的": off})
    by_id = {row["SubnetId"]: row for row in subnets or []}
    zones = run.var("SCL_VPC_AZS").split(",")
    placed = {
        name: [(by_id.get(subnet) or {}).get("AvailabilityZone") for subnet in run.var(name).split(",")]
        for name in ("SCL_VPC_PUBLIC_SUBNET_IDS", "SCL_VPC_PRIVATE_SUBNET_IDS")
    }
    elsewhere = sorted(subnet for subnet in subnet_ids if (by_id.get(subnet) or {}).get("VpcId") != vpc_id)
    run.check("network.subnets_in_vpc", not elsewhere, "四个子网都在 SCL_VPC_ID 的 VPC 里", {"不在的": elsewhere})
    run.check("network.subnets_in_zones", all(found == zones for found in placed.values()), "两组子网的可用区都是 SCL_VPC_AZS，顺序相同", placed)
    endpoint = (endpoints or [{}])[0]
    usable = (
        endpoint.get("VpcId") == vpc_id and endpoint.get("State") == "available" and endpoint.get("VpcEndpointType") == "Interface"
        and str(endpoint.get("ServiceName", "")).endswith(".execute-api") and bool(endpoint.get("PrivateDnsEnabled"))
    )  # fmt: skip
    run.check(
        "network.execute_api_endpoint", usable, "SCL_EXECUTE_API_VPC_ENDPOINT_ID 是这个 VPC 里可用的 execute-api 接口端点，私有 DNS 开着",
        {key: endpoint.get(key) for key in ("VpcId", "State", "VpcEndpointType", "ServiceName", "PrivateDnsEnabled")} if endpoint else "不存在",
    )  # fmt: skip


def environment_network(run: Run) -> None:
    """网络这一步做完之后的样子：我们建的，VPC 栈就绪、开着终止保护、输出就是记下的那一组；两种都核对记下的 VPC。

    没有单独的“网络之后”一步：这些在构建主机之前和之后各查一次（构建主机是第一个往这个 VPC 里放东西的），
    验收时也就跟着构建主机那一项再查一遍。数据服务的网络栈自己拥有 VPC 的已有环境没有这一组值，不查。
    """
    if not run.var("SCL_VPC_ID"):
        run.skip("network.recorded", "数据服务的网络栈自己拥有 VPC 的环境：没有网络这一步，也没有它记下的那一组值")
        return
    names = run.names
    if given_vpc(run):
        run.skip("network.vpc_stack", "装进已有的 VPC：没有 VPC 栈")
    else:
        stack = run.stack_ready("network.stack_ready", names.vpc_stack)
        if not run.planning and stack is not None:
            protected = bool(stack.get("EnableTerminationProtection"))
            run.check("network.termination_protection", protected, "终止保护已开", protected)
            actual = outputs(stack)
            different = sorted(key for key, name in NETWORK_OUTPUT_VARIABLES.items() if actual.get(key) != run.var(name))
            run.check("network.outputs_match_variables", not different, f"{len(NETWORK_OUTPUT_VARIABLES)} 个输出与变量文件逐项相同", {"不同的输出": different})
    recorded_network(run)


def pre_buildhost(run: Run) -> None:
    # 构建主机栈不建网络：它放在环境的 VPC 的第一个私有子网里，经那里的 NAT 出网（platform/buildhost/README.md）。
    run.stack_deployable("buildhost.stack_absent_or_stable", run.names.buildhost_stack, cdk=False)
    environment_network(run)
    if not run.var("SCL_VPC_ID"):
        return
    subnet_id = run.var("SCL_VPC_PRIVATE_SUBNET_IDS").split(",")[0]
    subnets = run.reader.optional("ec2", "DescribeSubnets", key="Subnets", missing=("InvalidSubnetID.NotFound",), SubnetIds=[subnet_id])
    if run.planning:
        return
    subnet = (subnets or [{}])[0]
    fits = subnet.get("VpcId") == run.var("SCL_VPC_ID") and not subnet.get("MapPublicIpOnLaunch")
    run.check(
        "buildhost.private_subnet", fits, "第一个私有子网在 SCL_VPC_ID 的 VPC 里，并且不给实例自动分配公网地址",
        {"VpcId": subnet.get("VpcId"), "MapPublicIpOnLaunch": subnet.get("MapPublicIpOnLaunch")} if subnet else "不存在",
    )  # fmt: skip


def post_buildhost(run: Run) -> None:
    environment_network(run)
    name = run.names.buildhost_stack
    tag_filter = "tag:aws:cloudformation:stack-name"
    run.stack_ready("buildhost.stack_ready", name)
    reservations = run.reader.call("ec2", "DescribeInstances", key="Reservations", Filters=[{"Name": tag_filter, "Values": [name]}])
    managed = run.reader.call(
        "ssm", "DescribeInstanceInformation", key="InstanceInformationList", Filters=[{"Key": tag_filter, "Values": [name]}]
    )
    if run.planning:
        return
    states = [
        instance["State"]["Name"] for reservation in reservations for instance in reservation.get("Instances", [])
        if instance["State"]["Name"] != "terminated"
    ]  # fmt: skip
    run.check("buildhost.one_instance", len(states) == 1 and states[0] in ("running", "stopped"), "恰好一台实例，在运行或已停机", states)
    if states == ["running"]:
        pings = [row.get("PingStatus") for row in managed]
        run.check("buildhost.ssm_online", pings == ["Online"], "Systems Manager 里在线", pings)


def _days_left(not_after: str, now: dt.datetime) -> int | None:
    """到期日（栈输出里的 ISO 8601 时间）离现在还有几整天；读不出来是 None。"""
    try:
        moment = dt.datetime.fromisoformat(not_after.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return (moment - now).days


def certificates_not_expiring(
    run: Run, actual: dict[str, str], check_id: str, *, all_required: bool, being_renewed: tuple[str, ...] = ()
) -> None:
    """三个到期日都还有 ``CERTIFICATE_RENEW_DAYS`` 天以上。到期日照原样放进结果里，台账从这里抄。

    ``all_required`` 为假时（阶段一之前，栈可能还没有这几个输出）没有的输出不算不通过：
    重做阶段一之后就有了。``being_renewed`` 是接下来这次部署就要重签的那几张：它们快到期正是这次部署的
    原因，不拦。
    """
    dates = {label: actual.get(output, "") for output, label in CERTIFICATE_EXPIRY_OUTPUTS}
    left = {label: _days_left(value, run.now) if value else None for label, value in dates.items()}
    short = sorted(
        label for label, value in dates.items()
        if (left[label] is None or left[label] < CERTIFICATE_RENEW_DAYS) and (value or all_required) and label not in being_renewed
    )  # fmt: skip
    run.check(
        check_id, not short,
        f"入口的服务器证书、控制台的服务器证书、CA 离到期都还有 {CERTIFICATE_RENEW_DAYS} 天以上"
        "（不会自动续期：服务器证书改 SCL_ENTRY_CERTIFICATE_GENERATION 重做阶段一；换 CA 见 coa/docs/cn/interfaces/entry.md 第 3 节）",
        {
            "到期日": {label: value or "没有这个输出" for label, value in dates.items()}, "剩余天数": left, "不够的": short,
            **({"这次部署会重签的": sorted(being_renewed)} if being_renewed else {}),
        },
    )  # fmt: skip


def ca_generation(run: Run, actual: dict[str, str]) -> tuple[str, str]:
    """（identity 栈现在的 CA 代数，变量文件要的 CA 代数）。没有输出的栈、没填的变量都是第一代。"""
    return actual.get("EntryCaGeneration") or FIRST_GENERATION, run.var("SCL_ENTRY_CA_GENERATION") or FIRST_GENERATION


def network_stack_kind(run: Run, network: dict[str, Any] | None) -> None:
    """数据服务的网络栈和变量说的是同一种环境：它自己拥有 VPC，当且仅当变量里没有 ``SCL_VPC_ID``。

    和部署脚本同一条规则（coa/scripts/cn_deploy_config.py）：换一种方式部署，CloudFormation 会去建第二个 VPC
    并替换所有安全组，或者删掉正在用的 VPC。分辨只看栈的资源，不看版本号。栈还不在时不拦。
    """
    if network is None and not run.planning:
        return
    resources = run.reader.call(
        "cloudformation", "ListStackResources", key="StackResourceSummaries", StackName=run.names.coa_stack("network")
    )
    if run.planning:
        return
    owns = any(row.get("ResourceType") == "AWS::EC2::VPC" for row in resources or [])
    handed = bool(run.var("SCL_VPC_ID"))
    run.check(
        "coa.network_stack_matches_variables", owns != handed,
        "网络栈自己拥有 VPC 的环境不带 SCL_VPC_ID；VPC 不属于任何组件的环境带着它",
        {"网络栈自己拥有 VPC": owns, "变量里有 SCL_VPC_ID": handed},
    )


def pre_coa_phase1(run: Run) -> None:
    names = run.names
    addresses(run)
    identity = run.stack(names.coa_stack("identity"))
    network = run.stack(names.coa_stack("network"))
    coa_stacks_deployable(run)
    llm_secret(run)
    cdk_bootstrap(run)
    network_stack_kind(run, network)
    if run.planning:
        return
    if identity is not None and identity["StackStatus"] != "ROLLBACK_COMPLETE":
        # deploy.sh 的阶段一不做这项核对：拿错变量文件重跑，入口会被换到另一个地址。
        actual = outputs(identity)
        same = actual.get("EntryIpAddress") == run.var("SCL_ENTRY_IP_ADDRESS") and actual.get("EntryAllocationId") == run.var("SCL_ENTRY_EIP_ALLOCATION_ID")
        run.check("coa.identity_keeps_its_address", same, "已有的 identity 栈用的就是变量文件里的入口地址和分配 ID", same)
        launchpad_same = actual.get("LaunchpadOrigin") == run.var("SCL_LAUNCHPAD_ORIGIN")
        run.check("coa.identity_keeps_launchpad_origin", launchpad_same, "已有的 identity 栈登记的就是变量文件里的 Launchpad 来源", launchpad_same)
        # 与 deploy.sh 同一条规则（coa/scripts/cn_deploy_config.py）：代数不同就是换 CA，要有写着同一代的确认。
        deployed, wanted = ca_generation(run, actual)
        kept = deployed == wanted or run.var("SCL_ENTRY_CA_REPLACE_CONFIRM") == wanted
        run.check(
            "coa.identity_keeps_its_ca", kept,
            "这次部署不换 CA：SCL_ENTRY_CA_GENERATION 就是 identity 栈现在的代数；要换，SCL_ENTRY_CA_REPLACE_CONFIRM 写同一个值"
            "（换了之后所有人要重新导入 CA 证书，Launchpad 主机要手工写入新 CA）",
            {"identity 栈现在的代数": deployed, "变量文件要的代数": wanted, "确认": run.var("SCL_ENTRY_CA_REPLACE_CONFIRM") or "没填"},
        )  # fmt: skip
        # 快到期的证书拦住部署，除非这次部署正是来重签它的：证书代数换了就重签两张服务器证书，
        # CA 代数换了（上面已核对过确认）就连 CA 一起换。
        new_ca = deployed != wanted
        new_certificates = new_ca or (run.var("SCL_ENTRY_CERTIFICATE_GENERATION") or FIRST_GENERATION) != (
            actual.get("EntryCertificateGeneration") or FIRST_GENERATION
        )
        labels = [label for _, label in CERTIFICATE_EXPIRY_OUTPUTS]
        renewed = tuple(labels if new_ca else labels[:2] if new_certificates else ())
        certificates_not_expiring(run, actual, "coa.certificates_not_expiring", all_required=False, being_renewed=renewed)


def post_coa_phase1(run: Run) -> None:
    names = run.names
    ready = coa_stacks_ready(run, COA_PHASE_ONE, "coa.phase1_stacks_ready")
    identity = run.stack(names.coa_stack("identity"))
    services = {
        label: run.reader.optional(
            "ecs", "DescribeServices", missing=("ClusterNotFoundException",),
            cluster=f"{names.coa}-{label}-cluster", services=[f"{names.coa}-{label}"],
        )
        for label in ("entry", "idp")
    }  # fmt: skip
    tls = run.reader.optional(
        "secretsmanager", "DescribeSecret", missing=("ResourceNotFoundException",), SecretId=f"{names.coa}-entry/launchpad-tls"
    )
    entry_address = run.reader.optional(
        "ec2", "DescribeAddresses", key="Addresses", missing=("InvalidAllocationID.NotFound",),
        AllocationIds=[run.var("SCL_ENTRY_EIP_ALLOCATION_ID")],
    )  # fmt: skip
    data = data_resources(run, ("identity",))
    if run.planning or not ready:
        return
    actual = outputs(identity)
    entry_ip, origin = run.var("SCL_ENTRY_IP_ADDRESS"), run.var("SCL_LAUNCHPAD_ORIGIN")
    expected = {
        "EntryIpAddress": entry_ip,
        "EntryAllocationId": run.var("SCL_ENTRY_EIP_ALLOCATION_ID"),
        "EntryOrigin": run.var("LPCOA_ENTRY_ORIGIN"),
        "LaunchpadOrigin": origin,
        "LaunchpadRedirectUri": f"{origin}{LAUNCHPAD_CALLBACK_PATH}",
        # 这一步产生的值：Launchpad 主机被允许调的只读函数。4b 的配置用的就是变量里的这个名字。
        "DirectoryFunctionName": run.var("LPCOA_IDP_DIRECTORY_FUNCTION"),
    }
    different = sorted(key for key, value in expected.items() if actual.get(key) != value)
    run.check("coa.identity_outputs_match_variables", not different, "identity 栈的地址、来源、回调地址、只读函数名与变量文件相同", {"不同的输出": different})
    if run.var("SCL_VPC_ID"):
        # VPC 不属于任何组件的环境：网络栈用的就是记下的那个 VPC
        used = outputs(run.stack(names.coa_stack("network"))).get("VpcId")
        run.check("coa.network_stack_in_the_recorded_vpc", used == run.var("SCL_VPC_ID"), "网络栈的输出 VpcId 等于 SCL_VPC_ID", used or "没有这个输出")
    # 签发者 = <入口的来源>/idp/realms/platform（coa/scripts/cn_deploy_config.py 按同一个式子核对）。
    issuer_ok = actual.get("IssuerUrl", "") == f"{run.var('LPCOA_ENTRY_ORIGIN')}{IDP_REALM_PATH}"
    run.check("coa.issuer_on_entry_address", issuer_ok, f"签发者地址是 <入口的来源>{IDP_REALM_PATH}", issuer_ok)
    for label, response in services.items():
        rows = (response or {}).get("services") or []
        counts = [(row.get("desiredCount"), row.get("runningCount")) for row in rows]
        run.check(f"coa.{label}_service_running", counts == [(1, 1)], "Fargate 服务 1/1", counts or "不存在")
    run.check("coa.launchpad_tls_secret", tls is not None and not tls.get("DeletedDate"), "Launchpad 的证书密钥对象存在（只看元数据）", tls is not None)
    associated = bool(entry_address) and bool(entry_address[0].get("AssociationId"))
    run.check("coa.entry_address_in_use", associated, "入口地址已关联到入口的 NLB", associated)
    # 证书：部署出来的两个代数就是变量文件里的（没填是 1），三个到期日都还远。台账里的到期日从这一项的结果抄。
    generations = {
        "EntryCertificateGeneration": run.var("SCL_ENTRY_CERTIFICATE_GENERATION") or FIRST_GENERATION,
        "EntryCaGeneration": run.var("SCL_ENTRY_CA_GENERATION") or FIRST_GENERATION,
    }
    deployed = {key: actual.get(key) or "没有这个输出" for key in generations}
    run.check(
        "coa.certificate_generations_match_variables", deployed == generations,
        "identity 栈的证书代数和 CA 代数就是变量文件里的（改了变量之后重做过一次 COA 阶段一）",
        {"identity 栈": deployed, "变量文件": generations},
    )  # fmt: skip
    certificates_not_expiring(run, actual, "coa.certificates_not_expiring", all_required=True)
    if run.var("SCL_LAUNCHPAD_HOST_ADDRESS"):
        # 主机的地址在地址栈里，第一次阶段一就带着它：入口从一开始就认控制台主机，之后不用为它重做。
        # （主机栈自己持有地址的环境在主机建好之前没有这个值；那时这一条不查，由 post 4b 和 pre 5c 查。）
        coa_knows_host_address(run, "coa.launchpad_host_address_applied", actual)
    data_stacks_termination_protection(run, ("identity",))  # 阶段一建的三个栈里只有它带数据
    data_deletion_protection(run, data, kinds=("AWS::RDS::DBInstance",))


def pre_coa_phase2(run: Run) -> None:
    names = run.names
    coa_stacks_ready(run, COA_PHASE_ONE, "coa.phase1_stacks_ready")
    coa_stacks_deployable(run)
    frozen_sources = run.stack(FROZEN_SOURCES_STACK)
    config = run.reader.call(
        "ssm", "DescribeParameters", key="Parameters",
        ParameterFilters=[{"Key": "Name", "Option": "Equals", "Values": [names.coa_config_parameter]}],
    )  # fmt: skip
    llm_secret(run)
    if run.planning or names.coa_stack(LOGS_POLICY_STACK) not in run.stacks():
        logs_policy_headroom(run, LOGS_POLICIES_NEEDED)
    if run.planning:
        return
    run.check("coa.config_parameter_exists", len(config) == 1, f"{names.coa_config_parameter} 已写入（只看元数据；内容由 deploy.sh 自己核对）", len(config))
    status = (frozen_sources or {}).get("StackStatus", "不存在")
    run.check("frozen.sources_stack_idle", not status.endswith("_IN_PROGRESS"), f"默认部署的 {FROZEN_SOURCES_STACK} 没有在部署（两边不同时写 Lake Formation 设置）", status)


def post_coa_phase2(run: Run) -> None:
    names = run.names
    ready = coa_stacks_ready(run, COA_ALL, "coa.all_stacks_ready")
    runtimes_ready(run, "coa.runtimes_ready", [f"{names.coa_runtime_prefix}context_manager", f"{names.coa_runtime_prefix}mcp_server"])
    data = data_resources(run, COA_DATA_STACKS)
    if run.planning or not ready:
        return
    data_stacks_termination_protection(run, COA_PROTECTED)
    data_deletion_protection(run, data, kinds=tuple(DATA_KINDS))


def pre_launchpad(run: Run) -> None:
    names = run.names
    addresses(run)
    cdk_bootstrap(run)
    launchpad_inputs(run)
    for name in names.launchpad_stacks:
        run.stack_deployable(f"launchpad.stack_stable.{name}", name, cdk=name != run.var("LPCOA_LAUNCHPAD_STACK_NAME") and "nlb" not in name)
    # 主机栈不分配弹性 IP：主机自己的地址是地址栈给的（addresses 里已经核对过它存在、还没被别的资源占用）。


def launchpad_host_address(run: Run, check_id: str, *, applied: bool = False) -> None:
    """变量里的"主机自己的地址"就是主机栈的输出 PublicIp；``applied`` 时还要求 COA 已经用上了它。

    数据页面的请求都由控制台主机转发给 COA 入口，入口按来源地址设上限；COA 靠这个变量知道
    哪个地址是"控制台所有用户共用的来源"，也只接受从这个地址来的控制台令牌。没填、填错，或者以后
    哪次 COA 部署没带，数据页面的请求在入口全部是 401，主机也被当成普通来源（50 个连接），而且
    没有别的地方会报错。

    这个值是地址栈给的（输出 HostIpAddress），主机栈把那个地址关联到实例上、再原样报在 PublicIp 里；
    两者相同说明主机确实用上了 COA 被告知的那个地址。主机栈自己持有地址的环境里它是主机栈分配的地址，
    同一条核对照样成立。
    """
    host = run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME"))
    if run.planning:
        return
    actual = outputs(host).get("PublicIp", "")
    recorded = run.var("SCL_LAUNCHPAD_HOST_ADDRESS")
    run.check(
        check_id, bool(actual) and recorded == actual,
        "SCL_LAUNCHPAD_HOST_ADDRESS 就是 Launchpad 主机栈的输出 PublicIp（地址栈给主机的地址已经用在主机上）",
        {"主机栈的输出 PublicIp": actual or "没有", "SCL_LAUNCHPAD_HOST_ADDRESS": recorded or "没填"},
    )  # fmt: skip
    if applied:
        coa_knows_host_address(run, f"{check_id}_applied", outputs(run.stack(run.names.coa_stack("identity"))))


def coa_knows_host_address(run: Run, check_id: str, identity_outputs: dict[str, str]) -> None:
    """COA 阶段一带着主机的地址部署过：identity 栈给控制台签证书用的地址里有它（入口的"共用来源"用的是同一个值）。"""
    recorded = run.var("SCL_LAUNCHPAD_HOST_ADDRESS")
    signed = identity_outputs.get("LaunchpadCertificateAddresses", "")
    run.check(
        check_id, bool(recorded) and recorded in signed.split(","),
        "identity 栈的输出 LaunchpadCertificateAddresses 里有 SCL_LAUNCHPAD_HOST_ADDRESS（COA 阶段一是带着主机的地址部署的）",
        signed or "没有这个输出",
    )  # fmt: skip


def launchpad_host_state(run: Run) -> None:
    """主机上的状态保得住：数据卷在、加密、挂在这台主机上而且不随它删除；两个栈和实例的终止保护都开着。

    这些都由 launchpad/scripts/deploy_cn.py 在建成之后打开并读回过；这里再从账号里只读地读一遍，
    之后任何时候都可以重跑（post 4b），用来发现"后来被谁关掉了"。只读：不改任何东西。
    台账没有备份：卷丢了或台账坏了，办法是用代码重新部署。
    """
    names = run.names
    state_stack, host = run.stack(names.host_state_stack), run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME"))
    state_out, host_out = outputs(state_stack), outputs(host)
    volume_id, instance = state_out.get("DataVolumeId", ""), host_out.get("InstanceId", "")
    run.reader.follow_up("ec2:DescribeVolumes（状态栈输出的那个卷）、ec2:DescribeInstanceAttribute（主机实例的 disableApiTermination）")
    if run.planning:
        return
    off = sorted(
        name for name, stack in ((names.host_state_stack, state_stack), (run.var("LPCOA_LAUNCHPAD_STACK_NAME"), host))
        if not (stack or {}).get("EnableTerminationProtection")
    )  # fmt: skip
    run.check("launchpad.host_stacks_protected", not off, "主机栈和主机状态栈的终止保护都开着（deploy_cn.py apply 打开并读回）", {"没开的": off})
    same_volume = bool(volume_id) and host_out.get("DataVolumeId") == volume_id
    run.check(
        "launchpad.data_volume_is_the_state_stacks", same_volume,
        "主机栈的输出 DataVolumeId 就是状态栈的输出 DataVolumeId（主机用的是状态栈那块卷，不是自己另建的）",
        {"状态栈": volume_id or "没有这个输出", "主机栈": host_out.get("DataVolumeId") or "没有这个输出"},
    )  # fmt: skip
    rows = run.reader.optional("ec2", "DescribeVolumes", key="Volumes", missing=("InvalidVolume.NotFound",), VolumeIds=[volume_id]) if volume_id else None
    volume = rows[0] if rows else {}
    attached = [item for item in volume.get("Attachments") or [] if item.get("State") == "attached"]
    ok = (
        bool(volume) and volume.get("Encrypted") is True and bool(instance)
        and [item.get("InstanceId") for item in attached] == [instance]
        and not any(item.get("DeleteOnTermination") for item in attached)
    )  # fmt: skip
    run.check(
        "launchpad.data_volume", ok, "数据卷存在、已加密、只挂在这台主机上，而且不随实例删除",
        {
            "存在": bool(volume), "加密": volume.get("Encrypted"), "主机实例": instance or "主机栈没有输出 InstanceId",
            "挂在": [item.get("InstanceId") for item in attached], "随实例删除": [bool(item.get("DeleteOnTermination")) for item in attached],
        },
    )  # fmt: skip
    protected = None
    if instance:
        attribute = run.reader.optional(
            "ec2", "DescribeInstanceAttribute", missing=("InvalidInstanceID.NotFound",), InstanceId=instance, Attribute="disableApiTermination"
        )
        protected = bool((attribute or {}).get("DisableApiTermination", {}).get("Value")) if attribute is not None else None
    run.check("launchpad.instance_protected", protected is True, "主机实例的终止保护开着", {True: "开着", False: "没开", None: "读不到这台实例"}[protected])


#: 主机模板按 ID 接收网络的四个参数 → 它应当等于的那个记下来的值。
HOST_NETWORK_PARAMETERS = {
    "VpcId": lambda run: run.var("SCL_VPC_ID"),
    "PublicSubnetId": lambda run: (run.var("SCL_VPC_PUBLIC_SUBNET_IDS") or "").split(",")[0],
    "PrivateSubnetIds": lambda run: run.var("SCL_VPC_PRIVATE_SUBNET_IDS"),
    "S3PrefixListId": lambda run: run.var("LPCOA_S3_PREFIX_LIST_ID"),
}


def launchpad_host_network(run: Run) -> None:
    """主机栈拿到的就是网络这一步记下的那个网络：四个参数逐项相同，实例在第一个公有子网里。

    部署配置文件里的这四项在部署之前对过变量（``launchpad_config_problems``）；这里读的是栈上实际生效的值，
    和实例实际所在的子网——负载均衡在第一个公有子网里，主机不在那里的话它够不着。数据卷只能挂在同一个可用区的
    实例上，“卷挂在这台主机上”那一条已经说明两者同区，不另查。

    只对 VPC 不属于任何组件的环境：主机栈自己拥有网络的环境没有这四个参数，升级也不给它套模板。
    """
    if not run.var("SCL_VPC_ID"):
        return
    host = run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME"))
    instance = outputs(host).get("InstanceId", "") if host else ""
    run.reader.follow_up("ec2:DescribeInstances（主机栈输出的那台实例：它在哪个 VPC、哪个子网）")
    if run.planning:
        return
    given = {row["ParameterKey"]: row.get("ParameterValue") for row in (host or {}).get("Parameters") or []}
    wanted = {name: recorded(run) for name, recorded in HOST_NETWORK_PARAMETERS.items()}
    different = {name: {"栈上": given.get(name, "没有这个参数"), "记下的": value} for name, value in wanted.items() if given.get(name) != value}
    run.check(
        "launchpad.host_stack_network_parameters", not different,
        f"主机栈的 {'、'.join(wanted)} 四个参数就是网络这一步记下的值", {"不同的": different},
    )  # fmt: skip
    rows = run.reader.optional("ec2", "DescribeInstances", key="Reservations", missing=("InvalidInstanceID.NotFound",), InstanceIds=[instance]) if instance else None
    found = next((item for row in rows or [] for item in row.get("Instances") or []), {})
    where = {"VPC": found.get("VpcId"), "子网": found.get("SubnetId")}
    run.check(
        "launchpad.host_in_the_first_public_subnet",
        bool(found) and where == {"VPC": wanted["VpcId"], "子网": wanted["PublicSubnetId"]},
        "主机实例在记下的 VPC 的第一个公有子网里（控制台的负载均衡也在那里）",
        {"实例": instance or "主机栈没有输出 InstanceId", "在": where if found else "读不到这台实例", "应当在": {"VPC": wanted["VpcId"], "子网": wanted["PublicSubnetId"]}},
    )  # fmt: skip


def launchpad_host_model_key(run: Run) -> None:
    """主机栈拿到的“控制台读模型网关密钥的参数”就是变量里的那一个；都没有也是一致。

    主机角色读哪个参数是建主机栈时定的，后端的设置也是那时写的。装好之后才往变量里加这一项，栈上没有它，
    角色读不了那个参数，验收却会照变量去登记提供方：在这里说出来。
    """
    host = run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME"))
    if run.planning:
        return
    given = {row["ParameterKey"]: row.get("ParameterValue") for row in (host or {}).get("Parameters") or []}
    on_stack = given.get("ModelKeyParameter") or ""
    value = run.names.values.get(MODEL_KEY_PARAMETER, "")
    wanted = value if is_filled(value) else ""
    run.check(
        "launchpad.host_stack_model_key_parameter", on_stack == wanted,
        f"主机栈的 ModelKeyParameter 就是变量 {MODEL_KEY_PARAMETER}（都没有也算）。这一项在建主机栈时定：装好的环境不改它，"
        "要么把变量改回栈上的值，要么继续用这套环境自己的那一份",
        {"栈上": on_stack or "没有", "变量": wanted or "没有"},
    )  # fmt: skip


def post_launchpad(run: Run) -> None:
    names = run.names
    found = {name: (run.stack(name) or {}).get("StackStatus", "不存在") for name in names.launchpad_stacks}
    base = run.stack(names.lp_stack("launchpad-base"))
    detail = gateway(run)
    gateway_role(run, detail=detail, check_gateway=True)
    gateway_application_logs(run, detail)
    console = run.reader.optional(
        "ec2", "DescribeAddresses", key="Addresses", missing=("InvalidAllocationID.NotFound",),
        AllocationIds=[run.var("LPCOA_CONSOLE_EIP_ALLOCATION_ID")],
    )  # fmt: skip
    host_allocation = run.var("LPCOA_HOST_EIP_ALLOCATION_ID")
    host_address = host_allocation and run.reader.optional(
        "ec2", "DescribeAddresses", key="Addresses", missing=("InvalidAllocationID.NotFound",),
        AllocationIds=[host_allocation],
    )  # fmt: skip
    if run.planning:
        launchpad_host_network(run)
        launchpad_host_model_key(run)
        launchpad_host_state(run)
        return
    # UPDATE_ROLLBACK_COMPLETE：这个栈上一次更新失败、已经回滚，栈是那次更新之前的样子，可以继续更新。
    # 只认两种“完成”的话，一次回滚就让这一步从此过不了。
    settled = (*READY, "UPDATE_ROLLBACK_COMPLETE")
    bad = {name: status for name, status in found.items() if status not in settled}
    rolled_back = sorted(name for name, status in found.items() if status == "UPDATE_ROLLBACK_COMPLETE")
    run.check(
        "launchpad.stacks_ready", not bad, f"{len(found)} 个栈都是 {' 或 '.join(settled)}",
        {"不是的": bad, "上一次更新失败并已回滚的（栈是那次更新之前的样子）": rolled_back},
    )  # fmt: skip
    same = outputs(base).get("GatewayRoleArn") == run.var("LPCOA_GATEWAY_ROLE_ARN")
    run.check("launchpad.gateway_role_output_matches_variable", same, "基础栈输出 GatewayRoleArn 与 LPCOA_GATEWAY_ROLE_ARN 逐字相同", same)
    associated = bool(console) and bool(console[0].get("AssociationId"))
    run.check("launchpad.console_address_in_use", associated, "控制台地址已关联到 NLB", associated)
    if host_allocation:
        # 地址栈给主机的那个地址关联在这台主机的实例上（主机栈自己持有地址的环境没有这个变量，地址是主机栈自己的）
        instance = outputs(run.stack(run.var("LPCOA_LAUNCHPAD_STACK_NAME"))).get("InstanceId")
        holder = (host_address or [{}])[0].get("InstanceId")
        run.check(
            "launchpad.host_address_in_use", bool(instance) and holder == instance,
            "LPCOA_HOST_EIP_ALLOCATION_ID 的地址关联在主机栈的实例上", {"关联的实例": holder or "没有关联", "主机栈的实例": instance or "没有这个输出"},
        )  # fmt: skip
    launchpad_host_address(run, "launchpad.host_address_recorded")
    launchpad_host_network(run)
    launchpad_host_model_key(run)
    launchpad_host_state(run)


def pre_add_identity(run: Run) -> None:
    run.stack_ready("coa.identity_stack_ready", run.names.coa_stack("identity"))


def post_add_identity(run: Run) -> None:
    secret = run.reader.optional("secretsmanager", "DescribeSecret", missing=("ResourceNotFoundException",), SecretId=run.names.service_secret)
    if run.planning:
        return
    run.check("service_identity.credentials_secret", secret is not None and not secret.get("DeletedDate"), f"{run.names.service_secret} 存在（只看元数据）", secret is not None)


def pre_identity_deploy(run: Run) -> None:
    coa_stacks_ready(run, COA_ALL, "coa.all_stacks_ready")
    coa_stacks_deployable(run)
    post_add_identity(run)
    # 每一次 COA 部署都要带着主机地址：漏了，入口就不再认控制台主机
    launchpad_host_address(run, "coa.launchpad_host_address_carried", applied=True)


def service_runtime(run: Run) -> None:
    names = run.names
    runtimes = runtimes_ready(run, "service_runtime.ready", [run.var("LPCOA_SERVICE_RUNTIME_NAME")])
    mcp = run.stack(names.coa_stack("mcp"))
    if run.planning:
        return
    row = runtimes.get(run.var("LPCOA_SERVICE_RUNTIME_NAME")) or {}
    same = row.get("agentRuntimeArn") == run.var("LPCOA_SERVICE_RUNTIME_ARN")
    run.check("service_runtime.arn_matches_variable", same, "账号里这个 runtime 的 ARN 就是 LPCOA_SERVICE_RUNTIME_ARN", same)
    same = outputs(mcp).get(names.service_output) == run.var("LPCOA_SERVICE_RUNTIME_ARN")
    run.check("service_runtime.stack_output_matches_variable", same, f"mcp 栈输出 {names.service_output} 与变量相同（runtime 被替换后 ARN 会变）", same)


#: mcp 栈给每个服务身份写的参数：``/<前缀>/mcp/service/<身份名>/`` 下的名字（test_preflight_contract 对着栈的源码核对）。
SERVICE_PARAMETERS = ("caller-role-arn", "principal", "runtime-arn")
#: 服务身份里有 userTokenSealerRoleArn、userTokenKeyAlias（谁加密、钥叫什么）时，栈建钥并多写的这一个：钥的 ARN。
USER_TOKEN_KEY_PARAMETER = "user-token-key-arn"
#: mcp 栈给每个服务身份建的告警，名字去掉 ``<前缀>-<环境>-mcp-svc-<身份名>-``。
#: namespaces-changed：开放的数据域经初始化函数被改（或有人试图改）时响的那一个。
SERVICE_ALARMS = ("namespaces-changed", "refusals", "volume")


def service_parameters_wanted(run: Run) -> list[str]:
    """这个服务身份的配置让 mcp 栈写下的参数名。两项有一项栈就建钥（只有一项时合成就拒绝了）。"""
    name = run.var("LPCOA_IDENTITY_NAME")
    identities = json.loads(run.var("SCL_MCP_SERVICE_IDENTITIES"))
    seals = any(item.get("name") == name and ("userTokenSealerRoleArn" in item or "userTokenKeyAlias" in item) for item in identities)
    return sorted((*SERVICE_PARAMETERS, *((USER_TOKEN_KEY_PARAMETER,) if seals else ())))


def service_parameters(run: Run, rows: list[dict[str, Any]]) -> None:
    """服务身份的参数按名字核对：该有的都在，没有这一版 mcp 栈不写的。只看元数据。"""
    path = f"{run.names.service_parameter_path}/"
    wanted, found = service_parameters_wanted(run), sorted(row["Name"].removeprefix(path) for row in rows)
    missing, unknown = [name for name in wanted if name not in found], [name for name in found if name not in wanted]
    run.check(
        "service_identity.parameters", not missing and not unknown,
        f"{path} 下恰好是 {'、'.join(wanted)}（只看元数据）。缺的：这一次阶段二没有带着这份服务身份配置部署；"
        "不认识的：这一版的 mcp 栈不写它（别的版本留下的，或者是手工写的），先查清是谁写的",
        {"缺的": missing, "不认识的": unknown} if missing or unknown else found,
    )  # fmt: skip


def post_identity_deploy(run: Run) -> None:
    names = run.names
    ready = coa_stacks_ready(run, COA_ALL, "coa.all_stacks_ready")
    service_runtime(run)
    data = data_resources(run, COA_DATA_STACKS)
    table = run.reader.optional("dynamodb", "DescribeTable", missing=("ResourceNotFoundException",), TableName=names.rate_table)
    parameters = run.reader.call(
        "ssm", "DescribeParameters", key="Parameters",
        ParameterFilters=[{"Key": "Path", "Option": "Recursive", "Values": [names.service_parameter_path]}],
    )  # fmt: skip
    alarms = run.reader.call("cloudwatch", "DescribeAlarms", key="MetricAlarms", AlarmNamePrefix=names.service_alarm_prefix)
    if run.planning:
        return
    status = (table or {}).get("Table", {}).get("TableStatus", "不存在")
    run.check("service_identity.rate_table", status == "ACTIVE", f"{names.rate_table} 是 ACTIVE", status)
    service_parameters(run, parameters)
    found = sorted(alarm["AlarmName"].removeprefix(names.service_alarm_prefix) for alarm in alarms)
    run.check("service_identity.alarms", found == list(SERVICE_ALARMS), f"{'、'.join(SERVICE_ALARMS)} 三个告警", found)
    if ready:
        # 这一次阶段二把八个带数据的栈又部署了一遍：终止保护应当还开着（栈定义里不写的话，部署会在这里把它关掉）。
        data_stacks_termination_protection(run, COA_PROTECTED)
        # 这一次阶段二新建了 mcp 栈的计数表：它和别的表一样，要在部署之后的那一步里打开删除保护。
        data_deletion_protection(run, data, kinds=tuple(DATA_KINDS), must_have=(names.rate_table,))


def post_log_retention(run: Run) -> None:
    prefix = f"/aws/bedrock-agentcore/runtimes/{run.names.service_runtime_id}-DEFAULT"
    groups = run.reader.call("logs", "DescribeLogGroups", key="logGroups", logGroupNamePrefix=prefix)
    if run.planning:
        return
    retention = [group.get("retentionInDays") for group in groups]
    run.check("service_runtime.log_retention", retention == [SERVICE_LOG_RETENTION_DAYS], f"专用 runtime 的日志组保留 {SERVICE_LOG_RETENTION_DAYS} 天", retention or "日志组不存在")


def pre_put_policy(run: Run) -> None:
    service_runtime(run)
    gateway_role(run)


def post_put_policy(run: Run) -> None:
    """runtime 和 DEFAULT 端点上各有一份策略，放行的主体恰好是网关角色。"""
    wanted = run.var("LPCOA_GATEWAY_ROLE_ARN")
    arn = run.var("LPCOA_SERVICE_RUNTIME_ARN")
    gateway_role(run)
    documents = {
        label: run.reader.optional(CP, "GetResourcePolicy", missing=("ResourceNotFoundException",), resourceArn=resource)
        for label, resource in (("runtime", arn), ("endpoint", f"{arn}/runtime-endpoint/DEFAULT"))
    }
    if run.planning:
        return
    for label, response in documents.items():
        # 策略删除后读回是“成功但没有 policy 字段”，与“不存在”同样处理。
        text = (response or {}).get("policy")
        check_id = f"resource_policy.{label}_allows_gateway_role"
        if not text:
            run.check(check_id, False, "有策略，放行的主体是网关角色", "没有策略")
            continue
        try:
            statements = json.loads(text).get("Statement", [])
            allowed = sorted(
                {
                    principal
                    for statement in statements if statement.get("Effect") == "Allow"
                    for principal in _as_list((statement.get("Principal") or {}).get("AWS"))
                }
            )  # fmt: skip
        except (ValueError, AttributeError):
            run.skip(check_id, "策略文档的形状读不懂；用 cn_service_runtime_policy.py show 人工核对")
            continue
        # 角色被同名重建后，这里可能读到一串 AROA… 的内部标识，也可能仍是 ARN：
        # 不相同一定有问题，相同不代表没问题，还要看 coa-wiring precheck 的“验证时间不早于角色创建时间”。
        run.check(check_id, allowed == [wanted], "放行的主体恰好是 LPCOA_GATEWAY_ROLE_ARN", "相同" if allowed == [wanted] else f"{len(allowed)} 个主体，与变量不同")


def _as_list(value: Any) -> list[Any]:
    return [] if value is None else (value if isinstance(value, list) else [value])


def pre_wiring(run: Run) -> None:
    detail = gateway(run)
    gateway_role(run, detail=detail, check_gateway=True)
    service_runtime(run)


# ---- 步骤表 -----------------------------------------------------------------------------

Check = Callable[[Run], None]


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    pre: Check | None = None
    post: Check | None = None
    #: 脚本判断不了、要人确认的前提和验证。
    manual_pre: tuple[str, ...] = ()
    manual_post: tuple[str, ...] = ()
    #: 这一步的前提和验证由别的工具负责时，写在这里。
    delegated: str = ""


STEPS: tuple[Step, ...] = (
    Step(
        "p", "部署之前的准备（P1 到 P6）", post=post_prepare,
        manual_pre=("环境所有者已同意开始部署：从这里起会创建计费资源",),
        manual_post=(
            "P1：发布标签已打（make release-tag，v 加 VERSION）；SCL_EXPECT_COMMIT 是标签指向的提交",
            "P2：弹性 IP 提额已批（建议 20）",
            "P4：账户的部署前快照已存（snapshot）",
            "P6：spaCy 模型、Ontop 压缩包和 PyTorch 的 CPU 轮子已在这套环境自己的桶里",
        ),
    ),  # fmt: skip
    Step(
        "1", "地址栈", pre=pre_addresses, post=post_addresses,
        manual_post=("addresses.py vars 写出的八个值已写进变量文件（post 核对的正是你填的值与栈输出相同）",),
    ),  # fmt: skip
    Step(
        "1n", "网络：新建环境的 VPC，或者核对给定的 VPC", pre=pre_network,
        manual_post=("network.py 的 vars（给定的 VPC 是 given --output）写出的值已写进变量文件；做完之后的核对在步骤 2 的 pre 里",),
    ),  # fmt: skip
    Step(
        "2", "新构建主机", pre=pre_buildhost, post=post_buildhost,
        manual_post=("区内安装脚本通过", "文件服务开机自启（systemctl is-enabled）", "从主机做一次只读的 cdk diff"),
    ),  # fmt: skip
    Step(
        "3", "COA 阶段一：网络、网卡预热、身份源和入口", pre=pre_coa_phase1, post=post_coa_phase1,
        manual_pre=("构建主机上的检出在 SCL_EXPECT_COMMIT、工作树干净（deploy.sh 自己也核对）",),
        manual_post=(
            "用入口的 CA 校验入口的健康检查",
            "统一登录就绪后：身份源里有 launchpad-web 客户端且回调地址正确；一个测试账号能登录，令牌声明符合 03",
        ),
    ),  # fmt: skip
    Step(
        "4a", "COA：写部署配置、阶段二、删除保护、核对终止保护、测试数据、12 项验收", pre=pre_coa_phase2, post=post_coa_phase2,
        manual_pre=("cn_deploy_config.py --write 之后人读一遍输出：签发者里是地址栈的入口地址",),
        manual_post=("这套环境自己的测试数据和 JDBC 测试库已建", "12 项验收 summary.json 里 ok 为真、not_run 为空"),
    ),  # fmt: skip
    Step(
        "4b", "Launchpad：plan、apply、模型接入、建一个 Agent", pre=pre_launchpad, post=post_launchpad,
        manual_pre=("deploy_cn.py plan 通过", "A5 已合入（主机不会去动共用的 CDK 引导栈）"),
        manual_post=(
            "deploy_cn.py status 是 platform_ready",
            "模型提供方和模型已登记，名字带环境后缀；系统预设的自动修复已跑完",
            "登录、建一个 Agent、拿到真实的模型回答",
            "再拍一次账户快照并比对（snapshot、compare）",
        ),
    ),  # fmt: skip
    Step("5a", "在 COA 里准备要开放的数据", delegated="COA 控制台和验收脚本：命名空间是 ACTIVE；把命名空间 ID 写进变量文件"),
    Step(
        "5b", "add-service-identity", pre=pre_add_identity, post=post_add_identity,
        manual_post=("返回的 principal 已写进变量文件；客户端此时是停用的",),
    ),  # fmt: skip
    Step(
        "5c", "带服务身份的阶段二（4a 部署时已经带着服务身份配置的，这里不用再部署，只做验证）", pre=pre_identity_deploy, post=post_identity_deploy,
        manual_post=("专用 runtime 此时拒绝一切工具调用（not enabled；启用之后、还没有数据域开放时是 no_namespace_pin）",),
    ),  # fmt: skip
    Step("5d", "专用 runtime 的日志组设保留期", post=post_log_retention, manual_pre=("5c 的验证（post 5c）已通过",)),
    Step(
        "5e", "放资源策略（put），连同 5f verify、5g show", pre=pre_put_policy, post=post_put_policy,
        manual_post=(
            "5f：put 之后至少等一分钟，用管理员等效凭证跑 verify，保存输出",
            "5g：人读 show 的整份文档，调用方角色与 GatewayRoleArn 逐字相同",
        ),
    ),  # fmt: skip
    Step("5h", "停用一次再启用", delegated="初始化函数的应答：disable 返回 control=disabled，enable 成功"),
    Step("5i", "取一枚令牌只看声明", delegated="人读声明：sub 等于主体，受众 coa-mcp-service，没有 groups 和 email，有效期 300 秒"),
    Step(
        "5p", "运维命令：把开放的数据域写进服务身份的控制项（平时不做——在控制台的数据域页面上开放）", pre=pre_wiring,
        delegated="coa-wiring set-namespaces（条件写入、写完读回）和 check-namespaces（只读核对）；本工具不读表里的内容",
        manual_pre=("5a 的命名空间是 ACTIVE、LPCOA_NAMESPACE_ID 已填；5h 已启用",),
    ),  # fmt: skip
    Step("5j", "建网关目标并做通道冒烟", pre=pre_wiring, delegated="coa-wiring precheck、create-target、smoke-channel 自带逐项检查（不需要数据域：一个都没开放时冒烟得到的拒绝是 no_namespace_pin，已有开放的时是“没有点名用户”）"),
    # 专用服务只按一次调用所替的那个人读数据：授权给人，不给服务主体（给了也没有作用）。
    Step("5k", "命名空间所有者授权", delegated="COA 控制台：授权给身份源的 launchpad-users 组或个别账号；授权列表里没有服务主体"),
    Step("5l", "带数据的调用、切断开关、限额、数据域的开关", pre=pre_wiring,
         delegated="coa-wiring check-killswitch、check-limits、check-pin；合成账号开通后 smoke-granted（以该账号的身份）"),
    Step("5m", "登记工具目录", pre=pre_wiring, delegated="coa-wiring register-catalog；挂到测试 Agent 上两种 Harness 各问一遍"),
    Step(
        "5n", "网关角色重建之后重放资源策略", pre=pre_put_policy, post=post_put_policy,
        delegated="COA 一侧 disable、put、verify、show、enable；之后 coa-wiring precheck --principal",
    ),  # fmt: skip
    Step("6", "验收和收尾", delegated="验收清单（integration/acceptance/README.md）；snapshot 与 compare；残留扫描"),
)

BY_ID = {step.id: step for step in STEPS}
