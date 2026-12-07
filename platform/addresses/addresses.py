#!/usr/bin/env python3
"""Deploy, verify and read the addresses stack: the first stack of an environment.

The stack (addresses.yaml) holds the three Elastic IPs of one Launchpad + COA
environment and nothing else. Everything that follows is handed these addresses
and allocates none: the COA identity stack (the entry's address, the Launchpad
console's origin for the redirect URI and the console's certificate, and the
Launchpad host's own address, which the entry trusts), the Launchpad console NLB
stack and the Launchpad host stack.

    addresses.py plan   --stack-name lpcoa-v3-addresses --region cn-northwest-1 --account-id <id>
    addresses.py deploy --stack-name ... --region ... --account-id <id> [--entry-port N] [--console-port N]
    addresses.py verify --stack-name ... --region ... --account-id <id> [--expect-unassociated]
    addresses.py vars   --stack-name ... --region ... --account-id <id> --output <file outside the repository>
    addresses.py add-host-address --stack-name ... --region ... --account-id <id>

Nothing has a default: the stack name, the region and the account must be given,
and the credentials in use must belong to that account. `plan`, `verify` and
`vars` only read. `deploy` creates the stack when it does not exist and turns
on its termination protection; it never updates or deletes anything.

`vars` writes the addresses as the variables the two products read. The file
holds public addresses: keep it out of the repository.

An addresses stack without the host's address holds two addresses: its Launchpad
host stack allocated the host's own. Every
command accepts such a stack as it is and says so. `add-host-address` is the one
command that updates a stack, and only such a stack: it adds the third address
through a change set it reads first and executes only when adding that address is
the whole of it. The environment's host is moved onto the new address afterwards
(launchpad/docs/cn/interfaces/deploy.md, section 8.2); until then nothing uses it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent / "addresses.yaml"
REPO = Path(__file__).resolve().parents[2]

# The repository's two refusal lists: the frozen environments of COA's scripts and the
# rules of the wiring tool. The tools under platform/ ask them and keep no list of their own.
sys.path[:0] = [str(REPO / "coa" / "scripts" / "lib"), str(REPO / "integration" / "scripts")]
import deploy_target  # noqa: E402  (coa/scripts/lib: asks platform/guard)
from coa_wiring import guard  # noqa: E402  (integration/scripts: the wiring tool's rules)

# lpcoa-<environment>-addresses: the integration layer's prefix, never a product's.
STACK_NAME = re.compile(r"lpcoa-([a-z0-9]{1,12})-addresses")
# The checks of the wiring tool that are about the names a platform stack is given: the
# environment and the region always, the COA prefix where the command is told one.
ENVIRONMENT_CHECKS = frozenset({"region.shape", "launchpad_env.not_live", "coa_env.shape"})
PREFIX_CHECKS = frozenset({"coa_prefix.shape", "coa_prefix.not_live"})
# UPDATE_ROLLBACK_COMPLETE: an `add-host-address` that failed left the stack as it was.
READY = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE")
OUTPUTS = (
    "EntryIpAddress", "EntryAllocationId", "EntryOrigin",
    "ConsoleIpAddress", "ConsoleAllocationId", "LaunchpadOrigin",
)  # fmt: skip
# The Launchpad host's own address: both or neither. Neither is an addresses stack without the
# host's address (its host stack holds the address); `add-host-address` adds them.
# This pair is optional for an environment whose host stack owns its address.
HOST_OUTPUTS = ("HostIpAddress", "HostAllocationId")
HOST_RESOURCE = "HostAddress"
# Amazon-provided Elastic IPs per region (EC2).
ELASTIC_IP_QUOTA = "L-0263D0A3"

Aws = Callable[..., subprocess.CompletedProcess]


class Refused(Exception):
    """The operation must not continue; the message says why."""


def run_aws(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["aws", *arguments], capture_output=True, text=True, check=False)


def _json(aws: Aws, *arguments: str) -> dict:
    result = aws(*arguments, "--output", "json")
    if result.returncode != 0:
        raise Refused(f"aws {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout or "{}")


def name_refusals(env: str, region: str, coa_prefix: str | None = None) -> list[str]:
    """Why a platform stack must not exist for these names; empty when it may. No AWS call.

    The environment is the middle of the stack name; it is also the COA and the Launchpad
    environment name. ``coa_prefix`` is ``None`` for a stack or a command that has none.
    """
    reasons: list[str] = []
    wanted = set(ENVIRONMENT_CHECKS)
    if coa_prefix is not None:
        wanted |= PREFIX_CHECKS
        frozen = deploy_target.target_refusal(coa_prefix, env)
        if frozen:
            reasons.append(frozen)
    # The wiring tool's rules take a full set of identifiers; the ones a platform stack has
    # no use for are filled in and their checks left out.
    ids = guard.Identifiers(
        region=region, launchpad_env=env, gateway_name="-", target_name="-", runtime_arn="-",
        coa_prefix=coa_prefix or "-", coa_env=env, identity_name="-",
    )  # fmt: skip
    checks = {check.id: check for check in guard.static_checks(ids)}
    missing = wanted - checks.keys()
    if missing:
        # A renamed rule must not read as "nothing refused".
        gone = ", ".join(sorted(missing))
        reasons.append(f"the wiring tool no longer has the rule(s) {gone}; update the platform tools")
    for check_id in sorted(wanted & checks.keys()):
        check = checks[check_id]
        if not check.ok:
            reasons.append(f"{check_id}: expected {check.expected}, got {check.actual!r}")
    return reasons


def require_names(env: str, region: str, coa_prefix: str | None = None) -> None:
    reasons = name_refusals(env, region, coa_prefix)
    if reasons:
        raise Refused("refusing to run: " + "; ".join(reasons))


def require_target(aws: Aws, args: argparse.Namespace) -> None:
    """An integration-layer stack name, no frozen environment, and the named account's credentials."""
    match = STACK_NAME.fullmatch(args.stack_name)
    if match is None:
        raise Refused(
            f"--stack-name must be lpcoa-<environment>-addresses (for example lpcoa-v3-addresses), "
            f"got {args.stack_name!r}"
        )
    # Before any AWS call: the environment `default` is the default deployment's (frozen), and nothing
    # of this repository is deployed outside the China partition.
    require_names(match[1], args.region)
    if not re.fullmatch(r"\d{12}", args.account_id):
        raise Refused("--account-id must be the destination account's 12 digits")
    actual = _json(aws, "sts", "get-caller-identity", "--region", args.region).get("Account")
    if actual != args.account_id:
        raise Refused("the credentials in use do not belong to --account-id; nothing was read or changed")


def describe_stack(aws: Aws, args: argparse.Namespace) -> dict | None:
    """The stack, or ``None`` when CloudFormation says there is no such stack."""
    result = aws(
        "cloudformation", "describe-stacks", "--stack-name", args.stack_name,
        "--region", args.region, "--output", "json",
    )  # fmt: skip
    if result.returncode != 0:
        if "does not exist" in result.stderr:
            return None
        raise Refused(f"cannot read the stack {args.stack_name}: {result.stderr.strip()}")
    return json.loads(result.stdout)["Stacks"][0]


def stack_after_wait(aws: Aws, args: argparse.Namespace, waited: subprocess.CompletedProcess, *, released: str) -> dict:
    """The stack `deploy` has just created, complete; otherwise a refusal that says what its state means.

    The wait failing is not the creation failing: credentials expire, a call is throttled,
    the waiter gives up. So the stack is read again and the advice follows what it is, not
    how the wait ended. ``released`` says what a rolled-back creation of this stack leaves.
    """
    stack = describe_stack(aws, args)
    reason = waited.stderr.strip() or "the wait ended"
    if stack is None:
        raise Refused(
            f"{args.stack_name} cannot be read back after its creation ({reason}). "
            "Run `plan` to see whether it exists before doing anything else."
        )
    status = stack["StackStatus"]
    if status in READY:
        if waited.returncode != 0:
            print(f"Waiting for {args.stack_name} failed ({reason}), but the stack is {status}: going on.")
        return stack
    if status == "ROLLBACK_COMPLETE":
        raise Refused(
            f"{args.stack_name} was not created: it is {status} ({reason}). Its creation was rolled back "
            f"and {released}. Read its events, delete this failed stack, then run `deploy` again. "
            "Deleting it takes cloudformation:DeleteStack, which the policy files of the deployment leave out on "
            "purpose (only an uninstall deletes): attach integration/deploy/iam/lpcoa-uninstall-1.json for it, "
            "or have an administrator delete the stack."
        )
    raise Refused(
        f"{args.stack_name} is {status} ({reason}): neither complete nor rolled back. Do not delete it: "
        "a stack that completes keeps what it created when it is deleted. Run `plan` to see where it "
        "stands; once it is complete, `deploy` again only turns on its termination protection."
    )


def stack_outputs(stack: dict) -> dict[str, str]:
    return {item["OutputKey"]: item["OutputValue"] for item in stack.get("Outputs") or []}


def has_host_address(stack: dict) -> bool:
    """Whether the stack holds the Launchpad host's address (false: the host stack owns it)."""
    return bool(stack_outputs(stack).get("HostAllocationId"))


def problems_of(aws: Aws, args: argparse.Namespace, stack: dict | None, *, expect_unassociated: bool) -> list[str]:
    """Why the stack is not what the rest of the deployment may rely on; empty when it is."""
    if stack is None:
        return [f"the stack {args.stack_name} does not exist in {args.region}"]
    if stack["StackStatus"] not in READY:
        return [f"the stack is {stack['StackStatus']}, not complete"]
    problems: list[str] = []
    if not stack.get("EnableTerminationProtection"):
        problems.append("termination protection is off (run `deploy` again to turn it on)")
    outputs = stack_outputs(stack)
    missing = [name for name in OUTPUTS if not outputs.get(name)]
    if missing:
        return problems + [f"the stack has no output {', '.join(missing)}: it is not from addresses.yaml"]
    half = [name for name in HOST_OUTPUTS if not outputs.get(name)]
    if len(half) == 1:
        return problems + [f"the stack has no output {half[0]} but has its pair: it is not from addresses.yaml"]
    named = [
        (outputs["EntryAllocationId"], outputs["EntryIpAddress"], f"{args.stack_name}-coa-entry"),
        (outputs["ConsoleAllocationId"], outputs["ConsoleIpAddress"], f"{args.stack_name}-launchpad-console"),
    ]
    if not half:
        named.append((outputs["HostAllocationId"], outputs["HostIpAddress"], f"{args.stack_name}-launchpad-host"))
    expected = {allocation: (address, name) for allocation, address, name in named}
    if len(expected) != len(named) or len({address for _, address, _ in named}) != len(named):
        return problems + ["two of the stack's addresses are the same address"]
    rows = _json(
        aws, "ec2", "describe-addresses", "--region", args.region,
        "--allocation-ids", *expected,
    ).get("Addresses", [])  # fmt: skip
    found = {row.get("AllocationId"): row for row in rows}
    for allocation, (address, name) in expected.items():
        row = found.get(allocation)
        if row is None:
            problems.append(f"{name}: the allocation {allocation} is not in this account and region")
            continue
        if row.get("PublicIp") != address:
            problems.append(f"{name}: the allocation {allocation} is not the address the stack reports")
        tags = {tag["Key"]: tag["Value"] for tag in row.get("Tags") or []}
        if tags.get("Name") != name:
            problems.append(f"{name}: the Name tag is {tags.get('Name')!r}")
        if expect_unassociated and row.get("AssociationId"):
            problems.append(f"{name}: the address is already associated ({row['AssociationId']})")
    return problems


def variables(stack: dict) -> dict[str, str]:
    """The stack's outputs under the names the two products read.

    The two lines about the Launchpad host are absent for an addresses stack without the
    host's address: that environment's SCL_LAUNCHPAD_HOST_ADDRESS is its host stack's
    PublicIp output, and it has no LPCOA_HOST_EIP_ALLOCATION_ID.
    """
    outputs = stack_outputs(stack)
    host = has_host_address(stack)
    return {
        # COA: scripts/lib/cdk-context.sh turns these into the identity stack's context.
        "SCL_ENTRY_EIP_ALLOCATION_ID": outputs["EntryAllocationId"],
        "SCL_ENTRY_IP_ADDRESS": outputs["EntryIpAddress"],
        "SCL_LAUNCHPAD_ORIGIN": outputs["LaunchpadOrigin"],
        **({"SCL_LAUNCHPAD_HOST_ADDRESS": outputs["HostIpAddress"]} if host else {}),
        # Launchpad: console_address and host_address {allocation_id, ip_address} of the
        # deploy_cn.py config (the host's ip_address is SCL_LAUNCHPAD_HOST_ADDRESS above).
        "LPCOA_CONSOLE_EIP_ALLOCATION_ID": outputs["ConsoleAllocationId"],
        "LPCOA_CONSOLE_IP_ADDRESS": outputs["ConsoleIpAddress"],
        "LPCOA_ENTRY_ORIGIN": outputs["EntryOrigin"],
        **({"LPCOA_HOST_EIP_ALLOCATION_ID": outputs["HostAllocationId"]} if host else {}),
    }


def render(values: dict[str, str], stack_name: str, region: str) -> str:
    lines = [
        f"# The addresses of {stack_name} ({region}), written by platform/addresses/addresses.py vars.",
        "# Do not edit and do not commit: rerun `vars` instead. The addresses never change.",
    ]
    return "\n".join(lines + [f"{key}={value}" for key, value in values.items()]) + "\n"


def write_variables(path: Path, text: str) -> str:
    """Write the file; refuse a path inside a repository, or one that names other addresses."""
    path = path.resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise Refused(
            f"{path} is inside a git repository. The file holds public addresses, which do not "
            "belong in a commit: write it outside the source tree."
        )
    if path.exists():
        current = path.read_text()
        if current == text:
            return "unchanged"
        kept = [line for line in current.splitlines() if "=" in line and not line.startswith("#")]
        if kept and set(kept) < {line for line in text.splitlines() if "=" in line}:
            # The file of the same stack before `add-host-address`: every address it names is
            # still the stack's, and the host's two lines are new.
            path.write_text(text)
            return "updated (the Launchpad host's address was added to the stack)"
        raise Refused(
            f"{path} exists and names other addresses than the stack. An environment's addresses "
            "never change: this is the file of another stack, region or account. Nothing was written."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return "written"


def command_plan(aws: Aws, args: argparse.Namespace) -> int:
    stack = describe_stack(aws, args)
    if stack is None:
        print(f"{args.stack_name} does not exist in {args.region}: `deploy` would create it (three Elastic IPs).")
        return 0
    return command_verify(aws, args, stack)


def command_deploy(aws: Aws, args: argparse.Namespace) -> int:
    stack = describe_stack(aws, args)
    if stack is None:
        print(f"Creating {args.stack_name} in {args.region} ...")
        # Protection is turned on once the stack is complete: a failed creation rolls back and
        # releases the addresses (RetainExceptOnCreate), and the failed stack can be deleted.
        _json(
            aws, "cloudformation", "create-stack", "--stack-name", args.stack_name,
            "--region", args.region, "--template-body", f"file://{TEMPLATE}",
            "--parameters",
            f"ParameterKey=EntryPort,ParameterValue={args.entry_port}",
            f"ParameterKey=ConsolePort,ParameterValue={args.console_port}",
            "--tags", "Key=lpcoa:component,Value=addresses",
        )  # fmt: skip
        waited = aws(
            "cloudformation", "wait", "stack-create-complete",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
        stack = stack_after_wait(aws, args, waited, released="its addresses were released")
    elif stack["StackStatus"] not in READY:
        raise Refused(f"{args.stack_name} is {stack['StackStatus']}; this tool only creates the stack")
    else:
        current = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters") or []}
        wanted = {"EntryPort": str(args.entry_port), "ConsolePort": str(args.console_port)}
        if current != wanted:
            raise Refused(
                f"{args.stack_name} exists with the ports {current}, not {wanted}. The origins are part of "
                "the token issuer and of a registered redirect URI; this tool does not change them."
            )
    if not stack.get("EnableTerminationProtection"):
        _json(
            aws, "cloudformation", "update-termination-protection", "--enable-termination-protection",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
        stack = describe_stack(aws, args)
    return command_verify(aws, args, stack)


def command_verify(aws: Aws, args: argparse.Namespace, stack: dict | None = None) -> int:
    stack = stack if stack is not None else describe_stack(aws, args)
    problems = problems_of(aws, args, stack, expect_unassociated=getattr(args, "expect_unassociated", False))
    if problems or stack is None:
        for problem in problems:
            print(f"addresses: {problem}", file=sys.stderr)
        return 1
    outputs = stack_outputs(stack)
    print(f"{args.stack_name} ({args.region}): complete, termination protection on.")
    print(f"  COA entry:         {outputs['EntryOrigin']}  ({outputs['EntryAllocationId']})")
    print(f"  Launchpad console: {outputs['LaunchpadOrigin']}  ({outputs['ConsoleAllocationId']})")
    if has_host_address(stack):
        print(f"  Launchpad host:    {outputs['HostIpAddress']}  ({outputs['HostAllocationId']})")
    else:
        print(
            "  Launchpad host:    not in this stack: the Launchpad host stack owns its address.\n"
            "                     `add-host-address` adds one here when the host is to move onto it."
        )
    return 0


def elastic_ip_headroom(aws: Aws, args: argparse.Namespace) -> int:
    """How many more Elastic IPs the account may allocate in the region. A refusal when unknown."""
    used = len(_json(aws, "ec2", "describe-addresses", "--region", args.region).get("Addresses", []))
    quota = _json(
        aws, "service-quotas", "get-service-quota", "--region", args.region,
        "--service-code", "ec2", "--quota-code", ELASTIC_IP_QUOTA,
    ).get("Quota", {}).get("Value")  # fmt: skip
    if not isinstance(quota, (int, float)) or isinstance(quota, bool):
        raise Refused("the Elastic IP quota of the region cannot be read; no limit is assumed")
    return int(quota) - used


def host_address_changes(aws: Aws, args: argparse.Namespace, name: str) -> list[dict]:
    """The resource changes of the change set, once CloudFormation has computed them."""
    waited = aws(
        "cloudformation", "wait", "change-set-create-complete", "--stack-name", args.stack_name,
        "--change-set-name", name, "--region", args.region,
    )  # fmt: skip
    described = _json(
        aws, "cloudformation", "describe-change-set", "--stack-name", args.stack_name,
        "--change-set-name", name, "--region", args.region,
    )  # fmt: skip
    if described.get("Status") != "CREATE_COMPLETE":
        reason = described.get("StatusReason") or waited.stderr.strip() or "no reason given"
        raise Refused(f"the change set is {described.get('Status')}, not ready ({reason})")
    if described.get("NextToken"):
        raise Refused("the change set has more changes than one page: this is not the addition of one address")
    return [change.get("ResourceChange") or {} for change in described.get("Changes") or []]


def command_add_host_address(aws: Aws, args: argparse.Namespace) -> int:
    """Add the Launchpad host's address to an addresses stack without it; nothing else."""
    stack = describe_stack(aws, args)
    problems = problems_of(aws, args, stack, expect_unassociated=False)
    if problems or stack is None:
        for problem in problems:
            print(f"addresses: {problem}", file=sys.stderr)
        return 1
    if has_host_address(stack):
        print(f"{args.stack_name} already holds the Launchpad host's address: nothing to add.")
        return command_verify(aws, args, stack)
    # Before the update, not as its failure: a rolled-back update is harmless but leaves the
    # stack UPDATE_ROLLBACK_COMPLETE for everybody who reads it afterwards.
    left = elastic_ip_headroom(aws, args)
    if left < 1:
        raise Refused(
            f"the account has no Elastic IP left in {args.region} (headroom {left}): raise the quota "
            f"({ELASTIC_IP_QUOTA}) first. Nothing was changed."
        )
    name = "lpcoa-add-host-address"
    _json(
        aws, "cloudformation", "create-change-set", "--stack-name", args.stack_name,
        "--change-set-name", name, "--change-set-type", "UPDATE", "--region", args.region,
        "--template-body", f"file://{TEMPLATE}",
        "--parameters",
        "ParameterKey=EntryPort,UsePreviousValue=true",
        "ParameterKey=ConsolePort,UsePreviousValue=true",
    )  # fmt: skip
    executed = False
    try:
        changes = host_address_changes(aws, args, name)
        wanted = [{"Action": "Add", "LogicalResourceId": HOST_RESOURCE, "ResourceType": "AWS::EC2::EIP"}]
        seen = [{key: change.get(key) for key in wanted[0]} for change in changes]
        if seen != wanted:
            # The entry's and the console's addresses are named by users, certificates and the
            # identity provider: an update that touches them is never executed.
            raise Refused(
                f"the update would not be the addition of {HOST_RESOURCE} alone ({json.dumps(seen)}); "
                "it was not executed and nothing was changed"
            )
        print(f"Adding the Launchpad host's address to {args.stack_name} ...")
        _json(
            aws, "cloudformation", "execute-change-set", "--stack-name", args.stack_name,
            "--change-set-name", name, "--region", args.region,
        )  # fmt: skip
        executed = True
    finally:
        if not executed:
            aws(
                "cloudformation", "delete-change-set", "--stack-name", args.stack_name,
                "--change-set-name", name, "--region", args.region,
            )  # fmt: skip
    waited = aws(
        "cloudformation", "wait", "stack-update-complete",
        "--stack-name", args.stack_name, "--region", args.region,
    )  # fmt: skip
    stack = describe_stack(aws, args)
    status = stack["StackStatus"] if stack else "unreadable"
    if status != "UPDATE_COMPLETE" or not has_host_address(stack):
        reason = waited.stderr.strip() or "the wait ended"
        raise Refused(
            f"{args.stack_name} is {status} after the update ({reason}). UPDATE_ROLLBACK_COMPLETE means "
            "nothing changed and the new address was released: read the stack's events, then run "
            "`add-host-address` again. Any other state: run `plan` and wait for it to settle. "
            "The entry's and the console's addresses were not part of the update."
        )
    return command_verify(aws, args, stack)


def command_vars(aws: Aws, args: argparse.Namespace) -> int:
    stack = describe_stack(aws, args)
    problems = problems_of(aws, args, stack, expect_unassociated=False)
    if problems or stack is None:
        for problem in problems:
            print(f"addresses: {problem}", file=sys.stderr)
        return 1
    result = write_variables(args.output, render(variables(stack), args.stack_name, args.region))
    print(f"{args.output}: {result}")
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    for name in ("plan", "deploy", "verify", "vars", "add-host-address"):
        sub = commands.add_parser(name)
        sub.add_argument("--stack-name", required=True, help="lpcoa-<environment>-addresses")
        sub.add_argument("--region", required=True)
        sub.add_argument("--account-id", required=True, help="the account the credentials must belong to")
        if name == "deploy":
            sub.add_argument("--entry-port", type=int, default=8443)
            sub.add_argument("--console-port", type=int, default=8443)
        if name == "verify":
            sub.add_argument(
                "--expect-unassociated", action="store_true",
                help="also fail when an address is in use (before the first deployment of the products)",
            )  # fmt: skip
        if name == "vars":
            sub.add_argument("--output", type=Path, required=True)
    return top


def main(argv: list[str] | None = None, aws: Aws = run_aws) -> int:
    args = parser().parse_args(argv)
    try:
        require_target(aws, args)
        return {
            "plan": command_plan, "deploy": command_deploy,
            "verify": command_verify, "vars": command_vars,
            "add-host-address": command_add_host_address,
        }[args.command](aws, args)  # fmt: skip
    except Refused as refusal:
        print(f"addresses: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
