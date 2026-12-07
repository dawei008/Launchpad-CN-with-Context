"""Where a host is placed: the deployment config names the VPC, the public subnet, the
interceptor's two private subnets and the S3 prefix list, and scripts/deploy_cn.py places
every stack by them. The host stack creates no network and is asked for none."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.test_cn_distribution import (
    NETWORK,
    REPO,
    SUBNET_ZONES,
    config,
    describe_subnets,
    module,
)

VPC, PUBLIC = NETWORK["VpcId"], NETWORK["PublicSubnetId"]
PRIVATE_A, PRIVATE_B = NETWORK["PrivateSubnetIds"].split(",")


@pytest.fixture
def deploy():
    return module(REPO / "scripts/deploy_cn.py")


def _read(deploy, tmp_path, **changed):
    path, cfg = config(tmp_path)
    for key, value in changed.items():
        if value is None:
            cfg["parameters"].pop(key)
        else:
            cfg["parameters"][key] = value
    path.write_text(json.dumps(cfg))
    return deploy.read_config(path)


def test_a_config_with_the_four_network_parameters_is_read(tmp_path, deploy):
    cfg = _read(deploy, tmp_path)
    assert {key: cfg["parameters"][key] for key in NETWORK} == NETWORK
    # they are parameters of the host template, by the same names
    assert set(deploy.NETWORK_PARAMETERS) == set(NETWORK) <= deploy.host_template_parameters()
    sent = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(cfg)}
    assert {key: sent[key] for key in NETWORK} == NETWORK
    # no switch says whether the stack owns a network: the template has none to own
    assert "PolicyInterceptorNetwork" not in sent
    assert "PolicyInterceptorNetwork" not in deploy.host_template_parameters()


@pytest.mark.parametrize("key", list(NETWORK))
def test_a_config_without_one_of_them_is_refused_when_it_is_read(tmp_path, deploy, key):
    """Each of the four, absent or empty: said at once, by name, before any AWS call —
    not by CloudFormation when the stack is created."""
    for absent in (None, ""):
        with pytest.raises(ValueError, match=rf"Missing parameters\.{key}: .*creates no network"):
            _read(deploy, tmp_path, **{key: absent})


@pytest.mark.parametrize(("key", "value"), [
    ("VpcId", "subnet-0123456789abcdef0"), ("VpcId", "YOUR_VPC_ID"),
    ("PublicSubnetId", "vpc-0123456789abcdef0"),
    ("PublicSubnetId", f"{PUBLIC},{PRIVATE_A}"),
    ("PrivateSubnetIds", PRIVATE_A), ("PrivateSubnetIds", f"{PRIVATE_A}, {PRIVATE_B}"),
    ("PrivateSubnetIds", f"{PRIVATE_A},{PRIVATE_B},{PUBLIC}"),
    ("PrivateSubnetIds", [PRIVATE_A, PRIVATE_B]),
    ("S3PrefixListId", "0.0.0.0/0"), ("S3PrefixListId", "com.amazonaws.cn-northwest-1.s3"),
])
def test_a_value_of_another_shape_is_refused(tmp_path, deploy, key, value):
    with pytest.raises(ValueError, match=rf"parameters\.{key} must be"):
        _read(deploy, tmp_path, **{key: value})


@pytest.mark.parametrize("private", [f"{PRIVATE_A},{PRIVATE_A}", f"{PUBLIC},{PRIVATE_B}"])
def test_the_interceptors_subnets_are_two_and_neither_is_the_hosts(tmp_path, deploy, private):
    with pytest.raises(ValueError, match="two different subnets, neither of them"):
        _read(deploy, tmp_path, PrivateSubnetIds=private)


def test_the_config_of_a_deployed_environment_still_loads_without_them(tmp_path, deploy):
    """A config is tied to its state file and stays as it was written: read to update the
    stacks of an environment that exists (`deployed=True`), it is not asked what a NEW
    host needs. A host is never created from it."""
    path, cfg = config(tmp_path)
    for key in NETWORK:
        cfg["parameters"].pop(key)
    path.write_text(json.dumps(cfg))
    assert not set(NETWORK) & set(deploy.read_config(path, deployed=True)["parameters"])
    with pytest.raises(ValueError, match="Missing parameters.VpcId"):
        deploy.read_config(path)


# ─── read back from the account before anything is created ─────────────────────────


def _ec2(**kwargs):
    return SimpleNamespace(describe_subnets=describe_subnets(**kwargs))


def test_the_zone_of_the_host_is_the_zone_of_the_public_subnet(tmp_path, deploy):
    cfg = _read(deploy, tmp_path)
    found = deploy.require_network(_ec2(), cfg)
    assert found == {
        "vpc_id": NETWORK["VpcId"], "public_subnet": PUBLIC, "zone": SUBNET_ZONES[PUBLIC],
        "private_subnets": {PRIVATE_A: "cn-northwest-1a", PRIVATE_B: "cn-northwest-1b"},
        "s3_prefix_list": NETWORK["S3PrefixListId"],
    }
    # ... whichever zone that is: nothing assumes the first zone of the region
    moved = deploy.require_network(
        _ec2(zones={**SUBNET_ZONES, PUBLIC: "cn-northwest-1c"}), cfg)
    assert moved["zone"] == "cn-northwest-1c"


def test_a_subnet_that_does_not_exist_or_is_another_vpcs_is_refused(tmp_path, deploy):
    cfg = _read(deploy, tmp_path)
    known = {k: v for k, v in SUBNET_ZONES.items() if k != PRIVATE_B}
    with pytest.raises(RuntimeError, match=f"does not exist.*{PRIVATE_B}"):
        deploy.require_network(_ec2(zones=known), cfg)
    with pytest.raises(RuntimeError, match=rf"not a subnet of parameters\.VpcId \({VPC}\)"):
        deploy.require_network(_ec2(vpc="vpc-0fedcba9876543210"), cfg)


def test_the_interceptors_two_subnets_are_in_two_zones(tmp_path, deploy):
    cfg = _read(deploy, tmp_path)
    same = {**SUBNET_ZONES, PRIVATE_B: SUBNET_ZONES[PRIVATE_A]}
    with pytest.raises(RuntimeError, match="are both in cn-northwest-1a"):
        deploy.require_network(_ec2(zones=same), cfg)


def test_a_resumed_host_stack_must_be_in_the_network_the_config_names(tmp_path, deploy):
    cfg = _read(deploy, tmp_path)
    recorded = {**cfg["parameters"], **deploy.host_address_parameters(cfg),
                "EnvName": cfg["environment"], "PolicyPrincipalSigningKey": "true"}

    def stack(**changed):
        return {"Parameters": [{"ParameterKey": k, "ParameterValue": str(v)}
                               for k, v in {**recorded, **changed}.items()]}

    deploy.validate_host_resume(cfg, stack())
    for key, other in (("VpcId", "vpc-0fedcba9876543210"),
                       ("PublicSubnetId", "subnet-0fedcba9876543210"),
                       ("PrivateSubnetIds", f"{PRIVATE_B},{PRIVATE_A}"),
                       ("S3PrefixListId", "pl-0fedcba9876543210")):
        with pytest.raises(RuntimeError, match=f"parameters changed: {key}"):
            deploy.validate_host_resume(cfg, stack(**{key: other}))
