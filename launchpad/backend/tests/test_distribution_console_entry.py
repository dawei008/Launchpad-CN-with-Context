"""Public entry provisioning and fail-closed acceptance without real AWS calls."""
import hashlib
import json
import shlex
import sys
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from tests.test_cn_distribution import (
    CONSOLE_ADDRESS,
    HOST_ADDRESS,
    INTERCEPTOR_OUTPUTS,
    LATEST_AMI,
    NETWORK,
    REPO,
    SUBNET_ZONES,
    HostStateWorld,
    config,
    describe_addresses,
    module,
    ssm_parameter,
)


@pytest.fixture
def deploy():
    return module(REPO / "scripts/deploy_cn.py")


def test_a_config_without_a_console_entry_keeps_direct_entry_and_fingerprint(tmp_path, deploy):
    path, cfg = config(tmp_path)
    cfg.pop("console_entry")
    cfg.pop("console_address")
    path.write_text(json.dumps(cfg))
    read = deploy.read_config(path)
    assert "console_entry" not in read
    outputs = {"ConsoleUrl": "https://192.0.2.10:8443"}
    assert deploy.ensure_console_entry(None, read, outputs, {}, tmp_path / "s") == outputs


def test_the_data_pages_forward_to_coas_entry_never_to_the_console_itself(tmp_path, deploy):
    path, cfg = config(tmp_path)
    assert deploy.read_config(path)["parameters"]["CoaEntryOrigin"] == "https://192.0.2.20:8443"
    # the example's placeholder is not an origin: a config must name the real one
    example = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    cfg["parameters"]["CoaEntryOrigin"] = example["parameters"]["CoaEntryOrigin"]
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="CoaEntryOrigin must be the origin of COA's entry"):
        deploy.read_config(path)
    # the console's own address: nginx would forward the data pages' calls to itself
    cfg["parameters"]["CoaEntryOrigin"] = f"https://{cfg['console_address']['ip_address']}:8443"
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="the console's own address"):
        deploy.read_config(path)
    # the client id is optional and defaults in the template
    cfg["parameters"]["CoaEntryOrigin"] = "https://coa-entry.example.internal"
    cfg["parameters"]["DataPagesClientId"] = "coa-web"
    path.write_text(json.dumps(cfg))
    assert deploy.read_config(path)["parameters"]["DataPagesClientId"] == "coa-web"


@pytest.mark.parametrize("key,value", [
    ("console_entry", "typo"), ("ConsolePort", "443"),
    # keys that are not parameters: a config that carries them is refused, not ignored
    ("AuthPasswordPolicy", "relaxed"), ("AuthPasswordMinLength", 8),
    # unified sign-in: the names the identity stack publishes, each required
    ("ConsoleTlsSecretName", ""), ("ConsoleTlsSecretName", None),
    ("ConsoleTlsSecretName", "coa3-v3-entry/tls"),  # the entry's own certificate
    ("UnifiedSignInSecretName", "coa3-v3-idp/login/coa-web"),
    ("UnifiedSignInSecretName",
     "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:x-idp/login/launchpad-web"),
    ("EntryCaCertificateParameter", "coa3/v3/entry/ca-certificate"),
    ("EntryCaCertificateParameter", "/coa3/v3/entry/tls"),
    # the identity stack's read-only function: required (without it a person disabled
    # at the provider keeps their console account and keys), a name, this stack's — and
    # never the administration function, which also changes accounts and clients
    ("IdentityDirectoryFunctionName", None), ("IdentityDirectoryFunctionName", ""),
    ("IdentityDirectoryFunctionName", "coa3-v3-idp"),
    ("IdentityDirectoryFunctionName", "coa3-v3-idp-init"),
    ("IdentityDirectoryFunctionName",
     "arn:aws-cn:lambda:cn-northwest-1:111122223333:function:coa3-v3-idp-directory"),
    # the data pages: COA's entry, an https origin and nothing else, never the console itself
    ("CoaEntryOrigin", None), ("CoaEntryOrigin", ""),
    ("CoaEntryOrigin", "http://192.0.2.20:8443"), ("CoaEntryOrigin", "https://192.0.2.20:8443/"),
    ("CoaEntryOrigin", "https://192.0.2.20:8443/api"), ("CoaEntryOrigin", "192.0.2.20:8443"),
    ("CoaEntryOrigin", "https://192.0.2.20:8443;x"), ("CoaEntryOrigin", "https://u@192.0.2.20"),
    ("DataPagesClientId", ""), ("DataPagesClientId", "a b"), ("DataPagesClientId", 7),
    # the identity provider's egress address: explicit, specific, never a default
    ("IdentityProviderCidr", None), ("IdentityProviderCidr", ""),
    ("IdentityProviderCidr", "0.0.0.0/0"), ("IdentityProviderCidr", "YOUR_COA_NAT_PUBLIC_IP/32"),
    ("IdentityProviderCidr", "2001:db8::1/128"),
])
def test_invalid_deployment_choice_fails_early(tmp_path, deploy, key, value):
    path, cfg = config(tmp_path)
    (cfg if key == "console_entry" else cfg["parameters"])[key] = value
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        deploy.read_config(path)


def test_create_resume_and_recover_lost_nlb_response(tmp_path, deploy, monkeypatch):
    _, cfg = config(tmp_path)
    state = {"stack_id": "host-stack-id", "commit": "a" * 40}
    path = tmp_path / "state.json"
    host = {"InstanceId": "i-test", "ConsoleUrl": "https://192.0.2.10:8443"}
    outputs = {
        "ConsoleUrl": "https://192.0.2.11:8443", "StaticIp": "192.0.2.11",
        "NlbDnsName": "nlb.example", "TargetGroupArn": "target-group",
    }
    created = []
    stack = None

    def create(**kwargs):
        nonlocal stack
        assert json.loads(path.read_text())["nlb_create_token"] == kwargs["ClientRequestToken"]
        created.append(kwargs)
        stack = {
            "StackId": "nlb-stack-id", "Tags": kwargs["Tags"], "StackStatus": "CREATE_COMPLETE",
            "Parameters": kwargs["Parameters"],
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()],
        }
        return {"StackId": stack["StackId"]}

    def resource(**kwargs):
        assert kwargs["StackName"] == "host-stack-id"
        # the host stack is asked for what it makes: it has no VPC or subnet of its own
        return {"StackResourceDetail": {"PhysicalResourceId": {
            "Instance": "i-test", "ConsoleSecurityGroup": "sg-host",
        }[kwargs["LogicalResourceId"]]}}

    cfn = SimpleNamespace(create_stack=create, describe_stack_resource=resource)
    monkeypatch.setattr(deploy, "stack_or_none", lambda *a: stack)
    monkeypatch.setattr(deploy, "wait_stack", lambda *a: stack)
    public = deploy.ensure_console_entry(cfn, cfg, host, state, path)
    params = {p["ParameterKey"]: p["ParameterValue"] for p in created[0]["Parameters"]}
    assert params["InstanceId"] == "i-test"
    assert params["InstanceSecurityGroupId"] == "sg-host"
    # the load balancer stands where the host stands: the VPC and the public subnet the
    # config names (the host template's parameters of the same names)
    assert params["VpcId"] == cfg["parameters"]["VpcId"] == NETWORK["VpcId"]
    assert params["PublicSubnetId"] == cfg["parameters"]["PublicSubnetId"]
    assert params["AccessMode"] == "OpenToInternet"
    # one TLS passthrough listener on the console port; the NLB gets no other port
    assert params["InstancePort"] == params["ListenerPort"] == "8443"
    # the NLB is created on the address handed in; the template allocates none
    assert params["EipAllocationId"] == CONSOLE_ADDRESS["allocation_id"]
    assert params["StaticIpAddress"] == CONSOLE_ADDRESS["ip_address"]
    assert set(params) == {
        "VpcId", "PublicSubnetId", "InstanceId", "InstanceSecurityGroupId",
        "InstancePort", "ListenerPort", "AccessMode",
        "EipAllocationId", "StaticIpAddress", "IdentityProviderCidr",
    }
    # the identity provider's egress address goes to the entry as it was configured
    assert params["IdentityProviderCidr"] == cfg["parameters"]["IdentityProviderCidr"]
    assert public["ConsoleUrl"] == outputs["ConsoleUrl"]
    assert public["DirectConsoleUrl"] == host["ConsoleUrl"]
    assert deploy.ensure_console_entry(cfn, cfg, host, state, path) == public
    assert len(created) == 1
    # If a process dies after AWS accepted creation but before StackId was saved,
    # only this persisted token + host ownership can recover the created stack.
    state.pop("nlb_stack_id")
    assert deploy.ensure_console_entry(cfn, cfg, host, state, path) == public
    assert len(created) == 1
    with pytest.raises(RuntimeError, match="not owned"):
        deploy.owned_nlb(cfn, cfg, {})
    with pytest.raises(RuntimeError, match="not owned"):
        deploy.owned_nlb(cfn, cfg, dict(state, nlb_stack_id="another-stack"))
    stack = None
    with pytest.raises(RuntimeError, match="missing"):
        deploy.owned_nlb(cfn, cfg, state)


@pytest.mark.parametrize("address", [
    None,
    {},
    {"allocation_id": CONSOLE_ADDRESS["allocation_id"]},
    {"ip_address": CONSOLE_ADDRESS["ip_address"]},
    {**CONSOLE_ADDRESS, "port": 8443},
    {**CONSOLE_ADDRESS, "allocation_id": "YOUR_CONSOLE_EIP_ALLOCATION_ID"},
    {**CONSOLE_ADDRESS, "allocation_id": "eni-0123456789abcdef0"},
    {**CONSOLE_ADDRESS, "ip_address": "YOUR_CONSOLE_IP_ADDRESS"},
    {**CONSOLE_ADDRESS, "ip_address": "203.0.113.256"},
    {**CONSOLE_ADDRESS, "ip_address": "203.0.113.20/32"},
    {**CONSOLE_ADDRESS, "ip_address": "console.example.org"},
    {**CONSOLE_ADDRESS, "ip_address": 3405803796},
    "eipalloc-0123456789abcdef0",
])
def test_public_nlb_requires_the_existing_console_address(tmp_path, deploy, address):
    path, cfg = config(tmp_path)
    if address is None:
        cfg.pop("console_address")
    else:
        cfg["console_address"] = address
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="console_address"):
        deploy.read_config(path)


def test_the_example_config_names_the_address_but_its_placeholders_are_refused(tmp_path, deploy):
    example = json.loads((REPO / "config/deploy-cn.example.json").read_text())
    assert example["console_entry"] == "public_nlb"
    assert set(example["console_address"]) == {"allocation_id", "ip_address"}
    # every other placeholder filled in: the address placeholders are what is refused
    example.update(account_id="123456789012", environment="lab",
                   stack_name="launchpad-cn-ec2-lab")
    example["parameters"]["CodeBucket"] = "lpcoa-lab-artifacts-123456789012-cn-northwest-1"
    example["parameters"]["GitCommit"] = "0123456789abcdef0123456789abcdef01234567"
    example["parameters"]["AllowedCidr"] = "192.0.2.1/32"
    example["parameters"]["IdentityProviderCidr"] = "192.0.2.2/32"
    example["parameters"]["CoaEntryOrigin"] = "https://192.0.2.20:8443"
    example["parameters"].update(NETWORK)
    path = tmp_path / "deploy.json"
    path.write_text(json.dumps(example))
    with pytest.raises(ValueError, match="console_address.allocation_id"):
        deploy.read_config(path)


def test_direct_entry_takes_no_console_address(tmp_path, deploy):
    path, cfg = config(tmp_path)
    cfg["console_entry"] = "direct"
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="requires console_entry=public_nlb"):
        deploy.read_config(path)
    cfg.pop("console_address")
    path.write_text(json.dumps(cfg))
    assert "console_address" not in deploy.read_config(path)


def test_console_address_preflight_is_read_only_and_fails_closed(tmp_path, deploy):
    _, cfg = config(tmp_path)
    ec2 = SimpleNamespace(describe_addresses=describe_addresses())
    assert deploy.require_console_address(ec2, cfg, None) == {
        **CONSOLE_ADDRESS, "associated": False,
    }
    # not an address of this account and region: the addresses stack was not deployed here
    other = dict(cfg, console_address={**CONSOLE_ADDRESS,
                                       "allocation_id": "eipalloc-0fedcba987654321f"})
    with pytest.raises(RuntimeError, match="deploy the addresses stack"):
        deploy.require_console_address(ec2, other, None)
    # the allocation exists but is not the address named (the two values of different stacks)
    ec2.describe_addresses = describe_addresses(public_ip="203.0.113.99")
    with pytest.raises(RuntimeError, match="do not belong together"):
        deploy.require_console_address(ec2, cfg, None)
    # in use although this environment has no NLB yet: it is somebody else's
    ec2.describe_addresses = describe_addresses(association="eipassoc-other")
    with pytest.raises(RuntimeError, match="already associated"):
        deploy.require_console_address(ec2, cfg, None)
    # ... and expected to be in use once this run's own NLB exists
    assert deploy.require_console_address(ec2, cfg, {"StackId": "owned-nlb"})["associated"]

    def denied(**_):
        raise ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "no"}},
                          "DescribeAddresses")

    ec2.describe_addresses = denied
    with pytest.raises(ClientError):
        deploy.require_console_address(ec2, cfg, None)


@pytest.mark.parametrize("operation", ["plan", "apply"])
@pytest.mark.parametrize("fault,message", [
    ({"association": "eipassoc-other"}, "already associated"),
    ({"public_ip": "203.0.113.99"}, "do not belong together"),
])
def test_wrong_console_address_stops_before_any_aws_write(
    tmp_path, deploy, monkeypatch, operation, fault, message,
):
    path, cfg = config(tmp_path)
    artifact = tmp_path / "engine.tar.gz"
    artifact.write_bytes(b"engine")
    artifact.with_suffix(".gz.sha256").write_text(hashlib.sha256(b"engine").hexdigest())
    cfg["engine_artifact"] = str(artifact)
    path.write_text(json.dumps(cfg))
    monkeypatch.setattr(deploy, "release_commit", lambda _: "release")
    monkeypatch.setattr(deploy, "verify_checkout", lambda found: None)
    writes = []

    def missing(**_):
        raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}},
                          "DescribeStacks")

    def write(*_, **__):
        writes.append("write")
        raise AssertionError("AWS write attempted with a wrong console address")

    clients = {
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": cfg["account_id"]}),
        "cloudformation": SimpleNamespace(describe_stacks=missing, create_stack=write),
        "s3": SimpleNamespace(
            head_bucket=lambda **_: None, head_object=lambda **_: None,
            upload_file=write
        ),
        "ssm": SimpleNamespace(send_command=write),
        "ec2": SimpleNamespace(describe_addresses=describe_addresses(**fault)),
    }
    monkeypatch.setattr(deploy.boto3, "Session",
                        lambda **_: SimpleNamespace(client=clients.__getitem__))
    state = tmp_path / "state.json"
    monkeypatch.setattr(sys, "argv", [
        "deploy", operation, "--config", str(path), "--state", str(state),
    ])
    with pytest.raises(RuntimeError, match=message):
        deploy.main()
    assert writes == []
    assert not state.exists()


def test_nlb_certificate_keeps_direct_ip(tmp_path, deploy):
    _, cfg = config(tmp_path)
    outputs = {
        "ConsoleUrl": "https://192.0.2.11:8443",
        "DirectConsoleUrl": "https://192.0.2.10:8443",
        "PolicyPrincipalKeyArn": "key", "OpsRoleName": "role", "PrivateIp": "10.0.0.1",
        **INTERCEPTOR_OUTPUTS,
    }
    command = shlex.split(deploy.policy_script(cfg, outputs, {
        "artifact_uri": "s3://bucket/key", "artifact_sha256": "a" * 64, "commit": "b" * 40,
    }))
    assert command[-1] == "192.0.2.10"
    assert json.loads(command[-2])["public_base_url"] == outputs["ConsoleUrl"]


@pytest.mark.parametrize("target_health,protected_status,expected", [
    ("healthy", 401, None),
    ("unhealthy", 401, TimeoutError),
    ("healthy", 200, RuntimeError),
])
def test_public_acceptance_checks_target_and_auth(
    tmp_path, deploy, monkeypatch, target_health, protected_status, expected,
):
    _, cfg = config(tmp_path)
    target = {"Id": "i-test", "Port": 8443}
    elb = SimpleNamespace(describe_target_health=lambda **kw: {
        "TargetHealthDescriptions": [{
            "Target": target, "TargetHealth": {"State": target_health},
        }],
    })
    now = [0]
    monkeypatch.setattr(deploy.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(deploy.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url):
            return SimpleNamespace(
                status_code=200 if url.endswith("/health") else protected_status,
                json=lambda: {"status": "ok"},
            )

    monkeypatch.setattr(deploy.httpx, "Client", lambda **kw: Client())
    args = (elb, cfg, {"InstanceId": "i-test", "ConsoleUrl": "https://192.0.2.11:8443"},
            {"nlb_outputs": {"TargetGroupArn": "group"}})
    if expected:
        with pytest.raises(expected):
            deploy.verify_console_entry(*args, timeout=20)
    else:
        assert deploy.verify_console_entry(*args, timeout=20)["unauthenticated_status"] == 401


def test_host_recovers_only_its_persisted_create_token(tmp_path, deploy, monkeypatch):
    _, cfg = config(tmp_path)
    path = tmp_path / "state.json"
    state = {"config_sha256": "config-fingerprint", "commit": "a" * 40}
    stack = None
    calls = []

    def create(**kwargs):
        nonlocal stack
        persisted = json.loads(path.read_text())
        assert persisted["host_create_token"] == kwargs["ClientRequestToken"]
        calls.append(kwargs)
        stack = {"StackId": "host-stack", "Tags": kwargs["Tags"]}
        raise ConnectionError("create response lost")

    cfn = SimpleNamespace(create_stack=create)
    monkeypatch.setattr(deploy, "stack_or_none", lambda *_: stack)
    with pytest.raises(ConnectionError):
        deploy.ensure_host_stack(cfn, cfg, state, path, "https://template")
    assert "stack_id" not in state
    saved = json.loads(path.read_text())
    for wrong in ({}, dict(saved, config_sha256="other"), dict(saved, commit="other"),
                  dict(saved, host_create_token="other"), dict(saved, stack_id="another")):
        with pytest.raises(RuntimeError, match="not owned"):
            deploy.owned_host(cfn, cfg, wrong)
    assert deploy.ensure_host_stack(cfn, cfg, saved, path, "https://template") == "host-stack"
    assert len(calls) == 1
    # A state file with a saved StackId and no tags/token remains valid.
    assert deploy.owned_host(cfn, cfg, {"stack_id": "host-stack"}) == stack
    stack = None
    with pytest.raises(RuntimeError, match="missing"):
        deploy.owned_host(cfn, cfg, saved)


@pytest.mark.parametrize("status,success", [
    ("CREATE_COMPLETE", True), ("UPDATE_COMPLETE", True), ("CREATE_FAILED", False),
    ("UPDATE_ROLLBACK_COMPLETE", False), ("UPDATE_ROLLBACK_FAILED", False),
    ("ROLLBACK_COMPLETE", False), ("DELETE_COMPLETE", False),
])
def test_wait_stack_handles_repaired_and_failed_states(deploy, status, success):
    stack = {"StackStatus": status}
    cfn = SimpleNamespace(describe_stacks=lambda **_: {"Stacks": [stack]})
    if success:
        assert deploy.wait_stack(cfn, "owned-stack") == stack
    else:
        with pytest.raises(RuntimeError, match=status):
            deploy.wait_stack(cfn, "owned-stack")


def test_fresh_verifier_settles_pending_command_and_never_reuses_success(
    tmp_path, deploy, monkeypatch,
):
    path = tmp_path / "state.json"
    state = {
        "verification_command": "old", "policy_command": "install",
        "verification_command_context": {
            "command_id": "old", "instance_id": "i-new",
            "script_sha256": hashlib.sha256(b"check").hexdigest(),
        },
    }
    old_results = iter(["InProgress", "Cancelling", "Success"])
    events = []
    sent = []

    def invocation(CommandId, **_):
        events.append(CommandId)
        status = next(old_results) if CommandId == "old" else "Success"
        return {"CommandId": CommandId, "Status": status}

    def send(**kwargs):
        sent.append(kwargs)
        return {"Command": {"CommandId": f"fresh-{len(sent)}"}}

    ssm = SimpleNamespace(send_command=send, get_command_invocation=invocation)
    monkeypatch.setattr(deploy.time, "sleep", lambda _: None)
    result = deploy.run_ssm(ssm, "i-new", "check", state, path, fresh=True)
    assert result["CommandId"] == "fresh-1"
    assert events == ["old", "old", "old", "fresh-1"]
    assert state["policy_command"] == "install"
    result = deploy.run_ssm(ssm, "i-new", "check", state, path, fresh=True)
    assert result["CommandId"] == "fresh-2"
    assert events[-2:] == ["fresh-1", "fresh-2"]
    assert len(sent) == 2
    evidence = json.loads((tmp_path / "deployment-verification.json").read_text())
    assert evidence["Status"] == "Success"


def test_pending_verifier_timeout_does_not_launch_another(tmp_path, deploy, monkeypatch):
    state = {
        "verification_command": "old",
        "verification_command_context": {
            "command_id": "old", "instance_id": "i-new",
            "script_sha256": hashlib.sha256(b"check").hexdigest(),
        },
    }
    monkeypatch.setattr(deploy, "wait_ssm", lambda *_: (_ for _ in ()).throw(TimeoutError()))
    ssm = SimpleNamespace(send_command=lambda **_: pytest.fail("overlapping verification"))
    with pytest.raises(TimeoutError):
        deploy.run_ssm(ssm, "i-new", "check", state, tmp_path / "state.json", fresh=True)
    assert state["verification_command"] == "old"


@pytest.mark.parametrize("error_code,missing", [
    ("ValidationError", True), ("AccessDenied", True), ("ValidationError", False),
])
def test_operator_reads_only_the_environments_own_domain_stack(
    tmp_path, deploy, error_code, missing,
):
    """There is one layout: `launchpad-memory-domain-<env>`. A missing stack is never
    answered from the unsuffixed domain or another stack."""
    _, cfg = config(tmp_path)
    calls = []

    def describe(StackName):
        calls.append(StackName)
        raise ClientError({"Error": {
            "Code": error_code, "Message": "does not exist" if missing else "invalid request",
        }}, "DescribeStacks")

    cfn = SimpleNamespace(describe_stacks=describe)
    with pytest.raises((ClientError, RuntimeError)):
        deploy.memory_domain_outputs(cfn, cfg)
    assert calls == ["launchpad-memory-domain-lab"]


def test_operator_domain_outputs_come_from_the_suffixed_stack(tmp_path, deploy):
    _, cfg = config(tmp_path)
    cfn = SimpleNamespace(describe_stacks=lambda StackName: {"Stacks": [{"Outputs": [
        {"OutputKey": "MemoryDomainEndpoint", "OutputValue": StackName},
    ]}]})
    assert deploy.memory_domain_outputs(cfn, cfg) == {
        "MemoryDomainEndpoint": "launchpad-memory-domain-lab",
    }


@pytest.mark.parametrize("value", ["shared", "dedicated", ""])
def test_a_config_that_names_a_memory_domain_mode_is_refused(tmp_path, deploy, value):
    path, cfg = config(tmp_path)
    cfg["parameters"]["MemoryDomainMode"] = value
    path.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="MemoryDomainMode is not a parameter: every environment"):
        deploy.read_config(path)


def test_the_host_and_its_backend_always_get_the_environments_own_domain(tmp_path, deploy):
    path, _ = config(tmp_path)
    cfg = deploy.read_config(path)
    sent = {p["ParameterKey"]: p["ParameterValue"] for p in deploy.parameters(cfg)}
    # the environment is always named
    assert sent["EnvName"] == "lab"
    assert deploy.environment_stack_names(cfg) == [
        "launchpad-base-lab", "launchpad-memory-lab", "launchpad-memory-domain-lab",
    ]


def test_new_deployment_and_resume_use_new_environment_outputs(tmp_path, deploy, monkeypatch,
                                                              capsys):
    """Run the orchestration boundary twice, with every AWS operation stubbed."""
    path, cfg = config(tmp_path)
    cfg["environment"] = "n42"
    cfg["stack_name"] = "launchpad-cn-ec2-n42"
    artifact = tmp_path / "engine.tar.gz"
    artifact.write_bytes(b"test engine")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifact.with_suffix(".gz.sha256").write_text(digest)
    cfg["engine_artifact"] = str(artifact)
    path.write_text(json.dumps(cfg))
    commit = "a" * 40
    monkeypatch.setattr(deploy, "release_commit", lambda _: commit)
    monkeypatch.setattr(deploy, "verify_checkout", lambda found: None)
    stacks = {}
    created = []
    placed = {}
    protected = []
    world = HostStateWorld("n42")
    state_stack = "launchpad-cn-host-state-n42"
    commands = []
    command_targets = {}
    updates = []
    uploads = []
    host_outputs = {
        "InstanceId": "i-new", "ConsoleUrl": "https://192.0.2.42:8443",
        "PolicyPrincipalKeyArn": "new-key", "OpsRoleName": "new-role", "PrivateIp": "10.44.0.42",
        **INTERCEPTOR_OUTPUTS,
    }
    nlb_outputs = {
        "ConsoleUrl": "https://192.0.2.43:8443", "StaticIp": "192.0.2.43",
        "NlbDnsName": "new-nlb", "TargetGroupArn": "new-target",
    }

    def stack(outputs, **extra):
        return {"StackStatus": "CREATE_COMPLETE", "Outputs": [
            {"OutputKey": k, "OutputValue": v} for k, v in outputs.items()
        ], **extra}

    def describe(StackName):
        if StackName not in stacks:
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}},
                              "DescribeStacks")
        return {"Stacks": [stacks[StackName]]}

    def create(StackName, **kwargs):
        created.append(StackName)
        placed[StackName] = {p["ParameterKey"]: p["ParameterValue"] for p in kwargs["Parameters"]}
        is_host = StackName == cfg["stack_name"]
        outputs = host_outputs if is_host else nlb_outputs
        if StackName == state_stack:
            outputs = world.outputs
            assert "OnFailure" not in kwargs  # a failed first creation rolls back, cleanly
        stacks[StackName] = stack(
            outputs, StackId=StackName, Tags=kwargs["Tags"], Parameters=kwargs["Parameters"],
        )
        if is_host:
            # the host stack attaches the data volume the state stack owns
            sent = {p["ParameterKey"]: p["ParameterValue"] for p in kwargs["Parameters"]}
            assert sent["DataVolumeId"] == world.outputs["DataVolumeId"]
            assert not [key for key in sent if "Backup" in key]  # the ledger has no backup
            # ...and is created on a literal image id, never the "latest" lookup
            assert sent["AmiId"] == LATEST_AMI
            # ...and on the address of the addresses stack, the one COA's entry was told
            assert sent["HostEipAllocationId"] == HOST_ADDRESS["allocation_id"]
            assert sent["HostIpAddress"] == HOST_ADDRESS["ip_address"]
            # protection comes after the creation, not with it
            assert "EnableTerminationProtection" not in kwargs
            world.attach(host_outputs["InstanceId"])
            stacks["launchpad-base-n42"] = stack({"ArtifactsBucketName": "new-artifacts"})
            stacks["launchpad-memory-domain-n42"] = stack({
                "MemoryDomainEndpoint": "new-domain", "MemoryDomainArn": "new-domain-arn",
            })
        return {"StackId": StackName}

    def resource(**kwargs):
        return {"StackResourceDetail": {"PhysicalResourceId": {
            "Instance": host_outputs["InstanceId"], "ConsoleSecurityGroup": "new-sg",
        }[kwargs["LogicalResourceId"]]}}

    def send(**kwargs):
        assert kwargs["InstanceIds"] == [host_outputs["InstanceId"]]
        commands.append(kwargs["Parameters"]["commands"][0])
        command_targets[str(len(commands))] = kwargs["InstanceIds"][0]
        return {"Command": {"CommandId": str(len(commands))}}

    def invocation(CommandId, InstanceId):
        assert InstanceId == command_targets[CommandId]
        return {"CommandId": CommandId, "Status": "Success"}

    def protect(StackName, EnableTerminationProtection):
        assert EnableTerminationProtection is True
        assert stacks[StackName]["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE")
        protected.append(StackName)
        stacks[StackName]["EnableTerminationProtection"] = True

    def update(StackName, Parameters, **kwargs):
        assert StackName == "launchpad-cn-console-nlb-n42"
        assert kwargs["UsePreviousTemplate"] is True
        updates.append(Parameters)
        target_stack = stacks[StackName]
        old = {p["ParameterKey"]: p["ParameterValue"] for p in target_stack["Parameters"]}
        old.update({p["ParameterKey"]: p["ParameterValue"] for p in Parameters
                    if "ParameterValue" in p})
        target_stack["Parameters"] = [{"ParameterKey": k, "ParameterValue": v}
                                      for k, v in old.items()]
        target_stack["StackStatus"] = "UPDATE_COMPLETE"
        return {"StackId": StackName}

    clients = {
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": cfg["account_id"]}),
        "cloudformation": SimpleNamespace(
            describe_stacks=describe, create_stack=create, describe_stack_resource=resource,
            update_stack=update, update_termination_protection=protect,
        ),
        "s3": SimpleNamespace(
            head_bucket=lambda **_: None, head_object=lambda **_: None,
            upload_file=lambda *a, **kw: uploads.append(a),
        ),
        "secretsmanager": SimpleNamespace(describe_secret=lambda **_: {}),
        "ssm": SimpleNamespace(
            get_parameter=ssm_parameter,
            send_command=send, get_command_invocation=invocation,
        ),
        "elbv2": object(),
        "ec2": SimpleNamespace(
            describe_addresses=describe_addresses(),
            describe_subnets=world.describe_subnets,
            describe_volumes=world.describe_volumes,
            describe_instance_attribute=world.describe_instance_attribute,
            modify_instance_attribute=world.modify_instance_attribute,
        ),
    }
    monkeypatch.setattr(deploy.boto3, "Session",
                        lambda **_: SimpleNamespace(client=clients.__getitem__))
    monkeypatch.setattr(deploy, "verify_console_entry", lambda _, cfg, outputs, state: (
        {"health": "ok"} if outputs["ConsoleUrl"] == nlb_outputs["ConsoleUrl"]
        else pytest.fail("wrong public URL")
    ))
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(sys, "argv", [
        "deploy", "apply", "--config", str(path), "--state", str(state_path),
    ])
    deploy.main()
    deploy.main()
    # the state stack first; each stack once, also across the resume
    assert created == [state_stack, cfg["stack_name"], "launchpad-cn-console-nlb-n42"]
    # each stack is placed by the config: the volume in the zone of the public subnet, the
    # host in the network the config names, the load balancer in the same VPC and subnet
    assert placed[state_stack]["AvailabilityZone"] == SUBNET_ZONES[NETWORK["PublicSubnetId"]]
    assert {key: placed[cfg["stack_name"]][key] for key in NETWORK} == NETWORK
    assert "PolicyInterceptorNetwork" not in placed[cfg["stack_name"]]
    assert placed["launchpad-cn-console-nlb-n42"]["VpcId"] == NETWORK["VpcId"]
    assert placed["launchpad-cn-console-nlb-n42"]["PublicSubnetId"] == NETWORK["PublicSubnetId"]
    # termination protection: the state stack and the host stack, once each, and the
    # instance — turned on after creation and found on (not set again) by the resume
    assert protected == [state_stack, cfg["stack_name"]]
    assert world.writes == ["protect-instance i-new"]
    assert len(commands) == 3  # One installation, fresh verification on both applies.
    install_args = shlex.split(commands[0])
    assert install_args[-1] == "192.0.2.42"
    installed = json.loads(install_args[-2])
    assert installed["public_base_url"] == nlb_outputs["ConsoleUrl"]
    # the two settings that say where the interceptor is attached are written with the rest
    assert installed["policy_interceptor_subnet_ids"] == NETWORK["PrivateSubnetIds"].split(",")
    assert installed["policy_interceptor_security_group_id"] == (
        INTERCEPTOR_OUTPUTS["PolicyInterceptorSecurityGroupId"])
    for command in commands[1:]:
        # the acceptance check and nothing before it: no backup is taken on the host
        assert command.startswith("cd /home/ubuntu/launchpad/backend && ")
        expected = json.loads(shlex.split(command)[-1])
        assert expected["env_name"] == "n42"
        assert expected["data_volume_id"] == world.outputs["DataVolumeId"]
        assert "host_backup_bucket" not in expected
        assert expected["public_base_url"] == nlb_outputs["ConsoleUrl"]
        assert expected["account_id"] == cfg["account_id"]
        assert expected["policy_gateway_interceptor"] is True
        assert expected["policy_principal_kms_key_id"] == "new-key"
        assert expected["policy_hub_role_arn"].endswith(":role/new-role")
        assert expected["policy_engine_endpoints"] == ["10.44.0.42:7443", "10.44.0.42:7444"]
        assert expected["policy_interceptor_subnet_ids"] == NETWORK["PrivateSubnetIds"].split(",")
        assert expected["policy_interceptor_security_group_id"] == (
            INTERCEPTOR_OUTPUTS["PolicyInterceptorSecurityGroupId"])
        assert "uv run" not in command
    state = json.loads(state_path.read_text())
    assert state["status"] == "platform_ready"
    # the run's last line is the console's address and nothing else
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"Platform ready: {nlb_outputs['ConsoleUrl']}")
    assert state["ami_id"] == LATEST_AMI
    assert state["termination_protection"] == {"stack": True, "instance": "i-new"}
    assert state["data_volume"]["delete_on_termination"] is False
    assert state["host_state"]["termination_protection"] is True
    assert "host_backup" not in state
    assert state["outputs"]["MemoryDomainEndpoint"] == "new-domain"
    assert state["artifact_uri"].startswith("s3://new-artifacts/")
    # A legitimate host repair replaces EC2, without changing deployment identity.
    host_outputs.update(InstanceId="i-replacement", PrivateIp="10.44.0.99")
    stacks[cfg["stack_name"]]["Outputs"] = [
        {"OutputKey": k, "OutputValue": v} for k, v in host_outputs.items()
    ]
    stacks[cfg["stack_name"]]["StackStatus"] = "UPDATE_COMPLETE"
    world.attach("i-replacement")
    deploy.main()
    assert world.writes == ["protect-instance i-new", "protect-instance i-replacement"]
    state = json.loads(state_path.read_text())
    assert state["status"] == "platform_ready"
    assert state["policy_command_context"]["instance_id"] == "i-replacement"
    assert state["verification_command_context"]["instance_id"] == "i-replacement"
    assert len(commands) == 5  # Exactly one replacement install and one fresh check.
    assert len(updates) == 1
    assert len(created) == 3
    assert [row["instance_id"] for row in state["command_history"]] == [
        "i-new", "i-new", "i-new", "i-replacement", "i-replacement",
    ]
    replacement = json.loads(shlex.split(commands[-1])[-1])
    assert replacement["policy_engine_endpoints"] == ["10.44.0.99:7443", "10.44.0.99:7444"]


def test_sign_in_sources_are_checked_by_metadata_before_anything_is_created(tmp_path, deploy):
    """The two secrets and the CA parameter must exist; only `describe_secret` and a
    non-decrypting parameter read are used — a secret's value is never fetched."""
    from botocore.exceptions import ClientError

    path, _ = config(tmp_path)
    cfg = deploy.read_config(path)
    described, read = [], []

    def secrets(missing=None):
        def describe_secret(SecretId):  # noqa: N803 — the AWS parameter name
            described.append(SecretId)
            if SecretId == missing:
                raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "Describe")
            return {}

        # no get_secret_value on the fake: reaching for a value would be an AttributeError
        return SimpleNamespace(client=lambda name: {
            "secretsmanager": SimpleNamespace(describe_secret=describe_secret)}[name])

    def ssm(kind="String"):
        def get_parameter(Name, WithDecryption):  # noqa: N803
            read.append((Name, WithDecryption))
            return {"Parameter": {"Type": kind}}

        return SimpleNamespace(get_parameter=get_parameter)

    params = cfg["parameters"]
    deploy.require_sign_in_sources(secrets(), ssm(), cfg)
    assert described == [params["ConsoleTlsSecretName"], params["UnifiedSignInSecretName"]]
    assert read == [(params["EntryCaCertificateParameter"], False)]

    for key in ("ConsoleTlsSecretName", "UnifiedSignInSecretName"):
        with pytest.raises(ValueError, match=f"{key} cannot be found .ResourceNotFound"):
            deploy.require_sign_in_sources(secrets(missing=params[key]), ssm(), cfg)
    with pytest.raises(ValueError, match="public certificate"):
        deploy.require_sign_in_sources(secrets(), ssm("SecureString"), cfg)


def test_a_resumed_host_must_keep_its_sign_in_sources(tmp_path, deploy):
    path, _ = config(tmp_path)
    cfg = deploy.read_config(path)
    recorded = {
        **cfg["parameters"], **deploy.host_address_parameters(cfg),
        "EnvName": cfg["environment"],
        "PolicyPrincipalSigningKey": "true",
    }

    def stack(**changed):
        return {"Parameters": [{"ParameterKey": k, "ParameterValue": str(v)}
                               for k, v in {**recorded, **changed}.items()]}

    deploy.validate_host_resume(cfg, stack())
    for key in deploy.UNIFIED_SIGN_IN_PARAMETERS:
        with pytest.raises(RuntimeError, match=key):
            deploy.validate_host_resume(cfg, stack(**{key: ""}))
