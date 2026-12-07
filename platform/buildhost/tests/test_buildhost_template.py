"""Static checks on the build host stack (`platform/buildhost/buildhost.yaml`). Nothing is deployed.

cfn-lint says whether the template is valid (it runs here when it is installed); these
assertions say whether it is what the deployment plan relies on: no name of an environment
built in, the frozen prefixes refused, no network of its own (the VPC and the subnet are given
by id), no way in from outside, IMDSv2, an encrypted disk, a bucket of the environment's own,
and a role that is no wider than the README says.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
TEMPLATE_PATH = HERE / "buildhost.yaml"
UNIT_PATH = HERE / "host" / "lpcoa-build-inputs.service"
sys.path.insert(0, str(REPO / "coa" / "scripts" / "lib"))
import deploy_target  # noqa: E402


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


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def statements() -> list[tuple[str, dict]]:
    role = RESOURCES["HostRole"]["Properties"]
    return [
        (policy["PolicyName"], statement)
        for policy in role["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
    ]


def statement(sid: str) -> dict:
    found = [stmt for _, stmt in statements() if stmt.get("Sid") == sid]
    assert len(found) == 1, sid
    return found[0]


# ---- names: nothing has a default that names an environment ------------------------------


def test_nothing_that_names_an_environment_has_a_default():
    for name in ("EnvName", "CoaPrefix", "ImageId", "VpcId", "SubnetId"):
        assert "Default" not in PARAMETERS[name], name
    # The stack name is the caller's: no parameter carries one, and no default mentions one.
    assert not [name for name in PARAMETERS if "stack" in name.lower()]
    for name, parameter in PARAMETERS.items():
        assert not re.search(r"lpcoa|coa|launchpad|buildhost", str(parameter.get("Default", "")), re.I), name


def test_no_environment_is_built_into_the_template():
    # what the template creates and grants, without the descriptions (they give examples)
    defaults = [str(parameter.get("Default", "")) for parameter in PARAMETERS.values()]
    built = flat([RESOURCES, defaults, [output["Value"] for output in TEMPLATE["Outputs"].values()]])
    # the example names of the documentation, and the frozen environments' names
    for word in ("lpcoa-v3", "coa3", "coa-dev", "launchpad-", "/coa/"):
        assert word not in built, word
    assert not re.search(r"\b\d{12}\b", TEXT), "an account id"
    assert "arn:aws:" not in TEXT and "arn:aws-cn:" not in TEXT, "a fixed partition"
    assert "amazonaws.com" not in TEXT, "a fixed DNS suffix"
    assert not re.search(r"\bami-[0-9a-f]{8,}", TEXT)


def test_every_name_the_stack_creates_carries_the_environment():
    named = {"HostRole": "RoleName", "HostInstanceProfile": "InstanceProfileName", "ArtifactBucket": "BucketName"}
    for resource, key in named.items():
        value = RESOURCES[resource]["Properties"][key]["Fn::Sub"]
        assert value.startswith("lpcoa-${EnvName}-"), resource


def test_the_security_group_is_told_apart_by_its_tag_not_by_a_fixed_name():
    # Moving the host to another VPC replaces the group, and CloudFormation refuses to replace
    # a resource that has a fixed name: the new one would have to exist under the same name
    # before the old one is deleted.
    group = RESOURCES["HostSecurityGroup"]["Properties"]
    assert "GroupName" not in group
    tags = {tag["Key"]: tag["Value"] for tag in group["Tags"]}
    assert tags == {"Name": {"Fn::Sub": "lpcoa-${EnvName}-buildhost"}, "lpcoa:environment": {"Ref": "EnvName"}}


def test_environment_and_prefix_shapes_match_the_tool():
    _spec = importlib.util.spec_from_file_location("buildhost_for_template_test", HERE / "buildhost.py")
    buildhost = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(buildhost)
    env_pattern = PARAMETERS["EnvName"]["AllowedPattern"].strip("^$")
    assert buildhost.STACK_NAME.pattern == f"lpcoa-({env_pattern})-buildhost"
    assert sorted(TEMPLATE["Outputs"]) == sorted(buildhost.OUTPUTS)
    # the longest bucket name the patterns allow still fits S3's 63 characters
    longest = len("lpcoa-") + 12 + len("-artifacts-") + 12 + 1 + len("cn-northwest-1")
    assert longest <= 63


def test_the_frozen_prefixes_are_refused_by_the_template_itself():
    refused = set()
    for rule in TEMPLATE["Rules"].values():
        for assertion in rule["Assertions"]:
            inner = assertion["Assert"]["Fn::Not"][0]["Fn::Equals"]
            assert inner[0] == {"Ref": "CoaPrefix"}
            refused.add(inner[1])
    # The repository's one list (platform/guard), through the module the deploy scripts ask.
    guard = deploy_target.frozen_guard()
    assert refused == set(guard.load(deploy_target.FROZEN_LIST).coa_prefixes)
    # and the prefix cannot be written in a way the comparison misses: the shape every tool
    # accepts has no '-' or '_', so the frozen family (coa-..., coa_...) cannot be given at all
    assert PARAMETERS["CoaPrefix"]["AllowedPattern"] == f"^{guard.COA_PREFIX.pattern}$"


# ---- network: none of its own; a VPC and a private subnet given by id ----------------------


def test_the_stack_is_exactly_these_resources():
    assert sorted(res["Type"] for res in RESOURCES.values()) == sorted(
        [
            "AWS::EC2::SecurityGroup", "AWS::S3::Bucket", "AWS::S3::BucketPolicy",
            "AWS::IAM::Role", "AWS::IAM::InstanceProfile", "AWS::EC2::Instance",
        ]
    )  # fmt: skip  no ingress rule resource
    assert not any("Condition" in res for res in RESOURCES.values()), "no switch: one shape only"
    assert "Conditions" not in TEMPLATE


def test_the_stack_creates_no_network():
    """The VPC, its subnets, routes and gateways belong to whoever made the VPC: the
    environment's VPC stack, or the operator. This stack only places a host in it, so creating
    it takes no VPC of the region's quota and deleting it leaves the network as it was."""
    network = re.compile(
        r"AWS::EC2::(VPC|Subnet|Route|NetworkAcl|EIP|NetworkInterface|DHCPOptions|TransitGateway|[A-Za-z]*Gateway)"
    )
    assert not [res["Type"] for res in RESOURCES.values() if network.match(res["Type"])]
    assert {res["Type"] for res in RESOURCES.values() if res["Type"].startswith("AWS::EC2::")} == {
        "AWS::EC2::SecurityGroup", "AWS::EC2::Instance",
    }  # fmt: skip
    # nothing is looked up to place the host either: the subnet decides the availability zone
    assert "Fn::GetAZs" not in flat(RESOURCES) and "Fn::ImportValue" not in flat(RESOURCES)


def test_no_inbound_rule_anywhere():
    groups = of_type("AWS::EC2::SecurityGroup")
    assert list(groups) == ["HostSecurityGroup"]
    assert "SecurityGroupIngress" not in groups["HostSecurityGroup"]["Properties"]
    assert not of_type("AWS::EC2::SecurityGroupIngress")
    assert "SecurityGroupIngress" not in TEXT.replace("# No SecurityGroupIngress", "")
    host = RESOURCES["Host"]["Properties"]
    assert host["SecurityGroupIds"] == [{"Ref": "HostSecurityGroup"}]
    assert "KeyName" not in host, "no SSH key: the only way in is Systems Manager"


def test_the_vpc_and_the_subnet_are_the_ones_given():
    assert PARAMETERS["VpcId"]["Type"] == "AWS::EC2::VPC::Id"
    assert PARAMETERS["SubnetId"]["Type"] == "AWS::EC2::Subnet::Id"
    assert RESOURCES["HostSecurityGroup"]["Properties"]["VpcId"] == {"Ref": "VpcId"}
    host = RESOURCES["Host"]
    assert host["Properties"]["SubnetId"] == {"Ref": "SubnetId"}
    assert "DependsOn" not in host, "the route out is the subnet's, not a resource of this stack"
    # the network is given as these two ids and nothing else: no range, no zone, and no security
    # group or bucket of another stack
    given = [name for name in PARAMETERS if re.search(r"vpc|subnet|cidr|zone|securitygroup|bucket", name, re.I)]
    assert given == ["VpcId", "SubnetId"]


def test_the_host_asks_for_no_public_address():
    """Outbound traffic leaves through the subnet's NAT route. An interface declared on the
    instance is the only place a template can ask for an address."""
    host = RESOURCES["Host"]["Properties"]
    assert "NetworkInterfaces" not in host
    assert "AssociatePublicIpAddress" not in TEXT and "MapPublicIpOnLaunch" not in TEXT
    assert not of_type("AWS::EC2::EIP") and not of_type("AWS::EC2::EIPAssociation")


def test_the_outputs_are_these_six():
    outputs = TEMPLATE["Outputs"]
    assert sorted(outputs) == [
        "ArtifactBucketName", "HostRoleArn", "HostRoleName", "InstanceId", "SecurityGroupId", "VpcId",
    ]  # fmt: skip
    assert outputs["VpcId"]["Value"] == {"Ref": "VpcId"}
    assert outputs["InstanceId"]["Value"] == {"Ref": "Host"}
    assert outputs["SecurityGroupId"]["Value"] == {"Fn::GetAtt": "HostSecurityGroup.GroupId"}


# ---- the instance -------------------------------------------------------------------------


def test_imdsv2_is_required_and_containers_cannot_reach_it():
    options = RESOURCES["Host"]["Properties"]["MetadataOptions"]
    assert options["HttpTokens"] == "required"
    assert options["HttpPutResponseHopLimit"] == 1


def test_every_volume_is_encrypted():
    mappings = RESOURCES["Host"]["Properties"]["BlockDeviceMappings"]
    assert mappings, "the root volume must be declared, or the image's unencrypted default applies"
    assert mappings[0]["DeviceName"] == "/dev/xvda"
    for mapping in mappings:
        assert mapping["Ebs"]["Encrypted"] is True
        assert mapping["Ebs"]["VolumeType"] == "gp3"


def test_the_image_is_an_id_not_a_moving_parameter():
    # a "latest" SSM parameter resolves to a newer image at every stack update, which
    # replaces the instance and deletes its disk
    assert PARAMETERS["ImageId"]["Type"] == "AWS::EC2::Image::Id"
    assert "ami-amazon-linux-latest" not in TEXT


def test_the_host_can_be_stopped_and_started():
    host = RESOURCES["Host"]["Properties"]
    assert host["InstanceInitiatedShutdownBehavior"] == "stop"
    assert not of_type("AWS::EC2::EIP"), "a stopped host must not keep paying for an address"
    assert "InstanceMarketOptions" not in host and "LaunchTemplate" not in host


def user_data() -> str:
    return RESOURCES["Host"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]


def test_the_file_service_is_a_unit_enabled_at_first_boot():
    script = user_data()
    embedded = script.split("lpcoa-build-inputs.service <<'UNIT'\n", 1)[1].split("\nUNIT\n", 1)[0] + "\n"
    assert embedded == UNIT_PATH.read_text(encoding="utf-8"), "the template's unit and host/ differ"
    assert "systemctl enable lpcoa-build-inputs.service" in script
    # enabled before the package install, so a failed install does not leave it disabled
    assert script.index("systemctl enable lpcoa-build-inputs.service") < script.index("dnf install")
    assert "${" not in embedded, "Fn::Sub would substitute inside the unit"


def test_first_boot_writes_which_environment_the_host_belongs_to():
    script = user_data()
    block = script.split("buildhost.env <<'ENV'\n", 1)[1].split("\nENV\n", 1)[0]
    assert block.splitlines() == [
        "LPCOA_ENV=${EnvName}", "LPCOA_COA_PREFIX=${CoaPrefix}",
        "LPCOA_REGION=${AWS::Region}", "LPCOA_ARTIFACT_BUCKET=${ArtifactBucket}",
    ]  # fmt: skip
    # nothing else is substituted, and the script makes no AWS call and fetches nothing by URL
    assert set(re.findall(r"\$\{([^}]+)\}", script)) == {"EnvName", "CoaPrefix", "AWS::Region", "ArtifactBucket"}
    assert not re.search(r"\baws\s|curl|wget|https?://", script)


STUB = """#!/bin/sh
echo "$(basename "$0") $*" >>"$LOG"
"""


def first_boot(tmp_path) -> tuple[Path, list[str]]:
    """Run the first-boot script as the host would, with /etc and /opt under a directory of the
    test's and the commands that change the system recorded instead of run. Returns that
    directory and the commands, in order."""
    root = tmp_path / "root"
    (root / "etc" / "systemd" / "system").mkdir(parents=True)
    values = {"EnvName": "v3", "CoaPrefix": "coa3", "AWS::Region": "cn-northwest-1", "ArtifactBucket": "lpcoa-v3-artifacts"}
    script = re.sub(r"\$\{([^}]+)\}", lambda match: values[match[1]], user_data())
    script = re.sub(r"(?<![\w.])/(etc|opt)/", rf"{root}/\1/", script)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "dnf", "ip"):
        (bin_dir / name).write_text(STUB)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "commands.log"
    log.touch()
    environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(log)}
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=environment)
    assert done.returncode == 0 and done.stderr == "", done.stderr
    return root, log.read_text().splitlines()


def test_first_boot_pins_dockers_bridge_away_from_any_vpc(tmp_path):
    """Left to choose, docker takes 172.17.0.0/16 for its bridge, or another range when the host
    is already in that one. Either way a VPC that has the range breaks: the file service
    cannot bind its address, or the host cannot reach the VPC's addresses in it."""
    root, commands = first_boot(tmp_path)
    assert json.loads((root / "etc/docker/daemon.json").read_text()) == {"bip": "192.0.2.1/24"}
    assert commands.index("dnf install -y docker git") < commands.index("systemctl enable --now docker")
    # written before docker is installed: the package's first start reads it
    script = user_data()
    assert script.index("daemon.json") < script.index("dnf install")


def test_first_boot_gives_the_file_service_its_address_on_an_interface_of_its_own(tmp_path):
    root, commands = first_boot(tmp_path)
    network = root / "etc/systemd/network"
    assert (network / "10-lpcoa0.netdev").read_text() == "[NetDev]\nName=lpcoa0\nKind=dummy\n"
    assert (network / "10-lpcoa0.network").read_text() == (
        "[Match]\nName=lpcoa0\n\n[Network]\nAddress=172.17.0.1/32\nLinkLocalAddressing=no\nIPv6AcceptRA=no\n"
    )
    # systemd-networkd runs as a user of its own: the files are readable whatever the umask was
    for name in ("10-lpcoa0.netdev", "10-lpcoa0.network"):
        assert (network / name).stat().st_mode & 0o777 == 0o644, name
    # ... and the address is there in this boot too, before the service that binds it is started
    now = ["ip link add lpcoa0 type dummy", "ip link set lpcoa0 up", "ip addr add 172.17.0.1/32 dev lpcoa0"]
    at = commands.index(now[0])
    assert commands[at : at + 3] == now
    assert at < commands.index("dnf install -y docker git") < commands.index("systemctl start lpcoa-build-inputs.service")


def test_first_boot_leaves_the_rest_as_it_was(tmp_path):
    root, commands = first_boot(tmp_path)
    unit = (root / "etc/systemd/system/lpcoa-build-inputs.service").read_text().replace(str(root), "")
    assert unit == UNIT_PATH.read_text(encoding="utf-8")
    assert (root / "etc/lpcoa/buildhost.env").read_text().splitlines() == [
        "LPCOA_ENV=v3", "LPCOA_COA_PREFIX=coa3", "LPCOA_REGION=cn-northwest-1", "LPCOA_ARTIFACT_BUCKET=lpcoa-v3-artifacts",
    ]  # fmt: skip
    assert [line for line in commands if not line.startswith("ip ")] == [
        "systemctl daemon-reload", "systemctl enable lpcoa-build-inputs.service", "dnf install -y docker git",
        "systemctl enable --now docker", "systemctl start lpcoa-build-inputs.service",
    ]  # fmt: skip


def test_the_first_boot_script_fits_the_user_data_limit():
    # EC2 takes 16 KB of user data, counted before it is base64-encoded
    longest = {"EnvName": "x" * 12, "CoaPrefix": "x" * 16, "AWS::Region": "cn-northwest-1", "ArtifactBucket": "x" * 63}
    rendered = re.sub(r"\$\{([^}]+)\}", lambda match: longest[match[1]], user_data())
    assert len(rendered.encode("utf-8")) < 4096, "a quarter of the limit: what is added here stays small"


# ---- the bucket ---------------------------------------------------------------------------


def test_the_bucket_is_the_environments_own_and_private():
    bucket = RESOURCES["ArtifactBucket"]
    properties = bucket["Properties"]
    assert properties["BucketName"] == {"Fn::Sub": "lpcoa-${EnvName}-artifacts-${AWS::AccountId}-${AWS::Region}"}
    assert set(properties["PublicAccessBlockConfiguration"].values()) == {True}
    assert len(properties["PublicAccessBlockConfiguration"]) == 4
    rule = properties["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
    assert rule["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    assert properties["OwnershipControls"]["Rules"] == [{"ObjectOwnership": "BucketOwnerEnforced"}]
    assert properties["VersioningConfiguration"]["Status"] == "Enabled"
    # kept with the stack gone, but not left behind by a failed first creation
    assert bucket["DeletionPolicy"] == "RetainExceptOnCreate" and bucket["UpdateReplacePolicy"] == "Retain"


def test_the_bucket_policy_only_denies():
    policy = RESOURCES["ArtifactBucketPolicy"]["Properties"]
    assert policy["Bucket"] == {"Ref": "ArtifactBucket"}
    (only,) = policy["PolicyDocument"]["Statement"]
    assert only["Effect"] == "Deny" and only["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


# ---- the role -----------------------------------------------------------------------------


def test_the_role_is_for_this_instance_only_and_has_no_managed_policy():
    role = RESOURCES["HostRole"]["Properties"]
    (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust == {
        "Effect": "Allow", "Principal": {"Service": {"Fn::Sub": "ec2.${AWS::URLSuffix}"}}, "Action": "sts:AssumeRole",
    }  # fmt: skip
    # AmazonSSMManagedInstanceCore reads every parameter of the account; AdministratorAccess
    # and the like have no place here either
    assert "ManagedPolicyArns" not in role
    assert "PermissionsBoundary" not in role
    assert "iam::aws:policy" not in TEXT and "AdministratorAccess" not in TEXT.replace("# ", "")
    assert RESOURCES["HostInstanceProfile"]["Properties"]["Roles"] == [{"Ref": "HostRole"}]
    assert len(of_type("AWS::IAM::Role")) == 1
    assert not of_type("AWS::IAM::Policy") and not of_type("AWS::IAM::ManagedPolicy")


def test_no_statement_is_a_wildcard_grant():
    for policy, stmt in statements():
        where = f"{policy}/{stmt.get('Sid')}"
        assert stmt["Effect"] == "Allow", where
        assert "NotAction" not in stmt and "NotResource" not in stmt, where
        assert stmt.get("Sid"), where
        for action in as_list(stmt["Action"]):
            # no "*", no "*:*", no "service:*", no "service:Verb*"
            assert re.fullmatch(r"[a-z0-9-]+:[A-Za-z0-9]+", action), f"{where}: {action}"


def test_a_wildcard_resource_only_where_the_action_accepts_nothing_else():
    wide = {stmt["Sid"] for _, stmt in statements() if "*" in [flat(item) for item in as_list(stmt["Resource"])]}
    assert wide == {"AgentChannels", "PreflightAccountReads"}
    # ... and those are the agent's own channels and read-only account facts
    agent = statement("AgentChannels")["Action"]
    assert all(action.split(":")[0] in ("ssm", "ssmmessages", "ec2messages") for action in agent)
    assert [action for action in agent if action.startswith("ssm:")] == ["ssm:UpdateInstanceInformation"]
    for action in statement("PreflightAccountReads")["Action"]:
        assert re.fullmatch(r"[a-z0-9]+:(Describe|Get)[A-Za-z]+", action), action


def test_the_role_writes_nothing_but_its_own_bucket():
    readers = re.compile(r"^(Describe|Get|List)")
    writes = {
        action
        for _, stmt in statements()
        if stmt["Sid"] != "AgentChannels"
        for action in as_list(stmt["Action"])
        if not readers.match(action.split(":")[1])
    }
    assert writes == {"sts:AssumeRole", "s3:PutObject", "s3:AbortMultipartUpload"}
    services = {action.split(":")[0] for _, stmt in statements() for action in as_list(stmt["Action"])}
    assert services == {
        "ssm", "ssmmessages", "ec2messages", "sts", "cloudformation", "dynamodb", "iam", "lambda", "ec2",
        "servicequotas", "s3",
    }  # fmt: skip


def test_the_role_assumes_the_four_cdk_roles_and_no_other():
    resources = [item["Fn::Sub"] for item in statement("AssumeCdkBootstrapRoles")["Resource"]]
    kinds = ("deploy", "file-publishing", "image-publishing", "lookup")
    assert resources == [
        "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
        f"cdk-${{CdkBootstrapQualifier}}-{kind}-role-${{AWS::AccountId}}-${{AWS::Region}}"
        for kind in kinds
    ]
    assert all("*" not in item for item in resources)
    assert [stmt["Sid"] for _, stmt in statements() if "sts:AssumeRole" in as_list(stmt["Action"])] == [
        "AssumeCdkBootstrapRoles"
    ]


def test_parameters_are_read_under_the_prefix_only():
    readers = [stmt for _, stmt in statements() if any(a.startswith("ssm:Get") for a in as_list(stmt["Action"]))]
    assert [stmt["Sid"] for stmt in readers] == ["ReadDeploymentParameters"]
    assert readers[0]["Resource"] == {
        "Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/${CoaPrefix}/*"
    }
    assert not [a for _, stmt in statements() for a in as_list(stmt["Action"]) if a.startswith("ssm:Put")]


def test_stacks_are_read_for_this_deployment_only():
    own = statement("ReadOwnStacks")["Resource"]["Fn::Sub"]
    assert own.endswith(":stack/${CoaPrefix}-${EnvName}-*/*")
    resources = statement("ReadBootstrapAndTestDatabaseStacks")["Resource"]
    others = [item["Fn::Sub"].split(":stack/")[1] for item in resources]
    assert others == ["CDKToolkit/*", "${CoaPrefix}-integ-test-databases/*"]
    actions = {a for _, stmt in statements() for a in as_list(stmt["Action"]) if a.startswith("cloudformation:")}
    assert actions == {"cloudformation:DescribeStacks", "cloudformation:ListStackResources"}


def test_the_bucket_statements_name_the_stacks_own_bucket():
    for sid in ("ListOwnArtifactBucket", "ReadWriteOwnArtifacts"):
        resource = flat(statement(sid)["Resource"])
        assert "ArtifactBucket" in resource and "arn:" not in resource, sid
    s3 = {a for _, stmt in statements() for a in as_list(stmt["Action"]) if a.startswith("s3:")}
    assert s3 == {"s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"}


# ---- the template as a document -----------------------------------------------------------


def test_the_template_fits_an_inline_template_body():
    # buildhost.py passes it as --template-body, which CloudFormation limits to 51,200 bytes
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

    walk({"Resources": RESOURCES, "Outputs": TEMPLATE["Outputs"], "Rules": TEMPLATE["Rules"]})
    for name, resource in RESOURCES.items():
        for dependency in as_list(resource.get("DependsOn", [])):
            assert dependency in RESOURCES, name


def test_cfn_lint_when_it_is_installed():
    api = pytest.importorskip("cfnlint.api", reason="cfn-lint is not installed here; the assertions above stand in")
    matches = api.lint(TEXT, regions=["cn-northwest-1"])
    assert not [json.dumps(str(match)) for match in matches]
