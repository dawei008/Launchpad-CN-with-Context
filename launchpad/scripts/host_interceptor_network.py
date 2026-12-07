"""Tell a deployed host where its policy interceptor is attached to the network.

    host_interceptor_network.py plan  --config C --state S
    host_interceptor_network.py apply --config C --state S

Run with the backend uv environment, with the config and state file the environment was
deployed with (scripts/deploy_cn.py), from this release's checkout.

The back end attaches the interceptor function where two of its settings say —
`policy_interceptor_subnet_ids` and `policy_interceptor_security_group_id` — and looks
nothing up by name or tag: the subnets may be the operator's own and carry no tag of ours.
A host gets both when it is installed (scripts/deploy_cn.py `policy_settings`). A running
host whose `config/launchpad.yaml` has neither is one scripts/host-update.sh refuses to
update until it does.

This writes them, from the one place that knows: the host stack's own outputs
`PolicySubnetIds` and `PolicyInterceptorSecurityGroupId` (a host stack that owns its
network has them too). Nobody copies an id by hand.

1. Reads the host stack recorded in the state file and takes the two outputs.
2. Asks the host what `config/launchpad.yaml` holds for the two settings (one read-only
   command through SSM).
3. `plan` stops there and says what `apply` would write. `apply` merges the two settings
   into that file — the other keys stay as they are, the file keeps its owner and mode —
   and reads them back.

It can be run before the host is updated: a back end that does not know the two settings
ignores them, so the one that is running is not touched and is not restarted. It can be
run again at any time; a host that already holds the stack's values is left alone.
Nothing else is written, on the host or in the account.

Exit status: 0 the host holds the two settings (or, for `plan`, it was said what `apply`
would do), 1 the command on the host failed or did not read back what was written, 2
refused before any command was sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from pathlib import Path

import boto3

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts import deploy_cn  # noqa: E402
from scripts import deploy_cn_host_state as host_state  # noqa: E402

#: the host's settings file and the interpreter that has PyYAML: the back end's own
SETTINGS_FILE = "/home/ubuntu/launchpad/config/launchpad.yaml"
HOST_PYTHON = "/home/ubuntu/launchpad/backend/.venv/bin/python"
#: the line the command on the host answers with: this prefix, then the two settings as JSON
ANSWER = "launchpad-interceptor-network "
SUBNET, GROUP = r"subnet-[0-9a-f]{8,17}", r"sg-[0-9a-f]{8,17}"

# What runs on the host, as the owner of the settings file. It needs nothing of the
# checkout that is there (which may be older than this script) but the interpreter: the file
# is read and written as YAML, the two keys are set, every other key stays. A file that is
# not there is not created — a host without it was never bootstrapped.
HOST_SCRIPT = r"""
import json, os, sys
import yaml
path, wanted, write = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3] == "write"
with open(path, encoding="utf-8") as handle:
    text = handle.read()
have = yaml.safe_load(text) or {}
if not isinstance(have, dict):
    raise SystemExit(path + " does not hold settings (not a mapping)")
if write and any(have.get(key) != value for key, value in wanted.items()):
    have.update(wanted)
    head = text.splitlines(True)[0] if text.startswith("#") else ""
    scratch = path + ".interceptor-network"
    with open(scratch, "w", encoding="utf-8") as handle:
        handle.write(head + yaml.safe_dump(have, sort_keys=True, allow_unicode=True))
    os.chmod(scratch, os.stat(path).st_mode & 0o777)
    os.replace(scratch, path)
    with open(path, encoding="utf-8") as handle:
        have = yaml.safe_load(handle.read()) or {}
print("launchpad-interceptor-network " + json.dumps(
    {key: have.get(key) for key in wanted}, sort_keys=True))
"""


class Refused(Exception):  # noqa: N818
    """Nothing was sent to the host."""


def stack_settings(stack: dict) -> dict:
    """The two settings as the host stack's outputs give them, each of its shape."""
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs") or []}
    try:
        settings = deploy_cn.interceptor_network_settings(outputs)
    except RuntimeError as missing:
        raise Refused(str(missing)) from None
    subnets = settings["policy_interceptor_subnet_ids"]
    group = settings["policy_interceptor_security_group_id"]
    if not all(re.fullmatch(SUBNET, s) for s in subnets) or not re.fullmatch(GROUP, group):
        raise Refused(
            f"The host stack's outputs are not two subnet ids and a security group id "
            f"(PolicySubnetIds={','.join(subnets)!r}, PolicyInterceptorSecurityGroupId={group!r})"
        )
    return settings


def host_command(settings: dict, *, write: bool) -> str:
    """The one command sent to the host. It is run by /bin/sh as root and hands over to the
    owner of the settings file, so the file never changes hands."""
    python = " ".join(shlex.quote(part) for part in (
        HOST_PYTHON, "-I", "-B", "-c", HOST_SCRIPT, SETTINGS_FILE,
        json.dumps(settings, sort_keys=True), "write" if write else "read"))
    return (f"set -eu; test -f {SETTINGS_FILE} || "
            f"{{ echo '{SETTINGS_FILE} is not there: this host was never bootstrapped' >&2; "
            f"exit 1; }}; owner=$(stat -c %U {SETTINGS_FILE}); "
            f'runuser -u "$owner" -- {python}')


def ask_host(ssm, instance: str, settings: dict, *, write: bool) -> dict:
    """What the host's settings file holds for the two keys, after writing them when
    `write`. Raises RuntimeError when the command fails or does not answer."""
    command = ssm.send_command(
        InstanceIds=[instance], DocumentName="AWS-RunShellScript",
        Parameters={"commands": [host_command(settings, write=write)],
                    "executionTimeout": ["120"]},
        Comment="Launchpad: where the policy interceptor is attached "
                + ("(write the two settings)" if write else "(read only)"),
    )["Command"]["CommandId"]
    result = deploy_cn.wait_ssm(ssm, instance, command)
    printed = (result.get("StandardOutputContent") or "").splitlines()
    answers = [line[len(ANSWER):] for line in printed if line.startswith(ANSWER)]
    if result["Status"] != "Success" or not answers:
        said = " ".join((result.get("StandardErrorContent") or "").split())[-400:]
        raise RuntimeError(
            f"The command on the host {instance} ended as {result['Status']} (command "
            f"{command})" + (f": {said}" if said else "")
        )
    return json.loads(answers[-1])


def _shown(settings: dict) -> str:
    subnets = settings.get("policy_interceptor_subnet_ids")
    group = settings.get("policy_interceptor_security_group_id")
    if not subnets and not group:
        return "neither setting"
    return (f"policy_interceptor_subnet_ids={','.join(subnets) if subnets else '(none)'} "
            f"policy_interceptor_security_group_id={group or '(none)'}")


def run(args: argparse.Namespace, cfn, ssm, *, save=deploy_cn.save) -> int:
    cfg = deploy_cn.read_config(args.config.resolve(), deployed=True)
    if not args.state.exists():
        raise Refused(f"{args.state} does not exist: this is for a deployed environment only")
    state = json.loads(args.state.read_text())
    signature = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    if state.get("config_sha256") != signature:
        raise Refused("The state file belongs to a different config; use the pair that deployed")
    stack_id = state.get("stack_id")
    if not stack_id:
        raise Refused("The state file records no host stack")
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    if stack["StackStatus"] not in host_state.READY:
        raise Refused(
            f"The host stack is {stack['StackStatus']}; its outputs are read only when it is "
            f"settled ({', '.join(host_state.READY)})"
        )
    wanted = stack_settings(stack)
    instance = next((o["OutputValue"] for o in stack.get("Outputs") or []
                     if o["OutputKey"] == "InstanceId"), None)
    if not instance:
        raise Refused("The host stack has no InstanceId output")
    print(f"{stack['StackName']}: PolicySubnetIds and PolicyInterceptorSecurityGroupId give "
          f"{_shown(wanted)}")
    found = ask_host(ssm, instance, wanted, write=False)
    print(f"host {instance}: config/launchpad.yaml holds {_shown(found)}")
    if found == wanted:
        print("the host already holds what the stack says: nothing to write")
        return 0
    if args.operation == "plan":
        print("`apply` writes the two settings into config/launchpad.yaml on the host (the "
              "other settings stay; the running back end is not restarted)")
        return 0
    written = ask_host(ssm, instance, wanted, write=True)
    if written != wanted:
        raise RuntimeError(
            f"The host {instance} was sent the two settings and reads back {_shown(written)}: "
            "inspect config/launchpad.yaml on the host before anything else"
        )
    state["interceptor_network"] = {**wanted, "instance_id": instance}
    save(args.state, state)
    print(f"host {instance}: written and read back. The back end takes them at its next "
          "start; scripts/host-update.sh now finds them and goes on")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        cfg = deploy_cn.read_config(args.config.resolve(), deployed=True)
        session = boto3.Session(profile_name=cfg.get("profile"), region_name=cfg["region"])
        if session.client("sts").get_caller_identity()["Account"] != cfg["account_id"]:
            raise Refused("AWS credential account does not match account_id")
        return run(args, session.client("cloudformation"), session.client("ssm"))
    except (Refused, ValueError) as refusal:
        print(f"refused, nothing was sent to the host: {refusal}", file=sys.stderr)
        return 2
    except RuntimeError as failure:
        print(f"FAILED: {failure}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
