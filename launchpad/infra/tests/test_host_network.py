"""The host stack creates no network: it is given a VPC, one public subnet and two private
ones by id, and makes only its two security groups, its role and the instance there.

`infra/ec2/launchpad-cn-ec2.yaml` is read as it is: no resource of a network type, four
required parameters, both security groups and the instance placed by them, and the
interceptor's group letting out S3 and the policy engine and nothing else.
"""

import json
import re

from test_ec2_template import TEMPLATE_PATH, _load

#: the network resources of a host stack that owns its network: logical id → type.
#: None of these names is a resource of the template.
OWNED_NETWORK = {
    "Vpc": "AWS::EC2::VPC",
    "InternetGateway": "AWS::EC2::InternetGateway",
    "InternetGatewayAttachment": "AWS::EC2::VPCGatewayAttachment",
    "PublicSubnet": "AWS::EC2::Subnet",
    "PublicRouteTable": "AWS::EC2::RouteTable",
    "DefaultRoute": "AWS::EC2::Route",
    "PublicSubnetRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetA": "AWS::EC2::Subnet",
    "PolicyPrivateSubnetB": "AWS::EC2::Subnet",
    "PolicyPrivateRouteTable": "AWS::EC2::RouteTable",
    "PolicyPrivateSubnetARouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetBRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyS3GatewayEndpoint": "AWS::EC2::VPCEndpoint",
}
#: every resource type that IS network, whoever owns it: the template holds none
NETWORK_TYPES = {
    "AWS::EC2::VPC", "AWS::EC2::VPCCidrBlock", "AWS::EC2::Subnet", "AWS::EC2::RouteTable",
    "AWS::EC2::Route", "AWS::EC2::SubnetRouteTableAssociation", "AWS::EC2::InternetGateway",
    "AWS::EC2::EgressOnlyInternetGateway", "AWS::EC2::VPCGatewayAttachment",
    "AWS::EC2::NatGateway", "AWS::EC2::VPCEndpoint", "AWS::EC2::NetworkAcl",
    "AWS::EC2::NetworkAclEntry", "AWS::EC2::SubnetNetworkAclAssociation",
    "AWS::EC2::DHCPOptions", "AWS::EC2::VPCDHCPOptionsAssociation",
    "AWS::EC2::VPCPeeringConnection", "AWS::EC2::TransitGatewayAttachment",
}
NETWORK_PARAMETERS = ("VpcId", "PublicSubnetId", "PrivateSubnetIds", "S3PrefixListId")

VPC = "vpc-0123456789abcdef0"
PUBLIC_SUBNET = "subnet-0123456789abcdef0"
PRIVATE_SUBNETS = ("subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb")
S3_PREFIX_LIST = "pl-0123456789abcdef0"


def test_the_host_template_creates_no_network_resource():
    template = _load()
    network = {name: r["Type"] for name, r in template["Resources"].items()
               if r["Type"] in NETWORK_TYPES}
    assert network == {}, network
    assert not set(OWNED_NETWORK) & set(template["Resources"])
    # ... and nothing in it speaks of one of its own: no CIDR of a VPC, no zone lookup
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "GetAZs" not in text and "CidrBlock" not in text


def test_the_network_is_four_parameters_without_a_default():
    parameters = _load()["Parameters"]
    for name in NETWORK_PARAMETERS:
        assert "Default" not in parameters[name], name
        assert parameters[name]["Type"] == "String", name
    shapes = {name: re.compile(parameters[name]["AllowedPattern"]) for name in NETWORK_PARAMETERS}
    assert shapes["VpcId"].fullmatch(VPC) and not shapes["VpcId"].fullmatch(PUBLIC_SUBNET)
    assert shapes["PublicSubnetId"].fullmatch(PUBLIC_SUBNET)
    assert not shapes["PublicSubnetId"].fullmatch(",".join(PRIVATE_SUBNETS))
    assert shapes["S3PrefixListId"].fullmatch(S3_PREFIX_LIST)
    assert not shapes["S3PrefixListId"].fullmatch("0.0.0.0/0")
    # exactly two private subnets: the function's two zones, and the two ids of the denial
    two = shapes["PrivateSubnetIds"]
    assert two.fullmatch(",".join(PRIVATE_SUBNETS))
    for refused in (PRIVATE_SUBNETS[0], ",".join((*PRIVATE_SUBNETS, PUBLIC_SUBNET)), "",
                    ", ".join(PRIVATE_SUBNETS), PRIVATE_SUBNETS[0] + ","):
        assert not two.fullmatch(refused), refused


def test_no_parameter_or_condition_says_whether_the_stack_owns_its_network():
    """One shape. A host stack that owns its network is told apart by what it HAS (an
    AWS::EC2::VPC among its resources) and converted, never by a switch in the template."""
    template = _load()
    assert set(template["Conditions"]) == {
        "UseTls", "UseEntryCertificate", "HasIdentityProviderCidr", "UseUnifiedSignIn",
        "UseIdentityDirectory", "UseDataPages", "HasEnvName", "OwnsHostAddress",
        "HostAddressGiven", "UsePolicyPrincipalKey", "HasModelKeyParameter",
    }
    used = json.dumps([template["Conditions"], template.get("Rules")])
    for name in NETWORK_PARAMETERS:
        assert f'"{name}"' not in used, name


def test_the_security_groups_and_the_instance_are_placed_by_the_parameters():
    resources = _load()["Resources"]
    for group in ("ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup"):
        assert resources[group]["Properties"]["VpcId"] == {"Ref": "VpcId"}, group
    [interface] = resources["Instance"]["Properties"]["NetworkInterfaces"]
    assert interface["SubnetId"] == {"Ref": "PublicSubnetId"}
    # the instance asks for its public address itself: the subnet need not assign one
    assert interface["AssociatePublicIpAddress"] is True
    assert "DependsOn" not in resources["Instance"]
    assert "DependsOn" not in resources["ElasticIp"]


def test_the_interceptor_gets_out_to_s3_and_to_the_engine_and_nowhere_else():
    """The subnets it runs in are not this stack's and may route to the Internet, so the
    security group is what confines it: HTTPS to the S3 prefix list only, and the engine's
    two ports on the host. No rule of the group names an address range."""
    resources = _load()["Resources"]
    group = resources["PolicyInterceptorSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in group
    [https] = group["SecurityGroupEgress"]
    assert {k: v for k, v in https.items() if k != "Description"} == {
        "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
        "DestinationPrefixListId": {"Ref": "S3PrefixListId"},
    }
    rules = {name: r["Properties"] for name, r in resources.items()
             if r["Type"] in ("AWS::EC2::SecurityGroupEgress", "AWS::EC2::SecurityGroupIngress")
             and {"Ref": "PolicyInterceptorSecurityGroup"} in r["Properties"].values()}
    assert set(rules) == {"PolicyInterceptorToEngineEgress", "PolicyEngineFromInterceptorIngress"}
    for properties in (https, *rules.values()):
        assert not {"CidrIp", "CidrIpv6"} & set(properties), properties
    # the pair between the interceptor and the host: the engine's two ports, group to group
    for properties in rules.values():
        assert (properties["FromPort"], properties["ToPort"]) == (7443, 7444)
    assert rules["PolicyInterceptorToEngineEgress"]["DestinationSecurityGroupId"] == {
        "Ref": "ConsoleSecurityGroup"}
    assert rules["PolicyEngineFromInterceptorIngress"]["GroupId"] == {
        "Ref": "ConsoleSecurityGroup"}
