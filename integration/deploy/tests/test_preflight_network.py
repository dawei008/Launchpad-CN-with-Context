"""预检里和环境的 VPC 有关的检查。全部对着桩，不访问 AWS。

两种环境：VPC 不属于任何组件的（网络这一步记下一组值），和数据服务的网络栈自己拥有 VPC 的已有环境。
"""

from __future__ import annotations

import preflight_fakes as fakes
import pytest
from lpcoa_preflight import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, steps
from test_preflight_steps import _drop_new_environment, check  # noqa: F401 - 夹具

VPC = fakes.NETWORK["SCL_VPC_ID"]
PRIVATE = fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"].split(",")
PUBLIC = fakes.NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")
ENDPOINT = fakes.NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"]
GIVEN = {
    "LPCOA_GIVEN_VPC_ID": VPC,
    "LPCOA_GIVEN_PUBLIC_SUBNET_IDS": fakes.NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"],
    "LPCOA_GIVEN_PRIVATE_SUBNET_IDS": fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"],
    "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID": ENDPOINT,
}
#: 网络这一步做之前还没有的值
NOT_YET = dict.fromkeys(fakes.NETWORK)


def test_the_step_table_has_the_network_between_the_addresses_and_the_build_host() -> None:
    ids = [step.id for step in steps.STEPS]
    assert ids[ids.index("1") : ids.index("2") + 1] == ["1", "1n", "2"]


# ---- 网络这一步之前 ----


def test_before_a_vpc_is_built_one_vpc_and_one_address_must_fit(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.vpcs = world.vpcs[:2]
    world.quotas["L-F678F1CE"] = 3.0
    assert check("pre", "1n", **NOT_YET)[0] == EXIT_OK
    world.quotas["L-F678F1CE"] = 2.0  # 已有 2 个，还要 1 个
    assert check("pre", "1n", **NOT_YET)[1] == ["quota.vpc"]
    world.quotas["L-F678F1CE"] = 3.0
    world.quotas["L-0263D0A3"] = float(len(world.addresses))  # NAT 网关的那一个放不下
    assert check("pre", "1n", **NOT_YET)[1] == ["quota.elastic_ip"]


def _nat_check(result) -> dict:
    (found,) = [item for item in result["checks"] if item["id"] == "quota.nat_gateways_per_zone"]
    return found


def test_before_a_vpc_is_built_the_first_zone_must_have_room_for_its_nat_gateway(check, world) -> None:
    # 区域列出 a、b、c（应答里的顺序是乱的），账户里没有默认子网：NAT 网关落在 a，a 里已有 1 个
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.quotas["L-FE5A380F"] = 2.0
    code, failed, result = check("pre", "1n", **NOT_YET)
    assert (code, failed) == (EXIT_OK, [])
    assert _nat_check(result)["actual"] == {"limit": 2, "used": 1, "left": 1}
    assert "可用区 cn-northwest-1a 的 NAT 网关" in _nat_check(result)["expected"]
    world.quotas["L-FE5A380F"] = 1.0  # 满了：VPC 栈会建到 NAT 网关就回滚
    code, failed, result = check("pre", "1n", **NOT_YET)
    assert (code, failed) == (EXIT_FAILED, ["quota.nat_gateways_per_zone"])
    assert "L-FE5A380F" in _nat_check(result)["expected"] and "装进已有的 VPC" in _nat_check(result)["expected"]


def test_deleting_and_pending_nat_gateways_count_and_deleted_ones_do_not(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.quotas["L-FE5A380F"] = 3.0
    zone_a = "subnet-0aaa1111bbbb2222c"
    world.nat_gateways += [
        {"NatGatewayId": "nat-0f0f0f0f0f0f0f0f1", "SubnetId": zone_a, "State": "deleting"},
        {"NatGatewayId": "nat-0f0f0f0f0f0f0f0f2", "SubnetId": zone_a, "State": "deleted"},
        {"NatGatewayId": "nat-0f0f0f0f0f0f0f0f3", "SubnetId": zone_a, "State": "failed"},
    ]
    code, failed, result = check("pre", "1n", **NOT_YET)
    assert (code, failed) == (EXIT_OK, [])
    assert _nat_check(result)["actual"]["used"] == 2
    world.nat_gateways.append({"NatGatewayId": "nat-0f0f0f0f0f0f0f0f4", "SubnetId": zone_a, "State": "pending"})
    assert check("pre", "1n", **NOT_YET)[1] == ["quota.nat_gateways_per_zone"]


def test_with_default_subnets_the_nat_gateway_goes_to_the_first_zone_that_has_one(check, world) -> None:
    # Fn::GetAZs 只列有默认子网的可用区：只有 b、c 有，NAT 网关落在 b
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.default_subnets = [{"SubnetId": "subnet-0c0c0c0c0c0c0c0c1", "AvailabilityZone": "cn-northwest-1c"},
                             {"SubnetId": "subnet-0b0b0b0b0b0b0b0b1", "AvailabilityZone": "cn-northwest-1b"}]
    world.nat_gateways.append({"NatGatewayId": "nat-0b0b0b0b0b0b0b0b2", "SubnetId": "subnet-0ddd3333eeee4444f", "State": "available"})
    world.quotas["L-FE5A380F"] = 2.0  # a 里 1 个（放得下），b 里 2 个（满了）
    code, failed, result = check("pre", "1n", **NOT_YET)
    assert failed == ["quota.nat_gateways_per_zone"]
    assert "可用区 cn-northwest-1b 的 NAT 网关" in _nat_check(result)["expected"]


def test_a_vpc_stack_that_exists_is_not_counted_again(check, world) -> None:
    world.quotas["L-F678F1CE"] = float(len(world.vpcs))
    world.quotas["L-0263D0A3"] = float(len(world.addresses))
    world.quotas["L-FE5A380F"] = 1.0  # 它自己的 NAT 网关已经在那个可用区里
    assert check("pre", "1n")[0] == EXIT_OK
    assert not [call for call in world.calls if call[:2] == ("ec2", "describe_nat_gateways")]


def test_a_given_vpc_needs_no_room_for_a_vpc(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-addresses")
    world.quotas["L-F678F1CE"] = 0.0
    code, failed, result = check("pre", "1n", **NOT_YET, **GIVEN)
    assert code == EXIT_OK and failed == []
    assert not [call for call in world.calls if call[:2] in (("service-quotas", "get_service_quota"), ("ec2", "describe_nat_gateways"))]
    assert "network.py given" in str(result)


def test_with_a_given_vpc_the_environment_allocates_three_addresses(check, world) -> None:
    _drop_new_environment(world)
    world.addresses = world.addresses[3:]  # 已用 1
    world.quotas["L-0263D0A3"] = 4.0  # 余 3：地址栈的三个正好够，NAT 是那个 VPC 的
    assert check("post", "p", **GIVEN)[1] == []
    assert check("post", "p")[1] == ["quota.elastic_ip"]  # 新建 VPC 时还要 NAT 的那一个


# ---- 网络这一步之后 ----


def test_after_the_network_step_the_stack_and_the_recorded_values_agree(check, world) -> None:
    del world.stacks["lpcoa-v3-buildhost"]  # 构建主机之前：网络这一步刚做完
    assert check("pre", "2")[0] == EXIT_OK
    world.stacks["lpcoa-v3-vpc"]["EnableTerminationProtection"] = False
    assert check("pre", "2")[1] == ["network.termination_protection"]
    world.stacks["lpcoa-v3-vpc"]["EnableTerminationProtection"] = True
    assert check("pre", "2", SCL_VPC_AZS="cn-northwest-1b,cn-northwest-1c")[1] == ["network.outputs_match_variables", "network.subnets_in_zones"]


def test_a_given_vpc_has_no_stack_and_is_still_checked(check, world) -> None:
    del world.stacks["lpcoa-v3-vpc"], world.stacks["lpcoa-v3-buildhost"]
    route_tables = {"SCL_VPC_PRIVATE_ROUTE_TABLE_IDS": None}
    code, failed, result = check("pre", "2", **GIVEN, **route_tables)
    assert code == EXIT_OK and failed == [], result
    world.vpc_dns["enableDnsHostnames"] = False
    assert check("pre", "2", **GIVEN, **route_tables)[1] == ["network.vpc_dns"]


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        (lambda world: world.vpcs.pop(), ["network.vpc_exists", "network.vpc_dns"]),
        (lambda world: world.vpcs[-1].update(CidrBlock="10.2.0.0/16"), ["network.vpc_exists"]),
        (lambda world: world.vpc_dns.update(enableDnsSupport=False), ["network.vpc_dns"]),
        (lambda world: world.subnets[PRIVATE[1]].update(VpcId="vpc-2"), ["network.subnets_in_vpc"]),
        (lambda world: world.subnets[PUBLIC[0]].update(AvailabilityZone="cn-northwest-1c"), ["network.subnets_in_zones"]),
        (lambda world: world.subnets.pop(PUBLIC[1]), ["network.subnets_in_vpc", "network.subnets_in_zones"]),
        (lambda world: world.endpoints[ENDPOINT].update(State="pending"), ["network.execute_api_endpoint"]),
        (lambda world: world.endpoints[ENDPOINT].update(PrivateDnsEnabled=False), ["network.execute_api_endpoint"]),
        (lambda world: world.endpoints[ENDPOINT].update(ServiceName="com.amazonaws.cn-northwest-1.ssm"), ["network.execute_api_endpoint"]),
        (lambda world: world.endpoints[ENDPOINT].update(VpcId="vpc-2"), ["network.execute_api_endpoint"]),
        (lambda world: world.endpoints.clear(), ["network.execute_api_endpoint"]),
    ],
)
def test_the_recorded_vpc_must_still_be_what_the_deployment_relies_on(check, world, change, failed) -> None:
    del world.stacks["lpcoa-v3-buildhost"]
    change(world)
    assert check("pre", "2")[1] == failed


# ---- 构建主机 ----


def test_the_build_host_needs_the_first_private_subnet_of_the_recorded_vpc(check, world) -> None:
    del world.stacks["lpcoa-v3-buildhost"]
    assert check("pre", "2")[0] == EXIT_OK
    world.subnets[PRIVATE[0]]["MapPublicIpOnLaunch"] = True
    assert check("pre", "2")[1] == ["buildhost.private_subnet"]
    world.subnets[PRIVATE[0]].update(MapPublicIpOnLaunch=False, VpcId="vpc-2")
    assert check("pre", "2")[1] == ["network.subnets_in_vpc", "buildhost.private_subnet"]


def test_the_build_host_step_needs_the_network(check) -> None:
    code, _, result = check("pre", "2", **NOT_YET)
    assert code == EXIT_REFUSED and "SCL_VPC_ID" in str(result)


# ---- 数据服务：两种环境不能互换 ----


def _own_vpc(world: fakes.World) -> None:
    world.stack_resources.setdefault("coa3-v3-network", []).append({"LogicalResourceId": "Vpc8378EB38", "ResourceType": "AWS::EC2::VPC", "PhysicalResourceId": "vpc-2"})


def test_a_network_stack_that_was_handed_its_vpc_is_deployed_with_the_recorded_vpc(check, world) -> None:
    assert check("pre", "3")[0] == EXIT_OK
    # 少了那一组值、换成网段去部署：CloudFormation 会去建第二个 VPC 并替换所有安全组
    own = {**NOT_YET, "LPCOA_S3_PREFIX_LIST_ID": None, "SCL_VPC_CIDR": "10.1.0.0/16"}
    assert check("pre", "3", **own)[1] == ["coa.network_stack_matches_variables"]


def test_a_network_stack_that_owns_its_vpc_is_deployed_without_one(check, world) -> None:
    _own_vpc(world)
    own = {**NOT_YET, "LPCOA_S3_PREFIX_LIST_ID": None, "SCL_VPC_CIDR": "10.1.0.0/16"}
    assert check("pre", "3", **own)[0] == EXIT_OK
    # 带着 SCL_VPC_ID 去部署这样的环境：CloudFormation 会删掉正在用的 VPC
    assert check("pre", "3")[1] == ["coa.network_stack_matches_variables"]


def test_before_the_network_stack_exists_only_the_variables_are_asked(check, world) -> None:
    _drop_new_environment(world, "lpcoa-v3-")
    code, failed, _ = check("pre", "3")
    assert "coa.network_stack_matches_variables" not in failed
    assert not [call for call in world.calls if call[:2] == ("cloudformation", "list_stack_resources") and call[2].get("StackName") == "coa3-v3-network"]


def test_neither_kind_of_network_is_refused_before_any_call(check) -> None:
    code, _, result = check("pre", "3", **NOT_YET)
    assert code == EXIT_REFUSED and "SCL_VPC_ID" in str(result)


def test_the_data_service_step_does_not_ask_for_a_free_address(check, world) -> None:
    """数据服务不分配地址：NAT 的那一个在 VPC 栈里。地址的配额一个都放不下时，这一步不因为配额不过。"""
    _drop_new_environment(world, "lpcoa-v3-")
    world.quotas["L-0263D0A3"] = float(len(world.addresses))
    _, failed, _ = check("pre", "3")
    assert "quota.elastic_ip" not in failed


def test_after_phase_one_the_network_stack_is_in_the_recorded_vpc(check, world) -> None:
    assert check("post", "3")[0] == EXIT_OK
    world.stacks["coa3-v3-network"]["Outputs"] = [{"OutputKey": "VpcId", "OutputValue": "vpc-2"}]
    assert check("post", "3")[1] == ["coa.network_stack_in_the_recorded_vpc"]


def test_an_environment_whose_network_stack_owns_its_vpc_passes_the_checks_an_upgrade_runs(check, world) -> None:
    _own_vpc(world)
    del world.stacks["lpcoa-v3-vpc"]
    own = {**NOT_YET, "LPCOA_S3_PREFIX_LIST_ID": None, "SCL_VPC_CIDR": "10.1.0.0/16"}
    for phase, step in (("pre", "3"), ("post", "3"), ("post", "4a"), ("post", "4b"), ("pre", "5c"), ("post", "5c")):
        code, failed, result = check(phase, step, **own)
        assert code == EXIT_OK and failed == [], (phase, step, failed, result.get("refused"))


def test_the_recorded_vpc_is_checked_again_after_the_build_host_and_so_at_every_acceptance(check, world) -> None:
    assert check("post", "2")[0] == EXIT_OK
    world.endpoints.clear()
    assert check("post", "2")[1] == ["network.execute_api_endpoint"]


def test_there_is_no_separate_step_after_the_network(check) -> None:
    assert steps.BY_ID["1n"].post is None  # 验收按“有 post 的步骤”编号：不为网络多占一个号


def test_a_failed_check_is_a_failure_not_a_refusal(check, world) -> None:
    del world.stacks["lpcoa-v3-buildhost"]
    world.vpc_dns["enableDnsSupport"] = False
    assert check("pre", "2")[0] == EXIT_FAILED


# ---- 控制台主机：栈的四个参数和实例的位置，就是记下的那个网络 ----

HOST_STACK = "launchpad-cn-ec2-v3"


def _set_parameter(world: fakes.World, key: str, value: str) -> None:
    for row in world.stacks[HOST_STACK]["Parameters"]:
        if row["ParameterKey"] == key:
            row["ParameterValue"] = value


def test_after_the_console_is_deployed_its_host_stack_was_given_the_recorded_network(check, world) -> None:
    code, failed, result = check("post", "4b")
    assert code == EXIT_OK and failed == [], result
    passed = [item["id"] for item in result["checks"]]
    assert "launchpad.host_stack_network_parameters" in passed and "launchpad.host_in_the_first_public_subnet" in passed


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("VpcId", "vpc-2"),
        ("PublicSubnetId", PUBLIC[1]),  # 第二个公有子网：负载均衡在第一个里
        ("PrivateSubnetIds", ",".join(reversed(PRIVATE))),
        ("S3PrefixListId", "pl-0ffffffffffffffff"),
    ],
)
def test_a_host_stack_parameter_that_is_not_the_recorded_value_fails(check, world, key: str, value: str) -> None:
    _set_parameter(world, key, value)
    code, failed, result = check("post", "4b")
    assert code == EXIT_FAILED and failed == ["launchpad.host_stack_network_parameters"]
    said = next(item for item in result["checks"] if item["id"] == failed[0])
    assert key in str(said)  # 说得出是哪一个参数不同


def test_a_host_that_is_not_in_the_first_public_subnet_fails(check, world) -> None:
    world.host["SubnetId"] = PUBLIC[1]
    assert check("post", "4b")[1] == ["launchpad.host_in_the_first_public_subnet"]
    world.host.update(SubnetId=PUBLIC[0], VpcId="vpc-2")
    assert check("post", "4b")[1] == ["launchpad.host_in_the_first_public_subnet"]


def test_a_host_stack_that_owns_its_network_is_not_asked_for_these(check, world) -> None:
    # 网络栈自己拥有 VPC 的环境：主机栈在自己的 VPC 里，没有这四个参数，升级不给它套模板
    _own_vpc(world)
    del world.stacks["lpcoa-v3-vpc"]
    world.stacks[HOST_STACK]["Parameters"] = [{"ParameterKey": "EnvName", "ParameterValue": "v3"}]
    world.host.update(VpcId="vpc-2", SubnetId="subnet-0host")
    own = {**NOT_YET, "LPCOA_S3_PREFIX_LIST_ID": None, "SCL_VPC_CIDR": "10.1.0.0/16"}
    code, failed, result = check("post", "4b", **own)
    assert code == EXIT_OK and failed == []
    assert not [item for item in result["checks"] if item["id"].startswith("launchpad.host_stack_network") or item["id"] == "launchpad.host_in_the_first_public_subnet"]
