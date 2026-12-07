"""一套环境一个 VPC：输入、变量清单和静态检查。不连云。

两种环境的变量长得不一样：VPC 不属于任何组件的栈时，网络这一步记下 ``SCL_VPC_ID`` 一组；
数据服务的网络栈自己拥有 VPC 的已有环境只有 ``SCL_VPC_CIDR``。两种都要读得进来，混在一起的要拒绝。
"""

from __future__ import annotations

import ipaddress
import pathlib
import re

import preflight_fakes as fakes
import pytest
from lpcoa_deploy import upinput
from lpcoa_preflight import envfile, guard

REPO = pathlib.Path(__file__).resolve().parents[3]
INPUT = {
    "SCL_PREFIX": "coa3",
    "LPCOA_COA_ENV": "v3",
    "SCL_LLM_BASE_URL": "https://llm.example.com/v1",
    "UP_LLM_API_KEY_SECRET": "llm-gateway-key",
    "UP_MODEL_LLM": "glm-test",
    "UP_MODEL_EMBEDDING": "embed-test",
    "UP_OPERATOR_CIDR": "203.0.113.7/32",
}
GIVEN = {
    "LPCOA_GIVEN_VPC_ID": "vpc-0123456789abcdef0",
    "LPCOA_GIVEN_PUBLIC_SUBNET_IDS": "subnet-0aaaaaaaaaaaaaaa1,subnet-0aaaaaaaaaaaaaaa2",
    "LPCOA_GIVEN_PRIVATE_SUBNET_IDS": "subnet-0bbbbbbbbbbbbbbb1,subnet-0bbbbbbbbbbbbbbb2",
    "LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID": "vpce-0123456789abcdef0",
}


def _text(values: dict[str, str]) -> str:
    return "".join(f"{name}='{value}'\n" for name, value in values.items())


def _refusal(values: dict[str, str]) -> str:
    with pytest.raises(guard.Refused) as refused:
        upinput.parse(_text(values))
    return "\n".join(refused.value.problems)


# ---- 操作者填的 ---------------------------------------------------------------------------


def test_nothing_about_the_network_means_a_vpc_is_built_on_the_default_range():
    settings = upinput.parse(_text(INPUT))
    seed = upinput.seed(settings, repo=REPO, tag=None, commit=None, account=None)
    assert seed["LPCOA_VPC_CIDR"] == "10.1.0.0/16"
    # 这个名字只属于网络栈自己拥有 VPC 的已有环境：从零部署的变量里没有它，否则它会被转发给数据服务
    assert "SCL_VPC_CIDR" not in seed
    assert not settings.gives_a_vpc


def test_a_given_vpc_is_four_values_together():
    settings = upinput.parse(_text({**INPUT, **GIVEN}))
    assert settings.gives_a_vpc
    seed = upinput.seed(settings, repo=REPO, tag=None, commit=None, account=None)
    assert {name: seed[name] for name in GIVEN} == GIVEN
    assert "LPCOA_VPC_CIDR" not in seed and "SCL_VPC_CIDR" not in seed


@pytest.mark.parametrize("left_out", sorted(GIVEN))
def test_a_given_vpc_with_one_value_left_out_is_refused(left_out: str):
    values = {**INPUT, **{name: value for name, value in GIVEN.items() if name != left_out}}
    assert "要么都给，要么都不给" in _refusal(values) and left_out in _refusal(values)


def test_the_egress_address_is_only_for_a_given_vpc():
    assert "LPCOA_GIVEN_VPC_EGRESS_CIDR" in _refusal({**INPUT, "LPCOA_GIVEN_VPC_EGRESS_CIDR": "198.51.100.9/32"})
    settings = upinput.parse(_text({**INPUT, **GIVEN, "LPCOA_GIVEN_VPC_EGRESS_CIDR": "198.51.100.9/32"}))
    assert settings.given["LPCOA_GIVEN_VPC_EGRESS_CIDR"] == "198.51.100.9/32"


def test_a_given_vpc_and_a_range_for_a_new_one_are_refused_together():
    assert "LPCOA_VPC_CIDR" in _refusal({**INPUT, **GIVEN, "LPCOA_VPC_CIDR": "10.9.0.0/16"})


@pytest.mark.parametrize(
    ("name", "value", "said"),
    [
        ("LPCOA_GIVEN_VPC_ID", "my-vpc", "vpc-"),
        ("LPCOA_GIVEN_PUBLIC_SUBNET_IDS", "subnet-0aaaaaaaaaaaaaaa1", "两个"),
        ("LPCOA_GIVEN_PRIVATE_SUBNET_IDS", "subnet-0bbbbbbbbbbbbbbb1,subnet-0bbbbbbbbbbbbbbb1", "两个不同的"),
        ("LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID", "vpc-0123456789abcdef0", "vpce-"),
        ("LPCOA_GIVEN_VPC_EGRESS_CIDR", "198.51.100.9", "/32"),
    ],
)
def test_a_given_value_of_the_wrong_shape_is_refused(name: str, value: str, said: str):
    problems = _refusal({**INPUT, **GIVEN, name: value})
    assert name in problems and said in problems


@pytest.mark.parametrize("cidr", ["10.9.0.0/23", "10.9.0.0/15", "10.9.0.1/16", "not a range"])
def test_the_range_of_a_new_vpc_is_a_network_between_16_and_22(cidr: str):
    assert "LPCOA_VPC_CIDR" in _refusal({**INPUT, "LPCOA_VPC_CIDR": cidr})


def _just_past(block) -> str:
    """紧挨在一个私有地址段后面的那个 /16：不在任何一段里。"""
    return str(ipaddress.ip_network((int(block.broadcast_address) + 1, 16)))


@pytest.mark.parametrize("cidr", [*(_just_past(block) for block in upinput.VPC_RANGES), "198.18.0.0/16"])
def test_the_range_of_a_new_vpc_is_private_address_space(cidr: str):
    # 网络这一步的工具也拒绝它，但那时地址栈已经建好了：读输入时就说
    problems = _refusal({**INPUT, "LPCOA_VPC_CIDR": cidr})
    assert "LPCOA_VPC_CIDR" in problems and "100.64.0.0/10" in problems and "10.0.0.0/8" in problems


@pytest.mark.parametrize("cidr", ["10.200.0.0/16", "172.31.240.0/22", "192.168.4.0/22", "100.64.0.0/16", "100.127.252.0/22"])
def test_every_private_range_is_taken(cidr: str):
    assert upinput.seed(upinput.parse(_text({**INPUT, "LPCOA_VPC_CIDR": cidr})), repo=REPO, tag=None, commit=None, account=None)["LPCOA_VPC_CIDR"] == cidr


def test_the_private_ranges_are_the_ones_the_network_tool_takes():
    tool = (REPO / "platform/network/network.py").read_text(encoding="utf-8")
    listed = re.search(r"^VPC_RANGES = tuple\(\s+ipaddress\.ip_network\(block\) for block in \(([^)]+)\)", tool, flags=re.M).group(1)
    assert [str(block) for block in upinput.VPC_RANGES] == re.findall(r'"([^"]+)"', listed)


def test_the_range_of_a_new_vpc_may_not_overlap_the_build_hosts_docker_bridge():
    problems = _refusal({**INPUT, "LPCOA_VPC_CIDR": "192.0.0.0/16"})
    assert "LPCOA_VPC_CIDR" in problems and "192.0.2.0/24" in problems
    # 172.17.0.0/16 可以用：构建主机把网桥钉在别处，文件服务的地址单独在一个接口上
    upinput.parse(_text({**INPUT, "LPCOA_VPC_CIDR": "172.17.0.0/16"}))


def test_what_the_network_step_records_is_not_an_input():
    for name in ("SCL_VPC_ID", "SCL_VPC_AZS", "SCL_EXECUTE_API_VPC_ENDPOINT_ID", "LPCOA_S3_PREFIX_LIST_ID", "LPCOA_IDP_EGRESS_CIDR"):
        assert f"{name} 不用给" in _refusal({**INPUT, name: "x"})
    assert "SCL_VPC_CIDR 不用给" in _refusal({**INPUT, "SCL_VPC_CIDR": "10.1.0.0/16"})


def test_the_input_template_shows_both_ways():
    text = upinput.render_template()
    assert "#LPCOA_VPC_CIDR='10.1.0.0/16'" in text
    for name in (*GIVEN, "LPCOA_GIVEN_VPC_EGRESS_CIDR"):
        assert re.search(rf"^#{name}=", text, flags=re.M), name
    assert "SCL_VPC_CIDR" not in text


# ---- 记下来的一组值，和两种环境 ------------------------------------------------------------


def test_the_recorded_network_is_in_the_variable_list():
    for name in fakes.NETWORK:
        assert name in envfile.BY_NAME, name
    assert envfile.BY_NAME["LPCOA_IDP_EGRESS_CIDR"].produced_by == "1n"


def test_good_values_are_an_environment_whose_vpc_belongs_to_no_component():
    values = fakes.good_values()
    assert "SCL_VPC_ID" in values and "SCL_VPC_CIDR" not in values
    assert guard.static_problems(values) == []
    for step in ("1n", "2", "3", "4a", "4b", "5c"):
        assert envfile.missing_for(step, values) == [], step


def test_an_environment_whose_network_stack_owns_its_vpc_still_reads():
    values = fakes.own_vpc_values()
    assert values["SCL_VPC_CIDR"] == "10.1.0.0/16" and not any(name.startswith("SCL_VPC_") and name != "SCL_VPC_CIDR" for name in values)
    assert guard.static_problems(values) == []
    for step in ("3", "4a", "4b", "5c"):
        assert envfile.missing_for(step, values) == [], step


def test_neither_kind_of_network_is_a_missing_variable():
    values = {name: value for name, value in fakes.good_values().items() if name not in fakes.NETWORK}
    for step in ("2", "3", "4a", "4b", "5c"):
        assert "SCL_VPC_ID" in envfile.missing_for(step, values), step
    # 网络这一步自己产生这一组值：它之前不要求；之后的第一步（构建主机）要求
    assert "SCL_VPC_ID" not in envfile.missing_for("1n", values, phase="pre")
    assert "SCL_VPC_ID" in envfile.missing_for("2", values, phase="pre")


def test_both_kinds_of_network_at_once_are_refused():
    problems = guard.static_problems({**fakes.good_values(), "SCL_VPC_CIDR": "10.1.0.0/16"})
    assert any("SCL_VPC_CIDR" in problem and "SCL_VPC_ID" in problem for problem in problems)


@pytest.mark.parametrize("left_out", ["SCL_VPC_CIDR_BLOCK", "SCL_VPC_AZS", "SCL_VPC_PUBLIC_SUBNET_IDS", "SCL_VPC_PRIVATE_SUBNET_IDS", "SCL_EXECUTE_API_VPC_ENDPOINT_ID"])
def test_a_recorded_vpc_without_one_of_its_companions_is_refused(left_out: str):
    values = {name: value for name, value in fakes.good_values().items() if name != left_out}
    assert any(left_out in problem for problem in guard.static_problems(values))


def test_the_route_tables_are_optional():
    values = {name: value for name, value in fakes.good_values().items() if name != "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"}
    assert guard.static_problems(values) == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SCL_VPC_ID", "vpc-xyz"),
        ("SCL_VPC_CIDR_BLOCK", "10.1.0.1/16"),
        ("SCL_VPC_AZS", "cn-northwest-1a"),
        ("SCL_VPC_AZS", "cn-northwest-1a,cn-northwest-1a"),
        ("SCL_VPC_PUBLIC_SUBNET_IDS", "subnet-0aaaaaaaaaaaaaaa1"),
        ("SCL_VPC_PRIVATE_SUBNET_IDS", "subnet-0bbbbbbbbbbbbbbb1,vpc-0123456789abcdef0"),
        ("SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", "rtb-1"),
        ("SCL_EXECUTE_API_VPC_ENDPOINT_ID", "vpce-1"),
        ("LPCOA_S3_PREFIX_LIST_ID", "pl-xyz"),
    ],
)
def test_a_recorded_value_of_the_wrong_shape_is_refused(name: str, value: str):
    assert any(name in problem for problem in guard.static_problems({**fakes.good_values(), name: value}))


def test_the_vpc_stack_is_named_after_the_environment():
    assert guard.Names(fakes.good_values()).vpc_stack == "lpcoa-v3-vpc"


# ---- 给控制台的配置 ------------------------------------------------------------------------


def test_the_console_is_told_the_vpc_its_first_public_subnet_and_both_private_ones():
    values = {**fakes.good_values(), "LPCOA_LAUNCHPAD_RELEASE_BUCKET": "lpcoa-v3-release-000000000000-cn-northwest-1"}
    settings = upinput.parse(_text(INPUT))
    parameters = upinput.launchpad_config(values, settings, account="000000000000", profile=None, engine="e.tar.gz")["parameters"]
    assert parameters["VpcId"] == values["SCL_VPC_ID"]
    assert parameters["PublicSubnetId"] == values["SCL_VPC_PUBLIC_SUBNET_IDS"].split(",")[0]
    assert parameters["PrivateSubnetIds"] == values["SCL_VPC_PRIVATE_SUBNET_IDS"]
    assert parameters["S3PrefixListId"] == values["LPCOA_S3_PREFIX_LIST_ID"]
    assert parameters["IdentityProviderCidr"] == values["LPCOA_IDP_EGRESS_CIDR"]


# ---- 一个网段，几处常量 --------------------------------------------------------------------


def test_the_docker_bridge_and_the_file_service_address_are_the_same_everywhere():
    unit = (REPO / "platform/buildhost/host/lpcoa-build-inputs.service").read_text(encoding="utf-8")
    bound = re.search(r"--bind (\S+)", unit).group(1)
    assert upinput.FILE_SERVICE == f"http://{bound}:8765"
    assert str(upinput.DOCKER_BRIDGE) == "192.0.2.0/24"
    for tool in ("platform/network/network.py", "platform/buildhost/buildhost.py"):
        path = REPO / tool
        if not path.exists():
            continue  # 检出里没有这个工具
        found = re.search(r'^DOCKER_BRIDGE = ipaddress\.ip_network\("([^"]+)"\)', path.read_text(encoding="utf-8"), flags=re.M)
        assert found and found.group(1) == str(upinput.DOCKER_BRIDGE), tool
