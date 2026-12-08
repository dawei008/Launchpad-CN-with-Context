"""部署身份的权限：清单从仓库里算，策略文件盖住清单。不访问 AWS，不联网。"""

from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

pytest.importorskip("botocore")

IAM = pathlib.Path(__file__).resolve().parents[1] / "iam"
sys.path.insert(0, str(IAM))

from lpcoa_permissions import cli, policy, reference, scan, trail  # noqa: E402

REPO = scan.REPO
DATA = reference.load()


@pytest.fixture(scope="module")
def required() -> dict:
    computed, trouble = cli.compute(DATA)
    assert trouble == []
    return computed


def _documents(group: str) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in cli.policy_files()[group]]


# ---- 策略文件盖住算出来的清单 ------------------------------------------------------------------------


def test_the_committed_files_are_what_the_repository_computes_and_cover_every_action() -> None:
    """模板加了资源类型、工具加了调用而没有重跑 ``lpcoa-permissions write``（或 ``refresh``）时，这里红。"""
    assert cli.check() == []


def test_every_computed_action_is_allowed_by_the_files_of_its_task(required: dict) -> None:
    files = {group: _documents(group) for group in policy.GROUPS}
    assert len(required["actions"]) > 300
    for action, entry in required["actions"].items():
        # 卸载和验收时部署那一组都挂着
        for group in policy.groups_of(entry["tasks"]):
            assert policy.allows(files["deploy"] + files[group], action), (action, group)


def test_an_action_only_the_uninstall_needs_is_not_in_the_deploy_files(required: dict) -> None:
    only_down = [action for action, entry in required["actions"].items() if entry["tasks"] == ["down"]]
    assert "cloudformation:DeleteStack" in only_down and "bedrock-agentcore:DeleteGateway" in only_down
    deploy = _documents("deploy")
    assert [action for action in only_down if policy.allows(deploy, action)] == []


def test_a_new_resource_type_in_a_template_turns_the_check_red(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    template = tmp_path / "extra.yaml"
    template.write_text("Resources:\n  Queue:\n    Type: AWS::SQS::Queue\n", encoding="utf-8")
    monkeypatch.setitem(scan.TEMPLATES, str(template), ("up",))
    assert "reference.json 里没有资源类型 AWS::SQS::Queue" in cli.check()


def test_a_new_call_in_a_tool_turns_the_check_red(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    tool = tmp_path / "tool.py"
    tool.write_text('import boto3\nsqs = boto3.client("sqs")\nsqs.create_queue(QueueName="x")\n', encoding="utf-8")
    original = scan.Scan.files

    def files(self: scan.Scan, patterns: tuple[str, ...]) -> list[pathlib.Path]:
        found = original(self, patterns)
        return [*found, tool] if patterns == scan.SOURCES["up"]["python"] else found

    monkeypatch.setattr(scan.Scan, "files", files)
    assert any("sqs:CreateQueue" in line for line in cli.check())


# ---- 策略文件本身 -------------------------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(IAM.glob("lpcoa-*.json")), ids=lambda path: path.name)
def test_each_policy_file_is_a_legal_managed_policy(path: pathlib.Path) -> None:
    text = path.read_text(encoding="utf-8")
    document = json.loads(text)
    assert policy.problems(document, DATA["actions"], DATA["arns"]) == []
    assert policy.size(document) <= 6144
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", text), "策略文件里不能有账户号"
    for statement in document["Statement"]:
        resources = [statement["Resource"]] if isinstance(statement["Resource"], str) else statement["Resource"]
        assert all(resource == "*" or resource.startswith("arn:aws-cn:") for resource in resources), statement["Sid"]


def test_there_are_policy_files_and_few_enough_to_attach_to_one_identity() -> None:
    files = cli.policy_files()
    assert files["deploy"] and files["uninstall"]
    assert len(files["deploy"]) + len(files["uninstall"]) <= 10  # 一个身份默认最多挂 10 份托管策略


FAQ = REPO / "docs/deployment-guide/faq.md"
IAM_README = IAM / "README.md"
#: 手册里挂策略的那一条：管理员照它挂部署和卸载两组，验收那一组的挂法在验收工具的说明里
ATTACH_SECTION = "### 账户不允许发放 AdministratorAccess 怎么办"


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n### ", start + len(heading))
    return text[start : end if end > 0 else len(text)]


def guide_policy_problems(section: str, readme: str, generated: dict[str, list[str]]) -> list[str]:
    """手册挂策略的命令和说明的文件表，是不是正好照着生成出来的策略文件：生成工具拆出第二份时这里红。"""
    problems = []
    named = set(re.findall(r"lpcoa-(?:deploy|uninstall|acceptance)-\d+\.json", section))
    every = {name for names in generated.values() for name in names}
    problems += [f"手册点了没有生成的 {name}" for name in sorted(named - every)]
    for group in ("deploy", "uninstall"):
        for name in generated[group]:
            stem = name.removesuffix(".json")
            for wanted in (
                f"integration/deploy/iam/{name} > ~/lpcoa/v3/iam/{name}",
                f"--policy-name lpcoa-v3-{stem.removeprefix('lpcoa-')} --policy-document file://~/lpcoa/v3/iam/{name}",
                f"--policy-arn arn:aws-cn:iam::<账户号>:policy/lpcoa-v3-{stem.removeprefix('lpcoa-')}",
            ):
                if wanted not in section:
                    problems.append(f"手册里没有 {name} 的这一条：{wanted}")
    problems += [f"iam/README.md 的文件表里没有 {name}" for name in sorted(every) if f"`{name}`" not in readme]
    return problems


def test_the_guide_attaches_every_policy_file_the_tool_generates() -> None:
    generated = {group: [path.name for path in paths] for group, paths in cli.policy_files().items()}
    section = _section(FAQ.read_text(encoding="utf-8"), ATTACH_SECTION)
    readme = IAM_README.read_text(encoding="utf-8")
    assert guide_policy_problems(section, readme, generated) == []
    # 下一次卸载那一组拆成两份时：手册和文件表都要跟着加
    split = {**generated, "uninstall": [*generated["uninstall"], "lpcoa-uninstall-2.json"]}
    found = guide_policy_problems(section, readme, split)
    assert len([line for line in found if "lpcoa-uninstall-2.json" in line]) == 4, found
    # 合回一份时：手册里多出来的那一份也算错
    merged = {**generated, "deploy": generated["deploy"][:1]}
    assert f"手册点了没有生成的 {generated['deploy'][1]}" in guide_policy_problems(section, readme, merged)


def test_writes_on_any_resource_are_only_those_with_a_stated_reason(required: dict) -> None:
    """写操作放在 ``*`` 上的：要么动作不支持资源级权限，要么服务在 GENERATED 里写着原因。"""
    for action in required["actions"]:
        level, *kinds = DATA["actions"][action]
        kind, detail = policy.placement(action, level, kinds)
        if kind == "star" and level not in ("read", "list"):
            assert not kinds or action.partition(":")[0] in policy.GENERATED, (action, detail)


def test_permission_management_never_lands_on_any_resource(required: dict) -> None:
    """建角色、挂策略、传角色只能落在带环境名的名字上（KMS 的密钥策略和授权除外：密钥的标识是生成的）。"""
    for action in required["actions"]:
        level, *kinds = DATA["actions"][action]
        if action.startswith("iam:") and level in ("write", "permissions"):
            assert policy.placement(action, level, kinds) == ("named", "iam"), action
    for statement in (statement for group in policy.GROUPS for document in _documents(group) for statement in document["Statement"]):
        if statement["Resource"] == "*":
            assert not [action for action in statement["Action"] if action.startswith("iam:") and not re.match(r"iam:(Get|List)", action)]


def test_what_was_left_out_is_not_used_by_the_templates(required: dict) -> None:
    """``UNUSED`` 说模板没用到的功能，模板里确实没有那些字样。"""
    code = ""
    for template in scan.TEMPLATES:
        text = (REPO / template).read_text(encoding="utf-8")
        code += "\n" + "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "\n      Roles:" in code  # 策略挂在角色上的写法，缩进就是这一级
    for pattern, (reason, markers) in policy.UNUSED.items():
        assert not [marker for marker in markers if marker in code], (pattern, reason)
    assert "iam:PutUserPolicy" in required["excluded"] and "iam:AttachUserPolicy" in required["excluded"]


def test_the_wildcards_are_read_only() -> None:
    for pattern in policy.WILDCARDS:
        matched = [action for action in DATA["actions"] if policy._matches(pattern, action)]
        assert matched and all(DATA["actions"][action][0] in ("read", "list") for action in matched), pattern


# ---- 清单的来源 ----------------------------------------------------------------------------------


def test_every_tool_the_three_commands_name_is_scanned_or_runs_on_a_host() -> None:
    """``up``、``upgrade``、``down`` 提到的下层工具：要么在 ``SOURCES`` 里（以部署身份跑），要么在 ``ON_HOSTS`` 里。"""
    scanner = scan.Scan()
    scanned = {
        path.relative_to(REPO).as_posix()
        for task in scan.TASKS
        for kind in ("python", "shell")
        for path in scanner.files(scan.SOURCES[task][kind])
    }
    named: set[str] = set()
    for module in ("up.py", "upgrade.py", "down.py"):
        text = (REPO / "integration/deploy/lpcoa_deploy" / module).read_text(encoding="utf-8")
        named |= set(re.findall(r"(?<![\w.-])((?:coa|launchpad|platform|integration)/[\w./-]+\.(?:py|sh))\b", text))
    named = {path for path in named if (REPO / path).is_file() and "/tests/" not in path}
    assert len(named) >= 8
    assert sorted(named - scanned - set(scan.ON_HOSTS) - set(scan.NOT_SCANNED)) == []
    assert all((REPO / path).is_file() for path in (*scan.ON_HOSTS, *scan.NOT_SCANNED))


def test_the_templates_scanned_are_the_ones_the_deploy_identity_creates() -> None:
    """不经 CDK 的模板只有这五份；多出一份而没有登记，这里红。"""
    plain = {
        path.relative_to(REPO).as_posix()
        for folder in ("platform", "launchpad/infra/ec2")
        for path in (REPO / folder).rglob("*.yaml")
        if re.search(r"^Resources:", path.read_text(encoding="utf-8"), re.M) and "/tests/" not in path.as_posix()
    }
    # 专用的 CDK 引导模板还没有接进部署命令（部署命令只核对账户现有的 CDKToolkit）
    assert plain - set(scan.TEMPLATES) == {"launchpad/infra/ec2/launchpad-cdk-bootstrap.yaml"}
    assert set(scan.TEMPLATES) <= plain


def test_the_scanner_reads_each_way_a_tool_calls_aws(tmp_path: pathlib.Path) -> None:
    source = tmp_path / "tool.py"
    source.write_text(
        "\n".join(
            [
                "import boto3, subprocess",
                "def aws(*a): return subprocess.run(['aws', *a])",
                "def _json(run, *a): return run(*a)",
                "def main(session, reader, deps, operation):",
                "    cfn, s3 = (session.client(n) for n in ('cloudformation', 's3'))",
                "    cfn.create_stack(StackName='x')",
                "    cfn.get_waiter('stack_delete_complete').wait(StackName='x')",
                "    session.client('ssm').get_paginator('describe_parameters')",
                "    s3.upload_file('a', 'b', 'c')",
                "    deps.control.get_gateway(gatewayIdentifier='g')",
                "    aws('cloudformation', 'wait', 'stack-create-complete')",
                "    _json(aws, 'ec2', 'describe-addresses')",
                "    aws('ec2', operation, '--instance-ids', 'i')",
                "    reader.call('rds', 'DescribeDBInstances', key='DBInstances')",
                "    subprocess.run(['aws', 's3', 'cp', 'a', 's3://b/c'])",
                "    return ['neptune', 'describe-db-clusters'], ('stop-instances', 'instance-stopped')",
                "ALLOWED = {'logs': frozenset({'DescribeLogGroups'})}",
                "HINT = 'then run aws dynamodb delete-table --table-name NAME'",
            ]
        ),
        encoding="utf-8",
    )
    scanner = scan.Scan(repo=tmp_path)
    scanner.python("down", source)
    assert scanner.unresolved == []
    assert set(scanner.found) == {
        "cloudformation:CreateStack", "cloudformation:DescribeStacks", "ssm:DescribeParameters", "s3:PutObject",
        "bedrock-agentcore:GetGateway", "ec2:DescribeAddresses", "ec2:StopInstances", "ec2:DescribeInstances",
        "rds:DescribeDBInstances", "rds:DescribeDBClusters", "s3:GetObject", "s3:ListBucket", "s3:AbortMultipartUpload", "logs:DescribeLogGroups",
        "dynamodb:DeleteTable",
    }  # fmt: skip


def test_the_scanner_reads_commands_in_scripts_and_in_the_guide(tmp_path: pathlib.Path) -> None:
    """手册里只算带着部署身份的配置名的命令：管理员敲的（``lpcoa-admin``）和主机上敲的（不带配置名）不算。"""
    script = tmp_path / "destroy.sh"
    script.write_text('# aws iam delete-user\nif out=$(aws logs delete-log-group --region "$R"); then\n  pnpm exec cdk destroy\nfi\n', encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text(
        "先看 `aws lambda get-account-settings --profile lpcoa`。\n\n```sh\naws ec2 release-address --profile lpcoa \\\n  --allocation-id x\n"
        "aws iam create-user --profile lpcoa-admin --user-name u\naws s3 ls\n"
        "python3 - <<'EOF'\nboto3.Session(profile_name=\"lpcoa\").resource(\"s3\").Bucket(\"b\").object_versions.delete()\nEOF\n```\n",
        encoding="utf-8",
    )
    scanner = scan.Scan(repo=tmp_path)
    scanner.shell("down", script)
    scanner.doc(page, "down")
    assert set(scanner.found) == {
        "logs:DeleteLogGroup", "sts:AssumeRole", "lambda:GetAccountSettings", "ec2:ReleaseAddress",
        "s3:ListBucketVersions", "s3:DeleteObjectVersion", "s3:DeleteObject",
    }  # fmt: skip


def test_a_guide_command_belongs_to_the_task_of_its_page_or_its_group(tmp_path: pathlib.Path) -> None:
    """安装一篇的算从零部署，升级、卸载两篇各算各的；常见问题里“升级”“卸载”两组的命令也各归各的。"""
    command = "```sh\naws {} --profile lpcoa --region cn-northwest-1\n```\n"
    pages = {
        "install.md": "## 1. 准备\n" + command.format("ec2 describe-vpcs"),
        "upgrade.md": "## 1. 开始\n" + command.format("cloudformation get-template-summary"),
        "uninstall.md": "## 1. 开始\n" + command.format("cloudformation delete-stack"),
        "faq.md": "## 安装\n" + command.format("logs describe-log-groups") + "## 升级\n" + command.format("dynamodb scan")
        + "## 卸载\n### 网卡还在\n" + command.format("ec2 delete-network-interface") + "## 其他\n" + command.format("ec2 stop-instances"),
    }
    scanner = scan.Scan(repo=tmp_path)
    for name, text in pages.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        scanner.doc(tmp_path / name)
    assert {action: sorted(found.tasks) for action, found in scanner.found.items()} == {
        "ec2:DescribeVpcs": ["up"], "cloudformation:GetTemplateSummary": ["upgrade"], "cloudformation:DeleteStack": ["down"],
        "logs:DescribeLogGroups": ["up"], "dynamodb:Scan": ["upgrade"], "ec2:DeleteNetworkInterface": ["down"], "ec2:StopInstances": ["up"],
    }  # fmt: skip


def test_a_call_the_scanner_cannot_place_is_reported_not_dropped(tmp_path: pathlib.Path) -> None:
    source = tmp_path / "tool.py"
    source.write_text(
        "def main(client, gw, pattern):\n    client.list_tags_for_resource(ResourceArn='x')\n    gw.create_gateway_target(name='t')\n    pattern.search('x')\n",
        encoding="utf-8",
    )
    scanner = scan.Scan(repo=tmp_path)
    scanner.python("up", source)
    assert scanner.found == {}
    # 认不出服务的客户端，和看不出是不是客户端、方法名却是某个服务的操作的，都报；正则的 search 不报
    assert [(path, method) for path, _, method, _ in scanner.unresolved] == [("tool.py", "list_tags_for_resource"), ("tool.py", "create_gateway_target")]


# ---- 与 CloudTrail 的对照 ------------------------------------------------------------------------


def test_trail_names_the_action_of_an_event() -> None:
    assert trail.action("lambda.amazonaws.com", "GetFunction20150331v2") == "lambda:GetFunction"
    assert trail.action("s3.amazonaws.com", "HeadBucket") == "s3:ListBucket"
    assert trail.action("monitoring.amazonaws.com", "DescribeAlarms") == "cloudwatch:DescribeAlarms"
    assert trail.action("apigateway.amazonaws.com", "GetAccount") == "apigateway:GET"


def test_trail_keeps_nothing_of_an_event_but_four_facts() -> None:
    body = {
        "eventSource": "ec2.amazonaws.com", "eventName": "CreateVpc", "errorCode": "Client.UnauthorizedOperation",
        "userIdentity": {"arn": "arn:aws-cn:sts::111122223333:assumed-role/someone/session", "invokedBy": "cloudformation.amazonaws.com"},
        "requestParameters": {"tagSpecificationSet": [{"value": "lpcoa-v3-buildhost"}]}, "sourceIPAddress": "192.0.2.1",
    }  # fmt: skip
    mark = trail.marker("coa3", "v3")
    assert trail.reduce({"CloudTrailEvent": json.dumps(body)}, mark) == ("ec2:CreateVpc", "cloudformation", True, True)
    body["requestParameters"] = {"x": "lpcoa-v31-buildhost"}
    assert trail.reduce({"CloudTrailEvent": json.dumps(body)}, mark)[2] is False
