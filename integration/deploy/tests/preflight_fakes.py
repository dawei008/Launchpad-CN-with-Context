"""离线测试用的桩：一份填好的变量文件，和一个按“账号现状”作答的假客户端工厂。不访问 AWS。"""

from __future__ import annotations

import copy
import datetime as dt
import json
import pathlib
from typing import Any

ACCOUNT = "123456789012"  # 占位数字
REGION = "cn-northwest-1"
ENTRY_IP, CONSOLE_IP = "203.0.113.10", "203.0.113.11"  # 文档保留网段
HOST_IP = "203.0.113.12"  # Launchpad 主机自己的地址（地址栈的输出 HostIpAddress；主机栈原样报在 PublicIp 里）
HOST_INSTANCE = "i-0aaaabbbbccccdddd"  # Launchpad 主机实例（主机栈的输出 InstanceId）
DATA_VOLUME = "vol-0123456789abcdef0"  # 主机的数据卷（状态栈的输出 DataVolumeId）
# identity 栈给出的到期日，写法与签发函数的相同（ISO 8601，毫秒，Z）。都在很远的将来，要测临近到期的用例自己改。
NOT_AFTER = "2099-01-01T00:00:00.000Z"
CA_NOT_AFTER = "2108-01-01T00:00:00.000Z"
ENTRY_ALLOCATION, CONSOLE_ALLOCATION = "eipalloc-0123456789abcdef0", "eipalloc-0aaaabbbbccccdddd"
HOST_ALLOCATION = "eipalloc-0ccccdddd00001111"  # 地址栈给主机的那个地址的分配 ID
GATEWAY_ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}-v3"
HOST_ROLE = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-cn-ops-{REGION}-v3"
USER_TOKEN_KEY = f"arn:aws-cn:kms:{REGION}:{ACCOUNT}:key/11111111-2222-4333-8444-555555555555"
RUNTIME_ARN = f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234"
SECRET_ARN = f"arn:aws-cn:secretsmanager:{REGION}:{ACCOUNT}:secret:coa3/llm-gateway-key-AbCdEf"
PRINCIPAL = "11111111-2222-3333-4444-5555aaaa6666"
NAMESPACE = "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"
# 这份检出的发布标签：v 加仓库根目录 VERSION 的内容。从文件里读，改版本号时这些测试不用跟着改。
RELEASE_TAG = "v" + (pathlib.Path(__file__).resolve().parents[3] / "VERSION").read_text(encoding="utf-8").strip()
WHEN = dt.datetime(2026, 11, 30, 8, 0, tzinfo=dt.timezone.utc)


#: 网络这一步记下的一组值（platform/network/network.py 的 vars 写出的名字）：VPC 不属于任何组件的环境。
NETWORK = {
    "SCL_VPC_ID": "vpc-0123456789abcdef0",
    "SCL_VPC_CIDR_BLOCK": "10.1.0.0/16",
    "SCL_VPC_AZS": "cn-northwest-1a,cn-northwest-1b",
    "SCL_VPC_PUBLIC_SUBNET_IDS": "subnet-0aaaaaaaaaaaaaaa1,subnet-0aaaaaaaaaaaaaaa2",
    "SCL_VPC_PRIVATE_SUBNET_IDS": "subnet-0bbbbbbbbbbbbbbb1,subnet-0bbbbbbbbbbbbbbb2",
    "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS": "rtb-0ccccccccccccccc1,rtb-0ccccccccccccccc2",
    "SCL_EXECUTE_API_VPC_ENDPOINT_ID": "vpce-0123456789abcdef0",
    "LPCOA_S3_PREFIX_LIST_ID": "pl-0123456789abcdef0",
}


def own_vpc_values() -> dict[str, str]:
    """数据服务的网络栈自己拥有 VPC 的已有环境：没有上面那一组，只有 VPC 的网段。"""
    values = {name: value for name, value in good_values().items() if name not in NETWORK}
    values["SCL_VPC_CIDR"] = "10.1.0.0/16"
    return values


def good_values() -> dict[str, str]:
    """一份全部填好、互相一致的变量。"""
    identities = [
        {
            "name": "launchpad", "principal": PRINCIPAL, "callerRoleArn": GATEWAY_ROLE,
            "callsPerMinute": 300, "callsPerDay": 50000, "defaultMaxResults": 25, "defaultIncludeProperties": False,
            # 1.0.11 起：一个人的数据令牌封给专用服务用的那把钥，由谁加密、叫什么（lpcoa_preflight/guard.user_token_key）
            "userTokenSealerRoleArn": HOST_ROLE, "userTokenKeyAlias": "alias/launchpad-coa-user-token-v3",
        }
    ]  # fmt: skip
    return {
        "LPCOA_REGION": REGION,
        "LPCOA_INTEGRATION_PREFIX": "lpcoa-v3-",
        "SCL_PREFIX": "coa3",
        "LPCOA_COA_ENV": "v3",
        "LPCOA_LAUNCHPAD_ENV": "v3",
        "LPCOA_RELEASE_TAG": RELEASE_TAG,
        "SCL_EXPECT_COMMIT": "0123456789abcdef0123456789abcdef01234567",
        "SCL_ENTRY_EIP_ALLOCATION_ID": ENTRY_ALLOCATION,
        "SCL_ENTRY_IP_ADDRESS": ENTRY_IP,
        "SCL_LAUNCHPAD_ORIGIN": f"https://{CONSOLE_IP}:8443",
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID": CONSOLE_ALLOCATION,
        "LPCOA_CONSOLE_IP_ADDRESS": CONSOLE_IP,
        "LPCOA_ENTRY_ORIGIN": f"https://{ENTRY_IP}:8443",
        "LPCOA_HOST_EIP_ALLOCATION_ID": HOST_ALLOCATION,
        **NETWORK,
        "SCL_IDP_ADMIN_USERNAME": "admin",
        "SCL_LAUNCHPAD_HOST_ADDRESS": HOST_IP,
        "SCL_LLM_BASE_URL": "https://llm.example.com/v1",
        "SCL_LLM_API_KEY_SECRET_ARN": SECRET_ARN,
        "SCL_DATA_RETENTION": "retain",
        "SCL_QUERY_TRACE_HISTORY": "true",
        "SCL_IMAGE_PIP_INDEX_URL": "https://mirror.example.com/simple",
        "SCL_IMAGE_NGINX_IMAGE": "registry.example.com/nginx:1.28",
        "SCL_IMAGE_TORCH_FIND_LINKS": "https://mirror.example.com/torch/",
        "SCL_IMAGE_TORCH_INDEX_URL": "https://mirror.example.com/simple",
        "SCL_IMAGE_SPACY_MODEL_URL": "http://172.17.0.1:8765/spacy/model.whl#sha256=abc",
        "SCL_IMAGE_ONTOP_BASE": "http://172.17.0.1:8765",
        "SCL_IMAGE_MAVEN_BASE": "https://mirror.example.com/maven",
        "SCL_BUNDLING_PIP_INDEX_URL": "https://mirror.example.com/simple",
        "LPCOA_LAUNCHPAD_STACK_NAME": "launchpad-cn-ec2-v3",
        "LPCOA_LAUNCHPAD_RELEASE_BUCKET": "lpcoa-v3-release",
        "LPCOA_CONSOLE_PASSWORD_PARAMETER": "lpcoa-console-password-v3",
        "LPCOA_IDP_EGRESS_CIDR": "203.0.113.50/32",
        "LPCOA_IDP_DIRECTORY_FUNCTION": "coa3-v3-idp-directory",
        "LPCOA_GATEWAY_NAME": "launchpad-gw-v3",
        "LPCOA_GATEWAY_ROLE_ARN": GATEWAY_ROLE,
        "LPCOA_TARGET_NAME": "coa",
        "LPCOA_IDENTITY_NAME": "launchpad",
        "LPCOA_SERVICE_PRINCIPAL": PRINCIPAL,
        "LPCOA_NAMESPACE_ID": NAMESPACE,
        "LPCOA_UNPINNED_NAMESPACE_ID": "cccccccc-1111-4222-8333-dddddddddddd",
        "LPCOA_CALLS_PER_MINUTE": "300",
        "LPCOA_CALLS_PER_DAY": "50000",
        "SCL_MCP_SERVICE_IDENTITIES": json.dumps(identities, separators=(",", ":")),
        "LPCOA_SERVICE_RUNTIME_NAME": "coa3_v3_mcp_svc_launchpad",
        "LPCOA_SERVICE_RUNTIME_ARN": RUNTIME_ARN,
        "LPCOA_MODEL_PROVIDER_NAME": "litellm",
        "LPCOA_MODEL_BASE_URL": "https://llm.example.com/v1",
        "LPCOA_MODEL_NAME": "glm-test",
        "LPCOA_CLASS_SIZE": "5",
    }


def values_without_the_host_allocation() -> dict[str, str]:
    """没有主机地址的地址栈配套的变量：没有主机地址的分配 ID；主机的地址是主机建好之后从主机栈的输出抄回来的。"""
    values = good_values()
    del values["LPCOA_HOST_EIP_ALLOCATION_ID"]
    return values


def launchpad_config_without_host_address() -> dict[str, Any]:
    """自己持有地址的主机栈的 deploy_cn.py 配置：没有 host_address（改了它，状态文件就对不上了）。"""
    config = launchpad_config()
    del config["host_address"]
    return config


def launchpad_config() -> dict[str, Any]:
    """由变量生成的 deploy_cn.py 配置，值取自 ``good_values``。"""
    v = good_values()
    return {
        "account_id": ACCOUNT, "region": REGION, "profile": "p",
        "stack_name": v["LPCOA_LAUNCHPAD_STACK_NAME"], "environment": "v3", "console_entry": "public_nlb",
        "console_address": {"allocation_id": CONSOLE_ALLOCATION, "ip_address": CONSOLE_IP},
        "host_address": {"allocation_id": HOST_ALLOCATION, "ip_address": HOST_IP},
        "release_bucket": v["LPCOA_LAUNCHPAD_RELEASE_BUCKET"], "engine_artifact": "/outside/engine.tar.gz",
        "parameters": {
            "CodeBucket": f"lpcoa-v3-artifacts-{ACCOUNT}-{REGION}", "GitCommit": v["SCL_EXPECT_COMMIT"],
            "ConsolePasswordParameter": v["LPCOA_CONSOLE_PASSWORD_PARAMETER"],
            "AllowedCidr": "203.0.113.200/32", "InstanceType": "m7g.large", "ConsolePort": "8443", "TlsMode": "selfsigned",
            "ConsoleTlsSecretName": f"{v['SCL_PREFIX']}-{v['LPCOA_COA_ENV']}-entry/launchpad-tls",
            "UnifiedSignInSecretName": f"{v['SCL_PREFIX']}-{v['LPCOA_COA_ENV']}-idp/login/launchpad-web",
            "EntryCaCertificateParameter": f"/{v['SCL_PREFIX']}/{v['LPCOA_COA_ENV']}/entry/ca-certificate",
            "IdentityDirectoryFunctionName": v["LPCOA_IDP_DIRECTORY_FUNCTION"],
            "CoaEntryOrigin": v["LPCOA_ENTRY_ORIGIN"],
            "IdentityProviderCidr": v["LPCOA_IDP_EGRESS_CIDR"],
            "VpcId": v["SCL_VPC_ID"], "PublicSubnetId": v["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")[0],
            "PrivateSubnetIds": v["SCL_VPC_PRIVATE_SUBNET_IDS"], "S3PrefixListId": v["LPCOA_S3_PREFIX_LIST_ID"],
        },
    }  # fmt: skip


def render(values: dict[str, str]) -> str:
    """写成变量文件的样子（一律单引号）。"""
    return "".join(f"{name}='{value}'\n" for name, value in values.items())


class FakeClientError(Exception):
    """长得像 botocore 的 ClientError：带 ``response``。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def _stack(name: str, *, status: str = "CREATE_COMPLETE", outputs: dict[str, str] | None = None, protected: bool = False) -> dict[str, Any]:
    return {
        "StackName": name,
        "StackId": f"arn:aws-cn:cloudformation:{REGION}:{ACCOUNT}:stack/{name}/uuid",
        "StackStatus": status,
        "CreationTime": WHEN,
        "EnableTerminationProtection": protected,
        "Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in (outputs or {}).items()],
    }


COA_STACKS = (
    "network", "eni-warm", "identity", "auth", "authnz", "storage", "vkg", "namespace", "sources",
    "metric-service", "ontology", "serve", "mcp", "data-layer", "api", "web",
)  # fmt: skip
COA_PROTECTED = ("identity", "storage", "authnz", "namespace", "sources", "serve", "metric-service", "ontology")
#: 这套环境里有“删除保护”这个设置的数据资源：栈 → [(逻辑名, 类型, 物理名)]。名字是编的，个数不是合成出来的那套。
COA_DATA_RESOURCES: dict[str, list[tuple[str, str, str]]] = {
    "identity": [("IdpDatabase", "AWS::RDS::DBInstance", "coa3-v3-idp")],
    "storage": [("GraphCluster", "AWS::Neptune::DBCluster", "coa3-v3-neptune"), ("MetadataTable", "AWS::DynamoDB::Table", "coa3-v3-metadata")],
    "authnz": [("RolesTable", "AWS::DynamoDB::Table", "coa3-v3-roles"), ("CacheTable", "AWS::DynamoDB::Table", "coa3-v3-cache-invalidation")],
    "namespace": [("NamespacesTable", "AWS::DynamoDB::Table", "coa3-v3-namespaces")],
    "sources": [("SourcesTable", "AWS::DynamoDB::Table", "coa3-v3-sources")],
    "serve": [("SessionMetadata", "AWS::DynamoDB::Table", "coa3-v3-session-metadata")],
    "metric-service": [("ImportJobsTable", "AWS::DynamoDB::Table", "coa3-v3-metric-import-jobs")],
    "ontology": [("OntologyEngineTable", "AWS::DynamoDB::Table", "coa3-v3-ontology-engine")],
    "mcp": [("ServiceCalls", "AWS::DynamoDB::Table", "coa3-v3-mcp-service-calls")],
}
#: 这套环境 ontology 栈建的 Logs 资源策略：CDK 生成的名字，前缀和环境名直接连写，没有分隔符。
NEW_LOGS_POLICY = "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B"
FROZEN_STACKS = ("coa-dev-identity", "coa-dev-sources", "launchpad-base", "launchpad-memory-domain", "launchpad-cn-ec2")


class World:
    """账号的现状。默认是“这套环境全部建好、接入做完”的样子；测试按需改动。"""

    def __init__(self) -> None:
        values = good_values()
        policy = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {"Effect": "Allow", "Principal": {"AWS": GATEWAY_ROLE}, "Action": "bedrock-agentcore:InvokeAgentRuntime"},
                    {"Effect": "Deny", "Principal": "*", "Action": "*", "Condition": {"StringNotEquals": {"aws:PrincipalArn": GATEWAY_ROLE}}},
                ],
            }
        )
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.account = ACCOUNT
        #: CloudWatch Logs 的日志投递：默认一个也没有（照手册装出来的环境就是这样）
        self.delivery_sources: list[dict[str, Any]] = []
        self.deliveries: list[dict[str, Any]] = []
        self.stacks: dict[str, dict[str, Any]] = {}
        for name in FROZEN_STACKS:
            self.stacks[name] = _stack(name)
        self.stacks["CDKToolkit"] = _stack("CDKToolkit", outputs={"BootstrapVersion": "33"})
        self.stacks["lpcoa-v3-addresses"] = _stack(
            "lpcoa-v3-addresses", protected=True,
            outputs={
                "EntryAllocationId": ENTRY_ALLOCATION, "EntryIpAddress": ENTRY_IP, "EntryOrigin": values["LPCOA_ENTRY_ORIGIN"],
                "ConsoleAllocationId": CONSOLE_ALLOCATION, "ConsoleIpAddress": CONSOLE_IP, "LaunchpadOrigin": values["SCL_LAUNCHPAD_ORIGIN"],
                "HostAllocationId": HOST_ALLOCATION, "HostIpAddress": HOST_IP,
            },
        )  # fmt: skip
        # 环境的 VPC 在它自己的栈里（我们建的）；数据服务的网络栈只是用它
        self.stacks["lpcoa-v3-vpc"] = _stack(
            "lpcoa-v3-vpc", protected=True,
            outputs={
                "VpcId": NETWORK["SCL_VPC_ID"], "VpcCidr": NETWORK["SCL_VPC_CIDR_BLOCK"], "AvailabilityZones": NETWORK["SCL_VPC_AZS"],
                "PublicSubnetIds": NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"], "PrivateSubnetIds": NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"],
                "PrivateRouteTableIds": NETWORK["SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"], "NatEgressCidr": values["LPCOA_IDP_EGRESS_CIDR"],
                "ExecuteApiVpcEndpointId": NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"],
            },
        )  # fmt: skip
        self.stacks["lpcoa-v3-buildhost"] = _stack("lpcoa-v3-buildhost")
        for name in COA_STACKS:
            self.stacks[f"coa3-v3-{name}"] = _stack(f"coa3-v3-{name}", protected=name in COA_PROTECTED)
        self.stacks["coa3-v3-identity"]["Outputs"] = _stack(
            "x",
            outputs={
                "EntryIpAddress": ENTRY_IP, "EntryAllocationId": ENTRY_ALLOCATION, "EntryOrigin": values["LPCOA_ENTRY_ORIGIN"],
                "LaunchpadOrigin": values["SCL_LAUNCHPAD_ORIGIN"],
                "LaunchpadRedirectUri": values["SCL_LAUNCHPAD_ORIGIN"] + "/api/auth/oidc/callback",
                "DirectoryFunctionName": "coa3-v3-idp-directory",
                "LaunchpadCertificateAddresses": f"{CONSOLE_IP},{HOST_IP}",
                "EntryCertificateGeneration": "1", "EntryCaGeneration": "1",
                "EntryServerCertificateNotAfter": NOT_AFTER, "LaunchpadCertificateNotAfter": NOT_AFTER, "EntryCaNotAfter": CA_NOT_AFTER,
                "IssuerUrl": values["LPCOA_ENTRY_ORIGIN"] + "/idp/realms/platform",
            },
        )["Outputs"]  # fmt: skip
        self.stacks["coa3-v3-mcp"]["Outputs"] = _stack("x", outputs={"ServiceLaunchpadRuntimeArn": RUNTIME_ARN})["Outputs"]
        # 数据服务的网络栈用的是给它的那个 VPC，自己没有 VPC 这个资源
        self.stacks["coa3-v3-network"]["Outputs"] = _stack("x", outputs={"VpcId": NETWORK["SCL_VPC_ID"]})["Outputs"]
        for name in ("launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3", "launchpad-base-v3", "launchpad-memory-domain-v3", "launchpad-memory-v3"):
            self.stacks[name] = _stack(name, protected=name == "launchpad-cn-ec2-v3")
        # 主机的状态栈：数据卷；deploy_cn.py 建成后开了终止保护
        self.stacks["launchpad-cn-host-state-v3"] = _stack(
            "launchpad-cn-host-state-v3", protected=True,
            outputs={"EnvName": "v3", "DataVolumeId": DATA_VOLUME},
        )  # fmt: skip
        self.stacks["launchpad-base-v3"]["Outputs"] = _stack("x", outputs={"GatewayRoleArn": GATEWAY_ROLE})["Outputs"]
        self.stacks["launchpad-cn-ec2-v3"]["Outputs"] = _stack(
            "x", outputs={"PublicIp": HOST_IP, "InstanceId": HOST_INSTANCE, "DataVolumeId": DATA_VOLUME}
        )["Outputs"]
        # 主机栈按 ID 接收环境的 VPC：四个参数就是网络这一步记下的值，主机在第一个公有子网里
        public, private = NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"].split(","), NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"]
        self.stacks["launchpad-cn-ec2-v3"]["Parameters"] = [
            {"ParameterKey": key, "ParameterValue": value}
            for key, value in (
                ("EnvName", "v3"), ("VpcId", NETWORK["SCL_VPC_ID"]), ("PublicSubnetId", public[0]),
                ("PrivateSubnetIds", private), ("S3PrefixListId", NETWORK["LPCOA_S3_PREFIX_LIST_ID"]),
            )
        ]  # fmt: skip
        self.host = {"InstanceId": HOST_INSTANCE, "State": {"Name": "running"}, "VpcId": NETWORK["SCL_VPC_ID"], "SubnetId": public[0]}
        #: 数据卷：加密、挂在主机上、不随实例删除
        self.volumes = {
            DATA_VOLUME: {
                "VolumeId": DATA_VOLUME, "Encrypted": True, "Size": 30,
                "Attachments": [{"InstanceId": HOST_INSTANCE, "State": "attached", "DeleteOnTermination": False}],
            }
        }  # fmt: skip
        #: 开了终止保护的实例
        self.protected_instances = {HOST_INSTANCE}

        self.addresses = [
            {"AllocationId": ENTRY_ALLOCATION, "PublicIp": ENTRY_IP, "AssociationId": "eipassoc-1", "Tags": [{"Key": "Name", "Value": "lpcoa-v3-addresses-coa-entry"}]},
            {"AllocationId": CONSOLE_ALLOCATION, "PublicIp": CONSOLE_IP, "AssociationId": "eipassoc-2", "Tags": [{"Key": "Name", "Value": "lpcoa-v3-addresses-launchpad-console"}]},
            {"AllocationId": HOST_ALLOCATION, "PublicIp": HOST_IP, "AssociationId": "eipassoc-4", "InstanceId": HOST_INSTANCE, "Tags": [{"Key": "Name", "Value": "lpcoa-v3-addresses-launchpad-host"}]},
            {"AllocationId": "eipalloc-0eeeeffff00001111", "PublicIp": "203.0.113.50", "AssociationId": "eipassoc-3", "Tags": [{"Key": "Name", "Value": "coa-dev-entry"}]},
        ]  # fmt: skip
        self.quotas = {"L-0263D0A3": 20.0, "L-89892494": 10.0, "L-F678F1CE": 5.0, "L-FE5A380F": 5.0}
        #: 区域的可用区；账户里有默认子网的可用区（Fn::GetAZs 只列这些）；账户里已有的 NAT 网关和它们的子网
        self.zones = [{"ZoneName": f"{REGION}{letter}", "State": "available", "ZoneType": "availability-zone"} for letter in "cba"]
        self.default_subnets: list[dict[str, Any]] = []
        self.nat_subnets = {
            "subnet-0aaa1111bbbb2222c": {"SubnetId": "subnet-0aaa1111bbbb2222c", "VpcId": "vpc-1", "AvailabilityZone": f"{REGION}a"},
            "subnet-0ddd3333eeee4444f": {"SubnetId": "subnet-0ddd3333eeee4444f", "VpcId": "vpc-2", "AvailabilityZone": f"{REGION}b"},
        }
        self.nat_gateways = [
            {"NatGatewayId": "nat-0aaa1111bbbb2222c", "SubnetId": "subnet-0aaa1111bbbb2222c", "State": "available"},
            {"NatGatewayId": "nat-0ddd3333eeee4444f", "SubnetId": "subnet-0ddd3333eeee4444f", "State": "available"},
        ]
        # 名字是 CDK 生成的那种形状：栈名去掉分隔符，接构造路径和 8 位哈希（哈希是编的）
        self.logs_policies = [
            {"policyName": "coadevsourcesAuditLogGroupPolicyResourcePolicy0A1B2C3D", "lastUpdatedTime": 1},
            {"policyName": NEW_LOGS_POLICY, "lastUpdatedTime": 2},
        ]
        self.vpcs = [
            {"VpcId": "vpc-1", "CidrBlock": "10.0.0.0/16"}, {"VpcId": "vpc-2", "CidrBlock": "10.44.0.0/16"},
            {
                "VpcId": NETWORK["SCL_VPC_ID"], "CidrBlock": NETWORK["SCL_VPC_CIDR_BLOCK"],
                # 环境的 VPC 栈建的：CloudFormation 给它写上栈名的标签
                "Tags": [{"Key": "Name", "Value": "lpcoa-v3-vpc"}, {"Key": "aws:cloudformation:stack-name", "Value": "lpcoa-v3-vpc"}],
            },
        ]  # fmt: skip
        #: 环境的 VPC：DNS 两项开着；两个可用区各一个公有、一个私有子网；一个 execute-api 接口端点
        self.vpc_dns = {"enableDnsSupport": True, "enableDnsHostnames": True}
        zones = NETWORK["SCL_VPC_AZS"].split(",")
        self.subnets = {
            subnet: {"SubnetId": subnet, "VpcId": NETWORK["SCL_VPC_ID"], "AvailabilityZone": zone, "MapPublicIpOnLaunch": False}
            for name in ("SCL_VPC_PUBLIC_SUBNET_IDS", "SCL_VPC_PRIVATE_SUBNET_IDS")
            for subnet, zone in zip(NETWORK[name].split(","), zones, strict=True)
        }
        self.endpoints = {
            NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"]: {
                "VpcEndpointId": NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"], "VpcId": NETWORK["SCL_VPC_ID"], "State": "available",
                "VpcEndpointType": "Interface", "ServiceName": f"cn.com.amazonaws.{REGION}.execute-api", "PrivateDnsEnabled": True,
            }
        }  # fmt: skip
        self.secrets = {SECRET_ARN: {"Name": "coa3/llm-gateway-key"}, "coa3-v3-idp/service/launchpad": {}, "coa3-v3-entry/launchpad-tls": {}}
        self.parameters = [
            {"Name": "lpcoa-console-password-v3", "Type": "SecureString", "Version": 1, "LastModifiedDate": WHEN},
            {"Name": "/coa3/config", "Type": "String", "Version": 2, "LastModifiedDate": WHEN},
            {"Name": "/coa3/mcp/service/launchpad/runtime-arn", "Type": "String", "Version": 1, "LastModifiedDate": WHEN},
            {"Name": "/coa3/mcp/service/launchpad/caller-role-arn", "Type": "String", "Version": 1, "LastModifiedDate": WHEN},
            {"Name": "/coa3/mcp/service/launchpad/principal", "Type": "String", "Version": 1, "LastModifiedDate": WHEN},
            {"Name": "launchpad-litellm-api-key", "Type": "SecureString", "Version": 3, "LastModifiedDate": WHEN},
            {"Name": "launchpad-litellm-v3-api-key", "Type": "SecureString", "Version": 1, "LastModifiedDate": WHEN},
            # 变量里的服务身份带着 userTokenKeyAlias：mcp 栈多建一把钥，把它的 ARN 写在这里（排在最后：别的测试按位置取前几行）
            {"Name": "/coa3/mcp/service/launchpad/user-token-key-arn", "Type": "String", "Version": 1, "LastModifiedDate": WHEN},
        ]
        self.buckets = {"lpcoa-v3-release": REGION}
        self.roles = {f"launchpad-gateway-role-{REGION}-v3": {"Arn": GATEWAY_ROLE, "CreateDate": WHEN}}
        self.ecs = {"coa3-v3-entry-cluster": (1, 1), "coa3-v3-idp-cluster": (1, 1)}
        self.instances = [{"InstanceId": "i-buildhost", "State": {"Name": "running"}}]
        self.managed = [{"InstanceId": "i-buildhost", "PingStatus": "Online"}]
        self.runtimes = [
            {"agentRuntimeName": name, "agentRuntimeArn": f"arn:aws-cn:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{name}-Zz99", "status": "READY", "agentRuntimeVersion": "1", "lastUpdatedAt": WHEN}
            for name in ("coa_dev_mcp_svc_launchpad", "coa_dev_mcp_server", "someagent_ab12cd", "coa3_v3_context_manager", "coa3_v3_mcp_server")
        ]  # fmt: skip
        self.runtimes.append({"agentRuntimeName": "coa3_v3_mcp_svc_launchpad", "agentRuntimeArn": RUNTIME_ARN, "status": "READY", "agentRuntimeVersion": "1", "lastUpdatedAt": WHEN})
        self.gateways = {
            "launchpad-gw": {"gatewayId": "launchpad-gw-aaaaaaaaaa", "status": "READY", "updatedAt": WHEN, "roleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-gateway-role-{REGION}", "targets": [{"name": "coa", "status": "READY", "updatedAt": WHEN}, {"name": "sales", "status": "READY", "updatedAt": WHEN}]},
            "launchpad-gw-v3": {"gatewayId": "launchpad-gw-v3-bbbbbbbbbb", "status": "READY", "updatedAt": WHEN, "roleArn": GATEWAY_ROLE, "targets": [{"name": "coa", "status": "READY", "updatedAt": WHEN}]},
        }  # fmt: skip
        self.policies: dict[str, str | None] = {RUNTIME_ARN: policy, f"{RUNTIME_ARN}/runtime-endpoint/DEFAULT": policy}
        #: 栈名 → 资源清单里的行。每个栈另有一个不带数据的资源，核对时不该去读它。
        self.stack_resources: dict[str, list[dict[str, Any]]] = {
            name: [{"LogicalResourceId": "Role", "ResourceType": "AWS::IAM::Role", "PhysicalResourceId": f"{name}-role", "ResourceStatus": "CREATE_COMPLETE"}]
            for name in self.stacks
        }  # fmt: skip
        self.tables: dict[str, str] = {}
        for stack, rows in COA_DATA_RESOURCES.items():
            for logical, kind, physical in rows:
                self.stack_resources[f"coa3-v3-{stack}"].append(
                    {"LogicalResourceId": logical, "ResourceType": kind, "PhysicalResourceId": physical, "ResourceStatus": "CREATE_COMPLETE"}
                )
                if kind == "AWS::DynamoDB::Table":
                    self.tables[physical] = "ACTIVE"
        self.databases = {"coa3-v3-idp"}
        self.graph_clusters = {"coa3-v3-neptune"}
        #: 删除保护没开的表、集群、实例的名字。默认都开着：部署之后的那一步已经做过。
        self.unprotected: set[str] = set()
        self.alarms = [
            {"AlarmName": "coa3-v3-mcp-svc-launchpad-refusals", "StateValue": "OK"},
            {"AlarmName": "coa3-v3-mcp-svc-launchpad-volume", "StateValue": "OK"},
            {"AlarmName": "coa-dev-ontology-failures", "StateValue": "OK"},
            {"AlarmName": "coa3-v3-mcp-svc-launchpad-namespaces-changed", "StateValue": "OK"},
        ]
        self.log_groups = [{"logGroupName": "/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_svc_launchpad-AbCdEf1234-DEFAULT", "retentionInDays": 90}]
        self.providers = [{"name": "launchpad-litellm", "lastUpdatedTime": WHEN}, {"name": "launchpad-litellm-v3", "lastUpdatedTime": WHEN}]
        self.workloads = [{"name": "coa_dev_mcp_server-Zz99"}, {"name": "coa3_v3_mcp_server-Zz99"}]
        self.apigateway_role = f"arn:aws-cn:iam::{ACCOUNT}:role/launchpad-base-ApiGatewayLogs"
        self.lake_admins = [f"arn:aws-cn:iam::{ACCOUNT}:role/coa-dev-lf-admin", f"arn:aws-cn:iam::{ACCOUNT}:role/coa3-v3-lf-admin"]
        #: (服务, 方法) → 错误码：这一个调用一律报错。
        self.failing: dict[tuple[str, str], str] = {}

    # ---- 客户端工厂 ----

    def without_the_hosts_address(self) -> World:
        """改成没有主机地址的地址栈：只有入口和控制台两个地址，
        主机的地址是主机栈自己持有的，名字不是地址栈的。配套的变量见 ``values_without_the_host_allocation``。"""
        stack = self.stacks["lpcoa-v3-addresses"]
        stack["Outputs"] = [item for item in stack["Outputs"] if not item["OutputKey"].startswith("Host")]
        host = next(row for row in self.addresses if row["AllocationId"] == HOST_ALLOCATION)
        host["Tags"] = [{"Key": "Name", "Value": "launchpad-cn-ops-v3"}]
        return self

    def clients_for(self, *, profile: str | None, region: str) -> Any:
        assert region == REGION
        return lambda service: FakeClient(self, service)

    # ---- 各调用的应答 ----

    def answer(self, service: str, method: str, params: dict[str, Any]) -> Any:  # noqa: C901, PLR0911, PLR0912
        self.calls.append((service, method, copy.deepcopy(params)))
        if (service, method) in self.failing:
            raise FakeClientError(self.failing[(service, method)], f"denied for {ACCOUNT}")
        key = (service, method)
        if key == ("sts", "get_caller_identity"):
            return {"Account": self.account, "Arn": f"arn:aws-cn:iam::{self.account}:user/operator"}
        if key == ("cloudformation", "describe_stacks"):
            return {"Stacks": list(self.stacks.values())}
        if key == ("cloudformation", "list_stack_resources"):
            if params["StackName"] not in self.stacks:
                raise FakeClientError("ValidationError", f"Stack with id {params['StackName']} does not exist")
            return {"StackResourceSummaries": self.stack_resources.get(params["StackName"], [])}
        if key == ("rds", "describe_db_instances"):
            name = params["DBInstanceIdentifier"]
            if name not in self.databases:
                raise FakeClientError("DBInstanceNotFound", f"DBInstance {name} not found.")
            # 应答里有主用户名和口令密钥的 ARN：工具不该把它们带进输出。
            return {"DBInstances": [{"DBInstanceIdentifier": name, "DeletionProtection": name not in self.unprotected, "MasterUsername": "idpadmin"}]}
        if key == ("neptune", "describe_db_clusters"):
            name = params["DBClusterIdentifier"]
            if name not in self.graph_clusters:
                raise FakeClientError("DBClusterNotFoundFault", f"DBCluster {name} not found.")
            return {"DBClusters": [{"DBClusterIdentifier": name, "DeletionProtection": name not in self.unprotected}]}
        if key == ("ec2", "describe_addresses"):
            wanted = params.get("AllocationIds")
            if wanted is None:
                return {"Addresses": self.addresses}
            rows = [row for row in self.addresses if row["AllocationId"] in wanted]
            if len(rows) != len(wanted):
                raise FakeClientError("InvalidAllocationID.NotFound")
            return {"Addresses": rows}
        if key == ("ec2", "describe_volumes"):
            rows = [self.volumes[name] for name in params["VolumeIds"] if name in self.volumes]
            if len(rows) != len(params["VolumeIds"]):
                raise FakeClientError("InvalidVolume.NotFound")
            return {"Volumes": rows}
        if key == ("ec2", "describe_instance_attribute"):
            # 这个操作也能读启动脚本：工具只许问终止保护
            assert params["Attribute"] == "disableApiTermination"
            return {"InstanceId": params["InstanceId"], "DisableApiTermination": {"Value": params["InstanceId"] in self.protected_instances}}
        if key == ("ec2", "describe_vpcs"):
            wanted = params.get("VpcIds")
            if wanted is None:
                return {"Vpcs": self.vpcs}
            rows = [row for row in self.vpcs if row["VpcId"] in wanted]
            if len(rows) != len(wanted):
                raise FakeClientError("InvalidVpcID.NotFound")
            return {"Vpcs": rows}
        if key == ("ec2", "describe_vpc_attribute"):
            if params["VpcId"] not in {row["VpcId"] for row in self.vpcs}:
                raise FakeClientError("InvalidVpcID.NotFound")
            name = params["Attribute"]
            return {"VpcId": params["VpcId"], name[0].upper() + name[1:]: {"Value": self.vpc_dns[name]}}
        if key == ("ec2", "describe_availability_zones"):
            assert params == {}, params
            return {"AvailabilityZones": self.zones}
        if key == ("ec2", "describe_nat_gateways"):
            # 这个操作的过滤参数叫 Filter，不是 Filters：给错了真的接口拒绝
            assert set(params) == {"Filter"}, params
            (rule,) = params["Filter"]
            assert rule["Name"] == "state", rule
            return {"NatGateways": [row for row in self.nat_gateways if row["State"] in rule["Values"]]}
        if key == ("ec2", "describe_subnets") and "Filters" in params:
            assert params == {"Filters": [{"Name": "default-for-az", "Values": ["true"]}]}, params
            return {"Subnets": self.default_subnets}
        if key == ("ec2", "describe_subnets"):
            known = {**self.subnets, **self.nat_subnets}
            rows = [known[name] for name in params["SubnetIds"] if name in known]
            if len(rows) != len(params["SubnetIds"]):
                raise FakeClientError("InvalidSubnetID.NotFound")
            return {"Subnets": rows}
        if key == ("ec2", "describe_vpc_endpoints"):
            rows = [self.endpoints[name] for name in params["VpcEndpointIds"] if name in self.endpoints]
            if len(rows) != len(params["VpcEndpointIds"]):
                raise FakeClientError("InvalidVpcEndpointId.NotFound")
            return {"VpcEndpoints": rows}
        if key == ("ec2", "describe_instances"):
            if params.get("InstanceIds"):
                if params["InstanceIds"] != [self.host["InstanceId"]]:
                    raise FakeClientError("InvalidInstanceID.NotFound")
                return {"Reservations": [{"Instances": [self.host]}]}
            return {"Reservations": [{"Instances": self.instances}]}
        if key == ("ssm", "describe_instance_information"):
            return {"InstanceInformationList": self.managed}
        if key == ("service-quotas", "get_service_quota"):
            return {"Quota": {"Value": self.quotas[params["QuotaCode"]]}}
        if key == ("logs", "describe_resource_policies"):
            return {"resourcePolicies": self.logs_policies}
        if key == ("logs", "describe_delivery_sources"):
            return {"deliverySources": self.delivery_sources}
        if key == ("logs", "describe_deliveries"):
            return {"deliveries": self.deliveries}
        if key == ("logs", "describe_log_groups"):
            return {"logGroups": [g for g in self.log_groups if g["logGroupName"].startswith(params["logGroupNamePrefix"])]}
        if key == ("ssm", "describe_parameters"):
            (rule,) = params["ParameterFilters"]
            match = {
                "Equals": lambda name: name in rule["Values"],
                "Contains": lambda name: any(value in name for value in rule["Values"]),
                "Recursive": lambda name: any(name.startswith(value.rstrip("/") + "/") for value in rule["Values"]),
            }[rule["Option"]]
            return {"Parameters": [row for row in self.parameters if match(row["Name"])]}
        if key == ("secretsmanager", "describe_secret"):
            if params["SecretId"] not in self.secrets:
                raise FakeClientError("ResourceNotFoundException")
            return {"ARN": params["SecretId"], **self.secrets[params["SecretId"]]}
        if key == ("s3", "get_bucket_location"):
            if params["Bucket"] not in self.buckets:
                raise FakeClientError("NoSuchBucket")
            return {"LocationConstraint": self.buckets[params["Bucket"]]}
        if key == ("iam", "get_role"):
            if params["RoleName"] not in self.roles:
                raise FakeClientError("NoSuchEntity")
            return {"Role": self.roles[params["RoleName"]]}
        if key == ("ecs", "describe_services"):
            if params["cluster"] not in self.ecs:
                raise FakeClientError("ClusterNotFoundException")
            desired, running = self.ecs[params["cluster"]]
            return {"services": [{"serviceName": params["services"][0], "desiredCount": desired, "runningCount": running}]}
        if key == ("dynamodb", "describe_table"):
            if params["TableName"] not in self.tables:
                raise FakeClientError("ResourceNotFoundException")
            name = params["TableName"]
            return {"Table": {"TableStatus": self.tables[name], "DeletionProtectionEnabled": name not in self.unprotected}}
        if key == ("cloudwatch", "describe_alarms"):
            return {"MetricAlarms": [a for a in self.alarms if a["AlarmName"].startswith(params["AlarmNamePrefix"])]}
        if key == ("apigateway", "get_account"):
            return {"cloudwatchRoleArn": self.apigateway_role}
        if key == ("lakeformation", "get_data_lake_settings"):
            return {"DataLakeSettings": {"DataLakeAdmins": [{"DataLakePrincipalIdentifier": arn} for arn in self.lake_admins]}}
        if service == "bedrock-agentcore-control":
            if method == "list_agent_runtimes":
                return {"agentRuntimes": self.runtimes}
            if method == "list_gateways":
                return {"items": [{"name": name, "gatewayId": g["gatewayId"], "status": g["status"], "updatedAt": g["updatedAt"]} for name, g in self.gateways.items()]}
            if method in ("get_gateway", "list_gateway_targets"):
                name, found = next((n, g) for n, g in self.gateways.items() if g["gatewayId"] == params["gatewayIdentifier"])
                if method == "get_gateway":
                    return {"name": name, "gatewayId": found["gatewayId"], "status": found["status"], "roleArn": found["roleArn"]}
                return {"items": found["targets"]}
            if method == "list_api_key_credential_providers":
                return {"credentialProviders": self.providers}
            if method == "list_workload_identities":
                return {"workloadIdentities": self.workloads}
            if method == "get_resource_policy":
                document = self.policies.get(params["resourceArn"])
                return {"policy": document} if document else {}
        raise AssertionError(f"测试桩没有准备 {service}.{method}")


class FakeClient:
    def __init__(self, world: World, service: str) -> None:
        self._world, self._service = world, service

    def can_paginate(self, method: str) -> bool:
        return False

    def __getattr__(self, method: str) -> Any:
        return lambda **params: self._world.answer(self._service, method, params)
