#!/usr/bin/env python3
"""Create, verify, start and stop the build host of an environment, and send code to it.

The stack (buildhost.yaml) is one EC2 instance with no public address and no
inbound port, reached through Systems Manager only; the environment's artifact
bucket; and the instance's role. It creates no network: the host is placed in a
VPC and a private subnet given by id, and leaves through that subnet's NAT route.
The stack comes after the environment's VPC and before any product stack.

    buildhost.py plan   --stack-name lpcoa-v3-buildhost --region cn-northwest-1 --account-id <id> --coa-prefix coa3 \\
        --vpc-id <vpc id> --subnet-id <private subnet id>
    buildhost.py deploy --stack-name ... --region ... --account-id <id> --coa-prefix coa3 --image-id <ami id> \\
        --vpc-id <vpc id> --subnet-id <private subnet id>
    buildhost.py verify --stack-name ... --region ... --account-id <id>
    buildhost.py stop   --stack-name ... --region ... --account-id <id>
    buildhost.py start  --stack-name ... --region ... --account-id <id>
    buildhost.py send-bundle --stack-name ... --region ... --account-id <id> \\
        --repo <checkout> --ref <tag or branch> --commit <full commit id>

Nothing that names an environment has a default: the stack name, the region, the
account and the COA prefix must be given, and the credentials in use must belong
to that account. The environment is the middle of the stack name
(lpcoa-<environment>-buildhost); it is also the COA environment name, so the host
serves the deployment <coa prefix>-<environment>. A frozen name is
refused before any AWS call, by the repository's two lists
(platform/guard, asked through coa/scripts/lib/deploy_target.py, and the rules of integration/scripts/coa-wiring).

`plan` and `verify` only read. `deploy` creates the stack when it does not exist
and turns on its termination protection; it never updates or deletes anything.
The VPC and the subnet are what a stack is created with: over a stack that exists
they are not needed and not compared, because the stack keeps the network it has.
`start` and `stop` act on the instance the stack itself reports, never on an
instance id typed by hand. `send-bundle` writes two objects under bundles/ and
one under host/ in the stack's own bucket. The bundle is always the whole history
of the commit: both hosts of the environment take their code from it (the build
host with host/fetch-bundle.sh, the console host at first boot and on every
update), and neither needs anything it already has to read it.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TEMPLATE = HERE / "buildhost.yaml"
FETCH_SCRIPT = "platform/buildhost/host/fetch-bundle.sh"

# The helpers of the addresses stack's tool, which also asks the repository's two refusal
# lists (platform/guard, asked through coa/scripts/lib/deploy_target.py, and the rules of the wiring tool).
sys.path.insert(0, str(HERE.parent / "addresses"))
from addresses import (  # noqa: E402
    ENVIRONMENT_CHECKS,
    PREFIX_CHECKS,
    READY,
    Refused,
    describe_stack,
    guard,
    name_refusals,
    require_names,
    run_aws,
    stack_after_wait,
    stack_outputs,
)

__all__ = ["ENVIRONMENT_CHECKS", "PREFIX_CHECKS", "guard", "name_refusals"]

# lpcoa-<environment>-buildhost: the integration layer's prefix, never a product's.
STACK_NAME = re.compile(r"lpcoa-([a-z][a-z0-9]{0,11})-buildhost")
IMAGE_ID = re.compile(r"ami-[0-9a-f]{8,17}")
COMMIT_ID = re.compile(r"[0-9a-f]{40}")
VPC_ID = re.compile(r"vpc-[0-9a-f]{8,17}")
SUBNET_ID = re.compile(r"subnet-[0-9a-f]{8,17}")
# The address the host's file service listens on (host/lpcoa-build-inputs.service). It is part
# of the images' asset hashes, so it is the same on every build host: the first-boot script
# gives it to an interface of the host's own.
FILE_SERVICE_ADDRESS = ipaddress.ip_address("172.17.0.1")
# The network the first-boot script pins docker's bridge to, instead of the 172.17.0.0/16 docker
# would take. Addresses of a VPC in this network could not be reached from the host.
DOCKER_BRIDGE = ipaddress.ip_network("192.0.2.0/24")
OUTPUTS = ("InstanceId", "HostRoleName", "HostRoleArn", "ArtifactBucketName", "VpcId", "SecurityGroupId")
# The one managed policy that may be on the host's role without the template attaching it:
# an account's own automation can attach it to every instance role. It is
# reported, not removed; README.md says what it lets the host read.
ACCOUNT_ATTACHED_POLICY = "AmazonSSMManagedInstanceCore"
# How long a running instance is given to register with Systems Manager before it is
# reported as not online: the agent registers a minute or two after the instance runs.
ONLINE_TIMEOUT = 300
ONLINE_INTERVAL = 15
SLEEP = time.sleep

Aws = Callable[..., subprocess.CompletedProcess]
Git = Callable[..., subprocess.CompletedProcess]


def run_git(repo: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=False)


def _json(aws: Aws, *arguments: str) -> dict:
    result = aws(*arguments, "--output", "json")
    if result.returncode != 0:
        raise Refused(f"aws {' '.join(arguments[:2])} failed: {result.stderr.strip()}")
    return json.loads(result.stdout or "{}")


# ---- names ------------------------------------------------------------------------------


def environment_of(stack_name: str) -> str:
    match = STACK_NAME.fullmatch(stack_name)
    if match is None:
        raise Refused(
            f"--stack-name must be lpcoa-<environment>-buildhost (for example lpcoa-v3-buildhost), got {stack_name!r}"
        )
    return match[1]


def require_target(aws: Aws, args: argparse.Namespace) -> str:
    """The stack name is a build host's, the names are not frozen, the credentials are the named account's."""
    env = environment_of(args.stack_name)
    require_names(env, args.region, getattr(args, "coa_prefix", None))
    if not re.fullmatch(r"\d{12}", args.account_id):
        raise Refused("--account-id must be the destination account's 12 digits")
    actual = _json(aws, "sts", "get-caller-identity", "--region", args.region).get("Account")
    if actual != args.account_id:
        raise Refused("the credentials in use do not belong to --account-id; nothing was read or changed")
    return env


# ---- the network a new stack is created in ----------------------------------------------


def require_network_ids(args: argparse.Namespace) -> None:
    """--vpc-id and --subnet-id are ids when they are given. Nothing is read."""
    for option, value, shape, example in (
        ("--vpc-id", args.vpc_id, VPC_ID, "vpc-..."),
        ("--subnet-id", args.subnet_id, SUBNET_ID, "subnet-..."),
    ):
        if value is not None and not shape.fullmatch(value):
            raise Refused(f"{option} must be an id ({example}), got {value!r}")


def network_for_creation(aws: Aws, args: argparse.Namespace) -> dict[str, str]:
    """The template's VpcId and SubnetId for a stack that does not exist yet. Read-only; refuses
    a pair the host could not work in, before anything is created."""
    if args.vpc_id is None or args.subnet_id is None:
        raise Refused(
            f"{args.stack_name} does not exist, and creating it needs --vpc-id and --subnet-id: the "
            "environment's VPC and a private subnet of it whose default route leaves through a NAT gateway. "
            "The stack creates no network of its own."
        )
    subnets = _json(
        aws, "ec2", "describe-subnets", "--region", args.region, "--subnet-ids", args.subnet_id
    ).get("Subnets", [])  # fmt: skip
    if len(subnets) != 1:
        raise Refused(f"the subnet {args.subnet_id} is not in this account and region")
    subnet = subnets[0]
    if subnet.get("VpcId") != args.vpc_id:
        raise Refused(f"the subnet {args.subnet_id} is in the VPC {subnet.get('VpcId')}, not in {args.vpc_id}")
    if subnet.get("MapPublicIpOnLaunch"):
        raise Refused(
            f"the subnet {args.subnet_id} gives every instance launched in it a public address. The build host "
            "takes a private subnet and leaves through its NAT route"
        )
    own = subnet.get("CidrBlock")
    if own and FILE_SERVICE_ADDRESS in ipaddress.ip_network(own):
        raise Refused(
            f"the subnet {args.subnet_id} ({own}) contains {FILE_SERVICE_ADDRESS}. The host keeps that address for "
            "its file service, and in this subnet it is the router's. Give another subnet of the VPC"
        )
    vpcs = _json(aws, "ec2", "describe-vpcs", "--region", args.region, "--vpc-ids", args.vpc_id).get("Vpcs", [])
    if len(vpcs) != 1:
        raise Refused(f"the VPC {args.vpc_id} is not in this account and region")
    ranges = {vpcs[0].get("CidrBlock"), *(row.get("CidrBlock") for row in vpcs[0].get("CidrBlockAssociationSet") or [])}
    for block in sorted(filter(None, ranges)):
        if ipaddress.ip_network(block).overlaps(DOCKER_BRIDGE):
            raise Refused(
                f"the VPC {args.vpc_id} has the range {block}, which overlaps {DOCKER_BRIDGE}: the network of "
                "docker's bridge on the host. The host could not reach the VPC's addresses in it"
            )
    return {"VpcId": args.vpc_id, "SubnetId": args.subnet_id}


# ---- reading the stack ------------------------------------------------------------------


def stack_parameters(stack: dict) -> dict[str, str]:
    return {item["ParameterKey"]: item["ParameterValue"] for item in stack.get("Parameters") or []}


def ready_stack(aws: Aws, args: argparse.Namespace, env: str) -> dict:
    """The complete stack of this environment, with its outputs; refuses anything else."""
    stack = describe_stack(aws, args)
    if stack is None:
        raise Refused(f"the stack {args.stack_name} does not exist in {args.region}")
    if stack["StackStatus"] not in READY:
        raise Refused(f"the stack is {stack['StackStatus']}, not complete")
    parameters = stack_parameters(stack)
    if parameters.get("EnvName") != env:
        raise Refused(
            f"the stack {args.stack_name} was created with EnvName {parameters.get('EnvName')!r}: "
            "its name and its environment disagree, so it is not acted on"
        )
    require_names(env, args.region, parameters.get("CoaPrefix", ""))
    outputs = stack_outputs(stack)
    missing = [name for name in OUTPUTS if not outputs.get(name)]
    if missing:
        raise Refused(f"the stack has no output {', '.join(missing)}: it is not from buildhost.yaml")
    return stack


def instance_of(aws: Aws, args: argparse.Namespace, instance_id: str) -> dict:
    reservations = _json(
        aws, "ec2", "describe-instances", "--region", args.region, "--instance-ids", instance_id
    ).get("Reservations", [])  # fmt: skip
    instances = [instance for reservation in reservations for instance in reservation.get("Instances", [])]
    if len(instances) != 1:
        raise Refused(f"the stack's instance {instance_id} is not in this account and region")
    return instances[0]


def problems_of(
    aws: Aws, args: argparse.Namespace, stack: dict, *, online_timeout: int = 0
) -> tuple[list[str], str, list[str]]:
    """Why the host is not what the deployment may rely on (empty when it is), the instance's
    state, and the managed policies the account itself put on the role."""
    problems: list[str] = []
    outputs = stack_outputs(stack)
    if not stack.get("EnableTerminationProtection"):
        problems.append("termination protection is off (run `deploy` again to turn it on)")

    instance = instance_of(aws, args, outputs["InstanceId"])
    state = (instance.get("State") or {}).get("Name", "unknown")
    if (instance.get("MetadataOptions") or {}).get("HttpTokens") != "required":
        problems.append("the instance does not require IMDSv2")
    volumes = [
        mapping["Ebs"]["VolumeId"] for mapping in instance.get("BlockDeviceMappings") or [] if mapping.get("Ebs")
    ]
    if not volumes:
        problems.append("the instance reports no volume")
    else:
        rows = _json(aws, "ec2", "describe-volumes", "--region", args.region, "--volume-ids", *volumes)
        for volume in rows.get("Volumes", []):
            if not volume.get("Encrypted"):
                problems.append(f"the volume {volume.get('VolumeId')} is not encrypted")

    groups = _json(
        aws, "ec2", "describe-security-groups", "--region", args.region, "--group-ids", outputs["SecurityGroupId"]
    ).get("SecurityGroups", [])  # fmt: skip
    attached = {group["GroupId"] for group in instance.get("SecurityGroups") or []}
    if attached != {outputs["SecurityGroupId"]}:
        problems.append(f"the instance has the security groups {sorted(attached)}, not only the stack's")
    for group in groups:
        if group.get("IpPermissions"):
            count = len(group["IpPermissions"])
            problems.append(f"the security group {group.get('GroupId')} has {count} inbound rule(s)")

    # In the China partition IAM is called through the region, like everything else.
    managed = _json(
        aws, "iam", "list-attached-role-policies", "--region", args.region, "--role-name", outputs["HostRoleName"]
    ).get("AttachedPolicies", [])  # fmt: skip
    known = f":iam::aws:policy/{ACCOUNT_ATTACHED_POLICY}"
    notes = [policy.get("PolicyName") for policy in managed if str(policy.get("PolicyArn", "")).endswith(known)]
    others = [policy.get("PolicyName") for policy in managed if not str(policy.get("PolicyArn", "")).endswith(known)]
    if others:
        problems.append(
            f"the host role has managed policies attached ({', '.join(others)}); the template attaches none"
        )

    if state == "running":
        ping = _ping_status(aws, args, outputs["InstanceId"])
        waited = 0
        while ping != "Online" and waited < online_timeout:
            SLEEP(ONLINE_INTERVAL)
            waited += ONLINE_INTERVAL
            ping = _ping_status(aws, args, outputs["InstanceId"])
        if ping != "Online":
            problems.append(
                f"the running instance is not online in Systems Manager after {waited} s (PingStatus {ping!r}); "
                "with no inbound port there is no other way in"
            )
    elif state not in ("stopped", "stopping", "pending"):
        problems.append(f"the instance is {state}")
    return problems, state, notes


def _ping_status(aws: Aws, args: argparse.Namespace, instance_id: str) -> str | None:
    information = _json(
        aws, "ssm", "describe-instance-information", "--region", args.region,
        "--filters", f"Key=InstanceIds,Values={instance_id}",
    ).get("InstanceInformationList", [])  # fmt: skip
    return information[0].get("PingStatus") if information else None


# ---- commands ---------------------------------------------------------------------------


def command_plan(aws: Aws, args: argparse.Namespace, env: str) -> int:
    require_network_ids(args)
    stack = describe_stack(aws, args)
    if stack is None:
        network = network_for_creation(aws, args)
        print(
            f"{args.stack_name} does not exist in {args.region}: `deploy` would create it for the environment "
            f"{env} and the COA deployment {args.coa_prefix}-{env} (one instance in the subnet "
            f"{network['SubnetId']} of the VPC {network['VpcId']}, with no public address; the bucket "
            f"lpcoa-{env}-artifacts-<account>-{args.region}; the role lpcoa-{env}-buildhost)."
        )
        return 0
    return command_verify(aws, args, env)


def command_deploy(aws: Aws, args: argparse.Namespace, env: str) -> int:
    if not IMAGE_ID.fullmatch(args.image_id):
        raise Refused(f"--image-id must be an image id (ami-...), got {args.image_id!r}")
    require_network_ids(args)
    # What an existing stack must agree with. The network is not among them: a stack keeps the
    # VPC and subnet it was created with, and this tool never updates a stack.
    wanted = {"EnvName": env, "CoaPrefix": args.coa_prefix}
    stack = describe_stack(aws, args)
    if stack is None:
        network = network_for_creation(aws, args)
        print(f"Creating {args.stack_name} in {args.region} ...")
        optional = {"InstanceType": args.instance_type, "VolumeSizeGiB": args.volume_size_gib}
        parameters = {
            **wanted, "ImageId": args.image_id, **network, **{k: v for k, v in optional.items() if v is not None},
        }  # fmt: skip
        # Protection is turned on once the stack is complete: a failed creation rolls back
        # (the bucket too: RetainExceptOnCreate), and the failed stack can be deleted.
        _json(
            aws, "cloudformation", "create-stack", "--stack-name", args.stack_name,
            "--region", args.region, "--template-body", f"file://{TEMPLATE}",
            "--capabilities", "CAPABILITY_NAMED_IAM",
            "--parameters", *[f"ParameterKey={key},ParameterValue={value}" for key, value in parameters.items()],
            "--tags", "Key=lpcoa:component,Value=buildhost",
        )  # fmt: skip
        waited = aws(
            "cloudformation", "wait", "stack-create-complete",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
        stack_after_wait(aws, args, waited, released="nothing it created is left, the bucket included")
    elif stack["StackStatus"] not in READY:
        raise Refused(f"{args.stack_name} is {stack['StackStatus']}; this tool only creates the stack")
    else:
        current = {key: value for key, value in stack_parameters(stack).items() if key in wanted}
        if current != wanted:
            raise Refused(
                f"{args.stack_name} exists for {current}, not {wanted}. Its names are part of its role and "
                "bucket; this tool does not change them."
            )
    stack = ready_stack(aws, args, env)
    if not stack.get("EnableTerminationProtection"):
        _json(
            aws, "cloudformation", "update-termination-protection", "--enable-termination-protection",
            "--stack-name", args.stack_name, "--region", args.region,
        )  # fmt: skip
    return command_verify(aws, args, env)


def command_verify(aws: Aws, args: argparse.Namespace, env: str) -> int:
    stack = ready_stack(aws, args, env)
    timeout = getattr(args, "online_timeout", None)
    problems, state, account_policies = problems_of(
        aws, args, stack, online_timeout=ONLINE_TIMEOUT if timeout is None else timeout
    )
    if problems:
        for problem in problems:
            print(f"buildhost: {problem}", file=sys.stderr)
        return 1
    outputs = stack_outputs(stack)
    print(f"{args.stack_name} ({args.region}): complete, termination protection on.")
    print(f"  instance: {outputs['InstanceId']} ({state}); IMDSv2 required, volumes encrypted, no inbound rule")
    if account_policies:
        print(
            f"  role:     {outputs['HostRoleName']}; {', '.join(account_policies)} is attached - by this account's "
            "own automation, not by the template. Known and left in place: with it the host can read every "
            "parameter of the account, not only its own (README.md)"
        )
    else:
        print(f"  role:     {outputs['HostRoleName']} (no managed policy attached)")
    print(f"  bucket:   {outputs['ArtifactBucketName']}")
    if state == "running":
        print("  Systems Manager: online")
    else:
        print("  The instance is not running, so Systems Manager was not checked: `start`, then `verify` again.")
    return 0


def _switch(aws: Aws, args: argparse.Namespace, env: str, *, on: bool) -> int:
    stack = ready_stack(aws, args, env)
    instance_id = stack_outputs(stack)["InstanceId"]
    state = (instance_of(aws, args, instance_id).get("State") or {}).get("Name", "unknown")
    operation, waiter, done = (
        ("start-instances", "instance-running", "running") if on else ("stop-instances", "instance-stopped", "stopped")
    )
    if state == done:
        print(f"{instance_id} is already {done}.")
        return 0
    if state not in ("running", "stopped"):
        raise Refused(f"{instance_id} is {state}; wait until it has settled")
    _json(aws, "ec2", operation, "--region", args.region, "--instance-ids", instance_id)
    waited = aws("ec2", "wait", waiter, "--region", args.region, "--instance-ids", instance_id)
    if waited.returncode != 0:
        raise Refused(f"{instance_id} did not become {done}: {waited.stderr.strip()}")
    print(f"{instance_id} is {done}.")
    if on:
        print("Before a deploy, on the host: host/fetch-build-inputs.sh --check (the file service after this boot).")
    return 0


def command_start(aws: Aws, args: argparse.Namespace, env: str) -> int:
    return _switch(aws, args, env, on=True)


def command_stop(aws: Aws, args: argparse.Namespace, env: str) -> int:
    return _switch(aws, args, env, on=False)


def _git(git: Git, repo: Path, *arguments: str) -> str:
    result = git(repo, *arguments)
    if result.returncode != 0:
        raise Refused(f"git {arguments[0]} failed in {repo}: {result.stderr.strip()}")
    return result.stdout.strip()


def command_send_bundle(aws: Aws, args: argparse.Namespace, env: str, git: Git = run_git) -> int:
    if not COMMIT_ID.fullmatch(args.commit):
        raise Refused("--commit must be a full commit id (40 lower-case hex digits); a branch or tag name can move")
    # What is sent is the commit named, through a tag or branch that is at it now.
    ref = _git(git, args.repo, "rev-parse", "--symbolic-full-name", args.ref)
    if not ref.startswith(("refs/tags/", "refs/heads/")):
        raise Refused(f"--ref must name a tag or a branch, got {args.ref!r}")
    at = _git(git, args.repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if at != args.commit:
        raise Refused(f"{args.ref} is at {at}, not at the commit to send, {args.commit}")
    fetch_script = _git(git, args.repo, "show", f"{args.commit}:{FETCH_SCRIPT}")
    bucket = stack_outputs(ready_stack(aws, args, env))["ArtifactBucketName"]

    with tempfile.TemporaryDirectory() as work:
        bundle = Path(work) / f"{args.commit}.bundle"
        _git(git, args.repo, "bundle", "create", str(bundle), ref)
        _git(git, args.repo, "bundle", "verify", str(bundle))
        digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
        checksum = Path(work) / f"{bundle.name}.sha256"
        checksum.write_text(f"{digest}  {bundle.name}\n")
        script = Path(work) / "fetch-bundle.sh"
        script.write_text(fetch_script + "\n")
        prefix = f"s3://{bucket}"
        for source, key in (
            (bundle, f"bundles/{bundle.name}"),
            (checksum, f"bundles/{checksum.name}"),
            (script, "host/fetch-bundle.sh"),
        ):
            _json(aws, "s3", "cp", str(source), f"{prefix}/{key}", "--region", args.region, "--only-show-errors")
        size = bundle.stat().st_size
    print(f"Sent {args.commit} ({size} bytes, SHA-256 {digest}) to {prefix}/bundles/.")
    print("On the build host (README.md, 'code'):")
    print(f"  aws s3 cp {prefix}/host/fetch-bundle.sh /opt/lpcoa/fetch-bundle.sh --region {args.region}")
    print(f"  bash /opt/lpcoa/fetch-bundle.sh --commit {args.commit}")
    return 0


COMMANDS = {
    "plan": command_plan, "deploy": command_deploy, "verify": command_verify,
    "start": command_start, "stop": command_stop, "send-bundle": command_send_bundle,
}  # fmt: skip


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = top.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        sub = commands.add_parser(name)
        sub.add_argument("--stack-name", required=True, help="lpcoa-<environment>-buildhost")
        sub.add_argument("--region", required=True)
        sub.add_argument("--account-id", required=True, help="the account the credentials must belong to")
        if name in ("plan", "deploy"):
            sub.add_argument("--coa-prefix", required=True, help="the COA resource prefix of the environment (coa3)")
            sub.add_argument("--vpc-id", help="the VPC a new stack's host is placed in; not used once the stack exists")
            sub.add_argument(
                "--subnet-id", help="a private subnet of that VPC with a NAT route; not used once the stack exists"
            )
        if name == "deploy":
            sub.add_argument("--image-id", required=True, help="Amazon Linux 2023 x86_64 image id (README.md)")
            sub.add_argument("--instance-type", help="default: the template's")
            sub.add_argument("--volume-size-gib", type=int, help="default: the template's")
        if name in ("plan", "deploy", "verify"):
            sub.add_argument(
                "--online-timeout", type=int, metavar="SECONDS",
                help=f"how long a running host may take to register with Systems Manager (default {ONLINE_TIMEOUT})",
            )  # fmt: skip
        if name == "send-bundle":
            sub.add_argument("--repo", type=Path, required=True, help="a checkout of this repository")
            sub.add_argument("--ref", required=True, help="the tag or branch to bundle")
            sub.add_argument("--commit", required=True, help="the full commit id --ref must be at")
    return top


def main(argv: list[str] | None = None, aws: Aws = run_aws) -> int:
    args = parser().parse_args(argv)
    try:
        env = require_target(aws, args)
        return COMMANDS[args.command](aws, args, env)
    except Refused as refusal:
        print(f"buildhost: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
