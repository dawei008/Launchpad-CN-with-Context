"""账户的部署前后快照与比对。"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, snapshot

SECTIONS = {
    "stacks", "cdk_bootstrap", "gateways", "gateway_targets", "runtimes", "workload_identities",
    "api_key_credential_providers", "model_key_parameters", "apigateway_account", "elastic_ips",
    "logs_resource_policies", "lakeformation_admins", "frozen_alarm_states", "vpcs",
}  # fmt: skip
ENVIRONMENT_VPC = fakes.NETWORK["SCL_VPC_ID"]


@pytest.fixture
def take(invoke, env_file, tmp_path):
    def _take(name: str) -> pathlib.Path:
        path = tmp_path / name
        code, _, _ = invoke("snapshot", "--env-file", env_file(), "--output", path, "--execute", "--profile", "p", cloud=True)
        assert code == EXIT_OK
        return path

    return _take


def _before_deployment(world: fakes.World) -> None:
    """这套环境还不存在时的账号。"""
    for name in list(world.stacks):
        if name.startswith(("coa3-", "lpcoa-")) or name.endswith("-v3"):
            del world.stacks[name]
    world.addresses = world.addresses[2:]
    world.runtimes = [row for row in world.runtimes if not row["agentRuntimeName"].startswith("coa3_")]
    world.workloads = world.workloads[:1]
    del world.gateways["launchpad-gw-v3"]
    world.providers = world.providers[:1]
    world.parameters = [row for row in world.parameters if row["Name"] == "launchpad-litellm-api-key"]
    world.logs_policies = world.logs_policies[:1]
    world.lake_admins = world.lake_admins[:1]
    world.vpcs = [row for row in world.vpcs if row["VpcId"] != ENVIRONMENT_VPC]


def test_snapshot_records_the_existing_environment_item_by_item(take, world) -> None:
    data = json.loads(take("a.json").read_text(encoding="utf-8"))
    assert set(data["sections"]) == SECTIONS and data["errors"] == {}
    assert data["new_environment"] == {"LPCOA_INTEGRATION_PREFIX": "lpcoa-v3-", "SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_LAUNCHPAD_ENV": "v3"}
    assert data["sections"]["stacks"]["launchpad-memory-domain"] == {"status": "CREATE_COMPLETE", "last_updated": "2026-11-30T08:00:00+00:00", "termination_protection": False}
    assert data["sections"]["gateways"]["launchpad-gw"]["role"] == "launchpad-gateway-role-cn-northwest-1"
    assert set(data["sections"]["gateway_targets"]) == {"launchpad-gw/coa", "launchpad-gw/sales", "launchpad-gw-v3/coa"}
    assert data["sections"]["runtimes"]["coa_dev_mcp_svc_launchpad"]["status"] == "READY"
    assert data["sections"]["cdk_bootstrap"]["CDKToolkit"] == {"exists": True, "bootstrap_version": "33"}
    assert data["sections"]["apigateway_account"]["account"]["cloudwatch_role"] == "launchpad-base-ApiGatewayLogs"
    assert data["sections"]["model_key_parameters"]["launchpad-litellm-api-key"]["version"] == 3
    # VPC：只记标识、网段、Name 标签和建它的栈（CloudFormation 写的标签）
    assert data["sections"]["vpcs"][ENVIRONMENT_VPC] == {"cidrs": [fakes.NETWORK["SCL_VPC_CIDR_BLOCK"]], "name": "lpcoa-v3-vpc", "stack": "lpcoa-v3-vpc"}
    assert data["sections"]["vpcs"]["vpc-1"] == {"cidrs": ["10.0.0.0/16"], "name": None, "stack": None}


def test_snapshot_file_and_output_hold_no_account_and_no_address(take, invoke) -> None:
    text = take("a.json").read_text(encoding="utf-8")
    for output in (text, invoke.raw):
        assert not re.search(r"\d{12}", output)
        assert "203.0.113." not in output


def test_snapshot_only_reads(take, world) -> None:
    take("a.json")
    assert all(re.match(r"(describe|list|get)_", method) for _, method, _ in world.calls)
    assert not {method for _, method, _ in world.calls} & {"get_secret_value", "get_parameter", "get_parameters_by_path"}


def test_snapshot_refuses_a_path_in_the_repository_or_an_existing_file(invoke, env_file, tmp_path, world) -> None:
    inside = pathlib.Path(__file__).resolve().parent / "snap.json"
    code, result, _ = invoke("snapshot", "--env-file", env_file(), "--output", inside, "--execute", "--profile", "p")
    assert code == EXIT_REFUSED and "仓库" in result["refused"][0] and not inside.exists()
    assert result["refused"][0].endswith("在 git 仓库里。快照含账户里别的资源的名字，写到仓库之外。")
    existing = tmp_path / "old.json"
    existing.write_text("{}", encoding="utf-8")
    code, result, _ = invoke("snapshot", "--env-file", env_file(), "--output", existing, "--execute", "--profile", "p")
    assert code == EXIT_REFUSED and existing.read_text(encoding="utf-8") == "{}"
    assert world.calls == []


def test_snapshot_needs_the_names_that_tell_the_environments_apart(invoke, env_file, tmp_path) -> None:
    code, result, _ = invoke("snapshot", "--env-file", env_file(SCL_PREFIX=None), "--output", tmp_path / "x.json")
    assert code == EXIT_REFUSED and "SCL_PREFIX" in result["refused"][0]
    assert result["refused"][0].startswith("快照要靠这些变量区分这套环境的和账户里原有的，它们还没填：")


def test_identical_snapshots_compare_equal(take, invoke) -> None:
    code, result, stderr = invoke("compare", "--before", take("a.json"), "--after", take("b.json"))
    assert code == EXIT_OK and result["ok"] is True and "原有的逐项相同；多出来的每一项都属于这套环境。" in stderr


def test_deploying_the_new_environment_shows_only_as_expected_additions(take, invoke, world) -> None:
    after = fakes.World()
    _before_deployment(world)
    before = take("before.json")
    world.__dict__.update(after.__dict__)
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK, result
    assert result["existing_changed"] == {} and result["existing_removed"] == {}
    assert result["added_not_attributable_to_new_environment"] == {}
    added = result["added_by_new_environment"]
    assert "coa3-v3-identity" in added["stacks"] and "launchpad-base-v3" in added["stacks"] and "lpcoa-v3-addresses" in added["stacks"]
    assert added["gateways"] == ["launchpad-gw-v3"] and added["gateway_targets"] == ["launchpad-gw-v3/coa"]
    assert added["elastic_ips"] == sorted([fakes.ENTRY_ALLOCATION, fakes.CONSOLE_ALLOCATION])
    assert added["model_key_parameters"] == ["launchpad-litellm-v3-api-key"]
    assert added["lakeformation_admins"] == ["coa3-v3-lf-admin"]
    # 多出来的 VPC 只有一个：环境的 VPC 栈建的那一个
    assert added["vpcs"] == [ENVIRONMENT_VPC]
    # CDK 生成的名字没有分隔符：按建它的栈（coa3-v3-ontology）归到这套环境名下
    assert added["logs_resource_policies"] == [fakes.NEW_LOGS_POLICY]


def _mutations():
    def stack_updated(w):
        w.stacks["launchpad-memory-domain"]["StackStatus"] = "UPDATE_COMPLETE"

    def toolkit_upgraded(w):
        w.stacks["CDKToolkit"]["Outputs"][0]["OutputValue"] = "34"

    def api_role_repointed(w):
        w.apigateway_role = w.apigateway_role.replace("launchpad-base", "launchpad-base-v3")

    def model_key_overwritten(w):
        w.parameters[5]["Version"] = 4

    def target_gone(w):
        w.gateways["launchpad-gw"]["targets"].pop(0)

    def gateway_role_changed(w):
        w.gateways["launchpad-gw"]["roleArn"] += "-x"

    def runtime_updated(w):
        w.runtimes[0]["agentRuntimeVersion"] = "2"

    def frozen_stack_deleted(w):
        del w.stacks["coa-dev-identity"]

    def stray_address(w):
        w.addresses.append({"AllocationId": "eipalloc-0ccccddddeeeeffff", "PublicIp": "203.0.113.60", "Tags": []})

    def frozen_logs_policy_rewritten(w):
        w.logs_policies[0]["lastUpdatedTime"] = 99

    def frozen_logs_policy_deleted(w):
        del w.logs_policies[0]

    def frozen_logs_policy_added(w):
        # 默认部署的 COA 的栈建的（栈在快照里，属于别的环境）
        w.logs_policies.append({"policyName": "coadevidentityEntryLogGroupPolicyResourcePolicy11223344", "lastUpdatedTime": 3})

    def logs_policy_of_no_stack(w):
        # 以这套环境的前缀和环境名连写开头，但快照里没有哪个栈对得上：不凭裸前缀认
        w.logs_policies.append({"policyName": "coa3v3nosuchstackPolicyResourcePolicy55667788", "lastUpdatedTime": 3})

    def logs_policy_with_a_separator_free_twin(w):
        # 冻结的前缀 coa 加环境名 3v3，连写出来与 coa3 加 v3 是同一串：两个栈都对得上，分不清，不认
        w.stacks["coa-3v3-ontology"] = {**w.stacks["coa-dev-identity"], "StackName": "coa-3v3-ontology"}
        w.logs_policies.append({"policyName": "coa3v3ontologyOtherLogGroupPolicyResourcePolicy99AABBCC", "lastUpdatedTime": 3})

    def stray_runtime(w):
        w.runtimes.append({"agentRuntimeName": "newagent_zz11yy", "status": "READY", "agentRuntimeVersion": "1", "lastUpdatedAt": fakes.WHEN})

    def stray_vpc(w):
        w.vpcs.append({"VpcId": "vpc-0ffffeeeeddddcccc", "CidrBlock": "10.77.0.0/16"})

    def vpc_only_named_like_the_new_environment(w):
        # Name 标签谁都写得了：不是这套环境的栈建的，就说不清归属
        w.vpcs.append({"VpcId": "vpc-0ffffeeeeddddcccc", "CidrBlock": "10.77.0.0/16", "Tags": [{"Key": "Name", "Value": "lpcoa-v3-vpc"}]})

    def vpc_of_another_environments_stack(w):
        w.vpcs.append({"VpcId": "vpc-0ffffeeeeddddcccc", "CidrBlock": "10.77.0.0/16", "Tags": [{"Key": "aws:cloudformation:stack-name", "Value": "lpcoa-v9-vpc"}]})

    def existing_vpc_gained_a_range(w):
        w.vpcs[0]["CidrBlockAssociationSet"] = [
            {"CidrBlock": "10.0.0.0/16", "CidrBlockState": {"State": "associated"}},
            {"CidrBlock": "100.64.0.0/16", "CidrBlockState": {"State": "associated"}},
        ]

    def existing_vpc_deleted(w):
        del w.vpcs[1]

    return [
        (stray_vpc, "added_not_attributable_to_new_environment", "vpcs", "vpc-0ffffeeeeddddcccc"),
        (vpc_only_named_like_the_new_environment, "added_not_attributable_to_new_environment", "vpcs", "vpc-0ffffeeeeddddcccc"),
        (vpc_of_another_environments_stack, "added_not_attributable_to_new_environment", "vpcs", "vpc-0ffffeeeeddddcccc"),
        (existing_vpc_gained_a_range, "existing_changed", "vpcs", "vpc-1"),
        (existing_vpc_deleted, "existing_removed", "vpcs", "vpc-2"),
        (stack_updated, "existing_changed", "stacks", "launchpad-memory-domain"),
        (toolkit_upgraded, "existing_changed", "cdk_bootstrap", "CDKToolkit"),
        (api_role_repointed, "existing_changed", "apigateway_account", "account"),
        (model_key_overwritten, "existing_changed", "model_key_parameters", "launchpad-litellm-api-key"),
        (gateway_role_changed, "existing_changed", "gateways", "launchpad-gw"),
        (runtime_updated, "existing_changed", "runtimes", "coa_dev_mcp_svc_launchpad"),
        (target_gone, "existing_removed", "gateway_targets", "launchpad-gw/coa"),
        (frozen_stack_deleted, "existing_removed", "stacks", "coa-dev-identity"),
        (stray_address, "added_not_attributable_to_new_environment", "elastic_ips", "eipalloc-0ccccddddeeeeffff"),
        (stray_runtime, "added_not_attributable_to_new_environment", "runtimes", "newagent_zz11yy"),
        (frozen_logs_policy_rewritten, "existing_changed", "logs_resource_policies", "coadevsourcesAuditLogGroupPolicyResourcePolicy0A1B2C3D"),
        (frozen_logs_policy_deleted, "existing_removed", "logs_resource_policies", "coadevsourcesAuditLogGroupPolicyResourcePolicy0A1B2C3D"),
        (frozen_logs_policy_added, "added_not_attributable_to_new_environment", "logs_resource_policies", "coadevidentityEntryLogGroupPolicyResourcePolicy11223344"),
        (logs_policy_of_no_stack, "added_not_attributable_to_new_environment", "logs_resource_policies", "coa3v3nosuchstackPolicyResourcePolicy55667788"),
        (logs_policy_with_a_separator_free_twin, "added_not_attributable_to_new_environment", "logs_resource_policies", "coa3v3ontologyOtherLogGroupPolicyResourcePolicy99AABBCC"),
    ]


@pytest.mark.parametrize(("mutate", "kind", "section", "name"), _mutations(), ids=lambda value: getattr(value, "__name__", None))
def test_any_change_to_the_existing_environment_fails_the_comparison(take, invoke, world, mutate, kind, section, name) -> None:
    before = take("before.json")
    mutate(world)
    code, result, stderr = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_FAILED and result["ok"] is False
    assert name in result[kind][section]
    assert "先弄清原因" in stderr and "有差异或快照不完整：原有的变了 " in stderr


EVAL_WORKER = {"status": "READY", "agentRuntimeVersion": "7", "lastUpdatedAt": fakes.WHEN}


def _with_eval_workers(world) -> None:
    """三套环境各自的评估 worker：这套环境的（v3）、默认环境的、另一个环境的（p9）。"""
    for name in ("launchpad_eval_worker_v3_ea8921", "launchpad_eval_worker_0c5d7e", "launchpad_eval_worker_p9_3f9a1b"):
        world.runtimes.append({**EVAL_WORKER, "agentRuntimeName": name})


def _republish(world, name: str) -> None:
    row = next(row for row in world.runtimes if row["agentRuntimeName"] == name)
    row["agentRuntimeVersion"] = "8"


def test_the_new_environments_evaluation_worker_republished_by_a_host_update_is_not_a_change_to_the_existing(take, invoke, world) -> None:
    """升级主机会重新发布评估 worker（版本号加一）。它的 runtime 名是 launchpad_eval_worker_<环境名>_<6 位>：这套环境自己的。"""
    _with_eval_workers(world)
    before = take("before.json")
    _republish(world, "launchpad_eval_worker_v3_ea8921")
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK and result["ok"] is True, result
    assert result["existing_changed"] == {}


@pytest.mark.parametrize("name", ["launchpad_eval_worker_0c5d7e", "launchpad_eval_worker_p9_3f9a1b"])
def test_another_environments_evaluation_worker_is_still_an_existing_item(take, invoke, world, name) -> None:
    _with_eval_workers(world)
    before = take("before.json")
    _republish(world, name)
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_FAILED and list(result["existing_changed"]["runtimes"]) == [name]


def test_the_new_environments_evaluation_worker_appearing_or_going_is_the_new_environments_business(take, invoke, world) -> None:
    before = take("before.json")
    _with_eval_workers(world)
    world.runtimes = [row for row in world.runtimes if "_p9_" not in row["agentRuntimeName"] and row["agentRuntimeName"] != "launchpad_eval_worker_0c5d7e"]
    after = take("after.json")
    code, result, _ = invoke("compare", "--before", before, "--after", after)
    assert code == EXIT_OK and result["added_by_new_environment"]["runtimes"] == ["launchpad_eval_worker_v3_ea8921"]
    code, result, _ = invoke("compare", "--before", after, "--after", before)  # 反过来：它没了，也不算现有项少了
    assert code == EXIT_OK and result["existing_removed"] == {}


def test_changes_inside_the_new_environment_are_not_failures(take, invoke, world) -> None:
    before = take("before.json")
    world.stacks["coa3-v3-mcp"]["StackStatus"] = "UPDATE_COMPLETE"
    world.runtimes[-1]["agentRuntimeVersion"] = "2"
    world.gateways["launchpad-gw-v3"]["targets"].clear()
    world.logs_policies[1]["lastUpdatedTime"] = 99
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK, result


def test_tearing_down_the_new_environment_is_not_a_removal_from_the_existing_one(take, invoke, world) -> None:
    """这套环境的栈和它建的 Logs 资源策略一起没了：归属按“部署前”那张快照里的栈判断。"""
    before = take("before.json")
    del world.stacks["coa3-v3-ontology"]
    world.logs_policies = world.logs_policies[:1]
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK, result


def _snapshot_with(stacks: list[str], policies: list[str], runtimes: tuple[str, ...] = ()) -> dict:
    return {
        "new_environment": {"LPCOA_INTEGRATION_PREFIX": "lpcoa-v3-", "SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_LAUNCHPAD_ENV": "v3"},
        "sections": {
            "stacks": {name: {} for name in stacks},
            "logs_resource_policies": {name: {} for name in policies},
            "runtimes": {name: {} for name in runtimes},
        },
    }


@pytest.mark.parametrize(
    ("stacks", "policy", "expected"),
    [
        # 这套环境 ontology 栈建的
        (["coa-dev-ontology", "coa3-v3-ontology"], "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B", True),
        # 默认部署的 COA 的同一个构造：前缀是 coa，不能被认成这套环境的
        (["coa-dev-ontology", "coa3-v3-ontology"], "coadevontologyOomEventLogGroupPolicyResourcePolicy0A1B2C3D", False),
        # 反过来：这套环境的栈不在快照里时，“coa 开头”也好、“coa3v3 开头”也好，都不够
        (["coa-dev-ontology"], "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B", False),
        (["coa3-v3-ontology"], "coa3v3", False),
        (["coa3-v3-ontology"], "coa3v3sourcesAuditLogGroupPolicyResourcePolicy01020304", False),
        # 分隔符换了位置的孪生栈：coa-3v3-ontology 属于冻结的前缀 coa
        (["coa-3v3-ontology", "coa3-v3-ontology"], "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B", False),
        (["coa-3v3-ontology"], "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B", False),
        # 别的环境的栈名是这套环境栈名连写的前半截
        (["coa3", "coa3-v3-ontology"], "coa3v3ontologyOomEventLogGroupPolicyResourcePolicy4E5F6A7B", False),
        # 大小写要对：CDK 不改大小写
        (["coa3-v3-ontology"], "COA3V3ONTOLOGYOomEventLogGroupPolicyResourcePolicy4E5F6A7B", False),
        # 带分隔符的名字按分隔符认，不看快照里有哪些栈
        ([], "coa3-v3-explicitly-named", True),
        ([], "coa-dev-explicitly-named", False),
        # 整合层和这套 Launchpad 环境的栈同理；Launchpad 的环境名在末尾，与原有的同名栈连写出来分不清，不认
        (["lpcoa-v3-buildhost"], "lpcoav3buildhostLogsPolicy0A0B0C0D", True),
        (["launchpad-base", "launchpad-base-v3"], "launchpadbasev3ApiLogsPolicy0A0B0C0D", False),
        (["launchpad-base", "launchpad-base-v3"], "launchpadbaseApiLogsPolicy0A0B0C0D", False),
    ],
)
def test_a_generated_logs_policy_name_belongs_to_the_stack_that_made_it(stacks, policy, expected) -> None:
    data = _snapshot_with(stacks, [policy])
    assert snapshot._is_new(data, "logs_resource_policies", policy) is expected


def test_the_stack_rule_is_for_generated_logs_policy_names_only() -> None:
    """别的节照旧只认带分隔符的名字：一个连写的 runtime 名不因为对得上栈名就算这套环境的。"""
    assert snapshot.GENERATED_NAME_SECTIONS == {"logs_resource_policies"}
    name = "coa3v3ontologySomething"
    data = _snapshot_with(["coa3-v3-ontology"], [name], runtimes=(name,))
    assert snapshot._is_new(data, "logs_resource_policies", name) is True
    for section in ("runtimes", "stacks", "workload_identities", "model_key_parameters", "lakeformation_admins", "api_key_credential_providers"):
        data["sections"].setdefault(section, {})[name] = {}
        assert snapshot._is_new(data, section, name) is False, section


def test_frozen_alarm_states_are_reported_but_do_not_fail(take, invoke, world) -> None:
    before = take("before.json")
    world.alarms[2]["StateValue"] = "ALARM"
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK
    assert result["informational"]["frozen_alarm_states"]["changed"]["coa-dev-ontology-failures"]["after"] == {"state": "ALARM"}


def test_a_section_that_could_not_be_read_is_not_evidence_of_no_change(invoke, env_file, tmp_path, world) -> None:
    world.failing[("lakeformation", "get_data_lake_settings")] = "AccessDeniedException"
    paths = []
    for name in ("a.json", "b.json"):
        path = tmp_path / name
        code, _, stderr = invoke("snapshot", "--env-file", env_file(), "--output", path, "--execute", "--profile", "p", cloud=True)
        assert code == EXIT_FAILED and "lakeformation_admins" in stderr
        paths.append(path)
    code, result, _ = invoke("compare", "--before", paths[0], "--after", paths[1])
    assert code == EXIT_FAILED and result["ok"] is False
    assert result["existing_changed"] == {} and "lakeformation_admins" in result["incomplete"]["部署前"]


def test_a_vpc_the_operator_gave_is_an_existing_item_and_nothing_is_added_to_it(take, invoke, world) -> None:
    # 装进已有的 VPC：它在部署之前就在，不带这套环境的栈的标签；部署之后一个 VPC 都不该多
    given = next(row for row in world.vpcs if row["VpcId"] == ENVIRONMENT_VPC)
    given["Tags"] = [{"Key": "Name", "Value": "shared-services"}]
    before = take("before.json")
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK and "vpcs" not in result["added_by_new_environment"]
    given["CidrBlockAssociationSet"] = [
        {"CidrBlock": fakes.NETWORK["SCL_VPC_CIDR_BLOCK"], "CidrBlockState": {"State": "associated"}},
        {"CidrBlock": "100.64.0.0/16", "CidrBlockState": {"State": "associated"}},
    ]
    code, result, _ = invoke("compare", "--before", before, "--after", take("changed.json"))
    assert code == EXIT_FAILED and ENVIRONMENT_VPC in result["existing_changed"]["vpcs"]


def test_a_before_snapshot_without_the_vpcs_section_compares_the_rest(take, invoke, world, tmp_path) -> None:
    """“部署前”的快照里没有 VPC 这一节：别的节照比，这一节说明没有比。"""
    old = json.loads(take("before.json").read_text(encoding="utf-8"))
    del old["sections"]["vpcs"]
    before = tmp_path / "old.json"
    before.write_text(json.dumps(old), encoding="utf-8")
    code, result, _ = invoke("compare", "--before", before, "--after", take("after.json"))
    assert code == EXIT_OK and result["ok"] is True and result["incomplete"] == {}
    assert result["not_compared"] == {"vpcs": "部署前的快照里没有这一节：拍它的工具不记这一节"}
    # 反过来不行：部署后的快照里少一节，是没读到
    code, result, _ = invoke("compare", "--before", take("b.json"), "--after", before)
    assert code == EXIT_FAILED and result["incomplete"]["只在一张快照里有的节"] == ["vpcs"]
    # 部署前读这一节失败的，也不算“快照里没有这一节”
    old["errors"] = {"vpcs": "ec2:DescribeVpcs UnauthorizedOperation"}
    before.write_text(json.dumps(old), encoding="utf-8")
    code, result, _ = invoke("compare", "--before", before, "--after", take("c.json"))
    assert code == EXIT_FAILED and result["incomplete"]["只在一张快照里有的节"] == ["vpcs"]


def test_compare_refuses_files_that_are_not_a_pair_of_snapshots(take, invoke, env_file, tmp_path) -> None:
    good = take("a.json")
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"hello": 1}), encoding="utf-8")
    assert invoke("compare", "--before", good, "--after", other)[0] == EXIT_REFUSED
    assert invoke("compare", "--before", good, "--after", tmp_path / "missing.json")[0] == EXIT_REFUSED
    data = json.loads(good.read_text(encoding="utf-8"))
    data["new_environment"]["SCL_PREFIX"] = "coa4"
    other.write_text(json.dumps(data), encoding="utf-8")
    code, result, _ = invoke("compare", "--before", good, "--after", other)
    assert code == EXIT_REFUSED and "new_environment" in result["refused"][0]
    assert result["refused"][0].endswith("不是同一个区域或同一套环境的快照")


def test_compare_makes_no_call(take, invoke, world) -> None:
    a, b = take("a.json"), take("b.json")
    world.calls.clear()
    invoke("compare", "--before", a, "--after", b)  # cloud=False
    assert world.calls == []


def test_refuse_inside_repository(tmp_path) -> None:
    assert snapshot.refuse_inside_repository(tmp_path / "x.json") is None
    assert snapshot.refuse_inside_repository(pathlib.Path(__file__).resolve().parent / "x.json")
