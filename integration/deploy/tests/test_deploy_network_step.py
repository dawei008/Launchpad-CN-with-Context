"""从零部署的“网络”一步：环境的 VPC。新建一个，或者只读核对操作者给的那个；之后的每一步只读这一步记下的一组值。

下层工具、主机、账号都是假的（deploy_fakes.py）。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

import preflight_fakes as fakes
import pytest
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upinput
from test_deploy_up import LOCATION, NETWORK, _effects, _index, _offline, _steps, fresh, up, work, write_input  # noqa: F401 - 夹具

GIVEN = {
    "LPCOA_GIVEN_VPC_ID": fakes.NETWORK["SCL_VPC_ID"],
    # 操作者给的顺序和工具按可用区排好的顺序不一定相同
    "LPCOA_GIVEN_PUBLIC_SUBNET_IDS": ",".join(reversed(fakes.NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"].split(","))),
    "LPCOA_GIVEN_PRIVATE_SUBNET_IDS": fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"],
    "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID": fakes.NETWORK["SCL_EXECUTE_API_VPC_ENDPOINT_ID"],
}
GIVEN_NAMES = [name for name in NETWORK if name != "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"]
INPUTS = "/coa3/v3/deploy/inputs/"


def _network_file(names: list[str], **changes: str) -> str:
    values = {**fakes.good_values(), **changes}
    return "".join(f"{name}={values[name]}\n" for name in names)


def _given_effects(release: Any, text: str | None = None) -> list[dict[str, Any]]:
    """操作者给了 VPC 时网络工具留下的：只有一份值，没有栈。"""
    rest = [effect for effect in _effects(release) if effect["tool"] != "network.py"]
    return [*rest, {"tool": "network.py", "starts": ["given"], "files": [{"after": "--output", "text": text if text is not None else _network_file(GIVEN_NAMES)}]}]


def test_the_set_of_recorded_values_is_the_contract_between_the_tools() -> None:
    assert sorted(up_module.NETWORK_VARIABLES) == sorted([*fakes.NETWORK, "LPCOA_IDP_EGRESS_CIDR"])
    assert up_module.NETWORK_OPTIONAL == {"SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"}
    assert set(upinput.RECORDED_NETWORK) == set(up_module.NETWORK_VARIABLES)


def test_a_vpc_is_built_after_the_addresses_and_before_the_build_host(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    code, out, err = up()
    assert code == 0, out + err
    order = [_index(fresh, "addresses.py", "deploy"), _index(fresh, "network.py", "deploy"), _index(fresh, "buildhost.py", "deploy"), _index(fresh, "deploy.sh", "--phase", "1")]
    assert order == sorted(order)
    account = ["--region", fakes.REGION, "--account-id", fakes.ACCOUNT]
    # 不先跑 plan：deploy 自己就是“没有才建、有就核对”
    assert [row["argv"] for row in fresh.ran("network.py")] == [
        ["deploy", "--stack-name", "lpcoa-v3-vpc", *account, "--vpc-cidr", "10.1.0.0/16"],
        ["verify", "--stack-name", "lpcoa-v3-vpc", *account],
        ["vars", "--stack-name", "lpcoa-v3-vpc", *account, "--output", str(work / "network.env")],
    ]
    checks = [tuple(row["argv"][:2]) for row in fresh.journal() if row["tool"] == "lpcoa-preflight" and row["argv"][0] in ("pre", "post")]
    assert checks[: checks.index(("pre", "2"))] == [("post", "p"), ("pre", "1"), ("post", "1"), ("pre", "1n")]
    # 一组值进了参数库，之后的每一步读的是它
    stored = fresh.inputs()
    assert {name: stored[name] for name in NETWORK} == {name: fakes.good_values()[name] for name in NETWORK}
    assert stored["LPCOA_VPC_CIDR"] == "10.1.0.0/16"
    # 只属于网络栈自己拥有 VPC 的已有环境的那一项不在：它会被原样转发给数据服务
    assert "SCL_VPC_CIDR" not in stored


def test_the_build_host_goes_into_the_first_private_subnet(up: Any, fresh: Any) -> None:
    assert up()[0] == 0
    argv = fresh.ran("buildhost.py", "deploy")[0]["argv"]
    assert argv[argv.index("--vpc-id") + 1] == fakes.NETWORK["SCL_VPC_ID"]
    assert argv[argv.index("--subnet-id") + 1] == fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"].split(",")[0]


def test_the_console_is_handed_the_vpc_and_its_subnets(up: Any, fresh: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    parameters = json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))["parameters"]
    assert parameters["VpcId"] == fakes.NETWORK["SCL_VPC_ID"]
    assert parameters["PublicSubnetId"] == fakes.NETWORK["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")[0]
    assert parameters["PrivateSubnetIds"] == fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"]
    assert parameters["S3PrefixListId"] == fakes.NETWORK["LPCOA_S3_PREFIX_LIST_ID"]
    assert parameters["IdentityProviderCidr"] == fakes.good_values()["LPCOA_IDP_EGRESS_CIDR"]


def test_the_egress_address_is_known_before_the_data_service_exists(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    # 网络这一步记下它；读阶段一的输出那一步不读网络栈的 NatEgressCidr，也不往参数库里记它
    assert fresh.calls.count("cloudformation:DescribeStacks coa3-v3-network") == 0
    assert "LPCOA_IDP_EGRESS_CIDR" not in _steps(work, release)["coa-outputs"].get("learned", [])


def test_a_given_vpc_is_only_checked_and_nothing_is_built_for_it(up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release))
    write_input(**GIVEN)
    code, out, err = up()
    assert code == 0, out + err
    asked = [
        "given", "--region", fakes.REGION, "--account-id", fakes.ACCOUNT,
        "--vpc-id", GIVEN["LPCOA_GIVEN_VPC_ID"], "--public-subnet-ids", GIVEN["LPCOA_GIVEN_PUBLIC_SUBNET_IDS"],
        "--private-subnet-ids", GIVEN["LPCOA_GIVEN_PRIVATE_SUBNET_IDS"],
        "--execute-api-vpc-endpoint-id", GIVEN["LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID"],
    ]  # fmt: skip
    # 两次，都只读：读输入时先核对一遍（什么都还没建），网络这一步再核对并写出那一组值
    assert [row["argv"] for row in fresh.ran("network.py")] == [asked, [*asked, "--output", str(work / "network.env")]]
    first = _index(fresh, "network.py", "given")
    assert first < _index(fresh, "addresses.py", "deploy")
    assert "lpcoa-v3-vpc" not in fresh.all_stacks()
    stored = fresh.inputs()
    assert "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS" not in stored and "LPCOA_VPC_CIDR" not in stored and "SCL_VPC_CIDR" not in stored
    assert stored["SCL_VPC_ID"] == GIVEN["LPCOA_GIVEN_VPC_ID"]
    # 建 VPC 才要查的三样（网段重叠、VPC 的配额、NAT 网关那个可用区的配额）没有查
    assert "service-quotas:GetServiceQuota L-F678F1CE" not in fresh.calls
    assert "service-quotas:GetServiceQuota L-FE5A380F" not in fresh.calls and "ec2:DescribeNatGateways" not in fresh.calls


def test_the_egress_address_of_a_given_vpc_is_passed_on_when_given(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release))
    write_input(**GIVEN, LPCOA_GIVEN_VPC_EGRESS_CIDR="198.51.100.9/32")
    up()
    argv = fresh.ran("network.py", "given")[0]["argv"]
    assert argv[argv.index("--egress-cidr") + 1] == "198.51.100.9/32"


def test_a_given_vpc_that_does_not_meet_the_requirements_stops_everything(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release))
    fresh.set_rules({"tool": "network.py", "starts": ["given"], "exit": 1, "output": "the private subnet subnet-… has no default route"})
    write_input(**GIVEN)
    before = set(fresh.buckets)
    code, out, _ = up()
    assert code != 0 and "has no default route" in out and "什么都还没有建" in out
    # 给错了 VPC，不该先被建出发布桶和三个公网地址
    assert fresh.ran("network.py", "given") and not fresh.ran("addresses.py") and not fresh.ran("buildhost.py") and not fresh.ran("deploy.sh")
    assert not fresh.made_stacks() and fresh.buckets == before
    assert not any(name.startswith(INPUTS) for name in fresh.parameters)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (_network_file([name for name in NETWORK if name != "SCL_VPC_AZS"]), "SCL_VPC_AZS"),
        (_network_file(NETWORK) + "SCL_VPC_CIDR=10.1.0.0/16\n", "SCL_VPC_CIDR"),
    ],
)
def test_values_that_are_not_exactly_the_set_are_not_recorded(up: Any, fresh: Any, release: Any, text: str, said: str) -> None:
    rest = [effect for effect in _effects(release) if not (effect["tool"] == "network.py" and effect.get("starts") == ["vars"])]
    fresh.set_effects(*rest, {"tool": "network.py", "starts": ["vars"], "files": [{"after": "--output", "text": text}]})
    code, out, _ = up()
    assert code == 1 and said in out and "不是预期的" in out
    assert not fresh.ran("buildhost.py")
    assert not any(name.startswith(INPUTS + "SCL_VPC_") for name in fresh.parameters)


def test_a_given_vpc_never_comes_with_route_tables(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release, _network_file(NETWORK)))  # 连路由表那一项一起写了出来
    write_input(**GIVEN)
    code, out, _ = up()
    assert code == 1 and "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS" in out and "不写它的路由表" in out


def test_what_the_tool_wrote_must_be_the_vpc_that_was_given(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release, _network_file(GIVEN_NAMES, SCL_VPC_ID="vpc-0fedcba9876543210")))
    write_input(**GIVEN)
    code, out, _ = up()
    assert code == 1 and "不是输入里给的那个 VPC" in out and "SCL_VPC_ID" in out
    assert not fresh.ran("buildhost.py")


def test_a_recorded_network_is_never_silently_replaced(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    # 重做网络这一步，而工具这次报出另一个 VPC：已经建好的栈是按记下的那个建的
    state = work / f"up-{release.tag}.json"
    data = json.loads(state.read_text(encoding="utf-8"))
    data["steps"]["network"]["status"] = "pending"
    state.write_text(json.dumps(data), encoding="utf-8")
    rest = [effect for effect in _effects(release) if not (effect["tool"] == "network.py" and effect.get("starts") == ["vars"])]
    fresh.set_effects(*rest, {"tool": "network.py", "starts": ["vars"], "files": [{"after": "--output", "text": _network_file(NETWORK, SCL_VPC_ID="vpc-0fedcba9876543210")}]})
    code, out, _ = up()
    assert code == 1 and "SCL_VPC_ID 与参数库里已经记下的不同" in out
    assert fresh.inputs()["SCL_VPC_ID"] == fakes.NETWORK["SCL_VPC_ID"]


def test_one_vpc_of_quota_is_enough(up: Any, fresh: Any) -> None:
    fresh.vpcs, fresh.vpc_quota = ["10.44.0.0/16"] * 4, 5
    assert up()[0] == 0


def test_no_room_for_one_more_vpc_stops_before_anything_is_created(up: Any, fresh: Any) -> None:
    fresh.vpcs, fresh.vpc_quota = ["10.44.0.0/16"] * 5, 5
    code, out, _ = up()
    assert code == 1 and "还要建 1 个" in out and "装进一个已有的 VPC" in out
    assert not fresh.ran("addresses.py") and not fresh.made_stacks()


def test_the_range_of_the_new_vpc_must_be_free(up: Any, fresh: Any, write_input: Any) -> None:
    fresh.vpcs = ["10.1.128.0/20"]
    code, out, _ = up()
    assert code == 1 and "LPCOA_VPC_CIDR（10.1.0.0/16）与账号里已有的 VPC 的网段重叠：10.1.128.0/20。" in out
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    assert up()[0] == 0
    argv = fresh.ran("network.py", "deploy")[0]["argv"]
    assert argv[argv.index("--vpc-cidr") + 1] == "10.9.0.0/16"


@pytest.mark.parametrize("owner", ["coa3-v3-network", "lpcoa-v3-buildhost"])
def test_an_environment_whose_stacks_own_their_vpcs_is_not_continued_here(up: Any, fresh: Any, owner: str) -> None:
    # 数据服务的网络栈、构建主机栈各自拥有一个 VPC 的环境
    fresh.stacks[owner] = {}
    fresh.own_vpc.add(owner)
    code, out, _ = up()
    assert code == 1 and f"{owner} 自己拥有 VPC：这套环境每个组件各有一个 VPC。" in out
    # 两条出路都在：没装完的用开始装它的那个标签装完，装完的升级
    assert "还没装完：用开始装它的那个发布标签把它装完；已经装完：用 lpcoa-deploy upgrade，升级不动它的网络" in out
    assert not fresh.ran("network.py") and not fresh.ran("addresses.py")


def test_recorded_inputs_of_such_an_environment_are_recognised_too(up: Any, fresh: Any) -> None:
    fresh.seed_inputs({"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_REGION": fakes.REGION, "SCL_VPC_CIDR": "10.1.0.0/16"})
    code, out, _ = up()
    assert code == 1 and "参数库里记的是 SCL_VPC_CIDR，没有 SCL_VPC_ID" in out


def test_plan_names_the_vpc_stack_or_says_that_there_is_none(fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input()
    code, out, err = _offline(release, fresh, "up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    assert "新建一个 VPC（lpcoa-v3-vpc）" in out and "network.py deploy --stack-name lpcoa-v3-vpc" in out and "会建 25 个栈" in out
    assert "要空出的配额：1 个 VPC；区域列出的第一个可用区里 1 个 NAT 网关；4 个弹性 IP" in out
    assert "9 个值写进参数库" in out and "私有子网的路由表、出网地址" in out
    assert "network：" in out[out.index("从哪一步起开始计费") : out.index("要人的地方")]
    write_input(**GIVEN)
    code, out, err = _offline(release, fresh, "up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    assert "装进你给的 VPC" in out and "lpcoa-v3-vpc" not in out and "network.py given" in out and "会建 24 个栈" in out
    assert "要空出的配额：3 个弹性 IP" in out and "1 个 VPC；" not in out and "NAT 网关；" not in out
    # 你给的 VPC 的路由表不记：方案说的个数就是这一步真写下的个数
    assert "8 个值写进参数库" in out and "路由表" not in out[out.index("8 个值写进参数库") :].splitlines()[0]
    assert fresh.calls == [] and fresh.journal() == []


def test_once_the_network_is_recorded_the_given_vpc_is_not_checked_again_at_the_inputs(up: Any, fresh: Any, release: Any, write_input: Any) -> None:
    fresh.set_effects(*_given_effects(release))
    write_input(**GIVEN)
    assert up()[0] == 0
    assert len(fresh.ran("network.py", "given")) == 2
    # 再跑同一条命令：网络这一步已经过了，记下的 VPC 由之后每一步的预检各看各的
    assert up()[0] == 0
    assert len(fresh.ran("network.py", "given")) == 2


def test_plan_says_the_given_vpc_is_checked_before_anything_is_built(fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input(**GIVEN)
    code, out, err = _offline(release, fresh, "up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    inputs = out[out.index("inputs") : out.index("bootstrap")]
    assert "network.py given" in inputs and "什么都还没有建" in inputs


def test_the_tool_guide_counts_the_steps_the_tool_has() -> None:
    text = (pathlib.Path(up_module.__file__).resolve().parents[1] / "lpcoa-deploy.md").read_text(encoding="utf-8")
    (said,) = re.findall(r"（(\d+) 步，其中四个 `gate-` 关口", text)
    assert int(said) == len(up_module.SPECS) and len([spec for spec in up_module.SPECS if spec.id.startswith("gate-")]) == 4
