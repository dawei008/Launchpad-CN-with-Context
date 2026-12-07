"""Distribution boundaries: wrong accounts/state must fail before AWS writes."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[2]
# The console address of the addresses stack (platform/addresses): documentation values.
CONSOLE_ADDRESS = {"allocation_id": "eipalloc-0123456789abcdef0", "ip_address": "203.0.113.20"}
# ... and the Launchpad host's own, of the same stack.
HOST_ADDRESS = {"allocation_id": "eipalloc-0fedcba9876543210", "ip_address": "203.0.113.30"}


def module(path):
    spec = importlib.util.spec_from_file_location("distribution_under_test", path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def describe_addresses(inventory=(), *, association=None, public_ip=None, host=None):
    """A fake EC2 DescribeAddresses: the inventory, or one of the two addresses of the
    addresses stack when asked by id. ``association`` / ``public_ip`` change the console's
    row; ``host`` is merged into the host's row (``False``: the account has no such address)."""
    def call(AllocationIds=None):
        if AllocationIds is None:
            return {"Addresses": list(inventory)}
        if AllocationIds == [HOST_ADDRESS["allocation_id"]] and host is not False:
            return {"Addresses": [{
                "AllocationId": AllocationIds[0], "PublicIpv4Pool": "amazon",
                "PublicIp": HOST_ADDRESS["ip_address"], **(host or {}),
            }]}
        if AllocationIds != [CONSOLE_ADDRESS["allocation_id"]]:
            raise ClientError(
                {"Error": {"Code": "InvalidAllocationID.NotFound", "Message": "not found"}},
                "DescribeAddresses",
            )
        row = {"AllocationId": AllocationIds[0], "PublicIpv4Pool": "amazon",
               "PublicIp": public_ip or CONSOLE_ADDRESS["ip_address"]}
        if association:
            row["AssociationId"] = association
        return {"Addresses": [row]}
    return call


# The network the environment is deployed into: the host template's four parameters, as
# the deployment config names them. The public subnet is in the zone of the data volume.
NETWORK = {
    "VpcId": "vpc-0123456789abcdef0", "PublicSubnetId": "subnet-0123456789abcdef0",
    "PrivateSubnetIds": "subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb",
    "S3PrefixListId": "pl-0123456789abcdef0",
}
# The two outputs of the host stack that say where the policy interceptor is attached.
INTERCEPTOR_OUTPUTS = {
    "PolicySubnetIds": NETWORK["PrivateSubnetIds"],
    "PolicyInterceptorSecurityGroupId": "sg-0cccccccccccccccc",
}
SUBNET_ZONES = {
    "subnet-0123456789abcdef0": "cn-northwest-1a",
    "subnet-0aaaaaaaaaaaaaaaa": "cn-northwest-1a",
    "subnet-0bbbbbbbbbbbbbbbb": "cn-northwest-1b",
}


def describe_subnets(zones=None, *, vpc=None):
    """A fake EC2 DescribeSubnets over the three subnets of `NETWORK` (`zones` replaces
    where they are, `vpc` the VPC they say they belong to); an id it does not know is
    EC2's own error."""
    known = dict(SUBNET_ZONES if zones is None else zones)

    def call(SubnetIds):
        unknown = [subnet for subnet in SubnetIds if subnet not in known]
        if unknown:
            raise ClientError({"Error": {
                "Code": "InvalidSubnetID.NotFound",
                "Message": f"The subnet ID '{unknown[0]}' does not exist"}}, "DescribeSubnets")
        return {"Subnets": [{"SubnetId": subnet, "VpcId": vpc or NETWORK["VpcId"],
                             "AvailabilityZone": known[subnet]} for subnet in SubnetIds]}
    return call


# What the public Ubuntu image parameter answers in these tests.
LATEST_AMI = "ami-0123456789abcdef0"
HOST_STATE_OUTPUTS = {
    "EnvName": "lab", "DataVolumeId": "vol-0123456789abcdef0",
    "DataVolumeAvailabilityZone": "cn-northwest-1a",
    # the permissions boundary of the roles the host makes (not a host template parameter:
    # the template derives the name; the output says the state stack has it)
    "RoleBoundaryArn": "arn:aws-cn:iam::123456789012:policy/launchpad-role-boundary-lab",
}


def ssm_parameter(**kw):
    """A fake SSM GetParameter: metadata for the deployment's own parameters (their values
    are never read), and the value of the public image parameter."""
    if kw["Name"].startswith("/aws/service/canonical/"):
        return {"Parameter": {"Type": "String", "Value": LATEST_AMI}}
    kind = "String" if kw["Name"].endswith("/ca-certificate") else "SecureString"
    return {"Parameter": {"Type": kind}}


class HostStateWorld:
    """The account as the host-state steps of deploy_cn.py see it: the data volume and
    who holds it, the instance's termination protection."""

    def __init__(self, env: str = "lab"):
        self.outputs = {**HOST_STATE_OUTPUTS, "EnvName": env}
        self.volume = {
            "VolumeId": self.outputs["DataVolumeId"], "Encrypted": True, "Size": 30,
            "AvailabilityZone": self.outputs["DataVolumeAvailabilityZone"],
            "Tags": [{"Key": "launchpad:env", "Value": env}], "Attachments": [],
        }
        self.protected_instances: set[str] = set()
        self.writes: list[str] = []
        self.silent_protection_failure = False

    def attach(self, instance: str | None, **extra) -> None:
        self.volume["Attachments"] = [] if instance is None else [{
            "InstanceId": instance, "State": "attached", "DeleteOnTermination": False, **extra,
        }]

    def stack(self, **extra) -> dict:
        return {
            "StackStatus": "CREATE_COMPLETE",
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in self.outputs.items()],
            **extra,
        }

    # ── ec2 ──
    def describe_subnets(self, SubnetIds):
        return describe_subnets()(SubnetIds=SubnetIds)

    def describe_volumes(self, VolumeIds):
        if VolumeIds != [self.volume["VolumeId"]]:
            raise ClientError({"Error": {"Code": "InvalidVolume.NotFound", "Message": "x"}},
                              "DescribeVolumes")
        return {"Volumes": [self.volume]}

    def describe_instance_attribute(self, InstanceId, Attribute):
        assert Attribute == "disableApiTermination"
        return {"DisableApiTermination": {"Value": InstanceId in self.protected_instances}}

    def modify_instance_attribute(self, InstanceId, DisableApiTermination):
        assert DisableApiTermination == {"Value": True}  # protection is only ever turned ON
        self.writes.append(f"protect-instance {InstanceId}")
        if not self.silent_protection_failure:
            self.protected_instances.add(InstanceId)


def config(tmp_path):
    cfg = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    # The example carries placeholders only: a config names its environment explicitly.
    cfg.update(
        account_id="123456789012", release_bucket="private-test-release",
        environment="lab", stack_name="launchpad-cn-ec2-lab",
        console_address=dict(CONSOLE_ADDRESS), host_address=dict(HOST_ADDRESS),
    )
    cfg["parameters"]["CodeBucket"] = "lpcoa-lab-artifacts-123456789012-cn-northwest-1"
    cfg["parameters"]["GitCommit"] = "0123456789abcdef0123456789abcdef01234567"
    cfg["parameters"]["AllowedCidr"] = "192.0.2.1/32"
    cfg["parameters"]["IdentityProviderCidr"] = "192.0.2.2/32"
    cfg["parameters"]["CoaEntryOrigin"] = "https://192.0.2.20:8443"
    cfg["parameters"].update(NETWORK)
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps(cfg))
    return path, cfg


# ─── the host's own address is handed in from the addresses stack ──────────────────
# COA's entry is told the host's address before the host exists, so the host stack
# associates the Elastic IP it is given and allocates none.


def _read(deploy, path, cfg):
    path.write_text(json.dumps(cfg))
    return deploy.read_config(path)


def test_the_hosts_address_reaches_the_host_template_as_its_two_parameters(tmp_path):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    loaded = _read(deploy, path, cfg)
    values = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(loaded)}
    assert values["HostEipAllocationId"] == HOST_ADDRESS["allocation_id"]
    assert values["HostIpAddress"] == HOST_ADDRESS["ip_address"]
    assert set(deploy.HOST_ADDRESS_PARAMETERS) <= deploy.host_template_parameters()
    # the example a new environment starts from names it
    example = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    assert set(example["host_address"]) == {"allocation_id", "ip_address"}
    assert all(value.startswith("YOUR_") for value in example["host_address"].values())


@pytest.mark.parametrize("address,message", [
    ("eipalloc-0fedcba9876543210", "host_address must be"),
    ({"allocation_id": HOST_ADDRESS["allocation_id"]}, "host_address must be"),
    ({**HOST_ADDRESS, "port": 8443}, "host_address must be"),
    ({**HOST_ADDRESS, "allocation_id": "203.0.113.30"}, "allocation_id must be"),
    ({**HOST_ADDRESS, "ip_address": "eipalloc-0fedcba9876543210"}, "ip_address must be"),
    ({**HOST_ADDRESS, "ip_address": "2001:db8::1"}, "ip_address must be"),
    # the three addresses of the environment are three different addresses
    (dict(CONSOLE_ADDRESS), "is the console's address"),
    ({**HOST_ADDRESS, "ip_address": CONSOLE_ADDRESS["ip_address"]}, "is the console's address"),
    ({**HOST_ADDRESS, "allocation_id": CONSOLE_ADDRESS["allocation_id"]},
     "is the console's address"),
    ({**HOST_ADDRESS, "ip_address": "192.0.2.20"}, "is the address of COA's entry"),
])
def test_a_host_address_that_is_not_one_whole_address_of_its_own_is_refused(
    tmp_path, address, message,
):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    cfg["host_address"] = address
    with pytest.raises(ValueError, match=message):
        _read(deploy, path, cfg)


@pytest.mark.parametrize("key,value", [
    ("HostEipAllocationId", HOST_ADDRESS["allocation_id"]),
    ("HostIpAddress", HOST_ADDRESS["ip_address"]),
])
def test_the_address_is_not_given_as_a_template_parameter(tmp_path, key, value):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    cfg["parameters"][key] = value
    with pytest.raises(ValueError, match=f"parameters.{key} is not a config value"):
        _read(deploy, path, cfg)


@pytest.mark.parametrize("value", ["true", "false"])
def test_allocate_elastic_ip_is_not_a_parameter_of_the_host_template(tmp_path, value):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    cfg["parameters"]["AllocateElasticIp"] = value
    with pytest.raises(ValueError, match="AllocateElasticIp: not a parameter of the host template"):
        _read(deploy, path, cfg)


def _host_stack(instance="i-0123456789abcdef0", **parameters):
    return {
        "StackId": "host-stack-id", "StackStatus": "CREATE_COMPLETE",
        "Outputs": [{"OutputKey": "InstanceId", "OutputValue": instance}],
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in parameters.items()],
    }


def test_a_new_host_stack_is_never_created_without_the_address(tmp_path):
    """The config of an environment whose host stack owns its address has no host_address
    and must keep loading (its state file is tied to it byte for byte); what it may not do
    is create a host stack, which would have no address at all."""
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    del cfg["host_address"]
    loaded = _read(deploy, path, cfg)
    assert {p["ParameterKey"] for p in deploy.parameters(loaded)}.isdisjoint(
        deploy.HOST_ADDRESS_PARAMETERS
    )
    ec2 = SimpleNamespace(describe_addresses=describe_addresses(host=False))
    with pytest.raises(RuntimeError, match="has no host_address: a new host takes its own address"):
        deploy.require_host_address(ec2, loaded, None)
    # its existing host stack owns the address: nothing to check, nothing asked of EC2
    never = SimpleNamespace(describe_addresses=lambda **_: pytest.fail("EC2 was asked"))
    assert deploy.require_host_address(never, loaded, _host_stack(AllocateElasticIp="true")) is None


def test_the_plan_of_a_host_stack_that_owns_its_address_says_what_tells_it_apart(
    tmp_path, monkeypatch, capsys,
):
    """A config without host_address whose host stack exists: the plan names the stack's
    own Elastic IP and the fact the script went by, the missing key."""
    path, cfg = config(tmp_path)
    del cfg["host_address"]
    artifact = tmp_path / "engine.tar.gz"
    artifact.write_bytes(b"engine")
    Path(f"{artifact}.sha256").write_text(hashlib.sha256(b"engine").hexdigest())
    cfg["engine_artifact"] = str(artifact)
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    clients = {
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": cfg["account_id"]}),
        "s3": SimpleNamespace(head_bucket=lambda **_: {}),
        "ssm": SimpleNamespace(get_parameter=lambda **_: {"Parameter": {"Type": "SecureString"}}),
        "ec2": SimpleNamespace(describe_addresses=lambda **_: pytest.fail("EC2 was asked")),
    }
    monkeypatch.setattr(deploy.boto3, "Session", lambda **_: SimpleNamespace(
        client=lambda name: clients.get(name, SimpleNamespace())))
    stack = _host_stack(AllocateElasticIp="true")
    for name, answer in {
        "stack_or_none": stack, "release_commit": cfg["parameters"]["GitCommit"],
        "verify_checkout": None, "owned_host": stack, "validate_host_resume": None,
        "owned_nlb": None, "require_console_address": dict(CONSOLE_ADDRESS),
        "require_network": {"zone": "cn-northwest-1a"}, "require_model_key_parameter": None,
        "require_sign_in_sources": None,
    }.items():
        monkeypatch.setattr(deploy, name, lambda *_, answer=answer, **__: answer)
    monkeypatch.setattr(deploy.host_state, "inspect_state", lambda *_, **__: {"exists": True})
    monkeypatch.setattr(deploy.host_state, "resolve_ami", lambda *_: "ami-0123456789abcdef0")
    monkeypatch.setattr(sys, "argv", [
        "deploy", "plan", "--config", str(path), "--state", str(tmp_path / "state.json"),
    ])
    deploy.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["host_address"] == (
        "the host stack's own Elastic IP (the config has no host_address)")
    assert not (tmp_path / "state.json").exists()


def test_the_address_must_exist_be_the_one_named_and_be_free_for_this_host(tmp_path):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    loaded = _read(deploy, path, cfg)

    def check(stack=None, **host):
        ec2 = SimpleNamespace(describe_addresses=describe_addresses(host=host or None))
        return deploy.require_host_address(ec2, loaded, stack)

    assert check() == {**HOST_ADDRESS, "associated": False}
    with pytest.raises(RuntimeError, match="not an Elastic IP of this account and region"):
        deploy.require_host_address(
            SimpleNamespace(describe_addresses=describe_addresses(host=False)), loaded, None,
        )
    with pytest.raises(RuntimeError, match="do not belong together"):
        check(PublicIp="203.0.113.99")
    # in use by something else: before the stack exists, while it is being created (no
    # outputs yet), or by another instance than this stack's
    taken = {"AssociationId": "eipassoc-1", "InstanceId": "i-0aaaaaaaaaaaaaaaa"}
    for stack in (None, {"StackId": "s", "StackStatus": "CREATE_IN_PROGRESS"}, _host_stack()):
        with pytest.raises(RuntimeError, match="already associated with another resource"):
            check(stack, **taken)
    with pytest.raises(RuntimeError, match="already associated with another resource"):
        check(_host_stack(), AssociationId="eipassoc-1", NetworkInterfaceId="eni-1")
    # ... and by this environment's host: a resumed or repeated run
    mine = check(_host_stack("i-0aaaaaaaaaaaaaaaa"), **taken)
    assert mine == {**HOST_ADDRESS, "associated": True}


def test_only_a_missing_address_is_read_as_missing(tmp_path):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    loaded = _read(deploy, path, cfg)

    def denied(**_):
        raise ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "x"}},
                          "DescribeAddresses")

    with pytest.raises(ClientError):
        deploy.require_host_address(SimpleNamespace(describe_addresses=denied), loaded, None)


def test_a_host_stack_is_never_resumed_onto_another_address(tmp_path):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    loaded = _read(deploy, path, cfg)
    current = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(loaded)}
    deploy.validate_host_resume(loaded, _host_stack(**current))
    for key, value in (("HostEipAllocationId", "eipalloc-0aaaaaaaaaaaaaaaa"),
                       ("HostIpAddress", "203.0.113.99")):
        with pytest.raises(RuntimeError, match=f"parameters changed: .*{key}"):
            deploy.validate_host_resume(loaded, _host_stack(**{**current, key: value}))
    # a stack that owns its address is not this config's stack either ...
    earlier = {k: v for k, v in current.items() if k not in deploy.HOST_ADDRESS_PARAMETERS}
    both = "parameters changed: HostEipAllocationId, HostIpAddress"
    with pytest.raises(RuntimeError, match=both):
        deploy.validate_host_resume(loaded, _host_stack(**earlier, AllocateElasticIp="true"))
    # ... while the config it was deployed with still matches it, before and after an
    # in-place update to this release's template (empty defaults)
    del cfg["host_address"]
    legacy = _read(deploy, path, cfg)
    deploy.validate_host_resume(legacy, _host_stack(**earlier, AllocateElasticIp="true"))
    deploy.validate_host_resume(
        legacy, _host_stack(**earlier, HostEipAllocationId="", HostIpAddress=""),
    )
    with pytest.raises(RuntimeError, match=both):
        deploy.validate_host_resume(legacy, _host_stack(**current))


@pytest.mark.parametrize("field,value", [
    ("account_id", "YOUR_ACCOUNT"), ("environment", ""), ("environment", "kb"),
    ("region", "us-west-2"), ("environment", "workshop"),
])
def test_deploy_rejects_ambiguous_target(tmp_path, field, value):
    path, cfg = config(tmp_path)
    cfg[field] = value
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(ValueError):
        deploy.read_config(path)


@pytest.mark.parametrize("field,value", [
    ("environment", ""), ("environment", None), ("environment", "default"),
    ("environment", "YOUR_ENV"),
    ("stack_name", ""), ("stack_name", "launchpad-cn-ec2"),
    ("stack_name", "launchpad-cn-console-nlb"), ("stack_name", "launchpad-base"),
    ("stack_name", "launchpad-cn-ec2-other"), ("stack_name", "launchpad-cn-ec2-YOUR_ENV"),
])
def test_deploy_refuses_a_missing_or_frozen_environment_before_any_client(
    tmp_path, monkeypatch, field, value,
):
    """An absent name is the environment whose stacks carry no suffix: no default, no AWS
    session."""
    path, cfg = config(tmp_path)
    if value is None:
        cfg.pop(field)
    else:
        cfg[field] = value
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    monkeypatch.setattr(
        deploy.boto3, "Session", lambda **_: pytest.fail("AWS session opened for a refused target"),
    )
    for operation in ("plan", "apply", "status"):
        monkeypatch.setattr(sys, "argv", [
            "deploy", operation, "--config", str(path), "--state", str(tmp_path / "state.json"),
        ])
        with pytest.raises(ValueError):
            deploy.main()


@pytest.mark.parametrize("value", [None, ""])
def test_deploy_has_no_default_code_bucket(tmp_path, value):
    """Where a host takes its code from is named: there is no default bucket."""
    path, cfg = config(tmp_path)
    if value is None:
        cfg["parameters"].pop("CodeBucket")
    else:
        cfg["parameters"]["CodeBucket"] = value
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(ValueError, match="Missing parameters.CodeBucket"):
        deploy.read_config(path)


@pytest.mark.parametrize("value", [None, "", "v1.0.8", "main", "0123456", "A" * 40])
def test_the_release_is_named_by_its_full_commit_id(tmp_path, value):
    """The code bundle in the bucket is named after the commit, so a tag, a branch or an
    abbreviated id names nothing there — and nothing is looked up on a remote."""
    path, cfg = config(tmp_path)
    if value is None:
        cfg["parameters"].pop("GitCommit")
    else:
        cfg["parameters"]["GitCommit"] = value
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(ValueError, match="parameters.GitCommit must be the full commit id"):
        deploy.read_config(path)


def test_the_configs_commit_is_the_release_and_no_remote_is_asked(tmp_path):
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    assert deploy.release_commit(deploy.read_config(path)) == cfg["parameters"]["GitCommit"]
    source = (REPO / "scripts/deploy_cn.py").read_text(encoding="utf-8")
    assert "ls-remote" not in source and "GitRepoUrl" not in source.replace(
        "GitRepoUrl, GitRef,", "")


@pytest.mark.parametrize("parameter", ["GitRepoUrl", "GitRef", "GitDeployKeyParameter",
                                     "GitCloneTimeout", "GitBranch"])
def test_a_config_that_names_a_repository_to_clone_creates_no_host(tmp_path, parameter):
    """The template has no parameters for cloning a repository. The config of a
    host that cloned its repository is refused where a host would be created from it — and
    still read where its own, deployed environment is updated in place: that config is
    bound to its state file and cannot be edited."""
    path, cfg = config(tmp_path)
    cfg["parameters"][parameter] = "git@git.example.invalid:o/r.git"
    path.write_text(json.dumps(cfg))
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(ValueError, match=f"{parameter}: not a parameter of the host template"):
        deploy.read_config(path)
    earlier = dict(cfg["parameters"])
    del earlier["CodeBucket"], earlier["GitCommit"]
    path.write_text(json.dumps({**cfg, "parameters": earlier}))
    assert deploy.read_config(path, deployed=True)["parameters"] == earlier
    # ... while everything else about such a config is checked
    path.write_text(json.dumps({**cfg, "parameters": {**earlier, "TlsMode": "none"}}))
    with pytest.raises(ValueError, match="requires HTTPS"):
        deploy.read_config(path, deployed=True)


def _missing(**_):
    raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")


def test_a_bundle_that_was_not_sent_is_found_before_anything_is_created(tmp_path):
    """The first boot stops without the bundle, minutes into the stack's creation; the
    deployment asks for both objects first."""
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    loaded = deploy.read_config(path)
    commit, bucket = cfg["parameters"]["GitCommit"], cfg["parameters"]["CodeBucket"]
    asked = []
    s3 = SimpleNamespace(head_object=lambda **kw: asked.append(kw))
    deploy.require_code_bundle(s3, loaded, commit, "123456789012")
    assert asked == [
        {"Bucket": bucket, "Key": f"bundles/{commit}.bundle",
         "ExpectedBucketOwner": "123456789012"},
        {"Bucket": bucket, "Key": f"bundles/{commit}.bundle.sha256",
         "ExpectedBucketOwner": "123456789012"},
    ]
    with pytest.raises(RuntimeError, match="send the code bundle of .* first"):
        deploy.require_code_bundle(
            SimpleNamespace(head_object=_missing), loaded, commit, "123456789012")

    def denied(**_):
        raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")

    # anything else than "not there" is not explained away
    with pytest.raises(ClientError):
        deploy.require_code_bundle(
            SimpleNamespace(head_object=denied), loaded, commit, "123456789012")


def test_a_parameter_the_host_template_does_not_have_is_refused_before_any_aws_call(tmp_path):
    """The host template has no model provider key parameter (every model is
    reached through the model gateway and the host reads no key). A config that names
    one — or misspells a parameter — is refused when it is read, with the key to remove,
    instead of at stack creation."""
    deploy = module(REPO / "scripts/deploy_cn.py")
    known = deploy.host_template_parameters()
    assert {"EnvName", "ConsolePasswordParameter", "CodeBucket", "GitCommit"} <= known
    assert not [name for name in known if name.endswith("ApiKeyParameter")]
    path, cfg = config(tmp_path)
    path.write_text(json.dumps(cfg))
    deploy.read_config(path)  # the fixture config names template parameters only
    for parameter in ("GlobalBedrockApiKeyParameter", "ConsolePasswordParamter"):
        cfg["parameters"][parameter] = ""
        path.write_text(json.dumps(cfg))
        with pytest.raises(ValueError, match=f"{parameter}: not a parameter of the host template"):
            deploy.read_config(path)
        del cfg["parameters"][parameter]


def test_example_config_is_placeholders_only_and_is_refused(tmp_path, monkeypatch):
    """Copying the example without editing it must not deploy anywhere."""
    example = REPO / "config/deploy-cn.example.json"
    cfg = json.loads(example.read_text())
    assert cfg["environment"] == "YOUR_ENV"
    assert cfg["stack_name"].endswith("-YOUR_ENV")
    assert "MemoryDomainMode" not in cfg["parameters"]
    assert cfg["parameters"]["CodeBucket"].startswith("YOUR_")
    assert cfg["parameters"]["GitCommit"].startswith("YOUR_")
    # no direct Bedrock key in the example: models go through the model gateway
    assert "GlobalBedrockApiKeyParameter" not in cfg["parameters"]
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(ValueError, match="environment"):
        deploy.read_config(example)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
             "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
             "PATH": "/usr/bin:/bin", "HOME": str(repo)},
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("release\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "release")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_deploy_accepts_a_clean_checkout_of_the_release(checkout):
    repo, commit = checkout
    module(REPO / "scripts/deploy_cn.py").verify_checkout(commit, repo)


def test_deploy_refuses_a_checkout_at_another_commit(checkout):
    repo, _ = checkout
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(RuntimeError, match="must be at parameters.GitCommit"):
        deploy.verify_checkout("0" * 40, repo)


@pytest.mark.parametrize("dirty", ["modified", "staged", "untracked"])
def test_deploy_refuses_a_checkout_that_is_not_clean(checkout, dirty):
    repo, commit = checkout
    if dirty == "untracked":
        (repo / "coverage.xml").write_text("left behind by a test run\n")
    else:
        (repo / "tracked.txt").write_text("edited\n")
        if dirty == "staged":
            _git(repo, "add", "tracked.txt")
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(RuntimeError, match="not clean"):
        deploy.verify_checkout(commit, repo)


@pytest.mark.parametrize("operation", ["plan", "apply"])
def test_deploy_checks_the_checkout_before_any_stack_or_bucket_call(
    tmp_path, monkeypatch, operation,
):
    """plan and apply stop at the checkout check: only the identity and the read of the
    host stack happen first; nothing is created, uploaded or sent."""
    path, cfg = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    calls = []

    def client(name):
        calls.append(name)
        if name == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": cfg["account_id"]})
        return SimpleNamespace()

    monkeypatch.setattr(deploy.boto3, "Session", lambda **_: SimpleNamespace(client=client))
    monkeypatch.setattr(deploy, "stack_or_none", lambda *_: None)
    monkeypatch.setattr(deploy, "release_commit", lambda _: "f" * 40)
    monkeypatch.setattr(deploy, "owned_host", lambda *_: pytest.fail("ran past the checkout check"))
    monkeypatch.setattr(sys, "argv", [
        "deploy", operation, "--config", str(path), "--state", str(tmp_path / "state.json"),
    ])
    with pytest.raises(RuntimeError, match="must be at parameters.GitCommit"):
        deploy.main()
    assert not (tmp_path / "state.json").exists()


def test_deploy_wrong_account_stops_before_other_clients(tmp_path, monkeypatch):
    path, _ = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    clients = []

    def client(name):
        clients.append(name)
        assert name == "sts"
        return SimpleNamespace(get_caller_identity=lambda: {"Account": "999999999999"})

    monkeypatch.setattr(deploy.boto3, "Session", lambda **_: SimpleNamespace(client=client))
    monkeypatch.setattr(sys, "argv", [
        "deploy", "apply", "--config", str(path), "--state", str(tmp_path / "state.json"),
    ])
    with pytest.raises(RuntimeError, match="account does not match"):
        deploy.main()
    assert clients == ["sts"]
    assert not (tmp_path / "state.json").exists()


def test_policy_install_command_has_no_secret_and_quotes_settings(tmp_path):
    import shlex

    deploy = module(REPO / "scripts/deploy_cn.py")
    _, cfg = config(tmp_path)
    outputs = {"ConsoleUrl": "https://192.0.2.10:8443",
               "PolicyPrincipalKeyArn": "arn:aws-cn:kms:cn-northwest-1:123456789012:key/x",
               "OpsRoleName": "launchpad-test", "PrivateIp": "10.0.0.1",
               **INTERCEPTOR_OUTPUTS}
    state = {"artifact_uri": "s3://private/key", "artifact_sha256": "a" * 64, "commit": "b" * 40}
    command = shlex.split(deploy.policy_script(cfg, outputs, state))
    assert len(command) == 7
    settings = json.loads(command[-1])
    assert settings["public_base_url"] == "https://192.0.2.10:8443"
    assert settings["policy_engine_endpoints"] == ["10.0.0.1:7443", "10.0.0.1:7444"]
    # where the back end attaches the interceptor: the host stack's two outputs, as
    # settings — it looks nothing up by tag (the subnets may be the operator's)
    assert settings["policy_interceptor_subnet_ids"] == NETWORK["PrivateSubnetIds"].split(",")
    assert settings["policy_interceptor_security_group_id"] == "sg-0cccccccccccccccc"
    assert "password" not in deploy.policy_script(cfg, outputs, state)


@pytest.mark.parametrize("outputs", [
    {}, {"PolicySubnetIds": NETWORK["PrivateSubnetIds"]},
    {"PolicySubnetIds": "subnet-0aaaaaaaaaaaaaaaa", "PolicyInterceptorSecurityGroupId": "sg-1"},
    {"PolicySubnetIds": "", "PolicyInterceptorSecurityGroupId": "sg-1"},
])
def test_a_host_stack_that_does_not_say_where_the_interceptor_goes_is_not_installed(outputs):
    """Half a network is none: the settings are written from both outputs or not at all."""
    deploy = module(REPO / "scripts/deploy_cn.py")
    with pytest.raises(RuntimeError, match="PolicySubnetIds .* PolicyInterceptorSecurityGroupId"):
        deploy.interceptor_network_settings(outputs)
