# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``scripts/cn_data_protection.py``: the step after a deploy that turns deletion protection on and reads it back.

The templates of a deployment that keeps its data do not state deletion protection (a protected
resource cannot be deleted by the rollback of a failed first creation), so this step is what
protects the tables, the graph database cluster and the identity provider's database. Run
against a fake ``aws`` on PATH that remembers what was turned on: no AWS call is made.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_TOOL = _ROOT / "scripts" / "cn_data_protection.py"
_REGION = "cn-northwest-1"
_DEPLOYMENT = ["--prefix", "coa3", "--env", "v3", "--region", _REGION]
_DATABASE = "coa3-v3-idp"
_CLUSTER = "coa3-v3-neptune"

# State in $FAKE_STATE (JSON): "stacks" -> {name: {"template", "resources"}}, "protected" -> [names],
# "fail" -> {"<service> <operation> <name>": message}, "stuck" -> [names a change does not reach].
_FAKE_AWS = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state_file = os.environ["FAKE_STATE"]
state = json.load(open(state_file))
def value(flag):
    return args[args.index(flag) + 1] if flag in args else ""
service, operation = args[0], args[1]
name = (
    value("--stack-name") or value("--table-name")
    or value("--db-instance-identifier") or value("--db-cluster-identifier")
)
flags = [a for a in args if a.endswith(("deletion-protection", "deletion-protection-enabled"))]
with open(os.environ["FAKE_AWS_LOG"], "a") as log:
    log.write(" ".join([service, operation, name] + flags) + "\n")
failure = state.get("fail", {}).get(f"{service} {operation} {name}")
if failure:
    sys.stderr.write(failure + "\n")
    sys.exit(254)
if service == "cloudformation":
    stack = state["stacks"].get(name)
    if stack is None:
        sys.stderr.write(f"An error occurred (ValidationError): Stack with id {name} does not exist\n")
        sys.exit(254)
    print(json.dumps(stack["template"] if operation == "get-template" else stack["resources"]))
elif operation.startswith("describe-"):
    print("True" if name in state["protected"] else "False")
elif operation in ("update-table", "modify-db-instance", "modify-db-cluster"):
    assert len(flags) == 1, args
    if name not in state.get("stuck", []):
        if flags[0].startswith("--no-"):
            state["protected"] = [n for n in state["protected"] if n != name]
        else:
            state["protected"].append(name)
        json.dump(state, open(state_file, "w"))
    print(name)
else:
    sys.stderr.write("unexpected call: " + " ".join(args) + "\n")
    sys.exit(2)
"""


def _stack(policy: str = "RetainExceptOnCreate", **resources: tuple[str, str]) -> dict:
    """A deployed stack: logical id -> (type, physical name), every one with `policy`."""
    return {
        "template": {
            "Resources": {
                **{logical: {"Type": rtype, "DeletionPolicy": policy} for logical, (rtype, _) in resources.items()},
                "SomeRole": {"Type": "AWS::IAM::Role"},
                "SomeBucket": {"Type": "AWS::S3::Bucket", "DeletionPolicy": policy},
            }
        },
        "resources": {
            "StackResourceSummaries": [
                {"LogicalResourceId": logical, "PhysicalResourceId": name} for logical, (_, name) in resources.items()
            ]
        },
    }


_TABLE = "AWS::DynamoDB::Table"


def _deployment(policy: str = "RetainExceptOnCreate") -> dict[str, dict]:
    """Every stack the step looks at, as phase 2 leaves them."""
    return {
        "coa3-v3-identity": _stack(policy, IdpDatabase=("AWS::RDS::DBInstance", _DATABASE)),
        "coa3-v3-storage": _stack(policy, NeptuneCluster=("AWS::Neptune::DBCluster", _CLUSTER)),
        "coa3-v3-authnz": _stack(policy, Roles=(_TABLE, "coa3-v3-roles"), Cache=(_TABLE, "coa3-v3-cache")),
        "coa3-v3-namespace": _stack(policy, Namespaces=(_TABLE, "coa3-v3-namespaces")),
        "coa3-v3-sources": _stack(policy, Sources=(_TABLE, "coa3-v3-sources")),
        "coa3-v3-serve": _stack(policy, Sessions=(_TABLE, "coa3-v3-session-metadata")),
        "coa3-v3-metric-service": _stack(policy, ImportJobs=(_TABLE, "coa3-v3-metric-import-jobs")),
        "coa3-v3-ontology": _stack(policy, Engine=(_TABLE, "coa3-v3-ontology-engine")),
        "coa3-v3-mcp": _stack(policy),  # no table without a service identity
    }


_ALL = sorted(
    [
        _DATABASE,
        _CLUSTER,
        "coa3-v3-roles",
        "coa3-v3-cache",
        "coa3-v3-namespaces",
        "coa3-v3-sources",
        "coa3-v3-session-metadata",
        "coa3-v3-metric-import-jobs",
        "coa3-v3-ontology-engine",
    ]
)


class Harness:
    def __init__(self, tmp_path: Path, stacks: dict[str, dict], protected: list[str] | None = None) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        fake = self.bin / "aws"
        fake.write_text(_FAKE_AWS)
        fake.chmod(0o755)
        self.state_file = tmp_path / "state.json"
        self.log = tmp_path / "aws.log"
        self.state: dict = {"stacks": stacks, "protected": list(protected or []), "fail": {}, "stuck": []}

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        self.state_file.write_text(json.dumps(self.state))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "SCL_"))}
        env.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            FAKE_STATE=str(self.state_file),
            FAKE_AWS_LOG=str(self.log),
            CN_DATA_PROTECTION_SETTLE_SECONDS="0",
        )
        result = subprocess.run(
            [sys.executable, str(_TOOL), *arguments], env=env, capture_output=True, text=True, timeout=60, check=False
        )
        self.state = json.loads(self.state_file.read_text())
        return result

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def changes(self) -> list[str]:
        return [
            call
            for call in self.calls()
            if call.split()[1] in ("update-table", "modify-db-instance", "modify-db-cluster")
        ]


def test_after_phase_1_the_identity_providers_database_is_protected_and_read_back(tmp_path: Path) -> None:
    harness = Harness(tmp_path, {"coa3-v3-identity": _deployment()["coa3-v3-identity"]})

    result = harness.run(*_DEPLOYMENT, "--phase", "1", "--enable")

    assert result.returncode == 0, result.stderr
    assert harness.state["protected"] == [_DATABASE]
    assert harness.changes() == [f"rds modify-db-instance {_DATABASE} --deletion-protection"]
    # Read before, changed, read again: the step is done when the setting is seen to be on.
    assert harness.calls()[-1] == f"rds describe-db-instances {_DATABASE}"
    assert f"identity provider database {_DATABASE} (coa3-v3-identity): deletion protection turned on" in result.stdout
    assert (
        "deletion protection is on for all 1 kept table(s) and database(s) of the identity stack (1 turned on now)"
        in (result.stdout)
    )
    # Only the identity stack was looked at: the others do not exist after phase 1.
    assert {call.split()[2] for call in harness.calls() if call.startswith("cloudformation")} == {"coa3-v3-identity"}


def test_after_phase_2_every_table_and_both_databases_are_protected(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment(), protected=[_DATABASE])  # phase 1's step already ran

    result = harness.run(*_DEPLOYMENT, "--enable")

    assert result.returncode == 0, result.stderr
    assert sorted(harness.state["protected"]) == _ALL
    assert f"neptune modify-db-cluster {_CLUSTER} --deletion-protection" in harness.changes()
    assert "dynamodb update-table coa3-v3-roles --deletion-protection-enabled" in harness.changes()
    # What was already on is not changed again.
    assert not [change for change in harness.changes() if _DATABASE in change]
    assert "all 9 kept table(s) and database(s) of every stack with a table or a database (8 turned on now)" in (
        result.stdout
    )
    # Nothing but tables and the two databases is touched.
    assert not [call for call in harness.calls() if "SomeBucket" in call or call.startswith(("s3", "iam"))]


def test_running_it_again_changes_nothing(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment(), protected=_ALL)
    result = harness.run(*_DEPLOYMENT, "--enable")
    assert result.returncode == 0, result.stderr
    assert harness.changes() == []
    assert "(0 turned on now)" in result.stdout


def test_without_enable_it_only_checks_and_fails_on_anything_unprotected(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment(), protected=[name for name in _ALL if name != _CLUSTER])

    result = harness.run(*_DEPLOYMENT)

    assert result.returncode == 1
    assert harness.changes() == []
    assert "ERROR: deletion protection of coa3-v3 is not complete" in result.stderr
    assert f"graph database cluster {_CLUSTER} (coa3-v3-storage): deletion protection is OFF" in result.stderr
    assert "Turn it on with the same command and --enable." in result.stderr
    # Everything on: the check passes.
    harness.state["protected"] = _ALL
    assert harness.run(*_DEPLOYMENT).returncode == 0


def test_a_change_that_fails_is_an_error_and_the_rest_is_still_done(tmp_path: Path) -> None:
    """A database that is still being backed up after its creation refuses the change."""
    harness = Harness(tmp_path, _deployment())
    harness.state["fail"][f"rds modify-db-instance {_DATABASE}"] = (
        "An error occurred (InvalidDBInstanceState) when calling the ModifyDBInstance operation: not available"
    )

    result = harness.run(*_DEPLOYMENT, "--enable")

    assert result.returncode == 1
    assert f"identity provider database {_DATABASE} (coa3-v3-identity): deletion protection could not be turned on" in (
        result.stderr
    )
    assert "InvalidDBInstanceState" in result.stderr
    assert "Run the same command again once the cause is gone" in result.stderr
    assert sorted(harness.state["protected"]) == [name for name in _ALL if name != _DATABASE]


def test_a_change_that_is_accepted_but_does_not_show_is_an_error(tmp_path: Path) -> None:
    """Asked for is not on: only the read-back counts."""
    harness = Harness(tmp_path, _deployment(), protected=[name for name in _ALL if name != _CLUSTER])
    harness.state["stuck"] = [_CLUSTER]

    result = harness.run(*_DEPLOYMENT, "--enable")

    assert result.returncode == 1
    assert (
        f"graph database cluster {_CLUSTER} (coa3-v3-storage): deletion protection was asked for but still reads as off"
        in (result.stderr)
    )
    assert harness.calls().count(f"neptune describe-db-clusters {_CLUSTER}") == 1 + 6  # before, then six reads


def test_a_stack_that_is_missing_is_an_error(tmp_path: Path) -> None:
    stacks = _deployment()
    del stacks["coa3-v3-storage"]
    harness = Harness(tmp_path, stacks)
    result = harness.run(*_DEPLOYMENT, "--enable")
    assert result.returncode == 1
    assert "coa3-v3-storage: the stack does not exist" in result.stderr
    # The stacks that exist were still protected.
    assert _DATABASE in harness.state["protected"] and _CLUSTER not in harness.state["protected"]


def test_a_stack_that_is_not_completely_created_is_an_error(tmp_path: Path) -> None:
    stacks = {"coa3-v3-identity": _deployment()["coa3-v3-identity"]}
    stacks["coa3-v3-identity"]["resources"]["StackResourceSummaries"] = []
    harness = Harness(tmp_path, stacks)
    result = harness.run(*_DEPLOYMENT, "--phase", "1", "--enable")
    assert result.returncode == 1
    assert "IdpDatabase has no physical name: the stack is not completely created" in result.stderr
    assert harness.changes() == []


def test_a_lookup_that_fails_is_an_error(tmp_path: Path) -> None:
    harness = Harness(tmp_path, {"coa3-v3-identity": _deployment()["coa3-v3-identity"]})
    harness.state["fail"][f"rds describe-db-instances {_DATABASE}"] = "An error occurred (AccessDenied)"
    result = harness.run(*_DEPLOYMENT, "--phase", "1", "--enable")
    assert result.returncode == 1
    assert "its deletion protection could not be read: An error occurred (AccessDenied)" in result.stderr
    assert harness.changes() == []


def test_an_ephemeral_deployment_is_left_unprotected(tmp_path: Path) -> None:
    """Its data goes with its stacks: protecting it would make the teardown fail."""
    harness = Harness(tmp_path, _deployment("Delete"))
    result = harness.run(*_DEPLOYMENT, "--enable")
    assert result.returncode == 0, result.stderr
    assert harness.changes() == [] and harness.state["protected"] == []
    assert f"identity provider database {_DATABASE} (coa3-v3-identity) goes with its stack" in result.stdout
    assert "an ephemeral deployment" in result.stdout


def test_a_stack_without_any_table_or_database_where_one_is_expected_is_an_error(tmp_path: Path) -> None:
    harness = Harness(tmp_path, {"coa3-v3-identity": _stack()})
    result = harness.run(*_DEPLOYMENT, "--phase", "1", "--enable")
    assert result.returncode == 1
    assert "no table or database was found: nothing would be protected" in result.stderr


def test_a_frozen_live_environment_is_refused_before_any_call(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment())
    result = harness.run("--prefix", "coa", "--env", "dev", "--region", _REGION, "--enable")
    assert result.returncode == 2
    assert "refusing to run" in result.stderr and "frozen live environment" in result.stderr
    assert harness.calls() == []


def test_it_changes_nothing_but_the_protection_setting_and_deletes_nothing() -> None:
    source = _TOOL.read_text()
    changing = [
        line.strip() for line in source.splitlines() if '"update-' in line or '"modify-' in line or '"delete-' in line
    ]
    # the three kinds, on and off
    assert len(changing) == 6 and not [line for line in changing if "delete-" in line]


# ── --disable: before the teardown of a deployment that was redeployed as ephemeral ─────────────


def test_disable_turns_off_what_the_stacks_delete_and_reads_it_back(tmp_path: Path) -> None:
    """An ephemeral redeploy leaves every table protected, and the teardown's stacks would end in
    DELETE_FAILED on them."""
    harness = Harness(tmp_path, _deployment("Delete"), protected=list(_ALL))
    result = harness.run(*_DEPLOYMENT, "--disable")
    assert result.returncode == 0, result.stderr
    assert harness.state["protected"] == []
    assert len(harness.changes()) == len(_ALL)
    assert all(
        call.endswith(("--no-deletion-protection", "--no-deletion-protection-enabled")) for call in harness.changes()
    )
    assert (
        "coa3-v3: nothing a stack deletes is protected against deletion (9 turned off now, 0 were off" in result.stdout
    )
    # again: nothing left to do, nothing changed
    harness.log.unlink()
    again = harness.run(*_DEPLOYMENT, "--disable")
    assert again.returncode == 0 and harness.changes() == []
    assert "(0 turned off now, 9 were off" in again.stdout


def test_disable_never_touches_what_a_stack_keeps(tmp_path: Path) -> None:
    """On a deployment that keeps its data it changes nothing, whoever runs it."""
    harness = Harness(tmp_path, _deployment(), protected=list(_ALL))
    result = harness.run(*_DEPLOYMENT, "--disable")
    assert result.returncode == 0, result.stderr
    assert harness.changes() == [] and sorted(harness.state["protected"]) == _ALL
    assert f"graph database cluster {_CLUSTER} (coa3-v3-storage) is kept when its stack is deleted" in result.stdout
    assert "9 kept resource(s) not touched" in result.stdout


def test_disable_leaves_the_kept_table_of_an_ephemeral_deployment_alone(tmp_path: Path) -> None:
    """The query trace table is retained and protected whatever the retention is."""
    stacks = _deployment("Delete")
    stacks["coa3-v3-serve"]["template"]["Resources"]["Traces"] = {"Type": _TABLE, "DeletionPolicy": "Retain"}
    stacks["coa3-v3-serve"]["resources"]["StackResourceSummaries"].append(
        {"LogicalResourceId": "Traces", "PhysicalResourceId": "coa3-v3-query-traces"}
    )
    harness = Harness(tmp_path, stacks, protected=[*_ALL, "coa3-v3-query-traces"])
    result = harness.run(*_DEPLOYMENT, "--disable")
    assert result.returncode == 0, result.stderr
    assert harness.state["protected"] == ["coa3-v3-query-traces"]


def test_disable_passes_over_stacks_an_earlier_run_deleted(tmp_path: Path) -> None:
    stacks = _deployment("Delete")
    del stacks["coa3-v3-sources"], stacks["coa3-v3-mcp"]
    harness = Harness(tmp_path, stacks, protected=list(_ALL))
    result = harness.run(*_DEPLOYMENT, "--disable")
    assert result.returncode == 0, result.stderr
    assert harness.state["protected"] == ["coa3-v3-sources"]  # its stack is gone: not this run's to find


def test_disable_fails_when_a_change_is_refused_or_does_not_show(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment("Delete"), protected=list(_ALL))
    harness.state["fail"]["dynamodb update-table coa3-v3-roles"] = "An error occurred (AccessDeniedException)"
    harness.state["stuck"] = ["coa3-v3-sources"]
    result = harness.run(*_DEPLOYMENT, "--disable")
    assert result.returncode == 1
    assert "table coa3-v3-roles (coa3-v3-authnz): deletion protection could not be turned off" in result.stderr
    assert (
        "table coa3-v3-sources (coa3-v3-sources): deletion protection was turned off but still reads as on"
        in result.stderr
    )
    assert "its stack would end in DELETE_FAILED" in result.stderr
    assert sorted(harness.state["protected"]) == ["coa3-v3-roles", "coa3-v3-sources"]  # the rest was still done


def test_the_check_says_when_a_table_that_goes_with_its_stack_is_still_protected(tmp_path: Path) -> None:
    """Read from the table, not from the template: after an ephemeral redeploy the template alone
    would say "left unprotected on purpose" of tables that are protected."""
    harness = Harness(tmp_path, _deployment("Delete"), protected=["coa3-v3-roles"])
    result = harness.run(*_DEPLOYMENT)
    assert result.returncode == 0, result.stderr
    assert (
        "WARN: table coa3-v3-roles (coa3-v3-authnz) goes with its stack but its deletion protection is ON"
        in result.stdout
    )
    assert "--disable" in result.stdout
    assert "table coa3-v3-cache (coa3-v3-authnz) goes with its stack: left unprotected on purpose" in result.stdout
    assert harness.changes() == []


def test_enable_and_disable_cannot_be_given_together(tmp_path: Path) -> None:
    harness = Harness(tmp_path, _deployment())
    assert harness.run(*_DEPLOYMENT, "--enable", "--disable").returncode == 2
    assert harness.calls() == []


# ── deploy.sh says what is left to do ────────────────────────────────────────


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_deploy_harness = _load("test_deploy_partition_switches")
_NEXT = "scripts/cn_data_protection.py --prefix coa3 --env dev --region cn-northwest-1"


def test_a_deploy_that_keeps_its_data_ends_by_naming_this_step(tmp_path: Path) -> None:
    result, _ = _deploy_harness._deploy(tmp_path, _deploy_harness._CHINA)
    assert result.returncode == 0, result.stdout + result.stderr
    after = result.stdout[result.stdout.index("=== Deployment to dev complete ===") :]
    assert f"{_NEXT} --enable" in after
    assert "The deployment is not finished until that command exits 0." in after


def test_an_ephemeral_deploy_does_not_name_it(tmp_path: Path) -> None:
    result, _ = _deploy_harness._deploy(tmp_path, _deploy_harness._CHINA, SCL_DATA_RETENTION="Ephemeral")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cn_data_protection.py" not in result.stdout


def test_deploy_itself_does_not_run_the_step() -> None:
    """It changes resources: the build host's role is not allowed to, and is not widened for it."""
    commands = [
        line.strip()
        for line in (_ROOT / "scripts" / "deploy.sh").read_text().splitlines()
        if "cn_data_protection.py" in line
    ]
    assert commands and all(line.startswith(("#", "echo ")) for line in commands), commands
