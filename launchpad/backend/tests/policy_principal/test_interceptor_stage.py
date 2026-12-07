"""The ``policy-interceptor`` hub bootstrap stage creates the interceptor Lambda,
its role, the engine key and the gateway role's invoke grant — idempotently, least
privilege, never attached."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.services import policy_interceptor as pi
from app.services.workspace import WorkspaceContext

GW = "launchpad-gw-exampleid0"
BUCKET = "launchpad-artifacts-123456789012-cn-northwest-1"


def _err(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class FakeLambda:
    def __init__(self, propagation_failures: int = 0) -> None:
        self.functions: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.propagation_failures = propagation_failures

    def get_function_configuration(self, FunctionName):
        if FunctionName not in self.functions:
            raise _err("ResourceNotFoundException")
        return {**self.functions[FunctionName], "State": "Active",
                "LastUpdateStatus": "Successful"}

    def create_function(self, **kw):
        self.calls.append("create")
        if self.propagation_failures:
            self.propagation_failures -= 1
            raise _err("InvalidParameterValueException")
        assert "FunctionUrlConfig" not in kw
        self.functions[kw["FunctionName"]] = {
            **{k: v for k, v in kw.items() if k != "Code"},
            "FunctionArn": f"arn:aws-cn:lambda:cn-northwest-1:123456789012:function:"
                           f"{kw['FunctionName']}"}
        self.code = kw["Code"]["ZipFile"]

    def update_function_code(self, FunctionName, ZipFile, Architectures):
        self.calls.append("update_code")

    def update_function_configuration(self, FunctionName, **kw):
        self.calls.append("update_config")
        self.functions[FunctionName].update(kw)


class FakeIam:
    def __init__(self) -> None:
        self.roles: dict[str, str] = {}
        self.policies: dict[tuple[str, str], dict[str, Any]] = {}
        self.trust: dict[str, Any] = {}
        self.boundaries: dict[str, str] = {}

    # PermissionsBoundary is required here because the hub's role may create a role only
    # with it (infra/ec2/launchpad-cn-ec2.yaml, IamCreateBoundedRoles)
    def create_role(self, RoleName, AssumeRolePolicyDocument, Description, Tags,
                    PermissionsBoundary):
        if RoleName in self.roles:
            raise _err("EntityAlreadyExists")
        self.boundaries[RoleName] = PermissionsBoundary
        self.trust = json.loads(AssumeRolePolicyDocument)
        self.roles[RoleName] = f"arn:aws-cn:iam::123456789012:role/{RoleName}"
        return {"Role": {"Arn": self.roles[RoleName]}}

    def get_role(self, RoleName):
        return {"Role": {"Arn": self.roles[RoleName]}}

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.policies[(RoleName, PolicyName)] = json.loads(PolicyDocument)


class FakeLogs:
    def __init__(self) -> None:
        self.groups: dict[str, int | None] = {}

    def create_log_group(self, logGroupName, tags):
        if logGroupName in self.groups:
            raise _err("ResourceAlreadyExistsException")
        self.groups[logGroupName] = None

    def put_retention_policy(self, logGroupName, retentionInDays):
        self.groups[logGroupName] = retentionInDays


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch=None,
                   ServerSideEncryption=None):
        if IfNoneMatch == "*" and Key in self.objects:
            raise _err("PreconditionFailed")
        self.objects[Key] = Body

    def list_objects_v2(self, *, Bucket, Prefix="", **_kw):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}




@pytest.fixture
def world(tmp_path):
    lam, iam, s3, logs = FakeLambda(), FakeIam(), FakeS3(), FakeLogs()
    ctx = WorkspaceContext(account_id="123456789012", region="cn-northwest-1")
    clients = {"lambda": lam, "iam": iam, "s3": s3, "logs": logs}
    ctx_ns = SimpleNamespace(
        client=lambda name: clients[name], partition=ctx.partition, arn=ctx.arn,
        service_principal=ctx.service_principal)
    built: list[Path] = []

    def package(build_dir: Path) -> bytes:
        built.append(build_dir)
        return b"PK-fake"

    def run(**overrides):
        kwargs = dict(ctx=ctx_ns, bucket=BUCKET, gateway_id=GW,
                      gateway_role_name="launchpad-gateway-role-cn-northwest-1",
                      subnet_ids=["subnet-a", "subnet-b"], security_group_id="sg-1",
                      build_dir=tmp_path / "build", package=package, log=lambda _m: None,
                      sleep=lambda _s: None, retention_days=30,
                      # never this machine's engine: a host without one (a first deployment)
                      engine_version=lambda: None)
        kwargs.update(overrides)
        return pi.ensure_interceptor(**kwargs)

    return SimpleNamespace(lam=lam, iam=iam, s3=s3, logs=logs, run=run, built=built)


def test_first_run_creates_role_key_function_and_the_invoke_grant(world):
    out = world.run()
    assert out["created"] and out["engine_key_created"]
    fn = world.lam.functions[pi.function_name()]
    assert fn["Runtime"] == "python3.12" and fn["Architectures"] == ["arm64"]
    assert fn["Timeout"] == 5 and fn["Handler"] == "main.handler"
    assert fn["VpcConfig"] == {"SubnetIds": ["subnet-a", "subnet-b"], "SecurityGroupIds": ["sg-1"]}
    assert fn["Environment"]["Variables"]["LAUNCHPAD_POLICY_GATEWAY_ID"] == GW
    assert world.iam.trust["Statement"][0]["Principal"] == {"Service": "lambda.amazonaws.com"}
    # made under the environment's permissions boundary: the hub's role may create it
    # only so (infra/ec2/launchpad-cn-ec2.yaml, IamCreateBoundedRoles)
    assert world.iam.boundaries == {
        pi.role_name(): "arn:aws-cn:iam::123456789012:policy/launchpad-role-boundary-t1"}
    grant = world.iam.policies[("launchpad-gateway-role-cn-northwest-1", pi.GATEWAY_INVOKE_POLICY)]
    assert grant["Statement"] == [{"Sid": "InvokePolicyInterceptor", "Effect": "Allow",
                                   "Action": "lambda:InvokeFunction",
                                   "Resource": out["policy_interceptor_function_arn"]}]
    assert len(world.s3.objects[f"policy/gateway/{GW}/engine-key"]) == 32


def test_role_reads_only_the_gateway_bundle_prefixes(world):
    """Global model: one function may serve several gateways, so the read covers every
    gateway prefix of the bucket — and nothing else in it."""
    world.run()
    policy = world.iam.policies[(pi.role_name(), pi.ROLE_POLICY)]
    read = next(s for s in policy["Statement"] if s["Sid"] == "ReadGatewayBundle")
    assert read == {"Sid": "ReadGatewayBundle", "Effect": "Allow", "Action": "s3:GetObject",
                    "Resource": f"arn:aws-cn:s3:::{BUCKET}/policy/gateway/*"}
    actions = {a for s in policy["Statement"] for a in
               ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
    assert not any(a.startswith(("kms:", "ssm:", "iam:", "lambda:", "s3:Put")) for a in actions)


def test_second_run_is_a_no_op_and_never_rotates_the_key(world):
    world.run()
    key = world.s3.objects[f"policy/gateway/{GW}/engine-key"]
    out = world.run()
    assert not out["created"] and not out["updated"] and not out["engine_key_created"]
    assert world.lam.calls == ["create"] and len(world.built) == 1
    assert world.s3.objects[f"policy/gateway/{GW}/engine-key"] == key


def test_a_changed_source_digest_updates_code_then_configuration(world, monkeypatch):
    world.run()
    monkeypatch.setattr(pi, "source_digest", lambda _r: "changed")
    out = world.run()
    assert out["updated"] and world.lam.calls == ["create", "update_code", "update_config"]


def test_iam_propagation_is_retried(tmp_path):
    lam = FakeLambda(propagation_failures=2)
    iam, s3 = FakeIam(), FakeS3()
    ctx = WorkspaceContext(account_id="123456789012", region="cn-northwest-1")
    ns = SimpleNamespace(client={"lambda": lam, "iam": iam, "s3": s3,
                                 "logs": FakeLogs()}.__getitem__,
                         partition=ctx.partition, arn=ctx.arn,
                         service_principal=ctx.service_principal)
    pi.ensure_interceptor(ctx=ns, bucket=BUCKET, gateway_id=GW, gateway_role_name="g",
                          subnet_ids=["s"], security_group_id="sg", build_dir=tmp_path,
                          package=lambda _d: b"z", log=lambda _m: None, sleep=lambda _s: None,
                          retention_days=0, engine_version=lambda: None)
    assert lam.calls == ["create", "create", "create"]


# ── the interceptor is not published over an engine older than it was written for ────────
#    (a host updated without its engine would run the new interceptor against
#    the 0.1.0 engine, which drops what the interceptor now sends for a value it cannot carry)


@pytest.mark.parametrize("installed", [(0, 1, 0), (0, 2, 0), (0, 2, 9), (0, 0, 1)])
def test_an_older_engine_on_the_host_refuses_before_any_call(world, installed):
    with pytest.raises(RuntimeError, match="policy engine installed on this host") as refused:
        world.run(engine_version=lambda: installed)
    said = str(refused.value)
    assert ".".join(map(str, installed)) in said and "0.3.0" in said
    assert "--engine-artifact" in said and "install_policy_host.sh" in said
    assert world.lam.calls == [] and world.iam.roles == {} and world.s3.objects == {}
    # … also when the function exists and its code would change
    world.run()
    world.lam.calls.clear()
    with pytest.raises(RuntimeError, match="policy engine installed on this host"):
        world.run(engine_version=lambda: installed)
    assert world.lam.calls == []


@pytest.mark.parametrize("installed", [None, pi.MIN_ENGINE_VERSION, (0, 3, 1), (1, 0, 0)])
def test_no_engine_yet_or_one_new_enough_publishes(world, installed):
    """A first deployment publishes the interceptor before the engine is installed
    (scripts/install_policy_host.sh): nothing answers it until then."""
    assert world.run(engine_version=lambda: installed)["created"]


def test_the_installed_engine_is_asked_its_version(tmp_path):
    assert pi.installed_engine_version(tmp_path / "absent") is None
    binary = tmp_path / "launchpad-policy-engine"
    binary.write_text("#!/bin/sh\n[ \"$1\" = version ] && "
                      "echo '{\"engine\":\"0.2.0\",\"dogwood_language\":\"1.1.0\"}'\n")
    binary.chmod(0o755)
    assert pi.installed_engine_version(binary) == (0, 2, 0)
    # an engine that is there and does not say what it is: not "none", and not published over
    for body in ("exit 1", "echo not-json", "echo '{\"engine\":\"next\"}'", "echo '{}'"):
        binary.write_text(f"#!/bin/sh\n{body}\n")
        with pytest.raises(RuntimeError, match="does not say its version"):
            pi.installed_engine_version(binary)


def test_the_floor_is_the_engine_this_tree_builds_and_the_wire_level_is_its_own():
    """One number each, written in two languages: the first engine version that speaks the
    wire level, and the wire level a request that holds the marker asks for."""
    import re

    from app.policy.interceptor import core

    engine = Path(__file__).resolve().parents[3] / "policy-engine" / "crates"
    cargo = (engine / "lp-policy-engine" / "Cargo.toml").read_text(encoding="utf-8")
    built = tuple(int(n) for n in re.search(r'^version = "(\d+)\.(\d+)\.(\d+)"$', cargo,
                                            re.M).groups())
    assert pi.MIN_ENGINE_VERSION <= built, "this tree's interceptor refuses this tree's engine"
    assert pi.MIN_ENGINE_VERSION == (0, 3, 0)   # the first engine that speaks wire level 2
    wire = (engine / "lp-dogwood" / "src" / "wire.rs").read_text(encoding="utf-8")
    assert f"pub const WIRE: u32 = {core.WIRE_UNCARRIED};" in wire


@pytest.mark.parametrize("missing", [{"subnet_ids": []}, {"security_group_id": ""}])
def test_without_a_network_nothing_is_called(world, missing):
    with pytest.raises(RuntimeError, match="policy_interceptor_subnet_ids"):
        world.run(**missing)
    assert world.lam.calls == [] and world.iam.roles == {}


def test_package_holds_the_entry_the_package_and_the_lock(tmp_path):
    def runner(cmd, **_kw):
        if cmd[0] == "uv":
            Path(cmd[cmd.index("-o") + 1]).write_text(
                "cryptography==1.0 --hash=sha256:00\n", encoding="utf-8")
        else:
            target = Path(cmd[cmd.index("-t") + 1])
            (target / "cryptography").mkdir(parents=True, exist_ok=True)
            (target / "cryptography" / "__init__.py").write_text("", encoding="utf-8")
            assert cmd[cmd.index("--python-version") + 1] == "3.12"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    data = pi.build_package(tmp_path / "b", runner=runner)
    zf = zipfile.ZipFile(__import__("io").BytesIO(data))
    names = set(zf.namelist())
    assert {"main.py", "interceptor/handler.py", "interceptor/core.py", "interceptor/codec.py",
            "interceptor/bundle.py", "interceptor/engine_client.py", "requirements.lock",
            "cryptography/__init__.py"} <= names
    assert not any("__pycache__" in n for n in names)
    assert zf.read("main.py").decode().startswith("from interceptor.handler import handler")


def _fake_install(cmd, **_kw):
    if cmd[0] == "uv":
        Path(cmd[cmd.index("-o") + 1]).write_text(
            "cryptography==1.0 --hash=sha256:00\n", encoding="utf-8")
    else:
        target = Path(cmd[cmd.index("-t") + 1])
        (target / "cryptography").mkdir(parents=True, exist_ok=True)
        (target / "cryptography" / "__init__.py").write_text("", encoding="utf-8")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.mark.parametrize("umask, refused",
                         [(0o077, True), (0o027, True), (0o022, False), (0o002, False)])
def test_a_package_the_function_could_not_read_is_refused_not_published(tmp_path, umask, refused):
    """The zip records each file's mode: a package built under umask 077 deploys, and fails
    at its first import."""
    import os

    before = os.umask(umask)
    try:
        if refused:
            with pytest.raises(RuntimeError, match="umask such as 077.*Nothing was published"):
                pi.build_package(tmp_path / "b", runner=_fake_install)
            return
        data = pi.build_package(tmp_path / "b", runner=_fake_install)
    finally:
        os.umask(before)
    entries = zipfile.ZipFile(__import__("io").BytesIO(data)).infolist()
    modes = {info.filename: (info.external_attr >> 16) & 0o777 for info in entries}
    assert modes and all(mode & 0o444 == 0o444 for mode in modes.values()), modes


def test_the_zipped_entry_resolves_the_handler(tmp_path, monkeypatch):
    """The packaged layout imports: ``main.handler`` → ``interceptor.handler.handler``."""
    pkg = tmp_path / "pkg"
    (pkg / "interceptor").mkdir(parents=True)
    for path in pi.PACKAGE_DIR.glob("*.py"):
        (pkg / "interceptor" / path.name).write_bytes(path.read_bytes())
    (pkg / "main.py").write_text(pi.ENTRY, encoding="utf-8")
    monkeypatch.syspath_prepend(str(pkg))
    import importlib
    import sys

    try:
        main = importlib.import_module("main")
        assert callable(main.handler)
        assert main.handler.__module__ == "interceptor.handler"
    finally:
        for name in [n for n in sys.modules if n == "main" or n.split(".")[0] == "interceptor"]:
            sys.modules.pop(name)


SUBNETS = ["subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
GROUP = "sg-0cccccccccccccccc"


def test_the_network_is_what_the_settings_name():
    """Two private subnets and one security group, by id, as the host stack reports them
    (outputs PolicySubnetIds / PolicyInterceptorSecurityGroupId). The subnets may be the
    operator's own: they carry no tag of ours, and nothing here asks EC2 for one."""
    settings = SimpleNamespace(policy_interceptor_subnet_ids=list(SUBNETS),
                               policy_interceptor_security_group_id=GROUP)
    assert pi.configured_network(settings) == (SUBNETS, GROUP)
    # a fresh environment has neither, and says so in its settings' own defaults
    from app.core.config import Settings

    fields = Settings.model_fields
    assert fields["policy_interceptor_subnet_ids"].default_factory() == []
    assert fields["policy_interceptor_security_group_id"].default == ""


@pytest.mark.parametrize(("subnets", "group", "named"), [
    ([], "", "policy_interceptor_subnet_ids and policy_interceptor_security_group_id"),
    ([], GROUP, "policy_interceptor_subnet_ids"),
    (SUBNETS, "", "policy_interceptor_security_group_id"),
    (SUBNETS[:1], GROUP, "policy_interceptor_subnet_ids"),
    ([*SUBNETS, "subnet-0dddddddddddddddd"], GROUP, "policy_interceptor_subnet_ids"),
])
def test_a_network_the_settings_do_not_name_whole_is_none_and_says_what_is_missing(
        subnets, group, named):
    settings = SimpleNamespace(policy_interceptor_subnet_ids=subnets,
                               policy_interceptor_security_group_id=group)
    with pytest.raises(RuntimeError) as refused:
        pi.configured_network(settings)
    text = str(refused.value)
    assert f"missing: {named}." in text
    # ... and where the values come from, and what writes them on a host
    assert "PolicySubnetIds" in text and "PolicyInterceptorSecurityGroupId" in text
    assert "scripts/host_interceptor_network.py" in text


def test_nothing_looks_the_interceptors_network_up_by_tag():
    """The back end and the operator scripts hold no lookup by Name tag for it: neither a
    subnet's name nor the group's."""
    root = Path(pi.__file__).resolve().parents[3]
    sources = [*(root / "backend" / "app").rglob("*.py"), *(root / "scripts").glob("*.py"),
               *(root / "scripts").glob("*.sh"), *(root / "infra" / "ec2").glob("*.sh")]
    assert len(sources) > 300
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for name in ("launchpad-cn-policy-a", "launchpad-cn-policy-b",
                     "launchpad-cn-policy-interceptor"):
            assert name not in text, (path, name)
    stage = Path(pi.__file__).read_text(encoding="utf-8")
    assert "tag:Name" not in stage and "describe_subnets" not in stage


def test_stage_without_the_network_degrades_with_a_reason(monkeypatch, tmp_path):
    from app.services import bootstrap

    def no_client(name):
        raise AssertionError(f"the stage asked for a {name} client without a network")

    # the settings of the suite name no network: the stage stops before any client
    with pytest.raises(RuntimeError, match="missing: policy_interceptor_subnet_ids and "):
        pi.run_stage(SimpleNamespace(client=no_client),
                     {"artifacts_bucket": BUCKET, "gateway_id": GW},
                     gateway_role_arn="arn:aws-cn:iam::1:role/g", build_dir=tmp_path)
    monkeypatch.setattr(pi, "run_stage", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("no network")))
    out = bootstrap._policy_interceptor_stage(lambda _n, fn: fn(), {"resources": {}},
                                              "cn-northwest-1", "123456789012", "arn:r/g")
    assert out == {"policy_interceptor_unavailable_reason": "RuntimeError: no network"}


def test_bootstrap_runs_the_stage_only_with_the_kill_switch_on():
    import inspect

    from app.services import bootstrap

    source = inspect.getsource(bootstrap)
    assert "if get_settings().policy_gateway_interceptor and outputs.get(\"GatewayRoleArn\")" \
        in source
    from app.core.config import Settings

    assert Settings.model_fields["policy_gateway_interceptor"].default is False


def test_the_log_group_is_created_with_the_platform_retention(world):
    """Lambda would otherwise create /aws/lambda/<fn> on first write, unbounded."""
    out = world.run()
    name = f"/aws/lambda/{pi.function_name()}"
    assert out["policy_interceptor_log_group"] == name
    assert world.logs.groups == {name: 30}
    world.run()  # exists: kept, retention re-applied
    assert world.logs.groups == {name: 30}


def test_eni_actions_are_denied_to_the_functions_own_code(world):
    """The ENI actions must be on "*" (Lambda's VPC guide); a Deny keyed on
    lambda:SourceFunctionArn keeps the function's code from calling them."""
    world.run()
    statements = {s["Sid"]: s for s in world.iam.policies[(pi.role_name(), pi.ROLE_POLICY)][
        "Statement"]}
    allow, deny = statements["VpcNetworkInterfaces"], statements["VpcNetworkInterfacesNotFromCode"]
    assert allow["Action"] == deny["Action"] and deny["Effect"] == "Deny"
    assert deny["Condition"] == {"ArnEquals": {"lambda:SourceFunctionArn": (
        f"arn:aws-cn:lambda:cn-northwest-1:123456789012:function:{pi.function_name()}")}}


def test_a_re_pointed_gateway_updates_the_configuration_only(world):
    """Same sources, another gateway: the digest is equal, so the
    code stays, but the configuration drift is applied."""
    world.run()
    out = world.run(gateway_id="launchpad-gw-t1-other")
    assert out["updated"] and world.lam.calls == ["create", "update_config"]
    fn = world.lam.functions[pi.function_name()]
    assert fn["Environment"]["Variables"]["LAUNCHPAD_POLICY_GATEWAY_ID"] == "launchpad-gw-t1-other"
    assert not world.run(gateway_id="launchpad-gw-t1-other")["updated"]


def test_config_drift_ignores_the_service_added_vpc_id():
    wanted = {"Role": "r", "Handler": "h", "Runtime": "p", "Timeout": 5, "MemorySize": 512,
              "Environment": {"Variables": {"A": "1"}},
              "VpcConfig": {"SubnetIds": ["a", "b"], "SecurityGroupIds": ["g"]}}
    current = {**wanted, "VpcConfig": {"SubnetIds": ["b", "a"], "SecurityGroupIds": ["g"],
                                       "VpcId": "vpc-1"}}
    assert pi.config_drift(current, wanted) == []
    assert pi.config_drift({**current, "Timeout": 30}, wanted) == ["Timeout"]


def test_the_stage_provisions_for_this_environments_gateway_and_its_role(monkeypatch, tmp_path):
    seen = {}
    from app.core.config import get_settings

    monkeypatch.setenv("LAUNCHPAD_POLICY_INTERCEPTOR_SUBNET_IDS", json.dumps(SUBNETS))
    monkeypatch.setenv("LAUNCHPAD_POLICY_INTERCEPTOR_SECURITY_GROUP_ID", GROUP)
    get_settings.cache_clear()
    monkeypatch.setattr(pi, "ensure_interceptor", lambda **kw: seen.update(kw) or {})
    ctx = SimpleNamespace(client=lambda _n: None)
    try:
        pi.run_stage(ctx, {"artifacts_bucket": BUCKET, "gateway_id": "launchpad-gw-t1-x"},
                     gateway_role_arn="arn:aws-cn:iam::1:role/launchpad-gateway-role-t1",
                     build_dir=tmp_path)
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert seen["gateway_id"] == "launchpad-gw-t1-x"
    assert seen["gateway_role_name"] == "launchpad-gateway-role-t1"
    # the function goes where the settings say: read from them, in the order written
    assert seen["subnet_ids"] == SUBNETS and seen["security_group_id"] == GROUP


@pytest.mark.parametrize(("state", "want", "never"), [
    (True, f"attached to {GW}", "NOT attached"),
    (False, "NOT attached (attach with", "attached to"),
    (None, f"attach state of {GW} unknown", "NOT attached"),
])
def test_the_stage_log_reports_the_gateways_recorded_attach_state(world, state, want, never):
    """An update of an attached function does not say "NOT attached": the line reports the
    attach state the ledger records, or that it is unknown."""
    lines: list[str] = []
    seen: list[str] = []
    world.run(log=lines.append, attached=lambda gw: seen.append(gw) or state)
    assert seen == [GW]
    assert len(lines) == 1 and want in lines[0] and never not in lines[0]


def test_the_default_attach_reader_follows_the_ledger_and_degrades_to_unknown(monkeypatch):
    from app.core.db import SessionLocal
    from app.services import policy_gateway_state

    gw = "launchpad-gw-ledger"
    assert pi.ledger_attached(gw) is False  # no row: not attached
    with SessionLocal() as db:
        policy_gateway_state.record_attach(db, gw, "arn:aws-cn:lambda:cn-northwest-1:1:function:f")
    assert pi.ledger_attached(gw) is True
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, gw)
    assert pi.ledger_attached(gw) is False

    def broken(*_a, **_k):
        raise RuntimeError("ledger unreadable")

    monkeypatch.setattr(policy_gateway_state, "gateway_interceptor_attached", broken)
    assert pi.ledger_attached(gw) is None
