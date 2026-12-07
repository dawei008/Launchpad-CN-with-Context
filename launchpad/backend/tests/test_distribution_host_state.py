"""The host's state in the deployment script: the state stack, the image pin and
termination protection — each turned on or created once, and read back.

No real AWS call: every client is a stub (tests/test_cn_distribution.HostStateWorld).
"""
import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from tests.test_cn_distribution import (
    HOST_STATE_OUTPUTS,
    LATEST_AMI,
    REPO,
    HostStateWorld,
    config,
    describe_addresses,
    module,
    ssm_parameter,
)

STATE_STACK = "launchpad-cn-host-state-lab"
#: the zone of the host's public subnet, which is where the data volume is too
ZONE = HOST_STATE_OUTPUTS["DataVolumeAvailabilityZone"]


@pytest.fixture
def deploy():
    return module(REPO / "scripts/deploy_cn.py")


@pytest.fixture
def hs(deploy):
    return deploy.host_state


def _missing(**_):
    raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}},
                      "DescribeStacks")


class Account:
    """CloudFormation and EC2 for the state stack only."""

    def __init__(self, world: HostStateWorld):
        self.world, self.stacks, self.calls = world, {}, []

    def describe_stacks(self, StackName):
        for stack in self.stacks.values():
            if StackName in (stack["StackName"], stack["StackId"]):
                return {"Stacks": [stack]}
        _missing()

    def create_stack(self, StackName, **kwargs):
        self.calls.append(("create", StackName, kwargs))
        self.stacks[StackName] = self.world.stack(
            StackName=StackName, StackId=f"id-of-{StackName}", Tags=kwargs["Tags"],
            Parameters=kwargs["Parameters"],
        )
        return {"StackId": f"id-of-{StackName}"}

    def update_termination_protection(self, StackName, EnableTerminationProtection):
        self.calls.append(("protect", StackName, EnableTerminationProtection))
        if not self.world.silent_protection_failure:
            self.describe_stacks(StackName)["Stacks"][0]["EnableTerminationProtection"] = True

    def existing(self, **extra):
        self.stacks[STATE_STACK] = self.world.stack(
            StackName=STATE_STACK, StackId=f"id-of-{STATE_STACK}", **extra,
        )
        return self.stacks[STATE_STACK]

    @property
    def ec2(self):
        return SimpleNamespace(describe_volumes=self.world.describe_volumes)


@pytest.fixture
def account():
    return Account(HostStateWorld())


def _cfg(tmp_path, **changed):
    _, cfg = config(tmp_path)
    cfg.update(changed)
    return cfg


def _inspect(hs, account, cfg, state, host_instance):
    """`inspect_state` for a host whose subnet is in the zone of the data volume."""
    return hs.inspect_state(account, account.ec2, cfg, state, host_instance, zone=ZONE)


def _ensure(hs, account, cfg, state, tmp_path):
    saved = []
    result = hs.ensure_state_stack(
        account, account.ec2, cfg, state, tmp_path / "state.json",
        zone=ZONE, save=lambda path, value: saved.append(json.loads(json.dumps(value))),
        wait_stack=lambda cfn, stack_id: cfn.describe_stacks(StackName=stack_id)["Stacks"][0],
    )
    return result, saved


# ─── the state stack ───────────────────────────────────────────────────────────


def test_a_first_deployment_creates_the_state_stack_then_protects_it_and_reads_it_back(
    tmp_path, hs, account,
):
    cfg = _cfg(tmp_path, host_state={"data_volume_gib": 50})
    state = {}
    assert _inspect(hs, account, cfg, state, None) is None
    found, saved = _ensure(hs, account, cfg, state, tmp_path)
    kind, name, kwargs = account.calls[0]
    assert (kind, name) == ("create", STATE_STACK)
    assert {p["ParameterKey"]: p["ParameterValue"] for p in kwargs["Parameters"]} == {
        # the volume is created in the zone of the host's subnet, never "the first zone"
        "EnvName": "lab", "AvailabilityZone": ZONE, "DataVolumeSize": "50",
    }
    # the template is the state stack's: the data volume, and no bucket or key beside it
    assert "launchpad-cn-host-data-${EnvName}" in kwargs["TemplateBody"]
    assert "AWS::S3::Bucket" not in kwargs["TemplateBody"]
    assert "AWS::KMS::Key" not in kwargs["TemplateBody"]
    # the permissions boundary of the roles the host makes is a named IAM policy
    assert kwargs["Capabilities"] == ["CAPABILITY_NAMED_IAM"]
    assert "launchpad-role-boundary-${EnvName}" in kwargs["TemplateBody"]
    assert found["role_boundary"] == account.world.outputs["RoleBoundaryArn"]
    # the token is on disk before the call: a lost response is recoverable
    assert saved[0]["state_create_token"] == kwargs["ClientRequestToken"]
    assert "state_stack_id" not in saved[0]
    # protection is turned on AFTER the stack is complete, and read back as on
    assert account.calls[1] == ("protect", f"id-of-{STATE_STACK}", True)
    assert found["termination_protection"] is True
    assert found["outputs"]["DataVolumeId"] == account.world.outputs["DataVolumeId"]
    assert state["host_state"] == found
    assert hs.host_parameters({**state, "ami_id": LATEST_AMI}) == {
        "DataVolumeId": found["outputs"]["DataVolumeId"],
        "AmiId": LATEST_AMI,
    }
    # a resume creates nothing and protects nothing again
    account.calls.clear()
    _ensure(hs, account, cfg, state, tmp_path)
    assert account.calls == []


def test_protection_that_does_not_take_stops_the_deployment(tmp_path, hs, account):
    account.world.silent_protection_failure = True
    with pytest.raises(RuntimeError, match="still off after enabling it"):
        _ensure(hs, account, _cfg(tmp_path), {}, tmp_path)


def test_a_state_stack_that_already_holds_data_is_not_adopted_by_accident(tmp_path, hs, account):
    account.existing()
    cfg = _cfg(tmp_path)
    with pytest.raises(RuntimeError, match="already exists and holds this environment's data"):
        _inspect(hs, account, cfg, {}, None)
    # the operator says so: a new host on the data that is there
    found = _inspect(hs, account, {**cfg, "host_rebuild": True}, {}, None)
    assert found["data_volume"] == {"encrypted": True, "size_gib": 30, "attached_to": None}
    # this run made it and lost the response: recovered by its own token only
    account.existing(Tags=[{"Key": "launchpad:deployment", "Value": "token-1"}])
    assert _inspect(hs, account, cfg, {"state_create_token": "token-1"}, None)
    with pytest.raises(RuntimeError, match="already exists"):
        _inspect(hs, account, cfg, {"state_create_token": "other"}, None)
    # nothing above wrote anything
    assert account.calls == []


def test_host_rebuild_needs_data_to_build_on_and_a_recorded_stack_must_exist(tmp_path, hs, account):
    cfg = _cfg(tmp_path)
    with pytest.raises(RuntimeError, match="there is no data to build a host on"):
        _inspect(hs, account, {**cfg, "host_rebuild": True}, {}, None)
    with pytest.raises(RuntimeError, match="Recorded host state stack .* is missing"):
        _inspect(hs, account, cfg, {"state_stack_id": "gone"}, None)


def test_a_state_stack_without_the_permissions_boundary_is_refused_with_what_to_do(
    tmp_path, hs, account,
):
    """This checkout's host may create a role only under the environment's boundary, which
    the host template and the back end name by convention — so a deployment on a state
    stack that does not have the policy would boot a host that cannot make an Agent's
    role. Refused before anything is created, plan included, with the in-place update."""
    account.world.outputs.pop("RoleBoundaryArn")
    account.existing()
    cfg = _cfg(tmp_path)
    for rebuild in (False, True):
        with pytest.raises(RuntimeError) as refused:
            _inspect(hs, account, {**cfg, "host_rebuild": rebuild},
                             {"state_stack_id": f"id-of-{STATE_STACK}"}, None)
        assert str(refused.value) == (
            f"{STATE_STACK} has no permissions boundary for the roles the host makes (no "
            "output RoleBoundaryArn). This checkout's host may create a role only under "
            "that boundary, so add it first, in place — scripts/host_stack_update.py apply "
            "--stack state --current-template (docs/cn/interfaces/deploy.md §14) — then run "
            "this again")
    assert account.calls == []


@pytest.mark.parametrize(("change", "message"), [
    (lambda a: a.existing(StackStatus="ROLLBACK_COMPLETE"), "not complete"),
    (lambda a: a.world.outputs.pop("DataVolumeAvailabilityZone") and a.existing(),
     "has no output DataVolumeAvailabilityZone"),
    (lambda a: a.world.outputs.update(EnvName="zz") or a.existing(), "belongs to environment 'zz'"),
    (lambda a: a.world.volume.update(Encrypted=False), "is not encrypted"),
    (lambda a: a.world.volume.update(Tags=[{"Key": "launchpad:env", "Value": "zz"}]),
     "is tagged for environment 'zz'"),
    (lambda a: a.world.volume.update(AvailabilityZone="cn-northwest-1b"), "is not in the zone"),
    (lambda a: a.world.attach("i-someone-else"), "which is not this deployment's host"),
    (lambda a: a.world.volume.update(VolumeId="vol-gone"), "does not exist"),
])
def test_a_state_stack_the_host_cannot_rely_on_is_refused(tmp_path, hs, account, change, message):
    account.existing()
    change(account)
    cfg = _cfg(tmp_path, host_rebuild=True)
    with pytest.raises(RuntimeError, match=message):
        _inspect(hs, account, cfg, {}, "i-host")
    assert account.calls == []


def test_a_volume_in_another_zone_than_the_hosts_subnet_is_refused(tmp_path, hs, account):
    """A volume attaches only within its own zone, and it cannot move: a host placed in
    another zone than the data it is to be built on is refused before anything is created."""
    account.existing()
    cfg = _cfg(tmp_path, host_rebuild=True)
    assert _inspect(hs, account, cfg, {}, None)
    with pytest.raises(RuntimeError, match=f"is in {ZONE} and the host's subnet .* is in "
                                           "cn-northwest-1b"):
        hs.inspect_state(account, account.ec2, cfg, {}, None, zone="cn-northwest-1b")
    assert account.calls == []


def test_a_state_stack_whose_last_update_rolled_back_is_relied_on(tmp_path, hs, account):
    """UPDATE_ROLLBACK_COMPLETE: an update failed and the stack is what it was. Refusing
    it would lock the environment out after one rolled-back update."""
    account.existing(StackStatus="UPDATE_ROLLBACK_COMPLETE")
    account.world.attach("i-host")
    state = {"state_stack_id": f"id-of-{STATE_STACK}"}
    found = _inspect(hs, account, _cfg(tmp_path), state, "i-host")
    assert found["data_volume"]["attached_to"] == "i-host"
    for status in ("UPDATE_ROLLBACK_FAILED", "UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_IN_PROGRESS"):
        account.existing(StackStatus=status)
        with pytest.raises(RuntimeError, match=f"is {status}, not complete"):
            _inspect(hs, account, _cfg(tmp_path), state, "i-host")


def test_the_volume_attached_to_this_deployments_own_host_is_fine(tmp_path, hs, account):
    account.existing()
    account.world.attach("i-host")
    state = {"state_stack_id": f"id-of-{STATE_STACK}"}
    found = _inspect(hs, account, _cfg(tmp_path), state, "i-host")
    assert found["data_volume"]["attached_to"] == "i-host"


# ─── the config ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("key", "value", "message"), [
    ("host_state", {"data_volume_gib": 10}, "between 20 and 500"),
    ("host_state", {"data_volume_gib": "30"}, "between 20 and 500"),
    # there is no backup, so no retention either: the setting is refused by name
    ("host_state", {"backup_retention_days": 35}, "host_state takes only data_volume_gib"),
    ("host_state", {"bucket": "mine"}, "host_state takes only"),
    ("host_rebuild", "yes", "host_rebuild must be true or false"),
])
def test_host_state_settings_are_validated(tmp_path, deploy, key, value, message):
    path, cfg = config(tmp_path)
    cfg[key] = value
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match=message):
        deploy.read_config(path)


def test_where_the_data_lives_is_never_a_config_value(tmp_path, deploy):
    # ...so no config can point a host at another environment's volume
    path, cfg = config(tmp_path)
    cfg["parameters"]["DataVolumeId"] = "something"
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="is not a config value"):
        deploy.read_config(path)


def test_the_example_config_carries_no_host_state_and_no_image(deploy):
    example = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    assert "host_rebuild" not in example  # a first deployment
    assert "AmiId" not in example["parameters"]
    assert not set(deploy.host_state.HOST_PARAMETERS.values()) & set(example["parameters"])


# ─── the image ─────────────────────────────────────────────────────────────────


def test_the_image_is_decided_once(tmp_path, hs):
    cfg = _cfg(tmp_path)
    ssm = SimpleNamespace(get_parameter=ssm_parameter)
    never = SimpleNamespace(get_parameter=lambda **_: pytest.fail("looked up again"))
    # first time: the newest image, read once from the public parameter
    assert hs.resolve_ami(ssm, cfg, {}, None) == LATEST_AMI
    # recorded: never looked up again, whatever has been published since
    assert hs.resolve_ami(never, cfg, {"ami_id": "ami-11111111"}, None) == "ami-11111111"
    # an existing host stack says what it runs
    stack = {"Parameters": [{"ParameterKey": "AmiId", "ParameterValue": "ami-22222222"}]}
    assert hs.resolve_ami(never, cfg, {}, stack) == "ami-22222222"
    # the config may name one
    cfg["parameters"]["AmiId"] = "ami-33333333"
    assert hs.resolve_ami(never, cfg, {}, None) == "ami-33333333"
    bad = SimpleNamespace(get_parameter=lambda **_: {"Parameter": {"Value": "latest"}})
    cfg["parameters"].pop("AmiId")
    with pytest.raises(RuntimeError, match="did not return an image id"):
        hs.resolve_ami(bad, cfg, {}, None)


def test_a_config_names_an_image_id_or_nothing(tmp_path, deploy):
    path, cfg = config(tmp_path)
    cfg["parameters"]["AmiId"] = ""
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="AmiId must be an image id"):
        deploy.read_config(path)


def test_a_resumed_host_must_keep_its_image_and_its_data(tmp_path, deploy):
    _, cfg = config(tmp_path)
    world = HostStateWorld()
    state = {"ami_id": LATEST_AMI, "host_state": {"outputs": world.outputs}}
    sent = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(cfg, state)}
    assert sent["AmiId"] == LATEST_AMI

    def stack(**changed):
        return {"Parameters": [
            {"ParameterKey": k, "ParameterValue": v} for k, v in {**sent, **changed}.items()
        ]}

    deploy.validate_host_resume(cfg, stack(), state)
    # a host stack and a state file that name a backup bucket and key: what they say
    # about them is neither sent nor compared
    old_outputs = {**world.outputs, "BackupBucketName": "a-bucket", "BackupKeyArn": "a-key"}
    old_state = {**state, "host_state": {"outputs": old_outputs}, "host_backup": {"key": "x"}}
    assert set(deploy.host_state.host_parameters(old_state)) == {"DataVolumeId", "AmiId"}
    deploy.validate_host_resume(
        cfg, stack(HostBackupBucketName="a-bucket", HostBackupKeyArn="a-key"), old_state,
    )
    for key, value in (
        ("AmiId", "ami-99999999"), ("DataVolumeId", "vol-99999999"),
    ):
        with pytest.raises(RuntimeError, match=key):
            deploy.validate_host_resume(cfg, stack(**{key: value}), state)


# ─── termination protection, the volume ────────────────────────────────────────


def test_the_host_stack_and_instance_are_protected_and_read_back(hs):
    world = HostStateWorld()
    account = Account(world)
    account.stacks["host"] = {"StackName": "host", "StackId": "host-id",
                              "StackStatus": "CREATE_COMPLETE"}
    ec2 = SimpleNamespace(
        describe_instance_attribute=world.describe_instance_attribute,
        modify_instance_attribute=world.modify_instance_attribute,
    )
    assert hs.protect_host(account, ec2, "host-id", "i-1") == {"stack": True, "instance": "i-1"}
    assert account.calls == [("protect", "host-id", True)]
    assert world.writes == ["protect-instance i-1"]
    # already on: nothing is written again
    hs.protect_host(account, ec2, "host-id", "i-1")
    assert len(account.calls) == 1 and len(world.writes) == 1
    # a write that does not take is an error, not a recorded success
    world.silent_protection_failure = True
    with pytest.raises(RuntimeError, match="instance i-2 is still off"):
        hs.protect_host(account, ec2, "host-id", "i-2")


@pytest.mark.parametrize(("arrange", "message"), [
    (lambda w: w.attach(None), "is not attached to the host"),
    (lambda w: w.attach("i-other"), "is not attached to the host"),
    (lambda w: w.attach("i-host", State="attaching"), "is not attached to the host"),
    (lambda w: w.attach("i-host", DeleteOnTermination=True), "delete-on-termination"),
    (lambda w: (w.attach("i-host"), w.volume.update(Encrypted=False)), "is not encrypted"),
])
def test_the_data_volume_must_be_this_hosts_and_must_outlive_it(hs, arrange, message):
    world = HostStateWorld()
    arrange(world)
    ec2 = SimpleNamespace(describe_volumes=world.describe_volumes)
    with pytest.raises(RuntimeError, match=message):
        hs.verify_data_volume(ec2, world.outputs["DataVolumeId"], "i-host")
    world = HostStateWorld()
    world.attach("i-host")
    ec2 = SimpleNamespace(describe_volumes=world.describe_volumes)
    assert hs.verify_data_volume(ec2, world.outputs["DataVolumeId"], "i-host") == {
        "volume_id": world.outputs["DataVolumeId"], "instance_id": "i-host",
        "encrypted": True, "delete_on_termination": False,
    }


# ─── who may reach the NLB ─────────────────────────────────────────────────────


@pytest.mark.parametrize("access", [
    {"mode": "AllowedCidrs"}, {"mode": "AllowedCidrs", "allowed_cidrs": []},
    {"mode": "AllowedCidrs", "allowed_cidrs": ["0.0.0.0/0"]},
    {"mode": "AllowedCidrs", "allowed_cidrs": ["192.0.2.0/24"] * 5},
    {"mode": "OpenToInternet", "allowed_cidrs": ["192.0.2.0/24"]},
    {"mode": "Closed"}, {"mode": "AllowedCidrs", "allowed_cidrs": "192.0.2.0/24"},
    {"mode": "AllowedCidrs", "allowed_cidrs": ["192.0.2.0/24"], "extra": 1},
])
def test_console_access_is_open_or_a_short_allowlist(tmp_path, deploy, access):
    path, cfg = config(tmp_path)
    cfg["console_access"] = access
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="console_access"):
        deploy.read_config(path)


def test_the_nlb_gets_the_configured_or_the_last_applied_access(tmp_path, deploy):
    path, cfg = config(tmp_path)
    assert deploy.nlb_access(cfg, {}) == {"AccessMode": "OpenToInternet"}
    cfg["console_access"] = {
        "mode": "AllowedCidrs", "allowed_cidrs": ["192.0.2.0/24", "198.51.100.7/32"],
    }
    path.write_text(json.dumps(cfg))
    read = deploy.read_config(path)
    assert deploy.nlb_access(read, {}) == {
        "AccessMode": "AllowedCidrs", "AllowedCidrs": "192.0.2.0/24,198.51.100.7/32",
    }
    # what scripts/host_stack_update.py applied later wins over the config it was created with
    applied = {"AccessMode": "AllowedCidrs", "AllowedCidrs": "203.0.113.0/24"}
    assert deploy.nlb_access(read, {"nlb_access": applied}) == applied
    cfg.update(console_entry="direct")
    cfg.pop("console_address")
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="requires console_entry=public_nlb"):
        deploy.read_config(path)


# ─── a new host on the data that is there ──────────────────────────────────────


def _rebuild_world(tmp_path, monkeypatch, deploy, *, host_rebuild: bool):
    path, cfg = config(tmp_path)
    artifact = tmp_path / "engine.tar.gz"
    artifact.write_bytes(b"engine")
    artifact.with_suffix(".gz.sha256").write_text(hashlib.sha256(b"engine").hexdigest())
    cfg["engine_artifact"] = str(artifact)
    cfg["console_entry"] = "direct"
    cfg.pop("console_address")
    if host_rebuild:
        cfg["host_rebuild"] = True
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(deploy, "release_commit", lambda _: "a" * 40)
    monkeypatch.setattr(deploy, "verify_checkout", lambda found: None)
    world = HostStateWorld()
    account = Account(world)
    account.existing(EnableTerminationProtection=True)
    # the environment's own stacks are still there: only the host was deleted
    for name in ("launchpad-base-lab", "launchpad-memory-lab", "launchpad-memory-domain-lab"):
        account.stacks[name] = {"StackName": name, "StackId": name,
                                "StackStatus": "CREATE_COMPLETE", "Outputs": []}
    writes = []

    def create(StackName, **kwargs):
        writes.append((StackName, {p["ParameterKey"]: p["ParameterValue"]
                                   for p in kwargs["Parameters"]}))
        raise RuntimeError("stop here: the host stack was asked for")

    clients = {
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": cfg["account_id"]}),
        "cloudformation": SimpleNamespace(
            describe_stacks=account.describe_stacks, create_stack=create,
            update_termination_protection=account.update_termination_protection,
        ),
        "s3": SimpleNamespace(
            head_bucket=lambda **_: None, head_object=lambda **_: None,
            upload_file=lambda *a, **kw: None
        ),
        "secretsmanager": SimpleNamespace(describe_secret=lambda **_: {}),
        "ssm": SimpleNamespace(get_parameter=ssm_parameter),
        "ec2": SimpleNamespace(
            describe_addresses=describe_addresses(), describe_volumes=world.describe_volumes,
            describe_subnets=world.describe_subnets,
        ),
    }
    monkeypatch.setattr(deploy.boto3, "Session",
                        lambda **_: SimpleNamespace(client=clients.__getitem__))
    monkeypatch.setattr(sys, "argv", [
        "deploy", "apply", "--config", str(path), "--state", str(tmp_path / "state.json"),
    ])
    return world, account, writes


def test_a_new_host_is_created_on_the_existing_data_only_when_the_config_says_so(
    tmp_path, monkeypatch, deploy,
):
    world, account, writes = _rebuild_world(tmp_path, monkeypatch, deploy, host_rebuild=False)
    with pytest.raises(RuntimeError, match="already exists; use a new name"):
        deploy.main()
    assert writes == [] and account.calls == []
    assert not (tmp_path / "state.json").exists()


def test_a_rebuilt_host_gets_the_same_volume(tmp_path, monkeypatch, deploy):
    world, account, writes = _rebuild_world(tmp_path, monkeypatch, deploy, host_rebuild=True)
    with pytest.raises(RuntimeError, match="stop here"):
        deploy.main()
    # the state stack is neither created nor changed; the only stack asked for is the host
    assert account.calls == []
    [(name, sent)] = writes
    assert name == "launchpad-cn-ec2-lab"
    assert sent["DataVolumeId"] == world.outputs["DataVolumeId"]
    assert sent["AmiId"] == LATEST_AMI


def test_a_rebuild_is_refused_while_the_old_host_still_holds_the_volume(
    tmp_path, monkeypatch, deploy,
):
    world, account, writes = _rebuild_world(tmp_path, monkeypatch, deploy, host_rebuild=True)
    world.attach("i-old-host")
    with pytest.raises(RuntimeError, match="is attached to i-old-host"):
        deploy.main()
    assert writes == [] and account.calls == []
