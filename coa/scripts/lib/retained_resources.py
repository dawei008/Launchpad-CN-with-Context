#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What a deployment's stacks keep when they are deleted, read from the account.

The commands here read AWS (`get-template`, `list-stack-resources`,
`describe-*`, `head-bucket`); nothing is created, changed or deleted. None is on
the deploy path: deploy.sh uses only the record these leave behind
(kept_resources.py, next to this file, which makes no AWS call).

`record`      destroy.sh, before it deletes anything. Reads each stack's DEPLOYED
              template and resources and notes, in the ledger on this host, every
              resource CloudFormation will keep (a retain policy).
`collisions`  an operator, before a deployment on a host that has no such record,
              or to see what really exists: for every stack of a synthesized app
              (a `cdk synth` output directory) that does not exist yet, looks for an
              existing resource under each fixed name a kept resource would get,
              and says which exist and what can be done.

`prune`       destroy.sh, at its end, before kept_resources.py reports: looks for each
              recorded resource of a stack that is gone (the ones that hold data, and
              the security groups) and drops from the record the ones that are not
              there any more (the operator deleted them with the printed commands, or
              destroy.sh did), so that a run after that lists only what still exists.
              A lookup that fails keeps the row.

`leftovers`   an operator, after a stack's FIRST creation failed and before the
              retry. Reads the failed stack's template (it is still there until the
              stack is deleted) and looks for what exists under the fixed names of
              its kept resources: what the rollback could not delete, or left. Each
              has to be deleted by hand before the stack is deleted and created
              again, or the retry fails on the name. Refuses a stack that is live.

Exit status. record, prune: 0 (a failed lookup is a warning; the teardown goes on).
collisions, leftovers: 0 none found, 1 at least one, 3 none found but some lookup
failed, 2 usage (leftovers: also a stack that did not fail its creation).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kept_resources import (  # noqa: E402
    KEEP_POLICIES,
    KINDS,
    OTHER_KIND,
    add_deployment,
    data_rows,
    kind_of,
    ledger_path,
    print_what_to_do,
    read_ledger,
    write_ledger,
)


def warn(message: str) -> None:
    print(f"WARN:  {message}", file=sys.stderr)


def aws(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["aws", *arguments], capture_output=True, text=True, check=False)


# ── record ───────────────────────────────────────────────────────────────────


def resources_kept_by(stack: str, template: dict[str, Any], resources: dict[str, Any]) -> list[dict[str, str]]:
    """The resources of a deployed stack that CloudFormation keeps when the stack is deleted."""
    summaries = resources.get("StackResourceSummaries") or resources.get("StackResources") or []
    physical = {s.get("LogicalResourceId", ""): s.get("PhysicalResourceId", "") for s in summaries}
    rows = []
    for logical_id, resource in (template.get("Resources") or {}).items():
        policy = resource.get("DeletionPolicy")
        if policy not in KEEP_POLICIES:
            continue
        rows.append(
            {
                "stack": stack,
                "type": resource.get("Type", ""),
                "logical_id": logical_id,
                # A resource that was never created (a failed deployment) has no physical id.
                "physical_id": physical.get(logical_id, ""),
                "policy": policy,
            }
        )
    return rows


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def record(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    rows = {(row["stack"], row["logical_id"]): row for row in read_ledger(path)}
    changed = False
    for spec in args.stack:
        stack, _, stack_region = spec.partition("@")
        stack_region = stack_region or args.region
        template_call = aws(
            "cloudformation", "get-template", "--stack-name", stack, "--region", stack_region,
            "--query", "TemplateBody", "--output", "json",
        )  # fmt: skip
        if template_call.returncode != 0:
            if "does not exist" not in template_call.stderr:
                warn(
                    f"Could not read the deployed template of {stack}, so what it keeps is not recorded: "
                    f"{template_call.stderr.strip()}"
                )
            continue
        template = _json(template_call.stdout)
        if not isinstance(template, dict):
            continue  # nothing deployed under that name
        resources_call = aws(
            "cloudformation", "list-stack-resources", "--stack-name", stack, "--region", stack_region,
            "--output", "json",
        )  # fmt: skip
        resources = _json(resources_call.stdout) if resources_call.returncode == 0 else None
        if not isinstance(resources, dict):
            warn(f"Could not list the resources of {stack}: what it keeps is recorded without physical names.")
            resources = {}
        for row in resources_kept_by(stack, template, resources):
            key = (row["stack"], row["logical_id"])
            row["kept"] = ""  # its stack exists: the resource is the stack's, not yet "kept, in no stack"
            # A later run sees a half-deleted stack: keep the physical name the first run saw.
            if key in rows and rows[key]["physical_id"] and not row["physical_id"]:
                continue
            if rows.get(key) != row:
                rows[key] = row
                changed = True
    if changed:
        write_ledger(path, sorted(rows.values(), key=lambda r: (r["stack"], r["type"], r["logical_id"])))
    data = [row for row in rows.values() if kind_of(row["type"]) != OTHER_KIND and row["physical_id"]]
    if data:
        counts: dict[str, int] = {}
        for row in data:
            counts[kind_of(row["type"])] = counts.get(kind_of(row["type"]), 0) + 1
        summary = ", ".join(f"{count} {kind}{'s' if count > 1 else ''}" for kind, count in sorted(counts.items()))
        print(f"This deployment keeps its data: {summary} stay when their stacks are deleted.")
        print(f"  They are listed at the end of this run and recorded in {path}.")
        print("  The databases and the search domain stay attached to the VPC, so the network stack, and a")
        print("  stack whose security group they use, cannot be deleted completely while they exist.")
        print("  To remove the deployment WITH its data instead: deploy it once more with")
        print("  SCL_DATA_RETENTION=ephemeral (that turns the retain policies and deletion protection off")
        print("  in place), then run this script again.")
    return 0


# ── prune ────────────────────────────────────────────────────────────────────


def prune(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    gone = {spec.partition("@")[0] for spec in args.gone}
    rows = read_ledger(path)
    absent: list[dict[str, str]] = []
    of_gone_stacks = [row for row in rows if row["stack"] in gone]
    # The kept resources that hold no data are looked for too where there is a way to: destroy.sh
    # deletes the runtimes' security groups itself (step 7), and a rerun must not list them as kept.
    looked_for = data_rows(of_gone_stacks) + [
        row for row in of_gone_stacks if row["type"] in _NOT_DATA_LABELS and row["physical_id"]
    ]
    for row in looked_for:
        found, note = exists(row["type"], row["physical_id"], args.region)
        if found is None:
            warn(f"Could not look for {_label(row['type'])} {row['physical_id']}, so it stays listed: {note}")
        elif not found:
            absent.append(row)
    if not absent:
        return 0
    write_ledger(path, [row for row in rows if row not in absent])
    print(f"Not there any more, so no longer recorded as kept ({path}):")
    for row in absent:
        print(f"    {_label(row['type']):<40} {row['physical_id']}   (was in {row['stack']})")
    return 0


# Kept resources that hold no data and that prune looks for, with the word it shows for each.
_NOT_DATA_LABELS = {"AWS::EC2::SecurityGroup": "security group"}


def _label(resource_type: str) -> str:
    return _NOT_DATA_LABELS.get(resource_type) or kind_of(resource_type)


# ── collisions ───────────────────────────────────────────────────────────────


def partition_of(region: str) -> str:
    if region.startswith("cn-"):
        return "aws-cn"
    return "aws-us-gov" if region.startswith("us-gov-") else "aws"


def resolve(value: Any, account: str, region: str) -> str | None:
    """A template value as text, or None when it is only known at deploy time."""
    pseudo = {"AWS::AccountId": account, "AWS::Region": region, "AWS::Partition": partition_of(region)}
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        (function, argument), = value.items()  # fmt: skip
        if function == "Ref":
            return pseudo.get(argument)
        if function == "Fn::Join" and isinstance(argument, list) and len(argument) == 2:
            parts = [resolve(part, account, region) for part in argument[1]]
            return None if any(part is None for part in parts) else str(argument[0]).join(parts)  # type: ignore[arg-type]
        if function == "Fn::Sub" and isinstance(argument, str):
            text = argument
            for name, replacement in pseudo.items():
                text = text.replace("${" + name + "}", replacement)
            return None if "${" in text else text
    return None


def named_kept_resources(template: dict[str, Any], account: str, region: str) -> list[tuple[str, str]]:
    """`(type, name)` of the kept resources of a synthesized stack that have a fixed name."""
    found = []
    for resource in (template.get("Resources") or {}).values():
        if resource.get("DeletionPolicy") not in KEEP_POLICIES or resource.get("Type") not in KINDS:
            continue
        name = resolve((resource.get("Properties") or {}).get(KINDS[resource["Type"]][1]), account, region)
        if name:
            found.append((resource["Type"], name))
    return found


# type -> (aws arguments before the region, markers of "there is none" in the error)
_PROBES: dict[str, tuple[list[str], tuple[str, ...]]] = {
    "AWS::DynamoDB::Table": (["dynamodb", "describe-table", "--table-name", "NAME"], ("ResourceNotFoundException",)),
    "AWS::S3::Bucket": (["s3api", "head-bucket", "--bucket", "NAME"], ("404", "Not Found", "NoSuchBucket")),
    "AWS::Neptune::DBCluster": (
        ["neptune", "describe-db-clusters", "--db-cluster-identifier", "NAME"],
        ("DBClusterNotFoundFault",),
    ),
    "AWS::Neptune::DBInstance": (
        ["neptune", "describe-db-instances", "--db-instance-identifier", "NAME"],
        ("DBInstanceNotFound",),
    ),
    "AWS::Neptune::DBSubnetGroup": (
        ["neptune", "describe-db-subnet-groups", "--db-subnet-group-name", "NAME"],
        ("DBSubnetGroupNotFoundFault",),
    ),
    "AWS::OpenSearchService::Domain": (
        ["opensearch", "describe-domain", "--domain-name", "NAME"],
        ("ResourceNotFoundException",),
    ),
    "AWS::RDS::DBInstance": (
        ["rds", "describe-db-instances", "--db-instance-identifier", "NAME"],
        ("DBInstanceNotFound",),
    ),
    "AWS::RDS::DBSubnetGroup": (
        ["rds", "describe-db-subnet-groups", "--db-subnet-group-name", "NAME"],
        ("DBSubnetGroupNotFoundFault",),
    ),
    "AWS::SecretsManager::Secret": (
        ["secretsmanager", "describe-secret", "--secret-id", "NAME", "--query", "DeletedDate", "--output", "text"],
        ("ResourceNotFoundException",),
    ),
    "AWS::EC2::SecurityGroup": (
        ["ec2", "describe-security-groups", "--group-ids", "NAME"],
        ("InvalidGroup.NotFound",),
    ),
    "AWS::Logs::LogGroup": (
        [
            "logs",
            "describe-log-groups",
            "--log-group-name-prefix",
            "NAME",
            "--query",
            "logGroups[].logGroupName",
            "--output",
            "json",
        ],
        (),
    ),  # fmt: skip
}


def exists(resource_type: str, name: str, region: str) -> tuple[bool | None, str]:
    """Whether a resource of that type and name exists: (True/False, a note) or (None, why it is unknown)."""
    arguments, absent_markers = _PROBES[resource_type]
    call = aws(*[name if a == "NAME" else a for a in arguments], "--region", region)
    if call.returncode != 0:
        if any(marker in call.stderr for marker in absent_markers):
            return False, ""
        if resource_type == "AWS::S3::Bucket" and ("403" in call.stderr or "Forbidden" in call.stderr):
            return True, "exists, and this identity may not read it: it may be another account's"
        return None, call.stderr.strip() or f"exit {call.returncode}"
    if resource_type == "AWS::Logs::LogGroup":
        names = _json(call.stdout)
        return (isinstance(names, list) and name in names), ""
    if resource_type == "AWS::SecretsManager::Secret" and call.stdout.strip() not in ("", "None"):
        return True, "scheduled for deletion: its name stays taken until it is purged"
    return True, ""


def stack_state(stack: str, region: str) -> str:
    """`absent`, `present` or `unknown` for a stack name."""
    call = aws(
        "cloudformation", "describe-stacks", "--stack-name", stack, "--region", region,
        "--query", "Stacks[0].StackStatus", "--output", "text",
    )  # fmt: skip
    if call.returncode != 0:
        return "absent" if "does not exist" in call.stderr else "unknown"
    status = call.stdout.strip()
    # A stack that only holds change sets owns no resource yet.
    return "absent" if status in ("", "None", "DELETE_COMPLETE", "REVIEW_IN_PROGRESS") else "present"


def collisions(args: argparse.Namespace) -> int:
    cdk_out = Path(args.cdk_out)
    templates = {p.name[: -len(".template.json")]: p for p in sorted(cdk_out.glob("*.template.json"))}
    selected = args.stack or sorted(templates)
    missing = [stack for stack in selected if stack not in templates]
    if missing:
        print(f"retained-resources: not in {cdk_out}: {', '.join(missing)}", file=sys.stderr)
        return 2
    account = args.account
    taken: list[tuple[str, str, str, str]] = []
    unknown: list[str] = []
    for stack in selected:
        state = stack_state(stack, args.region)
        if state == "present":
            continue  # its resources are its own; an update creates none of them again
        if state == "unknown":
            unknown.append(f"stack {stack}")
            continue
        template = _json(templates[stack].read_text())
        if not isinstance(template, dict):
            unknown.append(f"template of {stack}")
            continue
        if not account:  # only needed, and only looked up, when a stack is about to be created
            call = aws("sts", "get-caller-identity", "--query", "Account", "--output", "text")
            account = call.stdout.strip() if call.returncode == 0 else ""
        for resource_type, name in named_kept_resources(template, account, args.region):
            found, note = exists(resource_type, name, args.region)
            if found is None:
                unknown.append(f"{kind_of(resource_type)} {name} ({note})")
            elif found:
                taken.append((stack, resource_type, name, note))
    if taken:
        refuse(args, taken)
        return 1
    if unknown:
        print(
            "NOTE: could not check whether resources kept by an earlier deployment stand in the way of\n"
            f"  creating new stacks ({len(unknown)} lookup(s) failed, the first: {unknown[0]}). Going on:\n"
            "  CloudFormation refuses a name that is taken, and the stack then rolls back.",
            file=sys.stderr,
        )
        return 3
    return 0


# The states a stack is left in when its creation failed (or its deletion after that).
FAILED_CREATION_STATES = ("ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "CREATE_FAILED", "DELETE_FAILED")


def leftovers(args: argparse.Namespace) -> int:
    account = args.account
    found: list[tuple[str, str, str, str]] = []
    unknown: list[str] = []
    for stack in args.stack:
        status_call = aws(
            "cloudformation", "describe-stacks", "--stack-name", stack, "--region", args.region,
            "--query", "Stacks[0].StackStatus", "--output", "text",
        )  # fmt: skip
        if status_call.returncode != 0:
            if "does not exist" in status_call.stderr:
                print(f"  --   {stack} does not exist (any more): its template cannot be read, nothing looked for")
                continue
            unknown.append(f"stack {stack} ({status_call.stderr.strip()})")
            continue
        status = status_call.stdout.strip()
        if status not in FAILED_CREATION_STATES:
            print(
                f"retained-resources: {stack} is {status}, not a stack whose creation failed: its resources "
                "are its own, not leftovers. Nothing looked for.",
                file=sys.stderr,
            )
            return 2
        template_call = aws(
            "cloudformation", "get-template", "--stack-name", stack, "--region", args.region,
            "--query", "TemplateBody", "--output", "json",
        )  # fmt: skip
        template = _json(template_call.stdout) if template_call.returncode == 0 else None
        if not isinstance(template, dict):
            unknown.append(f"template of {stack} ({template_call.stderr.strip()})")
            continue
        if not account:
            call = aws("sts", "get-caller-identity", "--query", "Account", "--output", "text")
            account = call.stdout.strip() if call.returncode == 0 else ""
        names = named_kept_resources(template, account, args.region)
        print(f"  ->   {stack} is {status}: looking for {len(names)} kept resource(s) by their fixed names")
        for resource_type, name in names:
            exists_now, note = exists(resource_type, name, args.region)
            if exists_now is None:
                unknown.append(f"{kind_of(resource_type)} {name} ({note})")
            elif exists_now:
                found.append((stack, resource_type, name, note))
    if found:
        order = [kind for kind, _ in KINDS.values()]
        print(f"ERROR: {len(found)} resource(s) of the failed creation are still there:", file=sys.stderr)
        for stack, resource_type, name, note in found:
            print(
                f"    {stack:<28} {kind_of(resource_type):<40} {name}{'   [' + note + ']' if note else ''}",
                file=sys.stderr,
            )
        print(
            "  They are empty (the stack never finished), and the retry would fail on their names.\n"
            "  Delete each, run this again until it finds none, then delete the failed stack and deploy again.",
            file=sys.stderr,
        )
        print_what_to_do(sorted({kind_of(t) for _, t, _, _ in found}, key=order.index), args.region, sys.stderr)
        return 1
    if unknown:
        print(
            f"NOTE: {len(unknown)} lookup(s) failed, the first: {unknown[0]}. Nothing else was found.",
            file=sys.stderr,
        )
        return 3
    print("Nothing of the failed creation is left under the kept resources' names.")
    return 0


def refuse(args: argparse.Namespace, taken: list[tuple[str, str, str, str]]) -> None:
    """Say which resources stand in the way of the stacks to create, and what can be done."""
    ledger = ledger_path(args.prefix, args.env, args.region)
    stacks = ", ".join(sorted({stack for stack, *_ in taken}))
    order = [kind for kind, _ in KINDS.values()]
    lines = [f"ERROR: {len(taken)} resource(s) with this deployment's names already exist, in no stack:"]
    for stack, resource_type, name, note in taken:
        lines.append(f"    {stack:<28} {kind_of(resource_type):<40} {name}{'   [' + note + ']' if note else ''}")
    lines += [
        "  Those stacks do not exist yet, and CloudFormation cannot create a resource whose name is taken:",
        f"  {stacks} would fail and roll back.",
        f"  The resources were most likely kept when an earlier {args.prefix}-{args.env} was destroyed",
        "  (data_retention=retain keeps a deployment's data on purpose)."
        + (f" That teardown recorded what it kept in {ledger}." if ledger.exists() else ""),
        "  Choose one:",
        "    1. Keep the data: import the resources into the new stacks before deploying them",
        "       (CloudFormation resource import), once per stack named above:",
        "         pnpm --filter coa-infra exec cdk import <stack> <the --context arguments of this deploy>",
        "       cdk asks for each resource's name; give the names listed above.",
        "    2. Discard the data: delete each resource for good, then deploy again.",
    ]
    print("\n".join(lines), file=sys.stderr)
    print_what_to_do(sorted({kind_of(t) for _, t, _, _ in taken}, key=order.index), args.region, sys.stderr, "       ")
    print("    3. Leave them as they are and deploy under another environment name.", file=sys.stderr)


# ── command line ─────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("record", help="note what the given live stacks keep when deleted")
    add_deployment(sub)
    sub.add_argument("--stack", action="append", default=[], metavar="NAME[@REGION]")
    sub.set_defaults(run=record)

    sub = commands.add_parser("prune", help="drop from the record what the deleted stacks kept and is gone since")
    add_deployment(sub)
    sub.add_argument("--gone", action="append", default=[], metavar="NAME[@REGION]")
    sub.set_defaults(run=prune)

    sub = commands.add_parser("collisions", help="look for existing resources under the names of stacks to create")
    add_deployment(sub)
    sub.add_argument("--cdk-out", required=True)
    sub.add_argument("--account", default="")
    sub.add_argument("--stack", action="append", default=[], help="only these stacks (default: every stack)")
    sub.set_defaults(run=collisions)

    sub = commands.add_parser("leftovers", help="after a failed first creation: what is still there by name")
    add_deployment(sub)
    sub.add_argument("--account", default="")
    sub.add_argument("--stack", action="append", required=True, help="the stack whose creation failed (repeatable)")
    sub.set_defaults(run=leftovers)

    args = parser.parse_args(argv)
    return int(args.run(args))


if __name__ == "__main__":
    sys.exit(main())
