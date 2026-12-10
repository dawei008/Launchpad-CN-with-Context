#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The record of what a destroyed deployment kept, and what a redeployment does about it.

A deployment keeps its data unless it is declared ephemeral (`data_retention`,
infra/lib/utils/environment-policy.ts): tables, buckets, the graph database, the
search domain, the identity provider's database and the secrets carry a retain
policy, so deleting their stack leaves them in the account, under the deployment's
names and in no stack. destroy.sh records them in a ledger file on the host it runs
on (the `record` command of retained_resources.py, next to this file, reads the
deployed stacks). This module reads and writes that file and nothing else: it makes
no AWS call, so it adds nothing to what the deploy path's role must be allowed.

`report`    destroy.sh, at its end: marks the recorded resources of the stacks that
            are gone as kept, lists them and says what can be done with them.
`blocking`  deploy.sh, before it touches a stack: a resource that was kept still has
            its name, and CloudFormation cannot create one that exists, so a stack
            created over it fails and rolls back. Refuses (exit 1) while the ledger
            lists kept resources for the stacks about to be deployed, saying which
            and what to do.
`forget`    the operator, after importing the kept resources into the new stacks or
            deleting them: drops them from the ledger, so that `blocking` passes.
`keep`      destroy.sh, after it deleted a stack with `--retain-resources`: records the
            security groups it kept out of the delete (no retain policy names them, so
            `record` does not), so that every later run answers for them.
`security-groups`  destroy.sh, before it sweeps: the recorded security groups, one id a
            line, whichever way they were kept.

The ledger is one host's memory. On a host that never ran the teardown there is no
ledger and `blocking` passes; the `collisions` command of retained_resources.py asks
the account itself and can be run there by hand.

Exit status. report, forget, keep, security-groups: 0. blocking: 0 nothing recorded, 1 refuse, 2 usage.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path
from typing import Any

KEEP_POLICIES = ("Retain", "RetainExceptOnCreate")

# type -> (kind shown to the operator, property holding the physical name)
KINDS: dict[str, tuple[str, str]] = {
    "AWS::DynamoDB::Table": ("table", "TableName"),
    "AWS::S3::Bucket": ("bucket", "BucketName"),
    "AWS::Neptune::DBCluster": ("graph database cluster", "DBClusterIdentifier"),
    "AWS::Neptune::DBInstance": ("graph database instance", "DBInstanceIdentifier"),
    "AWS::Neptune::DBSubnetGroup": ("graph database subnet group", "DBSubnetGroupName"),
    "AWS::OpenSearchService::Domain": ("search domain", "DomainName"),
    "AWS::RDS::DBInstance": ("identity provider database", "DBInstanceIdentifier"),
    "AWS::RDS::DBSubnetGroup": ("identity provider database subnet group", "DBSubnetGroupName"),
    "AWS::SecretsManager::Secret": ("secret", "Name"),
    "AWS::Logs::LogGroup": ("log group", "LogGroupName"),
}
OTHER_KIND = "other"

# What it takes to remove one for good, per kind. NAME stands for the resource's name.
REMOVAL: dict[str, list[str]] = {
    "table": [
        "aws dynamodb update-table --region {region} --table-name NAME --no-deletion-protection-enabled",
        "aws dynamodb delete-table --region {region} --table-name NAME",
    ],
    "bucket": [
        "aws s3 rm --region {region} s3://NAME --recursive   # a versioned bucket also needs its versions deleted",
        "aws s3api delete-bucket --region {region} --bucket NAME",
    ],
    "graph database instance": [
        "aws neptune delete-db-instance --region {region} --db-instance-identifier NAME",
    ],
    "graph database cluster": [
        "aws neptune modify-db-cluster --region {region} --db-cluster-identifier NAME"
        " --no-deletion-protection --apply-immediately",
        "aws neptune delete-db-cluster --region {region} --db-cluster-identifier NAME"
        " --final-db-snapshot-identifier <snapshot name>   # after its instances are deleted",
    ],
    "graph database subnet group": [
        "aws neptune delete-db-subnet-group --region {region} --db-subnet-group-name NAME   # after the cluster",
    ],
    "search domain": ["aws opensearch delete-domain --region {region} --domain-name NAME"],
    "identity provider database": [
        "aws rds modify-db-instance --region {region} --db-instance-identifier NAME"
        " --no-deletion-protection --apply-immediately",
        "aws rds delete-db-instance --region {region} --db-instance-identifier NAME"
        " --final-db-snapshot-identifier <snapshot name>",
    ],
    "identity provider database subnet group": [
        "aws rds delete-db-subnet-group --region {region} --db-subnet-group-name NAME   # after the database",
    ],
    "secret": [
        "aws secretsmanager delete-secret --region {region} --secret-id NAME --force-delete-without-recovery",
    ],
    "log group": ["aws logs delete-log-group --region {region} --log-group-name NAME"],
}

# `kept` is "yes" once the resource's stack was seen gone: only then is it in no stack.
LEDGER_FIELDS: list[str] = ["stack", "type", "logical_id", "physical_id", "policy", "kept"]


def kind_of(resource_type: str) -> str:
    return KINDS.get(resource_type, (OTHER_KIND, ""))[0]


# ── the ledger ───────────────────────────────────────────────────────────────


def ledger_path(prefix: str, env: str, region: str) -> Path:
    """Where the kept resources of `<prefix>-<env>` in `region` are recorded on this host.

    Outside the checkout (a deploy runs only from a clean one) and outside /tmp (a
    teardown may be resumed hours later). SCL_RETAINED_RECORD_DIR overrides the directory.
    """
    directory = os.environ.get("SCL_RETAINED_RECORD_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
        "coa-retained",
    )
    return Path(directory) / f"{prefix}-{env}.{region}.tsv"


def read_ledger(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="") as handle:
        return [row for row in csv.DictReader(handle, delimiter="\t") if row.get("stack")]


def write_ledger(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, LEDGER_FIELDS, delimiter="\t", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def data_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """The rows that are data-bearing resources with a physical name, in the order they are shown."""
    order = [kind for kind, _ in KINDS.values()]
    data = [row for row in rows if kind_of(row["type"]) != OTHER_KIND and row["physical_id"]]
    return sorted(data, key=lambda r: (order.index(kind_of(r["type"])), r["stack"], r["physical_id"]))


def print_resources(rows: list[dict[str, str]], stream: Any) -> None:
    for row in rows:
        print(f"    {kind_of(row['type']):<40} {row['physical_id']}   (was in {row['stack']})", file=stream)


def print_what_to_do(kinds: list[str], region: str, stream: Any = None, indent: str = "  ") -> None:
    out = stream or sys.stdout
    order = [kind for kind, _ in KINDS.values()]
    print(f"{indent}To delete one for good (its data with it), by kind:", file=out)
    for kind in sorted(set(kinds), key=order.index):
        for command in REMOVAL.get(kind, []):
            print(f"{indent}  {kind}: {command.format(region=region)}", file=out)


def tool(args: argparse.Namespace, command: str) -> str:
    return (
        f"python3 {Path(__file__).resolve()} {command} --prefix {args.prefix} --env {args.env} --region {args.region}"
    )


# ── report ───────────────────────────────────────────────────────────────────


def report(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    gone = {spec.partition("@")[0] for spec in args.gone}
    rows = read_ledger(path)
    newly_kept = [row for row in rows if row["stack"] in gone and row.get("kept") != "yes"]
    if newly_kept:
        for row in newly_kept:
            row["kept"] = "yes"
        write_ledger(path, rows)
    kept = [row for row in rows if row["stack"] in gone and row["physical_id"]]
    data = data_rows(kept)
    if not data:
        return 0
    print(f"Kept: {len(data)} resource(s) that hold data, on purpose (a retain policy in their stack). They are in")
    print("  no stack now and keep their names:")
    print_resources(data, sys.stdout)
    if len(kept) > len(data):
        print(f"  Also kept, by their own retain policy: {len(kept) - len(data)} other resource(s) (see the record).")
    print(f"  Recorded in {path}.")
    print(f"  A redeployment of {args.prefix}-{args.env} from this host is refused while they are recorded there:")
    print("  CloudFormation cannot create a resource whose name is taken. Then either import them into the new")
    print("  stacks to keep the data (`cdk import <stack>`, CloudFormation resource import), or delete them for")
    print("  good, or deploy under another environment name; and after importing or deleting them:")
    print(f"    {tool(args, 'forget')}")
    print_what_to_do([kind_of(row["type"]) for row in data], args.region)
    return 0


# ── blocking ─────────────────────────────────────────────────────────────────


def blocking(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    selected = set(args.stack)
    rows = [row for row in read_ledger(path) if row.get("kept") == "yes" and (not selected or row["stack"] in selected)]
    data = data_rows(rows)
    if not data:
        return 0
    err = sys.stderr
    stacks = ", ".join(sorted({row["stack"] for row in data}))
    print(
        f"ERROR: {len(data)} resource(s) an earlier {args.prefix}-{args.env} kept when it was destroyed are", file=err
    )
    print(f"  recorded on this host ({path}):", file=err)
    print_resources(data, err)
    print("  They hold that deployment's data (data_retention=retain keeps it on purpose), are in no stack,", file=err)
    print("  and still have the names this deployment gives its own. CloudFormation cannot create a resource", file=err)
    print(f"  whose name is taken: {stacks} would fail and roll back.", file=err)
    print("  Choose one, then run the deploy again:", file=err)
    print("    1. Keep the data: import the resources into the new stacks (CloudFormation resource import),", file=err)
    print("       once per stack named above, giving cdk the names listed when it asks:", file=err)
    print("         pnpm --filter coa-infra exec cdk import <stack> <the --context arguments of this deploy>", file=err)
    print("    2. Discard the data: delete each resource for good.", file=err)
    print_what_to_do([kind_of(row["type"]) for row in data], args.region, err, "       ")
    print("    3. Leave them as they are and deploy under another environment name.", file=err)
    print("  After 1 or 2 (or if they are gone already), tell this host so:", file=err)
    print(f"    {tool(args, 'forget')}", file=err)
    print("  To see what really exists in the account under these names, run the `collisions` command of", file=err)
    print("  retained_resources.py (same directory as this script) with credentials that may read them.", file=err)
    return 1


# ── forget ───────────────────────────────────────────────────────────────────


def forget(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    rows = read_ledger(path)
    selected = set(args.stack)
    left = [row for row in rows if selected and row["stack"] not in selected]
    dropped = len(rows) - len(left)
    if not rows:
        print(f"Nothing is recorded for {args.prefix}-{args.env} in {args.region} ({path}).")
        return 0
    if left:
        write_ledger(path, left)
    else:
        path.unlink()
    print(f"Forgot {dropped} recorded resource(s) of {args.prefix}-{args.env} ({path}).")
    return 0


# What `keep` writes in the policy column: kept by destroy.sh, not by the template.
KEPT_BY_DESTROY = "destroy.sh"
SECURITY_GROUP = "AWS::EC2::SecurityGroup"


def keep(args: argparse.Namespace) -> int:
    path = ledger_path(args.prefix, args.env, args.region)
    rows = read_ledger(path)
    known = {(row["stack"], row["logical_id"]) for row in rows}
    for spec in args.group:
        logical, _, physical = spec.partition("=")
        if not logical or not physical.startswith("sg-") or (args.stack, logical) in known:
            continue
        rows.append(
            {
                "stack": args.stack,
                "type": SECURITY_GROUP,
                "logical_id": logical,
                "physical_id": physical,
                "policy": KEPT_BY_DESTROY,
                "kept": "yes",
            }
        )
        known.add((args.stack, logical))
    write_ledger(path, sorted(rows, key=lambda r: (r["stack"], r["type"], r["logical_id"])))
    return 0


def security_groups(args: argparse.Namespace) -> int:
    seen: set[str] = set()
    for row in read_ledger(ledger_path(args.prefix, args.env, args.region)):
        group = row["physical_id"]
        if row["type"] == SECURITY_GROUP and group.startswith("sg-") and group not in seen:
            seen.add(group)
            print(group)
    return 0


# ── command line ─────────────────────────────────────────────────────────────


def add_deployment(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--prefix", required=True)
    sub.add_argument("--env", required=True)
    sub.add_argument("--region", required=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("report", help="list what the given deleted stacks kept")
    add_deployment(sub)
    sub.add_argument("--gone", action="append", default=[], metavar="NAME[@REGION]")
    sub.set_defaults(run=report)

    sub = commands.add_parser("blocking", help="refuse a deploy over resources recorded as kept")
    add_deployment(sub)
    sub.add_argument("--stack", action="append", default=[], help="only these stacks (default: every stack)")
    sub.set_defaults(run=blocking)

    sub = commands.add_parser("forget", help="drop the record, after importing or deleting what was kept")
    add_deployment(sub)
    sub.add_argument("--stack", action="append", default=[], help="only these stacks (default: every stack)")
    sub.set_defaults(run=forget)

    sub = commands.add_parser("keep", help="record security groups destroy.sh kept out of a stack's delete")
    add_deployment(sub)
    sub.add_argument("--stack", required=True, help="the stack they were kept out of")
    sub.add_argument("--group", action="append", default=[], metavar="LOGICAL_ID=sg-ID")
    sub.set_defaults(run=keep)

    sub = commands.add_parser("security-groups", help="the recorded security groups, one id a line")
    add_deployment(sub)
    sub.set_defaults(run=security_groups)

    args = parser.parse_args(argv)
    return int(args.run(args))


if __name__ == "__main__":
    sys.exit(main())
