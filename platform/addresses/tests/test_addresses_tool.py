"""addresses.py against a stand-in for the AWS CLI: no AWS call is made.

What matters here is what the tool refuses and what it never does: no default target,
nothing read or changed in another account, a stack created at most once and never
updated or deleted, termination protection on before anything is reported as ready,
and the addresses written only as the variables the two products read.
"""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]

_spec = importlib.util.spec_from_file_location("addresses_under_test", HERE / "addresses.py")
addresses = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(addresses)

ACCOUNT = "123456789012"
REGION = "cn-northwest-1"
STACK = "lpcoa-v3-addresses"
TARGET = ["--stack-name", STACK, "--region", REGION, "--account-id", ACCOUNT]
# Documentation addresses (RFC 5737), never real ones.
ENTRY = {"AllocationId": "eipalloc-0aaaaaaaaaaaaaaa1", "PublicIp": "203.0.113.10"}
CONSOLE = {"AllocationId": "eipalloc-0bbbbbbbbbbbbbbb2", "PublicIp": "203.0.113.20"}
HOST = {"AllocationId": "eipalloc-0ccccccccccccccc3", "PublicIp": "203.0.113.30"}
WRITES = {"create-stack", "update-termination-protection", "create-change-set", "execute-change-set",
          "delete-change-set"}
CHANGE_SET = "lpcoa-add-host-address"


class FakeAws:
    """The few AWS CLI calls the tool makes, over one account's state."""

    def __init__(self, *, account=ACCOUNT):
        self.account = account
        self.stack = None
        self.addresses = []
        self.calls = []
        self.create_fails = False
        self.status_after_create = "CREATE_COMPLETE"  # what the stack is when the wait returns
        self.wait_error = None  # the wait itself fails with this message, whatever the stack is
        self.quota = 10  # the region's Elastic IP quota
        self.others = 0  # Elastic IPs of the account that are not this stack's
        self.change_set = None  # the change set add-host-address made, while it exists
        # what the change set would do; a test replaces it to play an update that does more
        self.changes = [{"Action": "Add", "LogicalResourceId": "HostAddress", "ResourceType": "AWS::EC2::EIP"}]
        self.update_fails = False

    # -- state helpers ---------------------------------------------------------------
    def deployed(self, *, protected=True, entry_port="8443", console_port="8443", name=STACK, host=True):
        """The stack `deploy` leaves; ``host=False`` is an addresses stack without the host's address."""
        self.addresses = [
            {**ENTRY, "Tags": [{"Key": "Name", "Value": f"{name}-coa-entry"}]},
            {**CONSOLE, "Tags": [{"Key": "Name", "Value": f"{name}-launchpad-console"}]},
            *([{**HOST, "Tags": [{"Key": "Name", "Value": f"{name}-launchpad-host"}]}] if host else []),
        ]
        self.stack = {
            "StackName": name, "StackStatus": "CREATE_COMPLETE",
            "EnableTerminationProtection": protected,
            "Parameters": [
                {"ParameterKey": "EntryPort", "ParameterValue": entry_port},
                {"ParameterKey": "ConsolePort", "ParameterValue": console_port},
            ],
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in {
                "EntryIpAddress": ENTRY["PublicIp"], "EntryAllocationId": ENTRY["AllocationId"],
                "EntryOrigin": f"https://{ENTRY['PublicIp']}:{entry_port}",
                "ConsoleIpAddress": CONSOLE["PublicIp"],
                "ConsoleAllocationId": CONSOLE["AllocationId"],
                "LaunchpadOrigin": f"https://{CONSOLE['PublicIp']}:{console_port}",
                **({"HostIpAddress": HOST["PublicIp"], "HostAllocationId": HOST["AllocationId"]} if host else {}),
            }.items()],
        }
        return self

    def add_host(self):
        name = self.stack["StackName"]
        self.addresses.append({**HOST, "Tags": [{"Key": "Name", "Value": f"{name}-launchpad-host"}]})
        self.stack["Outputs"] += [
            {"OutputKey": "HostIpAddress", "OutputValue": HOST["PublicIp"]},
            {"OutputKey": "HostAllocationId", "OutputValue": HOST["AllocationId"]},
        ]

    @property
    def operations(self):
        return [call[1] for call in self.calls]

    @property
    def writes(self):
        return [operation for operation in self.operations if operation in WRITES]

    # -- the CLI -----------------------------------------------------------------------
    def __call__(self, *arguments):
        self.calls.append(arguments)
        service, operation = arguments[0], arguments[1]

        def option(name):
            return arguments[arguments.index(name) + 1]

        def done(payload=None, *, code=0, stderr=""):
            text = "" if payload is None else json.dumps(payload)
            return subprocess.CompletedProcess(arguments, code, text, stderr)

        # every call names the region: in the China partition a call without it fails
        assert option("--region") == REGION, arguments
        if (service, operation) == ("sts", "get-caller-identity"):
            return done({"Account": self.account})
        if operation == "describe-stacks":
            if self.stack is None or self.stack["StackName"] != option("--stack-name"):
                return done(code=254, stderr=f"Stack with id {option('--stack-name')} does not exist")
            return done({"Stacks": [self.stack]})
        if operation == "create-stack":
            assert self.stack is None, "create-stack on an existing stack"
            parameters = dict(
                pair.removeprefix("ParameterKey=").split(",ParameterValue=")
                for pair in arguments if pair.startswith("ParameterKey=")
            )
            self.deployed(protected=False, entry_port=parameters["EntryPort"],
                          console_port=parameters["ConsolePort"], name=option("--stack-name"))
            status = "ROLLBACK_COMPLETE" if self.create_fails else self.status_after_create
            if status != "CREATE_COMPLETE":
                # As CloudFormation reports a stack that is not complete: it keeps the parameters
                # it was created with, and has no outputs and no addresses (yet, or any more).
                self.stack.update(StackStatus=status, Outputs=[])
                self.addresses = []
            return done({"StackId": "stack-id"})
        if operation == "get-service-quota":
            assert (option("--service-code"), option("--quota-code")) == ("ec2", "L-0263D0A3")
            return done({"Quota": {"Value": float(self.quota)}} if self.quota is not None else {})
        if operation == "create-change-set":
            assert self.stack is not None and self.change_set is None
            assert option("--change-set-type") == "UPDATE"
            self.change_set = option("--change-set-name")
            return done({"Id": "change-set-id"})
        if operation == "describe-change-set":
            assert option("--change-set-name") == self.change_set
            return done({"Status": "CREATE_COMPLETE", "Changes": [{"ResourceChange": c} for c in self.changes]})
        if operation == "delete-change-set":
            assert option("--change-set-name") == self.change_set
            self.change_set = None
            return done()
        if operation == "execute-change-set":
            assert option("--change-set-name") == self.change_set
            self.change_set = None
            if self.update_fails:
                self.stack["StackStatus"] = "UPDATE_ROLLBACK_COMPLETE"
            else:
                self.stack["StackStatus"] = "UPDATE_COMPLETE"
                self.add_host()
            return done()
        if operation == "wait" and arguments[2] == "change-set-create-complete":
            return done()
        if operation == "wait" and arguments[2] == "stack-update-complete":
            if self.stack["StackStatus"] != "UPDATE_COMPLETE":
                return done(code=255, stderr="Waiter StackUpdateComplete failed.")
            return done()
        if operation == "wait":
            assert arguments[2] == "stack-create-complete"
            if self.wait_error:
                return done(code=255, stderr=self.wait_error)
            if self.stack["StackStatus"] != "CREATE_COMPLETE":
                return done(code=255, stderr="Waiter StackCreateComplete failed.")
            return done()
        if operation == "update-termination-protection":
            assert "--enable-termination-protection" in arguments
            self.stack["EnableTerminationProtection"] = True
            return done({"StackId": "stack-id"})
        if operation == "describe-addresses" and "--allocation-ids" not in arguments:
            return done({"Addresses": self.addresses + [{"AllocationId": f"other-{n}"} for n in range(self.others)]})
        if operation == "describe-addresses":
            start = arguments.index("--allocation-ids") + 1
            wanted = [a for a in arguments[start:] if a.startswith("eipalloc-")]
            return done({"Addresses": [a for a in self.addresses if a["AllocationId"] in wanted]})
        raise AssertionError(f"unexpected AWS call: {arguments}")


def run(aws, *argv):
    return addresses.main(list(argv), aws=aws)


# ── the target is always explicit ────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["plan", "deploy", "verify", "vars"])
def test_nothing_has_a_default_target(command, capsys):
    for missing in ("--stack-name", "--region", "--account-id"):
        argv = [command, *TARGET, *(["--output", "/tmp/unused"] if command == "vars" else [])]
        at = argv.index(missing)
        del argv[at:at + 2]
        aws = FakeAws()
        with pytest.raises(SystemExit):
            run(aws, *argv)
        assert aws.calls == []
    assert "required" in capsys.readouterr().err


@pytest.mark.parametrize("name", [
    "coa-dev-identity", "coa3-v3-identity", "launchpad-cn-console-nlb-v3", "launchpad-base",
    "lpcoa-v3", "lpcoa--addresses", "lpcoa-V3-addresses", "lpcoa-v3-addresses-old", "addresses",
    "lpcoa-v3-buildhost", "",
])
def test_only_an_integration_layer_addresses_stack_name_is_accepted(name, capsys):
    aws = FakeAws().deployed()
    assert run(aws, "deploy", "--stack-name", name, "--region", REGION, "--account-id", ACCOUNT) == 1
    assert aws.calls == []
    assert "lpcoa-<environment>-addresses" in capsys.readouterr().err


@pytest.mark.parametrize(("name", "region", "why"), [
    ("lpcoa-default-addresses", REGION, "launchpad_env.not_live"),  # a frozen Launchpad environment name
    ("lpcoa-v3-addresses", "us-east-1", "region.shape"),            # nothing is deployed outside China
    ("lpcoa-v3-addresses", "cn-northwest", "region.shape"),
    ("lpcoa-2x-addresses", REGION, "coa_env.shape"),                # it is the COA environment name too
])
@pytest.mark.parametrize("command", ["plan", "deploy", "verify", "vars"])
def test_a_frozen_environment_or_another_partition_is_refused_before_any_aws_call(command, name, region, why, capsys):
    aws = FakeAws().deployed(name=name)
    extra = ["--output", "/tmp/unused"] if command == "vars" else []
    assert run(aws, command, "--stack-name", name, "--region", region, "--account-id", ACCOUNT, *extra) == 1
    assert aws.calls == []
    assert why in capsys.readouterr().err


def test_a_renamed_rule_of_the_wiring_tool_is_not_read_as_nothing_refused(monkeypatch, capsys):
    monkeypatch.setattr(addresses.guard, "static_checks", lambda ids: [])
    aws = FakeAws()
    assert run(aws, "plan", *TARGET) == 1
    assert aws.calls == []
    assert "no longer has the rule" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["lpcoa-v3-addresses", "lpcoa-demo-addresses", "lpcoa-t1-addresses"])
def test_the_stack_name_carries_the_environment(name):
    aws = FakeAws()
    assert run(aws, "deploy", "--stack-name", name, "--region", REGION, "--account-id", ACCOUNT) == 0
    assert aws.stack["StackName"] == name
    assert [a["Tags"][0]["Value"] for a in aws.addresses] == [
        f"{name}-coa-entry", f"{name}-launchpad-console", f"{name}-launchpad-host",
    ]


@pytest.mark.parametrize("command", ["plan", "deploy", "verify", "vars"])
def test_credentials_of_another_account_stop_before_anything_is_read(command, tmp_path, capsys):
    aws = FakeAws(account="999999999999").deployed()
    extra = ["--output", str(tmp_path / "addresses.env")] if command == "vars" else []
    assert run(aws, command, *TARGET, *extra) == 1
    assert aws.operations == ["get-caller-identity"]
    assert not (tmp_path / "addresses.env").exists()
    assert "do not belong to --account-id" in capsys.readouterr().err
    assert run(FakeAws(), "plan", "--stack-name", STACK, "--region", REGION, "--account-id", "v3") == 1


# ── plan and deploy ──────────────────────────────────────────────────────────────


def test_plan_reads_only(capsys):
    aws = FakeAws()
    assert run(aws, "plan", *TARGET) == 0
    assert aws.writes == []
    assert "would create it" in capsys.readouterr().out
    aws.deployed()
    assert run(aws, "plan", *TARGET) == 0
    assert aws.writes == []


def test_deploy_creates_the_stack_once_then_turns_protection_on_and_verifies(capsys):
    aws = FakeAws()
    assert run(aws, "deploy", *TARGET) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    create = next(call for call in aws.calls if call[1] == "create-stack")
    # The whole command line, not a few of its arguments: what is NOT there matters as much.
    # No --disable-rollback and no --on-failure: a failed creation must roll back, which is
    # what releases the addresses. No --enable-termination-protection: protection comes
    # after the stack is complete, so a failed creation stays deletable.
    assert create == (
        "cloudformation", "create-stack", "--stack-name", STACK,
        "--region", REGION, "--template-body", f"file://{HERE / 'addresses.yaml'}",
        "--parameters", "ParameterKey=EntryPort,ParameterValue=8443", "ParameterKey=ConsolePort,ParameterValue=8443",
        "--tags", "Key=lpcoa:component,Value=addresses",
        "--output", "json",
    )  # fmt: skip
    assert aws.operations.index("wait") < aws.operations.index("update-termination-protection")
    assert aws.stack["EnableTerminationProtection"] is True
    out = capsys.readouterr().out
    assert "termination protection on" in out
    assert "https://203.0.113.10:8443" in out and "https://203.0.113.20:8443" in out
    assert f"{HOST['PublicIp']}  ({HOST['AllocationId']})" in out
    # a second run changes nothing
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET) == 0
    assert aws.writes == []


def test_deploy_only_turns_protection_on_for_a_stack_that_exists():
    aws = FakeAws().deployed(protected=False)
    assert run(aws, "deploy", *TARGET) == 0
    assert aws.writes == ["update-termination-protection"]


def test_a_failed_creation_is_reported_and_not_protected(capsys):
    aws = FakeAws()
    aws.create_fails = True
    assert run(aws, "deploy", *TARGET) == 1
    assert aws.writes == ["create-stack"]
    err = capsys.readouterr().err
    assert "was not created: it is ROLLBACK_COMPLETE" in err and "its addresses were released" in err
    assert "delete this failed stack" in err
    # Deleting is not something the deployment's own policy files allow: the message says what does.
    assert "cloudformation:DeleteStack" in err and "integration/deploy/iam/lpcoa-uninstall-1.json" in err
    assert (REPO / "integration/deploy/iam/lpcoa-uninstall-1.json").is_file()
    # The leftover is neither adopted nor replaced by a later run. It has the parameters it was
    # created with, like a real rolled-back stack: only its status says it is not ours to finish.
    assert aws.stack["StackStatus"] == "ROLLBACK_COMPLETE"
    assert {p["ParameterKey"]: p["ParameterValue"] for p in aws.stack["Parameters"]} == {
        "EntryPort": "8443", "ConsolePort": "8443",
    }  # fmt: skip
    aws.calls.clear()
    assert run(aws, "deploy", *TARGET) == 1
    assert aws.writes == [], "protection on a failed stack would keep it from being deleted"
    assert aws.stack["EnableTerminationProtection"] is False
    assert "is ROLLBACK_COMPLETE; this tool only creates the stack" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "CREATE_FAILED", "DELETE_FAILED",
                                    "CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "REVIEW_IN_PROGRESS"])
def test_a_stack_that_is_not_complete_is_never_protected_or_taken_over(status, capsys):
    aws = FakeAws().deployed(protected=False)
    aws.stack["StackStatus"] = status
    assert run(aws, "deploy", *TARGET) == 1
    assert aws.writes == []
    assert f"is {status}; this tool only creates the stack" in capsys.readouterr().err


def test_a_wait_that_fails_over_a_stack_that_is_complete_goes_on_to_protect_it(capsys):
    """Expired credentials, throttling or the waiter giving up are not a failed creation."""
    aws = FakeAws()
    aws.wait_error = "Unable to locate credentials"
    assert run(aws, "deploy", *TARGET) == 0
    assert aws.writes == ["create-stack", "update-termination-protection"]
    assert aws.stack["EnableTerminationProtection"] is True
    captured = capsys.readouterr()
    assert "Unable to locate credentials" in captured.out and "CREATE_COMPLETE: going on" in captured.out
    # deleting it now would leave two addresses nobody manages: nothing says to
    assert "delete" not in captured.out + captured.err


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_FAILED"])
def test_a_wait_that_fails_over_an_unsettled_stack_says_to_look_not_to_delete(status, capsys):
    aws = FakeAws()
    aws.status_after_create = status
    aws.wait_error = "Waiter StackCreateComplete failed: Max attempts exceeded"
    assert run(aws, "deploy", *TARGET) == 1
    assert aws.writes == ["create-stack"]
    err = capsys.readouterr().err
    assert f"is {status}" in err and "Max attempts exceeded" in err
    assert "Do not delete it" in err and "Run `plan`" in err
    assert "delete this failed stack" not in err and "was not created" not in err


def test_a_stack_that_cannot_be_read_back_after_the_wait_is_reported_with_what_to_do(capsys):
    aws = FakeAws()
    aws.wait_error = "Rate exceeded"
    read = aws.__call__

    def vanishing(*arguments):
        result = read(*arguments)
        if arguments[1] == "wait":
            aws.stack = None
        return result

    assert addresses.main(["deploy", *TARGET], aws=vanishing) == 1
    assert aws.writes == ["create-stack"]
    err = capsys.readouterr().err
    assert "cannot be read back" in err and "Rate exceeded" in err and "Run `plan`" in err


def test_deploy_never_changes_the_ports_of_an_existing_stack(capsys):
    aws = FakeAws().deployed()
    assert run(aws, "deploy", *TARGET, "--console-port", "9443") == 1
    assert aws.writes == []
    assert "does not change them" in capsys.readouterr().err


def test_no_command_deletes_a_stack_or_releases_an_address_and_only_one_updates(tmp_path):
    source = (HERE / "addresses.py").read_text()
    for forbidden in ("update-stack", "delete-stack", "release-address", "disassociate-address",
                      "--disable-termination-protection", "--no-enable-termination-protection"):
        assert forbidden not in source, forbidden
    # the one update there is goes through a change set, and one function makes it
    assert source.count('"create-change-set"') == 1 and source.count('"execute-change-set"') == 1
    aws = FakeAws()
    run(aws, "deploy", *TARGET)
    run(aws, "verify", *TARGET, "--expect-unassociated")
    run(aws, "vars", *TARGET, "--output", str(tmp_path / "addresses.env"))
    run(aws, "plan", *TARGET)
    assert set(aws.operations) <= {
        "get-caller-identity", "describe-stacks", "describe-addresses", "wait",
        "create-stack", "update-termination-protection",
    }


# ── verify ───────────────────────────────────────────────────────────────────────


def test_verify_passes_on_the_stack_deploy_leaves():
    aws = FakeAws().deployed()
    assert run(aws, "verify", *TARGET, "--expect-unassociated") == 0
    assert aws.writes == []


def _broken(change):
    aws = FakeAws().deployed()
    change(aws)
    return aws


@pytest.mark.parametrize("change,flags,message", [
    (lambda a: setattr(a, "stack", None), [], "does not exist"),
    (lambda a: a.stack.update(StackStatus="ROLLBACK_COMPLETE"), [], "not complete"),
    (lambda a: a.stack.update(EnableTerminationProtection=False), [], "termination protection is off"),
    (lambda a: a.stack.update(Outputs=a.stack["Outputs"][:3]), [], "not from addresses.yaml"),
    (lambda a: a.addresses.pop(), [], "is not in this account and region"),
    (lambda a: a.addresses[0].update(PublicIp="203.0.113.99"), [], "not the address the stack reports"),
    (lambda a: a.addresses[1].update(Tags=[{"Key": "Name", "Value": "something-else"}]), [],
     "the Name tag is 'something-else'"),
    (lambda a: a.addresses[1].update(Tags=[]), [], "the Name tag is None"),
    (lambda a: a.addresses[0].update(AssociationId="eipassoc-1"), ["--expect-unassociated"],
     "already associated"),
    (lambda a: [o.update(OutputValue=ENTRY["PublicIp"]) for o in a.stack["Outputs"]
                if o["OutputKey"] == "ConsoleIpAddress"], [], "the same address"),
    # the host's address is checked like the other two
    (lambda a: a.addresses[2].update(PublicIp="203.0.113.99"), [], "not the address the stack reports"),
    (lambda a: a.addresses[2].update(Tags=[]), [], "lpcoa-v3-addresses-launchpad-host: the Name tag is None"),
    (lambda a: a.addresses[2].update(AssociationId="eipassoc-3"), ["--expect-unassociated"],
     "lpcoa-v3-addresses-launchpad-host: the address is already associated"),
    (lambda a: [o.update(OutputValue=CONSOLE["PublicIp"]) for o in a.stack["Outputs"]
                if o["OutputKey"] == "HostIpAddress"], [], "the same address"),
    (lambda a: [o.update(OutputValue=CONSOLE["AllocationId"]) for o in a.stack["Outputs"]
                if o["OutputKey"] == "HostAllocationId"], [], "the same address"),
    (lambda a: a.stack.update(Outputs=a.stack["Outputs"][:-1]), [], "no output HostAllocationId but has its pair"),
])
def test_verify_names_what_is_wrong_and_changes_nothing(change, flags, message, capsys):
    aws = _broken(change)
    assert run(aws, "verify", *TARGET, *flags) == 1
    assert aws.writes == []
    assert message in capsys.readouterr().err


def test_an_address_in_use_is_expected_once_the_products_are_deployed():
    aws = _broken(lambda a: a.addresses[0].update(AssociationId="eipassoc-1"))
    assert run(aws, "verify", *TARGET) == 0


# ── vars ─────────────────────────────────────────────────────────────────────────


def test_vars_writes_the_names_the_two_products_read(tmp_path):
    aws = FakeAws().deployed()
    output = tmp_path / "out" / "addresses.env"
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    assert aws.writes == []
    lines = output.read_text().splitlines()
    assert all(line.startswith("#") for line in lines[:2])
    assert dict(line.split("=", 1) for line in lines[2:]) == {
        "SCL_ENTRY_EIP_ALLOCATION_ID": ENTRY["AllocationId"],
        "SCL_ENTRY_IP_ADDRESS": ENTRY["PublicIp"],
        "SCL_LAUNCHPAD_ORIGIN": "https://203.0.113.20:8443",
        "SCL_LAUNCHPAD_HOST_ADDRESS": HOST["PublicIp"],
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID": CONSOLE["AllocationId"],
        "LPCOA_CONSOLE_IP_ADDRESS": CONSOLE["PublicIp"],
        "LPCOA_ENTRY_ORIGIN": "https://203.0.113.10:8443",
        "LPCOA_HOST_EIP_ALLOCATION_ID": HOST["AllocationId"],
    }
    # the same stack again: nothing to do
    before = output.read_text()
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    assert output.read_text() == before


def test_vars_refuses_to_replace_a_file_that_names_other_addresses(tmp_path, capsys):
    output = tmp_path / "addresses.env"
    assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(output)) == 0
    before = output.read_text()
    moved = FakeAws().deployed()
    moved.addresses[0]["PublicIp"] = "203.0.113.77"
    for item in moved.stack["Outputs"]:
        item["OutputValue"] = item["OutputValue"].replace(ENTRY["PublicIp"], "203.0.113.77")
    assert run(moved, "vars", *TARGET, "--output", str(output)) == 1
    assert output.read_text() == before
    assert "never change" in capsys.readouterr().err


def test_vars_writes_nothing_for_a_stack_that_does_not_verify(tmp_path):
    output = tmp_path / "addresses.env"
    aws = _broken(lambda a: a.stack.update(EnableTerminationProtection=False))
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 1
    assert not output.exists()


def test_vars_refuses_a_path_inside_a_repository(tmp_path, capsys):
    (tmp_path / "checkout" / ".git").mkdir(parents=True)
    output = tmp_path / "checkout" / "deploy" / "addresses.env"
    assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(output)) == 1
    assert not output.exists()
    assert "inside a git repository" in capsys.readouterr().err
    # and the real checkout this test runs from
    inside = HERE / "addresses.env"
    assert run(FakeAws().deployed(), "vars", *TARGET, "--output", str(inside)) == 1
    assert not inside.exists()


# ── the names the tool emits are the names the products read ─────────────────────


def test_the_coa_variables_are_the_ones_the_identity_stack_names():
    identity = (REPO / "coa/infra/lib/stacks/foundation/identity-stack.ts").read_text()
    emitted = addresses.variables(FakeAws().deployed().stack)
    for variable in ("SCL_ENTRY_EIP_ALLOCATION_ID", "SCL_ENTRY_IP_ADDRESS", "SCL_LAUNCHPAD_ORIGIN",
                     "SCL_LAUNCHPAD_HOST_ADDRESS"):
        assert variable in emitted
        assert variable in identity, variable


def test_the_outputs_the_tool_reads_are_the_templates():
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    template = yaml.load((HERE / "addresses.yaml").read_text(), Loader=Loader)
    assert set(template["Outputs"]) == set(addresses.OUTPUTS) | set(addresses.HOST_OUTPUTS)
    assert addresses.HOST_RESOURCE in template["Resources"]
    assert set(template["Parameters"]) == {"EntryPort", "ConsolePort"}


# ── an addresses stack without the host's address ────────────────────────────────
# Two addresses; the Launchpad host stack owns its address. No command may break on such a
# stack or change it by itself.


def without_the_hosts_address():
    return FakeAws().deployed(host=False)


def test_every_reading_command_accepts_a_stack_without_the_hosts_address_and_says_so(tmp_path, capsys):
    aws = without_the_hosts_address()
    assert run(aws, "verify", *TARGET) == 0
    assert run(aws, "plan", *TARGET) == 0
    assert run(aws, "deploy", *TARGET) == 0  # exists: only checked
    assert aws.writes == []
    out = capsys.readouterr().out
    assert "Launchpad host:    not in this stack: the Launchpad host stack owns its address." in out and "add-host-address" in out


def test_vars_of_such_a_stack_are_the_six_lines_they_always_were(tmp_path):
    output = tmp_path / "addresses.env"
    assert run(without_the_hosts_address(), "vars", *TARGET, "--output", str(output)) == 0
    names = [line.split("=", 1)[0] for line in output.read_text().splitlines()[2:]]
    assert names == [
        "SCL_ENTRY_EIP_ALLOCATION_ID", "SCL_ENTRY_IP_ADDRESS", "SCL_LAUNCHPAD_ORIGIN",
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID", "LPCOA_CONSOLE_IP_ADDRESS", "LPCOA_ENTRY_ORIGIN",
    ]


def test_add_host_address_adds_the_one_address_through_a_change_set_it_read(tmp_path, capsys):
    aws = without_the_hosts_address()
    output = tmp_path / "addresses.env"
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    aws.calls.clear()
    assert run(aws, "add-host-address", *TARGET) == 0
    assert aws.writes == ["create-change-set", "execute-change-set"]
    create = next(call for call in aws.calls if call[1] == "create-change-set")
    # The whole command line: the ports keep their values, no tag and no capability is given.
    assert create == (
        "cloudformation", "create-change-set", "--stack-name", STACK,
        "--change-set-name", CHANGE_SET, "--change-set-type", "UPDATE", "--region", REGION,
        "--template-body", f"file://{HERE / 'addresses.yaml'}",
        "--parameters", "ParameterKey=EntryPort,UsePreviousValue=true", "ParameterKey=ConsolePort,UsePreviousValue=true",
        "--output", "json",
    )  # fmt: skip
    assert aws.operations.index("describe-change-set") < aws.operations.index("execute-change-set")
    assert aws.operations.index("get-service-quota") < aws.operations.index("create-change-set")
    assert f"{HOST['PublicIp']}  ({HOST['AllocationId']})" in capsys.readouterr().out
    assert aws.stack["EnableTerminationProtection"] is True
    # the variables file of before gains the two lines; the six it had are unchanged
    before = output.read_text().splitlines()
    assert run(aws, "vars", *TARGET, "--output", str(output)) == 0
    after = output.read_text().splitlines()
    assert set(before) < set(after)
    assert {line.split("=", 1)[0] for line in set(after) - set(before)} == {
        "SCL_LAUNCHPAD_HOST_ADDRESS", "LPCOA_HOST_EIP_ALLOCATION_ID",
    }
    # again: nothing to add
    aws.calls.clear()
    assert run(aws, "add-host-address", *TARGET) == 0
    assert aws.writes == []


@pytest.mark.parametrize("changes", [
    [],
    [{"Action": "Add", "LogicalResourceId": "HostAddress", "ResourceType": "AWS::EC2::EIP"},
     {"Action": "Modify", "LogicalResourceId": "EntryAddress", "ResourceType": "AWS::EC2::EIP"}],
    [{"Action": "Remove", "LogicalResourceId": "ConsoleAddress", "ResourceType": "AWS::EC2::EIP"}],
    [{"Action": "Add", "LogicalResourceId": "HostAddress", "ResourceType": "AWS::EC2::Instance"}],
    [{"Action": "Modify", "LogicalResourceId": "HostAddress", "ResourceType": "AWS::EC2::EIP"}],
])
def test_an_update_that_is_anything_but_the_one_addition_is_never_executed(changes, capsys):
    aws = without_the_hosts_address()
    aws.changes = changes
    assert run(aws, "add-host-address", *TARGET) == 1
    assert aws.writes == ["create-change-set", "delete-change-set"]
    assert aws.change_set is None
    assert "was not executed" in capsys.readouterr().err
    assert run(aws, "verify", *TARGET) == 0


@pytest.mark.parametrize("quota,others,message", [
    (10, 8, "no Elastic IP left"),   # 2 of the stack + 8 others = the quota
    (2, 0, "no Elastic IP left"),
    (None, 0, "cannot be read"),
])
def test_add_host_address_stops_before_the_update_when_the_quota_has_no_room(quota, others, message, capsys):
    aws = without_the_hosts_address()
    aws.quota, aws.others = quota, others
    assert run(aws, "add-host-address", *TARGET) == 1
    assert aws.writes == []
    assert message in capsys.readouterr().err
    assert aws.stack["StackStatus"] == "CREATE_COMPLETE"


def test_one_address_of_headroom_is_enough():
    aws = without_the_hosts_address()
    aws.quota, aws.others = 10, 7
    assert run(aws, "add-host-address", *TARGET) == 0


def test_a_rolled_back_addition_is_reported_and_leaves_a_stack_every_command_still_accepts(capsys):
    aws = without_the_hosts_address()
    aws.update_fails = True
    assert run(aws, "add-host-address", *TARGET) == 1
    err = capsys.readouterr().err
    assert "UPDATE_ROLLBACK_COMPLETE" in err and "nothing changed" in err
    assert aws.stack["StackStatus"] == "UPDATE_ROLLBACK_COMPLETE"
    assert run(aws, "verify", *TARGET) == 0
    aws.update_fails = False
    assert run(aws, "add-host-address", *TARGET) == 0


@pytest.mark.parametrize("change", [
    lambda a: a.stack.update(EnableTerminationProtection=False),
    lambda a: a.stack.update(StackStatus="UPDATE_IN_PROGRESS"),
    lambda a: a.addresses[0].update(PublicIp="203.0.113.99"),
    lambda a: setattr(a, "stack", None),
])
def test_add_host_address_takes_only_a_stack_that_verifies(change, capsys):
    aws = without_the_hosts_address()
    change(aws)
    assert run(aws, "add-host-address", *TARGET) == 1
    assert aws.writes == []


def test_vars_still_refuses_a_file_whose_addresses_are_not_the_stacks(tmp_path, capsys):
    output = tmp_path / "addresses.env"
    assert run(without_the_hosts_address(), "vars", *TARGET, "--output", str(output)) == 0
    before = output.read_text()
    moved = FakeAws().deployed()  # with the host's address, but another entry address
    moved.addresses[0]["PublicIp"] = "203.0.113.77"
    for item in moved.stack["Outputs"]:
        item["OutputValue"] = item["OutputValue"].replace(ENTRY["PublicIp"], "203.0.113.77")
    assert run(moved, "vars", *TARGET, "--output", str(output)) == 1
    assert output.read_text() == before
