"""Static checks on the VPC stack (`platform/network/network.yaml`). Nothing is deployed.

cfn-lint says whether the template is valid (it runs here when it is installed); these
assertions say whether it is what the rest of the deployment relies on: one VPC over two
availability zones with a public and a private subnet in each, one NAT gateway, the two
gateway endpoints and the fifteen interface endpoints under the names the region uses,
nothing reachable from the internet, and the eight outputs network.py reads.
"""

import importlib.util
import ipaddress
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
TEMPLATE_PATH = HERE / "network.yaml"
REGION = "cn-northwest-1"

# The one interface endpoint, as the region names it. Whether a service's name carries the
# `cn.` prefix is not a rule that can be derived: the name was read from the region.
INTERFACE_SERVICES = ["cn.com.amazonaws.cn-northwest-1.execute-api"]
GATEWAY_SERVICES = ["com.amazonaws.cn-northwest-1.dynamodb", "com.amazonaws.cn-northwest-1.s3"]
OUTPUTS = [
    "VpcId", "VpcCidr", "AvailabilityZones", "PublicSubnetIds", "PrivateSubnetIds",
    "PrivateRouteTableIds", "NatEgressCidr", "ExecuteApiVpcEndpointId",
]  # fmt: skip


def _cfn_multi_constructor(loader: yaml.SafeLoader, tag_suffix: str, node):
    tag = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {tag: value}


class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", _cfn_multi_constructor)

def _load_tool():
    spec = importlib.util.spec_from_file_location("network_tool_for_the_template_tests", HERE / "network.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the class is being built
    spec.loader.exec_module(module)
    return module


TEXT = TEMPLATE_PATH.read_text(encoding="utf-8")
TEMPLATE = yaml.load(TEXT, Loader=_CfnLoader)
RESOURCES = TEMPLATE["Resources"]
PARAMETERS = TEMPLATE["Parameters"]


def of_type(resource_type: str) -> dict:
    return {name: res for name, res in RESOURCES.items() if res["Type"] == resource_type}


def flat(value) -> str:
    """Every string inside an intrinsic-function tree, joined: enough to see what a value is built from."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(f"{key} {flat(item)}" for key, item in value.items())
    if isinstance(value, list):
        return " ".join(flat(item) for item in value)
    return str(value)


def service_name(endpoint: dict) -> str:
    """The endpoint's service name in the region the names were read in."""
    name = endpoint["Properties"]["ServiceName"]
    assert set(name) == {"Fn::Sub"}, "the region is the stack's, not written in"
    return name["Fn::Sub"].replace("${AWS::Region}", REGION)


def endpoints(kind: str) -> dict:
    found = {n: r for n, r in of_type("AWS::EC2::VPCEndpoint").items() if r["Properties"]["VpcEndpointType"] == kind}
    assert found, kind
    return found


def default_routes() -> dict:
    return {
        name: route["Properties"]
        for name, route in of_type("AWS::EC2::Route").items()
        if route["Properties"].get("DestinationCidrBlock") == "0.0.0.0/0"
    }


def route_table_of(subnet: str) -> str:
    """The logical name of the route table the subnet is associated with."""
    tables = [
        assoc["Properties"]["RouteTableId"]["Ref"]
        for assoc in of_type("AWS::EC2::SubnetRouteTableAssociation").values()
        if assoc["Properties"]["SubnetId"] == {"Ref": subnet}
    ]
    assert len(tables) == 1, subnet
    return tables[0]


# ---- parameters and names ------------------------------------------------------------------


def test_the_two_parameters_have_no_default():
    assert set(PARAMETERS) == {"EnvName", "VpcCidr"}
    for name, parameter in PARAMETERS.items():
        assert "Default" not in parameter, name


def test_the_environment_name_follows_the_build_hosts_rule():
    buildhost = yaml.load((REPO / "platform/buildhost/buildhost.yaml").read_text(encoding="utf-8"), Loader=_CfnLoader)
    for key in ("Type", "AllowedPattern"):
        assert PARAMETERS["EnvName"][key] == buildhost["Parameters"]["EnvName"][key], key


@pytest.mark.parametrize(
    ("cidr", "accepted"),
    [
        ("10.1.0.0/16", True), ("10.44.0.0/22", True), ("172.20.8.0/21", True), ("192.168.0.0/20", True),
        ("10.0.0.0/15", False), ("10.1.0.0/23", False), ("10.1.0.0/24", False), ("10.1.0.0", False),
        ("10.1.0.7/16", False), ("10.1.0.0/16 ", False), ("", False),
    ],
)  # fmt: skip
def test_the_range_is_between_a_16_and_a_22(cidr, accepted):
    # four /24 subnets are carved out of it: a /22 is exactly four
    assert bool(re.search(PARAMETERS["VpcCidr"]["AllowedPattern"], cidr)) is accepted


def test_no_environment_is_built_into_the_template():
    built = flat([RESOURCES, [output["Value"] for output in TEMPLATE["Outputs"].values()]])
    for word in ("lpcoa-v3", "coa3", "coa-dev", "launchpad-"):
        assert word not in built, word
    assert not re.search(r"\b\d{12}\b", TEXT), "an account id"
    assert "arn:aws" not in TEXT, "a fixed partition"
    assert "cn-north" not in built and "amazonaws.com" not in TEXT, "a fixed region or DNS suffix"


def test_what_the_stack_creates_is_named_and_tagged_with_the_environment():
    untagged = []
    for name, resource in RESOURCES.items():
        if "Tags" not in resource["Properties"]:
            untagged.append(resource["Type"])
            continue
        tags = {tag["Key"]: tag["Value"] for tag in resource["Properties"]["Tags"]}
        assert tags["lpcoa:environment"] == {"Ref": "EnvName"}, name
        assert tags["Name"]["Fn::Sub"].startswith("lpcoa-${EnvName}-"), name
    # the resource types that take no tag
    assert set(untagged) == {
        "AWS::EC2::VPCGatewayAttachment", "AWS::EC2::Route", "AWS::EC2::SubnetRouteTableAssociation",
    }  # fmt: skip
    names = [flat(r["Properties"]["Tags"][0]["Value"]) for r in of_type("AWS::EC2::Subnet").values()]
    assert len(set(names)) == 4, "the four subnets are told apart by name"


def test_no_name_is_fixed_where_a_replacement_would_collide():
    # A security group with a fixed GroupName cannot be replaced by an update.
    for group in of_type("AWS::EC2::SecurityGroup").values():
        assert "GroupName" not in group["Properties"]


# ---- the shape: one VPC, two zones, a public and a private subnet in each ------------------


def test_the_stack_is_exactly_these_resources():
    counts = {}
    for resource in RESOURCES.values():
        counts[resource["Type"]] = counts.get(resource["Type"], 0) + 1
    assert counts == {
        "AWS::EC2::VPC": 1,
        "AWS::EC2::InternetGateway": 1,
        "AWS::EC2::VPCGatewayAttachment": 1,
        "AWS::EC2::Subnet": 4,
        "AWS::EC2::RouteTable": 3,  # one for the public subnets, one for each private subnet
        "AWS::EC2::Route": 3,
        "AWS::EC2::SubnetRouteTableAssociation": 4,
        "AWS::EC2::EIP": 1,
        "AWS::EC2::NatGateway": 1,
        "AWS::EC2::SecurityGroup": 1,
        "AWS::EC2::VPCEndpoint": 3,  # two gateway endpoints and the one interface endpoint
    }
    assert not any("Condition" in resource for resource in RESOURCES.values()), "no switch: one shape only"
    assert "Conditions" not in TEMPLATE
    # everything goes with the stack: nothing the VPC needs is left behind to block its deletion
    assert not any("DeletionPolicy" in resource for resource in RESOURCES.values())


def test_the_vpc_resolves_names():
    vpc = RESOURCES["Vpc"]["Properties"]
    assert vpc["CidrBlock"] == {"Ref": "VpcCidr"}
    # private DNS of the interface endpoints, the service discovery names and the database host
    # names all need both
    assert vpc["EnableDnsSupport"] is True and vpc["EnableDnsHostnames"] is True


def test_two_zones_each_with_a_public_and_a_private_slash_24_computed_from_the_range():
    subnets = of_type("AWS::EC2::Subnet")
    assert sorted(subnets) == ["PrivateSubnet1", "PrivateSubnet2", "PublicSubnet1", "PublicSubnet2"]
    blocks = set()
    for name, subnet in subnets.items():
        properties = subnet["Properties"]
        assert properties["VpcId"] == {"Ref": "Vpc"}
        index, cidr = properties["CidrBlock"]["Fn::Select"]
        # four blocks with eight host bits each, counted from the start of the VPC's own range
        assert cidr == {"Fn::Cidr": [{"Ref": "VpcCidr"}, 4, 8]}, name
        blocks.add(index)
        zone = properties["AvailabilityZone"]
        assert zone == {"Fn::Select": [int(name[-1]) - 1, {"Fn::GetAZs": ""}]}, name
    assert blocks == {0, 1, 2, 3}
    # the public subnets first, as in the VPC of a data-service network stack that owns its VPC
    assert [subnets[n]["Properties"]["CidrBlock"]["Fn::Select"][0] for n in sorted(subnets)] == [2, 3, 0, 1]


def test_a_slash_22_holds_the_four_subnets():
    smallest = ipaddress.ip_network("10.9.4.0/22")
    assert len(list(smallest.subnets(new_prefix=24))) == 4


def test_public_subnets_do_not_hand_out_public_addresses():
    # What is placed there brings its own: the load balancers and the console host take the
    # addresses of the addresses stack. A VPC the operator gives is not asked for it either.
    for name in ("PublicSubnet1", "PublicSubnet2"):
        assert RESOURCES[name]["Properties"].get("MapPublicIpOnLaunch", False) is False


def test_public_subnets_route_to_the_internet_gateway():
    attachment = RESOURCES["InternetGatewayAttachment"]["Properties"]
    assert attachment == {"VpcId": {"Ref": "Vpc"}, "InternetGatewayId": {"Ref": "InternetGateway"}}
    tables = {route_table_of("PublicSubnet1"), route_table_of("PublicSubnet2")}
    routes = [r for r in default_routes().values() if r["RouteTableId"]["Ref"] in tables]
    assert len(routes) == len(tables) == 1
    assert routes[0]["GatewayId"] == {"Ref": "InternetGateway"} and "NatGatewayId" not in routes[0]


def test_private_subnets_route_to_the_one_nat_gateway_and_never_to_the_internet_gateway():
    nat = RESOURCES["NatGateway"]["Properties"]
    assert nat["SubnetId"] == {"Ref": "PublicSubnet1"}
    assert nat["AllocationId"] == {"Fn::GetAtt": "NatAddress.AllocationId"}
    assert RESOURCES["NatAddress"]["Properties"]["Domain"] == "vpc"
    tables = [route_table_of("PrivateSubnet1"), route_table_of("PrivateSubnet2")]
    assert tables == ["PrivateRouteTable1", "PrivateRouteTable2"]
    for table in tables:
        (route,) = [r for r in default_routes().values() if r["RouteTableId"] == {"Ref": table}]
        assert route["NatGatewayId"] == {"Ref": "NatGateway"} and "GatewayId" not in route, table
    assert len(default_routes()) == 3, "no other default route"
    # every route there is, is one of the three default routes
    assert len(of_type("AWS::EC2::Route")) == 3


# ---- endpoints ------------------------------------------------------------------------------


def test_the_one_interface_endpoint_is_execute_api_by_the_regions_name():
    """The data service's API is private: it is reached through this endpoint and no other way.

    Every other call to an AWS service leaves through the NAT gateway. That is also all a VPC the
    operator brings is asked for, so both kinds of environment run in one shape of network.
    """
    found = sorted(service_name(endpoint) for endpoint in endpoints("Interface").values())
    assert found == INTERFACE_SERVICES
    asked = (HERE / "network.py").read_text(encoding="utf-8")
    assert "--execute-api-vpc-endpoint-id" in asked and not re.search(r"--[a-z-]+-vpc-endpoint-id", asked.replace("--execute-api-vpc-endpoint-id", ""))


def test_no_endpoint_takes_over_a_host_name_that_nothing_then_answers():
    """An interface endpoint with private DNS answers for its service's whole domain inside the VPC.

    A host name the product connects to under that domain, served by another endpoint service,
    resolves to nothing unless that other endpoint is there too. With the endpoint for
    `bedrock-agentcore` and none for `bedrock-agentcore.gateway`, the console host cannot find a
    gateway's address.
    """
    tool = _load_tool()
    private_dns = {service_name(endpoint) for endpoint in endpoints("Interface").values() if endpoint["Properties"].get("PrivateDnsEnabled")}
    assert tool.unanswered_host_names(private_dns) == []
    # what the rule sees: the endpoint that takes the domain over, without the one that answers under it
    agentcore, gateway = f"com.amazonaws.{REGION}.bedrock-agentcore", f"com.amazonaws.{REGION}.bedrock-agentcore.gateway"
    (problem,) = tool.unanswered_host_names({*private_dns, agentcore})
    assert agentcore in problem and gateway in problem and ".gateway.bedrock-agentcore." in problem
    assert tool.unanswered_host_names({*private_dns, agentcore, gateway}) == []
    # the gateway's endpoint alone takes over nothing else
    assert tool.unanswered_host_names({*private_dns, gateway}) == []


def test_interface_endpoints_answer_under_the_services_own_names_from_both_private_subnets():
    for name, endpoint in endpoints("Interface").items():
        properties = endpoint["Properties"]
        assert properties["VpcId"] == {"Ref": "Vpc"}, name
        assert properties["PrivateDnsEnabled"] is True, name
        assert properties["SubnetIds"] == [{"Ref": "PrivateSubnet1"}, {"Ref": "PrivateSubnet2"}], name
        assert properties["SecurityGroupIds"] == [{"Ref": "EndpointSecurityGroup"}], name
        assert "PolicyDocument" not in properties, name


def test_the_two_gateway_endpoints_are_on_every_route_table():
    gateways = endpoints("Gateway")
    assert sorted(service_name(endpoint) for endpoint in gateways.values()) == GATEWAY_SERVICES
    tables = sorted(of_type("AWS::EC2::RouteTable"))
    for name, endpoint in gateways.items():
        assert sorted(ref["Ref"] for ref in endpoint["Properties"]["RouteTableIds"]) == tables, name
        assert "SubnetIds" not in endpoint["Properties"] and "PrivateDnsEnabled" not in endpoint["Properties"]


# ---- nothing is reachable from the internet -------------------------------------------------


def test_no_inbound_rule_admits_the_internet():
    assert not of_type("AWS::EC2::SecurityGroupIngress"), "rules are written on the group, where this test reads them"
    rules = [
        (name, rule)
        for name, group in of_type("AWS::EC2::SecurityGroup").items()
        for rule in group["Properties"].get("SecurityGroupIngress", [])
    ]
    for name, rule in rules:
        assert rule.get("CidrIp") != "0.0.0.0/0" and rule.get("CidrIpv6") != "::/0", name
    assert "0.0.0.0/0" not in flat([group["Properties"] for group in of_type("AWS::EC2::SecurityGroup").values()])
    # the one rule there is: HTTPS to the interface endpoints, from inside the VPC
    assert [rule for _, rule in rules] == [
        {
            "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIp": {"Ref": "VpcCidr"},
            "Description": rules[0][1]["Description"],
        }
    ]  # fmt: skip
    assert RESOURCES["EndpointSecurityGroup"]["Properties"]["VpcId"] == {"Ref": "Vpc"}


def test_the_only_address_range_written_in_is_the_default_route():
    literal = set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d+)?", flat(RESOURCES)))
    # 255.255.255.255/32: the rule that stands for "no outbound" on the endpoints' group
    assert literal == {"0.0.0.0/0", "255.255.255.255/32"}


# ---- outputs --------------------------------------------------------------------------------


def test_the_eight_outputs():
    outputs = TEMPLATE["Outputs"]
    assert list(outputs) == OUTPUTS
    values = {name: output["Value"] for name, output in outputs.items()}
    first_then_second = lambda prefix, read: {  # noqa: E731
        "Fn::Join": [",", [read(f"{prefix}1"), read(f"{prefix}2")]]
    }
    assert values == {
        "VpcId": {"Ref": "Vpc"},
        "VpcCidr": {"Fn::GetAtt": "Vpc.CidrBlock"},
        "AvailabilityZones": first_then_second("PublicSubnet", lambda n: {"Fn::GetAtt": f"{n}.AvailabilityZone"}),
        "PublicSubnetIds": first_then_second("PublicSubnet", lambda n: {"Ref": n}),
        "PrivateSubnetIds": first_then_second("PrivateSubnet", lambda n: {"Ref": n}),
        "PrivateRouteTableIds": first_then_second("PrivateRouteTable", lambda n: {"Ref": n}),
        "NatEgressCidr": {"Fn::Sub": "${NatAddress.PublicIp}/32"},
        "ExecuteApiVpcEndpointId": {"Ref": "ExecuteApiEndpoint"},
    }
    # values are copied into the later steps' inputs, never imported: a stack that imports
    # an export pins this one
    assert not any("Export" in output for output in outputs.values())
    assert service_name(RESOURCES["ExecuteApiEndpoint"]).endswith(".execute-api")


def test_the_subnet_lists_follow_the_zone_list():
    # the first of each list is in the first zone: the public and the private subnet of one zone
    for kind in ("Public", "Private"):
        for position in (1, 2):
            zone = RESOURCES[f"{kind}Subnet{position}"]["Properties"]["AvailabilityZone"]
            assert zone["Fn::Select"][0] == position - 1


def test_the_tool_reads_the_outputs_and_the_stack_name_the_template_has():
    spec = importlib.util.spec_from_file_location("network_for_template_test", HERE / "network.py")
    network = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(network)
    assert list(network.OUTPUTS) == OUTPUTS
    env_pattern = PARAMETERS["EnvName"]["AllowedPattern"].strip("^$")
    assert network.STACK_NAME.pattern == f"lpcoa-({env_pattern})-vpc"


# ---- the template as a document -------------------------------------------------------------


def test_the_template_fits_an_inline_template_body():
    # network.py passes it as --template-body, which CloudFormation limits to 51,200 bytes
    assert len(TEXT.encode("utf-8")) < 51_200


def test_every_reference_resolves():
    known = set(RESOURCES) | set(PARAMETERS)
    pseudo = {"AWS::AccountId", "AWS::Region", "AWS::Partition", "AWS::URLSuffix", "AWS::StackName"}

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "Ref":
                    assert value in known | pseudo, value
                elif key == "Fn::GetAtt":
                    assert (value if isinstance(value, str) else value[0]).split(".")[0] in RESOURCES, value
                elif key == "Fn::Sub" and isinstance(value, str):
                    for name in re.findall(r"\$\{([^!}][^}]*)\}", value):
                        assert name.split(".")[0] in known | pseudo, name
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk({"Resources": RESOURCES, "Outputs": TEMPLATE["Outputs"]})
    for name, resource in RESOURCES.items():
        dependencies = resource.get("DependsOn", [])
        for dependency in dependencies if isinstance(dependencies, list) else [dependencies]:
            assert dependency in RESOURCES, name


def test_cfn_lint_when_it_is_installed():
    api = pytest.importorskip("cfnlint.api", reason="cfn-lint is not installed here; the assertions above stand in")
    matches = api.lint(TEXT, regions=[REGION])
    assert not [json.dumps(str(match)) for match in matches]
