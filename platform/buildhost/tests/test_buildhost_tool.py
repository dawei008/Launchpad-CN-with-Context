"""buildhost.py against a stand-in for the AWS CLI: no AWS call is made.

What matters here is what the tool refuses and what it never does: no default target, the
frozen environments refused before anything is read, nothing read or changed in another
account, a stack created at most once and never updated or deleted, termination protection
on before the host is reported as ready, and only the stack's own instance and bucket
acted on.

A build host stack has one of two shapes. The template of this repository takes the VPC and
the subnet by id. A stack that owns a VPC of its own stays as it is: the tool never updates
a stack. Every test that starts from an existing stack runs on both.
"""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]

_spec = importlib.util.spec_from_file_location("buildhost_under_test", HERE / "buildhost.py")
buildhost = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(buildhost)

sys.path.insert(0, str(REPO / "coa" / "scripts" / "lib"))
import deploy_target  # noqa: E402

ACCOUNT = "123456789012"
REGION = "cn-northwest-1"
STACK = "lpcoa-v3-buildhost"
TARGET = ["--stack-name", STACK, "--region", REGION, "--account-id", ACCOUNT]
IMAGE = "ami-0123456789abcdef0"
INSTANCE = "i-0123456789abcdef0"
VOLUME = "vol-0123456789abcdef0"
GROUP = "sg-0123456789abcdef0"
VPC = "vpc-0123456789abcdef0"
SUBNET = "subnet-0123456789abcdef0"
NETWORK = ["--vpc-id", VPC, "--subnet-id", SUBNET]
CREATE = ["--coa-prefix", "coa3", "--image-id", IMAGE, *NETWORK]
# What CloudFormation reports as the parameters of a stack, by the network the stack has.
GIVEN_NETWORK = {"VpcId": VPC, "SubnetId": SUBNET}
OWN_VPC = {"VpcCidr": "10.46.0.0/24"}
BUCKET = f"lpcoa-v3-artifacts-{ACCOUNT}-{REGION}"
WRITES = {
    "create-stack", "update-termination-protection", "start-instances", "stop-instances", "cp",
    "update-stack", "delete-stack", "terminate-instances", "deploy",
}  # fmt: skip


class FakeAws:
    """The AWS CLI calls the tool makes, over one account's state."""

    existing = GIVEN_NETWORK  # the network of a stack that was there before the test (`deployed`)

    def __init__(self, *, account=ACCOUNT, bucket_dir=None):
        self.account = account
        self.stack = None
        self.calls = []
        self.create_fails = False
        self.status_after_create = "CREATE_COMPLETE"  # what the stack is when the wait returns
        self.wait_error = None  # the wait itself fails with this message, whatever the stack is
        self.state = "running"
        self.http_tokens = "required"
        self.encrypted = True
        self.ingress = []
        self.instance_groups = [GROUP]
        self.attached = []
        self.public_address = False
        self.subnet_vpc = VPC  # the VPC the subnet named on the command line is in; None: no such subnet
        self.subnet_assigns_public_addresses = False
        self.subnet_range = "10.1.2.0/24"
        self.vpc_ranges = ["10.1.0.0/16"]  # the first is the VPC's primary range
        self.ping = "Online"
        self.pings = None  # a list: the answers of successive calls, then self.ping
        self.bucket_dir = bucket_dir

    # -- state helpers ---------------------------------------------------------------
    def deployed(self, *, protected=True, env="v3", prefix="coa3", name=STACK, network=None):
        network = self.existing if network is None else network
        parameters = {
            "EnvName": env, "CoaPrefix": prefix, "ImageId": IMAGE, "InstanceType": "m6i.2xlarge",
            "VolumeSizeGiB": "120", **network, "CdkBootstrapQualifier": "hnb659fds",
        }  # fmt: skip
        self.public_address = "VpcCidr" in network  # its own public subnet gave the host one
        self.stack = {
            "StackName": name, "StackStatus": "CREATE_COMPLETE",
            "EnableTerminationProtection": protected,
            "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in parameters.items()],
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in {
                "InstanceId": INSTANCE, "HostRoleName": f"lpcoa-{env}-buildhost",
                "HostRoleArn": f"arn:aws-cn:iam::{ACCOUNT}:role/lpcoa-{env}-buildhost",
                "ArtifactBucketName": BUCKET, "VpcId": "vpc-0123456789abcdef0", "SecurityGroupId": GROUP,
            }.items()],
        }  # fmt: skip
        return self

    @property
    def operations(self):
        return [call[1] for call in self.calls]

    @property
    def writes(self):
        return [operation for operation in self.operations if operation in WRITES]

    def argument(self, operation, flag):
        call = next(call for call in self.calls if call[1] == operation)
        return call[call.index(flag) + 1]

    def arguments(self, operation, flag):
        """Every value after ``flag``, up to the next option."""
        call = next(call for call in self.calls if call[1] == operation)
        values = []
        for item in call[call.index(flag) + 1 :]:
            if item.startswith("--"):
                break
            values.append(item)
        return values

    # -- the CLI ---------------------------------------------------------------------
    def __call__(self, *arguments):
        self.calls.append(arguments)
        service, operation = arguments[0], arguments[1]
        # In the China partition a call without the region fails (IAM answers
        # InvalidClientTokenId): every call names it, the global services included.
        assert "--region" in arguments, f"no --region: aws {service} {operation}"
        assert arguments[arguments.index("--region") + 1] == REGION, arguments
        handler = getattr(self, f"_{service}_{operation.replace('-', '_')}", None)
        if handler is None:
            raise AssertionError(f"unexpected AWS call: {service} {operation}")
        code, out, err = handler(arguments)
        return subprocess.CompletedProcess(arguments, code, json.dumps(out) if out is not None else "", err)

    def _sts_get_caller_identity(self, _):
        return 0, {"Account": self.account}, ""

    def _cloudformation_describe_stacks(self, arguments):
        if self.stack is None or self.stack["StackName"] != arguments[arguments.index("--stack-name") + 1]:
            return 254, None, "An error occurred (ValidationError): Stack with id x does not exist"
        return 0, {"Stacks": [self.stack]}, ""

    def _cloudformation_create_stack(self, arguments):
        assert self.stack is None
        parameters = dict(
            item.removeprefix("ParameterKey=").split(",ParameterValue=")
            for item in self.arguments("create-stack", "--parameters")
        )
        network = {key: parameters[key] for key in ("VpcId", "SubnetId")}  # the template requires both
        self.deployed(protected=False, env=parameters["EnvName"], prefix=parameters["CoaPrefix"], network=network)
        status = "ROLLBACK_COMPLETE" if self.create_fails else self.status_after_create
        if status != "CREATE_COMPLETE":
            # as CloudFormation reports it: the parameters stay, the outputs are not there
            self.stack.update(StackStatus=status, Outputs=[])
        return 0, {"StackId": "arn:aws-cn:cloudformation:::stack/x"}, ""

    def _cloudformation_wait(self, _):
        if self.wait_error:
            return 255, None, self.wait_error
        if self.stack["StackStatus"] != "CREATE_COMPLETE":
            return 255, None, "Waiter StackCreateComplete failed"
        return 0, None, ""

    def _cloudformation_update_termination_protection(self, _):
        self.stack["EnableTerminationProtection"] = True
        return 0, {}, ""

    def _ec2_describe_instances(self, arguments):
        assert arguments[arguments.index("--instance-ids") + 1] == INSTANCE
        address = {"PublicIpAddress": "192.0.2.10"} if self.public_address and self.state == "running" else {}
        return 0, {"Reservations": [{"Instances": [{
            "InstanceId": INSTANCE, "State": {"Name": self.state},
            "MetadataOptions": {"HttpTokens": self.http_tokens},
            "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": VOLUME}}],
            "SecurityGroups": [{"GroupId": group} for group in self.instance_groups],
            **address,
        }]}]}, ""  # fmt: skip

    def _ec2_describe_subnets(self, arguments):
        subnet = arguments[arguments.index("--subnet-ids") + 1]
        if self.subnet_vpc is None:
            return 254, None, f"An error occurred (InvalidSubnetID.NotFound): The subnet ID '{subnet}' does not exist"
        return 0, {"Subnets": [{
            "SubnetId": subnet, "VpcId": self.subnet_vpc, "CidrBlock": self.subnet_range,
            "MapPublicIpOnLaunch": self.subnet_assigns_public_addresses,
        }]}, ""  # fmt: skip

    def _ec2_describe_vpcs(self, arguments):
        vpc = arguments[arguments.index("--vpc-ids") + 1]
        associations = [{"CidrBlock": block, "CidrBlockState": {"State": "associated"}} for block in self.vpc_ranges]
        return 0, {"Vpcs": [{"VpcId": vpc, "CidrBlock": self.vpc_ranges[0], "CidrBlockAssociationSet": associations}]}, ""

    def _ec2_describe_volumes(self, _):
        return 0, {"Volumes": [{"VolumeId": VOLUME, "Encrypted": self.encrypted}]}, ""

    def _ec2_describe_security_groups(self, _):
        return 0, {"SecurityGroups": [{"GroupId": GROUP, "IpPermissions": self.ingress}]}, ""

    def _iam_list_attached_role_policies(self, _):
        def arn(name):
            owner = "aws" if not name.startswith("local:") else ACCOUNT
            return f"arn:aws-cn:iam::{owner}:policy/{name.removeprefix('local:')}"

        attached = [{"PolicyName": name.removeprefix("local:"), "PolicyArn": arn(name)} for name in self.attached]
        return 0, {"AttachedPolicies": attached}, ""

    def _ssm_describe_instance_information(self, _):
        ping = self.pings.pop(0) if self.pings else self.ping
        rows = [{"InstanceId": INSTANCE, "PingStatus": ping}] if ping else []
        return 0, {"InstanceInformationList": rows}, ""

    def _ec2_start_instances(self, arguments):
        assert arguments[arguments.index("--instance-ids") + 1] == INSTANCE
        self.state = "running"
        return 0, {}, ""

    def _ec2_stop_instances(self, arguments):
        assert arguments[arguments.index("--instance-ids") + 1] == INSTANCE
        self.state = "stopped"
        return 0, {}, ""

    def _ec2_wait(self, _):
        return 0, None, ""

    def _s3_cp(self, arguments):
        source, destination = arguments[2], arguments[3]
        assert destination.startswith(f"s3://{BUCKET}/"), destination
        target = self.bucket_dir / destination.removeprefix("s3://")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return 0, None, ""


def run(aws, *argv):
    return buildhost.main(list(argv), aws=aws)


def pytest_generate_tests(metafunc):
    """A test that starts from an existing stack (it calls ``deployed``) runs once per shape,
    unless it names the shape it is about."""
    names = set(metafunc.function.__code__.co_names)
    if "deployed" in names and not names & {"GIVEN_NETWORK", "OWN_VPC"}:
        metafunc.parametrize("existing_network", [GIVEN_NETWORK, OWN_VPC], ids=["given-network", "own-vpc"], indirect=True)


@pytest.fixture(autouse=True)
def existing_network(request, monkeypatch):
    network = getattr(request, "param", GIVEN_NETWORK)
    monkeypatch.setattr(FakeAws, "existing", network)
    return network


@pytest.fixture(autouse=True)
def naps(monkeypatch):
    """No test waits: the pauses the tool takes are recorded instead."""
    taken = []
    monkeypatch.setattr(buildhost, "SLEEP", taken.append)
    return taken


# ---- refusals, before any AWS call --------------------------------------------------------


def test_nothing_has_a_default():
    for missing in ("--stack-name", "--region", "--account-id", "--coa-prefix"):
        argv = ["plan", *TARGET, "--coa-prefix", "coa3"]
        at = argv.index(missing)
        del argv[at : at + 2]
        with pytest.raises(SystemExit) as stopped:
            run(FakeAws(), *argv)
        assert stopped.value.code == 2
    with pytest.raises(SystemExit):
        run(FakeAws(), "deploy", *TARGET, "--coa-prefix", "coa3", *NETWORK)  # no --image-id


@pytest.mark.parametrize(
    "name",
    [
        "coa-builder",  # a build host stack under the frozen prefix
        "coa-dev-network", "launchpad-cn-ec2", "launchpad-base",  # frozen product stacks
        "lpcoa-v3-addresses", "lpcoa-demo-x", "buildhost", "lpcoa--buildhost", "lpcoa-V3-buildhost",
        "lpcoa-v3-buildhost-2", "xlpcoa-v3-buildhost", "lpcoa-2v-buildhost",
    ],
)  # fmt: skip
def test_only_a_build_host_stack_name_is_accepted(name, capsys):
    aws = FakeAws()
    for command in ("plan", "deploy", "verify", "start", "stop"):
        extra = ["--coa-prefix", "coa3"] if command in ("plan", "deploy") else []
        extra += ["--image-id", IMAGE] if command == "deploy" else []
        assert run(aws, command, "--stack-name", name, "--region", REGION, "--account-id", ACCOUNT, *extra) == 1
    assert aws.calls == [], "refused before any AWS call"
    assert "lpcoa-<environment>-buildhost" in capsys.readouterr().err


def test_every_frozen_environment_of_the_list_is_refused(capsys):
    frozen = deploy_target.frozen_guard().load(deploy_target.FROZEN_LIST).coa_prefixes
    assert frozen, "the list this tool relies on is empty"
    for prefix in sorted(frozen):
        aws = FakeAws()
        argv = ["--stack-name", "lpcoa-v3-buildhost", "--region", REGION, "--account-id", ACCOUNT]
        argv += ["--coa-prefix", prefix]
        assert run(aws, "plan", *argv) == 1
        assert run(aws, "deploy", *argv, "--image-id", IMAGE) == 1
        assert aws.calls == []
        assert "frozen live environment" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("stack", "region", "prefix", "why"),
    [
        (STACK, REGION, "coa", "coa_prefix.not_live"),
        ("lpcoa-default-buildhost", REGION, "coa3", "launchpad_env.not_live"),
        (STACK, "us-east-1", "coa3", "region.shape"),
        (STACK, REGION, "coa-2", "coa_prefix.shape"),
        (STACK, REGION, "COA3", "coa_prefix.shape"),
    ],
)
def test_the_wiring_tools_rules_apply(stack, region, prefix, why, capsys):
    aws = FakeAws()
    argv = ["--stack-name", stack, "--region", region, "--account-id", ACCOUNT, "--coa-prefix", prefix]
    assert run(aws, "deploy", *argv, "--image-id", IMAGE) == 1
    assert aws.calls == []
    assert why in capsys.readouterr().err


def test_the_environment_rules_apply_to_commands_that_take_no_prefix(capsys):
    aws = FakeAws()
    for command in ("verify", "start", "stop"):
        account = ["--account-id", ACCOUNT]
        assert run(aws, command, "--stack-name", "lpcoa-default-buildhost", "--region", REGION, *account) == 1
        assert run(aws, command, "--stack-name", STACK, "--region", "us-west-2", *account) == 1
    assert aws.calls == []


def test_a_renamed_rule_of_the_wiring_tool_is_not_read_as_nothing_refused(monkeypatch, capsys):
    monkeypatch.setattr(buildhost.guard, "static_checks", lambda ids: [])
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3") == 1
    assert aws.calls == []
    assert "no longer has the rule" in capsys.readouterr().err


def test_the_rules_used_are_rules_the_wiring_tool_has():
    ids = buildhost.guard.Identifiers(
        region=REGION, launchpad_env="v3", gateway_name="-", target_name="-", runtime_arn="-",
        coa_prefix="coa3", coa_env="v3", identity_name="-",
    )  # fmt: skip
    have = {check.id for check in buildhost.guard.static_checks(ids)}
    assert buildhost.ENVIRONMENT_CHECKS | buildhost.PREFIX_CHECKS <= have
    assert buildhost.name_refusals("v3", REGION, "coa3") == []


def test_credentials_of_another_account_stop_everything(capsys):
    aws = FakeAws(account="210987654321").deployed()
    for command, extra in (
        ("plan", ["--coa-prefix", "coa3"]), ("deploy", ["--coa-prefix", "coa3", "--image-id", IMAGE]),
        ("verify", []), ("start", []), ("stop", []),
    ):  # fmt: skip
        assert run(aws, command, *TARGET, *extra) == 1
    assert set(aws.operations) == {"get-caller-identity"}
    assert "do not belong to --account-id" in capsys.readouterr().err
    assert run(FakeAws(), "verify", "--stack-name", STACK, "--region", REGION, "--account-id", "12345") == 1


# ---- plan and deploy ----------------------------------------------------------------------


def test_plan_reads_only(capsys):
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *NETWORK) == 0
    assert aws.writes == []
    out = capsys.readouterr().out
    assert "does not exist" in out and "coa3-v3" in out


def test_deploy_creates_the_stack_once_with_the_names_from_the_command_line(capsys):
    aws = FakeAws()
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    create = next(call for call in aws.calls if call[1] == "create-stack")
    # The whole command line: what is not there matters as much. No --disable-rollback and no
    # --on-failure (a failed creation must roll back, the bucket with it), no protection yet
    # (a failed stack must stay deletable), no capability beyond the named role.
    assert create == (
        "cloudformation", "create-stack", "--stack-name", STACK,
        "--region", REGION, "--template-body", f"file://{HERE / 'buildhost.yaml'}",
        "--capabilities", "CAPABILITY_NAMED_IAM",
        "--parameters", "ParameterKey=EnvName,ParameterValue=v3", "ParameterKey=CoaPrefix,ParameterValue=coa3",
        f"ParameterKey=ImageId,ParameterValue={IMAGE}",
        f"ParameterKey=VpcId,ParameterValue={VPC}", f"ParameterKey=SubnetId,ParameterValue={SUBNET}",
        "--tags", "Key=lpcoa:component,Value=buildhost",
        "--output", "json",
    )  # fmt: skip
    assert aws.operations.index("wait") < aws.operations.index("update-termination-protection")
    assert aws.stack["EnableTerminationProtection"] is True
    out = capsys.readouterr().out
    assert "termination protection on" in out and BUCKET in out
    # a second run changes nothing
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == []


def test_deploy_passes_the_size_only_when_asked():
    aws = FakeAws()
    argv = ["deploy", *TARGET, *CREATE]
    assert run(aws, *argv, "--instance-type", "m6i.xlarge", "--volume-size-gib", "200") == 0
    assert aws.arguments("create-stack", "--parameters")[5:] == [
        "ParameterKey=InstanceType,ParameterValue=m6i.xlarge", "ParameterKey=VolumeSizeGiB,ParameterValue=200",
    ]  # fmt: skip


def test_deploy_refuses_a_moving_image_reference(capsys):
    aws = FakeAws()
    latest = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
    assert run(aws, "deploy", *TARGET, "--coa-prefix", "coa3", "--image-id", latest, *NETWORK) == 1
    assert aws.writes == []


# ---- the network: given when the stack is created, never compared afterwards ---------------


@pytest.mark.parametrize("given", [[], ["--vpc-id", VPC], ["--subnet-id", SUBNET]], ids=["neither", "no-subnet", "no-vpc"])
def test_deploy_does_not_create_a_stack_without_the_vpc_and_the_subnet(given, capsys):
    aws = FakeAws()
    assert run(aws, "deploy", *TARGET, "--coa-prefix", "coa3", "--image-id", IMAGE, *given) == 1
    assert aws.writes == []
    err = capsys.readouterr().err
    assert "--vpc-id" in err and "--subnet-id" in err and "private subnet" in err
    # `plan` says the same instead of describing a creation that would be refused
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *given) == 1
    assert "--vpc-id" in capsys.readouterr().err


@pytest.mark.parametrize(
    "network",
    [
        ["--vpc-id", SUBNET, "--subnet-id", SUBNET], ["--vpc-id", VPC, "--subnet-id", VPC],
        ["--vpc-id", "10.46.0.0/24", "--subnet-id", SUBNET], ["--vpc-id", VPC, "--subnet-id", f"{SUBNET},{SUBNET}"],
        ["--vpc-id", "vpc-lpcoa-v3", "--subnet-id", SUBNET],
    ],
)  # fmt: skip
def test_the_vpc_and_the_subnet_are_ids(network, capsys):
    aws = FakeAws()
    assert run(aws, "deploy", *TARGET, "--coa-prefix", "coa3", "--image-id", IMAGE, *network) == 1
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *network) == 1
    assert aws.writes == [] and "describe-stacks" not in aws.operations, "refused before the stack is read"
    assert "must be" in capsys.readouterr().err


# The /24 networks on either side of the one docker's bridge is pinned to.
BELOW_BRIDGE, ABOVE_BRIDGE = (
    str(buildhost.ipaddress.ip_network((int(buildhost.DOCKER_BRIDGE.network_address) + step, 24))) for step in (-256, 256)
)


def network(aws, *, subnet=None, vpc=None):
    """The ranges of the subnet named on the command line and of its VPC."""
    aws.subnet_range = subnet or aws.subnet_range
    aws.vpc_ranges = vpc or aws.vpc_ranges


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda aws: setattr(aws, "subnet_vpc", "vpc-0fedcba9876543210"), "is in the VPC vpc-0fedcba9876543210, not in"),
        (lambda aws: setattr(aws, "subnet_vpc", None), "InvalidSubnetID.NotFound"),
        (lambda aws: setattr(aws, "subnet_assigns_public_addresses", True), "a public address"),
        # the subnet that has the file service's address: there it is the subnet's router
        (lambda aws: network(aws, subnet="172.17.0.0/24", vpc=["172.17.0.0/16"]), "(172.17.0.0/24) contains 172.17.0.1"),
        (lambda aws: network(aws, subnet="172.17.0.0/20", vpc=["10.1.0.0/16", "172.17.0.0/16"]), "contains 172.17.0.1"),
        (lambda aws: network(aws, subnet="172.17.0.0/16", vpc=["172.17.0.0/16"]), "contains 172.17.0.1"),
        # a VPC that has the network docker's bridge is pinned to, in any of its ranges
        (lambda aws: network(aws, vpc=["192.0.2.0/24"]), "192.0.2.0/24, which overlaps 192.0.2.0/24"),
        (lambda aws: network(aws, vpc=["192.0.0.0/16"]), "192.0.0.0/16, which overlaps 192.0.2.0/24"),
        (lambda aws: network(aws, vpc=["10.1.0.0/16", "192.0.2.128/25"]), "192.0.2.128/25, which overlaps"),
    ],
)  # fmt: skip
def test_a_network_the_host_could_not_work_in_is_refused_before_anything_is_created(change, message, capsys):
    aws = FakeAws()
    change(aws)
    assert run(aws, "deploy", *TARGET, *CREATE) == 1
    assert message in capsys.readouterr().err
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *NETWORK) == 1
    assert message in capsys.readouterr().err
    assert aws.writes == []


@pytest.mark.parametrize(
    ("subnet", "vpc"),
    [
        # 172.17.0.0/16 is where docker puts its bridge when left to choose. The host pins the
        # bridge elsewhere, so a VPC in that range, or with it as a later range, is like any other
        ("172.17.4.0/24", ["172.17.0.0/16"]),
        ("172.17.1.0/24", ["172.17.0.0/16"]),
        ("172.17.128.0/17", ["172.17.0.0/16"]),
        ("172.20.0.0/24", ["172.20.0.0/16", "172.17.0.0/16"]),
        ("172.17.0.16/28", ["172.17.0.0/24"]),
        # next to the bridge's network, not in it
        (ABOVE_BRIDGE, [ABOVE_BRIDGE]),
        ("10.1.2.0/24", ["10.1.0.0/16", BELOW_BRIDGE, "100.64.0.0/16"]),
    ],
)
def test_a_vpc_in_dockers_usual_range_is_accepted(subnet, vpc):
    aws = FakeAws()
    network(aws, subnet=subnet, vpc=vpc)
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *NETWORK) == 0
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]


def test_the_two_addresses_are_the_same_in_the_tool_the_template_and_the_unit():
    """The file service's address is part of the image hashes, and the bridge must stay out of
    its way: the tool refuses by the same two values the first-boot script configures."""
    unit = (HERE / "host" / "lpcoa-build-inputs.service").read_text()
    template = (HERE / "buildhost.yaml").read_text()
    address = str(buildhost.FILE_SERVICE_ADDRESS)
    assert unit.split("--bind ", 1)[1].split()[0] == address
    assert [line.split("--bind ", 1)[1].split()[0] for line in template.splitlines() if "--bind " in line] == [address]
    assert f"Address={address}/32" in template and f"ip addr add {address}/32 dev lpcoa0" in template
    bridge = json.loads(template.split("daemon.json", 1)[0].rsplit("echo '", 1)[1].split("'", 1)[0])
    assert buildhost.ipaddress.ip_interface(bridge["bip"]).network == buildhost.DOCKER_BRIDGE
    assert buildhost.FILE_SERVICE_ADDRESS not in buildhost.DOCKER_BRIDGE


def test_plan_says_where_the_host_would_be(capsys):
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *NETWORK) == 0
    assert aws.writes == []
    out = capsys.readouterr().out
    assert f"in the subnet {SUBNET} of the VPC {VPC}" in out and "no public address" in out


def test_only_the_commands_that_can_create_take_the_network():
    for command in buildhost.COMMANDS:
        extra = ["--coa-prefix", "coa3"] if command in ("plan", "deploy") else []
        extra += ["--image-id", IMAGE] if command == "deploy" else []
        extra += ["--repo", ".", "--ref", "main", "--commit", "0" * 40] if command == "send-bundle" else []
        if command in ("plan", "deploy"):
            args = buildhost.parser().parse_args([command, *TARGET, *extra, *NETWORK])
            assert (args.vpc_id, args.subnet_id) == (VPC, SUBNET)
        else:
            with pytest.raises(SystemExit):
                buildhost.parser().parse_args([command, *TARGET, *extra, *NETWORK])


@pytest.mark.parametrize(
    "given",
    [[], NETWORK, ["--vpc-id", "vpc-0fedcba9876543210", "--subnet-id", "subnet-0fedcba9876543210"]],
    ids=["none", "the-stacks-own", "another"],
)
def test_deploy_over_an_existing_stack_checks_it_and_does_not_compare_the_network(given, capsys):
    """The network of a stack is what it was created with. `deploy` never updates a stack, so a
    VPC or subnet given later could only be refused or ignored; a stack that owns its VPC has
    neither parameter to compare with."""
    aws = FakeAws().deployed()
    assert run(aws, "deploy", *TARGET, "--coa-prefix", "coa3", "--image-id", IMAGE, *given) == 0
    assert aws.writes == []
    assert "create-stack" not in aws.operations and "update-stack" not in aws.operations
    # ... not even read: the stack keeps the network it has, whatever is given
    made = set(aws.operations)
    assert not {"describe-subnets", "describe-vpcs"} & made
    # the checks are the ones `verify` makes
    assert {"describe-instances", "describe-volumes", "describe-security-groups", "list-attached-role-policies",
            "describe-instance-information"} <= made  # fmt: skip
    assert "termination protection on" in capsys.readouterr().out
    aws.ingress = [{"IpProtocol": "tcp", "FromPort": 22}]
    assert run(aws, "deploy", *TARGET, "--coa-prefix", "coa3", "--image-id", IMAGE, *given) == 1
    assert "inbound rule" in capsys.readouterr().err
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *given) == 1
    assert aws.writes == []


def test_a_stack_that_owns_its_vpc_has_no_network_parameter_and_is_served_all_the_same(tmp_path, capsys):
    """Spelled out once, not left to the parameter: the stack CloudFormation reports here has
    VpcCidr and neither VpcId nor SubnetId, and its host has a public address."""
    aws = FakeAws(bucket_dir=tmp_path / "s3").deployed(network=OWN_VPC, protected=False)
    names = {item["ParameterKey"] for item in aws.stack["Parameters"]}
    assert "VpcCidr" in names and not names & {"VpcId", "SubnetId"}
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == ["update-termination-protection"]
    for command in ("plan", "verify", "stop", "start", "verify"):
        extra = ["--coa-prefix", "coa3"] if command == "plan" else []
        assert run(aws, command, *TARGET, *extra) == 0, command
    assert aws.writes == ["update-termination-protection", "stop-instances", "start-instances"]
    assert not {"create-stack", "update-stack", "create-change-set", "delete-stack"} & set(aws.operations)


def test_a_failed_creation_is_reported_and_not_protected(capsys):
    aws = FakeAws()
    aws.create_fails = True
    assert run(aws, "deploy", *TARGET, *CREATE) == 1
    assert aws.writes == ["create-stack"], "protection would keep the failed stack from being deleted"
    err = capsys.readouterr().err
    assert "was not created: it is ROLLBACK_COMPLETE" in err and "the bucket included" in err
    assert "delete this failed stack" in err
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET, *CREATE) == 1
    assert aws.writes == [], "a stack that is not complete is never touched"
    assert "is ROLLBACK_COMPLETE; this tool only creates the stack" in capsys.readouterr().err


def test_a_wait_that_fails_over_a_stack_that_is_complete_goes_on_to_protect_it(capsys):
    """Expired credentials, throttling or the waiter giving up are not a failed creation."""
    aws = FakeAws()
    aws.wait_error = "Unable to locate credentials"
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    captured = capsys.readouterr()
    assert "Unable to locate credentials" in captured.out and "CREATE_COMPLETE: going on" in captured.out
    # deleting it now would leave a bucket nobody manages: nothing says to
    assert "delete" not in captured.out + captured.err


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_FAILED"])
def test_a_wait_that_fails_over_an_unsettled_stack_says_to_look_not_to_delete(status, capsys):
    aws = FakeAws()
    aws.status_after_create = status
    aws.wait_error = "Waiter StackCreateComplete failed: Max attempts exceeded"
    assert run(aws, "deploy", *TARGET, *CREATE) == 1
    assert aws.writes == ["create-stack"]
    err = capsys.readouterr().err
    assert f"is {status}" in err and "Do not delete it" in err and "Run `plan`" in err
    assert "delete this failed stack" not in err and "was not created" not in err


def test_deploy_never_changes_an_existing_stack(capsys):
    aws = FakeAws().deployed(prefix="coa4")
    assert run(aws, "deploy", *TARGET, *CREATE) == 1
    assert aws.writes == []
    assert "does not change them" in capsys.readouterr().err


def test_deploy_turns_protection_on_for_a_stack_that_lacks_it():
    aws = FakeAws().deployed(protected=False)
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert aws.writes == ["update-termination-protection"]


# ---- verify -------------------------------------------------------------------------------


def test_verify_passes_on_the_host_the_template_makes(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "verify", *TARGET) == 0
    assert aws.writes == []
    assert "Systems Manager: online" in capsys.readouterr().out


def test_verify_accepts_a_stopped_host_and_says_what_was_not_checked(capsys):
    aws = FakeAws().deployed()
    aws.state = "stopped"
    assert run(aws, "verify", *TARGET) == 0
    assert "describe-instance-information" not in aws.operations
    assert "was not checked" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda aws: aws.stack.update(EnableTerminationProtection=False), "termination protection is off"),
        (lambda aws: setattr(aws, "http_tokens", "optional"), "does not require IMDSv2"),
        (lambda aws: setattr(aws, "encrypted", False), "is not encrypted"),
        (lambda aws: setattr(aws, "ingress", [{"IpProtocol": "tcp", "FromPort": 22}]), "inbound rule"),
        (lambda aws: setattr(aws, "instance_groups", [GROUP, "sg-0fedcba9876543210"]), "not only the stack's"),
        (lambda aws: setattr(aws, "attached", ["AdministratorAccess"]), "attached (AdministratorAccess)"),
        (
            lambda aws: setattr(aws, "attached", ["AmazonSSMManagedInstanceCore", "ReadOnlyAccess"]),
            "managed policies attached (ReadOnlyAccess)",
        ),
        # a policy of the account's own under the same name is not the AWS-managed one
        (
            lambda aws: setattr(aws, "attached", ["local:AmazonSSMManagedInstanceCore"]),
            "managed policies attached (AmazonSSMManagedInstanceCore)",
        ),
        (lambda aws: setattr(aws, "ping", None), "not online in Systems Manager after 300 s (PingStatus None)"),
        (lambda aws: setattr(aws, "ping", "ConnectionLost"), "not online in Systems Manager after 300 s"),
        (lambda aws: setattr(aws, "state", "terminated"), "the instance is terminated"),
    ],
)
def test_verify_fails_on(change, message, capsys):
    aws = FakeAws().deployed()
    change(aws)
    assert run(aws, "verify", *TARGET) == 1
    assert aws.writes == []
    assert message in capsys.readouterr().err


def test_the_policy_this_accounts_automation_attaches_is_reported_and_is_not_a_failure(capsys):
    aws = FakeAws().deployed()
    aws.attached = ["AmazonSSMManagedInstanceCore"]
    assert run(aws, "verify", *TARGET) == 0
    assert aws.writes == [], "it is neither detached nor worked around"
    out = capsys.readouterr().out
    assert "AmazonSSMManagedInstanceCore is attached" in out and "not by the template" in out
    assert "can read every parameter of the account" in out
    assert "no managed policy attached" not in out


def test_verify_gives_the_agent_time_to_register_before_it_reports_the_host_offline(naps, capsys):
    aws = FakeAws().deployed()
    aws.pings = [None, None, "Online"]  # not registered yet, twice; then online
    assert run(aws, "verify", *TARGET) == 0
    assert naps == [buildhost.ONLINE_INTERVAL] * 2
    assert "Systems Manager: online" in capsys.readouterr().out
    # a host that never registers is reported after the whole wait, with how long it was
    naps.clear()
    aws.ping = None
    assert run(aws, "verify", *TARGET) == 1
    assert sum(naps) == buildhost.ONLINE_TIMEOUT
    assert f"after {buildhost.ONLINE_TIMEOUT} s" in capsys.readouterr().err
    # ... and the wait can be turned off
    naps.clear()
    assert run(aws, "verify", *TARGET, "--online-timeout", "0") == 1
    assert naps == []


def test_deploy_waits_for_the_agent_of_a_host_it_has_just_created(naps):
    aws = FakeAws()
    aws.pings = [None, "Online"]
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    assert naps == [buildhost.ONLINE_INTERVAL]


def test_every_aws_call_names_the_region():
    """The stand-in refuses a call without it; here every command is run so that every call is made."""
    aws = FakeAws()
    assert run(aws, "plan", *TARGET, "--coa-prefix", "coa3", *NETWORK) == 0
    assert run(aws, "deploy", *TARGET, *CREATE) == 0
    for command in ("verify", "stop", "start", "verify"):
        assert run(aws, command, *TARGET) == 0
    made = {(call[0], call[1]) for call in aws.calls}
    assert ("iam", "list-attached-role-policies") in made and ("sts", "get-caller-identity") in made
    assert len(made) >= 12
    for call in aws.calls:
        assert call[call.index("--region") + 1] == REGION, call


def test_a_stack_whose_name_and_environment_disagree_is_not_acted_on(capsys):
    aws = FakeAws().deployed(env="v4")
    for command in ("verify", "start", "stop"):
        assert run(aws, command, *TARGET) == 1
    assert aws.writes == []
    assert "disagree" in capsys.readouterr().err


def test_a_stack_made_by_hand_for_a_frozen_prefix_is_not_acted_on(capsys):
    aws = FakeAws().deployed(prefix="coa")
    for command in ("verify", "start", "stop"):
        assert run(aws, command, *TARGET) == 1
    assert aws.writes == []
    assert "frozen live environment" in capsys.readouterr().err


def test_a_stack_that_is_not_complete_or_not_this_template_is_refused(capsys):
    aws = FakeAws().deployed()
    aws.stack["StackStatus"] = "UPDATE_ROLLBACK_FAILED"
    assert run(aws, "verify", *TARGET) == 1
    aws = FakeAws().deployed()
    aws.stack["Outputs"] = aws.stack["Outputs"][1:]
    assert run(aws, "stop", *TARGET) == 1
    assert aws.writes == []
    assert run(FakeAws(), "verify", *TARGET) == 1  # no such stack


# ---- start and stop -----------------------------------------------------------------------


def test_stop_and_start_act_on_the_stacks_own_instance(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "stop", *TARGET) == 0
    assert aws.writes == ["stop-instances"] and aws.state == "stopped"
    assert aws.argument("stop-instances", "--instance-ids") == INSTANCE
    assert ("ec2", "wait", "instance-stopped", "--region", REGION, "--instance-ids", INSTANCE) in aws.calls
    aws.calls.clear()
    assert run(aws, "stop", *TARGET) == 0
    assert aws.writes == [], "already stopped"
    assert run(aws, "start", *TARGET) == 0
    assert aws.writes == ["start-instances"] and aws.state == "running"
    assert "fetch-build-inputs.sh --check" in capsys.readouterr().out
    aws.calls.clear()
    assert run(aws, "start", *TARGET) == 0
    assert aws.writes == []


def test_an_instance_in_transition_is_left_alone(capsys):
    aws = FakeAws().deployed()
    aws.state = "stopping"
    assert run(aws, "start", *TARGET) == 1
    assert aws.writes == []
    assert "wait until it has settled" in capsys.readouterr().err


def test_no_command_takes_an_instance_id_or_a_bucket():
    for command in buildhost.COMMANDS:
        for forbidden in ("--instance-id", "--bucket"):
            with pytest.raises(SystemExit):
                buildhost.parser().parse_args([command, *TARGET, forbidden, "x"])


# ---- send-bundle, and the host's side of it -----------------------------------------------

GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}  # fmt: skip


def git(repo, *arguments):
    done = subprocess.run(
        ["git", "-C", str(repo), *arguments], capture_output=True, text=True, env={**os.environ, **GIT_ENV}
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def release(tmp_path, monkeypatch):
    """A repository with two commits: the tag v1 on the first, the branch main on the second."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "source"
    script = repo / buildhost.FETCH_SCRIPT
    script.parent.mkdir(parents=True)
    shutil.copyfile(HERE / "host" / "fetch-bundle.sh", script)
    (repo / "coa").mkdir()
    (repo / "coa" / "file.txt").write_text("one\n")
    git(tmp_path, "init", "--quiet", "--initial-branch", "main", str(repo))
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "-m", "one")
    git(repo, "tag", "-a", "v1", "-m", "release 1")  # annotated: the bundle carries a tag object
    first = git(repo, "rev-parse", "HEAD")
    (repo / "coa" / "file.txt").write_text("two\n")
    git(repo, "commit", "--quiet", "-am", "two")
    return repo, first, git(repo, "rev-parse", "HEAD")


def send(aws, repo, ref, commit, *extra):
    return run(aws, "send-bundle", *TARGET, "--repo", str(repo), "--ref", ref, "--commit", commit, *extra)


def test_send_bundle_puts_the_bundle_its_checksum_and_the_fetch_script_in_the_stacks_bucket(release, tmp_path, capsys):
    repo, first, _ = release
    aws = FakeAws(bucket_dir=tmp_path / "s3").deployed()
    assert send(aws, repo, "v1", first) == 0
    assert aws.writes == ["cp", "cp", "cp"]
    stored = tmp_path / "s3" / BUCKET
    bundle = stored / "bundles" / f"{first}.bundle"
    recorded = (stored / "bundles" / f"{first}.bundle.sha256").read_text().split()
    assert recorded == [hashlib.sha256(bundle.read_bytes()).hexdigest(), bundle.name]
    assert (stored / "host" / "fetch-bundle.sh").read_text() == (HERE / "host" / "fetch-bundle.sh").read_text()
    assert f"--commit {first}" in capsys.readouterr().out


def test_send_bundle_refuses_a_ref_that_is_elsewhere_or_is_not_a_tag_or_branch(release, tmp_path, capsys):
    repo, first, second = release
    aws = FakeAws(bucket_dir=tmp_path / "s3").deployed()
    assert send(aws, repo, "main", first) == 1  # main has moved on
    git(repo, "checkout", "--quiet", "--detach", second)
    assert send(aws, repo, "HEAD", second) == 1  # detached: not a tag or a branch
    assert send(aws, repo, second, second) == 1  # a commit id is not a ref either
    assert send(aws, repo, "v1", first[:12]) == 1  # not a full commit id
    assert send(aws, repo, "nosuch", first) == 1
    assert aws.writes == []
    aws = FakeAws(bucket_dir=tmp_path / "s3")  # no stack: nowhere to send
    assert send(aws, repo, "v1", first) == 1
    assert aws.writes == []


FAKE_AWS_CLI = """#!/usr/bin/env python3
# `aws s3 cp s3://<bucket>/<key> <file>` over a directory; every call is logged.
import os, shutil, sys
arguments = sys.argv[1:]
with open(os.environ["FAKE_AWS_LOG"], "a") as log:
    log.write(" ".join(arguments) + "\\n")
assert arguments[:2] == ["s3", "cp"], arguments
paths = [item for item in arguments[2:] if not item.startswith("--") and item != os.environ["FAKE_REGION"]]
source, destination = paths
assert source.startswith("s3://"), source
stored = os.path.join(os.environ["FAKE_S3"], source[len("s3://"):])
if not os.path.exists(stored):
    sys.exit("fatal error: An error occurred (404) when calling the HeadObject operation: Not Found")
shutil.copyfile(stored, destination)
"""


@pytest.fixture
def host(tmp_path):
    """What fetch-bundle.sh sees on a build host: its environment file, an `aws` on PATH, a root directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "aws"
    cli.write_text(FAKE_AWS_CLI)
    cli.chmod(0o755)
    environment = tmp_path / "buildhost.env"
    environment.write_text(
        f"LPCOA_ENV=v3\nLPCOA_COA_PREFIX=coa3\nLPCOA_REGION={REGION}\nLPCOA_ARTIFACT_BUCKET={BUCKET}\n"
    )
    env = {
        **os.environ, **GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LPCOA_HOST_ENV": str(environment), "LPCOA_ROOT": str(tmp_path / "opt"),
        "FAKE_S3": str(tmp_path / "s3"), "FAKE_AWS_LOG": str(tmp_path / "aws.log"), "FAKE_REGION": REGION,
    }  # fmt: skip

    def fetch(*arguments, script=None, umask=None):
        script = script or tmp_path / "s3" / BUCKET / "host" / "fetch-bundle.sh"
        caller = (lambda: os.umask(umask)) if umask is not None else None
        return subprocess.run(["bash", str(script), *arguments], capture_output=True, text=True, env=env, preexec_fn=caller)

    fetch.root = tmp_path / "opt"
    fetch.log = tmp_path / "aws.log"
    return fetch


def test_a_sent_commit_arrives_as_a_clean_checkout_of_exactly_that_commit(release, host, tmp_path):
    repo, first, second = release
    aws = FakeAws(bucket_dir=tmp_path / "s3").deployed()
    assert send(aws, repo, "v1", first) == 0
    done = host("--commit", first)
    assert done.returncode == 0, done.stderr
    checkout = Path(done.stdout.splitlines()[-1])
    assert checkout == host.root / "src" / first
    assert git(checkout, "rev-parse", "HEAD") == first
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert (checkout / "coa" / "file.txt").read_text() == "one\n"
    # the check COA's deploy script makes before it deploys accepts this checkout
    assert deploy_target.checkout_refusal(checkout / "coa", first) is None
    # only the environment's own bucket was read, under bundles/
    for line in host.log.read_text().splitlines():
        assert f"s3://{BUCKET}/bundles/{first}.bundle" in line, line

    # the next commit: the whole history again, in a directory of its own
    assert send(aws, repo, "main", second) == 0
    done = host("--commit", second)
    assert done.returncode == 0, done.stderr
    assert (host.root / "src" / second / "coa" / "file.txt").read_text() == "two\n"
    assert (checkout / "coa" / "file.txt").read_text() == "one\n", "the earlier checkout is not touched"

    # asking again changes nothing and makes no call
    host.log.write_text("")
    again = host("--commit", second)
    assert again.returncode == 0 and "already exists" in again.stdout
    assert host.log.read_text() == ""


def test_a_checkout_that_is_no_longer_clean_is_refused_not_repaired(release, host, tmp_path):
    repo, first, _ = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "v1", first) == 0
    assert host("--commit", first).returncode == 0
    (host.root / "src" / first / "coa" / ".coverage").write_text("left by a test run\n")
    done = host("--commit", first)
    assert done.returncode == 1 and "is not clean" in done.stderr
    assert (host.root / "src" / first / "coa" / ".coverage").exists()


def modes(directory):
    """Path -> mode, for the tracked files of a checkout and the directories they are in."""
    files = [directory / name for name in git(directory, "ls-files").splitlines()]
    paths = {*files, *(parent for file in files for parent in file.parents if directory in (parent, *parent.parents))}
    return {str(path.relative_to(directory)): oct(path.stat().st_mode & 0o777) for path in paths}


def test_the_checkout_is_readable_by_other_users_whatever_the_callers_umask(release, host, tmp_path):
    """A job that runs this script with umask 077 must not leave every file 0600."""
    repo, first, _ = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "v1", first) == 0
    done = host("--commit", first, umask=0o077)
    assert done.returncode == 0, done.stderr
    found = modes(host.root / "src" / first)
    assert found["coa/file.txt"] == "0o644" and found["coa"] == "0o755" and found["."] == "0o755"
    assert all(int(mode, 8) & 0o004 for mode in found.values()), found


@pytest.mark.parametrize("path, mode", [("coa/file.txt", 0o600), ("coa/file.txt", 0o640), ("coa", 0o700), ("coa", 0o754), (".", 0o700)])
def test_a_checkout_other_users_cannot_read_is_refused_not_repaired(release, host, tmp_path, path, mode):
    repo, first, _ = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "v1", first) == 0
    assert host("--commit", first).returncode == 0
    target = host.root / "src" / first / path
    target.chmod(mode)
    done = host("--commit", first)
    assert done.returncode == 1 and "cannot be read by other users" in done.stderr and "umask" in done.stderr
    assert "1 tracked path(s)" in done.stderr and "move it away" in done.stderr
    assert target.stat().st_mode & 0o777 == mode


def test_send_bundle_sends_the_whole_history_and_takes_no_base(release, tmp_path):
    """Both hosts read the same object, and the console host has nothing to build on at
    first boot: the bundle of a commit carries every commit before it."""
    repo, first, second = release
    aws = FakeAws(bucket_dir=tmp_path / "s3").deployed()
    assert send(aws, repo, "main", second) == 0
    bundle = tmp_path / "s3" / BUCKET / "bundles" / f"{second}.bundle"
    empty = tmp_path / "empty.git"
    git(tmp_path, "init", "--quiet", "--bare", str(empty))
    git(empty, "bundle", "verify", "--quiet", str(bundle))     # nothing is required of the reader
    git(empty, "fetch", "--quiet", str(bundle), second)
    assert git(empty, "rev-list", "--count", second) == git(repo, "rev-list", "--count", second)


def test_a_bundle_of_a_range_made_by_hand_is_refused_without_what_it_builds_on(release, host, tmp_path):
    repo, first, second = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "main", second) == 0
    prefix = tmp_path / "s3" / BUCKET / "bundles"
    bundle = prefix / f"{second}.bundle"
    git(repo, "bundle", "create", str(bundle), f"{first}..main")   # in place of what was sent
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    (prefix / f"{second}.bundle.sha256").write_text(f"{digest}  {bundle.name}\n")
    done = host("--commit", second)
    assert done.returncode == 1 and "does not verify" in done.stderr
    assert not (host.root / "src").exists()


def test_a_bundle_that_is_not_the_file_that_was_sent_is_refused(release, host, tmp_path):
    repo, first, _ = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "v1", first) == 0
    bundle = tmp_path / "s3" / BUCKET / "bundles" / f"{first}.bundle"
    bundle.write_bytes(bundle.read_bytes() + b"x")
    done = host("--commit", first)
    assert done.returncode == 1 and "SHA-256" in done.stderr
    assert not (host.root / "src").exists()


def test_a_bundle_of_another_commit_under_this_commits_name_is_refused(release, host, tmp_path):
    repo, first, second = release
    assert send(FakeAws(bucket_dir=tmp_path / "s3").deployed(), repo, "v1", first) == 0
    bundles = tmp_path / "s3" / BUCKET / "bundles"
    shutil.copyfile(bundles / f"{first}.bundle", bundles / f"{second}.bundle")
    digest = hashlib.sha256((bundles / f"{second}.bundle").read_bytes()).hexdigest()
    (bundles / f"{second}.bundle.sha256").write_text(f"{digest}  {second}.bundle\n")
    done = host("--commit", second)
    assert done.returncode == 1 and f"not at {second}" in done.stderr
    assert not (host.root / "src" / second).exists()
    # and nothing of it stays behind to be picked up later
    assert git(host.root / "repo.git", "for-each-ref", f"refs/bundles/{second}/") == ""


def test_fetch_bundle_takes_a_full_commit_id_and_a_created_host_only(release, host, tmp_path):
    script = HERE / "host" / "fetch-bundle.sh"
    for arguments in ([], ["--commit"], ["--commit", "main"], ["--commit", "abc1234"], ["--branch", "main"]):
        assert host(*arguments, script=script).returncode == 2, arguments
    assert host.log.exists() is False
    repo, first, _ = release
    missing = subprocess.run(
        ["bash", str(script), "--commit", first], capture_output=True, text=True,
        env={**os.environ, "LPCOA_HOST_ENV": str(tmp_path / "absent.env"), "LPCOA_ROOT": str(tmp_path / "opt")},
    )  # fmt: skip
    assert missing.returncode == 1 and "not a build host" in missing.stderr
    unsent = host("--commit", first, script=script)
    assert unsent.returncode == 1 and "was it sent" in unsent.stderr
