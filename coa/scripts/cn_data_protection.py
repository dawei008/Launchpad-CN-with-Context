#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Turn on, and check, the deletion protection of a deployment's tables and databases. The step after a deploy.
Before a teardown of an ephemeral deployment, turn it off again where a stack deletes the resource.

A deployment keeps its data unless it is declared ephemeral (`data_retention`,
infra/lib/utils/environment-policy.ts). Its DynamoDB tables, its graph database
cluster and the identity provider's database are kept when their stack is deleted
(a retain policy), and they are also meant to be protected against deletion. That
protection is deliberately NOT in the templates: a protected resource cannot be
deleted by anyone, CloudFormation's rollback of a failed first creation included,
so a stack that failed half-way would stop in ROLLBACK_FAILED with a database
behind it that has to be unprotected and deleted by hand before the retry. It is
turned on here instead, once the stacks exist.

  scripts/cn_data_protection.py --prefix <prefix> --env <env> --region <region> --phase 1 --enable
  scripts/cn_data_protection.py --prefix <prefix> --env <env> --region <region> --enable
  scripts/cn_data_protection.py --prefix <prefix> --env <env> --region <region>            # check only
  scripts/cn_data_protection.py --prefix <prefix> --env <env> --region <region> --disable  # before a teardown

`--phase 1` looks at the identity stack alone (what deploy phase 1 creates);
without it, at every stack that holds such a resource. What is protected is read
from each stack's DEPLOYED template: the resources of the three kinds that carry a
retain policy. Resources that go with their stack (an ephemeral deployment) are
left alone and said so.

`--disable` is for the teardown of a deployment that was redeployed as ephemeral.
That redeploy states `false` in the templates, and CloudFormation applies it to the
two databases but not to a table whose protection was turned on here, outside the
template: the tables stay protected and their stacks end in DELETE_FAILED. It turns
the protection off for the resources the DEPLOYED template deletes with their stack
and reads each back. A resource its stack keeps is never touched, so on a deployment
that keeps its data it changes nothing. A stack that no longer exists is passed over.
scripts/destroy.sh runs it before it deletes anything.

Run it with credentials that may change those resources (an operator's, not the
build host's: its role only deploys through the CDK roles). It changes nothing but
the deletion-protection setting, and only with `--enable` or `--disable`.

Exit status: 0 every kept table and database is protected (after `--enable`: was
turned on where needed and read back as on; after `--disable`: nothing a stack
deletes is protected any more); 1 one is not, a stack is missing, or a call failed
(the message says which); 2 usage, or a frozen live environment.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from deploy_target import target_refusal  # noqa: E402

KEEP_POLICIES = ("Retain", "RetainExceptOnCreate")

# The stacks that can hold a table, the graph database or the identity provider's
# database, by the last part of their name. infra/test/environment-policy-app.test.ts
# compares this list with the synthesized app. Phase 1 creates only the first.
DATA_STACKS = ("identity", "storage", "authnz", "namespace", "sources", "serve", "metric-service", "ontology", "mcp")
PHASE_1_STACKS = ("identity",)

KINDS = {
    "AWS::DynamoDB::Table": "table",
    "AWS::Neptune::DBCluster": "graph database cluster",
    "AWS::RDS::DBInstance": "identity provider database",
}

# Seconds between two reads of a setting that was just changed, and how many reads.
_SETTLE_SECONDS = float(os.environ.get("CN_DATA_PROTECTION_SETTLE_SECONDS", "5"))
_SETTLE_READS = 6


def _aws(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["aws", *arguments], capture_output=True, text=True, check=False)


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _is_on(text: str) -> bool:
    return text.strip().lower() == "true"


def protection(resource_type: str, name: str, region: str) -> tuple[bool | None, str]:
    """Whether deletion protection is on: (True/False, "") or (None, why it could not be read)."""
    if resource_type == "AWS::DynamoDB::Table":
        call = _aws(
            "dynamodb", "describe-table", "--table-name", name, "--region", region,
            "--query", "Table.DeletionProtectionEnabled", "--output", "text",
        )  # fmt: skip
    elif resource_type == "AWS::Neptune::DBCluster":
        call = _aws(
            "neptune", "describe-db-clusters", "--db-cluster-identifier", name, "--region", region,
            "--query", "DBClusters[0].DeletionProtection", "--output", "text",
        )  # fmt: skip
    else:
        call = _aws(
            "rds", "describe-db-instances", "--db-instance-identifier", name, "--region", region,
            "--query", "DBInstances[0].DeletionProtection", "--output", "text",
        )  # fmt: skip
    if call.returncode != 0:
        return None, call.stderr.strip() or f"exit {call.returncode}"
    return _is_on(call.stdout), ""


def turn_on(resource_type: str, name: str, region: str) -> str:
    """Turn deletion protection on; returns "" or why the call failed."""
    if resource_type == "AWS::DynamoDB::Table":
        call = _aws(
            "dynamodb", "update-table", "--table-name", name, "--region", region,
            "--deletion-protection-enabled", "--query", "TableDescription.TableName", "--output", "text",
        )  # fmt: skip
    elif resource_type == "AWS::Neptune::DBCluster":
        call = _aws(
            "neptune", "modify-db-cluster", "--db-cluster-identifier", name, "--region", region,
            "--deletion-protection", "--apply-immediately",
            "--query", "DBCluster.DBClusterIdentifier", "--output", "text",
        )  # fmt: skip
    else:
        call = _aws(
            "rds", "modify-db-instance", "--db-instance-identifier", name, "--region", region,
            "--deletion-protection", "--apply-immediately",
            "--query", "DBInstance.DBInstanceIdentifier", "--output", "text",
        )  # fmt: skip
    return "" if call.returncode == 0 else (call.stderr.strip() or f"exit {call.returncode}")


def turn_off(resource_type: str, name: str, region: str) -> str:
    """Turn deletion protection off; returns "" or why the call failed."""
    if resource_type == "AWS::DynamoDB::Table":
        call = _aws(
            "dynamodb", "update-table", "--table-name", name, "--region", region,
            "--no-deletion-protection-enabled", "--query", "TableDescription.TableName", "--output", "text",
        )  # fmt: skip
    elif resource_type == "AWS::Neptune::DBCluster":
        call = _aws(
            "neptune", "modify-db-cluster", "--db-cluster-identifier", name, "--region", region,
            "--no-deletion-protection", "--apply-immediately",
            "--query", "DBCluster.DBClusterIdentifier", "--output", "text",
        )  # fmt: skip
    else:
        call = _aws(
            "rds", "modify-db-instance", "--db-instance-identifier", name, "--region", region,
            "--no-deletion-protection", "--apply-immediately",
            "--query", "DBInstance.DBInstanceIdentifier", "--output", "text",
        )  # fmt: skip
    return "" if call.returncode == 0 else (call.stderr.strip() or f"exit {call.returncode}")


STACK_MISSING = "the stack does not exist"


def stack_targets(stack: str, region: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]], str]:
    """The stack's tables and databases: (kept ones, ones that go with the stack, a problem or "").

    Each is `(resource type, physical name)`, read from the deployed template and resources.
    """
    template_call = _aws(
        "cloudformation", "get-template", "--stack-name", stack, "--region", region,
        "--query", "TemplateBody", "--output", "json",
    )  # fmt: skip
    if template_call.returncode != 0:
        if "does not exist" in template_call.stderr:
            return [], [], STACK_MISSING
        return [], [], f"its template could not be read: {template_call.stderr.strip()}"
    template = _json(template_call.stdout)
    if not isinstance(template, dict):
        return [], [], "its template could not be read"
    resources_call = _aws(
        "cloudformation", "list-stack-resources", "--stack-name", stack, "--region", region, "--output", "json"
    )
    listed = _json(resources_call.stdout) if resources_call.returncode == 0 else None
    if not isinstance(listed, dict):
        return [], [], f"its resources could not be listed: {resources_call.stderr.strip()}"
    physical = {
        summary.get("LogicalResourceId", ""): summary.get("PhysicalResourceId", "")
        for summary in listed.get("StackResourceSummaries") or []
    }
    kept, transient = [], []
    for logical_id, resource in (template.get("Resources") or {}).items():
        resource_type = resource.get("Type")
        if resource_type not in KINDS:
            continue
        name = physical.get(logical_id, "")
        if not name:
            return [], [], f"{logical_id} has no physical name: the stack is not completely created"
        (kept if resource.get("DeletionPolicy") in KEEP_POLICIES else transient).append((resource_type, name))
    return kept, transient, ""


def run(args: argparse.Namespace) -> int:
    suffixes = PHASE_1_STACKS if args.phase == "1" else DATA_STACKS
    problems: list[str] = []
    checked = turned_on = left_alone = 0
    for suffix in suffixes:
        stack = f"{args.prefix}-{args.env}-{suffix}"
        kept, transient, problem = stack_targets(stack, args.region)
        if problem:
            problems.append(f"{stack}: {problem}")
            continue
        for resource_type, name in transient:
            left_alone += 1
            label = f"{KINDS[resource_type]} {name} ({stack})"
            state, _ = protection(resource_type, name, args.region)
            if state:
                # turned on while the deployment still kept its data; the template's `false` did not reach it
                print(
                    f"  WARN: {label} goes with its stack but its deletion protection is ON: the stack cannot be "
                    "deleted until it is off (the same command with --disable)"
                )
            else:
                print(f"  --   {label} goes with its stack: left unprotected on purpose")
        for resource_type, name in kept:
            checked += 1
            label = f"{KINDS[resource_type]} {name} ({stack})"
            state, why = protection(resource_type, name, args.region)
            if state is None:
                problems.append(f"{label}: its deletion protection could not be read: {why}")
                continue
            if state:
                print(f"  OK:  {label}: deletion protection is on")
                continue
            if not args.enable:
                problems.append(f"{label}: deletion protection is OFF")
                continue
            failure = turn_on(resource_type, name, args.region)
            if failure:
                problems.append(f"{label}: deletion protection could not be turned on: {failure}")
                continue
            # Read back: the step is done only when the setting is seen to be on.
            for attempt in range(_SETTLE_READS):
                state, why = protection(resource_type, name, args.region)
                if state:
                    break
                if attempt + 1 < _SETTLE_READS:
                    time.sleep(_SETTLE_SECONDS)
            if state:
                turned_on += 1
                print(f"  OK:  {label}: deletion protection turned on")
            else:
                problems.append(
                    f"{label}: deletion protection was asked for but still reads as off" + (f" ({why})" if why else "")
                )
    scope = "the identity stack" if args.phase == "1" else "every stack with a table or a database"
    if not problems and checked == 0 and left_alone == 0:
        problems.append("no table or database was found: nothing would be protected")
    if problems:
        print(f"ERROR: deletion protection of {args.prefix}-{args.env} is not complete ({scope}):", file=sys.stderr)
        for problem in problems:
            print(f"    {problem}", file=sys.stderr)
        if not args.enable:
            print("  Turn it on with the same command and --enable.", file=sys.stderr)
        else:
            print(
                "  Run the same command again once the cause is gone (a database that is still being\n"
                "  created, backed up or modified refuses the change; a missing stack was not deployed).",
                file=sys.stderr,
            )
        return 1
    if checked == 0:
        print(f"{args.prefix}-{args.env}: an ephemeral deployment: its data goes with its stacks, nothing to protect.")
        return 0
    print(
        f"{args.prefix}-{args.env}: deletion protection is on for all {checked} kept table(s) and database(s) of "
        f"{scope}" + (f" ({turned_on} turned on now)." if args.enable else ".")
    )
    return 0


def run_disable(args: argparse.Namespace) -> int:
    """Before a teardown: nothing a stack deletes may still be protected against deletion."""
    problems: list[str] = []
    turned_off = already_off = kept_count = 0
    for suffix in DATA_STACKS:
        stack = f"{args.prefix}-{args.env}-{suffix}"
        kept, transient, problem = stack_targets(stack, args.region)
        if problem == STACK_MISSING:
            continue  # deleted by an earlier run of the teardown
        if problem:
            problems.append(f"{stack}: {problem}")
            continue
        for resource_type, name in kept:
            kept_count += 1
            print(f"  --   {KINDS[resource_type]} {name} ({stack}) is kept when its stack is deleted: not touched")
        for resource_type, name in transient:
            label = f"{KINDS[resource_type]} {name} ({stack})"
            state, why = protection(resource_type, name, args.region)
            if state is None:
                problems.append(f"{label}: its deletion protection could not be read: {why}")
                continue
            if not state:
                already_off += 1
                continue
            failure = turn_off(resource_type, name, args.region)
            if failure:
                problems.append(f"{label}: deletion protection could not be turned off: {failure}")
                continue
            for attempt in range(_SETTLE_READS):
                state, why = protection(resource_type, name, args.region)
                if state is False:
                    break
                if attempt + 1 < _SETTLE_READS:
                    time.sleep(_SETTLE_SECONDS)
            if state is False:
                turned_off += 1
                print(f"  OK:  {label}: deletion protection turned off")
            else:
                problems.append(
                    f"{label}: deletion protection was turned off but still reads as on" + (f" ({why})" if why else "")
                )
    if problems:
        print(
            f"ERROR: {args.prefix}-{args.env}: a table or database that goes with its stack may still be protected "
            "against deletion, and its stack would end in DELETE_FAILED:",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"    {problem}", file=sys.stderr)
        return 1
    print(
        f"{args.prefix}-{args.env}: nothing a stack deletes is protected against deletion ({turned_off} turned off "
        f"now, {already_off} were off; {kept_count} kept resource(s) not touched)."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--env", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--phase", choices=("1", "2"), default="2", help="1: the identity stack only (default: all)")
    direction = parser.add_mutually_exclusive_group()
    direction.add_argument(
        "--enable", action="store_true", help="turn protection on where it is off, then read it back"
    )
    direction.add_argument(
        "--disable",
        action="store_true",
        help="before a teardown: turn it off for what a stack deletes (never for what it keeps), then read it back",
    )
    args = parser.parse_args(argv)
    refusal = target_refusal(args.prefix, args.env)
    if refusal:
        print(f"cn-data-protection: refusing to run: {refusal}.", file=sys.stderr)
        return 2
    return run_disable(args) if args.disable else run(args)


if __name__ == "__main__":
    sys.exit(main())
