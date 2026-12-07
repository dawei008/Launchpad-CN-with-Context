"""scripts/host_stack_update.py --owned-network: a host stack that owns its network is
moved onto this release's template in two updates, `retain` and `release`, without
replacing a security group or the instance.

Where the change sets in these tests come from. `fixtures/host_network_conversion/` holds
what CloudFormation really answered for exactly this conversion on a small stack of the
host stack's shape (ids and addresses replaced): `retain.json` for the first step,
`release.json` (the plain reading) and `release-with-property-values.json` (the same change
set read with IncludePropertyValues) for the second — the template of that second step
also changed the interceptor group's HTTPS rule, as this release's does — and
`real-replacement*.json` for an update that really replaces a security group. That stack
had both kinds of host in it (one whose Elastic IP is the stack's own, one whose address
is handed in) and one private subnet; `readings()` takes the rows of one host and adds the
second private subnet's two rows, each copied from the recorded row of the first.

CloudFormation, EC2 and S3 are hand-built fakes; the script's own waiting runs against them.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from tests.test_cn_distribution import REPO, HostStateWorld, config, module

FIXTURES = Path(__file__).parent / "fixtures" / "host_network_conversion"
#: The template of a host stack that owns its network, as such a stack holds it: the
#: thirteen network resources, what names them, and the things a line editor has to get
#: past — a comment between a name and its keys, a resource written on one line's worth of
#: keys, a resource that is retained already.
OWNING_TEMPLATE = """\
AWSTemplateFormatVersion: "2010-09-09"
Description: A console host that owns its network.

Parameters:
  EnvName:
    Type: String
  AllowedCidr:
    Type: String
  PolicyInterceptorNetwork:
    Type: String
    Default: "false"

Conditions:
  UsePolicyInterceptorNetwork: !Equals [!Ref PolicyInterceptorNetwork, "true"]

Resources:
  Vpc:
    Type: AWS::EC2::VPC
    Properties:
      CidrBlock: 10.44.0.0/16

  InternetGateway:
    Type: AWS::EC2::InternetGateway

  InternetGatewayAttachment:
    Type: AWS::EC2::VPCGatewayAttachment
    Properties:
      InternetGatewayId: !Ref InternetGateway
      VpcId: !Ref Vpc

  PublicSubnet:
    Type: AWS::EC2::Subnet
    Properties:
      CidrBlock: 10.44.0.0/24
      VpcId: !Ref Vpc

  PublicRouteTable:
    Type: AWS::EC2::RouteTable
    Properties:
      VpcId: !Ref Vpc

  DefaultRoute:
    Type: AWS::EC2::Route
    DependsOn: InternetGatewayAttachment
    Properties:
      DestinationCidrBlock: 0.0.0.0/0
      GatewayId: !Ref InternetGateway
      RouteTableId: !Ref PublicRouteTable

  PublicSubnetRouteTableAssociation:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Properties:
      RouteTableId: !Ref PublicRouteTable
      SubnetId: !Ref PublicSubnet

  ConsoleSecurityGroup:
    Type: AWS::EC2::SecurityGroup
    Properties:
      GroupDescription: console
      VpcId: !Ref Vpc

  PolicyPrivateSubnetA:
    Type: AWS::EC2::Subnet
    Condition: UsePolicyInterceptorNetwork
    Properties:
      CidrBlock: 10.44.10.0/24
      VpcId: !Ref Vpc

  PolicyPrivateSubnetB:
    Type: AWS::EC2::Subnet
    Condition: UsePolicyInterceptorNetwork
    Properties:
      CidrBlock: 10.44.11.0/24
      VpcId: !Ref Vpc

  PolicyPrivateRouteTable:
    # local route only: the interceptor reaches the host and, through the endpoint, S3
    Type: AWS::EC2::RouteTable
    Condition: UsePolicyInterceptorNetwork
    Properties:
      VpcId: !Ref Vpc

  PolicyPrivateSubnetARouteTableAssociation:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Condition: UsePolicyInterceptorNetwork
    Properties: {RouteTableId: !Ref PolicyPrivateRouteTable, SubnetId: !Ref PolicyPrivateSubnetA}

  PolicyPrivateSubnetBRouteTableAssociation:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Condition: UsePolicyInterceptorNetwork
    Properties: {RouteTableId: !Ref PolicyPrivateRouteTable, SubnetId: !Ref PolicyPrivateSubnetB}

  PolicyS3GatewayEndpoint:
    Type: AWS::EC2::VPCEndpoint
    Condition: UsePolicyInterceptorNetwork
    Properties:
      VpcId: !Ref Vpc
      VpcEndpointType: Gateway
      ServiceName: !Sub "com.amazonaws.${AWS::Region}.s3"
      RouteTableIds:
        - !Ref PolicyPrivateRouteTable

  PolicyInterceptorSecurityGroup:
    Type: AWS::EC2::SecurityGroup
    Condition: UsePolicyInterceptorNetwork
    Properties:
      GroupDescription: interceptor
      VpcId: !Ref Vpc

  PolicyPrincipalKey:
    Type: AWS::KMS::Key
    DeletionPolicy: Retain
    UpdateReplacePolicy: Retain
    Properties:
      KeySpec: ECC_NIST_P256

  Instance:
    Type: AWS::EC2::Instance
    DependsOn:
      - DefaultRoute
      - PublicSubnetRouteTableAssociation
    Properties:
      NetworkInterfaces:
        - DeviceIndex: "0"
          GroupSet:
            - !Ref ConsoleSecurityGroup
          SubnetId: !Ref PublicSubnet

Outputs:
  PolicySubnetIds:
    Condition: UsePolicyInterceptorNetwork
    Value: !Join [",", [!Ref PolicyPrivateSubnetA, !Ref PolicyPrivateSubnetB]]
"""
ACCOUNT = "123456789012"
HOST = f"arn:aws-cn:cloudformation:cn-northwest-1:{ACCOUNT}:stack/launchpad-cn-ec2-lab/0a1b"
S3_LIST = "pl-0123456789abcdef0"
#: the thirteen as a stack holds them: logical id → physical id
OWNED = {
    "Vpc": "vpc-0123456789abcdef0", "InternetGateway": "igw-0123456789abcdef0",
    "InternetGatewayAttachment": "IGW|vpc-0123456789abcdef0",
    "PublicSubnet": "subnet-0123456789abcdef0", "PublicRouteTable": "rtb-0123456789abcdef0",
    "DefaultRoute": "rtb-0123456789abcdef0|0.0.0.0/0",
    "PublicSubnetRouteTableAssociation": "rtbassoc-0123456789abcdef0",
    "PolicyPrivateSubnetA": "subnet-0aaaaaaaaaaaaaaaa",
    "PolicyPrivateSubnetB": "subnet-0bbbbbbbbbbbbbbbb",
    "PolicyPrivateRouteTable": "rtb-0aaaaaaaaaaaaaaaa",
    "PolicyPrivateSubnetARouteTableAssociation": "rtbassoc-0aaaaaaaaaaaaaaaa",
    "PolicyPrivateSubnetBRouteTableAssociation": "rtbassoc-0bbbbbbbbbbbbbbbb",
    "PolicyS3GatewayEndpoint": "vpce-0123456789abcdef0",
}
GROUPS = {"ConsoleSecurityGroup": "sg-0123456789abcdef0",
          "PolicyInterceptorSecurityGroup": "sg-0cccccccccccccccc"}
#: the rules between the groups, resources of their own: the plain reading lists them
RULES = {"PolicyInterceptorToEngineEgress": "AWS::EC2::SecurityGroupEgress",
         "PolicyEngineFromInterceptorIngress": "AWS::EC2::SecurityGroupIngress",
         "IdentityProviderIngress": "AWS::EC2::SecurityGroupIngress"}
#: how CloudFormation ends its refusal of a stack policy that names what the stack lacks
UNKNOWN_LOGICAL_ID = ("stack policies can only be applied to logical ids referenced in the "
                      "template")
SHAPES = ("the stack's own Elastic IP", "an address handed in")


@pytest.fixture
def update():
    return module(REPO / "scripts/host_stack_update.py")


@pytest.fixture(autouse=True)
def no_waiting(update, monkeypatch):
    polls = iter(range(200))

    def sleep(_):
        next(polls)  # StopIteration: the script waited 200 times — a loop that does not end

    monkeypatch.setattr(update.time, "sleep", sleep)


# ─── the recorded change sets, for a host stack of either shape ────────────────────────


def _recorded(name: str) -> list[dict]:
    return [row["ResourceChange"] for row in json.loads((FIXTURES / name).read_text())["Changes"]]


def _like(rows: list[dict], logical: str, as_logical: str, **changed) -> dict:
    """A copy of the recorded row of `logical` under another logical id."""
    [row] = [r for r in rows if r["LogicalResourceId"] == logical]
    return {**copy.deepcopy(row), "LogicalResourceId": as_logical, **changed}


def _one_host(rows: list[dict], shape: str) -> list[dict]:
    """The recorded rows of ONE of the two hosts, under the names a host stack uses."""
    drop, rename = (("InstanceGiven", "HostAddressAssociation"), {}) if shape == SHAPES[0] else (
        ("Instance", "ElasticIpAssociation"), {"InstanceGiven": "Instance"})
    kept = copy.deepcopy([r for r in rows if r["LogicalResourceId"] not in drop])
    for row in kept:
        row["LogicalResourceId"] = rename.get(row["LogicalResourceId"], row["LogicalResourceId"])
        for detail in row.get("Details") or []:
            if detail.get("CausingEntity") in rename:
                detail["CausingEntity"] = rename[detail["CausingEntity"]]
    return kept


def _second_private_subnet(rows: list[dict]) -> list[dict]:
    """The recorded stack had one private subnet; a host stack has two."""
    return [
        _like(rows, "PolicyPrivateSubnetA", "PolicyPrivateSubnetB"),
        _like(rows, "PolicyPrivateSubnetARouteTableAssociation",
              "PolicyPrivateSubnetBRouteTableAssociation"),
    ]


def _detail(name, source, *, entity=None, recreation="Never", evaluation="Static", **target):
    row = {"Target": {"Attribute": "Properties", "Name": name, "RequiresRecreation": recreation,
                      **target},
           "Evaluation": evaluation, "ChangeSource": source}
    return row | ({"CausingEntity": entity} if entity else {})


def readings(shape: str) -> tuple[list[dict], list[dict]]:
    """(plain, property-level) for the release step of a host stack of `shape`."""
    plain, valued = _recorded("release.json"), _recorded("release-with-property-values.json")
    return (_one_host(plain, shape) + _second_private_subnet(plain),
            _one_host(valued, shape) + _second_private_subnet(valued))


def _in_place(valued: list[dict]) -> dict:
    """The one row of the property-level reading that is not a removal."""
    [row] = [r for r in valued if r["Action"] != "Remove"]
    return row


def retain_rows() -> list[dict]:
    recorded = _recorded("retain.json")
    return recorded + _second_private_subnet(recorded)


def test_the_recorded_readings_are_what_this_file_says_they_are():
    """The plain reading calls both security groups, both instances, both associations and
    the two rules between the groups replaced, and the role's policy modified; the
    property-level reading of the same change set lists the removals only."""
    plain, valued = _recorded("release.json"), _recorded("release-with-property-values.json")
    replaced = {r["LogicalResourceId"] for r in plain if r.get("Replacement") == "True"}
    assert replaced == {
        "ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup", "Instance", "InstanceGiven",
        "ElasticIpAssociation", "HostAddressAssociation", "PolicyInterceptorToEngineEgress",
        "PolicyEngineFromInterceptorIngress", "IdentityProviderIngress"}
    [policy] = [r for r in plain if r["LogicalResourceId"] == "HostRoleRunsCode"]
    assert policy["Replacement"] == "False"
    removals = [r for r in valued if r["Action"] == "Remove"]
    assert {r["PolicyAction"] for r in removals} == {"Retain"}
    assert {r["LogicalResourceId"] for r in removals} == {
        r["LogicalResourceId"] for r in plain if r["Action"] == "Remove"}
    # beside the removals that reading holds ONE row: the interceptor group's HTTPS rule,
    # changed in place — while the plain reading calls the same group replaced. The role's
    # policy, whose text only names a parameter now, is not in it at all.
    rule = _in_place(valued)
    assert (rule["LogicalResourceId"], rule["Replacement"]) == (
        "PolicyInterceptorSecurityGroup", "False")
    assert {d["Target"]["Name"] for d in rule["Details"]} == {"SecurityGroupEgress"}
    assert {d["Target"]["RequiresRecreation"] for d in rule["Details"]} == {"Never"}
    warning = json.loads((FIXTURES / "release-with-property-values.json").read_text())[
        "StatusReason"]
    assert "was not reflected in the property-level result" in warning


# ─── the account ──────────────────────────────────────────────────────────────────────


class Account:
    """CloudFormation, EC2 and S3 as the conversion sees them."""

    def __init__(self, shape: str = SHAPES[0]):
        self.shape = shape
        self.world = HostStateWorld()
        self.world.protected_instances.add("i-host")
        own = shape == SHAPES[0]
        self.types = {
            **{logical: kind for logical, kind in OWNED_TYPES.items()},
            "ConsoleSecurityGroup": "AWS::EC2::SecurityGroup",
            "PolicyInterceptorSecurityGroup": "AWS::EC2::SecurityGroup",
            "Instance": "AWS::EC2::Instance", "InstanceRole": "AWS::IAM::Role",
            "HostRoleRunsCode": "AWS::IAM::ManagedPolicy",
            **RULES,
            ("ElasticIpAssociation" if own else "HostAddressAssociation"):
                "AWS::EC2::EIPAssociation",
            **({"ElasticIp": "AWS::EC2::EIP"} if own else {}),
        }
        self.physical = {**OWNED, **GROUPS, "Instance": "i-host", "InstanceRole": "role",
                         "HostRoleRunsCode": "arn:aws-cn:iam::1:policy/p",
                         **{rule: f"rule-of-{rule}" for rule in RULES},
                         ("ElasticIpAssociation" if own else "HostAddressAssociation"):
                             "eipassoc-0123456789abcdef0",
                         **({"ElasticIp": "192.0.2.10"} if own else {})}
        parameters = {
            "EnvName": "lab", "AmiId": "ami-0123456789abcdef0", "AllowedCidr": "192.0.2.1/32",
            "DataVolumeId": "vol-0123456789abcdef0", "CodeBucket": "bucket",
            "GitCommit": "0" * 40, "ConsolePasswordParameter": "p",
            "PolicyInterceptorNetwork": "true", "PolicyPrincipalSigningKey": "true",
            **({} if own else {"HostEipAllocationId": "eipalloc-0123456789abcdef0",
                               "HostIpAddress": "192.0.2.10"}),
        }
        self.stack = {
            "StackName": "launchpad-cn-ec2-lab", "StackId": HOST, "StackStatus": "UPDATE_COMPLETE",
            "EnableTerminationProtection": True,
            "Parameters": [{"ParameterKey": k, "ParameterValue": v}
                           for k, v in parameters.items()],
        }
        self.template = OWNING_TEMPLATE
        self.plain, self.valued = readings(shape)
        self.note = "[WARN] --include-property-values option can return incomplete ChangeSet " \
                    "data because: a resource replacement detected by the standard change " \
                    "set was not reflected in the property-level result."
        self.status, self.reason = "CREATE_COMPLETE", ""
        self.calls: list[str] = []
        self.requests: list[dict] = []
        self.uploads: list[str] = []
        self.policy: dict | None = None
        self.policy_sticks = True
        self.policies_sent: list[dict] = []
        self.progress: list[str] = []
        self.outcome = ["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE"]
        self.failed: list[tuple] = []
        self.token = None
        self.declared: list[dict] | None = None
        #: EC2's side
        self.launch_time = "2026-11-30 08:00:00+00:00"
        self.interfaces = ["eni-0123456789abcdef0"]
        self.prefix_lists = {S3_LIST: "com.amazonaws.cn-northwest-1.s3"}
        self.endpoint_state = "available"
        self.route_state = "active"

    # ── cloudformation ──
    def describe_stacks(self, StackName):
        assert StackName == HOST
        if self.progress:
            self.stack["StackStatus"] = (self.progress.pop(0) if len(self.progress) > 1
                                         else self.progress[0])
        return {"Stacks": [self.stack]}

    def describe_stack_events(self, StackName, NextToken=None):
        rows = [{"StackId": HOST, "ClientRequestToken": self.token,
                 "LogicalResourceId": logical, "ResourceType": kind, "ResourceStatus": status,
                 "ResourceStatusReason": reason, "PhysicalResourceId": "x"}
                for logical, kind, status, reason in reversed(self.failed)]
        if len(self.progress) == 1:
            rows.insert(0, {"StackId": HOST, "ClientRequestToken": self.token,
                            "LogicalResourceId": "launchpad-cn-ec2-lab",
                            "ResourceType": "AWS::CloudFormation::Stack",
                            "ResourceStatus": self.stack["StackStatus"],
                            "PhysicalResourceId": HOST})
        return {"StackEvents": rows}

    def list_stack_resources(self, StackName, NextToken=None):
        rows = [{"LogicalResourceId": k, "PhysicalResourceId": v, "ResourceType": self.types[k]}
                for k, v in self.physical.items()]
        if NextToken:
            return {"StackResourceSummaries": rows[5:]}
        return {"StackResourceSummaries": rows[:5], "NextToken": "more"}

    def get_template(self, StackName, TemplateStage):
        assert (StackName, TemplateStage) == (HOST, "Original")
        return {"TemplateBody": self.template}

    def describe_stack_resource(self, StackName, LogicalResourceId):
        assert (StackName, LogicalResourceId) == (HOST, "Instance")
        return {"StackResourceDetail": {"PhysicalResourceId": self.physical["Instance"]}}

    def get_template_summary(self, TemplateURL):
        if self.declared is not None:
            return {"Parameters": self.declared}
        import yaml

        class Loader(yaml.SafeLoader):
            pass

        Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
        declared = yaml.load(self.uploads[-1], Loader=Loader)["Parameters"]  # noqa: S506
        return {"Parameters": [
            {"ParameterKey": k, **({"DefaultValue": str(v["Default"])} if "Default" in v else {})}
            for k, v in declared.items()]}

    def create_change_set(self, **kwargs):
        self.calls.append("create")
        self.requests.append(kwargs)

    def describe_change_set(self, StackName, ChangeSetName, NextToken=None,
                            IncludePropertyValues=False):
        assert ChangeSetName == self.requests[-1]["ChangeSetName"]
        rows = [{"Type": "Resource", "ResourceChange": row}
                for row in (self.valued if IncludePropertyValues else self.plain)]
        if NextToken:
            return {"Status": self.status, "Changes": rows[3:]}
        page = {"Status": self.status, "StatusReason": self.reason, "Changes": rows[:3]}
        if IncludePropertyValues:
            self.calls.append("read-values")
            page["StatusReason"] = self.note
        if len(rows) > 3:
            page["NextToken"] = "more"
        return page

    def get_stack_policy(self, StackName):
        return {"StackPolicyBody": json.dumps(self.policy)} if self.policy else {}

    def set_stack_policy(self, StackName, StackPolicyBody):
        """As the service does it: a statement may name only a resource the stack has. One
        that the stack's template declares behind a condition that is false is not there:
        on a host whose address is handed in, `ElasticIp` is in the template, not the stack."""
        self.calls.append("set-policy")
        if self.policy_sticks is None:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}},
                              "SetStackPolicy")
        policy = json.loads(StackPolicyBody)
        self.policies_sent.append(policy)
        for statement in policy["Statement"]:
            named = statement.get("Resource", [])
            for resource in [named] if isinstance(named, str) else named:
                if resource != "*" and resource.removeprefix(
                        "LogicalResourceId/") not in self.physical:
                    raise ClientError({"Error": {"Code": "ValidationError", "Message": (
                        f"Error validating stack policy: Unknown logical id '{resource}' in "
                        f"statement {{}} - {UNKNOWN_LOGICAL_ID}")}}, "SetStackPolicy")
        if self.policy_sticks:
            self.policy = policy

    def execute_change_set(self, StackName, ChangeSetName, ClientRequestToken):
        self.calls.append("execute")
        self.token = ClientRequestToken
        self.stack["LastUpdatedTime"] = "now"
        self.progress = list(self.outcome)
        if self.outcome[-1] != "UPDATE_COMPLETE":
            return
        if self.requests[-1]["ChangeSetName"].startswith("launchpad-network-retain"):
            self.template = self.uploads[-1]
        else:
            for logical in OWNED:
                self.physical.pop(logical)

    def delete_change_set(self, StackName, ChangeSetName):
        self.calls.append("delete")

    def update_termination_protection(self, StackName, EnableTerminationProtection):
        self.calls.append("protect-stack")

    # ── s3 ──
    def upload_file(self, source, bucket, key, ExtraArgs):
        assert ExtraArgs == {"ServerSideEncryption": "AES256"}
        self.uploads.append(Path(source).read_text(encoding="utf-8"))

    # ── ec2 ──
    def describe_instances(self, InstanceIds):
        assert InstanceIds == ["i-host"]
        return {"Reservations": [{"Instances": [{
            "InstanceId": "i-host", "LaunchTime": self.launch_time, "RootDeviceType": "ebs",
            "State": {"Name": "running"}, "SubnetId": OWNED["PublicSubnet"],
            "VpcId": OWNED["Vpc"],
            "NetworkInterfaces": [{"NetworkInterfaceId": i} for i in self.interfaces],
            "SecurityGroups": [{"GroupId": GROUPS["ConsoleSecurityGroup"]}]}]}]}

    def describe_addresses(self, Filters):
        assert Filters == [{"Name": "instance-id", "Values": ["i-host"]}]
        return {"Addresses": [{"AllocationId": "eipalloc-0123456789abcdef0",
                               "AssociationId": "eipassoc-0123456789abcdef0",
                               "PublicIp": "192.0.2.10"}]}

    def describe_prefix_lists(self, PrefixListIds):
        [wanted] = PrefixListIds
        if wanted not in self.prefix_lists:
            raise ClientError({"Error": {"Code": "InvalidPrefixListID.NotFound",
                                         "Message": "no"}}, "DescribePrefixLists")
        return {"PrefixLists": [{"PrefixListId": wanted,
                                 "PrefixListName": self.prefix_lists[wanted]}]}

    def describe_vpcs(self, VpcIds):
        return {"Vpcs": [{"VpcId": v, "State": "available"} for v in VpcIds]}

    def describe_subnets(self, SubnetIds):
        return {"Subnets": [{"SubnetId": s, "State": "available", "VpcId": OWNED["Vpc"]}
                            for s in SubnetIds]}

    def describe_internet_gateways(self, InternetGatewayIds):
        return {"InternetGateways": [{"InternetGatewayId": g, "Attachments": [
            {"VpcId": OWNED["Vpc"], "State": "available"}]} for g in InternetGatewayIds]}

    def describe_route_tables(self, RouteTableIds):
        assert RouteTableIds == [OWNED["PublicRouteTable"], OWNED["PolicyPrivateRouteTable"]]
        return {"RouteTables": [
            {"RouteTableId": OWNED["PublicRouteTable"],
             "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "State": self.route_state,
                         "GatewayId": OWNED["InternetGateway"]}],
             "Associations": [{"SubnetId": OWNED["PublicSubnet"]}]},
            {"RouteTableId": OWNED["PolicyPrivateRouteTable"], "Routes": [],
             "Associations": [{"SubnetId": OWNED["PolicyPrivateSubnetA"]},
                              {"SubnetId": OWNED["PolicyPrivateSubnetB"]}]}]}

    def describe_vpc_endpoints(self, VpcEndpointIds):
        return {"VpcEndpoints": [{"VpcEndpointId": e, "State": self.endpoint_state,
                                  "RouteTableIds": [OWNED["PolicyPrivateRouteTable"]]}
                                 for e in VpcEndpointIds]}

    def describe_instance_attribute(self, **kwargs):
        return self.world.describe_instance_attribute(**kwargs)

    def modify_instance_attribute(self, **kwargs):
        return self.world.modify_instance_attribute(**kwargs)


OWNED_TYPES = {
    "Vpc": "AWS::EC2::VPC", "InternetGateway": "AWS::EC2::InternetGateway",
    "InternetGatewayAttachment": "AWS::EC2::VPCGatewayAttachment",
    "PublicSubnet": "AWS::EC2::Subnet", "PublicRouteTable": "AWS::EC2::RouteTable",
    "DefaultRoute": "AWS::EC2::Route",
    "PublicSubnetRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetA": "AWS::EC2::Subnet", "PolicyPrivateSubnetB": "AWS::EC2::Subnet",
    "PolicyPrivateRouteTable": "AWS::EC2::RouteTable",
    "PolicyPrivateSubnetARouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetBRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyS3GatewayEndpoint": "AWS::EC2::VPCEndpoint",
}


def _env(update, tmp_path, shape: str = SHAPES[0]):
    path, cfg = config(tmp_path)
    for key in ("VpcId", "PublicSubnetId", "PrivateSubnetIds", "S3PrefixListId"):
        cfg["parameters"].pop(key)          # a config that names no network
    path.write_text(json.dumps(cfg))
    cfg = update.deploy_cn.read_config(path, deployed=True)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "config_sha256": hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest(),
        "stack_id": HOST}))
    account = Account(shape)

    def run(operation, step, *flags):
        args = update.argparse.ArgumentParser()
        args.add_argument("operation")
        args.add_argument("--config", type=Path)
        args.add_argument("--state", type=Path)
        args.add_argument("--stack")
        args.add_argument("--set", action="append", default=[])
        args.add_argument("--current-template", action="store_true")
        args.add_argument("--template-file", type=Path)
        args.add_argument("--allow-instance-change", action="store_true")
        args.add_argument("--allow-replace", action="append", default=[])
        args.add_argument("--replace-role-policy", action="append", default=[])
        args.add_argument("--owned-network")
        args.add_argument("--s3-prefix-list-id")
        parsed = args.parse_args([
            operation, "--config", str(path), "--state", str(state_path), "--stack", "host",
            *(["--owned-network", step] if step else []), *flags])
        return update.run(parsed, account, account, account, account)

    return SimpleNamespace(run=run, account=account, update=update,
                           state=lambda: json.loads(state_path.read_text()),
                           write=lambda state: state_path.write_text(json.dumps(state)))


@pytest.fixture
def env(update, tmp_path):
    return _env(update, tmp_path)


RELEASE = ("release", "--s3-prefix-list-id", S3_LIST)


def _retained(env) -> None:
    """The stack after the first step: its template retains the thirteen."""
    env.account.template = env.update.retained(env.account.template)


# ─── what leaves, and what names it ────────────────────────────────────────────────────


def _load(update, text):
    return update.stack_template.load(text)


def _names(node) -> set[str]:
    found: set[str] = set()
    if isinstance(node, list):
        for item in node:
            found |= _names(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "Ref":
                found.add(value)
            elif key == "Fn::GetAtt":
                found.add((value if isinstance(value, str) else value[0]).split(".")[0])
            elif key == "Fn::Sub":
                text = value[0] if isinstance(value, list) else value
                found |= {t.split(".")[0] for t in re.findall(r"\$\{([^}!]+)\}", text)}
                found |= _names(value[1]) if isinstance(value, list) else set()
            else:
                found |= _names(value)
    return found


def test_the_thirteen_are_named_by_id_and_type_and_read_into_three_parameters(update):
    """What leaves is a fixed list, by logical id AND type; the template's network
    parameters are read from four of them; and everything the plain reading may call
    replaced is protected while the network leaves, with the stack's own Elastic IP."""
    assert update.OWNED_NETWORK == OWNED_TYPES and len(OWNED_TYPES) == 13
    in_the_stack = _load(update, OWNING_TEMPLATE)["Resources"]
    assert {name: in_the_stack[name]["Type"] for name in OWNED_TYPES} == OWNED_TYPES
    assert {logical for names in update.NETWORK_FROM_RESOURCES.values() for logical in names} \
        == {"Vpc", "PublicSubnet", "PolicyPrivateSubnetA", "PolicyPrivateSubnetB"}
    assert set(update.NETWORK_FROM_RESOURCES) | {update.S3_PREFIX_LIST_PARAMETER} == {
        "VpcId", "PublicSubnetId", "PrivateSubnetIds", "S3PrefixListId"}
    assert set(update.PROTECTED_WHILE_RELEASING) == (
        set(update.REWRITTEN) - {"HostRoleRunsCode"}) | set(update.FOLLOWING) | {"ElasticIp"}


# ─── the first step: retain ────────────────────────────────────────────────────────────


def test_the_first_step_adds_retain_to_the_thirteen_and_not_a_character_else(env, capsys):
    env.account.plain = env.account.valued = retain_rows()
    before = env.account.template
    assert env.run("plan", "retain") == 0
    assert env.account.calls == ["create", "read-values", "delete"]
    [sent] = env.account.uploads
    # thirteen lines more, all of them this one (the template has it once already, on a
    # key)
    assert len(sent.split("\n")) - len(before.split("\n")) == 13
    assert sent.count("    DeletionPolicy: Retain") - before.count(
        "    DeletionPolicy: Retain") == 13
    # take the thirteen lines out again and it is the stack's template, byte for byte
    lines, kept, resource = sent.split("\n"), [], None
    for line in lines:
        found = re.fullmatch(r"  ([A-Za-z0-9]+):", line)
        if line == "    DeletionPolicy: Retain" and resource in OWNED_TYPES:
            resource = None
            continue
        resource = found.group(1) if found else None
        kept.append(line)
    assert "\n".join(kept) == before
    after = _load(env.update, sent)["Resources"]
    original = _load(env.update, before)["Resources"]
    for name in original:
        expected = {**original[name], "DeletionPolicy": "Retain"} if name in OWNED_TYPES \
            else original[name]
        assert after[name] == expected, name
    # the stack keeps every parameter value it has: nothing is given
    request = env.account.requests[-1]
    assert request["StackName"] == HOST and request["TemplateURL"].endswith(".yaml")
    assert all(p == {"ParameterKey": p["ParameterKey"], "UsePreviousValue": True}
               for p in request["Parameters"])
    printed = capsys.readouterr().out
    assert printed.count("Modify  ") == 26                      # both readings, every row
    assert "nothing this step refuses" in printed

    assert env.run("apply", "retain") == 0
    assert env.account.calls[-3:] == ["create", "read-values", "execute"]
    assert "set-policy" not in env.account.calls                # the first step sets none
    assert env.state()["stack_updates"][-1] | {"token": "", "change_set": ""} == {
        "stack": "host", "owned_network": "retain", "set": {}, "template": "previous",
        "status": "complete", "token": "", "change_set": "",
        "changes": env.update.describe_changes(retain_rows()),
        "property_level_changes": env.update.describe_changes(retain_rows())}
    assert "thirteen network resources are retained; nothing else changed" in (
        capsys.readouterr().out)
    # run again: the template already says so, and CloudFormation finds nothing to change
    env.account.status, env.account.reason = "FAILED", "The submitted information didn't " \
        "contain changes."
    assert env.run("apply", "retain") == 0
    assert "already retained" in capsys.readouterr().out


def test_the_first_step_run_again_is_no_change_when_the_change_set_is_empty(env, capsys):
    """CloudFormation may answer the template the stack already has with a complete change
    set of no rows instead of a failed one. It is the same nothing: deleted, not executed."""
    _retained(env)
    env.account.plain, env.account.valued = [], []
    for operation in ("plan", "apply"):
        env.account.calls.clear()
        assert env.run(operation, "retain") == 0
        assert env.account.calls[-1] == "delete" and "execute" not in env.account.calls
        printed = capsys.readouterr().out
        assert "no changes — its thirteen network resources are already retained" in printed
        assert "0 resource changes" not in printed and "executes" not in printed
    assert "stack_updates" not in env.state()


def test_an_empty_change_set_for_a_template_the_stack_does_not_have_is_said_so(env, capsys):
    """Never seen from CloudFormation for this step (thirteen attributes change) — and if
    it came, it would not be reported as "already retained": the stack's template is not."""
    env.account.plain, env.account.valued = [], []
    assert env.run("plan", "retain") == 0
    printed = capsys.readouterr().out
    assert "already retained" not in printed
    assert ("0 resource changes — the update replaces only the template text kept on the "
            "stack") in printed
    assert "`apply` executes it" in printed


def test_a_stack_that_owns_no_vpc_has_no_network_to_hand_over(env):
    """A stack created from this release's template: told apart by what it has, not by a
    version. Neither step is for it."""
    for logical in OWNED:
        env.account.physical.pop(logical)
        env.account.types.pop(logical)
    for step in (("retain",), RELEASE):
        with pytest.raises(env.update.Refused, match="owns no VPC"):
            env.run("apply", *step)
    assert env.account.calls == [] and env.account.uploads == []


def test_a_stack_with_a_vpc_and_not_the_rest_is_not_one_this_was_written_for(env):
    env.account.physical.pop("PolicyPrivateSubnetB")
    env.account.types["PolicyS3GatewayEndpoint"] = "AWS::EC2::NatGateway"
    with pytest.raises(env.update.Refused, match=(
            "not all thirteen network resources this conversion hands over — missing, or of "
            "another type: PolicyPrivateSubnetB, PolicyS3GatewayEndpoint")):
        env.run("apply", "retain")
    assert env.account.calls == []


@pytest.mark.parametrize(("spoil", "said"), [
    (lambda rows: rows.append({"Action": "Modify", "LogicalResourceId": "ConsoleSecurityGroup",
                               "ResourceType": "AWS::EC2::SecurityGroup",
                               "Replacement": "False", "Scope": ["Properties"],
                               "Details": [_detail("GroupDescription", "DirectModification")]}),
     "ConsoleSecurityGroup"),
    (lambda rows: rows[0].update(Scope=["DeletionPolicy", "Properties"]), "scope"),
    (lambda rows: rows[0].update(Replacement="True"), "replacement True"),
    (lambda rows: rows[0].update(Action="Remove"), "Remove"),
])
def test_the_first_step_executes_nothing_but_those_thirteen_attribute_changes(
    env, capsys, spoil, said,
):
    rows = retain_rows()
    spoil(rows)
    env.account.plain = env.account.valued = rows
    assert env.run("apply", "retain") == 1
    assert env.account.calls == ["create", "read-values", "delete"]
    assert said in capsys.readouterr().err
    assert "stack_updates" not in env.state()


def test_a_template_text_the_marking_does_not_fit_is_refused_not_sent_half_marked(update):
    """The thirteen lines are added to the text; what is sent is checked by parsing it. A
    resource written in a way the line editor does not see is found there, not later by a
    network resource that was deleted because it was never marked."""
    text = OWNING_TEMPLATE
    flow = text.replace("  InternetGateway:\n    Type: AWS::EC2::InternetGateway\n",
                        "  InternetGateway: {Type: \"AWS::EC2::InternetGateway\"}\n")
    assert flow != text
    assert update.stack_template.load(flow) == update.stack_template.load(text)
    with pytest.raises(update.Refused, match="did not give exactly that template"):
        update.retained(flow)


def test_retaining_reads_a_json_template_and_leaves_a_retained_resource_alone(update):
    template = {"Resources": {name: {"Type": kind, "Properties": {}}
                              for name, kind in OWNED_TYPES.items()}
                | {"Instance": {"Type": "AWS::EC2::Instance"}}}
    template["Resources"]["Vpc"]["DeletionPolicy"] = "Retain"
    after = json.loads(update.retained(template))
    assert all(after["Resources"][name]["DeletionPolicy"] == "Retain" for name in OWNED_TYPES)
    assert "DeletionPolicy" not in after["Resources"]["Instance"]
    # ... and a policy that says something else is not rewritten on a guess
    template["Resources"]["PublicSubnet"]["DeletionPolicy"] = "Delete"
    with pytest.raises(update.Refused, match="PublicSubnet already carries a DeletionPolicy"):
        update.retained(template)
    del template["Resources"]["DefaultRoute"]
    with pytest.raises(update.Refused, match="has no resource DefaultRoute"):
        update.retained(template)


# ─── the second step: release ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
def test_the_network_leaves_retained_and_the_host_stays_what_it_was(
    update, tmp_path, capsys, shape,
):
    env = _env(update, tmp_path, shape)
    _retained(env)
    assert env.run("plan", *RELEASE) == 0
    assert env.account.calls == ["create", "read-values", "delete"]
    assert env.account.policy is None                           # a plan sets nothing
    printed = capsys.readouterr().out
    # both readings, every row of each
    plain, valued = readings(shape)
    for row in (*update.describe_changes(plain), *update.describe_changes(valued)):
        assert row in printed
    assert "the plain reading of the change set:" in printed
    assert "the property-level reading (it compares values; this is what is executed):" in printed
    assert "was not reflected in the property-level result" in printed

    assert env.run("apply", *RELEASE) == 0
    account = env.account
    # this checkout's template, and the stack policy BEFORE the change set is executed
    assert account.uploads[-1] == update.TEMPLATES["host"].read_text(encoding="utf-8")
    assert account.calls[-5:] == ["create", "read-values", "set-policy", "execute", "set-policy"]
    sent = {p["ParameterKey"]: p for p in account.requests[-1]["Parameters"]}
    # the three are the stack's own VPC and subnets, read from it; the fourth was given
    assert sent["VpcId"]["ParameterValue"] == OWNED["Vpc"]
    assert sent["PublicSubnetId"]["ParameterValue"] == OWNED["PublicSubnet"]
    assert sent["PrivateSubnetIds"]["ParameterValue"] == (
        f"{OWNED['PolicyPrivateSubnetA']},{OWNED['PolicyPrivateSubnetB']}")
    assert sent["S3PrefixListId"]["ParameterValue"] == S3_LIST
    # the switch the stack's template has is not this template's: it is dropped
    assert "PolicyInterceptorNetwork" not in sent
    assert all(p.get("UsePreviousValue") is True for key, p in sent.items()
               if key not in ("VpcId", "PublicSubnetId", "PrivateSubnetIds", "S3PrefixListId"))
    # afterwards: the one standing rule is the stack's policy
    assert account.policy == update.STANDING_POLICY
    deny = account.policy["Statement"][1]
    assert deny["Effect"] == "Deny" and deny["Resource"] == ["LogicalResourceId/Instance"]
    assert deny["Action"] == ["Update:Replace", "Update:Delete"]
    state = env.state()
    assert state["stack_updates"][-1]["owned_network"] == "release"
    assert state["stack_updates"][-1]["status"] == "complete"
    assert state["stack_updates"][-1]["set"] == {k: sent[k]["ParameterValue"] for k in (
        "VpcId", "PublicSubnetId", "PrivateSubnetIds", "S3PrefixListId")}
    # where the thirteen are, for the day somebody deletes them
    assert state["network_left_behind"] == {"stack": "launchpad-cn-ec2-lab", "resources": OWNED}
    printed = capsys.readouterr().out
    assert "stack policy set — no replacement or deletion of Instance, ConsoleSecurityGroup" \
        in printed
    assert f"the network left the stack and is where it was — VPC {OWNED['Vpc']}" in printed


# ─── the stack policy names what THIS stack has ────────────────────────────────────────

#: what a host stack of either shape has of the resources the policy protects, in the
#: order the policy names them
HELD = {
    SHAPES[0]: ["Instance", "ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup",
                "ElasticIp", "ElasticIpAssociation", "IdentityProviderIngress",
                "PolicyEngineFromInterceptorIngress", "PolicyInterceptorToEngineEgress"],
    SHAPES[1]: ["Instance", "ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup",
                "HostAddressAssociation", "IdentityProviderIngress",
                "PolicyEngineFromInterceptorIngress", "PolicyInterceptorToEngineEgress"],
}


def _denied(policy: dict) -> list[str]:
    """The logical ids a policy of this script denies replacing and deleting."""
    allow, deny = policy["Statement"]
    assert allow == {"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"}
    assert {key: deny[key] for key in ("Effect", "Action", "Principal")} == {
        "Effect": "Deny", "Action": ["Update:Replace", "Update:Delete"], "Principal": "*"}
    return [resource.removeprefix("LogicalResourceId/") for resource in deny["Resource"]]


def test_cloudformation_refuses_a_stack_policy_that_names_what_the_stack_does_not_have(
    update, tmp_path,
):
    """The rule of the service, in its own words: a host stack whose address is handed
    in has no Elastic IP of its own, and a policy that names one is refused. The
    stand-in account of these tests answers as the service does."""
    account = _env(update, tmp_path, SHAPES[1]).account
    policy = update._stack_policy(("Instance", "ElasticIp", "HostAddressAssociation"))
    with pytest.raises(ClientError) as refused:
        account.set_stack_policy(StackName=HOST, StackPolicyBody=json.dumps(policy))
    assert str(refused.value) == (
        "An error occurred (ValidationError) when calling the SetStackPolicy operation: "
        "Error validating stack policy: Unknown logical id 'LogicalResourceId/ElasticIp' in "
        "statement {} - stack policies can only be applied to logical ids referenced in the "
        "template")
    assert account.policy is None


@pytest.mark.parametrize("shape", SHAPES)
def test_the_stack_policy_names_what_this_stack_has_of_the_protected_and_nothing_else(
    update, tmp_path, capsys, shape,
):
    """A host stack has the Elastic IP and its association, or the association of an
    address handed in — never both — so one policy that names all of them is refused on
    every stack. The policy of the release step names the protected resources the stack
    is read to have: every one of them, and none it lacks."""
    env = _env(update, tmp_path, shape)
    _retained(env)
    has = set(env.account.physical)
    assert env.run("plan", *RELEASE) == 0
    assert ("under a stack policy that denies replacing or deleting "
            + ", ".join(HELD[shape]) + "\n") in capsys.readouterr().out
    assert env.run("apply", *RELEASE) == 0
    releasing, standing = env.account.policies_sent
    assert _denied(releasing) == HELD[shape]
    assert set(HELD[shape]) == set(update.PROTECTED_WHILE_RELEASING) & has
    assert standing == update.STANDING_POLICY
    assert (f"stack policy set — no replacement or deletion of {', '.join(HELD[shape])}\n"
            in capsys.readouterr().out)


def test_the_policy_of_a_stack_is_the_protected_resources_it_has(update):
    protected = update.PROTECTED_WHILE_RELEASING
    assert set(protected) == {
        "Instance", "ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup", "ElasticIp",
        "ElasticIpAssociation", "HostAddressAssociation", "IdentityProviderIngress",
        "PolicyEngineFromInterceptorIngress", "PolicyInterceptorToEngineEgress"}
    # everything the plain reading may call replaced is protected
    assert set(protected) >= (set(update.REWRITTEN) | set(update.FOLLOWING)) - {
        "HostRoleRunsCode"}
    for shape in SHAPES:
        assert _denied(update.releasing_policy({*HELD[shape], "Vpc", "InstanceRole"})) == (
            HELD[shape])
    assert _denied(update.releasing_policy(protected)) == list(protected)
    assert _denied(update.STANDING_POLICY) == ["Instance"]


def test_the_standing_policy_names_what_every_host_stack_has(update):
    """It is set without asking the stack, on a stack that is on this checkout's template:
    what it names is a resource of that template behind no condition."""
    resources = _load(update, update.TEMPLATES["host"].read_text(encoding="utf-8"))["Resources"]
    for logical in _denied(update.STANDING_POLICY):
        assert "Condition" not in resources[logical], logical


def test_a_rule_the_stack_does_not_have_is_not_named(update, tmp_path):
    """The rule for the identity provider is there only for a stack that was given the
    provider's address range."""
    env = _env(update, tmp_path, SHAPES[1])
    _retained(env)
    del env.account.physical["IdentityProviderIngress"]
    env.account.plain[:] = [row for row in env.account.plain
                            if row["LogicalResourceId"] != "IdentityProviderIngress"]
    assert env.run("apply", *RELEASE) == 0
    assert _denied(env.account.policies_sent[0]) == [
        name for name in HELD[SHAPES[1]] if name != "IdentityProviderIngress"]


def test_a_protected_resource_the_change_set_lists_and_the_stack_is_not_read_to_have(
    env, capsys,
):
    """The policy is built from the stack's resources as they were read. Were that
    reading to miss a resource the change set modifies, the resource would be executed
    on unprotected: nothing is executed."""
    _retained(env)
    del env.account.physical["PolicyInterceptorToEngineEgress"]
    for operation in ("plan", "apply"):
        assert env.run(operation, *RELEASE) == 1
        assert ("PolicyInterceptorToEngineEgress is in the change set and not among the "
                "stack's resources as they were read") in capsys.readouterr().err
    assert "set-policy" not in env.account.calls and "execute" not in env.account.calls
    assert env.account.calls[-1] == "delete"
    assert "stack_updates" not in env.state() and "network_left_behind" not in env.state()


# ─── the state file says what happened, not what was about to ──────────────────────────


def _left_by_an_attempt_that_never_executed(env) -> dict:
    """A state file that says more than happened: an attempt of the release step without
    a token or an outcome, and the thirteen recorded as left behind, while the stack
    holds them. Returns that attempt."""
    plain, valued = readings(env.account.shape)
    attempt = {
        "stack": "host", "change_set": "launchpad-network-release-0123456789ab",
        "owned_network": "release", "template": "current",
        "set": {"VpcId": OWNED["Vpc"], "PublicSubnetId": OWNED["PublicSubnet"],
                "PrivateSubnetIds": f"{OWNED['PolicyPrivateSubnetA']},"
                                    f"{OWNED['PolicyPrivateSubnetB']}",
                "S3PrefixListId": S3_LIST},
        "changes": env.update.describe_changes(plain),
        "property_level_changes": env.update.describe_changes(valued)}
    env.write(env.state() | {
        "stack_updates": [attempt],
        "network_left_behind": {"stack": "launchpad-cn-ec2-lab", "resources": OWNED}})
    return attempt


@pytest.mark.parametrize("shape", SHAPES)
def test_the_step_is_done_over_what_an_attempt_that_never_executed_left_in_the_state_file(
    update, tmp_path, capsys, shape,
):
    env = _env(update, tmp_path, shape)
    _retained(env)
    earlier = _left_by_an_attempt_that_never_executed(env)
    before = env.state()
    assert env.run("plan", *RELEASE) == 0
    assert env.state() == before                                # a plan writes nothing
    capsys.readouterr()
    assert env.run("apply", *RELEASE) == 0
    state = env.state()
    first, second = state["stack_updates"]
    # the earlier attempt is said to be what it was, and this one has its outcome
    assert first == earlier | {"status": "not_executed"}
    assert second["owned_network"] == "release" and second["status"] == "complete"
    assert second["token"].startswith("launchpad-network-")
    assert second["change_set"] != earlier["change_set"]
    assert state["network_left_behind"] == {"stack": "launchpad-cn-ec2-lab", "resources": OWNED}
    assert env.account.policy == update.STANDING_POLICY
    printed = capsys.readouterr().out
    assert ("the state file said the thirteen network resources had left the stack "
            "(network_left_behind); the stack holds them") in printed
    assert "the network left the stack and is where it was" in printed


def _policy_refused(env) -> None:
    env.account.policy_sticks = None
    with pytest.raises(ClientError):
        env.run("apply", *RELEASE)


def _change_set_refused(env) -> None:
    env.account.valued.append(
        {"Action": "Add", "LogicalResourceId": "Vpc2", "ResourceType": "AWS::EC2::VPC"})
    assert env.run("apply", *RELEASE) == 1


def _no_prefix_list(env) -> None:
    with pytest.raises(env.update.Refused, match="needs --s3-prefix-list-id"):
        env.run("apply", "release")


@pytest.mark.parametrize("stopped", [_policy_refused, _change_set_refused, _no_prefix_list])
def test_what_an_attempt_that_never_executed_recorded_is_taken_back_whatever_comes_next(
    env, stopped,
):
    """Also when this attempt is not executed either: the stack holds the thirteen, and
    the file does not say they were left behind."""
    _retained(env)
    earlier = _left_by_an_attempt_that_never_executed(env)
    stopped(env)
    assert "execute" not in env.account.calls
    state = env.state()
    assert "network_left_behind" not in state
    assert state["stack_updates"] == [earlier | {"status": "not_executed"}]


def test_a_record_of_other_resources_is_not_taken_back(env):
    """Only the record that names this stack and exactly the thirteen it holds is known to
    be an attempt's that was not executed."""
    _retained(env)
    theirs = {"stack": "launchpad-cn-ec2-lab",
              "resources": {**OWNED, "Vpc": "vpc-0fedcba9876543210"}}
    env.write(env.state() | {"network_left_behind": theirs})
    _policy_refused(env)
    assert env.state()["network_left_behind"] == theirs


def test_the_values_are_the_stacks_whatever_they_are_and_nobody_passes_one(env):
    _retained(env)
    env.account.physical.update(Vpc="vpc-0fedcba9876543210",
                                PolicyPrivateSubnetB="subnet-0dddddddddddddddd")
    env.account.describe_subnets = lambda SubnetIds: {"Subnets": [
        {"SubnetId": s, "State": "available", "VpcId": "vpc-0fedcba9876543210"}
        for s in SubnetIds]}
    env.account.describe_internet_gateways = lambda InternetGatewayIds: {"InternetGateways": [
        {"Attachments": [{"VpcId": "vpc-0fedcba9876543210", "State": "available"}]}]}
    env.account.describe_route_tables = lambda RouteTableIds: {"RouteTables": [
        {"RouteTableId": OWNED["PublicRouteTable"],
         "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "State": "active",
                     "GatewayId": OWNED["InternetGateway"]}],
         "Associations": [{"SubnetId": OWNED["PublicSubnet"]}]},
        {"RouteTableId": OWNED["PolicyPrivateRouteTable"], "Associations": [
            {"SubnetId": OWNED["PolicyPrivateSubnetA"]},
            {"SubnetId": "subnet-0dddddddddddddddd"}]}]}
    assert env.run("plan", *RELEASE) == 0
    sent = {p["ParameterKey"]: p.get("ParameterValue")
            for p in env.account.requests[-1]["Parameters"]}
    assert sent["VpcId"] == "vpc-0fedcba9876543210"
    assert sent["PrivateSubnetIds"] == f"{OWNED['PolicyPrivateSubnetA']},subnet-0dddddddddddddddd"
    # ... and no flag gives a value, a template or an allowance
    for flags in (("--set", f"VpcId={OWNED['Vpc']}"), ("--set", "AllowedCidr=192.0.2.9/32"),
                  ("--current-template",), ("--allow-replace", "ConsoleSecurityGroup"),
                  ("--allow-instance-change",), ("--replace-role-policy", "X")):
        with pytest.raises(env.update.Refused, match="takes no --set, no template and no"):
            env.run("apply", *RELEASE, *flags)
    assert "execute" not in env.account.calls


@pytest.mark.parametrize(("given", "said"), [
    ((), "needs --s3-prefix-list-id"),
    (("--s3-prefix-list-id", "0.0.0.0/0"), "needs --s3-prefix-list-id"),
    (("--s3-prefix-list-id", "pl-0fedcba9876543210"), "cannot be read as a prefix list"),
    (("--s3-prefix-list-id", "pl-0aaaaaaaaaaaaaaaa"), "not com.amazonaws.cn-northwest-1.s3"),
])
def test_the_prefix_list_is_given_and_must_be_the_regions_s3_list(env, given, said):
    _retained(env)
    env.account.prefix_lists["pl-0aaaaaaaaaaaaaaaa"] = "com.amazonaws.cn-northwest-1.dynamodb"
    with pytest.raises(env.update.Refused, match=said):
        env.run("apply", "release", *given)
    assert env.account.calls == []


def test_a_stack_whose_template_does_not_retain_the_network_is_not_released(env):
    """Without the first step the same update DELETES the network under a running host."""
    with pytest.raises(env.update.Refused, match="would be DELETED .* retain` first"):
        env.run("apply", *RELEASE)
    assert env.account.calls == []


def _refused(env, capsys) -> str:
    """The release step, refused after reading: nothing executed, no policy set."""
    assert env.run("apply", *RELEASE) == 1
    assert env.account.calls == ["create", "read-values", "delete"]
    assert env.account.policy is None
    assert "stack_updates" not in env.state() and "network_left_behind" not in env.state()
    return capsys.readouterr().err


def test_a_removal_that_is_not_retained_is_never_executed(env, capsys):
    """As recorded for a stack that skipped the first step: the same rows, policy Delete."""
    _retained(env)
    for rows in (env.account.plain, env.account.valued):
        [route] = [r for r in rows if r["LogicalResourceId"] == "DefaultRoute"]
        route["PolicyAction"] = "Delete"
    refused = _refused(env, capsys)
    assert "DefaultRoute (AWS::EC2::Route) would leave the stack" in refused
    assert "it would be DELETED" in refused


@pytest.mark.parametrize("logical", ["ConsoleSecurityGroup", "Instance"])
def test_a_group_or_the_instance_in_the_property_level_reading_is_never_executed(
    env, capsys, logical,
):
    """What a REAL replacement looks like, as recorded for a changed group description:
    the property-level reading lists the group, and the instance after it."""
    _retained(env)
    real = _recorded("real-replacement-with-property-values.json")
    env.account.valued.append(_like(real, logical, logical))
    refused = _refused(env, capsys)
    assert f"{logical} (AWS::EC2::" in refused
    assert "is listed by the property-level reading: Modify, replacement True" in refused
    assert "That reading compares values, so this is a real change" in refused
    # what it means, and that nothing happened
    assert "only WRITTEN another way" in refused
    assert "Nothing was executed; the stack is untouched" in refused


@pytest.mark.parametrize("replacement", ["True", "Conditional"])
def test_even_the_expected_change_of_the_interceptors_rule_must_be_in_place(
    env, capsys, replacement,
):
    _retained(env)
    _in_place(env.account.valued)["Replacement"] = replacement
    assert "PolicyInterceptorSecurityGroup" in _refused(env, capsys)


@pytest.mark.parametrize(("name", "recreation"), [("VpcId", "Always"), ("Tags", "Never"),
                                                 ("GroupDescription", "Always")])
def test_another_property_of_the_interceptors_group_in_that_reading_is_refused(
    env, capsys, name, recreation,
):
    """The one property that may really change is the HTTPS rule: not the VPC, and not
    something harmless either — a change nobody expected is not waved through."""
    _retained(env)
    _in_place(env.account.valued)["Details"].append(
        _detail(name, "DirectModification", recreation=recreation))
    assert f"{name} ({recreation}, DirectModification)" in _refused(env, capsys)


def test_the_roles_policy_text_may_be_listed_as_changed_in_place(env):
    """The recorded property-level reading does not list it; were it to, the document
    is rewritten in place and that is not a replacement of anything."""
    _retained(env)
    env.account.valued.append({
        "Action": "Modify", "LogicalResourceId": "HostRoleRunsCode",
        "ResourceType": "AWS::IAM::ManagedPolicy", "Replacement": "False",
        "Scope": ["Properties"], "Details": [_detail("PolicyDocument", "DirectModification")]})
    assert env.run("plan", *RELEASE) == 0


def test_a_resource_the_plain_reading_adds_beyond_the_list_is_refused(env, capsys):
    _retained(env)
    env.account.plain.append({
        "Action": "Modify", "LogicalResourceId": "InstanceProfile",
        "ResourceType": "AWS::IAM::InstanceProfile", "Replacement": "True",
        "Details": [_detail("Roles", "ResourceReference", entity="InstanceRole",
                            recreation="Always")]})
    refused = _refused(env, capsys)
    assert "InstanceProfile (AWS::IAM::InstanceProfile) is listed by the plain reading" in refused
    assert "is not a resource that names the network or follows one that does" in refused


@pytest.mark.parametrize(("logical", "detail", "said"), [
    ("ConsoleSecurityGroup", _detail("GroupDescription", "DirectModification",
                                     recreation="Always"),
     "names GroupDescription beyond VpcId"),
    ("Instance", _detail("UserData", "DirectModification", recreation="Conditionally"),
     "names UserData beyond NetworkInterfaces"),
    ("Instance", _detail("Volumes", "DirectModification"), "names Volumes beyond"),
    ("ElasticIpAssociation", _detail("AllocationId", "ResourceReference", entity="ElasticIp",
                                     recreation="Always"), "names AllocationId beyond InstanceId"),
    # the right property for another reason than the network
    ("ConsoleSecurityGroup", _detail("VpcId", "ParameterReference", entity="EnvName",
                                     recreation="Always"), "gives a reason that is neither"),
    ("ElasticIpAssociation", _detail("InstanceId", "ResourceReference", entity="InstanceRole",
                                     recreation="Always"), "gives a reason that is neither"),
])
def test_a_property_the_plain_reading_adds_beyond_the_list_is_refused(
    env, capsys, logical, detail, said,
):
    _retained(env)
    [row] = [r for r in env.account.plain if r["LogicalResourceId"] == logical]
    row["Details"].append(detail)
    assert said in _refused(env, capsys)


@pytest.mark.parametrize("reading", ["plain", "valued"])
def test_all_thirteen_leave_together_or_none(env, capsys, reading):
    _retained(env)
    rows = getattr(env.account, reading)
    rows[:] = [r for r in rows if r["LogicalResourceId"] != "PolicyS3GatewayEndpoint"]
    refused = _refused(env, capsys)
    assert "does not take PolicyS3GatewayEndpoint out of the stack as retained" in refused


@pytest.mark.parametrize("row", [
    {"Action": "Add", "LogicalResourceId": "Vpc2", "ResourceType": "AWS::EC2::VPC"},
    {"Action": "Remove", "LogicalResourceId": "DataPagesSettings", "PolicyAction": "Retain",
     "ResourceType": "AWS::SSM::Parameter"},
    {"Action": "Remove", "LogicalResourceId": "Instance", "PolicyAction": "Retain",
     "ResourceType": "AWS::EC2::Instance"},
    # the name of one of the thirteen on something of another type
    {"Action": "Remove", "LogicalResourceId": "Vpc", "PolicyAction": "Retain",
     "ResourceType": "AWS::EC2::Instance"},
    {"Action": "Dynamic", "LogicalResourceId": "ConsoleSecurityGroup",
     "ResourceType": "AWS::EC2::SecurityGroup"},
])
def test_nothing_is_added_and_nothing_else_is_removed(env, capsys, row):
    _retained(env)
    if row["LogicalResourceId"] == "Vpc":
        env.account.valued[:] = [r for r in env.account.valued if r["LogicalResourceId"] != "Vpc"]
    env.account.valued.append(row)
    assert row["LogicalResourceId"] in _refused(env, capsys)


@pytest.mark.parametrize("sticks", [None, False])
def test_without_the_stack_policy_in_force_nothing_is_executed(env, sticks):
    """It is refused, or it is set and the stack does not hold it: either way the change
    set is deleted, not executed."""
    _retained(env)
    env.account.policy_sticks = sticks
    with pytest.raises((ClientError, RuntimeError)):
        env.run("apply", *RELEASE)
    assert env.account.calls == ["create", "read-values", "set-policy", "delete"]
    assert env.account.physical["Vpc"] == OWNED["Vpc"]
    # nothing happened, and the state file records nothing: no attempt, no network left
    assert "stack_updates" not in env.state() and "network_left_behind" not in env.state()


def test_a_stack_policy_somebody_else_set_is_not_overwritten(env, capsys):
    _retained(env)
    theirs = {"Statement": [{"Effect": "Allow", "Action": "Update:*", "Principal": "*",
                             "Resource": "*"}]}
    env.account.policy = theirs
    for operation in ("plan", "apply"):
        assert env.run(operation, *RELEASE) == 1
    assert env.account.policy == theirs and "execute" not in env.account.calls
    assert "already has a stack policy, and it is not one this script sets" in (
        capsys.readouterr().err)
    # a policy that protects LESS than this script's, or something else, is not one of its
    allow, deny = env.update.STANDING_POLICY["Statement"]
    for not_ours in (
            env.update._stack_policy(("ConsoleSecurityGroup",)),            # not the instance
            env.update._stack_policy(("Instance", "InstanceRole")),
            {"Statement": [allow, {**deny, "Action": ["Update:Replace"]}]},
            {"Statement": [allow, deny, {**deny, "Effect": "Allow"}]},
            {"Statement": [deny]}):
        env.account.policy = not_ours
        assert env.run("plan", *RELEASE) == 1
        assert "it is not one this script sets" in capsys.readouterr().err
    # one this script left there is fine: the policy of an attempt that was rolled back —
    # set for the resources the stack had then — or the standing one
    for ours in (env.update.releasing_policy(env.account.physical),
                 env.update.releasing_policy(set(env.account.physical) - {
                     "IdentityProviderIngress"}),
                 {"Statement": [allow, {**deny, "Resource": "LogicalResourceId/Instance"}]}):
        env.account.policy = ours
        assert env.run("plan", *RELEASE) == 0


def test_a_replacement_cloudformation_tries_anyway_is_denied_by_the_policy_and_rolled_back(
    env, capsys,
):
    """What the stack policy is for: the update is refused by CloudFormation before it
    touches the resource. The script waits the rollback out and reads the host back."""
    _retained(env)
    env.account.outcome = ["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS",
                           "UPDATE_ROLLBACK_COMPLETE"]
    env.account.failed = [("ConsoleSecurityGroup", "AWS::EC2::SecurityGroup", "UPDATE_FAILED",
                           "Action denied by stack policy: Statement [#1] does not allow "
                           "[Update:Replace] for resource [LogicalResourceId/"
                           "ConsoleSecurityGroup]")]
    assert env.run("apply", *RELEASE) == 3
    said = capsys.readouterr().err
    assert "Action denied by stack policy" in said
    assert "CloudFormation rolled it back; the stack is what it was before" in said
    assert "both security groups and its address are unchanged" in said
    assert env.account.physical["Vpc"] == OWNED["Vpc"]          # the network is the stack's
    state = env.state()
    assert state["stack_updates"][-1]["status"] == "rolled_back"
    assert state["stack_updates"][-1]["token"] == env.account.token
    assert "network_left_behind" not in state                   # the stack holds it
    # the policy of the attempt stays: the next attempt starts under it
    assert _denied(env.account.policy) == HELD[SHAPES[0]]
    assert env.run("plan", *RELEASE) == 0


@pytest.mark.parametrize(("change", "said"), [
    (lambda a: setattr(a, "launch_time", "2026-12-05 09:00:00+00:00"), "launch_time"),
    (lambda a: setattr(a, "interfaces", ["eni-0fedcba9876543210"]), "network_interfaces"),
    (lambda a: a.physical.update(ConsoleSecurityGroup="sg-0fedcba9876543210"), "groups"),
    (lambda a: setattr(a, "endpoint_state", "deleted"), "the S3 gateway endpoint"),
    (lambda a: setattr(a, "route_state", "blackhole"), "no active default route"),
])
def test_a_host_or_a_network_that_is_not_what_it_was_afterwards_is_an_error(env, change, said):
    _retained(env)
    execute = env.account.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        change(env.account)

    env.account.execute_change_set = executed
    with pytest.raises(RuntimeError, match=f"is not what it was.*{said}"):
        env.run("apply", *RELEASE)
    assert _denied(env.account.policy) == HELD[SHAPES[0]]       # not relaxed on an error
    # the update completed: the network DID leave the stack, and where it is is recorded
    state = env.state()
    assert state["stack_updates"][-1]["status"] == "complete"
    assert state["network_left_behind"] == {"stack": "launchpad-cn-ec2-lab", "resources": OWNED}


def test_a_network_that_is_not_whole_before_is_not_released(env):
    _retained(env)
    env.account.route_state = "blackhole"
    with pytest.raises(env.update.Refused, match="not whole before anything was changed"):
        env.run("apply", *RELEASE)
    assert env.account.calls == []


def test_a_stack_must_have_every_other_parameter_this_template_requires_first(env):
    _retained(env)
    env.account.stack["Parameters"] = [p for p in env.account.stack["Parameters"]
                                       if p["ParameterKey"] not in ("CodeBucket", "GitCommit")]
    with pytest.raises(env.update.Refused, match=(
            r"CodeBucket.*gives a stack the four network parameters and nothing else: the "
            r"stack has to have every other parameter this template requires before it "
            r"\(docs/cn/interfaces/deploy.md §8.2\)")):
        env.run("apply", *RELEASE)
    assert env.account.calls == []


# ─── every other update is judged by the ordinary rule ─────────────────────────────────


def test_the_same_rows_are_a_replacement_of_the_instance_to_any_other_update(env, capsys):
    """Only `--owned-network release`, with the values read from the stack, the two
    readings agreeing and the stack policy set, reads these rows as "written another way".
    Applied as an ordinary template update they are what they say: refused."""
    _retained(env)
    env.account.declared = [{"ParameterKey": p["ParameterKey"], "DefaultValue": ""}
                            for p in env.account.stack["Parameters"]]
    assert env.run("apply", None, "--current-template") == 1
    refused = capsys.readouterr().err
    assert "Instance: this update would REPLACE the instance" in refused
    assert "ConsoleSecurityGroup (AWS::EC2::SecurityGroup) would be replaced" in refused
    assert "execute" not in env.account.calls and "set-policy" not in env.account.calls
    # ... and with every allowance there is, the instance is still never replaced
    flags = [flag for row in env.account.plain if row["LogicalResourceId"] != "Instance"
             for flag in ("--allow-replace", row["LogicalResourceId"])]
    assert env.run("apply", None, "--current-template", "--allow-instance-change", *flags) == 1
    assert "would REPLACE the instance" in capsys.readouterr().err
    assert "execute" not in env.account.calls


@pytest.mark.parametrize("flags", [
    (), ("--set", f"VpcId={OWNED['Vpc']}", "--set", f"PublicSubnetId={OWNED['PublicSubnet']}",
         "--set", "PrivateSubnetIds=subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb",
         "--set", f"S3PrefixListId={S3_LIST}"),
])
def test_this_releases_template_is_not_applied_to_such_a_stack_as_an_ordinary_update(env, flags):
    """The template requires the four network parameters and the stack has none. That is
    not a value to name with --set: the refusal says what the stack is and which way it
    is moved — before any change set."""
    env.account.uploads.append(env.update.TEMPLATES["host"].read_text(encoding="utf-8"))
    with pytest.raises(env.update.Refused) as refused:
        env.run("apply", None, "--current-template", *flags)
    text = str(refused.value)
    assert "has no such parameter: it owns its network. Applied as an ordinary update" in text
    assert "--owned-network retain and then --owned-network release" in text
    assert env.account.calls == []


def test_the_two_options_belong_to_this_conversion_only(env):
    with pytest.raises(env.update.Refused, match="belongs to --owned-network release"):
        env.run("apply", None, "--current-template", "--s3-prefix-list-id", S3_LIST)
    with pytest.raises(env.update.Refused, match="belongs to --owned-network release"):
        env.run("apply", "retain", "--s3-prefix-list-id", S3_LIST)
    assert env.account.calls == []
    parser_help = (REPO / "scripts/host_stack_update.py").read_text(encoding="utf-8")
    assert 'choices=OWNED_NETWORK_STEPS' in parser_help


def test_the_help_tells_a_stack_apart_by_what_it_has(update, capsys):
    """`--help` names the two kinds of host stack a step is for by the fact the script
    reads: a stack without a CodeBucket parameter, a stack that owns its network."""
    with pytest.raises(SystemExit) as exited:
        update.main(["--help"])
    assert exited.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    assert ("Forward, it is what the template added: a stack that has no CodeBucket "
            "parameter gets CodeBucket and GitCommit this way") in said
    assert ("A host stack that owns its network (a VPC and twelve more network resources) "
            "is moved onto this checkout's template") in said
    # the other states the help names: an inline policy the role already has, a parameter
    # the template in a file requires, a state stack without the permissions boundary
    assert ("CloudFormation does not take over one that is already there under the same name "
            "— put on the role outside the stack: the create fails and the whole update "
            "rolls back.") in said
    assert "Back, it is whatever the template in the file requires and the stack lacks." in said
    assert ("The one parameter such a stack may lack — the availability zone of the data "
            "volume — is read from the stack itself (the zone the volume is in; a volume "
            "cannot move), never given. That is how a state stack without the permissions "
            "boundary gets one (docs/cn/interfaces/deploy.md §14).") in said
    assert "holds for every other update. `plan` prints both readings" in said
