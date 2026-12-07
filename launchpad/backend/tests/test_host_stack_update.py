"""scripts/host_stack_update.py: an in-place update is read as a change set first, and one
that would replace the instance is never executed. Every AWS client is a stub."""
import hashlib
import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from tests.test_cn_distribution import LATEST_AMI, REPO, HostStateWorld, config, module

HOST, NLB = "host-stack-id", "nlb-stack-id"
ACCOUNT = "123456789012"
ROLE = "launchpad-cn-ops-lab-InstanceRole"


@pytest.fixture
def update():
    return module(REPO / "scripts/host_stack_update.py")


def change(logical, action="Modify", replacement="False", kind="AWS::EC2::SecurityGroup",
           names=()):
    return {"ResourceChange": {
        "LogicalResourceId": logical, "Action": action, "Replacement": replacement,
        "ResourceType": kind, "Details": [{"Target": {"Name": name}} for name in names],
    }}


class Stacks:
    def __init__(self, cfg):
        self.world = HostStateWorld()
        self.world.protected_instances.add("i-host")
        host_params = {
            "EnvName": cfg["environment"], "AmiId": LATEST_AMI, "AllowedCidr": "192.0.2.1/32",
            "DataVolumeId": self.world.outputs["DataVolumeId"], "InstanceType": "m7g.large",
            "IdentityProviderCidr": "192.0.2.2/32",
        }
        nlb_params = {"AccessMode": "OpenToInternet", "AllowedCidrs": "",
                      "InstanceId": "i-host", "IdentityProviderCidr": "192.0.2.2/32"}
        self.stacks = {
            HOST: self._stack("launchpad-cn-ec2-lab", host_params),
            NLB: self._stack("launchpad-cn-console-nlb-lab", nlb_params),
        }
        self.instance = "i-host"
        self.changes = [change("ConsoleSecurityGroup")]
        self.status, self.reason = "CREATE_COMPLETE", ""
        self.calls, self.requests = [], []
        #: the states an executed change set takes the stack through, as the script's
        #: polls see them; the last one is where it stays
        self.outcome = ["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE"]
        #: (logical id, type, status, reason) rows CloudFormation reports for the update
        self.failed: list[tuple] = []
        self.progress: dict[str, list[str]] = {}
        self.token = None
        self.declared = None
        self.template_body = None
        self.resources = {"Instance": "i-host", "InstanceRole": ROLE}
        #: what the instance is, as EC2 says
        self.root_device, self.instance_state = "ebs", "running"
        #: inline role policies: (role, name) → document; `makes` is what the stack's own
        #: AWS::IAM::Policy resources create when the change set is executed
        self.policies: dict[tuple, dict] = {}
        self.makes: dict[tuple, dict] = {}

    @staticmethod
    def _stack(name, params):
        return {"StackName": name, "StackStatus": "UPDATE_COMPLETE",
                "StackId": f"arn:aws-cn:cloudformation:cn-northwest-1:{ACCOUNT}:stack/{name}/0a1b",
                "EnableTerminationProtection": True,
                "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()]}

    # ── cloudformation ──
    def describe_stacks(self, StackName):
        steps = self.progress.get(StackName)
        if steps:
            self.stacks[StackName]["StackStatus"] = steps.pop(0) if len(steps) > 1 else steps[0]
        return {"Stacks": [self.stacks[StackName]]}

    def describe_stack_events(self, StackName, NextToken=None):
        """Newest first, two pages: this update's rows, then an earlier update's."""
        stack = self.stacks[StackName]
        if NextToken:
            return {"StackEvents": [self._event(stack, "an-earlier-update", stack["StackName"],
                                                "AWS::CloudFormation::Stack", "UPDATE_COMPLETE")]}
        rows = []
        if len(self.progress.get(StackName) or []) == 1:  # the update is over
            rows.append(self._event(stack, self.token, stack["StackName"],
                                    "AWS::CloudFormation::Stack", stack["StackStatus"]))
        rows += [self._event(stack, self.token, *row) for row in reversed(self.failed)]
        rows.append(self._event(stack, self.token, stack["StackName"],
                                "AWS::CloudFormation::Stack", "UPDATE_IN_PROGRESS"))
        return {"StackEvents": rows, "NextToken": "older"}

    @staticmethod
    def _event(stack, token, logical, kind, status, reason=None):
        row = {"StackId": stack["StackId"], "ClientRequestToken": token,
               "LogicalResourceId": logical, "ResourceType": kind, "ResourceStatus": status,
               "PhysicalResourceId": stack["StackId"] if logical == stack["StackName"] else "x"}
        return row | ({"ResourceStatusReason": reason} if reason else {})

    def list_stack_resources(self, StackName, NextToken=None):
        rows = [{"LogicalResourceId": k, "PhysicalResourceId": v}
                for k, v in self.resources.items()]
        if NextToken:
            return {"StackResourceSummaries": rows[1:]}
        return {"StackResourceSummaries": rows[:1], "NextToken": "more"}

    def get_template(self, StackName, TemplateStage):
        assert TemplateStage == "Original"
        self.calls.append("get-template")
        return {"TemplateBody": self.template_body}

    def describe_stack_resource(self, StackName, LogicalResourceId):
        assert (StackName, LogicalResourceId) == (HOST, "Instance")
        return {"StackResourceDetail": {"PhysicalResourceId": self.instance}}

    def create_change_set(self, **kwargs):
        self.calls.append("create")
        self.requests.append(kwargs)

    def describe_change_set(self, StackName, ChangeSetName, NextToken=None):
        assert ChangeSetName == self.requests[-1]["ChangeSetName"]
        if NextToken:
            return {"Status": self.status, "Changes": self.changes[1:]}
        page = {"Status": self.status, "StatusReason": self.reason, "Changes": self.changes[:1]}
        if len(self.changes) > 1:
            page["NextToken"] = "more"
        return page

    def execute_change_set(self, StackName, ChangeSetName, ClientRequestToken):
        self.calls.append("execute")
        self.token = ClientRequestToken
        stack = self.stacks[StackName]
        # as CloudFormation does: an inline policy the role already has is not taken
        # over — creating it fails and the whole update is rolled back
        taken = [key for key in self.makes if key in self.policies]
        if taken:
            self.failed = [("IdentityApplicationsInvoke", "AWS::IAM::Policy", "CREATE_FAILED",
                            f"The policy {taken[0][1]} already exists on the role {taken[0][0]}.")]
            self.progress[StackName] = ["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS",
                                        "UPDATE_ROLLBACK_COMPLETE"]
            return
        self.progress[StackName] = list(self.outcome)
        if self.outcome[-1] != "UPDATE_COMPLETE":
            return
        self.policies.update(self.makes)
        values = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
        for sent in self.requests[-1]["Parameters"]:
            if "ParameterValue" in sent:
                values[sent["ParameterKey"]] = sent["ParameterValue"]
        stack["Parameters"] = [{"ParameterKey": k, "ParameterValue": v} for k, v in values.items()]

    def delete_change_set(self, StackName, ChangeSetName):
        self.calls.append("delete")

    def update_termination_protection(self, StackName, EnableTerminationProtection):
        self.calls.append("protect-stack")
        self.stacks[StackName]["EnableTerminationProtection"] = True

    def get_template_summary(self, **_):
        if self.declared is not None:
            return {"Parameters": self.declared}
        return {"Parameters": [{"ParameterKey": "AccessMode", "DefaultValue": "OpenToInternet"},
                               {"ParameterKey": "AllowedCidrs", "DefaultValue": ""},
                               {"ParameterKey": "InstanceId"},
                               {"ParameterKey": "IdentityProviderCidr", "DefaultValue": ""},
                               {"ParameterKey": "NewWithDefault", "DefaultValue": "x"}]}

    @property
    def ec2(self):
        def describe_instances(InstanceIds):
            assert InstanceIds == [self.instance]
            return {"Reservations": [{"Instances": [{
                "InstanceId": self.instance, "RootDeviceType": self.root_device,
                "State": {"Name": self.instance_state}}]}]}

        return SimpleNamespace(
            describe_instance_attribute=self.world.describe_instance_attribute,
            modify_instance_attribute=self.world.modify_instance_attribute,
            describe_instances=describe_instances,
            describe_volumes=self.world.describe_volumes,
        )

    # ── iam ──
    def get_role_policy(self, RoleName, PolicyName):
        if (RoleName, PolicyName) not in self.policies:
            raise ClientError({"Error": {"Code": "NoSuchEntity", "Message": "no"}},
                              "GetRolePolicy")
        return {"RoleName": RoleName, "PolicyName": PolicyName,
                "PolicyDocument": self.policies[(RoleName, PolicyName)]}

    def delete_role_policy(self, RoleName, PolicyName):
        self.calls.append(f"delete-role-policy {PolicyName}")
        del self.policies[(RoleName, PolicyName)]

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.calls.append(f"put-role-policy {PolicyName}")
        self.policies[(RoleName, PolicyName)] = json.loads(PolicyDocument)


@pytest.fixture
def env(tmp_path, update):
    path, cfg = config(tmp_path)
    read = update.deploy_cn.read_config(path)
    signature = hashlib.sha256(json.dumps(read, sort_keys=True).encode()).hexdigest()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "config_sha256": signature, "stack_id": HOST, "nlb_stack_id": NLB,
        "status": "platform_ready",
    }))
    stacks = Stacks(cfg)

    def run(operation, stack, *flags):
        args = update.argparse.Namespace(
            operation=operation, config=path, state=state, stack=stack, set=[],
            current_template=False, allow_instance_change=False, allow_replace=[],
            template_file=None, replace_role_policy=[],
        )
        flags = list(flags)
        while flags:
            flag = flags.pop(0)
            if flag == "--set":
                args.set.append(flags.pop(0))
            elif flag == "--allow-replace":
                args.allow_replace.append(flags.pop(0))
            elif flag == "--replace-role-policy":
                args.replace_role_policy.append(flags.pop(0))
            elif flag == "--template-file":
                args.template_file = flags.pop(0)
            else:
                setattr(args, flag.lstrip("-").replace("-", "_"), True)
        return update.run(args, stacks, stacks.ec2, SimpleNamespace(
            upload_file=lambda path, bucket, key, **_: uploads.append((path, bucket, key))),
            stacks)

    uploads: list[tuple] = []
    return SimpleNamespace(run=run, stacks=stacks, state=lambda: json.loads(state.read_text()),
                           state_path=state, update=update, uploads=uploads)


@pytest.fixture(autouse=True)
def no_waiting(update, monkeypatch):
    """The script's own waiting runs; only the clock is not waited for. A wait that never
    ends fails here instead of spinning."""
    naps = []

    def sleep(_):
        naps.append(1)
        assert len(naps) < 200, "the script is still waiting after 200 polls"

    monkeypatch.setattr(update.time, "sleep", sleep)
    return naps


def test_an_allowed_cidr_change_keeps_every_other_parameter_and_the_instance(env, capsys):
    assert env.run("plan", "host", "--set", "AllowedCidr=198.51.100.0/24") == 0
    # a plan reads the change set and removes it; nothing is executed
    assert env.stacks.calls == ["create", "delete"]
    request = env.stacks.requests[-1]
    assert request["ChangeSetType"] == "UPDATE" and request["UsePreviousTemplate"] is True
    sent = {p["ParameterKey"]: p for p in request["Parameters"]}
    assert sent["AllowedCidr"] == {"ParameterKey": "AllowedCidr",
                                   "ParameterValue": "198.51.100.0/24"}
    # the image, the data volume and everything else: the previous value, never re-resolved
    for key in ("AmiId", "DataVolumeId", "EnvName", "InstanceType"):
        assert sent[key] == {"ParameterKey": key, "UsePreviousValue": True}
    assert "none replaces the instance" in capsys.readouterr().out
    env.stacks.calls.clear()
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24") == 0
    assert env.stacks.calls == ["create", "execute"]
    state = env.state()
    assert state["stack_updates"][-1]["set"] == {"AllowedCidr": "198.51.100.0/24"}
    assert state["stack_updates"][-1]["status"] == "complete"
    assert state["termination_protection"] == {"stack": True, "instance": "i-host"}


@pytest.mark.parametrize(("changes", "message"), [
    ([change("Instance", replacement="True", kind="AWS::EC2::Instance", names=["ImageId"])],
     "would REPLACE the instance"),
    ([change("Instance", replacement="Conditional", kind="AWS::EC2::Instance")],
     "would REPLACE the instance"),
    ([change("Instance", action="Remove", kind="AWS::EC2::Instance")],
     "would REPLACE the instance"),
    # the replacement hides on a later page of the change set
    ([change("ConsoleSecurityGroup"), change("InstanceRole", kind="AWS::IAM::Role"),
      change("Instance", replacement="True", kind="AWS::EC2::Instance")],
     "would REPLACE the instance"),
])
def test_an_update_that_would_replace_the_instance_is_never_executed(env, capsys, changes, message):
    env.stacks.changes = changes
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        # even with every permission flag an operator could pass
        code = env.run(operation, "host", "--set", "AllowedCidr=198.51.100.0/24",
                       "--allow-instance-change", "--allow-replace", "Instance")
        assert code == 1
        assert env.stacks.calls == ["create", "delete"]
        assert message in capsys.readouterr().err
    assert "stack_updates" not in env.state()


def test_a_stop_start_of_the_instance_needs_to_be_said(env, capsys):
    env.stacks.changes = [change("Instance", kind="AWS::EC2::Instance", names=["InstanceType"])]
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24") == 1
    assert "modified in place (InstanceType)" in capsys.readouterr().err
    assert env.stacks.calls == ["create", "delete"]
    env.stacks.calls.clear()
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24",
                   "--allow-instance-change") == 0
    assert env.stacks.calls == ["create", "execute"]


def test_replacing_or_removing_another_resource_is_allowed_by_name_only(env, capsys):
    env.stacks.changes = [change("ElasticIp", replacement="True", kind="AWS::EC2::EIP"),
                          change("IdentityProviderIngress", action="Remove")]
    assert env.run("apply", "host", "--set", "IdentityProviderCidr=") == 1
    err = capsys.readouterr().err
    assert "ElasticIp (AWS::EC2::EIP) would be replaced" in err
    assert "IdentityProviderIngress (AWS::EC2::SecurityGroup) would be removed" in err
    assert env.run("apply", "host", "--set", "IdentityProviderCidr=",
                   "--allow-replace", "IdentityProviderIngress") == 1
    assert env.run("apply", "host", "--set", "IdentityProviderCidr=", "--allow-replace",
                   "IdentityProviderIngress", "--allow-replace", "ElasticIp") == 0


# ─── a host stack that owns its address (its HostEipAllocationId is empty) ──────────
# The template it is on may have the switch AllocateElasticIp and its own ElasticIp; this one
# has neither the switch nor, for a new stack, the resource: the address is handed in.

ADDRESS = {"HostEipAllocationId": "eipalloc-0fedcba9876543210", "HostIpAddress": "203.0.113.30"}


def _host_template():
    from tests.consistency.iam_policy_eval import load_template

    return load_template(REPO / "infra/ec2/launchpad-cn-ec2.yaml")


def _present(template, **parameters):
    """The address resources and outputs a stack with these parameters has."""
    from tests.consistency.iam_policy_eval import condition_value, template_scope

    scope = template_scope(template, region="cn-northwest-1", account="111122223333",
                           partition="aws-cn", parameters=parameters)
    names = ("ElasticIp", "ElasticIpAssociation", "HostAddressAssociation")
    resources = {
        name for name in names
        if condition_value(template["Resources"][name]["Condition"], scope)
    }
    output = template["Outputs"]["ElasticIpAllocationId"]
    return resources, condition_value(output["Condition"], scope), scope


def test_this_releases_template_leaves_such_a_host_its_address(update):
    """An in-place update to the current template names no address parameter: the two new
    ones take their empty defaults, the switch this template lacks is dropped, and with
    those values the template has exactly the two address resources the stack already has."""
    template = _host_template()
    declared = [
        {"ParameterKey": name, **({"DefaultValue": spec["Default"]} if "Default" in spec else {})}
        for name, spec in template["Parameters"].items()
    ]
    current = {name: "x" for name, spec in template["Parameters"].items()
               if name not in ADDRESS} | {"AllocateElasticIp": "true"}
    sent = update.change_set_parameters(current, {}, declared)
    assert all(p == {"ParameterKey": p["ParameterKey"], "UsePreviousValue": True} for p in sent)
    assert {p["ParameterKey"] for p in sent} == set(current) - {"AllocateElasticIp"}
    resources, owns_output, _ = _present(template)
    assert resources == {"ElasticIp", "ElasticIpAssociation"} and owns_output


def test_a_stack_handed_its_address_has_the_one_association_and_reports_that_address():
    from tests.consistency.iam_policy_eval import render

    template = _host_template()
    resources, owns_output, scope = _present(template, **ADDRESS)
    assert resources == {"HostAddressAssociation"} and not owns_output
    outputs = template["Outputs"]
    assert render(outputs["PublicIp"]["Value"], scope) == ADDRESS["HostIpAddress"]
    url = f"https://{ADDRESS['HostIpAddress']}:8443"
    assert render(outputs["ConsoleUrl"]["Value"], scope) == url
    association = template["Resources"]["HostAddressAssociation"]["Properties"]
    assert render(association["AllocationId"], scope) == ADDRESS["HostEipAllocationId"]


def test_moving_such_a_host_onto_an_address_handed_in_names_what_it_gives_up(env, capsys):
    """The one way for a host stack that owns its address onto one handed in, without a new
    host: the change set removes the stack's
    own Elastic IP (released for good) and its association, so each is allowed by name."""
    stack = env.stacks.stacks[HOST]
    stack["Parameters"] += [{"ParameterKey": key, "ParameterValue": ""} for key in ADDRESS]
    env.stacks.changes = [
        change("ElasticIp", action="Remove", kind="AWS::EC2::EIP"),
        change("ElasticIpAssociation", action="Remove", kind="AWS::EC2::EIPAssociation"),
        change("HostAddressAssociation", action="Add", kind="AWS::EC2::EIPAssociation"),
    ]
    move = [flag for key, value in ADDRESS.items() for flag in ("--set", f"{key}={value}")]
    assert env.run("apply", "host", *move) == 1
    err = capsys.readouterr().err
    assert "ElasticIp (AWS::EC2::EIP) would be removed" in err
    assert "ElasticIpAssociation (AWS::EC2::EIPAssociation) would be removed" in err
    assert env.run("apply", "host", *move, "--allow-replace", "ElasticIp") == 1
    assert env.stacks.calls.count("execute") == 0
    assert env.run("apply", "host", *move, "--allow-replace", "ElasticIp",
                   "--allow-replace", "ElasticIpAssociation") == 0
    values = {p["ParameterKey"]: p["ParameterValue"] for p in stack["Parameters"]}
    assert {key: values[key] for key in ADDRESS} == ADDRESS
    sent = {p["ParameterKey"]: p for p in env.stacks.requests[-1]["Parameters"]}
    assert all(sent[key].get("UsePreviousValue") for key in sent if key not in ADDRESS)


def test_an_update_never_takes_such_a_hosts_address_away_unasked(env, capsys):
    # what a template without the stack's own address does to a host stack that owns its address
    env.stacks.changes = [change("ElasticIp", action="Remove", kind="AWS::EC2::EIP"),
                          change("ElasticIpAssociation", action="Remove",
                                 kind="AWS::EC2::EIPAssociation")]
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24") == 1
    assert env.stacks.calls.count("execute") == 0
    assert "would be removed" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["AmiId", "DataVolumeId", "EnvName", "GitCommit", "CodeBucket",
                                 "InstanceType", "ConsolePort"])
def test_the_image_the_data_and_the_identity_are_not_settable(env, key):
    with pytest.raises(env.update.Refused, match="is not changed in place"):
        env.run("apply", "host", "--set", f"{key}=x")
    assert env.stacks.calls == []


def test_an_instance_that_changed_anyway_is_an_error_not_a_success(env):
    original = env.stacks.execute_change_set

    def execute(**kwargs):
        original(**kwargs)
        env.stacks.instance = "i-other"

    env.stacks.execute_change_set = execute
    with pytest.raises(RuntimeError, match="instance changed from i-host to i-other"):
        env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24")


def test_protection_dropped_by_an_update_is_turned_back_on(env):
    env.stacks.stacks[HOST]["EnableTerminationProtection"] = False
    env.stacks.world.protected_instances.clear()
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24") == 0
    assert env.stacks.calls == ["create", "execute", "protect-stack"]
    assert env.stacks.world.writes == ["protect-instance i-host"]


def test_no_changes_is_not_an_update(env, capsys):
    env.stacks.status = "FAILED"
    env.stacks.reason = "The submitted information didn't contain changes."
    assert env.run("apply", "host", "--set", "AllowedCidr=192.0.2.1/32") == 0
    assert env.stacks.calls == ["create", "delete"]
    assert "no changes" in capsys.readouterr().out
    env.stacks.reason = "Parameter validation failed"
    with pytest.raises(env.update.Refused, match="could not make the change set"):
        env.run("apply", "host", "--set", "AllowedCidr=nonsense")
    assert env.stacks.calls[-1] == "delete"


# ─── a change set without one resource change ───────────────────────────────
#
# CloudFormation does not always fail a change set that changes no resource: it also
# answers a complete, executable one with no rows — for a template that differs from the
# stack's in text alone (a description), and that is then all an execution replaces.


def _as_cloudformation_gives_it_back(text: str) -> str:
    return "".join(c if ord(c) < 128 else "?" for c in text)


def test_an_empty_change_set_for_the_stacks_own_values_is_no_change(env, capsys):
    """Nothing was named that the stack does not already have: said, deleted, not executed."""
    env.stacks.changes = []
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "host", "--set", "AllowedCidr=192.0.2.1/32") == 0
        assert env.stacks.calls == ["create", "delete"]
        assert "no changes — the stack already is what was asked for" in capsys.readouterr().out
    assert "stack_updates" not in env.state()


def test_an_empty_change_set_for_the_stacks_own_template_is_no_change(env, capsys):
    """The template is compared with the one the stack gives back — in which every
    character outside ASCII reads `?` — and the parameters with the stack's."""
    _takes_this_template(env)
    env.stacks.changes = []
    ours = env.update.TEMPLATES["host"].read_text(encoding="utf-8")
    assert _as_cloudformation_gives_it_back(ours) != ours        # the case is a real one
    for kept in (ours, _as_cloudformation_gives_it_back(ours)):
        env.stacks.template_body = kept
        for operation in ("plan", "apply"):
            env.stacks.calls.clear()
            assert env.run(operation, "host", "--current-template") == 0
            assert env.stacks.calls == ["create", "get-template", "delete"]
            printed = capsys.readouterr().out
            assert "no changes — the stack already is what was asked for" in printed
            assert "0 resource changes" not in printed
    assert "stack_updates" not in env.state()


def test_a_template_that_differs_in_text_alone_is_said_and_executed(env, capsys):
    """Descriptions changed, no resource did: the change set is empty and still worth
    executing — the stack then carries the template of the release it is on."""
    _takes_this_template(env)
    env.stacks.changes = []
    ours = env.update.TEMPLATES["host"].read_text(encoding="utf-8")
    env.stacks.template_body = _as_cloudformation_gives_it_back(ours).replace(
        "ConstraintDescription: a specific CIDR block", "ConstraintDescription: one CIDR block")
    assert env.stacks.template_body != _as_cloudformation_gives_it_back(ours)
    assert env.run("plan", "host", "--current-template") == 0
    assert env.stacks.calls == ["create", "get-template", "delete"]
    printed = capsys.readouterr().out
    assert ("launchpad-cn-ec2-lab: 0 resource changes — the update replaces only the "
            "template text kept on the stack") in printed
    assert "`apply` executes it" in printed
    assert "no changes" not in printed and "change(s)" not in printed
    assert "stack_updates" not in env.state()

    env.stacks.calls.clear()
    assert env.run("apply", "host", "--current-template") == 0
    assert env.stacks.calls == ["create", "get-template", "execute"]
    printed = capsys.readouterr().out
    assert "0 resource changes — the update replaces only the template text" in printed
    assert "updated; instance i-host unchanged" in printed
    attempt = env.state()["stack_updates"][-1]
    assert (attempt["changes"], attempt["status"], attempt["template"]) == (
        [], "complete", "current")


def test_a_parameter_value_no_resource_reads_is_said_and_executed(env, capsys):
    """The same with the stack's own template: a new value, and no resource change."""
    env.stacks.changes = []
    assert env.run("plan", "host", "--set", "AllowedCidr=198.51.100.0/24") == 0
    assert env.stacks.calls == ["create", "delete"]
    printed = capsys.readouterr().out
    assert ("0 resource changes — the update replaces only the value of AllowedCidr"
            in printed)
    env.stacks.calls.clear()
    assert env.run("apply", "host", "--set", "AllowedCidr=198.51.100.0/24") == 0
    assert env.stacks.calls == ["create", "execute"]
    values = {p["ParameterKey"]: p["ParameterValue"]
              for p in env.stacks.stacks[HOST]["Parameters"]}
    assert values["AllowedCidr"] == "198.51.100.0/24"


def test_an_empty_change_set_is_never_read_as_a_refusal(env, capsys):
    """No row, so nothing to refuse: not a replacement, whatever the stack."""
    env.stacks.changes = []
    env.stacks.template_body = "Description: an earlier wording\n"
    assert env.run("plan", "nlb", "--current-template") == 0
    captured = capsys.readouterr()
    assert "REFUSED" not in captured.err
    assert "0 resource changes — the update replaces only the template text" in captured.out


def test_the_nlb_allowlist_is_changed_and_recorded_for_the_next_apply(env):
    code = env.run("apply", "nlb", "--set", "AccessMode=AllowedCidrs",
                   "--set", "AllowedCidrs=198.51.100.0/24,203.0.113.7/32")
    assert code == 0
    sent = {p["ParameterKey"]: p for p in env.stacks.requests[-1]["Parameters"]}
    assert sent["InstanceId"] == {"ParameterKey": "InstanceId", "UsePreviousValue": True}
    state = env.state()
    assert state["nlb_access"] == {"AccessMode": "AllowedCidrs",
                                   "AllowedCidrs": "198.51.100.0/24,203.0.113.7/32"}
    # deploy_cn.py's resume compares the NLB with exactly this
    assert env.update.deploy_cn.nlb_access({"console_access": None}, state) == state["nlb_access"]
    # and back to open
    assert env.run("apply", "nlb", "--set", "AccessMode=OpenToInternet",
                   "--set", "AllowedCidrs=") == 0
    assert env.state()["nlb_access"] == {"AccessMode": "OpenToInternet"}
    with pytest.raises(env.update.Refused, match="is not changed in place"):
        env.run("apply", "nlb", "--set", "InstanceId=i-other")


def test_a_new_template_keeps_previous_values_and_refuses_a_new_required_parameter(env):
    assert env.run("plan", "nlb", "--current-template") == 0
    request = env.stacks.requests[-1]
    assert "UsePreviousTemplate" not in request and "launchpad" in request["TemplateBody"].lower()
    keys = [p["ParameterKey"] for p in request["Parameters"]]
    # declared and present in the stack: previous value; new with a default: left to it
    assert keys == ["AccessMode", "AllowedCidrs", "InstanceId", "IdentityProviderCidr"]
    assert all(p.get("UsePreviousValue") for p in request["Parameters"])
    env.stacks.get_template_summary = lambda **_: {"Parameters": [{"ParameterKey": "Required"}]}
    with pytest.raises(env.update.Refused, match="requires a parameter the stack does not have"):
        env.run("plan", "nlb", "--current-template")


# ─── the way back to an earlier release's host template ─────────────────────────

BACKUP_BUCKET = "launchpad-host-backup-123456789012-cn-northwest-1-lab"
BACKUP_KEY = "arn:aws-cn:kms:cn-northwest-1:123456789012:key/11111111-2222-3333-4444-555555555555"
WAY_BACK = ("--set", f"HostBackupBucketName={BACKUP_BUCKET}",
            "--set", f"HostBackupKeyArn={BACKUP_KEY}",
            "--allow-replace", "HostRoleMakesRoles", "--allow-replace", "HostRoleRunsCode")


@pytest.fixture
def earlier(env, tmp_path):
    """A host stack on this release's template, and an earlier template in a file: one
    that REQUIRES a backup's bucket and key, which the stack does not have, and has
    neither of the role's two managed policies."""
    path = tmp_path / "launchpad-cn-ec2-earlier.yaml"
    path.write_text("Description: the earlier release's host template\n")
    env.stacks.get_template_summary = lambda **_: {"Parameters": [
        {"ParameterKey": "EnvName"}, {"ParameterKey": "AmiId"},
        {"ParameterKey": "AllowedCidr"}, {"ParameterKey": "DataVolumeId"},
        {"ParameterKey": "InstanceType", "DefaultValue": "m7g.large"},
        {"ParameterKey": "IdentityProviderCidr", "DefaultValue": ""},
        {"ParameterKey": "HostBackupBucketName"}, {"ParameterKey": "HostBackupKeyArn"},
        {"ParameterKey": "AllocateElasticIp", "DefaultValue": "true"}]}
    env.stacks.changes = [
        change("HostRoleMakesRoles", action="Remove", kind="AWS::IAM::ManagedPolicy"),
        change("HostRoleRunsCode", action="Remove", kind="AWS::IAM::ManagedPolicy"),
        change("InstanceRole", kind="AWS::IAM::Role"),
    ]
    return SimpleNamespace(env=env, path=path)


def test_the_way_back_applies_an_earlier_templates_file_with_what_it_requires(earlier, capsys):
    """The undo of the host-role step is the earlier release's
    template. That release's own script cannot apply it (its template requires two
    parameters the stack lost), so this release's does, from a file — with every refusal
    it has: the two managed policies it removes are named, and so are the two values."""
    env = earlier.env
    assert env.run("apply", "host", "--template-file", earlier.path, *WAY_BACK) == 0
    assert env.stacks.calls[:2] == ["create", "execute"]
    [(uploaded, bucket, key)] = env.uploads
    assert uploaded == str(earlier.path) and key.endswith("/launchpad-cn-ec2.yaml")
    request = env.stacks.requests[-1]
    assert request["TemplateURL"].endswith(key) and "UsePreviousTemplate" not in request
    sent = {p["ParameterKey"]: p.get("ParameterValue", "previous") for p in request["Parameters"]}
    assert sent == {
        "EnvName": "previous", "AmiId": "previous", "AllowedCidr": "previous",
        "DataVolumeId": "previous", "InstanceType": "previous",
        "IdentityProviderCidr": "previous",
        "HostBackupBucketName": BACKUP_BUCKET, "HostBackupKeyArn": BACKUP_KEY,
        # AllocateElasticIp: the earlier template's default — not sent
    }
    update = env.state()["stack_updates"][-1]
    assert update["template"] == "file:launchpad-cn-ec2-earlier.yaml"
    assert update["status"] == "complete"
    assert "instance i-host unchanged, termination protection on" in capsys.readouterr().out


def test_the_way_back_names_each_policy_it_removes_and_each_value_it_needs(earlier, capsys):
    env = earlier.env
    # the two managed policies: by name, or nothing is executed — and the refusal says how
    assert env.run("apply", "host", "--template-file", earlier.path, *WAY_BACK[:4]) == 1
    err = capsys.readouterr().err
    for name in ("HostRoleMakesRoles", "HostRoleRunsCode"):
        assert (f"{name} (AWS::IAM::ManagedPolicy) would be removed. "
                f"Pass --allow-replace {name}") in err
    assert env.stacks.calls == ["create", "delete"]
    # the two values the earlier template requires: said by name, before any change set
    env.stacks.calls.clear()
    with pytest.raises(env.update.Refused) as refusal:
        env.run("apply", "host", "--template-file", earlier.path, *WAY_BACK[4:])
    assert "requires a parameter the stack does not have (HostBackupBucketName)" in str(
        refusal.value)
    assert "--set HostBackupBucketName=<the value the stack had>" in str(refusal.value)
    assert env.stacks.calls == []
    assert "stack_updates" not in env.state()


@pytest.mark.parametrize("flags, message", [
    # what fixes the image, the data and the environment stays fixed on the way back too
    (("--set", "AmiId=ami-0fedcba9876543210"), "AmiId is not changed in place"),
    (("--set", "DataVolumeId=vol-0fedcba9876543210"), "DataVolumeId is not changed in place"),
    # a parameter with a default in that template is not "required"
    (("--set", "AllocateElasticIp=false"), "AllocateElasticIp is not changed in place"),
    (("--set", "NoSuchParameter=x"), "NoSuchParameter is not changed in place"),
    (("--current-template",), "name two templates"),
])
def test_the_way_back_opens_nothing_else(earlier, flags, message):
    env = earlier.env
    with pytest.raises(env.update.Refused, match=message):
        env.run("apply", "host", "--template-file", earlier.path, *WAY_BACK, *flags)
    assert not [call for call in env.stacks.calls if call in ("create", "execute")]


def test_the_way_back_is_the_host_stacks_and_never_replaces_the_instance(earlier, capsys, tmp_path):
    env = earlier.env
    env.state_path.write_text(json.dumps({**env.state(), "state_stack_id": "id-of-state"}))
    env.stacks.stacks["id-of-state"] = env.stacks._stack("launchpad-cn-host-state-lab", {})
    for stack in ("nlb", "state"):
        with pytest.raises(env.update.Refused, match="host stack's template only"):
            env.run("apply", stack, "--template-file", earlier.path)
    with pytest.raises(env.update.Refused, match="is not a file"):
        env.run("apply", "host", "--template-file", tmp_path / "missing.yaml")
    assert env.stacks.calls == []
    env.stacks.changes = [*env.stacks.changes,
                          change("Instance", replacement="True", kind="AWS::EC2::Instance")]
    assert env.run("apply", "host", "--template-file", earlier.path, *WAY_BACK,
                   "--allow-replace", "Instance", "--allow-instance-change") == 1
    assert "would REPLACE the instance" in capsys.readouterr().err
    assert env.stacks.calls == ["create", "delete"]


# ─── the state stack: it only gains a resource ──────────────────────────────────

STATE = "id-of-launchpad-cn-host-state-lab"
BOUNDARY = "arn:aws-cn:iam::123456789012:policy/launchpad-role-boundary-lab"


@pytest.fixture
def state_env(env):
    """A state stack without the permissions boundary: no RoleBoundaryArn output
    until the change set that adds the policy is executed."""
    stack = env.stacks._stack("launchpad-cn-host-state-lab", {
        "EnvName": "lab", "DataVolumeSize": "30", "BackupRetentionDays": "35"})
    stack["Outputs"] = [{"OutputKey": "EnvName", "OutputValue": "lab"},
                        {"OutputKey": "DataVolumeId", "OutputValue": "vol-0123456789abcdef0"}]
    env.stacks.stacks[STATE] = stack
    env.stacks.changes = [change("RoleBoundary", action="Add", kind="AWS::IAM::ManagedPolicy")]
    # this release's state template has no backup, so no parameter for one
    env.stacks.get_template_summary = lambda **_: {"Parameters": [
        {"ParameterKey": "EnvName"}, {"ParameterKey": "DataVolumeSize", "DefaultValue": "30"}]}
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        stack["Outputs"].append({"OutputKey": "RoleBoundaryArn", "OutputValue": BOUNDARY})

    env.stacks.execute_change_set = executed
    env.state_path.write_text(json.dumps({
        **env.state(), "state_stack_id": STATE, "host_state": {"stack": "x"}}))
    return env


def test_the_state_stack_gains_the_permissions_boundary_in_place(state_env, capsys):
    env = state_env
    assert env.run("plan", "state", "--current-template") == 0
    assert env.stacks.calls == ["create", "delete"]
    request = env.stacks.requests[-1]
    assert request["StackName"] == STATE and request["ChangeSetType"] == "UPDATE"
    assert request["Capabilities"] == ["CAPABILITY_NAMED_IAM"]
    # this checkout's state template, and every parameter at its previous value: the
    # size of the data volume is not changed on the way
    assert "launchpad-role-boundary-${EnvName}" in request["TemplateBody"]
    assert request["Parameters"] == [
        {"ParameterKey": key, "UsePreviousValue": True}
        for key in ("EnvName", "DataVolumeSize")]   # BackupRetentionDays: dropped
    assert "Add     RoleBoundary (AWS::IAM::ManagedPolicy)" in capsys.readouterr().out

    assert env.run("apply", "state", "--current-template") == 0
    assert env.stacks.calls[-2:] == ["create", "execute"]
    state = env.state()
    assert state["stack_updates"][-1]["stack"] == "state"
    assert state["stack_updates"][-1]["status"] == "complete"
    assert state["host_state"]["role_boundary"] == BOUNDARY
    assert "bounded by launchpad-role-boundary-lab" in capsys.readouterr().out


def _with_policy(entry: dict, action: str | None) -> dict:
    """A change as CloudFormation describes it with what happens to the physical resource."""
    inner = dict(entry["ResourceChange"])
    if action:
        inner["PolicyAction"] = action
    return {"ResourceChange": inner}


@pytest.mark.parametrize("changes", [
    [change("DataVolume", kind="AWS::EC2::Volume")],                      # modified in place
    [change("DataVolume", action="Remove", kind="AWS::EC2::Volume")],
    [change("SomeBucket", replacement="True", kind="AWS::S3::Bucket")],
    [change("RoleBoundary", action="Remove", kind="AWS::IAM::ManagedPolicy")],
    # nothing leaves the stack, not even as retained, whatever it is called
    [_with_policy(change("BackupBucket", action="Remove", kind="AWS::S3::Bucket"), "Retain")],
    [_with_policy(change("BackupKey", action="Remove", kind="AWS::KMS::Key"), "Retain")],
    [change("RoleBoundary", action="Add", kind="AWS::IAM::ManagedPolicy"),
     change("SomeBucketPolicy", kind="AWS::S3::BucketPolicy")],
])
def test_a_change_to_anything_the_state_stack_already_has_is_never_executed(
    state_env, capsys, changes,
):
    env = state_env
    env.stacks.changes = changes
    assert env.run("apply", "state", "--current-template") == 1
    assert env.stacks.calls == ["create", "delete"]  # read, refused, removed
    assert "this script only adds to it, and no flag allows more" in capsys.readouterr().err
    assert "stack_updates" not in env.state()


# ─── the zone of the data volume ───────────────────────────────────────────────────
# The state template takes the volume's availability zone as a parameter (the zone of
# the host's subnet). A state stack whose template wrote "the first zone of the region"
# itself has no such parameter.

#: The row CloudFormation lists for this checkout's state template on such a stack, the
#: parameter given the zone the volume is in — as the service returns it, with a made-up
#: volume id. The ordinary reading of the change set lists the volume: the zone is the
#: same value, written as a parameter instead of by the template. The same change set
#: read with IncludePropertyValues, which compares values, lists nothing.
ZONE_WRITTEN_AS_A_PARAMETER = {"ResourceChange": {
    "Action": "Modify", "LogicalResourceId": "DataVolume",
    "PhysicalResourceId": "vol-0123456789abcdef0", "ResourceType": "AWS::EC2::Volume",
    "Replacement": "False", "Scope": ["Properties"],
    "Details": [
        {"Target": {"Attribute": "Properties", "Name": "AvailabilityZone",
                    "RequiresRecreation": "Never"},
         "Evaluation": "Static", "ChangeSource": "ParameterReference",
         "CausingEntity": "AvailabilityZone"},
        {"Target": {"Attribute": "Properties", "Name": "AvailabilityZone",
                    "RequiresRecreation": "Never"},
         "Evaluation": "Dynamic", "ChangeSource": "DirectModification"}]}}


@pytest.fixture
def zoned(state_env):
    """`state_env` with this release's parameters: AvailabilityZone, without a default —
    and the change set CloudFormation makes of that: the volume's row beside the policy."""
    env = state_env
    stack = env.stacks.stacks[STATE]
    stack["Outputs"].append({"OutputKey": "DataVolumeAvailabilityZone",
                             "OutputValue": "cn-northwest-1a"})
    env.stacks.changes = [*env.stacks.changes, ZONE_WRITTEN_AS_A_PARAMETER]
    env.stacks.get_template_summary = lambda **_: {"Parameters": [
        {"ParameterKey": "EnvName"}, {"ParameterKey": "AvailabilityZone"},
        {"ParameterKey": "DataVolumeSize", "DefaultValue": "30"}]}
    return env


def test_a_state_stack_is_given_the_zone_its_volume_is_in_and_nobody_types_it(zoned, capsys):
    env = zoned
    # (what CloudFormation makes of it is refused: the next test)
    assert env.run("plan", "state", "--current-template") == 1
    assert env.stacks.requests[-1]["Parameters"] == [
        {"ParameterKey": "EnvName", "UsePreviousValue": True},
        # read from the stack (its DataVolumeAvailabilityZone output) and checked against
        # the volume itself: a volume cannot move, so there is no other value to give
        {"ParameterKey": "AvailabilityZone", "ParameterValue": "cn-northwest-1a"},
        {"ParameterKey": "DataVolumeSize", "UsePreviousValue": True},
    ]
    assert "AvailabilityZone=cn-northwest-1a (where the data volume is" in capsys.readouterr().out
    # it is not a value somebody passes
    with pytest.raises(env.update.Refused, match="is not changed in place"):
        env.run("plan", "state", "--current-template", "--set", "AvailabilityZone=cn-northwest-1b")


@pytest.mark.parametrize("has_boundary", [True, False])
def test_a_state_stack_whose_template_wrote_the_zone_itself_is_not_brought_onto_this_one(
    zoned, capsys, has_boundary,
):
    """The same zone, written as a parameter: CloudFormation's ordinary reading lists the
    volume all the same (Modify, in place), and the state stack is judged by that reading
    alone. So this checkout's template is not applied to such a stack — with the boundary
    already there (the volume's row is the whole change set) or still to come — and the
    stack, which nothing needs on this template, stays on its own."""
    env = zoned
    if has_boundary:
        env.stacks.stacks[STATE]["Outputs"].append(
            {"OutputKey": "RoleBoundaryArn", "OutputValue": BOUNDARY})
        env.stacks.changes = [ZONE_WRITTEN_AS_A_PARAMETER]
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "state", "--current-template") == 1
        assert env.stacks.calls == ["create", "delete"]      # read, refused, removed
        said = capsys.readouterr()
        assert "  Modify  DataVolume (AWS::EC2::Volume) replacement=False" in said.out
        assert said.err.count("REFUSED: ") == 1 and (
            "REFUSED: DataVolume (AWS::EC2::Volume) would be changed (Modify, replacement "
            "False). The state stack holds the host's data: this script only adds to it, and "
            "no flag allows more") in said.err
    assert "stack_updates" not in env.state()


def test_a_state_stack_that_has_the_zone_parameter_keeps_its_value(zoned, capsys):
    """A stack created from a template that takes the zone: the parameter keeps its
    previous value like every other, nothing is read, and the volume is in no change set."""
    env = zoned
    stack = env.stacks.stacks[STATE]
    stack["Parameters"].append(
        {"ParameterKey": "AvailabilityZone", "ParameterValue": "cn-northwest-1a"})
    env.stacks.changes = [change("RoleBoundary", action="Add", kind="AWS::IAM::ManagedPolicy")]
    assert env.run("plan", "state", "--current-template") == 0
    assert env.stacks.requests[-1]["Parameters"] == [
        {"ParameterKey": key, "UsePreviousValue": True}
        for key in ("EnvName", "AvailabilityZone", "DataVolumeSize")]
    assert "where the data volume is" not in capsys.readouterr().out


@pytest.mark.parametrize("replacement", ["True", "Conditional", "False"])
def test_any_change_of_the_data_volume_is_refused_whatever_it_is_called(
    zoned, capsys, replacement,
):
    """The zone is the same value, written as a parameter instead of by the template.
    Whatever a change set makes of that — a replacement, a modification in place — the
    volume is the host's data: the rule for the state stack is not relaxed for it."""
    env = zoned
    env.stacks.changes = [
        change("RoleBoundary", kind="AWS::IAM::ManagedPolicy", action="Add"),
        change("DataVolume", kind="AWS::EC2::Volume", replacement=replacement,
               names=("AvailabilityZone",)),
    ]
    assert env.run("apply", "state", "--current-template") == 1
    assert env.stacks.calls == ["create", "delete"]          # read, refused, removed
    refused = capsys.readouterr().err
    assert "DataVolume (AWS::EC2::Volume) would be changed" in refused
    assert "this script only adds to it, and no flag allows more" in refused
    assert "stack_updates" not in env.state()


@pytest.mark.parametrize(("spoil", "said"), [
    (lambda env: env.stacks.stacks[STATE]["Outputs"].pop(), "does not say which zone"),
    (lambda env: env.stacks.world.volume.update(AvailabilityZone="cn-northwest-1b"),
     "is in cn-northwest-1b, not in cn-northwest-1a"),
])
def test_a_state_stack_whose_zone_cannot_be_read_is_not_updated(zoned, spoil, said):
    spoil(zoned)
    with pytest.raises(zoned.update.Refused, match=said):
        zoned.run("apply", "state", "--current-template")
    assert zoned.stacks.calls == []


def test_the_state_stack_takes_no_parameter_and_no_allowance(state_env):
    env = state_env
    with pytest.raises(env.update.Refused, match="is not changed in place"):
        env.run("apply", "state", "--set", "DataVolumeSize=100")
    with pytest.raises(env.update.Refused, match="Nothing to change"):
        env.run("apply", "state")
    for flag in (("--allow-replace", "DataVolume"), ("--allow-instance-change",)):
        with pytest.raises(env.update.Refused, match="takes no --allow"):
            env.run("apply", "state", "--current-template", *flag)
    assert env.stacks.calls == []


def test_a_state_stack_that_names_another_volume_after_the_update_is_an_error(state_env):
    env = state_env
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        for output in env.stacks.stacks[STATE]["Outputs"]:
            if output["OutputKey"] == "DataVolumeId":
                output["OutputValue"] = "vol-0fedcba9876543210"

    env.stacks.execute_change_set = executed
    with pytest.raises(RuntimeError, match="names the data volume"):
        env.run("apply", "state", "--current-template")


def test_a_state_stack_still_without_the_boundary_after_the_update_is_an_error(state_env):
    env = state_env
    # the update itself goes through; the output it should have brought is not there
    env.stacks.execute_change_set = Stacks.execute_change_set.__get__(env.stacks)
    with pytest.raises(RuntimeError, match="still has no RoleBoundaryArn output"):
        env.run("apply", "state", "--current-template")


def test_only_the_deployed_pair_of_config_and_state_is_updated(env):
    state = env.state()
    env.state_path.write_text(json.dumps({**state, "config_sha256": "another"}))
    with pytest.raises(env.update.Refused, match="different config"):
        env.run("plan", "host", "--set", "AllowedCidr=198.51.100.0/24")
    env.state_path.write_text(json.dumps({k: v for k, v in state.items() if k != "nlb_stack_id"}))
    with pytest.raises(env.update.Refused, match="records no nlb stack"):
        env.run("plan", "nlb", "--set", "AccessMode=OpenToInternet")
    with pytest.raises(env.update.Refused, match="records no state stack"):
        env.run("plan", "state", "--current-template")
    env.state_path.write_text(json.dumps(state))
    with pytest.raises(env.update.Refused, match="Nothing to change"):
        env.run("plan", "host")
    env.stacks.stacks[HOST]["StackStatus"] = "UPDATE_ROLLBACK_FAILED"
    with pytest.raises(env.update.Refused, match="only when it is settled"):
        env.run("plan", "host", "--set", "AllowedCidr=198.51.100.0/24")
    env.state_path.unlink()
    with pytest.raises(env.update.Refused, match="does not exist"):
        env.run("plan", "host", "--set", "AllowedCidr=198.51.100.0/24")
    assert env.stacks.calls == []


# ─── what a host stack's update runs into ────────────────────────────

# The change set CloudFormation made for a host stack whose first-boot script differs from
# this template's when this release's is applied, as `describe-change-set` gave it
# (identifiers aside): the first-boot script lost one line, and the role's statements moved.


def row(logical, kind, action="Modify", replacement="False", details=()):
    entry = {"LogicalResourceId": logical, "ResourceType": kind, "Action": action,
             "Details": [
                 {"Target": {"Attribute": "Properties", "Name": name,
                             "RequiresRecreation": recreation},
                  "Evaluation": evaluation, "ChangeSource": source}
                 | ({"CausingEntity": cause} if cause else {})
                 for name, recreation, evaluation, source, cause in details]}
    if action == "Modify":
        entry |= {"Replacement": replacement, "Scope": ["Properties"]}
    return {"ResourceChange": entry}


USER_DATA = ("UserData", "Conditionally", "Static", "DirectModification", None)
ADDRESS_FOLLOWS = ("InstanceId", "Always", "Dynamic", "ResourceReference", "Instance")


def changes_from_an_older_template():
    return [
        row("ConsoleSecurityGroup", "AWS::EC2::SecurityGroup", details=[
            ("SecurityGroupEgress", "Never", "Static", "DirectModification", None)]),
        row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
            details=[ADDRESS_FOLLOWS]),
        row("HostRoleMakesRoles", "AWS::IAM::ManagedPolicy", action="Add"),
        row("HostRoleRunsCode", "AWS::IAM::ManagedPolicy", action="Add"),
        row("InstanceRole", "AWS::IAM::Role", details=[
            ("Policies", "Never", "Static", "DirectModification", None),
            ("ManagedPolicyArns", "Never", "Dynamic", "DirectModification", None),
            ("ManagedPolicyArns", "Never", "Static", "ResourceReference", "HostRoleMakesRoles")]),
        row("Instance", "AWS::EC2::Instance", replacement="Conditional", details=[USER_DATA]),
        row("PolicyPrincipalKey", "AWS::KMS::Key", details=[
            ("KeyPolicy", "Never", "Dynamic", "ResourceAttribute", "InstanceRole.Arn")]),
    ]


SET = ("--set", "AllowedCidr=198.51.100.0/24")


def test_a_changed_first_boot_script_is_a_stop_and_start_and_needs_to_be_said(env, capsys):
    """CloudFormation calls a UserData change a "Conditional" replacement; on an EBS
    root it stops and starts the instance. The script says so and asks for
    --allow-instance-change; it does not call the instance or its address association
    replaced."""
    env.stacks.changes = changes_from_an_older_template()
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "host", *SET) == 1
        err = capsys.readouterr().err
        assert "Instance: its UserData changes" in err and "STOPS the host" in err
        assert "Pass --allow-instance-change" in err
        # the association is "Conditional" only because it names the instance
        assert "ElasticIpAssociation" not in err and "REPLACE" not in err
        assert env.stacks.calls == ["create", "delete"]

    assert env.run("plan", "host", *SET, "--allow-instance-change") == 0
    out = capsys.readouterr().out
    assert "this update STOPS and STARTS the host" in out
    env.stacks.calls.clear()
    assert env.run("apply", "host", *SET, "--allow-instance-change") == 0
    assert env.stacks.calls == ["create", "execute"]
    out = capsys.readouterr().out
    assert "the host was stopped and started: instance i-host is running" in out
    assert env.state()["stack_updates"][-1]["status"] == "complete"


@pytest.mark.parametrize("spoil, message", [
    # an instance-store root IS replaced by a UserData change
    (lambda stacks: setattr(stacks, "root_device", "instance-store"), "would REPLACE"),
    # something else that recreates the instance rides along
    (lambda stacks: stacks.changes.__setitem__(5, row(
        "Instance", "AWS::EC2::Instance", replacement="Conditional", details=[
            USER_DATA, ("ImageId", "Always", "Static", "DirectModification", None)])),
     "would REPLACE"),
    (lambda stacks: stacks.changes.__setitem__(5, row(
        "Instance", "AWS::EC2::Instance", replacement="True", details=[USER_DATA])),
     "would REPLACE"),
    # the UserData row is there, but not as the template's own edit
    (lambda stacks: stacks.changes.__setitem__(5, row(
        "Instance", "AWS::EC2::Instance", replacement="Conditional", details=[
            ("UserData", "Conditionally", "Dynamic", "ResourceReference", "ElasticIp")])),
     "would REPLACE"),
    # a detail that does not say whether it recreates is not waved through
    (lambda stacks: stacks.changes[5]["ResourceChange"]["Details"].append(
        {"Target": {"Attribute": "Properties", "Name": "ImageId"}}),
     "would REPLACE"),
])
def test_only_a_change_of_user_data_alone_on_an_ebs_root_is_a_restart(env, capsys, spoil, message):
    env.stacks.changes = changes_from_an_older_template()
    spoil(env.stacks)
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "host", *SET, "--allow-instance-change",
                       "--allow-replace", "Instance") == 1
        assert message in capsys.readouterr().err
        assert env.stacks.calls == ["create", "delete"]


def test_what_follows_the_instance_is_let_through_only_with_a_restart(env, capsys):
    # without the restart row the association's "Conditional" stands for itself
    env.stacks.changes = [c for c in changes_from_an_older_template()
                          if c["ResourceChange"]["LogicalResourceId"] != "Instance"]
    assert env.run("plan", "host", *SET, "--allow-instance-change") == 1
    assert "Pass --allow-replace ElasticIpAssociation" in capsys.readouterr().err
    # and a resource that is conditional for another reason is named, restart or not
    env.stacks.changes = [*changes_from_an_older_template(), row(
        "ElasticIp", "AWS::EC2::EIP", replacement="Conditional", details=[
            ("Domain", "Conditionally", "Static", "DirectModification", None)])]
    assert env.run("plan", "host", *SET, "--allow-instance-change") == 1
    err = capsys.readouterr().err
    assert "Pass --allow-replace ElasticIp to" in err and "ElasticIpAssociation" not in err
    # so is one that follows another resource than the instance
    env.stacks.changes = [*changes_from_an_older_template(), row(
        "IdentityProviderIngress", "AWS::EC2::SecurityGroupIngress", replacement="Conditional",
        details=[("GroupId", "Always", "Dynamic", "ResourceReference", "ConsoleSecurityGroup")])]
    assert env.run("plan", "host", *SET, "--allow-instance-change") == 1
    assert "Pass --allow-replace IdentityProviderIngress" in capsys.readouterr().err


def test_a_host_that_did_not_come_back_from_the_restart_is_an_error(env):
    env.stacks.changes = changes_from_an_older_template()
    env.stacks.instance_state = "stopped"
    with pytest.raises(RuntimeError, match="is 'stopped' after the update that stopped"):
        env.run("apply", "host", *SET, "--allow-instance-change")


def test_an_update_that_rolls_back_is_waited_out_and_read_back(env, capsys):
    """The script does not raise as soon as the stack enters the rollback: it waits the
    rollback out and reads the host back."""
    env.stacks.outcome = ["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS",
                          "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
                          "UPDATE_ROLLBACK_COMPLETE"]
    env.stacks.failed = [("ConsoleSecurityGroup", "AWS::EC2::SecurityGroup", "UPDATE_FAILED",
                          "the reason as CloudFormation gave it")]
    # the rollback dropped the protection on the way
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        env.stacks.stacks[HOST]["EnableTerminationProtection"] = False

    env.stacks.execute_change_set = executed
    assert env.run("apply", "host", *SET) == 3
    captured = capsys.readouterr()
    for state in env.stacks.outcome:
        assert f"launchpad-cn-ec2-lab: {state}" in captured.out
    assert ("FAILED: ConsoleSecurityGroup (AWS::EC2::SecurityGroup) UPDATE_FAILED: the reason "
            "as CloudFormation gave it") in captured.err
    assert "FAILED and CloudFormation rolled it back" in captured.err
    assert "instance i-host unchanged, termination protection on" in captured.err
    # read back like a finished update: protection on again, the attempt recorded
    assert env.stacks.calls == ["create", "execute", "protect-stack"]
    state = env.state()
    assert state["stack_updates"][-1]["status"] == "rolled_back"
    assert state["termination_protection"] == {"stack": True, "instance": "i-host"}

    # and the stack, now UPDATE_ROLLBACK_COMPLETE, takes the next update
    env.stacks.outcome, env.stacks.failed = ["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE"], []
    env.stacks.execute_change_set = execute
    assert env.stacks.stacks[HOST]["StackStatus"] == "UPDATE_ROLLBACK_COMPLETE"
    assert env.run("plan", "host", *SET) == 0
    assert "its last update failed and was rolled back" in capsys.readouterr().out
    assert env.run("apply", "host", *SET) == 0
    assert env.state()["stack_updates"][-1]["status"] == "complete"


def test_an_instance_that_changed_in_a_rollback_is_still_an_error(env):
    env.stacks.outcome = ["UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE"]
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        env.stacks.instance = "i-other"

    env.stacks.execute_change_set = executed
    with pytest.raises(RuntimeError, match="instance changed from i-host to i-other"):
        env.run("apply", "host", *SET)


def test_an_update_that_ends_where_nothing_continues_says_so(env, capsys):
    env.stacks.outcome = ["UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_FAILED"]
    assert env.run("apply", "host", *SET) == 3
    err = capsys.readouterr().err
    assert "ended as UPDATE_ROLLBACK_FAILED" in err and "rolled it back" not in err
    assert env.state()["stack_updates"][-1]["status"] == "UPDATE_ROLLBACK_FAILED"
    with pytest.raises(env.update.Refused, match="UPDATE_ROLLBACK_FAILED"):
        env.run("plan", "host", *SET)


def test_the_state_a_stack_started_from_is_not_taken_for_the_updates_end(env, no_waiting):
    """A stack that starts from UPDATE_ROLLBACK_COMPLETE still reads as that for a moment
    after the change set was executed: that is not this update rolled back."""
    env.stacks.stacks[HOST]["StackStatus"] = "UPDATE_ROLLBACK_COMPLETE"
    env.stacks.outcome = ["UPDATE_ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_COMPLETE",
                          "UPDATE_IN_PROGRESS", "UPDATE_COMPLETE"]
    assert env.run("apply", "host", *SET) == 0
    assert env.state()["stack_updates"][-1]["status"] == "complete"
    assert len(no_waiting) >= 3


def test_an_update_over_before_it_was_seen_in_progress_is_known_by_its_events(env):
    """Its events carry the token it was executed with; an earlier update's do not."""
    env.stacks.outcome = ["UPDATE_COMPLETE"]
    assert env.run("apply", "host", *SET) == 0
    assert env.stacks.token.startswith("launchpad-update-")
    assert env.state()["stack_updates"][-1]["token"] == env.stacks.token
    env.stacks.stacks[HOST]["StackStatus"] = "UPDATE_ROLLBACK_COMPLETE"
    env.stacks.outcome = ["UPDATE_ROLLBACK_COMPLETE"]
    assert env.run("apply", "host", *SET) == 3


# ─── an inline policy the stack is about to make and the role already has ────────────────
# A role can hold `launchpad-identity-applications` as a hand-made inline policy when the
# template that makes it is applied. CloudFormation does not take such a policy over: the
# create fails with "already exists" and the whole update rolls back.

FUNCTION = "coa3-lab-idp-directory"
APPLICATIONS = (ROLE, "launchpad-identity-applications")
#: what this release's template makes of IdentityApplicationsInvoke for this stack
APPLICATIONS_DOCUMENT = {"Version": "2012-10-17", "Statement": [{
    "Sid": "DecideAccountApplications", "Effect": "Allow", "Action": "lambda:InvokeFunction",
    "Resource": [f"arn:aws-cn:lambda:cn-northwest-1:{ACCOUNT}:function:coa3-lab-idp-applications"],
}]}
ADDS_APPLICATIONS = [change("IdentityApplicationsInvoke", action="Add", kind="AWS::IAM::Policy"),
                     change("InstanceRole", kind="AWS::IAM::Role", names=["Policies"])]
REPLACE = ("--replace-role-policy", "IdentityApplicationsInvoke")


def _takes_this_template(env) -> None:
    """The host stack has a value for every parameter this release's template requires."""
    template = env.update.stack_template.load(env.update.TEMPLATES["host"].read_text())
    env.stacks.declared = [
        {"ParameterKey": name} | ({"DefaultValue": str(spec["Default"])}
                                  if "Default" in spec else {})
        for name, spec in template["Parameters"].items()]
    stack = env.stacks.stacks[HOST]
    have = {p["ParameterKey"] for p in stack["Parameters"]}
    stack["Parameters"] += [
        {"ParameterKey": row["ParameterKey"], "ParameterValue": "stand-in"}
        for row in env.stacks.declared
        if "DefaultValue" not in row and row["ParameterKey"] not in have]


@pytest.fixture
def role(env):
    """The host stack is given this release's template; its role has the hand-made policy."""
    _takes_this_template(env)
    stack = env.stacks.stacks[HOST]
    stack["Parameters"].append(
        {"ParameterKey": "IdentityDirectoryFunctionName", "ParameterValue": FUNCTION})
    env.stacks.changes = list(ADDS_APPLICATIONS)
    env.stacks.makes = {APPLICATIONS: APPLICATIONS_DOCUMENT}
    env.stacks.policies[APPLICATIONS] = json.loads(json.dumps(APPLICATIONS_DOCUMENT))
    return env


def test_a_policy_the_role_already_has_is_found_before_the_update_fails_on_it(role, capsys):
    env = role
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "host", "--current-template") == 1
        err = capsys.readouterr().err
        assert (f"IdentityApplicationsInvoke: the role {ROLE} already has an inline policy "
                "named launchpad-identity-applications, made outside this stack") in err
        assert "word for word the one this template makes" in err
        assert "Pass --replace-role-policy IdentityApplicationsInvoke" in err
        # nothing executed, nothing deleted
        assert env.stacks.calls == ["create", "delete"]
        assert env.stacks.policies == {APPLICATIONS: APPLICATIONS_DOCUMENT}
    assert "stack_updates" not in env.state()


def test_without_the_check_the_update_would_fail_as_it_did(role, capsys, monkeypatch):
    """The stand-in CloudFormation behaves as the real one does: this is the failure the
    check prevents — and the script waits the rollback out and reads back."""
    env = role
    monkeypatch.setattr(env.update, "role_policy_collisions", lambda iam, wanted: [])
    assert env.run("apply", "host", "--current-template") == 3
    err = capsys.readouterr().err
    assert "CREATE_FAILED: The policy launchpad-identity-applications already exists" in err
    assert env.state()["stack_updates"][-1]["status"] == "rolled_back"


def test_a_policy_that_is_the_templates_word_for_word_is_replaced_when_said(role, capsys):
    env = role
    assert env.run("plan", "host", "--current-template", *REPLACE) == 0
    assert env.stacks.calls == ["create", "delete"]            # a plan deletes nothing
    env.stacks.calls.clear()
    seen = {}
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        # deleted before the change set is executed, and kept in the state file by then
        seen["policies"] = dict(env.stacks.policies)
        seen["kept"] = env.state()["stack_updates"][-1]["replaced_role_policies"]
        execute(**kwargs)

    env.stacks.execute_change_set = executed
    assert env.run("apply", "host", "--current-template", *REPLACE) == 0
    assert env.stacks.calls == ["create", "delete-role-policy launchpad-identity-applications",
                                "execute"]
    assert seen["policies"] == {}
    assert seen["kept"] == [{"logical": "IdentityApplicationsInvoke", "role": ROLE,
                             "name": "launchpad-identity-applications",
                             "document": APPLICATIONS_DOCUMENT}]
    assert env.stacks.policies == {APPLICATIONS: APPLICATIONS_DOCUMENT}
    out = capsys.readouterr().out
    assert "is the stack's now, word for word what it was" in out
    assert env.state()["stack_updates"][-1]["status"] == "complete"


def test_a_policy_that_says_something_else_is_never_deleted(role, capsys):
    env = role
    other = json.loads(json.dumps(APPLICATIONS_DOCUMENT))
    other["Statement"][0]["Resource"] = ["*"]
    env.stacks.policies[APPLICATIONS] = other
    for operation in ("plan", "apply"):
        env.stacks.calls.clear()
        assert env.run(operation, "host", "--current-template", *REPLACE) == 1
        err = capsys.readouterr().err
        assert "it is NOT the one this template makes" in err
        assert '"Resource": ["*"]' in err and "function:coa3-lab-idp-applications" in err
        assert env.stacks.calls == ["create", "delete"]
        assert env.stacks.policies == {APPLICATIONS: other}


@pytest.mark.parametrize("outcome", [
    ["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE"],
    ["UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_FAILED"],
])
def test_a_replaced_policy_is_put_back_when_the_update_fails(role, capsys, outcome):
    env = role
    env.stacks.outcome = outcome
    env.stacks.failed = [("HostRoleMakesRoles", "AWS::IAM::ManagedPolicy", "CREATE_FAILED",
                          "another reason")]
    assert env.run("apply", "host", "--current-template", *REPLACE) == 3
    assert env.stacks.calls == ["create", "delete-role-policy launchpad-identity-applications",
                                "execute", "put-role-policy launchpad-identity-applications"]
    assert env.stacks.policies == {APPLICATIONS: APPLICATIONS_DOCUMENT}
    captured = capsys.readouterr()
    assert "put back: the inline policy launchpad-identity-applications" in captured.out
    assert "CREATE_FAILED: another reason" in captured.err


def test_a_replaced_policy_is_put_back_when_the_change_set_cannot_be_executed(role, capsys):
    env = role

    def refuse(**_):
        raise ClientError({"Error": {"Code": "InvalidChangeSetStatus", "Message": "no"}},
                          "ExecuteChangeSet")

    env.stacks.execute_change_set = refuse
    with pytest.raises(ClientError):
        env.run("apply", "host", "--current-template", *REPLACE)
    assert env.stacks.calls == ["create", "delete-role-policy launchpad-identity-applications",
                                "put-role-policy launchpad-identity-applications", "delete"]
    assert env.stacks.policies == {APPLICATIONS: APPLICATIONS_DOCUMENT}


def test_a_policy_that_cannot_be_put_back_names_the_command_that_does(role, capsys):
    env = role
    env.stacks.outcome = ["UPDATE_ROLLBACK_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE"]

    def denied(**_):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutRolePolicy")

    env.stacks.put_role_policy = denied
    assert env.run("apply", "host", "--current-template", *REPLACE) == 3
    err = capsys.readouterr().err
    assert "could NOT be put back" in err and "AccessDenied" in err
    assert (f"aws iam put-role-policy --role-name {ROLE} --policy-name "
            "launchpad-identity-applications") in err
    kept = env.state()["stack_updates"][-1]["replaced_role_policies"]
    assert kept[0]["document"] == APPLICATIONS_DOCUMENT


def test_a_role_without_the_policy_is_updated_and_nothing_is_deleted_on_a_guess(
        role, capsys):
    env = role
    del env.stacks.policies[APPLICATIONS]
    assert env.run("apply", "host", "--current-template", *REPLACE) == 1
    assert "this change set adds no policy of that name" in capsys.readouterr().err
    env.stacks.calls.clear()
    assert env.run("apply", "host", "--current-template") == 0
    assert env.stacks.calls == ["create", "execute"]
    assert env.stacks.policies == {APPLICATIONS: APPLICATIONS_DOCUMENT}   # the stack made it


def test_a_policy_a_parameter_change_brings_is_checked_against_the_stacks_own_template(
        role, capsys):
    """No new template: the stack's own says what the policy will be."""
    env = role
    env.stacks.template_body = env.update.TEMPLATES["host"].read_text()
    env.stacks.stacks[HOST]["Parameters"].append(
        {"ParameterKey": "CoaEntryOrigin", "ParameterValue": ""})
    env.stacks.changes = [change("DataPagesSettingsRead", action="Add", kind="AWS::IAM::Policy")]
    pages = (ROLE, "launchpad-data-pages")
    env.stacks.policies = {pages: {"Version": "2012-10-17", "Statement": [{
        "Sid": "ReadDataPagesSettings", "Effect": "Allow", "Action": "ssm:GetParameter",
        "Resource": [f"arn:aws-cn:ssm:cn-northwest-1:{ACCOUNT}:parameter/launchpad/lab/data-pages"],
    }]}}
    env.stacks.makes = {}
    assert env.run("plan", "host", "--set", "CoaEntryOrigin=https://data.example.invalid") == 1
    assert env.stacks.calls == ["create", "get-template", "delete"]
    err = capsys.readouterr().err
    assert "DataPagesSettingsRead: the role" in err and "word for word" in err


def test_a_policy_the_script_cannot_work_out_is_said_and_not_guessed(role, capsys, tmp_path):
    env = role
    template = tmp_path / "earlier.yaml"
    template.write_text(
        "Parameters:\n  EnvName: {Type: String}\n"
        "Resources:\n  Odd:\n    Type: AWS::IAM::Policy\n    Properties:\n"
        "      PolicyName: !GetAtt Other.Name\n      Roles: [!Ref InstanceRole]\n"
        "      PolicyDocument: {Version: '2012-10-17', Statement: []}\n")
    env.stacks.declared = [{"ParameterKey": "EnvName"}]
    env.stacks.changes = [change("Odd", action="Add", kind="AWS::IAM::Policy")]
    env.stacks.makes = {}
    assert env.run("plan", "host", "--template-file", template) == 0
    err = capsys.readouterr().err
    assert "NOT CHECKED: Odd is an inline role policy this update adds" in err
    assert "Fn::GetAtt is not resolved by this script" in err


def test_every_inline_policy_of_this_releases_host_template_can_be_worked_out(update):
    """A new AWS::IAM::Policy whose name, roles or document the script cannot resolve
    would only be "NOT CHECKED": extend scripts/stack_template.py with the template."""
    template = update.stack_template.load(update.TEMPLATES["host"].read_text())
    policies = [name for name, resource in template["Resources"].items()
                if resource["Type"] == "AWS::IAM::Policy"]
    assert len(policies) >= 5
    values = {name: str(spec.get("Default", "stand-in"))
              for name, spec in template["Parameters"].items()}
    values |= {"IdentityDirectoryFunctionName": FUNCTION, "EnvName": "lab"}
    scope = update.stack_template.Scope(
        template=template, parameters=values, resources={"InstanceRole": ROLE},
        pseudo=update.stack_template.pseudo_parameters({
            "StackName": "launchpad-cn-ec2-lab",
            "StackId": f"arn:aws-cn:cloudformation:cn-northwest-1:{ACCOUNT}:stack/x/1"}))
    made = update.new_role_policies(
        [{"LogicalResourceId": name, "Action": "Add", "ResourceType": "AWS::IAM::Policy"}
         for name in policies], scope)
    assert [entry for entry in made if "unresolved" in entry] == []
    assert {entry["logical"] for entry in made} == set(policies)
    assert {entry["role"] for entry in made} == {ROLE}
    by_name = {entry["name"]: entry["document"] for entry in made}
    assert by_name["launchpad-identity-applications"] == APPLICATIONS_DOCUMENT
    assert "${" not in json.dumps(by_name) and "Fn::" not in json.dumps(by_name)


def test_an_update_whose_events_carry_no_token_is_known_by_the_stacks_time_of_last_update(env):
    """Belt and braces for a short update between two polls: the stack says when it was
    last updated, and that moves when this update begins."""
    env.stacks.outcome = ["UPDATE_COMPLETE"]
    env.stacks.stacks[HOST]["LastUpdatedTime"] = "2026-12-01T00:00:00Z"
    execute = env.stacks.execute_change_set

    def executed(**kwargs):
        execute(**kwargs)
        env.stacks.token = "not-the-one-the-script-sent"       # no event carries its token
        env.stacks.stacks[HOST]["LastUpdatedTime"] = "2026-12-03T00:00:00Z"

    env.stacks.execute_change_set = executed
    assert env.run("apply", "host", *SET) == 0
    assert env.state()["stack_updates"][-1]["status"] == "complete"


# ─── a host that cloned its repository takes this release's template ────────────────────
# The first-boot stub copies a code bundle from the artifact bucket; the stub of a host
# that cloned its repository cloned from a git host. This template has no GitRepoUrl /
# GitRef / GitDeployKeyParameter and requires CodeBucket and GitCommit; the config of a
# host that cloned still names the three, and is bound to its state file.

CLONED = {"GitRepoUrl": "git@git.example.invalid:owner/launchpad-coa-cn.git", "GitRef": "main",
          "GitDeployKeyParameter": "/lab/host-clone-key"}
BUNDLES = ("--set", "CodeBucket=lpcoa-lab-artifacts-123456789012-cn-northwest-1",
           "--set", "GitCommit=0123456789abcdef0123456789abcdef01234567")


def cloned_host_takes_bundles():
    """The change set CloudFormation made for the stack of a host that cloned its
    repository (and owns its address) when this release's template was applied with the two
    values it gained, as `describe-change-set` gave it (identifiers aside). The new
    first-boot script names the two new parameters, so its change is listed three times:
    once per parameter (ParameterReference, Static) and once as the template's own edit,
    which CloudFormation then calls Dynamic (User Guide, "Example change sets for
    CloudFormation stacks", "Modifying an input parameter value")."""
    return [
        row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
            details=[ADDRESS_FOLLOWS]),
        row("InstanceRole", "AWS::IAM::Role", details=[
            ("Policies", "Never", "Static", "ParameterReference", "CodeBucket"),
            ("Policies", "Never", "Dynamic", "DirectModification", None)]),
        row("Instance", "AWS::EC2::Instance", replacement="Conditional", details=[
            ("UserData", "Conditionally", "Static", "ParameterReference", "GitCommit"),
            ("UserData", "Conditionally", "Dynamic", "DirectModification", None),
            ("UserData", "Conditionally", "Static", "ParameterReference", "CodeBucket")]),
        row("PolicyPrincipalKey", "AWS::KMS::Key", details=[
            ("KeyPolicy", "Never", "Dynamic", "ResourceAttribute", "InstanceRole.Arn")]),
    ]


@pytest.fixture
def cloned(tmp_path, update):
    """An environment whose host cloned its repository, and what CloudFormation says
    when its host stack is given this release's template: the role's policy and the
    Instance's UserData change, and what refers to the two follows."""
    path, cfg = config(tmp_path)
    del cfg["parameters"]["CodeBucket"], cfg["parameters"]["GitCommit"]
    cfg["parameters"].update(CLONED)
    path.write_text(json.dumps(cfg))
    read = update.deploy_cn.read_config(path, deployed=True)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "config_sha256": hashlib.sha256(json.dumps(read, sort_keys=True).encode()).hexdigest(),
        "stack_id": HOST, "nlb_stack_id": NLB, "status": "platform_ready"}))
    stacks = Stacks(cfg)
    stacks.stacks[HOST]["Parameters"] += [
        {"ParameterKey": key, "ParameterValue": value} for key, value in CLONED.items()]
    stacks.declared = [
        {"ParameterKey": "EnvName"}, {"ParameterKey": "AmiId"},
        {"ParameterKey": "AllowedCidr"}, {"ParameterKey": "DataVolumeId"},
        {"ParameterKey": "InstanceType", "DefaultValue": "m7g.large"},
        {"ParameterKey": "IdentityProviderCidr", "DefaultValue": ""},
        {"ParameterKey": "CodeBucket"}, {"ParameterKey": "GitCommit"}]
    stacks.changes = cloned_host_takes_bundles()

    def run(operation, *flags):
        args = update.argparse.Namespace(
            operation=operation, config=path, state=state, stack="host", set=[],
            current_template="--current-template" in flags,
            allow_instance_change="--allow-instance-change" in flags,
            allow_replace=[flags[at + 1] for at, flag in enumerate(flags)
                           if flag == "--allow-replace"],
            template_file=None, replace_role_policy=[])
        args.set = [flags[at + 1] for at, flag in enumerate(flags) if flag == "--set"]
        return update.run(args, stacks, stacks.ec2,
                          SimpleNamespace(upload_file=lambda *a, **kw: None), stacks)

    return SimpleNamespace(run=run, stacks=stacks, update=update, config=path)


def test_a_host_that_cloned_takes_the_template_with_the_two_new_values_and_one_restart(
        cloned, capsys):
    assert cloned.run("apply", "--current-template", *BUNDLES) == 1
    assert "Instance: its UserData changes" in capsys.readouterr().err
    cloned.stacks.calls.clear()
    assert cloned.run("apply", "--current-template", *BUNDLES, "--allow-instance-change") == 0
    assert cloned.stacks.calls[:2] == ["create", "execute"]
    assert "the host was stopped and started: instance i-host is running" in (
        capsys.readouterr().out)
    sent = {p["ParameterKey"]: p for p in cloned.stacks.requests[-1]["Parameters"]}
    # what the template gained is named; what it lost is not sent; the rest keeps its value
    assert sent["CodeBucket"]["ParameterValue"] == BUNDLES[1].partition("=")[2]
    assert sent["GitCommit"]["ParameterValue"] == BUNDLES[3].partition("=")[2]
    assert not set(CLONED) & set(sent)
    for key in ("EnvName", "AmiId", "AllowedCidr", "DataVolumeId", "InstanceType"):
        assert sent[key] == {"ParameterKey": key, "UsePreviousValue": True}


def test_a_first_boot_script_that_names_new_parameters_is_still_a_stop_and_start(
        cloned, capsys):
    """Two of the three UserData details are the new parameters' (ParameterReference),
    one is the template's own edit (DirectModification): all three are a restart, none a
    replacement of the instance. Which property changes, and what the resource type
    says of it, decides — not why its value changes."""
    for operation in ("plan", "apply"):
        cloned.stacks.calls.clear()
        assert cloned.run(operation, "--current-template", *BUNDLES) == 1
        out, err = capsys.readouterr()
        # the four rows CloudFormation listed, and one thing to say
        assert [line.split()[1] for line in out.splitlines() if line.startswith("  Modify")] == [
            "ElasticIpAssociation", "InstanceRole", "Instance", "PolicyPrincipalKey"]
        assert err.count("REFUSED:") == 1
        assert "Instance: its UserData changes" in err and "STOPS the host" in err
        assert "Pass --allow-instance-change" in err
        assert "REPLACE" not in err and "ElasticIpAssociation" not in err
        assert "--allow-replace" not in err
        assert cloned.stacks.calls == ["create", "delete"]
    assert cloned.run("plan", "--current-template", *BUNDLES, "--allow-instance-change") == 0
    out = capsys.readouterr().out
    assert "this update STOPS and STARTS the host" in out
    assert "4 change(s), none replaces the instance" in out


NEW_USER_DATA = [("UserData", "Conditionally", "Static", "ParameterReference", "GitCommit"),
                 ("UserData", "Conditionally", "Dynamic", "DirectModification", None),
                 ("UserData", "Conditionally", "Static", "ParameterReference", "CodeBucket")]


def _instance_row(details, replacement="Conditional", action="Modify"):
    return row("Instance", "AWS::EC2::Instance", action=action, replacement=replacement,
               details=details)


@pytest.mark.parametrize("spoil", [
    # an instance-store root IS replaced by a UserData change
    lambda stacks: setattr(stacks, "root_device", "instance-store"),
    # EC2 does not say what the root device is
    lambda stacks: setattr(stacks, "root_device", ""),
    # a parameter that names the image changes with it
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA, ("ImageId", "Always", "Static", "ParameterReference", "AmiId"),
        ("ImageId", "Always", "Dynamic", "DirectModification", None)])),
    # the same, and CloudFormation calls the row Conditional all the same
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA, ("ImageId", "Always", "Dynamic", "DirectModification", None)])),
    # another property that is replaced "conditionally" rides along
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA,
        ("NetworkInterfaces", "Conditionally", "Static", "ParameterReference", "AllowedCidr")])),
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA,
        ("InstanceType", "Conditionally", "Static", "ParameterReference", "InstanceType")])),
    # CloudFormation itself says the instance is replaced
    lambda stacks: stacks.changes.__setitem__(2, _instance_row(NEW_USER_DATA, "True")),
    # UserData is said to recreate always
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        ("UserData", "Always", "Static", "ParameterReference", "GitCommit")])),
    # its value hangs on another resource, or on a nested stack: not read as a restart
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA,
        ("UserData", "Conditionally", "Dynamic", "ResourceReference", "ElasticIp")])),
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        *NEW_USER_DATA,
        ("UserData", "Conditionally", "Dynamic", "ResourceAttribute", "InstanceRole.Arn")])),
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([
        ("UserData", "Conditionally", "Dynamic", "Automatic", None)])),
    # a detail that does not say where the change comes from, or whether it recreates
    lambda stacks: stacks.changes[2]["ResourceChange"]["Details"].append(
        {"Target": {"Attribute": "Properties", "Name": "UserData",
                    "RequiresRecreation": "Conditionally"}}),
    lambda stacks: stacks.changes[2]["ResourceChange"]["Details"].append(
        {"Target": {"Attribute": "Properties", "Name": "ImageId"},
         "ChangeSource": "ParameterReference", "CausingEntity": "AmiId"}),
    lambda stacks: stacks.changes[2]["ResourceChange"]["Details"].append(
        {"ChangeSource": "ParameterReference", "CausingEntity": "AmiId"}),
    # no detail at all
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([])),
    # the instance leaves the stack, or CloudFormation cannot say what happens to it
    lambda stacks: stacks.changes.__setitem__(2, _instance_row([], action="Remove")),
    lambda stacks: stacks.changes.__setitem__(2, _instance_row(NEW_USER_DATA, action="Dynamic")),
    # the row is of another logical id, of the instance's type
    lambda stacks: stacks.changes.append(row(
        "Second", "AWS::EC2::Instance", replacement="Conditional", details=NEW_USER_DATA)),
])
def test_what_really_replaces_the_instance_is_still_never_executed(cloned, capsys, spoil):
    """Reading the parameters' rows as a restart opens nothing else: every shape that
    replaces the instance — or that this script cannot read — is refused whatever is
    passed, in the recorded change set."""
    spoil(cloned.stacks)
    for operation in ("plan", "apply"):
        cloned.stacks.calls.clear()
        assert cloned.run(operation, "--current-template", *BUNDLES, "--allow-instance-change",
                          "--allow-replace", "Instance", "--allow-replace", "Second",
                          "--allow-replace", "ElasticIpAssociation") == 1
        assert "would REPLACE the instance" in capsys.readouterr().err
        assert cloned.stacks.calls == ["create", "delete"]


VOLUMES = ("Volumes", "Never", "Static", "DirectModification", None)


@pytest.mark.parametrize("instance", [
    # with the restart: CloudFormation attaches and detaches without any interruption,
    # so nothing in the row marks it — the row read as "UserData alone"
    lambda: _instance_row([*NEW_USER_DATA, VOLUMES]),
    # alone: "modified in place", which --allow-instance-change does not cover
    lambda: _instance_row([VOLUMES], replacement="False"),
    lambda: _instance_row([("Volumes", "Never", "Static", "ParameterReference", "DataVolumeId"),
                           ("Volumes", "Never", "Dynamic", "DirectModification", None)],
                          replacement="False"),
])
def test_what_is_attached_to_the_instance_is_never_changed(cloned, capsys, instance):
    """The data volume is attached through the Instance's
    `Volumes`, a property CloudFormation updates in place: "never touching what holds the
    data" is checked there, where it can be read."""
    cloned.stacks.changes[2] = instance()
    for operation in ("plan", "apply"):
        cloned.stacks.calls.clear()
        assert cloned.run(operation, "--current-template", *BUNDLES, "--allow-instance-change",
                          "--allow-replace", "Instance") == 1
        err = capsys.readouterr().err
        assert "would change what is ATTACHED to the instance (Volumes)" in err
        assert "Volumes (Never, " in err and "its UserData changes" not in err
        assert cloned.stacks.calls == ["create", "delete"]


def test_what_else_a_restart_modifies_in_place_is_said_with_it(cloned, capsys):
    cloned.stacks.changes[2] = _instance_row([
        *NEW_USER_DATA, ("IamInstanceProfile", "Never", "Static", "DirectModification", None)])
    cloned.stacks.changes[2]["ResourceChange"]["Details"].append(
        {"Target": {"Attribute": "Tags", "RequiresRecreation": "Never"},
         "Evaluation": "Static", "ChangeSource": "DirectModification"})
    said = "Modified in place with it: IamInstanceProfile, Tags"
    assert cloned.run("plan", "--current-template", *BUNDLES) == 1
    assert said in capsys.readouterr().err
    assert cloned.run("plan", "--current-template", *BUNDLES, "--allow-instance-change") == 0
    assert said in capsys.readouterr().out


def _raw(logical, kind, **fields):
    return {"ResourceChange": {"LogicalResourceId": logical, "ResourceType": kind, **fields}}


def _details(*rows):
    return row("x", "y", details=rows)["ResourceChange"]["Details"]


@pytest.mark.parametrize("instance", [
    # CloudFormation says the physical resource is replaced
    lambda: _raw("Instance", "AWS::EC2::Instance", Action="Modify", Replacement="Conditional",
                 PolicyAction="ReplaceAndDelete", Details=_details(*NEW_USER_DATA)),
    lambda: _raw("Instance", "AWS::EC2::Instance", Action="Modify", Replacement="False",
                 PolicyAction="ReplaceAndRetain", Details=_details(
                     ("Tags", "Never", "Static", "DirectModification", None))),
    # a Modify that does not say whether it replaces
    lambda: _raw("Instance", "AWS::EC2::Instance", Action="Modify", Details=_details(
        ("ImageId", "Always", "Static", "DirectModification", None))),
    # the restart's details under an action that is not a change in place
    lambda: _raw("Instance", "AWS::EC2::Instance", Action="Dynamic", Replacement="Conditional",
                 Details=_details(*NEW_USER_DATA)),
    # UserData named under another attribute than the properties
    lambda: _raw("Instance", "AWS::EC2::Instance", Action="Modify", Replacement="Conditional",
                 Details=[*_details(*NEW_USER_DATA), {
                     "Target": {"Attribute": "Metadata", "Name": "UserData",
                                "RequiresRecreation": "Conditionally"},
                     "Evaluation": "Static", "ChangeSource": "DirectModification"}]),
])
def test_an_instance_row_the_script_cannot_read_as_in_place_is_never_executed(
        cloned, capsys, instance):
    cloned.stacks.changes[2] = instance()
    assert cloned.run("apply", "--current-template", *BUNDLES, "--allow-instance-change",
                      "--allow-replace", "Instance") == 1
    assert "would REPLACE the instance" in capsys.readouterr().err
    assert cloned.stacks.calls == ["create", "delete"]


@pytest.mark.parametrize("association", [
    # a second cause of its own beside the reference
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
                details=[ADDRESS_FOLLOWS,
                         ("AllocationId", "Always", "Dynamic", "ResourceAttribute",
                          "ElasticIp.AllocationId")]),
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
                details=[ADDRESS_FOLLOWS,
                         ("AllocationId", "Conditionally", "Static", "DirectModification", None)]),
    # CloudFormation knows the value changes
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
                details=[("InstanceId", "Always", "Static", "ResourceReference", "Instance")]),
    # the name is the instance's, the source is not a reference to a resource
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
                details=[("InstanceId", "Always", "Dynamic", "ParameterReference", "Instance")]),
    # it says the association is replaced
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="True",
                details=[ADDRESS_FOLLOWS]),
    lambda: _raw("ElasticIpAssociation", "AWS::EC2::EIPAssociation", Action="Modify",
                 Replacement="Conditional", PolicyAction="ReplaceAndDelete",
                 Details=_details(ADDRESS_FOLLOWS)),
    # conditional, and nothing says why
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional"),
    lambda: row("ElasticIpAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
                details=[("InstanceId", "Never", "Dynamic", "ResourceReference", "Instance")]),
    # the reference under an action that is not a change in place
    lambda: _raw("ElasticIpAssociation", "AWS::EC2::EIPAssociation", Action="Dynamic",
                 Replacement="Conditional", Details=_details(ADDRESS_FOLLOWS)),
    # a Modify that does not say whether it replaces
    lambda: _raw("ElasticIpAssociation", "AWS::EC2::EIPAssociation", Action="Modify",
                 Details=_details(
                     ("AllocationId", "Always", "Static", "DirectModification", None))),
    # in place by its Replacement, replaced by its policy action
    lambda: _raw("ElasticIpAssociation", "AWS::EC2::EIPAssociation", Action="Modify",
                 Replacement="False", PolicyAction="ReplaceAndRetain", Details=[]),
])
def test_an_association_that_does_not_only_follow_the_instance_is_named(
        cloned, capsys, association):
    cloned.stacks.changes[0] = association()
    flags = ("--current-template", *BUNDLES, "--allow-instance-change")
    assert cloned.run("plan", *flags) == 1
    assert "Pass --allow-replace ElasticIpAssociation to" in capsys.readouterr().err
    assert cloned.run("plan", *flags, "--allow-replace", "ElasticIpAssociation") == 0


def test_a_refused_instance_row_says_what_the_change_set_listed(cloned, capsys):
    """A refusal names every detail the change set listed, so the operator sees which one
    the script did not take."""
    cloned.stacks.changes[2] = _instance_row([
        *NEW_USER_DATA, ("ImageId", "Always", "Static", "ParameterReference", "AmiId")])
    assert cloned.run("plan", "--current-template", *BUNDLES, "--allow-instance-change") == 1
    err = capsys.readouterr().err
    assert "would REPLACE the instance (Modify, replacement Conditional)" in err
    assert ("UserData (Conditionally, ParameterReference GitCommit), "
            "UserData (Conditionally, DirectModification), "
            "UserData (Conditionally, ParameterReference CodeBucket), "
            "ImageId (Always, ParameterReference AmiId)") in err


def test_only_what_names_the_instance_itself_follows_it(cloned, capsys):
    """A stop and start keeps the instance's id — what `Ref` gives — so what refers to it
    stays. An attribute of the instance (its public address, its DNS name) can change
    with a stop and start: a resource that hangs on one is named, like any other."""
    cloned.stacks.changes.append(row(
        "Record", "AWS::Route53::RecordSet", replacement="Conditional", details=[
            ("Name", "Always", "Dynamic", "ResourceAttribute", "Instance.PublicDnsName")]))
    assert cloned.run("plan", "--current-template", *BUNDLES, "--allow-instance-change") == 1
    err = capsys.readouterr().err
    assert "Pass --allow-replace Record to" in err and "ElasticIpAssociation" not in err
    # and a reference to a resource merely named like it does not follow it either
    cloned.stacks.changes[-1] = row(
        "Record", "AWS::Route53::RecordSet", replacement="Conditional", details=[
            ("Name", "Always", "Dynamic", "ResourceReference", "InstanceProfile")])
    assert cloned.run("plan", "--current-template", *BUNDLES, "--allow-instance-change") == 1
    assert "Pass --allow-replace Record to" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["Dynamic", "Import", "SyncWithActual", "Remove"])
def test_a_row_whose_action_is_not_a_change_in_place_is_allowed_by_name_only(
        cloned, capsys, action):
    """`Dynamic` is CloudFormation saying it cannot tell what it will do to the resource;
    such a row carries no `Replacement`, and does not pass unnamed."""
    entry = row("ConsoleSecurityGroup", "AWS::EC2::SecurityGroup", action=action)
    cloned.stacks.changes.append(entry)
    flags = ("--current-template", *BUNDLES, "--allow-instance-change")
    assert cloned.run("plan", *flags) == 1
    assert "Pass --allow-replace ConsoleSecurityGroup to" in capsys.readouterr().err
    assert cloned.run("plan", *flags, "--allow-replace", "ConsoleSecurityGroup") == 0


def test_the_way_back_to_a_template_that_cloned_is_the_same_restart(env, tmp_path, capsys):
    """The undo that step documents, and how a host made by this release is put on a
    template that clones, to rehearse the step: that first-boot script names GitRepoUrl
    and GitRef, which the stack is only now given. The rows are the forward change set's,
    mirrored — this direction has not been seen in a real change set."""
    path = tmp_path / "launchpad-cn-ec2-cloned.yaml"
    path.write_text("Description: the earlier release's host template\n")
    env.stacks.get_template_summary = lambda **_: {"Parameters": [
        {"ParameterKey": "EnvName"}, {"ParameterKey": "AmiId"},
        {"ParameterKey": "AllowedCidr"}, {"ParameterKey": "DataVolumeId"},
        {"ParameterKey": "InstanceType", "DefaultValue": "m7g.large"},
        {"ParameterKey": "IdentityProviderCidr", "DefaultValue": ""},
        {"ParameterKey": "GitRepoUrl"}, {"ParameterKey": "GitRef"},
        {"ParameterKey": "GitCloneTimeout", "DefaultValue": "1800"},
        {"ParameterKey": "GitDeployKeyParameter", "DefaultValue": ""}]}
    env.stacks.changes = [
        row("HostAddressAssociation", "AWS::EC2::EIPAssociation", replacement="Conditional",
            details=[ADDRESS_FOLLOWS]),
        row("InstanceRole", "AWS::IAM::Role", details=[
            ("Policies", "Never", "Dynamic", "DirectModification", None)]),
        row("Instance", "AWS::EC2::Instance", replacement="Conditional", details=[
            ("UserData", "Conditionally", "Static", "ParameterReference", "GitRepoUrl"),
            ("UserData", "Conditionally", "Dynamic", "DirectModification", None),
            ("UserData", "Conditionally", "Static", "ParameterReference", "GitRef")]),
        row("PolicyPrincipalKey", "AWS::KMS::Key", details=[
            ("KeyPolicy", "Never", "Dynamic", "ResourceAttribute", "InstanceRole.Arn")]),
    ]
    flags = ("--template-file", path, "--set", f"GitRepoUrl={CLONED['GitRepoUrl']}",
             "--set", f"GitRef={CLONED['GitRef']}")
    assert env.run("plan", "host", *flags) == 1
    err = capsys.readouterr().err
    assert err.count("REFUSED:") == 1 and "Instance: its UserData changes" in err
    assert env.run("apply", "host", *flags, "--allow-instance-change") == 0
    assert "the host was stopped and started: instance i-host is running" in (
        capsys.readouterr().out)
    sent = {p["ParameterKey"]: p.get("ParameterValue", "previous")
            for p in env.stacks.requests[-1]["Parameters"]}
    assert sent["GitRef"] == "main" and "GitCloneTimeout" not in sent


def test_the_new_values_are_asked_for_by_name_and_nothing_else_rides_along(cloned):
    with pytest.raises(cloned.update.Refused) as refusal:
        cloned.run("apply", "--current-template", "--allow-instance-change")
    assert "requires a parameter the stack does not have (CodeBucket)" in str(refusal.value)
    assert "--set CodeBucket=<what docs/cn/interfaces/deploy.md §8.1 says for it>" in str(
        refusal.value)
    # a new template does not make the fixed parameters settable
    with pytest.raises(cloned.update.Refused, match="AmiId is not changed in place"):
        cloned.run("apply", "--current-template", *BUNDLES, "--set", "AmiId=ami-other")
    # and without one, the two are not parameters of the stack at all
    with pytest.raises(cloned.update.Refused, match="CodeBucket is not changed in place"):
        cloned.run("apply", *BUNDLES)
    assert cloned.stacks.calls == []


def test_an_environment_whose_host_cloned_still_changes_its_parameters_in_place(cloned):
    """Its config is read as it was written — the state file is bound to it — and without
    a new template the stack keeps the one it has, parameters and all."""
    cloned.stacks.changes = [change("ConsoleSecurityGroup")]
    assert cloned.run("apply", "--set", "AllowedCidr=198.51.100.0/24") == 0
    request = cloned.stacks.requests[-1]
    assert request["UsePreviousTemplate"] is True
    sent = {p["ParameterKey"]: p for p in request["Parameters"]}
    assert sent["AllowedCidr"]["ParameterValue"] == "198.51.100.0/24"
    for key in (*CLONED, "EnvName", "AmiId", "DataVolumeId"):
        assert sent[key] == {"ParameterKey": key, "UsePreviousValue": True}


def test_a_cloned_hosts_config_is_not_one_to_create_a_host_from(cloned):
    with pytest.raises(ValueError, match="GitDeployKeyParameter, GitRef, GitRepoUrl: not a "
                                         "parameter of the host template"):
        cloned.update.deploy_cn.read_config(cloned.config)
