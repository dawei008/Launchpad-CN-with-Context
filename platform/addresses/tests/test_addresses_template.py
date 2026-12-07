"""Static checks on the addresses stack (`platform/addresses/addresses.yaml`).

cfn-lint says whether the template is valid; these assertions say whether it is what the
rest of the deployment relies on: exactly three Elastic IPs and nothing else, all kept when
the stack goes (but released when a first creation fails), named after the stack so that the
environment is a matter of the stack name, and published under the output names the COA
identity stack, the Launchpad console NLB template, the Launchpad host template and
addresses.py read.
"""

import re
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
TEMPLATE_PATH = HERE / "addresses.yaml"


def _cfn_multi_constructor(loader: yaml.SafeLoader, tag_suffix: str, node):
    tag = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {tag: value}


class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", _cfn_multi_constructor)


def load(path: Path = TEMPLATE_PATH) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)


def test_the_stack_is_three_elastic_ips_and_nothing_else():
    resources = load()["Resources"]
    assert sorted(resources) == ["ConsoleAddress", "EntryAddress", "HostAddress"]
    for resource in resources.values():
        assert resource["Type"] == "AWS::EC2::EIP"
        assert resource["Properties"]["Domain"] == "vpc"
        assert "Condition" not in resource
        # never bound here: the entry's and the console's load balancers and the Launchpad
        # host stack's association take the allocation
        assert not {"InstanceId", "NetworkInterfaceId"} & set(resource["Properties"])


def test_addresses_outlive_the_stack_but_not_a_failed_first_creation():
    for name, resource in load()["Resources"].items():
        # kept on stack deletion; released when the creation that allocated them rolls back,
        # so a failed first attempt leaves no orphan against the Elastic IP quota
        assert resource["DeletionPolicy"] == "RetainExceptOnCreate", name
        assert resource["UpdateReplacePolicy"] == "Retain", name


def test_names_follow_the_stack_name_and_tell_the_three_addresses_apart():
    resources = load()["Resources"]
    tags = {
        name: {tag["Key"]: tag["Value"] for tag in resource["Properties"]["Tags"]}
        for name, resource in resources.items()
    }
    assert tags["EntryAddress"]["Name"] == {"Fn::Sub": "${AWS::StackName}-coa-entry"}
    assert tags["ConsoleAddress"]["Name"] == {"Fn::Sub": "${AWS::StackName}-launchpad-console"}
    assert tags["EntryAddress"]["lpcoa:address"] == "coa-entry"
    assert tags["ConsoleAddress"]["lpcoa:address"] == "launchpad-console"
    assert tags["HostAddress"]["Name"] == {"Fn::Sub": "${AWS::StackName}-launchpad-host"}
    assert tags["HostAddress"]["lpcoa:address"] == "launchpad-host"
    assert len({str(tag["Name"]) for tag in tags.values()}) == 3


def test_the_environment_is_the_stack_name_and_no_literal_of_one_is_in_the_template():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    body = text.split("\nParameters:", 1)[1]  # the description names the convention
    # no environment, product prefix, account, address or partition is written in
    for literal in ("lpcoa-v3", "coa3", "coa-dev", "launchpad-cn", "arn:aws", "eipalloc-"):
        assert literal not in body, literal
    assert not re.search(r"\b\d{12}\b", text)
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)
    assert not re.search(r"\.amazonaws\.com([^.]|$)", text)
    assert set(load()["Parameters"]) == {"EntryPort", "ConsolePort"}


def test_ports_default_to_8443_and_refuse_the_icp_gated_ones():
    template = load()
    for name in ("EntryPort", "ConsolePort"):
        parameter = template["Parameters"][name]
        assert parameter["Type"] == "Number"
        assert parameter["Default"] == 8443
        # 80 and 443 are below the minimum; 8080 is refused by the rule
        assert parameter["MinValue"] == 1024 and parameter["MaxValue"] == 65535
    assertions = template["Rules"]["PortsAreNotIcpGated"]["Assertions"]
    refused = [a["Assert"]["Fn::Not"][0]["Fn::Equals"] for a in assertions]
    assert refused == [[{"Ref": "EntryPort"}, "8080"], [{"Ref": "ConsolePort"}, "8080"]]


def test_outputs_are_the_three_addresses_their_allocations_and_the_two_origins():
    outputs = load()["Outputs"]
    assert {name: output["Value"] for name, output in outputs.items()} == {
        "EntryIpAddress": {"Fn::GetAtt": "EntryAddress.PublicIp"},
        "EntryAllocationId": {"Fn::GetAtt": "EntryAddress.AllocationId"},
        "EntryOrigin": {"Fn::Sub": "https://${EntryAddress.PublicIp}:${EntryPort}"},
        "ConsoleIpAddress": {"Fn::GetAtt": "ConsoleAddress.PublicIp"},
        "ConsoleAllocationId": {"Fn::GetAtt": "ConsoleAddress.AllocationId"},
        "LaunchpadOrigin": {"Fn::Sub": "https://${ConsoleAddress.PublicIp}:${ConsolePort}"},
        # the host's own address has no origin: nobody is sent to it, it is where calls come from
        "HostIpAddress": {"Fn::GetAtt": "HostAddress.PublicIp"},
        "HostAllocationId": {"Fn::GetAtt": "HostAddress.AllocationId"},
    }
    # values are copied into the products' inputs, never imported: a stack that imports
    # an export pins this one, and both products are redeployable without it
    assert not any("Export" in output for output in outputs.values())


def test_the_launchpad_console_nlb_takes_the_console_address_and_allocates_none():
    nlb = load(REPO / "launchpad/infra/ec2/launchpad-console-nlb.yaml")
    assert {"EipAllocationId", "StaticIpAddress"} <= set(nlb["Parameters"])
    assert "Default" not in nlb["Parameters"]["EipAllocationId"]
    assert not [r for r in nlb["Resources"].values() if r["Type"] == "AWS::EC2::EIP"]
    [mapping] = nlb["Resources"]["LoadBalancer"]["Properties"]["SubnetMappings"]
    assert mapping["AllocationId"] == {"Ref": "EipAllocationId"}


def test_the_launchpad_host_takes_its_own_address_and_a_new_host_stack_allocates_none():
    host = load(REPO / "launchpad/infra/ec2/launchpad-cn-ec2.yaml")
    assert {"HostEipAllocationId", "HostIpAddress"} <= set(host["Parameters"])
    association = host["Resources"]["HostAddressAssociation"]
    assert association["Type"] == "AWS::EC2::EIPAssociation"
    assert association["Properties"]["AllocationId"] == {"Ref": "HostEipAllocationId"}
    # The one Elastic IP left in that template belongs to a host stack that owns its address
    # (no allocation id handed in); it goes when no such stack is left,
    # together with HOST_OUTPUTS being optional in addresses.py.
    eips = {name: r for name, r in host["Resources"].items() if r["Type"] == "AWS::EC2::EIP"}
    assert list(eips) == ["ElasticIp"]
    assert eips["ElasticIp"]["Condition"] == "OwnsHostAddress"
    assert host["Conditions"]["OwnsHostAddress"] == {"Fn::Equals": [{"Ref": "HostEipAllocationId"}, ""]}
    # deploy_cn.py hands the pair in from the config's host_address and never creates a host
    # stack without it
    deploy = (REPO / "launchpad/scripts/deploy_cn.py").read_text()
    assert '"HostEipAllocationId": "allocation_id", "HostIpAddress": "ip_address"' in deploy
    assert "has no host_address: a new host takes its own address" in deploy


def test_the_coa_identity_stack_takes_both_addresses_and_allocates_none():
    entry_address = (REPO / "coa/infra/lib/constructs/cn/entry/entry-address.ts").read_text()
    identity = (REPO / "coa/infra/lib/stacks/foundation/identity-stack.ts").read_text()
    assert "CfnEIP" not in entry_address and "CfnEIP" not in identity
    for key in ("entry_eip_allocation_id", "entry_ip_address", "launchpad_origin"):
        assert f'"{key}"' in identity, key
