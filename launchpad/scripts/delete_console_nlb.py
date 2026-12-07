"""Delete ONE environment's console NLB stack — nothing else.

    cd backend && uv run python ../scripts/delete_console_nlb.py \
        --env v3 --stack-name launchpad-cn-console-nlb-v3            # dry run (the default)
    cd backend && uv run python ../scripts/delete_console_nlb.py \
        --env v3 --stack-name launchpad-cn-console-nlb-v3 --yes      # delete and wait

The stack is the one `scripts/deploy_cn.py` creates from
`infra/ec2/launchpad-console-nlb.yaml`: the Network Load Balancer, its security group and
the rule on the host's security group that admits it. The host stack is untouched, and
so is the console's Elastic IP: it belongs to the addresses stack and is only handed to
the NLB, so deleting the NLB stack neither releases nor moves it.

Nothing is defaulted. `--env` and `--stack-name` are required, the stack name must end
in `-<env>`, and the frozen environments and the default environment's unsuffixed stacks
are refused (`scripts/env_guard.py`) before the first AWS call. The stack must also BE a
console NLB stack — it carries that template's outputs — so a host stack that happens to
end in the same suffix is refused too. Without `--yes` the script only reads and prints.

Exit status: 0 done (or nothing to do / dry run), 2 refused.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts.env_guard import (  # noqa: E402
    FrozenEnvironmentError,
    require_env_name,
    require_stack_name,
)

REGION = "cn-northwest-1"
# Outputs only `infra/ec2/launchpad-console-nlb.yaml` declares: what makes a stack a
# console NLB stack rather than anything else whose name ends in the same suffix.
NLB_STACK_OUTPUTS = frozenset({"NlbDnsName", "TargetGroupArn", "EipAllocationId"})
REFUSED = 2


class NotAConsoleNlbStack(ValueError):
    """The named stack exists but is not a console NLB stack."""


def describe(cfn, stack_name: str) -> dict | None:
    try:
        return cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    except ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] == "ValidationError" and "does not exist" in error["Message"]:
            return None
        raise


def require_console_nlb_stack(stack: dict) -> dict[str, str]:
    """The stack's outputs, or `NotAConsoleNlbStack`."""
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    missing = sorted(NLB_STACK_OUTPUTS - set(outputs))
    if missing:
        raise NotAConsoleNlbStack(
            f"{stack['StackName']} is not a console NLB stack (it has no "
            f"{', '.join(missing)} output); nothing is deleted"
        )
    return outputs


def run(cfn, stack_name: str, *, confirmed: bool, out=print) -> int:
    stack = describe(cfn, stack_name)
    if stack is None:
        out(f"{stack_name} does not exist: nothing to delete")
        return 0
    outputs = require_console_nlb_stack(stack)
    out(f"stack:    {stack['StackName']} ({stack['StackStatus']})")
    out(f"deletes:  the load balancer {outputs['NlbDnsName']}, its security group and the "
        "NLB rule on the host's security group")
    out(f"keeps:    the host stack, and the Elastic IP {outputs['EipAllocationId']} "
        "(it belongs to the addresses stack; do not release it by hand)")
    if not confirmed:
        out("dry run — nothing deleted (pass --yes to delete)")
        return 0
    # the stack id, not the name: a stack re-created under the same name meanwhile is
    # a different stack and is not the one that was just shown
    cfn.delete_stack(StackName=stack["StackId"])
    cfn.get_waiter("stack_delete_complete").wait(StackName=stack["StackId"])
    out(f"deleted {stack['StackName']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--env", required=True, help="the environment the stack belongs to")
    parser.add_argument("--stack-name", required=True,
                        help="the NLB stack to delete; must end in -<env>")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--profile", default=None, help="AWS CLI profile (default: none)")
    parser.add_argument("--yes", action="store_true",
                        help="delete; without it the script only reads and prints")
    args = parser.parse_args(argv)
    try:
        env_name = require_env_name(args.env, source="--env")
        stack_name = require_stack_name(args.stack_name, env_name, source="--stack-name")
    except FrozenEnvironmentError as exc:
        print(f"delete refused: {exc}", file=sys.stderr)
        return REFUSED
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    try:
        return run(session.client("cloudformation"), stack_name, confirmed=args.yes)
    except NotAConsoleNlbStack as exc:
        print(f"delete refused: {exc}", file=sys.stderr)
        return REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
