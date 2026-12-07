"""清单的算法够不着的四类调用，和验收单独的一份策略。不访问 AWS，不联网。

四类：一个操作不带某个参数时 IAM 另外要一个动作；
工具写的桶不在策略的名字范围里；手写签名的请求既不是 boto3 调用也不是 aws 命令；
服务删一个资源时拿调用者的身份接着去删别的东西，那个东西的名字是服务起的。每一类在这里钉的是规则，
不是那一个动作：同类的下一处要么自己算出来，要么让核对变红。
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

pytest.importorskip("botocore")

IAM = pathlib.Path(__file__).resolve().parents[1] / "iam"
sys.path.insert(0, str(IAM))

from lpcoa_permissions import cli, policy, reference, scan  # noqa: E402

REPO = scan.REPO
DATA = reference.load()
LIST = "cloudformation:ListStacks"


@pytest.fixture(scope="module")
def required() -> dict:
    computed, trouble = cli.compute(DATA)
    assert trouble == []
    return computed


def _documents(group: str) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in cli.policy_files()[group]]


def _python(tmp_path: pathlib.Path, source: str) -> scan.Scan:
    tool = tmp_path / "tool.py"
    tool.write_text(source, encoding="utf-8")
    scanner = scan.Scan()
    scanner.python("up", tool)
    return scanner


# ---- 一个操作带着或不带某个参数时，另外要的动作 -----------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        'import boto3\ncfn = boto3.client("cloudformation")\ncfn.describe_stacks()\n',
        'import boto3\ncfn = boto3.client("cloudformation")\narguments = {}\ncfn.describe_stacks(**arguments)\n',
        'import boto3\ncfn = boto3.client("cloudformation")\ncfn.get_paginator("describe_stacks").paginate()\n',
        # 方法当作可调用对象交出去，由别的函数翻页
        'import boto3\ncfn = boto3.client("cloudformation")\nrows = pages(cfn.describe_stacks, "Stacks")\n',
        'rows = reader.call("cloudformation", "DescribeStacks", key="Stacks")\n',
        'run(["aws", "cloudformation", "describe-stacks", "--region", region])\n',
        'TEXT = "aws cloudformation describe-stacks --query Stacks[].StackName"\n',
    ],
    ids=["no argument", "arguments unseen", "paginator", "handed over as a callable", "by name", "command as a list", "command in text"],
)
def test_describing_stacks_without_naming_one_also_needs_the_listing(tmp_path: pathlib.Path, source: str) -> None:
    found = _python(tmp_path, source).found
    assert "cloudformation:DescribeStacks" in found and LIST in found
    assert all("不带 StackName" in where for where in found[LIST].evidence)


@pytest.mark.parametrize(
    "source",
    [
        'import boto3\ncfn = boto3.client("cloudformation")\ncfn.describe_stacks(StackName=name)\n',
        'rows = reader.call("cloudformation", "DescribeStacks", key="Stacks", StackName=name)\n',
        'run(["aws", "cloudformation", "describe-stacks", "--stack-name", name, "--region", region])\n',
        'TEXT = "aws cloudformation describe-stacks --stack-name lpcoa-v3-vpc --query Stacks[0].StackStatus"\n',
    ],
    ids=["keyword", "by name", "command as a list", "command in text"],
)
def test_describing_one_named_stack_needs_nothing_more(tmp_path: pathlib.Path, source: str) -> None:
    found = _python(tmp_path, source).found
    assert "cloudformation:DescribeStacks" in found and LIST not in found


def test_a_waiter_waits_for_the_one_stack_it_is_given(tmp_path: pathlib.Path) -> None:
    source = 'import boto3\ncfn = boto3.client("cloudformation")\ncfn.get_waiter("stack_create_complete").wait(StackName=name)\nrun(["aws", "cloudformation", "wait", "stack-delete-complete"])\n'
    found = _python(tmp_path, source).found
    assert "cloudformation:DescribeStacks" in found and LIST not in found


def test_a_shell_command_that_names_the_stack_on_its_next_line_names_it(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "tool.sh"
    script.write_text('aws cloudformation describe-stacks \\\n  --stack-name "$1" --region "$2"\naws cloudformation describe-stacks --region "$2"\n', encoding="utf-8")
    scanner = scan.Scan()
    scanner.shell("down", script)
    assert [where for where in scanner.found[LIST].evidence] == [f"{script.as_posix()} DescribeStacks 不带 StackName"]


def test_a_parameter_that_is_given_can_need_an_action_too(tmp_path: pathlib.Path) -> None:
    source = 'import boto3\nlogs = boto3.client("logs")\nlogs.create_log_group(logGroupName=name)\nlogs.create_log_group(logGroupName=name, tags=tags)\n'
    found = _python(tmp_path, source).found
    assert found["logs:TagResource"].evidence == {f"{(tmp_path / 'tool.py').as_posix()} CreateLogGroup 带着 tags"}
    assert "logs:TagResource" not in _python(tmp_path, source.splitlines(keepends=True)[0] + source.splitlines(keepends=True)[1] + source.splitlines(keepends=True)[2]).found


def test_every_such_rule_is_what_the_interface_itself_says() -> None:
    """表里的每一条，出处是 AWS 的接口说明里那个参数的文字：说明里点着另外要的那个动作。"""
    catalog = scan.Catalog()
    assert ("cloudformation", "DescribeStacks") in scan.BY_PARAMETER
    for (service, operation), rules in scan.BY_PARAMETER.items():
        members = catalog.model(service).operation_model(operation).input_shape.members
        for parameter, option, given, action in rules:
            assert parameter in members, (service, operation, parameter)
            assert option == "--" + re.sub(r"(?<!^)(?=[A-Z])", "-", parameter).lower()
            said = re.sub(r"<[^>]+>", "", members[parameter].documentation)
            assert action.partition(":")[2] in said and "permission" in said, (service, operation, parameter)
            assert isinstance(given, bool)


def test_the_deployment_and_the_upgrade_list_stacks(required: dict) -> None:
    entry = required["actions"][LIST]
    # 从零部署查撞名，升级和它共用的预检、快照也不带栈名读全部的栈
    assert {"up", "upgrade"} <= set(entry["tasks"])
    for path in ("integration/deploy/lpcoa_deploy/up.py", "integration/deploy/lpcoa_preflight/steps.py", "integration/deploy/lpcoa_preflight/snapshot.py"):
        assert f"{path} DescribeStacks 不带 StackName" in entry["from"], path
    assert policy.allows(_documents("deploy"), LIST)


# ---- 工具写的桶在策略的名字范围里 -----------------------------------------------------------------


def _fits_a_deploy_scope(resource: str) -> bool:
    scopes = [scope.replace(policy.P, "coa3").replace(policy.E, "v3") for scope in policy.NAMED["s3"]["deploy"]]
    return any(policy._matches(scope, resource) for scope in scopes)  # noqa: SLF001 - 同一个通配规则


def test_every_bucket_the_deployment_writes_into_is_in_the_scope_of_the_policy() -> None:
    import preflight_fakes as fakes  # noqa: PLC0415
    from lpcoa_preflight import guard  # noqa: PLC0415

    account, region = fakes.ACCOUNT, policy.REGION
    values = fakes.good_values()
    names = guard.Names(values)
    # 控制台的制品桶：名字是控制台的基础栈起的，部署把策略引擎的制品传进去
    base = (REPO / "launchpad/infra/stacks/base_stack.py").read_text(encoding="utf-8")
    assert 'bucket_name=name(f"launchpad-artifacts-{self.account}-{self.region}")' in base
    upload = (REPO / "launchpad/scripts/deploy_cn.py").read_text(encoding="utf-8")
    assert '"ArtifactsBucketName"' in upload and "s3.upload_file(str(artifact), bucket, key" in upload
    buckets = {
        "构建主机的制品桶": names.artifact_bucket(account),
        "发布桶": values["LPCOA_LAUNCHPAD_RELEASE_BUCKET"],
        "控制台的制品桶": f"launchpad-artifacts-{account}-{region}-v3",
    }
    for what, bucket in buckets.items():
        assert _fits_a_deploy_scope(f"arn:{policy.PARTITION}:s3:::{bucket}/some/key"), what
    # 只放对象：这个桶不是部署身份建的，桶一级的写操作落不到它上面
    assert not _fits_a_deploy_scope(f"arn:{policy.PARTITION}:s3:::launchpad-artifacts-{account}-{region}-v3")
    # 别的环境的同一种桶不在范围里，环境名只是这一个的后缀也不行
    assert not _fits_a_deploy_scope(f"arn:{policy.PARTITION}:s3:::launchpad-artifacts-{account}-{region}-other/some/key")
    assert not _fits_a_deploy_scope(f"arn:{policy.PARTITION}:s3:::launchpad-artifacts-{account}-{region}-a-v3/some/key")


def test_the_object_actions_of_the_deployment_reach_the_console_bucket() -> None:
    statement = next(s for document in _documents("deploy") for s in document["Statement"] if "s3:PutObject" in s["Action"])
    assert f"arn:{policy.PARTITION}:s3:::launchpad-artifacts-*-{policy.REGION}-{policy.E}/*" in statement["Resource"]


# ---- 手写签名的请求 -------------------------------------------------------------------------------


def test_a_hand_signed_request_is_an_action_only_when_it_is_registered(tmp_path: pathlib.Path) -> None:
    source = 'from botocore.auth import SigV4Auth\n\n\ndef send(request, credentials, region):\n    SigV4Auth(credentials, "sqs", region).add_auth(request)\n'
    scanner = _python(tmp_path, source)
    assert scanner.found == {}
    assert [(line, what) for _, line, what, _ in scanner.unresolved] == [(5, "手写签名的请求（sqs）")]


def test_the_wiring_tool_signs_its_gateway_requests_and_the_policy_knows(required: dict) -> None:
    action = "bedrock-agentcore:InvokeGateway"
    registered = scan.SIGNED[("integration/scripts/coa_wiring/mcp.py", "bedrock-agentcore")]
    assert registered[0] == action
    assert 'SigV4Auth(self._credentials(), "bedrock-agentcore", self._region)' in (REPO / "integration/scripts/coa_wiring/mcp.py").read_text(encoding="utf-8")
    entry = required["actions"][action]
    assert {"up", "upgrade"} <= set(entry["tasks"]) and entry["from"] == ["integration/scripts/coa_wiring/mcp.py 手写签名的请求"]
    statement = next(s for document in _documents("deploy") for s in document["Statement"] if action in s["Action"])
    # 只到这套环境的网关
    assert statement["Resource"] != "*" and any(f"gateway/launchpad-gw-{policy.E}-" in resource for resource in statement["Resource"])


def test_no_tool_of_the_three_tasks_signs_a_request_that_is_not_registered() -> None:
    scanner = scan.Scan()
    scanner.run(DATA["handlers"])
    assert [item for item in scanner.unresolved if "签名" in item[2]] == []


# ---- 卸载：服务替调用者去删的东西，和名字不带这套环境前缀的东西 -----------------------------------


def _uninstall_may(action: str, resource: str) -> bool:
    """卸载时挂着的几份策略（部署的两份加卸载的一份）放不放行在这个资源上做这个动作。占位换成 coa3、v3。"""
    for document in _documents("deploy") + _documents("uninstall"):
        for statement in document["Statement"]:
            if action in statement["Action"]:
                scopes = [statement["Resource"]] if isinstance(statement["Resource"], str) else statement["Resource"]
                if any(policy._matches(scope.replace(policy.P, "coa3").replace(policy.E, "v3"), resource) for scope in scopes):  # noqa: SLF001 - 同一个通配规则
                    return True
    return False


def _source(path: str) -> str:
    return (REPO / path).read_text(encoding="utf-8")


def test_the_uninstall_may_delete_the_secret_behind_each_credential_provider_of_this_environment(required: dict) -> None:
    """AgentCore Identity 删一个凭据提供方时，拿调用者的身份去删它背后密钥库里的对象。那个对象是服务起的名字。"""
    import preflight_fakes as fakes  # noqa: PLC0415

    delete = "secretsmanager:DeleteSecret"
    for call in ("bedrock-agentcore:DeleteApiKeyCredentialProvider", "bedrock-agentcore:DeleteOauth2CredentialProvider"):
        assert delete in scan.IMPLIED_BY_TYPE[call][1], call
        assert "down" in required["actions"][call]["tasks"], call
        assert f"随 {call}" in " ".join(required["actions"][delete]["from"]), call
    # 提供方怎么起名，在产品代码里：模型凭据 launchpad-<提供方>-<环境>，连接 lpconn-<环境>-<名字>，网关的 launchpad-gw-m2m-<环境>
    assert 'PREFIX = "launchpad-"' in _source("launchpad/backend/app/core/model_credential_names.py")
    assert 'return f"{PREFIX}{provider_name}-{credential_env()}"' in _source("launchpad/backend/app/core/model_credential_names.py")
    assert 'CONNECTION_PREFIX = "lpconn-"' in _source("launchpad/backend/app/core/connection_names.py")
    assert 'return f"{CONNECTION_PREFIX}{_env()}-"' in _source("launchpad/backend/app/core/connection_names.py")
    assert 'GATEWAY_M2M_PROVIDER_NAME = "launchpad-gw-m2m"' in _source("launchpad/backend/app/services/gateway_bootstrap.py")
    # 密钥库里的对象怎么起名：bedrock-agentcore-identity!default/<apikey|oauth2>/<提供方的名字>-<随机>
    scope = _source("launchpad/backend/app/services/identity_scope.py")
    assert 'base = f"{secretsmanager}:secret:bedrock-agentcore-identity!default"' in scope
    assert '[f"{base}/apikey/{glob}-*" for glob in api_key]' in scope and '[f"{base}/oauth2/{glob}-*" for glob in oauth2]' in scope
    # 拆除脚本删的就是这四样
    teardown = _source("launchpad/scripts/teardown.py")
    for line in (
        "control.delete_oauth2_credential_provider(name=identifier)",
        "control.delete_api_key_credential_provider(name=identifier)",
        '"list_api_key_credential_providers", "delete_api_key_credential_provider"),',
        '"list_oauth2_credential_providers", "delete_oauth2_credential_provider"),',
    ):
        assert line in teardown, line

    def secret(kind: str, provider: str) -> str:
        return policy.arn("secretsmanager", f"secret:bedrock-agentcore-identity!default/{kind}/{provider}-AbCdEf", account=fakes.ACCOUNT)

    ours = {
        "模型提供方的凭据": secret("apikey", "launchpad-litellm-v3"),
        "成员自己的模型提供方的凭据": secret("apikey", "launchpad-user-7f3a-litellm-v3"),
        "连接（API key）": secret("apikey", "lpconn-v3-crm"),
        "连接（OAuth2）": secret("oauth2", "lpconn-v3-crm"),
        "网关的出站凭据": secret("oauth2", "launchpad-gw-m2m-v3"),
    }
    for what, resource in ours.items():
        assert _uninstall_may(delete, resource), what
    others = {
        "别的环境的模型凭据": secret("apikey", "launchpad-litellm-v4"),
        "环境名只是别的环境名的后缀": secret("apikey", "launchpad-litellm-av3"),
        "不带后缀的默认部署的模型凭据": secret("apikey", "launchpad-litellm"),
        "别的环境的连接": secret("apikey", "lpconn-v4-crm"),
        "别的环境的连接（OAuth2）": secret("oauth2", "lpconn-v4-crm"),
        "别的环境的网关凭据": secret("oauth2", "launchpad-gw-m2m-v4"),
        "不带后缀的默认部署的网关凭据": secret("oauth2", "launchpad-gw-m2m"),
        "别的产品的提供方": secret("oauth2", "otherproduct-login-client"),
        "凭据库里别的东西": policy.arn("secretsmanager", "secret:bedrock-agentcore-identity!default/apikey/somebody-elses-AbCdEf", account=fakes.ACCOUNT),
        "账户里别的密钥": policy.arn("secretsmanager", "secret:another-team-AbCdEf", account=fakes.ACCOUNT),
    }
    for what, resource in others.items():
        assert not _uninstall_may(delete, resource), what
    # 卸载仍然不读任何密钥的值，部署的两份里也没有多出删密钥的范围
    assert not policy.allows(_documents("deploy") + _documents("uninstall"), "secretsmanager:GetSecretValue")
    assert not policy.allows(_documents("deploy"), delete)


def test_deleting_a_runtime_also_deletes_its_endpoint_for_the_caller(required: dict) -> None:
    """删运行时的时候 AgentCore 连它的端点一起删，拿的是调用者的身份。"""
    import preflight_fakes as fakes  # noqa: PLC0415

    call, action = "bedrock-agentcore:DeleteAgentRuntime", "bedrock-agentcore:DeleteAgentRuntimeEndpoint"
    assert "down" in required["actions"][call]["tasks"]
    assert "aws bedrock-agentcore-control delete-agent-runtime" in _source("coa/scripts/destroy.sh")
    assert action in scan.IMPLIED_BY_TYPE[call][1]
    assert required["actions"][action] == {"tasks": ["down"], "from": [f"随 {call}（AWS::BedrockAgentCore::Runtime 的删除阶段）"]}
    assert not policy.allows(_documents("deploy"), action)
    # 这套环境的运行时：数据服务的（<前缀>_<环境>_…）和评估用的（launchpad_…）。真实环境上 IAM 判这个动作时资源是
    # 运行时自己的 ARN；参考里这个动作也作用在端点上，端点在运行时的 ARN 下面，同一条范围盖着
    for runtime in ("coa3_v3_mcp_server-AbCdEf1234", "launchpad_eval_worker_v3_0a1b2c-AbCdEf1234"):
        for resource in (f"runtime/{runtime}", f"runtime/{runtime}/runtime-endpoint/DEFAULT"):
            assert _uninstall_may(action, policy.arn("bedrock-agentcore", resource, account=fakes.ACCOUNT)), resource
    for runtime in ("coa4_v4_mcp_server-AbCdEf1234", "someone_elses-AbCdEf1234"):
        assert not _uninstall_may(action, policy.arn("bedrock-agentcore", f"runtime/{runtime}/runtime-endpoint/DEFAULT", account=fakes.ACCOUNT)), runtime


def test_what_a_service_deletes_for_the_caller_is_what_the_resource_type_itself_lists(required: dict) -> None:
    """``IMPLIED_BY_TYPE`` 的每一条对着 CloudFormation 公开的类型定义；定义的删除阶段多出一个会改东西的动作，这里就红。"""
    # 运行时、凭据提供方经 VPC Lattice 走私有连接时才有的关联；这里的运行时在 VPC 里用的是网卡，提供方不走私有连接
    lattice = "vpc-lattice:DeleteServiceNetworkResourceAssociation"
    assert len(scan.IMPLIED_BY_TYPE) >= 3
    for action, (kind, implied) in scan.IMPLIED_BY_TYPE.items():
        stage = DATA["handlers"][kind]["delete"]
        assert action in stage and set(implied) <= set(stage), (action, kind)
        writes = {name for name in stage if not re.match(r"(Get|List|Describe)", name.partition(":")[2])}
        known = {action, lattice, *implied, *scan.IMPLIED.get(action, ())}
        assert writes <= known, f"{kind} 的删除阶段多了 {sorted(writes - known)}：登记进 scan.py 的 IMPLIED_BY_TYPE，范围写进 policy.py 的 NAMED"
        # 带出来的每个动作都算进了卸载，卸载时挂着的几份策略放行它
        for other in implied:
            assert "down" in required["actions"][other]["tasks"], other
            assert policy.allows(_documents("deploy") + _documents("uninstall"), other), other


def test_every_credential_provider_and_runtime_the_teardown_deletes_itself_has_its_type_registered(required: dict) -> None:
    """拆除工具自己删的 AgentCore 资源（不经栈）里，背后带着别的东西的那几种都登记了：下一个新的删除调用进来，这里先红。"""
    deletes = {
        action
        for action, entry in required["actions"].items()
        if action.startswith("bedrock-agentcore:Delete") and "down" in entry["tasks"] and not all(source.startswith("随 ") for source in entry["from"])
    }
    # 网关和网关目标：删网关时服务带出来的是删工作负载身份（IMPLIED，部署的 CloudTrail 里看到的），
    # 用这份策略真的卸载时两样都删成了
    nothing_more = {"bedrock-agentcore:DeleteGateway", "bedrock-agentcore:DeleteGatewayTarget"}
    assert deletes - nothing_more == set(scan.IMPLIED_BY_TYPE), sorted(deletes ^ (nothing_more | set(scan.IMPLIED_BY_TYPE)))


def test_the_uninstall_may_delete_every_log_group_the_guide_tells_the_reader_to_delete() -> None:
    """手册的最后一步：列出名字里带 <前缀>-<环境> 的日志组，逐个删。脚本的清扫扫不到的和它有意留下的都在里面。"""
    import preflight_fakes as fakes  # noqa: PLC0415

    guide = _source("docs/deployment-guide/uninstall.md")
    assert "aws logs describe-log-groups --profile lpcoa --region cn-northwest-1 --log-group-name-pattern coa3-v3" in guide
    assert "aws logs delete-log-group --profile lpcoa --region cn-northwest-1 --log-group-name <日志组的名字>" in guide
    # 这三种是每次真的卸载之后都剩下的；名字出在数据服务的栈里
    assert "log-group:/ecs/${resourcePrefix}-vkg-*" in _source("coa/infra/lib/stacks/services/vkg-stack.ts")
    assert 'clusterName: this.prefixed("sources-doc-kg-build-cluster")' in _source("coa/infra/lib/stacks/services/sources-stack.ts")

    def group(name: str) -> str:
        return policy.arn("logs", f"log-group:{name}", account=fakes.ACCOUNT)

    ours = (
        "/ecs/coa3-v3-vkg-2cab13e2-8a0c-4ee4-ae99-e0a1b2c3d4e5",  # 每个数据域的查询服务
        "/aws/ecs/containerinsights/coa3-v3-sources-doc-kg-build-cluster/performance",  # 文档构建集群
        "coa3-v3-vkg-VkgTaskDefOntopContainerLogGroup05BD76F0-AbCdEfGhIjKl",  # 栈有意留下的那一个
        "/aws/events/coa3-v3-ontology-oom",
        "/aws/lambda/coa3-v3-sources-api",
        "/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_server-AbCdEf1234-DEFAULT",
    )
    for name in ours:
        assert _uninstall_may("logs:DeleteLogGroup", group(name)), name
        assert _uninstall_may("logs:DeleteLogGroup", group(name) + ":*"), name
    others = (
        "/ecs/coa4-v4-vkg-2cab13e2-8a0c-4ee4-ae99-e0a1b2c3d4e5",
        "/ecs/xcoa3-v3-vkg-2cab13e2",  # 前缀只是别的前缀的结尾
        "/aws/ecs/containerinsights/coa4-v4-sources-doc-kg-build-cluster/performance",
        "coa4-v4-vkg-VkgTaskDefOntopContainerLogGroup05BD76F0-AbCdEfGhIjKl",
        "/aws/events/coa4-v4-ontology-oom",
        "/ecs/another-service",
        "another-teams-log-group",
    )
    for name in others:
        assert not _uninstall_may("logs:DeleteLogGroup", group(name)), name


def test_the_uninstall_may_delete_the_role_of_a_code_evaluator() -> None:
    """代码评估器的函数、角色、日志组的名字都不带环境名（拆除脚本按标签认），三样都要在卸载的范围里。"""
    import preflight_fakes as fakes  # noqa: PLC0415

    assert 'CODE_EVALUATOR_FUNCTION_PREFIX = "launchpad-evalfn-"' in _source("launchpad/backend/app/services/agent_iam.py")
    teardown = _source("launchpad/scripts/teardown.py")
    assert "EVAL_FUNCTION_PREFIX = agent_iam.CODE_EVALUATOR_FUNCTION_PREFIX" in teardown
    assert "elif kind in (INTERCEPTOR_ROLE_KIND, EVAL_FUNCTION_ROLE_KIND):" in teardown
    role = f"arn:{policy.PARTITION}:iam::{fakes.ACCOUNT}:role/launchpad-evalfn-0a1b2c3d"
    for action in ("iam:DeleteRole", "iam:DeleteRolePolicy", "iam:DetachRolePolicy"):
        assert _uninstall_may(action, role), action
    assert _uninstall_may("lambda:DeleteFunction", policy.arn("lambda", "function:launchpad-evalfn-0a1b2c3d", account=fakes.ACCOUNT))
    assert _uninstall_may("logs:DeleteLogGroup", policy.arn("logs", "log-group:/aws/lambda/launchpad-evalfn-0a1b2c3d", account=fakes.ACCOUNT))
    # 只删不建：部署的两份里这个名字不在范围里，卸载也不能给它写策略
    assert not _uninstall_may("iam:PutRolePolicy", role) and not _uninstall_may("iam:CreateRole", role)
    for other in ("launchpad-host-v4", "lpcoa-v4-buildhost", "someone-elses-role"):
        assert not _uninstall_may("iam:DeleteRole", f"arn:{policy.PARTITION}:iam::{fakes.ACCOUNT}:role/{other}"), other


def test_the_uninstall_may_delete_what_the_running_services_made_outside_every_stack(required: dict) -> None:
    """每个数据域的 Athena 工作组、Glue 数据源的事件规则、按数据域的任务定义族：destroy.sh 第 3 步删，范围只到这套环境的名字。"""
    import preflight_fakes as fakes  # noqa: PLC0415

    # 名字出在哪：数据域的接口建工作组，数据源的栈给事件规则定前缀，重载函数按数据域登记任务定义族
    assert 'workgroup_name = f"{resource_prefix}{namespace_id}"' in _source("coa/packages/control-plane/src/coa_control_plane/namespace/service.py")
    assert 'const glueEventRulePrefix = this.prefixed("glue-rescan");' in _source("coa/infra/lib/stacks/services/sources-stack.ts")
    assert 'family = f"{prefix}-vkg-{ns}" if prefix else f"vkg-{ns}"' in _source("coa/infra/lambda/vkg-reload/index.py")
    destroy = _source("coa/scripts/destroy.sh")
    calls = {
        "athena:ListWorkGroups": "aws athena list-work-groups",
        "athena:ListTagsForResource": "aws athena list-tags-for-resource",
        "athena:DeleteWorkGroup": "aws athena delete-work-group",
        "events:ListRules": "aws events list-rules",
        "events:ListTargetsByRule": "aws events list-targets-by-rule",
        "events:RemoveTargets": "aws events remove-targets",
        "events:DeleteRule": "aws events delete-rule",
        "ecs:ListTaskDefinitionFamilies": "aws ecs list-task-definition-families",
    }
    for action, command in calls.items():
        assert command in destroy, command
        assert required["actions"][action] == {"tasks": ["down"], "from": ["coa/scripts/destroy.sh"]}, action
        assert policy.allows(_documents("uninstall"), action), action
        assert not policy.allows(_documents("deploy") + _documents("acceptance"), action), action
    # 工作组里有查询历史：不带递归删会被拒
    assert "--recursive-delete-option" in destroy

    namespace = "2cab13e2-8a0c-4ee4-ae99-0a1b2c3d4e5f"

    def workgroup(name: str) -> str:
        return policy.arn("athena", f"workgroup/{name}", account=fakes.ACCOUNT)

    def rule(name: str) -> str:
        return policy.arn("events", f"rule/{name}", account=fakes.ACCOUNT)

    assert _uninstall_may("athena:DeleteWorkGroup", workgroup(f"coa3-v3-{namespace}"))
    for other in (f"coa4-v4-{namespace}", f"xcoa3-v3-{namespace}", f"coa3-v4-{namespace}", "primary", "another-teams"):
        assert not _uninstall_may("athena:DeleteWorkGroup", workgroup(other)), other
    for action in ("events:RemoveTargets", "events:DeleteRule"):
        assert _uninstall_may(action, rule("coa3-v3-glue-rescan-src-0a1b2c3d")), action
        for other in ("coa4-v4-glue-rescan-src-0a1b2c3d", "coa3-v3-something-else", "xcoa3-v3-glue-rescan-src-0a1b2c3d", "another-teams-rule"):
            assert not _uninstall_may(action, rule(other)), (action, other)
    # 只删：卸载不能建工作组、不能写规则
    for action in ("athena:CreateWorkGroup", "athena:UpdateWorkGroup", "athena:StartQueryExecution", "events:PutRule", "events:PutTargets"):
        assert not policy.allows(_documents("deploy") + _documents("uninstall"), action), action


# ---- CloudFormation 替调用者查的 ------------------------------------------------------------------


def test_a_template_parameter_typed_as_a_vpc_or_a_subnet_is_looked_up_for_the_caller(required: dict) -> None:
    for action, marker in (("ec2:DescribeVpcs", "AWS::EC2::VPC::Id"), ("ec2:DescribeSubnets", "AWS::EC2::Subnet::Id")):
        assert any(marker in where for where in required["actions"][action]["from"]), action


# ---- 验收单独的一份 -------------------------------------------------------------------------------


def test_the_acceptance_round_has_a_policy_of_its_own_with_only_what_the_deployment_lacks(required: dict) -> None:
    deploy, acceptance = _documents("deploy"), _documents("acceptance")
    assert len(acceptance) == 1
    listed = {action for statement in acceptance[0]["Statement"] for action in statement["Action"]}
    wanted = {action for action, entry in required["actions"].items() if "acceptance" in entry["tasks"]}
    assert len(wanted) > 20
    # 验收要的每一个动作：部署的策略有，或者这一份有
    for action in wanted:
        assert policy.allows(deploy + acceptance, action), action
    # 这一份里的都是部署的策略没有的，而且只有验收要
    assert listed and not [action for action in listed if policy.allows(deploy, action)]
    assert all(not set(required["actions"][action]["tasks"]) & {"up", "upgrade"} for action in listed)
    assert {"secretsmanager:GetSecretValue", "dynamodb:DescribeContinuousBackups"} <= listed


def test_the_deployment_reads_no_secret_and_the_acceptance_reads_only_the_identity_sources() -> None:
    assert not policy.allows(_documents("deploy") + _documents("uninstall"), "secretsmanager:GetSecretValue")
    (document,) = _documents("acceptance")
    secret = next(s for s in document["Statement"] if "secretsmanager:GetSecretValue" in s["Action"])
    assert secret["Resource"] == [policy.arn("secretsmanager", f"secret:{policy.P}-{policy.E}-idp/*")]
    backups = next(s for s in document["Statement"] if "dynamodb:DescribeContinuousBackups" in s["Action"])
    assert backups["Resource"] == [policy.arn("dynamodb", f"table/{policy.P}-{policy.E}-*")]


def test_the_acceptance_tool_is_scanned_whole() -> None:
    patterns = scan.SOURCES["acceptance"]["python"]
    assert "integration/acceptance/lpcoa_acceptance/*.py" in patterns and "integration/scripts/coa_wiring/*.py" in patterns
    scanner = scan.Scan()
    scanner.run(DATA["handlers"])
    assert scanner.unresolved == []
