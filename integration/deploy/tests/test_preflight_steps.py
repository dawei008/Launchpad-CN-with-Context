"""各步骤的检查在“账号现状”变化时的结论。全部对着桩，不访问 AWS。"""

from __future__ import annotations

import datetime as dt
import json

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, aws, envfile, guard, steps


@pytest.fixture
def check(invoke, env_file):
    """执行某一步的检查，返回（退出码，没过的检查 id 列表，整份结果）。"""

    def _check(phase: str, step: str, **changes: str | None):
        code, result, _ = invoke(phase, step, "--env-file", env_file(**changes), "--execute", "--profile", "p", cloud=True)
        return code, [item["id"] for item in result.get("checks", []) if not item["ok"]], result

    return _check


def _drop_new_environment(world: fakes.World, *keep: str) -> None:
    """回到这套环境还没建的时候，只留下 ``keep`` 开头的栈。"""
    for name in list(world.stacks):
        if name.startswith(("coa3-", "lpcoa-")) or name.endswith("-v3"):
            if not name.startswith(keep):
                del world.stacks[name]


# ---- 准备 ----


def test_prepare_counts_the_tightest_quotas(check, world) -> None:
    _drop_new_environment(world)
    world.addresses = world.addresses[3:]  # 已用 1
    world.logs_policies = world.logs_policies[:1]  # 已用 1
    world.quotas["L-0263D0A3"] = 4.0  # 余 3，整套环境要 4
    code, failed, _ = check("post", "p")
    assert code == EXIT_FAILED and failed == ["quota.elastic_ip"]
    world.quotas["L-0263D0A3"] = 5.0
    world.quotas["L-89892494"] = 1.0  # 余 0，要 1
    assert check("post", "p")[1] == ["quota.logs_resource_policies"]
    world.quotas["L-89892494"] = 2.0  # 余 1，正好够
    assert check("post", "p")[1] == []


def test_prepare_does_not_count_addresses_that_are_already_allocated(check, world) -> None:
    """地址栈已经建了（三个地址在已用数里，主机的也在其中）：只为还没建的 NAT 留余量；主机栈不分配地址。"""
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.quotas["L-0263D0A3"] = 5.0  # 已用 4（含地址栈的三个），余 1，还要 1
    assert check("post", "p")[0] == EXIT_OK
    world.quotas["L-0263D0A3"] = 4.0
    assert check("post", "p")[1] == ["quota.elastic_ip"]
    # VPC 栈也建好了（NAT 网关的那一个在它里面）：一个都不用再分配，配额用满也过
    world.stacks["lpcoa-v3-vpc"] = {"StackName": "lpcoa-v3-vpc", "StackStatus": "CREATE_COMPLETE", "Outputs": []}
    assert check("post", "p")[0] == EXIT_OK
    # 数据服务的网络栈自己拥有 VPC 的已有环境里，NAT 的那一个在那个栈里：同样不重复算
    del world.stacks["lpcoa-v3-vpc"]
    world.stacks["coa3-v3-network"] = {"StackName": "coa3-v3-network", "StackStatus": "CREATE_COMPLETE", "Outputs": []}
    assert check("post", "p")[0] == EXIT_OK


def test_prepare_looks_at_metadata_of_secrets_and_parameters_only(check, world) -> None:
    del world.secrets[fakes.SECRET_ARN]
    world.parameters[0]["Type"] = "String"
    del world.buckets["lpcoa-v3-release"]
    code, failed, _ = check("post", "p")
    assert code == EXIT_FAILED
    assert failed == ["secret.llm_gateway_key", "launchpad.ssm_parameters", "launchpad.release_bucket"]
    methods = {method for _, method, _ in world.calls}
    assert not methods & {"get_secret_value", "get_parameter", "get_parameters", "get_object"}


# ---- 地址栈 ----


def test_before_the_addresses_stack_exists(check, world) -> None:
    _drop_new_environment(world)
    world.addresses = world.addresses[3:]
    code, failed, result = check("pre", "1")
    assert code == EXIT_OK and failed == []
    assert {item["id"] for item in result["checks"]} == {"addresses.stack_absent_or_stable", "quota.elastic_ip"}


def test_the_first_step_needs_room_for_every_address_of_the_environment(check, world) -> None:
    """配额不够要在第一个栈之前说清楚：地址栈自己的三个加上 COA 的 NAT 网关那一个。只够建地址栈的话，
    要到一个多小时之后的阶段一才失败。"""
    _drop_new_environment(world)
    world.addresses = world.addresses[3:]
    world.quotas["L-0263D0A3"] = 5.0  # 已用 1，余 4：正好够整套环境
    assert check("pre", "1")[0] == EXIT_OK
    world.quotas["L-0263D0A3"] = 4.0  # 余 3：够地址栈，不够整套环境
    code, failed, result = check("pre", "1")
    assert code == EXIT_FAILED and failed == ["quota.elastic_ip"]
    (item,) = [item for item in result["checks"] if item["id"] == "quota.elastic_ip"]
    assert item["actual"] == {"limit": 4, "used": 1, "left": 3}
    # 一句话里有：一共几个、谁要、哪个配额、现在就提
    for part in ("余量不少于 4", "整套环境共要 4 个", "地址栈 3 个", "Launchpad 主机", "NAT 网关 1 个", "L-0263D0A3", "现在提额"):
        assert part in item["expected"], part


def test_the_host_stack_asks_for_no_address_of_its_own(check, world) -> None:
    """主机的地址是地址栈给的：建主机之前不用再留弹性 IP 的余量，配额用满也能建。"""
    for name in ("launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3"):
        del world.stacks[name]
    for row in world.addresses[1:3]:  # 控制台和主机的地址：用它们的栈还没建
        row.pop("AssociationId", None)
        row.pop("InstanceId", None)
    world.quotas["L-0263D0A3"] = float(len(world.addresses))
    code, failed, result = check("pre", "4b")
    assert code == EXIT_OK and failed == []
    assert "quota.elastic_ip" not in {item["id"] for item in result["checks"]}
    assert ("service-quotas", "GetServiceQuota") not in [call[:2] for call in world.calls]


def test_the_buildhost_does_not_wait_for_the_addresses_stack(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-vpc")
    code, failed, result = check("pre", "2")
    # 它要的是环境的 VPC（网络那一步刚建好的栈）和里面的第一个私有子网，不是地址栈
    ids = [item["id"] for item in result["checks"]]
    assert code == EXIT_OK and failed == [] and not [item for item in ids if item.startswith("addresses.")]
    assert ids[0] == "buildhost.stack_absent_or_stable" and ids[-1] == "buildhost.private_subnet"


def test_a_rolled_back_addresses_stack_must_be_deleted_first(check, world) -> None:
    world.stacks["lpcoa-v3-addresses"]["StackStatus"] = "ROLLBACK_COMPLETE"
    assert check("pre", "1")[1] == ["addresses.stack_absent_or_stable"]


def test_addresses_must_be_what_the_variable_file_says(check, world) -> None:
    world.stacks["lpcoa-v3-addresses"]["EnableTerminationProtection"] = False
    world.stacks["lpcoa-v3-addresses"]["Outputs"][1]["OutputValue"] = "203.0.113.99"
    code, failed, result = check("post", "1")
    assert code == EXIT_FAILED
    assert failed == ["addresses.termination_protection", "addresses.outputs_match_variables"]
    assert result["checks"][2]["actual"] == {"不同的输出": ["EntryIpAddress"]}


def test_an_address_in_use_before_its_stack_exists_is_not_ours(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    code, failed, _ = check("post", "1")
    assert code == EXIT_FAILED
    assert failed == ["addresses.entry_unassociated", "addresses.console_unassociated", "addresses.host_unassociated"]
    for row in world.addresses[:3]:
        del row["AssociationId"]
    assert check("post", "1")[0] == EXIT_OK


def test_a_wrong_name_tag_or_foreign_allocation_is_caught(check, world) -> None:
    world.addresses[0]["Tags"] = [{"Key": "Name", "Value": "coa-dev-entry"}]
    assert check("post", "1")[1] == ["addresses.entry_allocation"]
    # 主机的地址同样要是地址栈的那一个：名字标签是别的栈的（比如主机栈自己分配的）就不是
    world.addresses[2]["Tags"] = [{"Key": "Name", "Value": "launchpad-cn-ops-v3"}]
    assert check("post", "1")[1] == ["addresses.entry_allocation", "addresses.host_allocation"]
    # 有一个分配 ID 不在账号里：整次读取被拒，三个都不算数
    del world.addresses[1]
    assert check("post", "1")[1] == ["addresses.entry_allocation", "addresses.console_allocation", "addresses.host_allocation"]


def test_the_hosts_address_must_be_the_one_the_addresses_stack_holds(check, world) -> None:
    """COA 阶段一带着的主机地址必须是地址栈的输出：这是第一次阶段一之前就能核对的，不用等主机建好。"""
    for phase, step in (("post", "1"), ("pre", "3"), ("pre", "4b")):
        code, failed, result = check(phase, step, SCL_LAUNCHPAD_HOST_ADDRESS="203.0.113.99")
        assert code == EXIT_FAILED and failed[:2] == ["addresses.outputs_match_variables", "addresses.host_allocation"], (phase, step)
        (item,) = [item for item in result["checks"] if item["id"] == "addresses.outputs_match_variables"]
        assert item["expected"] == "8 个输出与变量文件逐项相同" and item["actual"] == {"不同的输出": ["HostIpAddress"]}
    # 没填地址（分配 ID 填了）：变量文件本身就不成立，在读账号之前被拒
    code, _, result = check("pre", "3", SCL_LAUNCHPAD_HOST_ADDRESS=None)
    assert code == EXIT_REFUSED and any("LPCOA_HOST_EIP_ALLOCATION_ID 填了而 SCL_LAUNCHPAD_HOST_ADDRESS 没填" in p for p in result["refused"])
    # 两项都没填，而地址栈有主机的地址：照样不过
    code, failed, _ = check("pre", "3", SCL_LAUNCHPAD_HOST_ADDRESS=None, LPCOA_HOST_EIP_ALLOCATION_ID=None)
    assert code == EXIT_FAILED and "addresses.outputs_match_variables" in failed


# ---- 构建主机 ----


def test_buildhost_may_be_stopped_but_must_be_one_instance(check, world) -> None:
    world.instances[0]["State"]["Name"] = "stopped"
    assert check("post", "2")[0] == EXIT_OK
    world.instances[0]["State"]["Name"] = "running"
    world.managed[0]["PingStatus"] = "ConnectionLost"
    assert check("post", "2")[1] == ["buildhost.ssm_online"]
    world.instances.append({"InstanceId": "i-2", "State": {"Name": "running"}})
    assert "buildhost.one_instance" in check("post", "2")[1]


# ---- COA 阶段一 ----


def test_phase_one_refuses_an_identity_stack_on_another_address(check, world) -> None:
    """deploy.sh 的阶段一不做这项核对：拿错变量文件重跑，入口会被换地址。"""
    world.stacks["coa3-v3-identity"]["Outputs"][0]["OutputValue"] = "203.0.113.77"
    code, failed, _ = check("pre", "3")
    assert code == EXIT_FAILED and failed == ["coa.identity_keeps_its_address"]


def _identity_output(world: fakes.World, key: str) -> dict[str, str]:
    return next(o for o in world.stacks["coa3-v3-identity"]["Outputs"] if o["OutputKey"] == key)


def _in_days(days: float) -> str:
    """一个离现在 ``days`` 天的到期日，写法与签发函数的相同。"""
    moment = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


@pytest.mark.parametrize(
    ("deployed", "changes", "ok"),
    [
        ("1", {}, True),
        ("1", {"SCL_ENTRY_CA_GENERATION": "1"}, True),
        (None, {}, True),  # 没有这个输出的栈：就是第一代
        ("2", {"SCL_ENTRY_CA_GENERATION": "2"}, True),
        ("1", {"SCL_ENTRY_CA_GENERATION": "2", "SCL_ENTRY_CA_REPLACE_CONFIRM": "2"}, True),  # 确认过的更换
        ("1", {"SCL_ENTRY_CA_GENERATION": "2"}, False),  # 没确认的更换
        (None, {"SCL_ENTRY_CA_GENERATION": "2"}, False),
        ("2", {}, False),  # 变量文件漏了这一行：会被当成换回第一代
        ("2", {"SCL_ENTRY_CA_GENERATION": "1"}, False),
    ],
)
def test_phase_one_refuses_to_replace_the_certificate_authority_unconfirmed(check, world, deployed, changes, ok) -> None:
    """换 CA 之后每个人都要重新导入证书：变量文件要的代数与已部署的不同，就要有写着同一代的确认。"""
    row = _identity_output(world, "EntryCaGeneration")
    if deployed is None:
        world.stacks["coa3-v3-identity"]["Outputs"].remove(row)
    else:
        row["OutputValue"] = deployed
    code, failed, result = check("pre", "3", **changes)
    assert (code, failed) == ((EXIT_OK, []) if ok else (EXIT_FAILED, ["coa.identity_keeps_its_ca"]))
    (item,) = [item for item in result["checks"] if item["id"] == "coa.identity_keeps_its_ca"]
    assert item["actual"]["identity 栈现在的代数"] == (deployed or "1")
    assert item["actual"]["变量文件要的代数"] == changes.get("SCL_ENTRY_CA_GENERATION", "1")


def test_renewing_the_server_certificates_needs_no_confirmation(check) -> None:
    code, failed, _ = check("pre", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2027-11")
    assert code == EXIT_OK and failed == []


def test_phase_one_verification_reads_back_the_generations(check, world) -> None:
    """改了变量之后重做过阶段一没有：栈的两个代数与变量文件相同（没填是 1）。"""
    assert check("post", "3")[0] == EXIT_OK
    code, failed, result = check("post", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")
    assert code == EXIT_FAILED and failed == ["coa.certificate_generations_match_variables"]
    (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
    assert item["actual"] == {
        "identity 栈": {"EntryCertificateGeneration": "1", "EntryCaGeneration": "1"},
        "变量文件": {"EntryCertificateGeneration": "2", "EntryCaGeneration": "1"},
    }
    _identity_output(world, "EntryCertificateGeneration")["OutputValue"] = "2"
    assert check("post", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")[0] == EXIT_OK
    assert check("post", "3", SCL_ENTRY_CA_GENERATION="2")[1] == ["coa.certificate_generations_match_variables"]
    world.stacks["coa3-v3-identity"]["Outputs"].remove(_identity_output(world, "EntryCaGeneration"))
    assert check("post", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")[1] == ["coa.certificate_generations_match_variables"]


def test_phase_one_verification_gives_the_three_expiry_dates(check) -> None:
    """台账里的到期日从这一项抄：三个日期原样在结果里，带剩余天数。"""
    code, _, result = check("post", "3")
    assert code == EXIT_OK
    (item,) = [item for item in result["checks"] if item["id"] == "coa.certificates_not_expiring"]
    assert item["actual"]["到期日"] == {"入口的服务器证书": fakes.NOT_AFTER, "控制台的服务器证书": fakes.NOT_AFTER, "CA": fakes.CA_NOT_AFTER}
    assert item["actual"]["不够的"] == [] and all(days > 365 for days in item["actual"]["剩余天数"].values())
    assert item["expected"].endswith("重做阶段一；换 CA 见 coa/docs/cn/interfaces/entry.md 第 3 节）")


@pytest.mark.parametrize(
    ("output", "label"),
    [("EntryServerCertificateNotAfter", "入口的服务器证书"), ("LaunchpadCertificateNotAfter", "控制台的服务器证书"), ("EntryCaNotAfter", "CA")],
)
@pytest.mark.parametrize(("phase", "step"), [("pre", "3"), ("post", "3")])
def test_a_certificate_about_to_expire_stops_both_checks_of_phase_one(check, world, phase, step, output, label) -> None:
    row = _identity_output(world, output)
    row["OutputValue"] = _in_days(steps.CERTIFICATE_RENEW_DAYS + 2)
    assert check(phase, step)[0] == EXIT_OK
    for value in (_in_days(steps.CERTIFICATE_RENEW_DAYS - 2), _in_days(-1), "next year"):
        row["OutputValue"] = value
        code, failed, result = check(phase, step)
        assert code == EXIT_FAILED and failed == ["coa.certificates_not_expiring"], value
        (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
        assert item["actual"]["不够的"] == [label] and item["actual"]["到期日"][label] == value


def test_a_deploy_that_renews_a_certificate_is_not_stopped_by_its_expiry(check, world) -> None:
    """续期的那一次部署之前，证书当然快到期了：代数换了的那几张不拦，别的照拦。"""
    for output in ("EntryServerCertificateNotAfter", "LaunchpadCertificateNotAfter"):
        _identity_output(world, output)["OutputValue"] = _in_days(5)
    assert check("pre", "3")[1] == ["coa.certificates_not_expiring"]
    code, failed, result = check("pre", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")
    assert code == EXIT_OK and failed == []
    (item,) = [item for item in result["checks"] if item["id"] == "coa.certificates_not_expiring"]
    assert item["actual"]["这次部署会重签的"] == ["入口的服务器证书", "控制台的服务器证书"]
    # 重做之后代数相同了，还快到期就又拦（说明没重签成）
    _identity_output(world, "EntryCertificateGeneration")["OutputValue"] = "2"
    assert check("pre", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")[1] == ["coa.certificates_not_expiring"]
    # 换证书代数不重签 CA：CA 快到期照拦；换 CA（确认过）才不拦
    _identity_output(world, "EntryCaNotAfter")["OutputValue"] = _in_days(5)
    code, failed, result = check("pre", "3", SCL_ENTRY_CERTIFICATE_GENERATION="3")
    (item,) = [item for item in result["checks"] if item["id"] == "coa.certificates_not_expiring"]
    assert failed == ["coa.certificates_not_expiring"] and item["actual"]["不够的"] == ["CA"]
    renewal = {"SCL_ENTRY_CERTIFICATE_GENERATION": "2", "SCL_ENTRY_CA_GENERATION": "2", "SCL_ENTRY_CA_REPLACE_CONFIRM": "2"}
    assert check("pre", "3", **renewal)[0] == EXIT_OK
    # 部署之后的检查不认这个理由：那时证书应当已经是新的
    assert check("post", "3", SCL_ENTRY_CERTIFICATE_GENERATION="2")[1] == ["coa.certificates_not_expiring"]


def test_an_identity_stack_without_the_expiry_outputs_passes_before_phase_one_and_fails_after(check, world) -> None:
    """阶段一之前：没有的输出不拦（重做阶段一就有了）；阶段一之后：必须有。"""
    world.stacks["coa3-v3-identity"]["Outputs"].remove(_identity_output(world, "EntryCaNotAfter"))
    assert check("pre", "3")[0] == EXIT_OK
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.certificates_not_expiring"]
    (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
    assert item["actual"]["到期日"]["CA"] == "没有这个输出" and item["actual"]["不够的"] == ["CA"]


def test_phase_one_before_anything_exists(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    for row in world.addresses[:3]:
        del row["AssociationId"]
    code, failed, result = check("pre", "3")
    assert code == EXIT_OK and failed == []
    ids = {c["id"] for c in result["checks"]}
    assert {"secret.llm_gateway_key", "cdk.bootstrap_stack"} <= ids
    # 数据服务不建 VPC：NAT 的地址的配额是网络那一步查的；网络栈还不在，没有东西可以和变量对（test_preflight_network.py）
    assert not {"quota.elastic_ip", "coa.network_stack_matches_variables"} & ids


def test_phase_one_sees_a_stuck_stack(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    for row in world.addresses[:3]:
        del row["AssociationId"]
    world.stacks["coa3-v3-network"] = {"StackName": "coa3-v3-network", "StackStatus": "DELETE_FAILED", "Outputs": []}
    code, failed, _ = check("pre", "3")
    assert code == EXIT_FAILED and failed == ["coa.stacks_stable"]
    del world.stacks["coa3-v3-network"]
    assert check("pre", "3")[1] == []


def test_phase_one_verification(check, world) -> None:
    world.stacks["coa3-v3-identity"]["Outputs"][-1]["OutputValue"] = "https://203.0.113.77:8443/idp/realms/platform"
    world.ecs["coa3-v3-idp-cluster"] = (1, 0)
    del world.secrets["coa3-v3-entry/launchpad-tls"]
    code, failed, _ = check("post", "3")
    assert code == EXIT_FAILED
    assert failed == ["coa.issuer_on_entry_address", "coa.idp_service_running", "coa.launchpad_tls_secret"]


@pytest.mark.parametrize("realm", ["coa", "lab", "master", "platform2", "platform/"])
def test_phase_one_verification_pins_the_realm(check, world, realm) -> None:
    """realm 是定死的 platform：部署出来的签发者是别的 realm 的，就不往下做。"""
    issuer = next(o for o in world.stacks["coa3-v3-identity"]["Outputs"] if o["OutputKey"] == "IssuerUrl")
    assert issuer["OutputValue"].endswith("/idp/realms/platform")
    issuer["OutputValue"] = issuer["OutputValue"].replace("/idp/realms/platform", f"/idp/realms/{realm}")
    code, failed, _ = check("post", "3")
    assert code == EXIT_FAILED
    assert failed == ["coa.issuer_on_entry_address"]


@pytest.mark.parametrize("deployed", ["coa3-v3-idp-init", "coa3-v3-idp-directory-2", None])
def test_phase_one_verification_pins_the_read_only_function(check, world, deployed) -> None:
    """4b 的配置用变量里的函数名；栈输出的不是它（或者栈没有这个输出），就不往下做。"""
    outputs = world.stacks["coa3-v3-identity"]["Outputs"]
    row = next(o for o in outputs if o["OutputKey"] == "DirectoryFunctionName")
    if deployed is None:
        outputs.remove(row)
    else:
        row["OutputValue"] = deployed
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED
    assert failed == ["coa.identity_outputs_match_variables"]
    assert result["checks"][[c["id"] for c in result["checks"]].index(failed[0])]["actual"] == {
        "不同的输出": ["DirectoryFunctionName"]
    }


def test_the_realm_is_not_a_variable() -> None:
    """变量清单里没有 realm；文件里写着的 SCL_IDP_REALM 会被当作不认识的名字报出来。"""
    assert "SCL_IDP_REALM" not in envfile.BY_NAME and "SCL_IDP_REALM_DISPLAY_NAME" not in envfile.BY_NAME
    leftover = {**fakes.good_values(), "SCL_IDP_REALM": "lab"}
    assert envfile.unknown_names(leftover) == ["SCL_IDP_REALM"]
    assert steps.IDP_REALM == "platform"


def test_phase_one_verification_stops_at_unfinished_stacks(check, world) -> None:
    world.stacks["coa3-v3-identity"]["StackStatus"] = "CREATE_IN_PROGRESS"
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.phase1_stacks_ready"]
    assert result["checks"][0]["actual"] == {"不是的": {"identity": "CREATE_IN_PROGRESS"}}
    assert not [method for _, method, _ in world.calls if method == "describe_db_instances"]  # 没建完的数据库不去读


# ---- 删除保护（部署之后由 cn_data_protection.py --enable 打开，这里只读回）----


def _protection(result: dict) -> dict:
    (item,) = [item for item in result["checks"] if item["id"] == "coa.data_deletion_protection"]
    return item


def _data_reads(world: fakes.World) -> list[tuple[str, str]]:
    """读了哪些表和数据库的设置：（方法，名字）。"""
    names = ("TableName", "DBClusterIdentifier", "DBInstanceIdentifier")
    return [
        (method, next(params[name] for name in names if name in params))
        for _, method, params in world.calls
        if method in ("describe_table", "describe_db_clusters", "describe_db_instances")
    ]


def test_phase_one_needs_the_identity_database_protected(check, world) -> None:
    """模板里没有删除保护：阶段一建成之后那一步没做，数据库就还能被直接删掉。"""
    world.unprotected.add("coa3-v3-idp")
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"] == {"查了": 1, "没开的": {"identity: 身份源数据库 coa3-v3-idp": "没开"}, "没找到的种类": []}
    world.unprotected.clear()
    code, failed, result = check("post", "3")
    assert code == EXIT_OK and _protection(result)["ok"]


def test_phase_one_reads_the_identity_stack_only(check, world) -> None:
    """阶段一只有 identity 栈有数据库：别的栈此时还不存在，也不该去查。"""
    world.unprotected.update({"coa3-v3-neptune", "coa3-v3-roles"})
    assert check("post", "3")[0] == EXIT_OK
    listed = [params["StackName"] for _, method, params in world.calls if method == "list_stack_resources"]
    assert listed == ["coa3-v3-identity"]
    assert _data_reads(world) == [("describe_db_instances", "coa3-v3-idp")]


def test_a_database_that_cannot_be_found_is_not_counted_as_protected(check, world) -> None:
    world.databases.clear()  # 栈里有它，账号里没有
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"]["没开的"] == {"identity: 身份源数据库 coa3-v3-idp": "不存在"}
    world.stack_resources["coa3-v3-identity"] = world.stack_resources["coa3-v3-identity"][:1]  # 栈里根本没有数据库
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"] == {"查了": 0, "没开的": {}, "没找到的种类": ["身份源数据库"]}


def test_phase_two_needs_every_table_and_database_protected(check, world) -> None:
    world.unprotected.update({"coa3-v3-neptune", "coa3-v3-namespaces"})
    code, failed, result = check("post", "4a")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    wanted = sum(len(rows) for rows in fakes.COA_DATA_RESOURCES.values())
    assert _protection(result)["actual"] == {
        "查了": wanted,
        "没开的": {"storage: 图数据库集群 coa3-v3-neptune": "没开", "namespace: 表 coa3-v3-namespaces": "没开"},
        "没找到的种类": [],
    }
    # 每张表、集群、实例各读一次；不带数据的资源和别的环境的栈都没有去读
    assert sorted(name for _, name in _data_reads(world)) == sorted(row[2] for rows in fakes.COA_DATA_RESOURCES.values() for row in rows)
    listed = [params["StackName"] for _, method, params in world.calls if method == "list_stack_resources"]
    assert listed == [f"coa3-v3-{name}" for name in fakes.COA_DATA_RESOURCES]
    world.unprotected.clear()
    assert check("post", "4a")[0] == EXIT_OK


def test_phase_two_before_the_service_identity_has_no_rate_table(check, world) -> None:
    """mcp 栈的计数表配了服务身份才有（5c）：4a 时没有它不算缺。删掉了的资源也不算。"""
    world.stack_resources["coa3-v3-mcp"] = world.stack_resources["coa3-v3-mcp"][:1]
    world.stack_resources["coa3-v3-serve"].append(
        {"LogicalResourceId": "Old", "ResourceType": "AWS::DynamoDB::Table", "PhysicalResourceId": "coa3-v3-gone", "ResourceStatus": "DELETE_COMPLETE"}
    )
    code, _, result = check("post", "4a")
    assert code == EXIT_OK
    assert _protection(result)["actual"]["查了"] == sum(len(rows) for rows in fakes.COA_DATA_RESOURCES.values()) - 1


def test_phase_two_without_a_graph_database_is_not_called_protected(check, world) -> None:
    world.stack_resources["coa3-v3-storage"] = [row for row in world.stack_resources["coa3-v3-storage"] if "Neptune" not in row["ResourceType"]]
    code, failed, result = check("post", "4a")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"]["没找到的种类"] == ["图数据库集群"]


@pytest.mark.parametrize("step", ["3", "4a", "5c"])
def test_an_ephemeral_deployment_is_not_asked_for_deletion_protection(check, world, step: str) -> None:
    """声明为 ephemeral 的部署在模板里显式写着“关”：不查，也不算通过，记在 skipped 里。"""
    world.unprotected.update({"coa3-v3-idp", "coa3-v3-neptune"})
    code, failed, result = check("post", step, SCL_DATA_RETENTION="ephemeral")
    assert code == EXIT_OK and failed == []
    assert [item["id"] for item in result["skipped"]] == ["coa.data_deletion_protection", "coa.data_stacks_protected"]
    assert not [item for item in result["checks"] if item["id"] in ("coa.data_deletion_protection", "coa.data_stacks_protected")]
    assert not [method for _, method, _ in world.calls if method == "list_stack_resources"]
    # 5c 本来就读计数表是不是 ACTIVE；除此之外没有为删除保护读任何表或数据库
    assert _data_reads(world) == ([("describe_table", "coa3-v3-mcp-service-calls")] if step == "5c" else [])


@pytest.mark.parametrize(
    ("step", "stacks"), [("3", ["identity"]), ("4a", list(fakes.COA_DATA_RESOURCES)), ("5c", list(fakes.COA_DATA_RESOURCES))]
)
def test_the_plan_names_the_stacks_whose_resources_will_be_listed(invoke, env_file, step: str, stacks: list[str]) -> None:
    _, result, _ = invoke("post", step, "--env-file", env_file())
    listed = [call for call in result["calls"] if call.startswith("cloudformation:ListStackResources")]
    assert listed == [f'cloudformation:ListStackResources {{"StackName": "coa3-v3-{name}"}}' for name in stacks]
    assert any("rds:DescribeDBInstances" in note for note in result["follow_up_calls"])


def test_the_deletion_protection_check_changes_nothing_and_shows_no_database_detail(check, world, invoke) -> None:
    world.unprotected.add("coa3-v3-idp")
    check("post", "4a")
    assert all(method.startswith(("describe_", "list_", "get_")) for _, method, _ in world.calls)
    assert "idpadmin" not in invoke.raw  # 数据库的应答里有主用户名：不进输出


# ---- COA 阶段二 ----


def test_phase_two_needs_the_config_and_an_idle_frozen_sources_stack(check, world) -> None:
    world.parameters = [row for row in world.parameters if row["Name"] != "/coa3/config"]
    world.stacks["coa-dev-sources"]["StackStatus"] = "UPDATE_IN_PROGRESS"
    code, failed, result = check("pre", "4a")
    assert code == EXIT_FAILED and failed == ["coa.config_parameter_exists", "frozen.sources_stack_idle"]
    said = {item["id"]: item["expected"] for item in result["checks"]}
    assert said["frozen.sources_stack_idle"] == "默认部署的 coa-dev-sources 没有在部署（两边不同时写 Lake Formation 设置）"


def test_what_a_step_tells_a_person() -> None:
    """步骤表里给人看的话：标题、交给哪个工具、做之前和做之后要人确认的事。"""
    by_id = {step.id: step for step in steps.STEPS}
    assert by_id["p"].title == "部署之前的准备（P1 到 P6）"
    assert by_id["p"].manual_pre == ("环境所有者已同意开始部署：从这里起会创建计费资源",)
    assert "P4：账户的部署前快照已存（snapshot）" in by_id["p"].manual_post
    assert "P6：spaCy 模型、Ontop 压缩包和 PyTorch 的 CPU 轮子已在这套环境自己的桶里" in by_id["p"].manual_post
    assert by_id["4a"].manual_post[0] == "这套环境自己的测试数据和 JDBC 测试库已建"
    assert "再拍一次账户快照并比对（snapshot、compare）" in by_id["4b"].manual_post
    assert by_id["5m"].delegated == "coa-wiring register-catalog；挂到测试 Agent 上两种 Harness 各问一遍"
    assert by_id["5a"].title == "在 COA 里准备要开放的数据"


# ---- 终止保护（写在栈定义里，由部署自己设；这里只核对）----


def _termination(result: dict) -> dict:
    (item,) = [item for item in result["checks"] if item["id"] == "coa.data_stacks_protected"]
    return item


def test_phase_one_needs_the_identity_stack_protected_against_deletion(check, world) -> None:
    """栈定义里不写终止保护的话，阶段一重做一次就把人手工打开的保护改回关。"""
    world.stacks["coa3-v3-identity"]["EnableTerminationProtection"] = False
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.data_stacks_protected"]
    assert _termination(result)["actual"] == {"没开的": ["identity"]}
    world.stacks["coa3-v3-identity"]["EnableTerminationProtection"] = True
    code, _, result = check("post", "3")
    assert code == EXIT_OK and _termination(result)["ok"]


def test_phase_one_looks_at_the_one_data_stack_it_creates(check, world) -> None:
    """阶段一只建 network、eni-warm、identity：别的带数据的栈此时还不存在，不该算缺。"""
    for name in ("storage", "authnz", "namespace", "sources", "serve", "metric-service", "ontology"):
        del world.stacks[f"coa3-v3-{name}"]
    code, failed, result = check("post", "3")
    assert code == EXIT_OK and failed == []
    assert _termination(result)["actual"] == {"没开的": []}


@pytest.mark.parametrize("step", ["4a", "5c"])
def test_every_phase_two_leaves_the_eight_data_stacks_protected(check, world, step: str) -> None:
    """5c 是又一次完整的阶段二：同样要读回八个栈。"""
    world.stacks["coa3-v3-identity"]["EnableTerminationProtection"] = False
    world.stacks["coa3-v3-ontology"]["EnableTerminationProtection"] = False
    code, failed, result = check("post", step)
    assert code == EXIT_FAILED and failed == ["coa.data_stacks_protected"]
    assert _termination(result)["actual"] == {"没开的": ["identity", "ontology"]}
    assert _termination(result)["expected"].startswith("8 个带数据的栈")


def test_stacks_without_a_table_or_database_are_not_expected_to_be_protected(check, world) -> None:
    for name in fakes.COA_STACKS:
        assert world.stacks[f"coa3-v3-{name}"]["EnableTerminationProtection"] is (name in fakes.COA_PROTECTED)
    for step in ("3", "4a", "5c"):
        assert check("post", step)[0] == EXIT_OK


@pytest.mark.parametrize("step", ["3", "4a", "5c"])
def test_a_failed_first_creation_that_is_protected_must_be_unprotected_by_a_person(check, world, step: str) -> None:
    """带数据的栈一创建就带着终止保护；首次创建失败后 CDK 要先删掉它，开着保护删不掉。"""
    world.stacks["coa3-v3-storage"]["StackStatus"] = "ROLLBACK_COMPLETE"
    code, failed, result = check("pre", step)
    assert code == EXIT_FAILED and "coa.failed_stacks_deletable" in failed
    (item,) = [item for item in result["checks"] if item["id"] == "coa.failed_stacks_deletable"]
    assert item["actual"] == ["coa3-v3-storage"]
    world.stacks["coa3-v3-storage"]["EnableTerminationProtection"] = False  # 人关掉之后
    _, failed, _ = check("pre", step)
    assert "coa.failed_stacks_deletable" not in failed
    # 没带数据的栈本来就没有保护；别的环境的栈不看
    world.stacks["coa3-v3-web"]["StackStatus"] = "ROLLBACK_COMPLETE"
    world.stacks["coa-dev-sources"].update(StackStatus="ROLLBACK_COMPLETE", EnableTerminationProtection=True)
    assert "coa.failed_stacks_deletable" not in check("pre", step)[1]


def test_phase_two_verification(check, world) -> None:
    world.stacks["coa3-v3-storage"]["EnableTerminationProtection"] = False
    world.runtimes[4]["status"] = "CREATE_FAILED"
    code, failed, result = check("post", "4a")
    assert code == EXIT_FAILED and failed == ["coa.runtimes_ready", "coa.data_stacks_protected"]
    (termination,) = [item for item in result["checks"] if item["id"] == "coa.data_stacks_protected"]
    assert termination["actual"] == {"没开的": ["storage"]}
    del world.stacks["coa3-v3-web"]
    assert check("post", "4a")[1][0] == "coa.all_stacks_ready"


# ---- Launchpad ----


def test_launchpad_verification_compares_the_gateway_role_with_the_variable(check, world) -> None:
    other = fakes.GATEWAY_ROLE.replace("-v3", "-x9-v3")
    world.stacks["launchpad-base-v3"]["Outputs"][0]["OutputValue"] = other
    world.gateways["launchpad-gw-v3"]["roleArn"] = other
    code, failed, _ = check("post", "4b")
    assert code == EXIT_FAILED
    assert failed == ["gateway.role_matches_variable", "launchpad.gateway_role_output_matches_variable"]


LAUNCHPAD_STACKS = ["launchpad-cn-host-state-v3", "launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3", "launchpad-base-v3", "launchpad-memory-domain-v3", "launchpad-memory-v3"]


@pytest.mark.parametrize("name", LAUNCHPAD_STACKS)
@pytest.mark.parametrize("status,ok", [("UPDATE_ROLLBACK_COMPLETE", True), ("UPDATE_ROLLBACK_FAILED", False), ("UPDATE_ROLLBACK_IN_PROGRESS", False), ("ROLLBACK_COMPLETE", False)])
def test_a_rolled_back_update_of_a_launchpad_stack_does_not_fail_the_check_for_good(check, world, name, status, ok) -> None:
    """主机栈一次更新失败并回滚之后停在 UPDATE_ROLLBACK_COMPLETE：``post 4b`` 不能从此不过。
    这个状态的栈是那次更新之前的样子，可以继续更新；没有回滚完的、建栈失败留下的仍然不过。"""
    assert name in world.stacks
    world.stacks[name]["StackStatus"] = status
    code, failed, result = check("post", "4b")
    (item,) = [item for item in result["checks"] if item["id"] == "launchpad.stacks_ready"]
    if ok:
        assert code == EXIT_OK and failed == [] and item["actual"]["不是的"] == {}
        # 通过，但说得出哪个栈回滚过
        assert [value for key, value in item["actual"].items() if key.startswith("上一次更新失败并已回滚的")] == [[name]]
    else:
        assert "launchpad.stacks_ready" in failed and item["actual"]["不是的"] == {name: status}


def test_launchpad_verification_without_a_gateway_or_role(check, world) -> None:
    del world.gateways["launchpad-gw-v3"]
    world.roles.clear()
    del world.addresses[1]["AssociationId"]
    code, failed, _ = check("post", "4b")
    assert code == EXIT_FAILED
    assert failed == ["gateway.exists_once", "gateway_role.exists", "launchpad.console_address_in_use"]


HOST_ADDRESS_CHECKS = [("4b", "launchpad.host_address_recorded"), ("5c", "coa.launchpad_host_address_carried")]


@pytest.mark.parametrize("step,check_id", HOST_ADDRESS_CHECKS)
def test_the_host_address_variable_is_the_host_stacks_own_output(check, step, check_id) -> None:
    """主机确实用上了 COA 被告知的那个地址：变量与主机栈的输出不同，COA 入口就把控制台主机当普通来源，而且哪里都不报错。"""
    phase = "post" if step == "4b" else "pre"
    assert check(phase, step)[0] == EXIT_OK
    code, failed, result = check(phase, step, SCL_LAUNCHPAD_HOST_ADDRESS="203.0.113.99")
    # 5c 之前还要求 COA 已经用上它；变量不对时这一项也过不了
    assert code == EXIT_FAILED and failed == [check_id] + ([f"{check_id}_applied"] if step == "5c" else [])
    (item,) = [item for item in result["checks"] if item["id"] == check_id]
    assert item["actual"] == {"主机栈的输出 PublicIp": fakes.HOST_IP, "SCL_LAUNCHPAD_HOST_ADDRESS": "203.0.113.99"}


def test_phase_one_verification_needs_the_host_address_from_the_first_deployment(check, world) -> None:
    """地址栈给了主机的地址，第一次阶段一就要带着它：没带，入口不认控制台主机，数据页面全部 401。"""
    assert check("post", "3")[0] == EXIT_OK
    identity = world.stacks["coa3-v3-identity"]["Outputs"]
    (row,) = [item for item in identity if item["OutputKey"] == "LaunchpadCertificateAddresses"]
    row["OutputValue"] = fakes.CONSOLE_IP
    code, failed, result = check("post", "3")
    assert code == EXIT_FAILED and failed == ["coa.launchpad_host_address_applied"]
    (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
    assert item["actual"] == fakes.CONSOLE_IP


def test_the_next_coa_deployment_must_still_carry_the_host_address(check, world) -> None:
    """变量填对了，但 identity 栈签证书的地址里只有控制台地址：最近一次阶段一没带主机的地址。"""
    identity = world.stacks["coa3-v3-identity"]["Outputs"]
    (row,) = [item for item in identity if item["OutputKey"] == "LaunchpadCertificateAddresses"]
    row["OutputValue"] = fakes.CONSOLE_IP
    code, failed, result = check("pre", "5c")
    assert code == EXIT_FAILED and failed == ["coa.launchpad_host_address_carried_applied"]
    (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
    assert item["actual"] == fakes.CONSOLE_IP
    identity.remove(row)  # 没有这个输出的 identity 栈
    assert check("pre", "5c")[1] == ["coa.launchpad_host_address_carried_applied"]


def test_a_host_stack_without_the_output_is_not_taken_for_a_match(check, world) -> None:
    host = world.stacks["launchpad-cn-ec2-v3"]
    host["Outputs"] = [item for item in host["Outputs"] if item["OutputKey"] != "PublicIp"]
    code, failed, _ = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.host_address_recorded"]


@pytest.mark.parametrize(
    ("change", "holder"),
    [
        ({"InstanceId": "i-0ffffeeeeddddcccc"}, "i-0ffffeeeeddddcccc"),  # 别的实例拿着
        ({"InstanceId": None, "AssociationId": None}, "没有关联"),  # 主机栈建好了，地址却没关联上
        ({"InstanceId": None, "NetworkInterfaceId": "eni-0123456789abcdef0"}, "没有关联"),  # 挂在一个网卡上，不是实例
    ],
)
def test_the_address_handed_to_the_host_must_be_on_the_hosts_instance(check, world, change, holder) -> None:
    row = next(row for row in world.addresses if row["AllocationId"] == fakes.HOST_ALLOCATION)
    for key, value in change.items():
        row.pop(key, None) if value is None else row.update({key: value})
    code, failed, result = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.host_address_in_use"]
    (item,) = [item for item in result["checks"] if item["id"] == failed[0]]
    assert item["actual"] == {"关联的实例": holder, "主机栈的实例": fakes.HOST_INSTANCE}


# ---- 没有主机地址的地址栈：只有两个地址；主机的地址是主机栈自己的 ----
# 每一条核对它都照常通过，变量文件不用改：没有 LPCOA_HOST_EIP_ALLOCATION_ID，
# SCL_LAUNCHPAD_HOST_ADDRESS 是主机建好之后从主机栈的输出 PublicIp 抄回来的。

NO_HOST_ALLOCATION = {"LPCOA_HOST_EIP_ALLOCATION_ID": None}
EVERY_CHECK = [(phase, step.id) for step in steps.STEPS for phase in ("pre", "post") if getattr(step, phase) is not None]


@pytest.mark.parametrize(("phase", "step"), EVERY_CHECK)
def test_every_check_passes_for_an_addresses_stack_without_the_hosts_address(check, world, phase, step) -> None:
    world.without_the_hosts_address()
    code, failed, result = check(phase, step, **NO_HOST_ALLOCATION)
    assert code == EXIT_OK and failed == [], (phase, step, failed)
    by_id = {item["id"]: item for item in result["checks"]}
    if "addresses.outputs_match_variables" in by_id:
        assert by_id["addresses.outputs_match_variables"]["expected"] == "6 个输出与变量文件逐项相同"
        assert by_id["addresses.host_allocation_empty"]["ok"] is True
        assert not [check_id for check_id in by_id if check_id.startswith("addresses.host_") and check_id != "addresses.host_allocation_empty"]
    # 主机的地址不在地址栈里：不会去按分配 ID 读它
    assert "launchpad.host_address_in_use" not in by_id
    assert fakes.HOST_ALLOCATION not in json.dumps([call[2] for call in world.calls])


@pytest.mark.parametrize("status,ok", [("UPDATE_COMPLETE", True), ("UPDATE_ROLLBACK_COMPLETE", True), ("UPDATE_ROLLBACK_FAILED", False), ("UPDATE_IN_PROGRESS", False)])
def test_a_rolled_back_addition_of_the_host_address_leaves_a_stack_the_checks_accept(check, world, status, ok) -> None:
    """``addresses.py add-host-address`` 失败回滚后栈是 UPDATE_ROLLBACK_COMPLETE：和原来一样，不该从此每一步都过不了。"""
    world.without_the_hosts_address().stacks["lpcoa-v3-addresses"]["StackStatus"] = status
    code, failed, _ = check("pre", "3", **NO_HOST_ALLOCATION)
    assert (code == EXIT_OK and failed == []) if ok else failed == ["addresses.stack_ready"]


def test_such_an_environment_names_no_allocation_for_the_host(check, world) -> None:
    """地址栈没有主机的地址，变量里却填了分配 ID：它指的不是这个环境的地址栈给的东西。"""
    world.without_the_hosts_address()
    code, failed, result = check("post", "1")
    assert code == EXIT_FAILED and "addresses.host_allocation_empty" in failed
    (item,) = [item for item in result["checks"] if item["id"] == "addresses.host_allocation_empty"]
    assert item["actual"] == fakes.HOST_ALLOCATION
    assert item["expected"] == "lpcoa-v3-addresses 没有主机的地址（主机栈自己持有地址）：LPCOA_HOST_EIP_ALLOCATION_ID 应当是空的"


@pytest.mark.parametrize("step,check_id", HOST_ADDRESS_CHECKS)
@pytest.mark.parametrize("recorded", [None, "203.0.113.99"])
def test_an_addresses_stack_without_the_hosts_address_still_needs_the_address_copied_back_from_the_host_stack(check, world, step, check_id, recorded) -> None:
    """那种环境"主机建好之后必做的一步"照旧查：没填、填成别的地址，COA 入口就把控制台主机当普通来源。"""
    world.without_the_hosts_address()
    phase = "post" if step == "4b" else "pre"
    code, failed, result = check(phase, step, SCL_LAUNCHPAD_HOST_ADDRESS=recorded, **NO_HOST_ALLOCATION)
    assert code == EXIT_FAILED and failed == [check_id] + ([f"{check_id}_applied"] if step == "5c" else [])
    (item,) = [item for item in result["checks"] if item["id"] == check_id]
    assert item["actual"] == {"主机栈的输出 PublicIp": fakes.HOST_IP, "SCL_LAUNCHPAD_HOST_ADDRESS": recorded or "没填"}


def test_an_addresses_stack_without_the_hosts_address_is_not_asked_for_it_before_the_host_exists(check, world) -> None:
    """那种环境的第一次阶段一不带主机的地址（主机还没建）：post 3 不查它；主机建好、重做阶段一之后才查。"""
    world.without_the_hosts_address()
    identity = world.stacks["coa3-v3-identity"]["Outputs"]
    (row,) = [item for item in identity if item["OutputKey"] == "LaunchpadCertificateAddresses"]
    row["OutputValue"] = fakes.CONSOLE_IP
    code, failed, result = check("post", "3", SCL_LAUNCHPAD_HOST_ADDRESS=None, **NO_HOST_ALLOCATION)
    assert code == EXIT_OK and "coa.launchpad_host_address_applied" not in {item["id"] for item in result["checks"]}
    assert check("post", "3", **NO_HOST_ALLOCATION)[1] == ["coa.launchpad_host_address_applied"]


# ---- Launchpad 主机上的状态：数据卷、终止保护 ----

HOST_STATE_CHECKS = [
    "launchpad.host_stacks_protected", "launchpad.data_volume_is_the_state_stacks", "launchpad.data_volume",
    "launchpad.instance_protected",
]  # fmt: skip


def _item(result: dict, check_id: str) -> dict:
    (item,) = [item for item in result["checks"] if item["id"] == check_id]
    return item


def test_launchpad_verification_reads_the_host_state_back(check, world) -> None:
    code, failed, result = check("post", "4b")
    assert code == EXIT_OK and failed == []
    assert [item["id"] for item in result["checks"] if item["id"] in HOST_STATE_CHECKS] == HOST_STATE_CHECKS
    assert _item(result, "launchpad.data_volume")["actual"] == {
        "存在": True, "加密": True, "主机实例": fakes.HOST_INSTANCE, "挂在": [fakes.HOST_INSTANCE], "随实例删除": [False],
    }  # fmt: skip
    # 只读了状态栈说的那块卷，和主机实例的终止保护这一项；台账没有备份，没有桶可读
    asked = {(service, method): params for service, method, params in world.calls}
    assert asked[("ec2", "describe_volumes")] == {"VolumeIds": [fakes.DATA_VOLUME]}
    assert asked[("ec2", "describe_instance_attribute")] == {"InstanceId": fakes.HOST_INSTANCE, "Attribute": "disableApiTermination"}
    assert not [method for (service, method) in asked if service == "s3"]


@pytest.mark.parametrize(
    "stack,expected",
    [("launchpad-cn-ec2-v3", ["launchpad-cn-ec2-v3"]), ("launchpad-cn-host-state-v3", ["launchpad-cn-host-state-v3"])],
)
def test_termination_protection_of_either_host_stack_being_off_is_caught(check, world, stack, expected) -> None:
    world.stacks[stack]["EnableTerminationProtection"] = False
    code, failed, result = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.host_stacks_protected"]
    assert _item(result, failed[0])["actual"] == {"没开的": expected}


def test_an_unprotected_instance_is_caught(check, world) -> None:
    world.protected_instances.clear()
    code, failed, result = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.instance_protected"]
    assert _item(result, failed[0])["actual"] == "没开"


@pytest.mark.parametrize(
    "change",
    [
        lambda volume: volume.update(Encrypted=False),
        lambda volume: volume.update(Attachments=[]),
        lambda volume: volume["Attachments"][0].update(InstanceId="i-0someoneelse00000"),
        lambda volume: volume["Attachments"][0].update(State="detaching"),
        lambda volume: volume["Attachments"][0].update(DeleteOnTermination=True),
    ],
    ids=["没加密", "没挂上", "挂在别的实例上", "正在卸下", "随实例删除"],
)
def test_a_data_volume_that_would_not_keep_the_ledger_is_caught(check, world, change) -> None:
    change(world.volumes[fakes.DATA_VOLUME])
    code, failed, _ = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.data_volume"]


def test_a_missing_volume_or_a_host_on_another_volume_is_caught(check, world) -> None:
    world.volumes.clear()
    code, failed, result = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.data_volume"]
    assert _item(result, "launchpad.data_volume")["actual"]["存在"] is False
    # 主机栈另用了一块卷：状态栈那块就算好好的，台账也不在它上面
    world.__init__()
    host = world.stacks["launchpad-cn-ec2-v3"]
    next(item for item in host["Outputs"] if item["OutputKey"] == "DataVolumeId")["OutputValue"] = "vol-0ffffffffffffffff"
    assert check("post", "4b")[1] == ["launchpad.data_volume_is_the_state_stacks"]


def test_before_the_host_exists_the_state_stack_is_only_checked_for_being_stable(check, world) -> None:
    for name in ("launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3", "launchpad-cn-host-state-v3"):
        del world.stacks[name]
    _, failed, result = check("pre", "4b")
    assert "launchpad.stack_stable.launchpad-cn-host-state-v3" not in failed
    assert _item(result, "launchpad.stack_stable.launchpad-cn-host-state-v3")["actual"] == "不存在"
    assert not [call for call in world.calls if call[1] in ("describe_volumes", "describe_instance_attribute")]


def test_launchpad_never_reads_the_frozen_gateway(check, world) -> None:
    check("post", "4b")
    asked = [params["gatewayIdentifier"] for _, method, params in world.calls if method == "get_gateway"]
    assert asked == ["launchpad-gw-v3-bbbbbbbbbb"]


# ---- 接入 ----


def test_service_identity_deployment_is_verified(check, world) -> None:
    world.stacks["coa3-v3-mcp"]["Outputs"][0]["OutputValue"] = fakes.RUNTIME_ARN.replace("AbCdEf1234", "ZzZzZz9999")
    world.alarms = world.alarms[1:]
    world.tables.clear()
    code, failed, _ = check("post", "5c")
    assert code == EXIT_FAILED
    # 表都读不到了：计数表不是 ACTIVE，删除保护那一项也读不到任何一张表
    assert failed == [
        "service_runtime.stack_output_matches_variable", "service_identity.rate_table", "service_identity.alarms",
        "coa.data_deletion_protection",
    ]  # fmt: skip


SERVICE_PATH = "/coa3/mcp/service/launchpad/"


def test_the_parameters_of_a_service_identity_that_seals_the_user_token_pass(check, world) -> None:
    """1.0.11 的 mcp 栈给带 userTokenKeyAlias 的服务身份多写一个 user-token-key-arn：四个参数，post 5c 照样过。"""
    code, failed, result = check("post", "5c")
    assert (code, failed) == (EXIT_OK, [])
    assert _item(result, "service_identity.parameters")["actual"] == ["caller-role-arn", "principal", "runtime-arn", "user-token-key-arn"]


@pytest.mark.parametrize(
    ("change", "actual"),
    [
        ("drop", {"缺的": ["user-token-key-arn"], "不认识的": []}),
        ("add", {"缺的": [], "不认识的": ["reader-arn"]}),
        ("both", {"缺的": ["user-token-key-arn"], "不认识的": ["reader-arn"]}),
    ],
)
def test_the_service_identity_parameters_are_checked_by_name(check, world, change, actual) -> None:
    """少了该有的、多出不认识的，各自点名；个数对上不算数（少一个、多一个仍是四个）。"""
    if change in ("drop", "both"):
        world.parameters = [row for row in world.parameters if not row["Name"].endswith("/user-token-key-arn")]
    if change in ("add", "both"):
        world.parameters.append({"Name": f"{SERVICE_PATH}reader-arn", "Type": "String", "Version": 1, "LastModifiedDate": fakes.WHEN})
    code, failed, result = check("post", "5c")
    assert code == EXIT_FAILED and failed == ["service_identity.parameters"]
    assert _item(result, "service_identity.parameters")["actual"] == actual


def _post_5c_parameters(world: fakes.World, values: dict[str, str]) -> dict:
    """不经命令行跑 post 5c（命令行的静态检查在 1.0.11 起要求这两项，走不到这里）：只看参数这一项。"""
    run = steps.Run(
        reader=aws.Reader(region=fakes.REGION, clients=world.clients_for(profile=None, region=fakes.REGION), redactor=aws.Redactor()),
        names=guard.Names(values),
    )
    steps.post_identity_deploy(run)
    (item,) = [item for item in run.checks if item["id"] == "service_identity.parameters"]
    return item


def test_a_service_identity_without_the_sealing_keys_has_three_parameters(world) -> None:
    """服务身份里没有 userTokenSealerRoleArn、userTokenKeyAlias：mcp 栈不建钥，也不写 user-token-key-arn。"""
    values = fakes.good_values()
    (identity,) = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    plain = {key: value for key, value in identity.items() if key not in ("userTokenSealerRoleArn", "userTokenKeyAlias")}
    values["SCL_MCP_SERVICE_IDENTITIES"] = json.dumps([plain])
    item = _post_5c_parameters(world, values)
    assert not item["ok"] and item["actual"] == {"缺的": [], "不认识的": ["user-token-key-arn"]}
    world.parameters = [row for row in world.parameters if not row["Name"].endswith("/user-token-key-arn")]
    item = _post_5c_parameters(world, values)
    assert item["ok"] and item["actual"] == ["caller-role-arn", "principal", "runtime-arn"]


def test_the_rate_table_created_with_the_service_identity_must_be_protected(check, world) -> None:
    """5c 再跑一次阶段二，mcp 栈新建计数表：部署之后的那一步没重跑，它就还能被直接删掉。"""
    world.unprotected.add("coa3-v3-mcp-service-calls")
    code, failed, result = check("post", "5c")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"] == {
        "查了": sum(len(rows) for rows in fakes.COA_DATA_RESOURCES.values()),
        "没开的": {"mcp: 表 coa3-v3-mcp-service-calls": "没开"},
        "没找到的种类": [],
    }
    world.unprotected.clear()
    code, _, result = check("post", "5c")
    assert code == EXIT_OK and _protection(result)["ok"]


def test_a_table_replaced_by_the_second_phase_two_is_caught_too(check, world) -> None:
    """5c 是完整的阶段二：别的栈里被替换出来的新表同样没有保护。"""
    world.unprotected.add("coa3-v3-sources")
    code, failed, result = check("post", "5c")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"]["没开的"] == {"sources: 表 coa3-v3-sources": "没开"}


def test_the_rate_table_must_be_among_the_resources_that_were_read(check, world) -> None:
    """计数表在账号里、是 ACTIVE，但不在 mcp 栈的资源清单里：没有人读过它的设置，不算开着。"""
    world.stack_resources["coa3-v3-mcp"] = world.stack_resources["coa3-v3-mcp"][:1]
    code, failed, result = check("post", "5c")
    assert code == EXIT_FAILED and failed == ["coa.data_deletion_protection"]
    assert _protection(result)["actual"]["没开的"] == {"coa3-v3-mcp-service-calls": "不在这些栈的资源清单里"}


def test_the_service_identity_step_does_not_read_tables_of_unfinished_stacks(check, world) -> None:
    world.stacks["coa3-v3-mcp"]["StackStatus"] = "UPDATE_IN_PROGRESS"
    code, failed, result = check("post", "5c")
    assert code == EXIT_FAILED and "coa.all_stacks_ready" in failed and "coa.data_deletion_protection" not in failed
    assert not [item for item in result["checks"] if item["id"] == "coa.data_deletion_protection"]


def test_log_retention(check, world) -> None:
    world.log_groups[0]["retentionInDays"] = None
    assert check("post", "5d")[1] == ["service_runtime.log_retention"]


def test_the_caller_role_must_exist_before_the_policy_is_put(check, world) -> None:
    world.roles.clear()
    code, failed, _ = check("pre", "5e")
    assert code == EXIT_FAILED and failed == ["gateway_role.exists"]


def test_a_policy_that_names_another_principal_is_caught(check, world) -> None:
    """网关角色同名重建后，策略里的主体可能变成一串内部标识。"""
    document = json.loads(world.policies[fakes.RUNTIME_ARN])
    document["Statement"][0]["Principal"]["AWS"] = "AROAEXAMPLEEXAMPLEEXA"
    world.policies[fakes.RUNTIME_ARN] = json.dumps(document)
    world.policies[f"{fakes.RUNTIME_ARN}/runtime-endpoint/DEFAULT"] = None  # 删除后读回是“成功但没有内容”
    for step in ("5e", "5n"):
        code, failed, result = check("post", step)
        assert code == EXIT_FAILED
        assert failed == ["resource_policy.runtime_allows_gateway_role", "resource_policy.endpoint_allows_gateway_role"]
        assert "gateway_role_created" in result["data"]


def test_an_unreadable_policy_document_is_skipped_not_passed(check, world) -> None:
    world.policies[fakes.RUNTIME_ARN] = "not json"
    code, failed, result = check("post", "5e")
    assert failed == [] and code == EXIT_OK
    assert [item["id"] for item in result["skipped"]] == ["resource_policy.runtime_allows_gateway_role"]


def test_steps_whose_checks_live_elsewhere_say_so(check) -> None:
    for step in ("5a", "5h", "5i", "5k", "6"):
        code, failed, result = check("post", step)
        assert code == EXIT_OK and result["checks"] == [] and result["delegated"]
