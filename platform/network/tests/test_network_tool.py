"""network.py against a stand-in for the AWS CLI: no AWS call is made.

What matters here is what the tool refuses and what it never does: no default target,
nothing read or changed in another account, a stack created at most once and never updated
or deleted, termination protection on before anything is reported as ready; a VPC the
operator gives is only read, every requirement it misses is named with the resource that
misses it, and both ways end in the same values under the names their readers use.
"""

import importlib.util
import json
import re
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # a module that declares a dataclass is looked up by name
    spec.loader.exec_module(module)
    return module


network = _load("network_under_test", HERE / "network.py")

ACCOUNT = "123456789012"
OTHER_ACCOUNT = "210987654321"
REGION = "cn-northwest-1"
STACK = "lpcoa-v3-vpc"
TARGET = ["--stack-name", STACK, "--region", REGION, "--account-id", ACCOUNT]
CIDR = "10.1.0.0/16"
ZONES = [f"{REGION}a", f"{REGION}b"]
# Made-up ids; the public addresses are documentation addresses (RFC 5737).
VPC = "vpc-0aaaaaaaaaaaaaaa1"
PUBLIC = ["subnet-0aaaaaaaaaaaaa0a1", "subnet-0aaaaaaaaaaaaa0b1"]
PRIVATE = ["subnet-0aaaaaaaaaaaaa0a2", "subnet-0aaaaaaaaaaaaa0b2"]
MAIN_TABLE = "rtb-0aaaaaaaaaaaaaaa0"
PUBLIC_TABLE = "rtb-0aaaaaaaaaaaaaaa1"
PRIVATE_TABLES = ["rtb-0aaaaaaaaaaaaa0a2", "rtb-0aaaaaaaaaaaaa0b2"]
INTERNET_GATEWAY = "igw-0aaaaaaaaaaaaaaa1"
NAT = "nat-0aaaaaaaaaaaaaaa1"
NAT_ADDRESS = "203.0.113.40"
SECOND_NAT = "nat-0aaaaaaaaaaaaaaa2"
SECOND_NAT_ADDRESS = "203.0.113.41"
ENDPOINT = "vpce-0aaaaaaaaaaaaaaa1"
ENDPOINT_GROUP = "sg-0aaaaaaaaaaaaaaa1"
S3_PREFIX_LIST = "pl-0aaaaaa1"
TRANSIT_GATEWAY = "tgw-0aaaaaaaaaaaaaaa1"
WRITES = {"create-stack", "update-termination-protection"}

# The nine names the later steps read, in the order they are written: the data service's own
# variables (SCL_...) and the two the console's deployment is given.
NAMES = [
    "SCL_VPC_ID", "SCL_VPC_CIDR_BLOCK", "SCL_VPC_AZS", "SCL_VPC_PUBLIC_SUBNET_IDS",
    "SCL_VPC_PRIVATE_SUBNET_IDS", "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS", "SCL_EXECUTE_API_VPC_ENDPOINT_ID",
    "LPCOA_IDP_EGRESS_CIDR", "LPCOA_S3_PREFIX_LIST_ID",
]  # fmt: skip
ROUTE_TABLES = "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"
GIVEN = [
    "--region", REGION, "--account-id", ACCOUNT, "--vpc-id", VPC,
    "--public-subnet-ids", ",".join(PUBLIC), "--private-subnet-ids", ",".join(PRIVATE),
    "--execute-api-vpc-endpoint-id", ENDPOINT,
]  # fmt: skip


def default_route(**target):
    return {"DestinationCidrBlock": "0.0.0.0/0", "State": "active", **target}


class FakeAws:
    """The AWS CLI calls the tool makes, over one account's state: a stack and a VPC."""

    def __init__(self, *, account=ACCOUNT):
        self.account = account
        self.stack = None
        self.calls = []
        self.create_fails = False
        self.status_after_create = "CREATE_COMPLETE"  # what the stack is when the wait returns
        self.wait_error = None  # the wait itself fails with this message, whatever the stack is
        self.vpcs, self.subnets, self.tables, self.nats = [], [], [], []
        self.endpoints, self.groups, self.prefix_lists = [], [], []
        self.attributes = {}

    # -- state helpers ---------------------------------------------------------------
    def network(self, cidr=CIDR):
        """A VPC that meets every requirement: what network.yaml creates, and what an operator may give."""
        start = cidr.split(".0.0/")[0]
        self.vpcs = [{
            "VpcId": VPC, "CidrBlock": cidr, "OwnerId": ACCOUNT, "State": "available",
            "CidrBlockAssociationSet": [{"CidrBlock": cidr, "CidrBlockState": {"State": "associated"}}],
        }]  # fmt: skip
        self.attributes = {"enableDnsSupport": True, "enableDnsHostnames": True}
        self.subnets = [
            {"SubnetId": subnet, "VpcId": VPC, "AvailabilityZone": zone, "CidrBlock": f"{start}.{block}.0/24",
             "AvailableIpAddressCount": 230, "OwnerId": ACCOUNT, "MapPublicIpOnLaunch": False}
            for subnet, zone, block in zip(PUBLIC + PRIVATE, ZONES + ZONES, range(4))
        ]  # fmt: skip
        local = {"DestinationCidrBlock": cidr, "GatewayId": "local", "State": "active"}
        self.tables = [
            {"RouteTableId": MAIN_TABLE, "VpcId": VPC, "Associations": [{"Main": True}], "Routes": [local]},
            {"RouteTableId": PUBLIC_TABLE, "VpcId": VPC,
             "Associations": [{"Main": False, "SubnetId": subnet} for subnet in PUBLIC],
             "Routes": [local, default_route(GatewayId=INTERNET_GATEWAY)]},
            *(
                {"RouteTableId": table, "VpcId": VPC, "Associations": [{"Main": False, "SubnetId": subnet}],
                 "Routes": [local, default_route(NatGatewayId=NAT)]}
                for table, subnet in zip(PRIVATE_TABLES, PRIVATE)
            ),
        ]  # fmt: skip
        self.nats = [self.nat(NAT, NAT_ADDRESS)]
        self.endpoints = [{
            "VpcEndpointId": ENDPOINT, "VpcId": VPC, "VpcEndpointType": "Interface", "State": "available",
            "ServiceName": f"cn.com.amazonaws.{REGION}.execute-api", "PrivateDnsEnabled": True,
            "Groups": [{"GroupId": ENDPOINT_GROUP}],
        }]  # fmt: skip
        self.groups = [{
            "GroupId": ENDPOINT_GROUP, "VpcId": VPC,
            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": cidr}]}],
        }]  # fmt: skip
        self.prefix_lists = [{"PrefixListId": S3_PREFIX_LIST, "PrefixListName": f"com.amazonaws.{REGION}.s3"}]
        return self

    @staticmethod
    def nat(nat_id, address):
        return {
            "NatGatewayId": nat_id, "VpcId": VPC, "State": "available", "ConnectivityType": "public",
            "NatGatewayAddresses": [{"PublicIp": address, "IsPrimary": True}],
        }  # fmt: skip

    def deployed(self, *, protected=True, env="v3", cidr=CIDR, name=STACK):
        """The stack `deploy` leaves, over the VPC its template creates."""
        self.network(cidr)
        self.stack = {
            "StackName": name, "StackStatus": "CREATE_COMPLETE",
            "EnableTerminationProtection": protected,
            "Parameters": [
                {"ParameterKey": "EnvName", "ParameterValue": env},
                {"ParameterKey": "VpcCidr", "ParameterValue": cidr},
            ],
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in {
                "VpcId": VPC, "VpcCidr": cidr, "AvailabilityZones": ",".join(ZONES),
                "PublicSubnetIds": ",".join(PUBLIC), "PrivateSubnetIds": ",".join(PRIVATE),
                "PrivateRouteTableIds": ",".join(PRIVATE_TABLES), "NatEgressCidr": f"{NAT_ADDRESS}/32",
                "ExecuteApiVpcEndpointId": ENDPOINT,
            }.items()],
        }  # fmt: skip
        return self

    def output(self, key, value):
        for item in self.stack["Outputs"]:
            if item["OutputKey"] == key:
                item["OutputValue"] = value

    def subnet(self, subnet_id):
        return next(subnet for subnet in self.subnets if subnet["SubnetId"] == subnet_id)

    def table_of(self, subnet_id):
        return next(
            table for table in self.tables
            if any(assoc.get("SubnetId") == subnet_id for assoc in table["Associations"])
        )  # fmt: skip

    def reroute(self, subnet_id, **target):
        """Replace the default route of the subnet's table; no target removes it."""
        table = self.table_of(subnet_id)
        table["Routes"] = [route for route in table["Routes"] if route["DestinationCidrBlock"] != "0.0.0.0/0"]
        if target:
            table["Routes"].append(default_route(**target))

    def second_nat(self):
        """The second private subnet leaves through a NAT gateway of its own."""
        self.nats.append(self.nat(SECOND_NAT, SECOND_NAT_ADDRESS))
        self.reroute(PRIVATE[1], NatGatewayId=SECOND_NAT)
        return self

    @property
    def operations(self):
        return [call[1] for call in self.calls]

    @property
    def writes(self):
        return [operation for operation in self.operations if operation in WRITES]

    # -- the CLI ---------------------------------------------------------------------
    def __call__(self, *arguments):
        self.calls.append(arguments)
        service, operation = arguments[0], arguments[1]
        # In the China partition a call without the region fails: every call names it.
        assert "--region" in arguments, f"no --region: aws {service} {operation}"
        assert arguments[arguments.index("--region") + 1] == REGION, arguments
        handler = getattr(self, f"_{service}_{operation.replace('-', '_')}", None)
        if handler is None:
            raise AssertionError(f"unexpected AWS call: {service} {operation}")
        code, out, err = handler(arguments)
        return subprocess.CompletedProcess(arguments, code, json.dumps(out) if out is not None else "", err)

    @staticmethod
    def _filters(arguments, flag="--filters"):
        """{name: [values]} of the call's filters; a describe call without one is a listing of the account."""
        assert flag in arguments, f"{arguments[1]} without {flag} would list the whole account"
        found = {}
        for item in arguments[arguments.index(flag) + 1 :]:
            if item.startswith("--"):
                break
            name, values = item.removeprefix("Name=").split(",Values=")
            found[name] = values.split(",")
        return found

    def _sts_get_caller_identity(self, _):
        return 0, {"Account": self.account}, ""

    def _cloudformation_describe_stacks(self, arguments):
        if self.stack is None or self.stack["StackName"] != arguments[arguments.index("--stack-name") + 1]:
            return 254, None, "An error occurred (ValidationError): Stack with id x does not exist"
        return 0, {"Stacks": [self.stack]}, ""

    def _cloudformation_create_stack(self, arguments):
        assert self.stack is None, "create-stack on an existing stack"
        parameters = dict(
            item.removeprefix("ParameterKey=").split(",ParameterValue=")
            for item in arguments if item.startswith("ParameterKey=")
        )  # fmt: skip
        name = arguments[arguments.index("--stack-name") + 1]
        self.deployed(protected=False, env=parameters["EnvName"], cidr=parameters["VpcCidr"], name=name)
        status = "ROLLBACK_COMPLETE" if self.create_fails else self.status_after_create
        if status != "CREATE_COMPLETE":
            # as CloudFormation reports it: the parameters stay, the outputs and the VPC are not there
            self.stack.update(StackStatus=status, Outputs=[])
            self.vpcs = []
        return 0, {"StackId": "stack-id"}, ""

    def _cloudformation_wait(self, arguments):
        assert arguments[2] == "stack-create-complete"
        if self.wait_error:
            return 255, None, self.wait_error
        if self.stack["StackStatus"] != "CREATE_COMPLETE":
            return 255, None, "Waiter StackCreateComplete failed"
        return 0, None, ""

    def _cloudformation_update_termination_protection(self, arguments):
        assert "--enable-termination-protection" in arguments
        self.stack["EnableTerminationProtection"] = True
        return 0, {}, ""

    def _visible(self, rows):
        """What the credentials in use see: nothing of another account."""
        return rows if self.account == ACCOUNT else []

    def _ec2_describe_vpcs(self, arguments):
        wanted = self._filters(arguments)["vpc-id"]
        return 0, {"Vpcs": [vpc for vpc in self._visible(self.vpcs) if vpc["VpcId"] in wanted]}, ""

    def _ec2_describe_vpc_attribute(self, arguments):
        vpc, attribute = (arguments[arguments.index(flag) + 1] for flag in ("--vpc-id", "--attribute"))
        assert vpc in [row["VpcId"] for row in self.vpcs], "asked about a VPC that was not found"
        return 0, {"VpcId": vpc, attribute[0].upper() + attribute[1:]: {"Value": self.attributes[attribute]}}, ""

    def _ec2_describe_subnets(self, arguments):
        wanted = self._filters(arguments)["subnet-id"]
        return 0, {"Subnets": [row for row in self._visible(self.subnets) if row["SubnetId"] in wanted]}, ""

    def _ec2_describe_route_tables(self, arguments):
        wanted = self._filters(arguments)["vpc-id"]
        return 0, {"RouteTables": [row for row in self._visible(self.tables) if row["VpcId"] in wanted]}, ""

    def _ec2_describe_nat_gateways(self, arguments):
        wanted = self._filters(arguments, "--filter")["nat-gateway-id"]
        return 0, {"NatGateways": [row for row in self._visible(self.nats) if row["NatGatewayId"] in wanted]}, ""

    def _ec2_describe_vpc_endpoints(self, arguments):
        filters = self._filters(arguments)
        rows = self._visible(self.endpoints)
        if "vpc-endpoint-id" in filters:
            rows = [row for row in rows if row["VpcEndpointId"] in filters["vpc-endpoint-id"]]
        if "vpc-id" in filters:
            rows = [row for row in rows if row["VpcId"] in filters["vpc-id"]]
        return 0, {"VpcEndpoints": rows}, ""

    def _ec2_describe_security_groups(self, arguments):
        wanted = self._filters(arguments)["group-id"]
        return 0, {"SecurityGroups": [row for row in self._visible(self.groups) if row["GroupId"] in wanted]}, ""

    def _ec2_describe_prefix_lists(self, arguments):
        wanted = self._filters(arguments)["prefix-list-name"]
        return 0, {"PrefixLists": [row for row in self.prefix_lists if row["PrefixListName"] in wanted]}, ""


def run(aws, *argv):
    return network.main(list(argv), aws=aws)


def values_of(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines()
    assert all(line.startswith("#") for line in lines[:2])
    return dict(line.split("=", 1) for line in lines[2:])


EXPECTED = {
    "SCL_VPC_ID": VPC,
    "SCL_VPC_CIDR_BLOCK": CIDR,
    "SCL_VPC_AZS": ",".join(ZONES),
    "SCL_VPC_PUBLIC_SUBNET_IDS": ",".join(PUBLIC),
    "SCL_VPC_PRIVATE_SUBNET_IDS": ",".join(PRIVATE),
    "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS": ",".join(PRIVATE_TABLES),
    "SCL_EXECUTE_API_VPC_ENDPOINT_ID": ENDPOINT,
    "LPCOA_IDP_EGRESS_CIDR": f"{NAT_ADDRESS}/32",
    "LPCOA_S3_PREFIX_LIST_ID": S3_PREFIX_LIST,
}
# A VPC that was given: the same without the route tables. No route is written into an
# operator's route tables, and the store the values go to holds no empty value.
EXPECTED_GIVEN = {name: value for name, value in EXPECTED.items() if name != "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"}


def extra_of(command, tmp_path=None):
    if command in ("plan", "deploy"):
        return ["--vpc-cidr", CIDR]
    if command == "vars":
        return ["--output", str(tmp_path / "network.env") if tmp_path else "/tmp/unused"]
    return []


STACK_COMMANDS = ["plan", "deploy", "verify", "vars"]


# ---- the target is always explicit, and refusals come before any AWS call ------------------


@pytest.mark.parametrize("command", STACK_COMMANDS)
def test_nothing_has_a_default_target(command, capsys):
    for missing in ("--stack-name", "--region", "--account-id"):
        argv = [command, *TARGET, *extra_of(command)]
        at = argv.index(missing)
        del argv[at : at + 2]
        aws = FakeAws()
        with pytest.raises(SystemExit) as stopped:
            run(aws, *argv)
        assert stopped.value.code == 2 and aws.calls == []
    assert "required" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["plan", "deploy"])
def test_the_range_has_no_default(command):
    with pytest.raises(SystemExit):
        run(FakeAws(), command, *TARGET)


@pytest.mark.parametrize(
    "missing",
    ["--region", "--account-id", "--vpc-id", "--public-subnet-ids", "--private-subnet-ids",
     "--execute-api-vpc-endpoint-id"],
)  # fmt: skip
def test_given_has_no_default_either(missing):
    argv = ["given", *GIVEN]
    at = argv.index(missing)
    del argv[at : at + 2]
    aws = FakeAws().network()
    with pytest.raises(SystemExit) as stopped:
        run(aws, *argv)
    assert stopped.value.code == 2 and aws.calls == []


def test_given_takes_no_stack_name():
    # an operator's VPC belongs to no stack of ours
    with pytest.raises(SystemExit):
        run(FakeAws().network(), "given", *GIVEN, "--stack-name", STACK)


@pytest.mark.parametrize(
    "name",
    [
        "coa-dev-network", "coa3-v3-network", "launchpad-cn-ec2", "lpcoa-v3", "lpcoa--vpc", "lpcoa-V3-vpc",
        "lpcoa-v3-vpc-old", "xlpcoa-v3-vpc", "lpcoa-3v-vpc", "lpcoa-v3-addresses", "lpcoa-v3-buildhost", "vpc", "",
    ],
)  # fmt: skip
def test_only_a_vpc_stack_name_is_accepted(name, capsys):
    aws = FakeAws().deployed()
    for command in STACK_COMMANDS:
        argv = ["--stack-name", name, "--region", REGION, "--account-id", ACCOUNT, *extra_of(command)]
        assert run(aws, command, *argv) == 1
    assert aws.calls == [], "refused before any AWS call"
    assert "lpcoa-<environment>-vpc" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "region", "why"),
    [
        ("lpcoa-default-vpc", REGION, "launchpad_env.not_live"),  # a frozen console environment name
        (STACK, "us-east-1", "region.shape"),  # nothing is deployed outside the China partition
        (STACK, "cn-northwest", "region.shape"),
    ],
)
@pytest.mark.parametrize("command", STACK_COMMANDS)
def test_a_frozen_environment_or_another_partition_is_refused_before_any_aws_call(command, name, region, why, capsys):
    aws = FakeAws().deployed(name=name)
    argv = ["--stack-name", name, "--region", region, "--account-id", ACCOUNT, *extra_of(command)]
    assert run(aws, command, *argv) == 1
    assert aws.calls == []
    assert why in capsys.readouterr().err


def test_given_is_refused_outside_the_china_partition_before_any_aws_call(capsys):
    aws = FakeAws().network()
    argv = ["given", *GIVEN]
    argv[argv.index("--region") + 1] = "us-east-1"
    assert run(aws, *argv) == 1
    assert aws.calls == []
    assert "region.shape" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["plan", *TARGET, "--vpc-cidr", CIDR], ["given", *GIVEN]])
def test_a_renamed_rule_of_the_wiring_tool_is_not_read_as_nothing_refused(argv, monkeypatch, capsys):
    monkeypatch.setattr(network.guard, "static_checks", lambda ids: [])
    aws = FakeAws().network()
    assert run(aws, *argv) == 1
    assert aws.calls == []
    assert "no longer has the rule" in capsys.readouterr().err


@pytest.mark.parametrize(
    "cidr",
    ["10.0.0.0/15", "10.1.0.0/23", "10.1.0.0/28", "10.1.0.0", "10.1.0.7/16", "10.1.4.0/21", "fd00::/16",
     "example", "8.8.0.0/16", "198.18.0.0/16"],
)  # fmt: skip
@pytest.mark.parametrize("command", ["plan", "deploy"])
def test_a_range_the_template_cannot_use_is_refused_before_any_aws_call(command, cidr, capsys):
    aws = FakeAws()
    assert run(aws, command, *TARGET, "--vpc-cidr", cidr) == 1
    assert aws.calls == []
    assert "--vpc-cidr" in capsys.readouterr().err


@pytest.mark.parametrize(
    "cidr",
    ["10.1.0.0/16", "10.44.8.0/22", "172.20.0.0/18", "192.168.0.0/20", "100.64.0.0/16",
     # docker's default network: the build host keeps its bridge elsewhere, so a VPC may have it
     "172.17.0.0/16", "172.17.32.0/20"],
)  # fmt: skip
def test_a_private_range_between_a_16_and_a_22_is_accepted(cidr):
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--vpc-cidr", cidr) == 0


@pytest.mark.parametrize("cidr", ["192.0.0.0/16", "192.0.0.0/22", "192.0.0.0/20"])
@pytest.mark.parametrize("command", ["plan", "deploy"])
def test_a_range_that_overlaps_the_build_hosts_bridge_is_refused_before_any_aws_call(command, cidr, capsys):
    aws = FakeAws()
    assert run(aws, command, *TARGET, "--vpc-cidr", cidr) == 1
    assert aws.calls == []
    err = capsys.readouterr().err
    assert f"--vpc-cidr {cidr} overlaps 192.0.2.0/24: the network of docker's bridge on the build host" in err


def test_the_two_addresses_are_the_build_hosts():
    assert str(network.DOCKER_BRIDGE) == "192.0.2.0/24"
    unit = (REPO / "platform/buildhost/host/lpcoa-build-inputs.service").read_text()
    bound = unit.split("--bind ", 1)[1].split()[0]
    assert str(network.FILE_SERVICE_ADDRESS) == bound == "172.17.0.1"


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--vpc-id", "vpc-1"), ("--vpc-id", PUBLIC[0]),
        ("--public-subnet-ids", PUBLIC[0]), ("--public-subnet-ids", f"{PUBLIC[0]},{PUBLIC[0]}"),
        ("--public-subnet-ids", f"{PUBLIC[0]},{PUBLIC[1]},{PRIVATE[0]}"),
        ("--public-subnet-ids", f"{PUBLIC[0]} {PUBLIC[1]}"),
        ("--private-subnet-ids", f"{PRIVATE[0]},{VPC}"), ("--private-subnet-ids", f"{PRIVATE[0]},{PUBLIC[1]}"),
        ("--execute-api-vpc-endpoint-id", "vpc-endpoint"), ("--execute-api-vpc-endpoint-id", ENDPOINT_GROUP),
        ("--egress-cidr", NAT_ADDRESS), ("--egress-cidr", "203.0.113.0/24"), ("--egress-cidr", "10.1.0.9/32"),
        ("--egress-cidr", "192.168.3.4/32"), ("--egress-cidr", "example/32"),
    ],
)  # fmt: skip
def test_given_refuses_an_argument_of_the_wrong_shape_before_any_aws_call(flag, value, capsys):
    argv = ["given", *GIVEN]
    if flag in argv:
        argv[argv.index(flag) + 1] = value
    else:
        argv += [flag, value]
    aws = FakeAws().network()
    assert run(aws, *argv) == 1
    assert aws.calls == []
    assert flag in capsys.readouterr().err


@pytest.mark.parametrize("command", [*STACK_COMMANDS, "given"])
def test_credentials_of_another_account_stop_before_anything_is_read(command, tmp_path, capsys):
    aws = FakeAws(account=OTHER_ACCOUNT).deployed()
    output = tmp_path / "network.env"
    argv = [*GIVEN, "--output", str(output)] if command == "given" else [*TARGET, *extra_of(command, tmp_path)]
    assert run(aws, command, *argv) == 1
    assert aws.operations == ["get-caller-identity"]
    assert not output.exists()
    assert "do not belong to --account-id" in capsys.readouterr().err
    assert run(FakeAws(), "verify", "--stack-name", STACK, "--region", REGION, "--account-id", "v3") == 1


# ---- plan and deploy ------------------------------------------------------------------------


def test_plan_reads_only(capsys):
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.operations == ["get-caller-identity", "describe-stacks"]
    out = capsys.readouterr().out
    assert "would create it" in out and CIDR in out and "v3" in out
    aws.deployed()
    assert run(aws, "plan", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.writes == []


def test_plan_says_when_the_stack_has_another_range_than_asked(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "plan", *TARGET, "--vpc-cidr", "10.2.0.0/16") == 1
    assert aws.writes == []
    assert "does not change it" in capsys.readouterr().err


def test_deploy_creates_the_stack_once_then_turns_protection_on_and_verifies(capsys):
    aws = FakeAws()
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    create = next(call for call in aws.calls if call[1] == "create-stack")
    # The whole command line: what is not there matters as much. No --disable-rollback and no
    # --on-failure (a failed creation must roll back and leave nothing), no protection yet (a
    # failed stack must stay deletable), no capability (the template creates no role).
    assert create == (
        "cloudformation", "create-stack", "--stack-name", STACK,
        "--region", REGION, "--template-body", f"file://{HERE / 'network.yaml'}",
        "--parameters", "ParameterKey=EnvName,ParameterValue=v3", f"ParameterKey=VpcCidr,ParameterValue={CIDR}",
        "--tags", "Key=lpcoa:component,Value=network",
        "--output", "json",
    )  # fmt: skip
    assert aws.operations.index("wait") < aws.operations.index("update-termination-protection")
    assert aws.stack["EnableTerminationProtection"] is True
    out = capsys.readouterr().out
    assert "termination protection on" in out
    assert VPC in out and f"{NAT_ADDRESS}/32" in out and ENDPOINT in out
    # a second run changes nothing
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.writes == []


def test_the_environment_is_the_middle_of_the_stack_name():
    aws = FakeAws()
    target = ["--stack-name", "lpcoa-demo-vpc", "--region", REGION, "--account-id", ACCOUNT]
    assert run(aws, "deploy", *target, "--vpc-cidr", CIDR) == 0
    assert {p["ParameterKey"]: p["ParameterValue"] for p in aws.stack["Parameters"]}["EnvName"] == "demo"


def test_deploy_only_turns_protection_on_for_a_stack_that_exists():
    aws = FakeAws().deployed(protected=False)
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.writes == ["update-termination-protection"]


def test_deploy_never_changes_the_range_of_an_existing_stack(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", "10.2.0.0/16") == 1
    assert aws.writes == []
    err = capsys.readouterr().err
    assert CIDR in err and "10.2.0.0/16" in err and "does not change it" in err


def test_a_failed_creation_is_reported_and_not_protected(capsys):
    aws = FakeAws()
    aws.create_fails = True
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 1
    assert aws.writes == ["create-stack"], "protection would keep the failed stack from being deleted"
    err = capsys.readouterr().err
    assert "was not created: it is ROLLBACK_COMPLETE" in err and "nothing it created is left" in err
    assert "delete this failed stack" in err
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 1
    assert aws.writes == [], "a stack that is not complete is never touched"
    assert aws.stack["EnableTerminationProtection"] is False
    assert "is ROLLBACK_COMPLETE; this tool only creates the stack" in capsys.readouterr().err


@pytest.mark.parametrize(
    "status",
    ["ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "CREATE_FAILED", "DELETE_FAILED", "CREATE_IN_PROGRESS",
     "ROLLBACK_IN_PROGRESS", "REVIEW_IN_PROGRESS", "DELETE_IN_PROGRESS"],
)  # fmt: skip
def test_a_stack_that_is_not_complete_is_never_protected_or_taken_over(status, capsys):
    aws = FakeAws().deployed(protected=False)
    aws.stack["StackStatus"] = status
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 1
    assert aws.writes == []
    assert f"is {status}; this tool only creates the stack" in capsys.readouterr().err


def test_a_wait_that_fails_over_a_stack_that_is_complete_goes_on_to_protect_it(capsys):
    """Expired credentials, throttling or the waiter giving up are not a failed creation."""
    aws = FakeAws()
    aws.wait_error = "Unable to locate credentials"
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    captured = capsys.readouterr()
    assert "Unable to locate credentials" in captured.out and "CREATE_COMPLETE: going on" in captured.out
    assert "delete" not in captured.out + captured.err


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_FAILED"])
def test_a_wait_that_fails_over_an_unsettled_stack_says_to_look_not_to_delete(status, capsys):
    aws = FakeAws()
    aws.status_after_create = status
    aws.wait_error = "Waiter StackCreateComplete failed: Max attempts exceeded"
    assert run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR) == 1
    assert aws.writes == ["create-stack"]
    err = capsys.readouterr().err
    assert f"is {status}" in err and "Do not delete it" in err and "Run `plan`" in err
    assert "delete this failed stack" not in err and "was not created" not in err


def test_no_command_updates_or_deletes_anything(tmp_path):
    source = (HERE / "network.py").read_text()
    for forbidden in (
        "update-stack", "delete-stack", "change-set", "--disable-termination-protection",
        "--no-enable-termination-protection", "create-tags", "delete-", "modify-", "associate-", "authorize-",
        "create-vpc", "create-route", "create-nat", "create-security-group", "release-address",
    ):  # fmt: skip
        assert forbidden not in source, forbidden
    aws = FakeAws()
    run(aws, "deploy", *TARGET, "--vpc-cidr", CIDR)
    run(aws, "verify", *TARGET)
    run(aws, "vars", *TARGET, "--output", str(tmp_path / "network.env"))
    run(aws, "plan", *TARGET, "--vpc-cidr", CIDR)
    run(aws, "given", *GIVEN, "--output", str(tmp_path / "given.env"))
    reads = {operation for operation in aws.operations if operation.startswith("describe-")}
    others = {"get-caller-identity", "wait", "create-stack", "update-termination-protection"}
    assert set(aws.operations) - reads == others


# ---- verify ---------------------------------------------------------------------------------


def test_verify_passes_on_the_stack_deploy_leaves(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "verify", *TARGET) == 0
    assert aws.writes == []
    out = capsys.readouterr().out
    assert f"{STACK} ({REGION}): complete, termination protection on." in out
    for value in (VPC, CIDR, *ZONES, *PUBLIC, *PRIVATE, f"{NAT_ADDRESS}/32", ENDPOINT):
        assert value in out, value


def test_verify_accepts_one_route_table_for_both_private_subnets():
    aws = FakeAws().deployed()
    shared = aws.tables[2]
    shared["Associations"].append({"Main": False, "SubnetId": PRIVATE[1]})
    del aws.tables[3]
    aws.output("PrivateRouteTableIds", shared["RouteTableId"])
    assert run(aws, "verify", *TARGET) == 0


def _broken(change):
    aws = FakeAws().deployed()
    change(aws)
    return aws


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda a: setattr(a, "stack", None), "does not exist"),
        (lambda a: a.stack.update(StackStatus="ROLLBACK_COMPLETE"), "not complete"),
        (lambda a: a.stack.update(StackStatus="DELETE_FAILED"), "not complete"),
        (lambda a: a.stack.update(EnableTerminationProtection=False), "termination protection is off"),
        (lambda a: a.stack.update(Outputs=a.stack["Outputs"][:5]),
         "no output PrivateRouteTableIds, NatEgressCidr, ExecuteApiVpcEndpointId: it is not from network.yaml"),
        (lambda a: a.stack["Parameters"][0].update(ParameterValue="v9"), "created with EnvName 'v9'"),
        # the outputs are what the later steps are handed: their shapes
        (lambda a: a.output("VpcId", "vpc"), "the output VpcId"),
        (lambda a: a.output("PublicSubnetIds", PUBLIC[0]), "the output PublicSubnetIds"),
        (lambda a: a.output("PrivateSubnetIds", f"{PRIVATE[0]},{PRIVATE[0]}"), "the output PrivateSubnetIds"),
        (lambda a: a.output("AvailabilityZones", ZONES[0]), "the output AvailabilityZones"),
        (lambda a: a.output("PrivateRouteTableIds", ""), "no output PrivateRouteTableIds"),
        (lambda a: a.output("NatEgressCidr", NAT_ADDRESS), "the output NatEgressCidr"),
        (lambda a: a.output("ExecuteApiVpcEndpointId", "execute-api"), "the output ExecuteApiVpcEndpointId"),
        # ... and what they name is still there and still what the stack says
        (lambda a: a.vpcs.clear(), f"the VPC {VPC} is not in this account and region"),
        (lambda a: a.attributes.update(enableDnsHostnames=False), "enableDnsHostnames is off"),
        (lambda a: a.subnet(PRIVATE[0]).update(MapPublicIpOnLaunch=True), "launched in it a public address"),
        (lambda a: _added_range(a, PUBLIC[1]), f"(10.9.4.0/24) is not in the VPC's first range {CIDR}"),
        (lambda a: a.vpcs[0]["CidrBlockAssociationSet"].append({"CidrBlock": "192.0.2.0/25"}), "overlaps 192.0.2.0/24"),
        (lambda a: a.reroute(PRIVATE[1]), f"the private subnet {PRIVATE[1]}"),
        (lambda a: a.nats.clear(), f"the NAT gateway {NAT}"),
        (lambda a: a.nats[0]["NatGatewayAddresses"][0].update(PublicIp="203.0.113.99"),
         f"the stack reports the egress address {NAT_ADDRESS}/32"),
        (lambda a: a.vpcs[0].update(CidrBlock="10.9.0.0/16"), f"the stack reports the range {CIDR}"),
        (lambda a: a.output("AvailabilityZones", ",".join(ZONES[::-1])), "the stack reports the availability zones"),
        (lambda a: a.output("PrivateRouteTableIds", MAIN_TABLE), "the stack reports the private route tables"),
        (lambda a: a.endpoints[0].update(PrivateDnsEnabled=False), "private DNS"),
        (lambda a: a.endpoints.clear(), f"the endpoint {ENDPOINT} is not in this account and region"),
        (lambda a: a.prefix_lists.clear(), "prefix list"),
    ],
)  # fmt: skip
def test_verify_names_what_is_wrong_and_changes_nothing(change, message, capsys):
    aws = _broken(change)
    assert run(aws, "verify", *TARGET) == 1
    assert aws.writes == []
    assert message in capsys.readouterr().err


# ---- vars -----------------------------------------------------------------------------------


def test_vars_writes_the_nine_names_every_later_step_reads(tmp_path):
    aws = FakeAws().deployed()
    output = tmp_path / "out" / "network.env"
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    assert aws.writes == []
    assert list(values_of(output)) == NAMES
    assert values_of(output) == EXPECTED
    # the same stack again: nothing to do
    before = output.read_text()
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    assert output.read_text() == before


@pytest.mark.parametrize(("umask", "mode"), [(0o022, 0o644), (0o027, 0o640), (0o077, 0o600)])
def test_the_files_mode_is_the_callers_umask_as_for_the_addresses_file(umask, mode, tmp_path):
    addresses = _load("addresses_for_mode_test", REPO / "platform/addresses/addresses.py")
    before = os.umask(umask)
    try:
        ours = tmp_path / "network.env"
        assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(ours)) == 0
        theirs = tmp_path / "addresses.env"
        addresses.write_variables(theirs, "NAME=value\n")
        given = tmp_path / "given.env"
        assert run(FakeAws().network(), "given", *GIVEN, "--output", str(given)) == 0
    finally:
        os.umask(before)
    assert {path.stat().st_mode & 0o777 for path in (ours, theirs, given)} == {mode}


def test_the_file_is_read_by_the_deploy_tools_reader(tmp_path):
    envfile = _load("envfile_for_network_test", REPO / "integration/deploy/lpcoa_preflight/envfile.py")
    stack, given = tmp_path / "network.env", tmp_path / "given.env"
    assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(stack)) == 0
    assert run(FakeAws().network(), "given", *GIVEN, "--output", str(given)) == 0
    assert envfile.load(stack) == EXPECTED
    assert envfile.load(given) == EXPECTED_GIVEN


def test_vars_refuses_to_replace_a_file_that_names_another_network(tmp_path, capsys):
    output = tmp_path / "network.env"
    assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(output)) == 0
    before = output.read_text()
    other = FakeAws().deployed()
    other.nats[0]["NatGatewayAddresses"][0]["PublicIp"] = "203.0.113.77"
    other.output("NatEgressCidr", "203.0.113.77/32")
    assert run(other, "vars", *TARGET, "--output", str(output)) == 1
    assert output.read_text() == before
    assert "names another network" in capsys.readouterr().err


def test_vars_writes_nothing_for_a_stack_that_does_not_verify(tmp_path):
    output = tmp_path / "network.env"
    aws = _broken(lambda a: a.stack.update(EnableTerminationProtection=False))
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 1
    assert not output.exists()


@pytest.mark.parametrize("command", ["vars", "given"])
def test_the_file_is_refused_inside_a_repository(command, tmp_path, capsys):
    (tmp_path / "checkout" / ".git").mkdir(parents=True)
    aws = FakeAws().deployed()
    for output in (tmp_path / "checkout" / "deploy" / "network.env", HERE / "network.env"):
        argv = [*GIVEN, "--output", str(output)] if command == "given" else [*TARGET, "--output", str(output)]
        assert run(aws, command, *argv) == 1
        assert not output.exists()
        assert "inside a git repository" in capsys.readouterr().err


# ---- given: a VPC the operator already has --------------------------------------------------


def test_given_writes_eight_lines_the_same_names_without_the_route_tables(tmp_path, capsys):
    aws = FakeAws().network()
    output = tmp_path / "network.env"
    assert run(aws, "given", *GIVEN, "--output", str(output)) == 0
    assert list(values_of(output)) == [name for name in NAMES if name != ROUTE_TABLES]
    assert values_of(output) == EXPECTED_GIVEN and len(EXPECTED_GIVEN) == 8
    # not an empty line either: the name is absent, in the file and in what is printed
    assert ROUTE_TABLES not in output.read_text()
    out = capsys.readouterr().out
    assert ROUTE_TABLES not in out and f"LPCOA_IDP_EGRESS_CIDR={NAT_ADDRESS}/32" in out


def test_given_without_an_output_only_checks(tmp_path, capsys):
    aws = FakeAws().network()
    assert run(aws, "given", *GIVEN) == 0
    assert list(tmp_path.iterdir()) == []
    assert f"SCL_VPC_ID={VPC}" in capsys.readouterr().out


def test_given_only_describes(tmp_path):
    """Read-only: after the one call that says whose credentials these are, every call is a describe-*."""
    for aws, extra in (
        (FakeAws().network(), ["--output", str(tmp_path / "network.env")]),
        (FakeAws().network().second_nat(), []),  # refused
        (FakeAws().network().second_nat(), ["--egress-cidr", "203.0.113.50/32"]),
    ):
        run(aws, "given", *GIVEN, *extra)
        assert aws.calls[0][:2] == ("sts", "get-caller-identity")
        assert len(aws.calls) > 8
        for service, operation, *_ in aws.calls[1:]:
            assert service == "ec2" and operation.startswith("describe-"), (service, operation)
    source = (HERE / "network.py").read_text()
    assert "create-tags" not in source and '"--tags"' in source  # the one tag is the new stack's own


def test_given_asks_only_about_what_it_was_given():
    aws = FakeAws().network()
    assert run(aws, "given", *GIVEN) == 0
    # every describe call carries a filter (the stand-in refuses one without): nothing of the
    # account is listed beyond the VPC's own route tables
    for call in aws.calls[1:]:
        assert "--filters" in call or "--filter" in call or "--vpc-id" in call, call


def test_the_first_public_subnet_stays_first_and_the_private_subnets_follow_its_zones(tmp_path):
    """The operator's first public subnet is where the load balancers and the console host go."""
    output = tmp_path / "network.env"
    argv = ["given", *GIVEN, "--output", str(output)]
    argv[argv.index("--public-subnet-ids") + 1] = f"{PUBLIC[1]},{PUBLIC[0]}"
    assert run(FakeAws().network(), *argv) == 0
    found = values_of(output)
    assert found["SCL_VPC_PUBLIC_SUBNET_IDS"] == f"{PUBLIC[1]},{PUBLIC[0]}"
    assert found["SCL_VPC_AZS"] == f"{ZONES[1]},{ZONES[0]}"
    assert found["SCL_VPC_PRIVATE_SUBNET_IDS"] == f"{PRIVATE[1]},{PRIVATE[0]}"


def test_the_private_subnets_are_put_in_zone_order_whatever_order_they_were_given_in(tmp_path):
    output = tmp_path / "network.env"
    argv = ["given", *GIVEN, "--output", str(output)]
    argv[argv.index("--private-subnet-ids") + 1] = f"{PRIVATE[1]},{PRIVATE[0]}"
    assert run(FakeAws().network(), *argv) == 0
    assert values_of(output) == EXPECTED_GIVEN


def _other_vpc(aws, rows, key, value):
    next(row for row in rows if row[key] == value).update(VpcId="vpc-0bbbbbbbbbbbbbbb2")


SECOND_RANGE = {"CidrBlock": "10.9.0.0/16", "CidrBlockState": {"State": "associated"}}


def _in_dockers_default_network(aws, subnet_id):
    """The VPC's range is 172.17.0.0/16 and the subnet is its first /24, whose router is 172.17.0.1."""
    aws.network("172.17.0.0/16")
    first, moved = aws.subnet(PUBLIC[0]), aws.subnet(subnet_id)
    first["CidrBlock"], moved["CidrBlock"] = moved["CidrBlock"], first["CidrBlock"]


def _added_range(aws, subnet_id):
    """The VPC gains a second range and the subnet lies in it."""
    aws.vpcs[0]["CidrBlockAssociationSet"].append(SECOND_RANGE)
    aws.subnet(subnet_id).update(CidrBlock="10.9.4.0/24")
    aws.groups[0]["IpPermissions"][0]["IpRanges"].append({"CidrIp": "10.9.0.0/16"})


def _only_group_rules(aws, *rules):
    aws.groups[0]["IpPermissions"] = list(rules)


def _https(**source):
    return {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, **source}


# One case for every requirement of a given VPC: (what is wrong, the words that name the
# resource and what it lacks, the words that say what to do about it).
UNMET = {
    # where it is
    "the VPC is not there": (
        lambda a: a.vpcs.clear(), f"the VPC {VPC} is not in this account and region", "--vpc-id"),
    "the VPC is another account's, shared": (
        lambda a: a.vpcs[0].update(OwnerId=OTHER_ACCOUNT),
        f"the VPC {VPC} belongs to the account {OTHER_ACCOUNT}", "same account"),
    # its ranges, and the build host's subnet
    "the VPC's range overlaps the build host's bridge": (
        lambda a: a.vpcs[0].update(CidrBlock="192.0.2.0/24"),
        f"the VPC {VPC} has the range 192.0.2.0/24, which overlaps 192.0.2.0/24: the network of docker's bridge on "
        "the build host", "has no range there"),
    "a range added to the VPC later overlaps the build host's bridge": (
        lambda a: a.vpcs[0]["CidrBlockAssociationSet"].append(
            {"CidrBlock": "192.0.0.0/16", "CidrBlockState": {"State": "associated"}}),
        f"the VPC {VPC} has the range 192.0.0.0/16, which overlaps 192.0.2.0/24", "has no range there"),
    "the build host's subnet holds the address of its file service": (
        lambda a: _in_dockers_default_network(a, PRIVATE[0]),
        f"the private subnet {PRIVATE[0]} (172.17.0.0/24) contains 172.17.0.1", "in the other order"),
    "a private subnet is in a range added to the VPC later": (
        lambda a: _added_range(a, PRIVATE[1]),
        f"the private subnet {PRIVATE[1]} (10.9.4.0/24) is not in the VPC's first range {CIDR}",
        "Name four subnets inside"),
    "a public subnet is in a range added to the VPC later": (
        lambda a: _added_range(a, PUBLIC[0]),
        f"the public subnet {PUBLIC[0]} (10.9.4.0/24) is not in the VPC's first range {CIDR}",
        "admits what comes from inside the VPC by its first range alone"),
    "a subnet has no IPv4 range to compare": (
        lambda a: a.subnet(PUBLIC[1]).pop("CidrBlock"),
        f"the public subnet {PUBLIC[1]} (None) is not in the VPC's first range {CIDR}", "Name four subnets inside"),
    # DNS
    "DNS resolution is off": (
        lambda a: a.attributes.update(enableDnsSupport=False),
        f"the VPC {VPC}: enableDnsSupport is off", "turn on"),
    "DNS host names are off": (
        lambda a: a.attributes.update(enableDnsHostnames=False),
        f"the VPC {VPC}: enableDnsHostnames is off", "turn on"),
    # private subnets
    "a private subnet is not there": (
        lambda a: a.subnets.remove(a.subnet(PRIVATE[1])),
        f"the private subnet {PRIVATE[1]} is not in this account and region", "--private-subnet-ids"),
    "a private subnet is in another VPC": (
        lambda a: _other_vpc(a, a.subnets, "SubnetId", PRIVATE[0]),
        f"the private subnet {PRIVATE[0]} is in the VPC vpc-0bbbbbbbbbbbbbbb2, not in {VPC}", "of this VPC"),
    "both private subnets are in one zone": (
        lambda a: a.subnet(PRIVATE[1]).update(AvailabilityZone=ZONES[0]),
        f"the private subnets {PRIVATE[0]} and {PRIVATE[1]} are both in {ZONES[0]}", "two different availability"),
    "a private subnet has no default route": (
        lambda a: a.reroute(PRIVATE[1]),
        f"the private subnet {PRIVATE[1]} (route table {PRIVATE_TABLES[1]}) has no route for 0.0.0.0/0",
        "not supported in this release"),
    "a private subnet without a table of its own follows the main table, which has no default route": (
        lambda a: a.tables.remove(a.table_of(PRIVATE[0])),
        f"the private subnet {PRIVATE[0]} (route table {MAIN_TABLE}) has no route for 0.0.0.0/0", "NAT gateway"),
    "a private subnet's default route is the internet gateway": (
        lambda a: a.reroute(PRIVATE[0], GatewayId=INTERNET_GATEWAY),
        f"the private subnet {PRIVATE[0]} (route table {PRIVATE_TABLES[0]}) sends 0.0.0.0/0 to the internet "
        f"gateway {INTERNET_GATEWAY}", "public subnet"),
    "a private subnet's default route leads nowhere": (
        lambda a: a.table_of(PRIVATE[0])["Routes"][-1].update(State="blackhole"),
        f"the private subnet {PRIVATE[0]} (route table {PRIVATE_TABLES[0]}): its route for 0.0.0.0/0 is a blackhole",
        "no longer exists"),
    "a private subnet hands out public addresses": (
        lambda a: a.subnet(PRIVATE[1]).update(MapPublicIpOnLaunch=True),
        f"the private subnet {PRIVATE[1]} gives every instance launched in it a public address",
        "turn off auto-assign"),
    "a private subnet is nearly full": (
        lambda a: a.subnet(PRIVATE[1]).update(AvailableIpAddressCount=63),
        f"the private subnet {PRIVATE[1]} has 63 free addresses", "at least 64"),
    # public subnets
    "a public subnet is not there": (
        lambda a: a.subnets.remove(a.subnet(PUBLIC[0])),
        f"the public subnet {PUBLIC[0]} is not in this account and region", "--public-subnet-ids"),
    "a public subnet is in another VPC": (
        lambda a: _other_vpc(a, a.subnets, "SubnetId", PUBLIC[1]),
        f"the public subnet {PUBLIC[1]} is in the VPC vpc-0bbbbbbbbbbbbbbb2, not in {VPC}", "of this VPC"),
    "the public subnets are not in the private subnets' zones": (
        lambda a: a.subnet(PUBLIC[1]).update(AvailabilityZone=f"{REGION}c"),
        f"the public subnets are in {ZONES[0]}, {REGION}c and the private subnets in {ZONES[0]}, {ZONES[1]}",
        "the same two availability zones"),
    "a public subnet has no default route": (
        lambda a: a.tables.remove(a.table_of(PUBLIC[0])),
        f"the public subnet {PUBLIC[0]} (route table {MAIN_TABLE}) has no route for 0.0.0.0/0", "internet gateway"),
    "a public subnet leaves through a NAT gateway": (
        lambda a: a.reroute(PUBLIC[1], NatGatewayId=NAT),
        f"the public subnet {PUBLIC[1]} (route table {PUBLIC_TABLE}) sends 0.0.0.0/0 to {NAT}",
        "to an internet gateway"),
    # the execute-api endpoint
    "the endpoint is not there": (
        lambda a: a.endpoints.clear(),
        f"the endpoint {ENDPOINT} is not in this account and region", "--execute-api-vpc-endpoint-id"),
    "the endpoint is in another VPC": (
        lambda a: _other_vpc(a, a.endpoints, "VpcEndpointId", ENDPOINT),
        f"the endpoint {ENDPOINT} is in the VPC vpc-0bbbbbbbbbbbbbbb2, not in {VPC}", "in this VPC"),
    "the endpoint is of another service": (
        lambda a: a.endpoints[0].update(ServiceName=f"com.amazonaws.{REGION}.ssm"),
        f"the endpoint {ENDPOINT} is for com.amazonaws.{REGION}.ssm", "execute-api"),
    "the endpoint is a gateway endpoint": (
        lambda a: a.endpoints[0].update(VpcEndpointType="Gateway", ServiceName=f"com.amazonaws.{REGION}.s3"),
        f"the endpoint {ENDPOINT} is a Gateway endpoint", "interface endpoint"),
    "the endpoint's private DNS is off": (
        lambda a: a.endpoints[0].update(PrivateDnsEnabled=False),
        f"the endpoint {ENDPOINT} has private DNS off", "turn it on"),
    "the endpoint is not available": (
        lambda a: a.endpoints[0].update(State="pending"),
        f"the endpoint {ENDPOINT} is pending", "available"),
    "the endpoint's security group does not admit a private subnet": (
        lambda a: _only_group_rules(a, _https(IpRanges=[{"CidrIp": "10.1.2.0/24"}])),
        f"the endpoint {ENDPOINT}: its security group {ENDPOINT_GROUP} does not admit TCP 443 from the private "
        f"subnet {PRIVATE[1]} (10.1.3.0/24)", "add an inbound rule"),
    "the endpoint's security group admits another port": (
        lambda a: _only_group_rules(a, {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443,
                                        "IpRanges": [{"CidrIp": CIDR}]}),
        f"does not admit TCP 443 from the private subnet {PRIVATE[0]} (10.1.2.0/24)", "add an inbound rule"),
    "the endpoint's security group admits only other security groups": (
        lambda a: _only_group_rules(a, _https(UserIdGroupPairs=[{"GroupId": "sg-0bbbbbbbbbbbbbbb2"}])),
        f"does not admit TCP 443 from the private subnet {PRIVATE[0]} (10.1.2.0/24)", "by address range"),
    "the endpoint has no security group that can be read": (
        lambda a: a.groups.clear(),
        f"the endpoint {ENDPOINT}: its security group {ENDPOINT_GROUP} does not admit", "add an inbound rule"),
    # the address the private subnets leave from
    "the private subnets leave through two NAT gateways": (
        lambda a: a.second_nat(),
        f"the private subnets leave through different NAT gateways ({PRIVATE[0]} through {NAT}, "
        f"{PRIVATE[1]} through {SECOND_NAT})", "--egress-cidr"),
    "the default route is a transit gateway": (
        lambda a: [a.reroute(subnet, TransitGatewayId=TRANSIT_GATEWAY) for subnet in PRIVATE],
        f"the private subnet {PRIVATE[0]} sends 0.0.0.0/0 to {TRANSIT_GATEWAY}, which is not a NAT gateway",
        "--egress-cidr"),
    "the NAT gateway is gone": (
        lambda a: a.nats.clear(), f"the NAT gateway {NAT} is not in this account and region", "0.0.0.0/0"),
    "the NAT gateway is not available": (
        lambda a: a.nats[0].update(State="failed"), f"the NAT gateway {NAT} is failed", "available"),
    "the NAT gateway is a private one": (
        lambda a: a.nats[0].update(ConnectivityType="private", NatGatewayAddresses=[{"PrivateIp": "10.1.0.9"}]),
        f"the NAT gateway {NAT} has no public address", "--egress-cidr"),
    "the NAT gateway has two public addresses": (
        lambda a: a.nats[0]["NatGatewayAddresses"].append({"PublicIp": SECOND_NAT_ADDRESS, "IsPrimary": False}),
        f"the NAT gateway {NAT} has 2 public addresses", "--egress-cidr"),
    # S3's prefix list
    "S3's prefix list cannot be read": (
        lambda a: a.prefix_lists.clear(), f"the prefix list com.amazonaws.{REGION}.s3", "region"),
}  # fmt: skip


@pytest.mark.parametrize("case", UNMET)
def test_given_names_each_requirement_that_is_not_met(case, tmp_path, capsys):
    change, what, remedy = UNMET[case]
    aws = FakeAws().network()
    change(aws)
    output = tmp_path / "network.env"
    assert run(aws, "given", *GIVEN, "--output", str(output)) == 1
    assert not output.exists()
    err = capsys.readouterr().err
    assert what in err, err
    assert remedy in err, err
    assert "Nothing was written" in err
    # the VPC that meets everything is not reported for this: the case is what made it fail
    assert run(FakeAws().network(), "given", *GIVEN) == 0


def test_given_reports_every_unmet_requirement_at_once(capsys):
    aws = FakeAws().network()
    aws.attributes.update(enableDnsSupport=False)
    aws.subnet(PRIVATE[0]).update(AvailableIpAddressCount=3)
    aws.endpoints[0].update(PrivateDnsEnabled=False)
    aws.reroute(PUBLIC[1])
    assert run(aws, "given", *GIVEN) == 1
    err = capsys.readouterr().err
    for words in ("enableDnsSupport is off", "has 3 free addresses", "has private DNS off",
                  f"the public subnet {PUBLIC[1]}"):  # fmt: skip
        assert words in err
    assert err.count("\nnetwork: ") + err.startswith("network: ") >= 4


def _endpoint(service, *, private_dns=True, state="available", vpc=VPC, kind="Interface"):
    return {
        "VpcEndpointId": "vpce-0" + format(sum(map(ord, service + state + vpc)), "016x"), "VpcId": vpc, "VpcEndpointType": kind,
        "State": state, "ServiceName": f"com.amazonaws.{REGION}.{service}", "PrivateDnsEnabled": private_dns,
        "Groups": [{"GroupId": ENDPOINT_GROUP}],
    }  # fmt: skip


def test_an_endpoint_that_takes_over_the_gateways_host_names_without_answering_them_is_refused(capsys):
    """The VPC already has an endpoint for AgentCore with private DNS on, and none for its gateways.

    Inside such a VPC a gateway's host name resolves to nothing, so the console host cannot reach
    the environment's gateway: the tool catalogue cannot be registered and data cannot be read
    through the console.
    """
    aws = FakeAws().network()
    aws.endpoints.append(_endpoint("bedrock-agentcore"))
    assert run(aws, "given", *GIVEN) == 1
    err = capsys.readouterr().err
    assert f"com.amazonaws.{REGION}.bedrock-agentcore " in err and f"com.amazonaws.{REGION}.bedrock-agentcore.gateway" in err
    assert ".gateway.bedrock-agentcore." in err and "private DNS" in err
    # what to do about it is said, both ways
    assert "Create an interface endpoint for" in err and "or turn private DNS off" in err


@pytest.mark.parametrize(
    "more",
    [
        [],
        [_endpoint("bedrock-agentcore"), _endpoint("bedrock-agentcore.gateway")],
        [_endpoint("bedrock-agentcore", private_dns=False)],
        [_endpoint("bedrock-agentcore", state="deleting")],
        [_endpoint("bedrock-agentcore", vpc="vpc-0ffffffffffffffff")],
        [_endpoint("bedrock-agentcore.gateway")],
        [_endpoint("bedrock-agentcore-control"), _endpoint("ssm"), _endpoint("logs")],
        [_endpoint("s3", kind="Gateway", private_dns=False)],
    ],
    ids=["none besides execute-api", "both", "private DNS off", "being deleted", "in another VPC", "the gateway's alone", "others that take over nothing", "a gateway endpoint"],
)
def test_other_endpoints_in_the_vpc_that_leave_every_host_name_answered_are_fine(more, capsys):
    aws = FakeAws().network()
    aws.endpoints.extend(more)
    assert run(aws, "given", *GIVEN) == 0, capsys.readouterr().err


def test_the_gateways_endpoint_must_answer_too(capsys):
    aws = FakeAws().network()
    aws.endpoints.extend([_endpoint("bedrock-agentcore"), _endpoint("bedrock-agentcore.gateway", private_dns=False)])
    assert run(aws, "given", *GIVEN) == 1
    assert "bedrock-agentcore.gateway" in capsys.readouterr().err


def test_looking_at_the_vpcs_other_endpoints_is_one_read_only_call():
    aws = FakeAws().network()
    assert run(aws, "given", *GIVEN) == 0
    calls = [call for call in aws.calls if list(call[:2]) == ["ec2", "describe-vpc-endpoints"]]
    assert len(calls) == 2  # the named endpoint, and every endpoint of the VPC
    assert not [call for call in aws.calls if not re.match(r"describe-|get-|list-", call[1])]


def test_a_vpc_with_endpoints_only_and_no_nat_is_refused_with_the_reason(capsys):
    aws = FakeAws().network()
    for subnet in PRIVATE:
        aws.reroute(subnet)
    assert run(aws, "given", *GIVEN, "--egress-cidr", "203.0.113.50/32") == 1
    err = capsys.readouterr().err
    for subnet in PRIVATE:
        assert f"the private subnet {subnet}" in err
    assert "A VPC with endpoints only and no way out is not supported in this release" in err
    assert "package mirrors" in err


def test_an_egress_address_is_taken_from_the_operator_when_it_cannot_be_read(tmp_path):
    aws = FakeAws().network()
    for subnet in PRIVATE:
        aws.reroute(subnet, TransitGatewayId=TRANSIT_GATEWAY)
    output = tmp_path / "network.env"
    assert run(aws, "given", *GIVEN, "--egress-cidr", "203.0.113.50/32", "--output", str(output)) == 0
    assert values_of(output)["LPCOA_IDP_EGRESS_CIDR"] == "203.0.113.50/32"
    assert "describe-nat-gateways" not in aws.operations


def _more_than_one_address(aws):
    aws.nats[0]["NatGatewayAddresses"].append({"PublicIp": SECOND_NAT_ADDRESS, "IsPrimary": False})


def _nat_and_transit_gateway(aws):
    aws.reroute(PRIVATE[1], TransitGatewayId=TRANSIT_GATEWAY)


@pytest.mark.parametrize(
    ("change", "seen"),
    [
        (lambda a: a.second_nat(), f"{PRIVATE[0]} through {NAT}, {PRIVATE[1]} through {SECOND_NAT}"),
        (_nat_and_transit_gateway, f"{PRIVATE[0]} through {NAT}, {PRIVATE[1]} through {TRANSIT_GATEWAY}"),
        (_more_than_one_address, f"the NAT gateway {NAT} has 2 public addresses"),
    ],
)
def test_two_ways_out_are_accepted_with_the_operators_egress_address_and_a_notice(change, seen, tmp_path, capsys):
    output = tmp_path / "network.env"
    aws = FakeAws().network()
    change(aws)
    assert run(aws, "given", *GIVEN, "--egress-cidr", "203.0.113.50/32", "--output", str(output)) == 0
    assert values_of(output)["LPCOA_IDP_EGRESS_CIDR"] == "203.0.113.50/32"
    captured = capsys.readouterr()
    assert captured.err == ""
    notice = " ".join(captured.out.split())
    assert f"note: {seen}" in notice
    # what it means, in the two cases an operator can be in
    assert "--egress-cidr names one address block" in notice
    assert "open to everyone (the default) this changes nothing" in notice
    assert "a sign-out notice that arrives from another address does not get through" in notice
    assert "those sessions end at their own expiry" in notice
    # the file is the values and nothing else
    assert "note" not in output.read_text()


@pytest.mark.parametrize("egress", [[], ["--egress-cidr", f"{NAT_ADDRESS}/32"]])
def test_one_way_out_carries_no_notice(egress, capsys):
    assert run(FakeAws().network(), "given", *GIVEN, *egress) == 0
    assert "note:" not in capsys.readouterr().out


def test_one_target_that_is_not_a_nat_gateway_carries_no_notice(capsys):
    """What a transit gateway or a firewall leaves from cannot be read: nothing is claimed about it."""
    aws = FakeAws().network()
    for subnet in PRIVATE:
        aws.reroute(subnet, TransitGatewayId=TRANSIT_GATEWAY)
    assert run(aws, "given", *GIVEN, "--egress-cidr", "203.0.113.50/32") == 0
    assert "note:" not in capsys.readouterr().out


def test_two_ways_out_without_an_egress_address_are_still_refused(capsys):
    assert run(FakeAws().network().second_nat(), "given", *GIVEN) == 1
    captured = capsys.readouterr()
    assert "--egress-cidr" in captured.err and "note:" not in captured.out


def test_an_egress_address_that_contradicts_the_one_nat_gateway_is_refused(capsys):
    aws = FakeAws().network()
    assert run(aws, "given", *GIVEN, "--egress-cidr", "203.0.113.50/32") == 1
    err = capsys.readouterr().err
    assert f"--egress-cidr is 203.0.113.50/32, but the private subnets leave through the NAT gateway {NAT}" in err
    assert f"{NAT_ADDRESS}/32" in err
    assert run(aws, "given", *GIVEN, "--egress-cidr", f"{NAT_ADDRESS}/32") == 0


@pytest.mark.parametrize(
    "rule",
    [
        _https(IpRanges=[{"CidrIp": "10.0.0.0/8"}]),  # a wider range holds both subnets
        {"IpProtocol": "-1", "IpRanges": [{"CidrIp": CIDR}]},  # every protocol
        {"IpProtocol": "tcp", "FromPort": 0, "ToPort": 65535, "IpRanges": [{"CidrIp": CIDR}]},
        _https(IpRanges=[{"CidrIp": "10.1.2.0/24"}, {"CidrIp": "10.1.3.0/24"}]),  # each subnet by itself
    ],
)
def test_the_endpoints_security_group_may_admit_the_private_subnets_in_any_of_these_ways(rule):
    aws = FakeAws().network()
    _only_group_rules(aws, rule)
    assert run(aws, "given", *GIVEN) == 0


def test_a_second_security_group_on_the_endpoint_may_be_the_one_that_admits():
    aws = FakeAws().network()
    aws.groups[0]["IpPermissions"] = []
    aws.endpoints[0]["Groups"].append({"GroupId": "sg-0bbbbbbbbbbbbbbb2"})
    aws.groups.append({"GroupId": "sg-0bbbbbbbbbbbbbbb2", "IpPermissions": [_https(IpRanges=[{"CidrIp": CIDR}])]})
    assert run(aws, "given", *GIVEN) == 0


def test_a_vpc_in_dockers_default_network_is_accepted(tmp_path):
    """The build host pins its bridge elsewhere; only its own subnet must not start at that network."""
    aws = FakeAws().network("172.17.0.0/16")
    output = tmp_path / "network.env"
    assert run(aws, "given", *GIVEN, "--output", str(output)) == 0
    assert values_of(output)["SCL_VPC_CIDR_BLOCK"] == "172.17.0.0/16"


def test_only_the_first_private_subnet_is_asked_about_the_file_services_address(capsys):
    """The build host goes into the first private subnet: the one in the first public subnet's zone."""
    aws = FakeAws().network()
    _in_dockers_default_network(aws, PRIVATE[1])
    assert run(aws, "given", *GIVEN) == 0
    argv = ["given", *GIVEN]
    argv[argv.index("--public-subnet-ids") + 1] = f"{PUBLIC[1]},{PUBLIC[0]}"
    assert run(aws, *argv) == 1
    assert f"the private subnet {PRIVATE[1]} (172.17.0.0/24) contains 172.17.0.1" in capsys.readouterr().err


def test_a_second_range_is_accepted_when_the_four_subnets_are_in_the_first(tmp_path):
    aws = FakeAws().network()
    aws.vpcs[0]["CidrBlockAssociationSet"].append(SECOND_RANGE)
    output = tmp_path / "network.env"
    assert run(aws, "given", *GIVEN, "--output", str(output)) == 0
    # the one range handed on is the VPC's first: what the data service admits "from inside the VPC" by
    assert values_of(output)["SCL_VPC_CIDR_BLOCK"] == CIDR


def test_public_subnets_may_hand_out_public_addresses():
    aws = FakeAws().network()
    for subnet in PUBLIC:
        aws.subnet(subnet).update(MapPublicIpOnLaunch=True)
    assert run(aws, "given", *GIVEN) == 0


def test_given_refuses_to_replace_a_file_that_names_another_network(tmp_path, capsys):
    output = tmp_path / "network.env"
    assert run(FakeAws().network(), "given", *GIVEN, "--output", str(output)) == 0
    before = output.read_text()
    argv = ["given", *GIVEN, "--output", str(output)]
    argv[argv.index("--public-subnet-ids") + 1] = f"{PUBLIC[1]},{PUBLIC[0]}"
    assert run(FakeAws().network(), *argv) == 1
    assert output.read_text() == before
    assert "names another network" in capsys.readouterr().err


def test_an_aws_call_that_fails_is_reported_and_nothing_is_written(tmp_path, capsys):
    aws = FakeAws().network()
    answer = aws.__call__

    def denied(*arguments):
        if arguments[1] == "describe-route-tables":
            aws.calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 254, "", "UnauthorizedOperation: not authorized")
        return answer(*arguments)

    output = tmp_path / "network.env"
    assert network.main(["given", *GIVEN, "--output", str(output)], aws=denied) == 1
    assert not output.exists()
    assert "aws ec2 describe-route-tables failed: UnauthorizedOperation" in capsys.readouterr().err


# ---- the names -------------------------------------------------------------------------------


def test_the_stacks_own_vpc_and_a_given_one_are_checked_by_the_same_code():
    """What `verify` accepts of our VPC is what `given` asks of an operator's."""
    aws = FakeAws().deployed()
    assert run(aws, "verify", *TARGET) == 0
    ours = [call[1] for call in aws.calls if call[0] == "ec2"]
    aws.calls.clear()
    assert run(aws, "given", *GIVEN) == 0
    assert [call[1] for call in aws.calls if call[0] == "ec2"] == ours


def test_the_data_services_names_are_names_its_deploy_script_reads():
    context = (REPO / "coa/scripts/lib/cdk-context.sh").read_text()
    names = [name for name in NAMES if name.startswith("SCL_")]
    assert len(names) == 7
    for name in names:
        # turned into a context value of the network stack, not merely mentioned
        assert f'=${name}")' in context, name


def test_the_rules_used_are_rules_the_wiring_tool_has():
    ids = network.guard.Identifiers(
        region=REGION, launchpad_env="v3", gateway_name="-", target_name="-", runtime_arn="-",
        coa_prefix="-", coa_env="v3", identity_name="-",
    )  # fmt: skip
    have = {check.id for check in network.guard.static_checks(ids)}
    assert network.ENVIRONMENT_CHECKS <= have and network.REGION_CHECK in have
