# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a deployment keeps when its stacks are deleted, and what a redeployment does about it.

``scripts/lib/retained_resources.py`` reads the account (``record`` for destroy.sh, ``collisions``
for an operator); ``scripts/lib/kept_resources.py`` only reads and writes the record on this host
(``report`` for destroy.sh, ``blocking`` for deploy.sh, ``forget`` for the operator). Run against a
fake ``aws`` on PATH: no AWS call is made.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_TOOL = _ROOT / "scripts" / "lib" / "retained_resources.py"
_LEDGER_TOOL = _ROOT / "scripts" / "lib" / "kept_resources.py"
_REGION = "cn-northwest-1"
_ACCOUNT = "123456789012"
_DEPLOYMENT = ["--prefix", "coa3", "--env", "v3", "--region", _REGION]

# A fake `aws`: answers from $FAKE_AWS (a JSON object keyed by the command line without
# its --region/--query/--output arguments); anything else is "not found" for its service.
_FAKE_AWS = r"""#!/usr/bin/env python3
import json, os, sys
args, key, skip = sys.argv[1:], [], False
for arg in args:
    if skip:
        skip = False
        continue
    if arg in ("--region", "--query", "--output"):
        skip = True
        continue
    key.append(arg)
key = " ".join(key)
with open(os.environ["FAKE_AWS_LOG"], "a") as log:
    log.write(key + "\n")
answers = json.load(open(os.environ["FAKE_AWS"]))
if key in answers:
    answer = answers[key]
    if isinstance(answer, dict) and "error" in answer:
        sys.stderr.write(answer["error"] + "\n")
        sys.exit(254)
    sys.stdout.write(answer if isinstance(answer, str) else json.dumps(answer))
    sys.exit(0)
NOT_FOUND = {
    "cloudformation": "An error occurred (ValidationError): Stack with id x does not exist",
    "dynamodb": "An error occurred (ResourceNotFoundException): Requested resource not found",
    "s3api": "An error occurred (404) when calling the HeadBucket operation: Not Found",
    "neptune describe-db-clusters": "An error occurred (DBClusterNotFoundFault): not found",
    "neptune describe-db-instances": "An error occurred (DBInstanceNotFound): not found",
    "neptune describe-db-subnet-groups": "An error occurred (DBSubnetGroupNotFoundFault): not found",
    "rds describe-db-instances": "An error occurred (DBInstanceNotFound): not found",
    "rds describe-db-subnet-groups": "An error occurred (DBSubnetGroupNotFoundFault): not found",
    "opensearch": "An error occurred (ResourceNotFoundException): Domain not found",
    "secretsmanager": "An error occurred (ResourceNotFoundException): Secrets Manager can't find the secret",
    "ec2 describe-security-groups": "An error occurred (InvalidGroup.NotFound) when calling the "
    "DescribeSecurityGroups operation: The security group 'sg-x' does not exist",
}
if key.startswith("logs "):
    sys.stdout.write("[]")
    sys.exit(0)
for prefix, message in NOT_FOUND.items():
    if key.startswith(prefix):
        sys.stderr.write(message + "\n")
        sys.exit(254)
sys.exit(0)
"""


def _kept(resource_type: str, **properties: object) -> dict:
    return {
        "Type": resource_type,
        "DeletionPolicy": "RetainExceptOnCreate",
        "UpdateReplacePolicy": "Retain",
        "Properties": properties,
    }


_BUCKET_NAME = {"Fn::Join": ["", ["coa3-v3-athena-results-", {"Ref": "AWS::AccountId"}]]}

# The storage and identity stacks of a deployment that keeps its data, cut down to what matters here.
_STORAGE = {
    "Resources": {
        "NeptuneCluster": _kept("AWS::Neptune::DBCluster", DBClusterIdentifier="coa3-v3-neptune"),
        "NeptunePrimaryInstance": _kept("AWS::Neptune::DBInstance", DBInstanceIdentifier="coa3-v3-neptune-primary"),
        "NeptuneSubnetGroup": _kept("AWS::Neptune::DBSubnetGroup", DBSubnetGroupName="coa3-v3-neptune-subnet-group"),
        "VectorDomain": _kept("AWS::OpenSearchService::Domain", DomainName="coa3-v3-vectors"),
        "AthenaResultsBucket": _kept("AWS::S3::Bucket", BucketName=_BUCKET_NAME),
        # Deleted with the stack: never recorded, never looked for.
        "SomeLogGroup": {"Type": "AWS::Logs::LogGroup", "DeletionPolicy": "Delete", "Properties": {}},
        "SomeRole": {"Type": "AWS::IAM::Role", "Properties": {}},
        # Kept by its own policy, but not data.
        "RuntimeSG": {"Type": "AWS::EC2::SecurityGroup", "DeletionPolicy": "Retain", "Properties": {}},
    }
}
_IDENTITY = {
    "Resources": {
        # A fixed identifier, so that a kept database is found by name and a second
        # one cannot be created next to it. Deletion protection is not in the template.
        "IdpDatabase": _kept("AWS::RDS::DBInstance", DBInstanceIdentifier="coa3-v3-idp"),
        "IdpDatabaseSecret": _kept("AWS::SecretsManager::Secret", Name="coa3-v3-idp/database"),
        "EntryCaSecret": _kept("AWS::SecretsManager::Secret", Name="coa3-v3-entry/ca"),
    }
}
_AUTHNZ = {"Resources": {"RolesTable": _kept("AWS::DynamoDB::Table", TableName="coa3-v3-roles")}}


def _summaries(**physical: str) -> dict:
    return {
        "StackResourceSummaries": [
            {"LogicalResourceId": logical, "PhysicalResourceId": name} for logical, name in physical.items()
        ]
    }


_STORAGE_RESOURCES = _summaries(
    NeptuneCluster="coa3-v3-neptune",
    NeptunePrimaryInstance="coa3-v3-neptune-primary",
    NeptuneSubnetGroup="coa3-v3-neptune-subnet-group",
    VectorDomain="coa3-v3-vectors",
    AthenaResultsBucket=f"coa3-v3-athena-results-{_ACCOUNT}",
    SomeLogGroup="/ecs/x",
    SomeRole="role-x",
    RuntimeSG="sg-runtime",
)
_IDENTITY_RESOURCES = _summaries(
    IdpDatabase="coa3-v3-idp",
    IdpDatabaseSecret="arn:secret:coa3-v3-idp/database-AbCdEf",
    EntryCaSecret="arn:secret:coa3-v3-entry/ca-AbCdEf",
)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        fake = self.bin / "aws"
        fake.write_text(_FAKE_AWS)
        fake.chmod(0o755)
        self.answers: dict[str, object] = {}
        self.records = tmp_path / "records"
        self.log = tmp_path / "aws.log"

    def deployed(self, stack: str, template: dict, resources: dict) -> None:
        self.answers[f"cloudformation get-template --stack-name {stack}"] = template
        self.answers[f"cloudformation list-stack-resources --stack-name {stack}"] = resources
        self.answers[f"cloudformation describe-stacks --stack-name {stack}"] = "CREATE_COMPLETE\n"

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run a command of the tool that has it: record and collisions read the account, the rest the record."""
        answers = self.tmp / "answers.json"
        answers.write_text(json.dumps(self.answers))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "SCL_"))}
        env.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            FAKE_AWS=str(answers),
            FAKE_AWS_LOG=str(self.log),
            SCL_RETAINED_RECORD_DIR=str(self.records),
        )
        tool = _TOOL if arguments[0] in ("record", "prune", "collisions", "leftovers") else _LEDGER_TOOL
        return subprocess.run(
            [sys.executable, str(tool), *arguments], env=env, capture_output=True, text=True, timeout=60, check=False
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    @property
    def ledger(self) -> Path:
        return self.records / f"coa3-v3.{_REGION}.tsv"

    def cdk_out(self, **templates: dict) -> Path:
        out = self.tmp / "cdk.out"
        out.mkdir(exist_ok=True)
        for stack, template in templates.items():
            (out / f"{stack}.template.json").write_text(json.dumps(template))
        return out


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


# ── record: before destroy.sh deletes anything ───────────────────────────────


def test_record_notes_what_each_live_stack_keeps(harness: Harness) -> None:
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)

    result = harness.run(
        "record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity", "--stack", "coa3-v3-gone"
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""  # a stack that does not exist is not worth a warning
    rows = [line.split("\t") for line in harness.ledger.read_text().splitlines()[1:]]
    assert [(row[0], row[2], row[3], row[4]) for row in rows] == [
        ("coa3-v3-identity", "IdpDatabase", "coa3-v3-idp", "RetainExceptOnCreate"),
        ("coa3-v3-identity", "EntryCaSecret", "arn:secret:coa3-v3-entry/ca-AbCdEf", "RetainExceptOnCreate"),
        ("coa3-v3-identity", "IdpDatabaseSecret", "arn:secret:coa3-v3-idp/database-AbCdEf", "RetainExceptOnCreate"),
        ("coa3-v3-storage", "RuntimeSG", "sg-runtime", "Retain"),
        ("coa3-v3-storage", "NeptuneCluster", "coa3-v3-neptune", "RetainExceptOnCreate"),
        ("coa3-v3-storage", "NeptunePrimaryInstance", "coa3-v3-neptune-primary", "RetainExceptOnCreate"),
        ("coa3-v3-storage", "NeptuneSubnetGroup", "coa3-v3-neptune-subnet-group", "RetainExceptOnCreate"),
        ("coa3-v3-storage", "VectorDomain", "coa3-v3-vectors", "RetainExceptOnCreate"),
        ("coa3-v3-storage", "AthenaResultsBucket", f"coa3-v3-athena-results-{_ACCOUNT}", "RetainExceptOnCreate"),
    ]
    # Said before anything is deleted: what stays, and how to remove the data too.
    assert "This deployment keeps its data:" in result.stdout
    for part in (
        "1 bucket",
        "1 graph database cluster",
        "1 search domain",
        "2 secrets",
        "1 identity provider database",
    ):
        assert part in result.stdout
    assert "SCL_DATA_RETENTION=ephemeral" in result.stdout
    assert str(harness.ledger) in result.stdout


def test_record_only_reads(harness: Harness) -> None:
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage")
    assert harness.calls() == [
        "cloudformation get-template --stack-name coa3-v3-storage",
        "cloudformation list-stack-resources --stack-name coa3-v3-storage",
    ]


def test_record_of_an_ephemeral_deployment_says_nothing_and_writes_nothing(harness: Harness) -> None:
    ephemeral = {
        "Resources": {
            name: {**resource, "DeletionPolicy": "Delete"} for name, resource in _STORAGE["Resources"].items()
        }
    }
    harness.deployed("coa3-v3-storage", ephemeral, _STORAGE_RESOURCES)
    result = harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not harness.ledger.exists()


def test_a_second_run_keeps_what_the_first_one_saw(harness: Harness) -> None:
    """destroy.sh is run again after a deferred teardown: by then the storage stack is gone."""
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity")
    first = harness.ledger.read_text()

    harness.answers.clear()
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    result = harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity")

    assert result.returncode == 0
    assert harness.ledger.read_text() == first


def test_a_template_that_cannot_be_read_is_a_warning_not_a_failure(harness: Harness) -> None:
    harness.answers["cloudformation get-template --stack-name coa3-v3-storage"] = {
        "error": "An error occurred (AccessDenied) when calling the GetTemplate operation"
    }
    result = harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage")
    assert result.returncode == 0
    assert "Could not read the deployed template of coa3-v3-storage" in result.stderr
    assert "AccessDenied" in result.stderr


# ── report: at the end of destroy.sh ─────────────────────────────────────────


def test_report_lists_what_the_deleted_stacks_kept_and_what_to_do(harness: Harness) -> None:
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity")
    calls_before = harness.calls()

    result = harness.run("report", *_DEPLOYMENT, "--gone", "coa3-v3-storage", "--gone", "coa3-v3-identity")

    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "Kept: 8 resource(s) that hold data, on purpose (a retain policy in their stack)" in out
    for kind, name in [
        ("bucket", f"coa3-v3-athena-results-{_ACCOUNT}"),
        ("graph database cluster", "coa3-v3-neptune"),
        ("graph database instance", "coa3-v3-neptune-primary"),
        ("search domain", "coa3-v3-vectors"),
        ("identity provider database", "coa3-v3-idp"),
        ("secret", "arn:secret:coa3-v3-entry/ca-AbCdEf"),
    ]:
        assert any(line.split()[: len(kind.split())] == kind.split() and name in line for line in out.splitlines()), (
            kind,
            name,
        )
    # What is not data is counted, not listed.
    assert "sg-runtime" not in out
    assert "1 other resource(s)" in out
    # What to do with them.
    assert "A redeployment of coa3-v3 from this host is refused while they are recorded there" in out
    assert f"{_LEDGER_TOOL} forget --prefix coa3 --env v3 --region {_REGION}" in out
    assert "cdk import <stack>" in out
    assert (
        f"aws neptune modify-db-cluster --region {_REGION} --db-cluster-identifier NAME --no-deletion-protection" in out
    )
    assert (
        f"aws rds modify-db-instance --region {_REGION} --db-instance-identifier NAME --no-deletion-protection" in out
    )
    assert (
        f"aws secretsmanager delete-secret --region {_REGION} --secret-id NAME --force-delete-without-recovery" in out
    )
    assert harness.calls() == calls_before  # the report reads the record, not the account


def test_report_leaves_out_stacks_that_still_exist(harness: Harness) -> None:
    """A stack that failed to delete still owns its resources: they are not 'kept, in no stack'."""
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity")

    out = harness.run("report", *_DEPLOYMENT, "--gone", "coa3-v3-identity").stdout

    assert "Kept: 3 resource(s)" in out
    assert "coa3-v3-neptune" not in out


def test_report_says_nothing_when_nothing_was_kept(harness: Harness) -> None:
    result = harness.run("report", *_DEPLOYMENT, "--gone", "coa3-v3-storage")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


# ── prune: at the end of destroy.sh, before the report ───────────────────────


def _recorded_and_gone(harness: Harness) -> None:
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-authnz", _AUTHNZ, _summaries(RolesTable="coa3-v3-roles"))
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-authnz")
    harness.answers.clear()  # both stacks are deleted now


def test_prune_drops_what_was_deleted_since_and_the_report_then_lists_what_exists(harness: Harness) -> None:
    """A rerun of destroy.sh after the operator deleted a kept resource with the printed command."""
    _recorded_and_gone(harness)
    gone = ("--gone", "coa3-v3-storage", "--gone", "coa3-v3-authnz")
    # Still there: the cluster, the search domain and the bucket. The table, the instance and the subnet group are not.
    harness.answers["neptune describe-db-clusters --db-cluster-identifier coa3-v3-neptune"] = "{}"
    harness.answers["opensearch describe-domain --domain-name coa3-v3-vectors"] = "{}"
    harness.answers[f"s3api head-bucket --bucket coa3-v3-athena-results-{_ACCOUNT}"] = ""

    result = harness.run("prune", *_DEPLOYMENT, *gone)

    assert (result.returncode, result.stderr) == (0, ""), result.stderr
    assert "Not there any more, so no longer recorded as kept" in result.stdout
    for name in ("coa3-v3-roles", "coa3-v3-neptune-primary", "coa3-v3-neptune-subnet-group"):
        assert name in result.stdout and name not in harness.ledger.read_text(), name
    out = harness.run("report", *_DEPLOYMENT, *gone).stdout
    assert "Kept: 3 resource(s) that hold data" in out
    assert "coa3-v3-roles" not in out and "coa3-v3-neptune-primary" not in out
    # A kept security group is looked for too (destroy.sh deletes the runtime ones in step 7),
    # and is never counted as data.
    assert "security group" in result.stdout and "sg-runtime" in result.stdout
    assert "sg-runtime" not in harness.ledger.read_text()
    # Once everything is gone, a rerun says nothing kept, and a redeployment is not refused over the record.
    harness.answers.clear()
    harness.run("prune", *_DEPLOYMENT, *gone)
    assert "Kept: " not in harness.run("report", *_DEPLOYMENT, *gone).stdout
    assert harness.run("blocking", *_DEPLOYMENT).returncode == 0


def test_prune_keeps_a_security_group_that_is_still_there(harness: Harness) -> None:
    _recorded_and_gone(harness)
    harness.answers["ec2 describe-security-groups --group-ids sg-runtime"] = {"SecurityGroups": [{"GroupId": "sg-runtime"}]}

    result = harness.run("prune", *_DEPLOYMENT, "--gone", "coa3-v3-storage", "--gone", "coa3-v3-authnz")

    assert result.returncode == 0
    assert "sg-runtime" in harness.ledger.read_text()
    assert "sg-runtime" not in result.stdout


def test_prune_keeps_a_security_group_it_could_not_look_for(harness: Harness) -> None:
    _recorded_and_gone(harness)
    harness.answers["ec2 describe-security-groups --group-ids sg-runtime"] = {
        "error": "An error occurred (UnauthorizedOperation) when calling the DescribeSecurityGroups operation"
    }

    result = harness.run("prune", *_DEPLOYMENT, "--gone", "coa3-v3-storage")

    assert result.returncode == 0
    assert "Could not look for security group sg-runtime, so it stays listed" in result.stderr
    assert "sg-runtime" in harness.ledger.read_text()


def test_prune_keeps_a_row_it_could_not_look_for_and_never_looks_at_a_live_stack(harness: Harness) -> None:
    _recorded_and_gone(harness)
    harness.answers["dynamodb describe-table --table-name coa3-v3-roles"] = {
        "error": "An error occurred (AccessDeniedException) when calling the DescribeTable operation"
    }
    harness.answers["cloudformation describe-stacks --stack-name coa3-v3-storage"] = "CREATE_COMPLETE\n"
    before = harness.calls()

    result = harness.run("prune", *_DEPLOYMENT, "--gone", "coa3-v3-authnz")

    assert result.returncode == 0
    assert "Could not look for table coa3-v3-roles, so it stays listed" in result.stderr
    assert "coa3-v3-roles" in harness.ledger.read_text()
    asked = harness.calls()[len(before) :]
    assert asked == ["dynamodb describe-table --table-name coa3-v3-roles"]  # nothing of the storage stack


# ── collisions: before deploy.sh creates a stack ─────────────────────────────


def _collisions(harness: Harness, cdk_out: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return harness.run("collisions", *_DEPLOYMENT, "--cdk-out", str(cdk_out), "--account", _ACCOUNT, *extra)


def test_a_first_deployment_into_a_clean_account_goes_on(harness: Harness) -> None:
    cdk_out = harness.cdk_out(**{"coa3-v3-storage": _STORAGE, "coa3-v3-identity": _IDENTITY})
    result = _collisions(harness, cdk_out)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    # Each fixed name was looked for, by its resolved name, the identity database included.
    calls = harness.calls()
    assert f"s3api head-bucket --bucket coa3-v3-athena-results-{_ACCOUNT}" in calls
    assert "neptune describe-db-clusters --db-cluster-identifier coa3-v3-neptune" in calls
    assert "opensearch describe-domain --domain-name coa3-v3-vectors" in calls
    assert "secretsmanager describe-secret --secret-id coa3-v3-idp/database" in calls
    assert "rds describe-db-instances --db-instance-identifier coa3-v3-idp" in calls


def test_an_update_of_existing_stacks_looks_for_nothing(harness: Harness) -> None:
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    cdk_out = harness.cdk_out(**{"coa3-v3-storage": _STORAGE, "coa3-v3-identity": _IDENTITY})
    result = _collisions(harness, cdk_out)
    assert (result.returncode, result.stderr) == (0, "")
    assert harness.calls() == [
        "cloudformation describe-stacks --stack-name coa3-v3-identity",
        "cloudformation describe-stacks --stack-name coa3-v3-storage",
    ]


def test_a_redeployment_over_kept_resources_is_refused_with_what_to_do(harness: Harness) -> None:
    """The stacks were destroyed, their data kept: the names are taken and the stacks would roll back."""
    harness.answers["neptune describe-db-clusters --db-cluster-identifier coa3-v3-neptune"] = {"DBClusters": []}
    harness.answers["dynamodb describe-table --table-name coa3-v3-roles"] = "ACTIVE\n"
    harness.answers["secretsmanager describe-secret --secret-id coa3-v3-idp/database"] = "None\n"
    harness.answers["secretsmanager describe-secret --secret-id coa3-v3-entry/ca"] = "2026-11-30T10:00:00+00:00\n"
    cdk_out = harness.cdk_out(**{"coa3-v3-storage": _STORAGE, "coa3-v3-identity": _IDENTITY, "coa3-v3-authnz": _AUTHNZ})
    # The ledger of the earlier teardown is on this host.
    harness.records.mkdir()
    harness.ledger.write_text("stack\ttype\tlogical_id\tphysical_id\tpolicy\tkept\n")

    result = _collisions(harness, cdk_out)

    assert result.returncode == 1
    err = result.stderr
    assert "ERROR: 4 resource(s) with this deployment's names already exist, in no stack:" in err
    lines = err.splitlines()
    assert any(
        line.split()[0] == "coa3-v3-authnz" and "table" in line and line.split()[-1] == "coa3-v3-roles"
        for line in lines
    )
    assert any(
        line.split()[0] == "coa3-v3-storage" and "graph database cluster" in line and "coa3-v3-neptune" in line
        for line in lines
    )
    assert any("coa3-v3-idp/database" in line and "secret" in line for line in lines)
    # A secret scheduled for deletion still holds its name.
    assert any("coa3-v3-entry/ca" in line and "scheduled for deletion" in line for line in lines)
    assert "coa3-v3-authnz, coa3-v3-identity, coa3-v3-storage would fail and roll back." in err
    assert "kept when an earlier coa3-v3 was destroyed" in err
    assert str(harness.ledger) in err
    # The three ways out, with the commands.
    assert "1. Keep the data: import the resources into the new stacks" in err
    assert "cdk import <stack>" in err
    assert "2. Discard the data: delete each resource for good, then deploy again." in err
    assert f"aws dynamodb update-table --region {_REGION} --table-name NAME --no-deletion-protection-enabled" in err
    assert f"aws neptune delete-db-cluster --region {_REGION} --db-cluster-identifier NAME" in err
    assert "3. Leave them as they are and deploy under another environment name." in err
    # Nothing but lookups was run.
    verbs = {call.split()[1] for call in harness.calls()}
    assert all(verb.startswith(("describe-", "head-", "get-")) for verb in verbs), verbs


def test_only_the_selected_stacks_are_checked(harness: Harness) -> None:
    """Phase 1 deploys three stacks: a kept resource of another stack does not stop it."""
    harness.answers["neptune describe-db-clusters --db-cluster-identifier coa3-v3-neptune"] = {"DBClusters": []}
    cdk_out = harness.cdk_out(**{"coa3-v3-storage": _STORAGE, "coa3-v3-identity": _IDENTITY})
    result = _collisions(harness, cdk_out, "--stack", "coa3-v3-identity")
    assert (result.returncode, result.stderr) == (0, "")
    assert not [call for call in harness.calls() if "neptune" in call]


def test_a_lookup_that_fails_is_said_and_does_not_refuse(harness: Harness) -> None:
    harness.answers["opensearch describe-domain --domain-name coa3-v3-vectors"] = {
        "error": "An error occurred (AccessDeniedException) when calling the DescribeDomain operation"
    }
    cdk_out = harness.cdk_out(**{"coa3-v3-storage": _STORAGE})
    result = _collisions(harness, cdk_out)
    assert result.returncode == 3
    assert "NOTE: could not check whether resources kept by an earlier deployment stand in the way" in result.stderr
    assert "search domain coa3-v3-vectors" in result.stderr
    assert "Going on" in result.stderr


def test_a_bucket_this_identity_may_not_read_counts_as_taken(harness: Harness) -> None:
    harness.answers[f"s3api head-bucket --bucket coa3-v3-athena-results-{_ACCOUNT}"] = {
        "error": "An error occurred (403) when calling the HeadBucket operation: Forbidden"
    }
    result = _collisions(harness, harness.cdk_out(**{"coa3-v3-storage": _STORAGE}))
    assert result.returncode == 1
    assert "it may be another account's" in result.stderr


def test_a_stack_that_is_not_in_the_synth_output_is_a_usage_error(harness: Harness) -> None:
    result = _collisions(harness, harness.cdk_out(**{"coa3-v3-storage": _STORAGE}), "--stack", "coa3-v3-nope")
    assert result.returncode == 2
    assert "coa3-v3-nope" in result.stderr


def test_names_that_are_only_known_at_deploy_time_are_not_guessed(harness: Harness) -> None:
    template = {"Resources": {"T": _kept("AWS::DynamoDB::Table", TableName={"Fn::GetAtt": ["Other", "Name"]})}}
    result = _collisions(harness, harness.cdk_out(**{"coa3-v3-x": template}))
    assert (result.returncode, result.stderr) == (0, "")
    assert harness.calls() == ["cloudformation describe-stacks --stack-name coa3-v3-x"]


# ── blocking and forget: deploy.sh and the operator, from the record alone ───


def _destroyed(harness: Harness, *gone: str) -> None:
    """A teardown on this host: both stacks recorded, the given ones deleted."""
    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.deployed("coa3-v3-identity", _IDENTITY, _IDENTITY_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage", "--stack", "coa3-v3-identity")
    harness.run("report", *_DEPLOYMENT, *[arg for stack in gone for arg in ("--gone", stack)])
    harness.log.unlink()


def test_a_host_with_no_record_lets_the_deploy_go_on(harness: Harness) -> None:
    result = harness.run("blocking", *_DEPLOYMENT)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_a_redeployment_after_a_teardown_that_kept_data_is_refused_with_what_to_do(harness: Harness) -> None:
    _destroyed(harness, "coa3-v3-storage", "coa3-v3-identity")

    result = harness.run("blocking", *_DEPLOYMENT)

    assert result.returncode == 1
    err = result.stderr
    assert "ERROR: 8 resource(s) an earlier coa3-v3 kept when it was destroyed are" in err
    assert str(harness.ledger) in err
    for name in ("coa3-v3-neptune", "coa3-v3-vectors", "coa3-v3-idp"):
        assert name in err
    assert "coa3-v3-identity, coa3-v3-storage would fail and roll back." in err
    assert "1. Keep the data: import the resources into the new stacks" in err
    assert "cdk import <stack>" in err
    assert "2. Discard the data: delete each resource for good." in err
    assert (
        f"aws rds modify-db-instance --region {_REGION} --db-instance-identifier NAME --no-deletion-protection" in err
    )
    assert "3. Leave them as they are and deploy under another environment name." in err
    assert f"{_LEDGER_TOOL} forget --prefix coa3 --env v3 --region {_REGION}" in err
    assert "`collisions` command" in err
    # From the record alone: the deploy path gains no AWS call.
    assert harness.calls() == []


def test_resources_of_a_stack_that_was_not_deleted_do_not_block(harness: Harness) -> None:
    """A teardown that stopped early: the storage stack still exists and owns its resources."""
    _destroyed(harness, "coa3-v3-identity")

    result = harness.run("blocking", *_DEPLOYMENT)

    assert result.returncode == 1
    assert "ERROR: 3 resource(s)" in result.stderr
    assert "coa3-v3-neptune" not in result.stderr
    # And a teardown that deleted nothing blocks nothing.
    harness.ledger.unlink()
    _destroyed(harness)
    assert harness.run("blocking", *_DEPLOYMENT).returncode == 0


def test_only_the_stacks_about_to_be_deployed_block(harness: Harness) -> None:
    """Phase 1 deploys the network, eni-warm and identity stacks: the storage stack's kept data waits."""
    _destroyed(harness, "coa3-v3-storage")
    phase_1 = ["--stack=coa3-v3-network", "--stack=coa3-v3-eni-warm", "--stack=coa3-v3-identity"]
    assert harness.run("blocking", *_DEPLOYMENT, *phase_1).returncode == 0
    assert harness.run("blocking", *_DEPLOYMENT).returncode == 1


def test_another_deployments_record_does_not_block(harness: Harness) -> None:
    _destroyed(harness, "coa3-v3-storage", "coa3-v3-identity")
    for other in (["--prefix", "coa3", "--env", "v4"], ["--prefix", "coa4", "--env", "v3"]):
        assert harness.run("blocking", *other, "--region", _REGION).returncode == 0
    assert harness.run("blocking", "--prefix", "coa3", "--env", "v3", "--region", "cn-north-1").returncode == 0


def test_forget_lets_the_deploy_go_on(harness: Harness) -> None:
    _destroyed(harness, "coa3-v3-storage", "coa3-v3-identity")

    part = harness.run("forget", *_DEPLOYMENT, "--stack", "coa3-v3-identity")
    assert part.returncode == 0 and "Forgot 3 recorded resource(s) of coa3-v3" in part.stdout
    still = harness.run("blocking", *_DEPLOYMENT)
    assert still.returncode == 1 and "coa3-v3-idp" not in still.stderr

    rest = harness.run("forget", *_DEPLOYMENT)
    assert rest.returncode == 0 and "Forgot 6 recorded resource(s) of coa3-v3" in rest.stdout
    assert not harness.ledger.exists()
    assert harness.run("blocking", *_DEPLOYMENT).returncode == 0
    assert "Nothing is recorded for coa3-v3" in harness.run("forget", *_DEPLOYMENT).stdout
    assert harness.calls() == []


def test_a_new_teardown_of_a_redeployed_stack_starts_from_the_live_stack(harness: Harness) -> None:
    """Recorded as kept, then deployed again without `forget`: while its stack lives, nothing of it is 'in no stack'."""
    _destroyed(harness, "coa3-v3-storage")
    assert harness.run("blocking", *_DEPLOYMENT).returncode == 1

    harness.deployed("coa3-v3-storage", _STORAGE, _STORAGE_RESOURCES)
    harness.run("record", *_DEPLOYMENT, "--stack", "coa3-v3-storage")

    assert harness.run("blocking", *_DEPLOYMENT).returncode == 0


def test_a_kept_identity_database_is_found_by_its_fixed_name(harness: Harness) -> None:
    """The case the fixed identifier is for: the secrets were deleted and the record cleared, the database
    was not. Without a name to look for, a new stack would create an empty database next to it."""
    harness.answers["rds describe-db-instances --db-instance-identifier coa3-v3-idp"] = {"DBInstances": [{}]}
    cdk_out = harness.cdk_out(**{"coa3-v3-identity": _IDENTITY})

    result = _collisions(harness, cdk_out, "--stack", "coa3-v3-identity")

    assert result.returncode == 1
    err = result.stderr
    assert "ERROR: 1 resource(s) with this deployment's names already exist, in no stack:" in err
    assert any("identity provider database" in line and line.split()[-1] == "coa3-v3-idp" for line in err.splitlines())
    assert (
        f"aws rds modify-db-instance --region {_REGION} --db-instance-identifier NAME --no-deletion-protection" in err
    )


# ── leftovers: after a stack's first creation failed, before the retry ───────


def _failed(harness: Harness, stack: str, template: dict, status: str) -> None:
    harness.answers[f"cloudformation describe-stacks --stack-name {stack}"] = f"{status}\n"
    harness.answers[f"cloudformation get-template --stack-name {stack}"] = template


def _leftovers(harness: Harness, *stacks: str) -> subprocess.CompletedProcess[str]:
    arguments = [arg for stack in stacks for arg in ("--stack", stack)]
    return harness.run("leftovers", *_DEPLOYMENT, "--account", _ACCOUNT, *arguments)


def test_a_creation_that_rolled_back_completely_leaves_nothing(harness: Harness) -> None:
    """No deletion protection in the template: the rollback deleted the database and the secrets."""
    _failed(harness, "coa3-v3-identity", _IDENTITY, "ROLLBACK_COMPLETE")

    result = _leftovers(harness, "coa3-v3-identity")

    assert result.returncode == 0, result.stderr
    assert "coa3-v3-identity is ROLLBACK_COMPLETE: looking for 3 kept resource(s) by their fixed names" in result.stdout
    assert "Nothing of the failed creation is left" in result.stdout
    calls = harness.calls()
    assert "rds describe-db-instances --db-instance-identifier coa3-v3-idp" in calls
    assert "secretsmanager describe-secret --secret-id coa3-v3-idp/database" in calls
    assert "secretsmanager describe-secret --secret-id coa3-v3-entry/ca" in calls


def test_what_a_failed_rollback_left_is_listed_with_how_to_delete_it(harness: Harness) -> None:
    _failed(harness, "coa3-v3-identity", _IDENTITY, "ROLLBACK_FAILED")
    harness.answers["rds describe-db-instances --db-instance-identifier coa3-v3-idp"] = {"DBInstances": [{}]}
    harness.answers["secretsmanager describe-secret --secret-id coa3-v3-entry/ca"] = "None\n"

    result = _leftovers(harness, "coa3-v3-identity")

    assert result.returncode == 1
    err = result.stderr
    assert "ERROR: 2 resource(s) of the failed creation are still there:" in err
    assert any("identity provider database" in line and line.split()[-1] == "coa3-v3-idp" for line in err.splitlines())
    assert any("secret" in line and "coa3-v3-entry/ca" in line for line in err.splitlines())
    assert "coa3-v3-idp/database" not in err  # the rollback deleted that one
    assert "Delete each, run this again until it finds none, then delete the failed stack and deploy again." in err
    assert (
        f"aws rds modify-db-instance --region {_REGION} --db-instance-identifier NAME --no-deletion-protection" in err
    )
    assert (
        f"aws secretsmanager delete-secret --region {_REGION} --secret-id NAME --force-delete-without-recovery" in err
    )
    verbs = {call.split()[1] for call in harness.calls()}
    assert all(verb.startswith(("describe-", "head-", "get-")) for verb in verbs), verbs


@pytest.mark.parametrize(
    "status", ["CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "CREATE_IN_PROGRESS"]
)
def test_a_live_stack_is_refused_its_resources_are_not_leftovers(harness: Harness, status: str) -> None:
    _failed(harness, "coa3-v3-identity", _IDENTITY, status)
    result = _leftovers(harness, "coa3-v3-identity")
    assert result.returncode == 2
    assert f"coa3-v3-identity is {status}, not a stack whose creation failed" in result.stderr
    assert harness.calls() == ["cloudformation describe-stacks --stack-name coa3-v3-identity"]


def test_a_stack_that_is_already_deleted_is_said_not_guessed(harness: Harness) -> None:
    result = _leftovers(harness, "coa3-v3-identity")
    assert result.returncode == 0
    assert "coa3-v3-identity does not exist (any more)" in result.stdout


def test_a_failed_lookup_is_not_reported_as_nothing_left(harness: Harness) -> None:
    _failed(harness, "coa3-v3-identity", _IDENTITY, "ROLLBACK_COMPLETE")
    harness.answers["rds describe-db-instances --db-instance-identifier coa3-v3-idp"] = {
        "error": "An error occurred (AccessDenied) when calling the DescribeDBInstances operation"
    }
    result = _leftovers(harness, "coa3-v3-identity")
    assert result.returncode == 3
    assert "1 lookup(s) failed" in result.stderr and "identity provider database coa3-v3-idp" in result.stderr
    assert "Nothing of the failed creation is left" not in result.stdout
