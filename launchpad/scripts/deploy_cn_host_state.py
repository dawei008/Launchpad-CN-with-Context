"""What scripts/deploy_cn.py does so that a host's state survives the host.

Three things, each read back from the account before it is relied on:

* the host state stack (infra/ec2/launchpad-host-state.yaml, launchpad-cn-host-state-<env>):
  the data volume and the permissions boundary of the roles the host makes. Created
  before the host stack, never deleted with it; its termination
  protection is turned on once it is complete.
* the image: the host stack is always created with an explicit AmiId, recorded in the
  state file, so no later update can move the instance to another image by itself.
* termination protection of the host stack and of the instance, turned on once the stack
  is complete (a protected instance cannot be removed by the rollback of its own failed
  creation, which is why the template does not carry it) — the same order as
  platform/addresses.

The ledger on the volume has no backup: a lost volume or a broken ledger is answered by
deploying the environment again from code (docs/cn/interfaces/deploy.md §12).

Nothing here deletes or replaces anything.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[1]
STATE_TEMPLATE = REPO / "infra/ec2/launchpad-host-state.yaml"
#: The states a stack may be read, relied on and updated in. UPDATE_ROLLBACK_COMPLETE is one
#: of them: an update failed and CloudFormation put the stack back as it was — it is stable
#: and takes the next update. Refusing it would lock an environment out of this tool after one
#: rolled-back update.
READY = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE")
STATE_OUTPUTS = ("EnvName", "DataVolumeId", "DataVolumeAvailabilityZone")
#: The permissions boundary of the roles the host makes. The host template and the back
#: end derive its name from the environment's; this output is how a deployment knows the
#: state stack HAS it — that of an environment whose roles have no permissions boundary does not.
ROLE_BOUNDARY_OUTPUT = "RoleBoundaryArn"
#: state stack output → host template parameter
HOST_PARAMETERS = {"DataVolumeId": "DataVolumeId"}
# The public parameter Canonical publishes the current Ubuntu 24.04 arm64 image under.
LATEST_AMI_PARAMETER = (
    "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
)
AMI_ID = r"ami-[0-9a-f]{8,17}"
SETTINGS = {
    # config key → (template parameter, default, minimum, maximum)
    "data_volume_gib": ("DataVolumeSize", 30, 20, 500),
}


def state_stack_name(cfg: dict) -> str:
    return f"launchpad-cn-host-state-{cfg['environment']}"


def validate_config(cfg: dict) -> None:
    """`host_state` (sizes) and `host_rebuild` (a host on data that already exists)."""
    settings = cfg.get("host_state", {})
    if not isinstance(settings, dict) or set(settings) - set(SETTINGS):
        raise ValueError(f"host_state takes only {', '.join(SETTINGS)}")
    for key, (_parameter, _default, low, high) in SETTINGS.items():
        value = settings.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or not low <= value <= high):
            raise ValueError(f"host_state.{key} must be an integer between {low} and {high}")
    if not isinstance(cfg.get("host_rebuild", False), bool):
        raise ValueError("host_rebuild must be true or false")
    ami = cfg["parameters"].get("AmiId")
    if ami is not None and not re.fullmatch(AMI_ID, str(ami)):
        raise ValueError(
            "parameters.AmiId must be an image id (ami-…), or be left out: the newest Ubuntu "
            "24.04 arm64 image is then looked up once and recorded"
        )


def state_parameters(cfg: dict, zone: str) -> dict[str, str]:
    """`zone`: the availability zone of the host's subnet — a volume attaches only within
    its own zone, so the data volume is created where the host will be."""
    settings = cfg.get("host_state", {})
    values = {"EnvName": cfg["environment"], "AvailabilityZone": zone}
    for key, (parameter, default, _low, _high) in SETTINGS.items():
        values[parameter] = str(settings.get(key, default))
    return values


def _outputs(stack: dict) -> dict[str, str]:
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs") or []}


def _stack_or_none(cfn, name: str):
    try:
        return cfn.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] == "ValidationError" and "does not exist" in error["Message"]:
            return None
        raise


def _volume(ec2, volume_id: str) -> dict | None:
    try:
        rows = ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "InvalidVolume.NotFound":
            raise
        rows = []
    return rows[0] if len(rows) == 1 else None


def inspect_state(cfn, ec2, cfg: dict, state: dict, host_instance: str | None, *,
                  zone: str) -> dict | None:
    """Read-only: the host state stack as the deployment may rely on it, or None when it
    does not exist yet. Raises when it exists and is not this environment's, is not
    complete, or its volume is not usable by this host — which includes a volume in
    another availability zone than `zone`, the one the host's subnet is in."""
    name = state_stack_name(cfg)
    stack = _stack_or_none(cfn, name)
    if stack is None:
        if state.get("state_stack_id"):
            raise RuntimeError(
                f"Recorded host state stack {name} is missing; inspect before anything is created"
            )
        if cfg.get("host_rebuild"):
            raise RuntimeError(
                f"host_rebuild is set but {name} does not exist: there is no data to build a "
                "host on. Remove host_rebuild for a first deployment"
            )
        return None
    if stack["StackStatus"] not in READY:
        raise RuntimeError(f"{name} is {stack['StackStatus']}, not complete; inspect its events")
    outputs = _outputs(stack)
    missing = [key for key in STATE_OUTPUTS if not outputs.get(key)]
    if missing:
        raise RuntimeError(
            f"{name} has no output {', '.join(missing)}: it is not from launchpad-host-state.yaml"
        )
    if outputs["EnvName"] != cfg["environment"]:
        raise RuntimeError(f"{name} belongs to environment {outputs['EnvName']!r}")
    if not outputs.get(ROLE_BOUNDARY_OUTPUT):
        raise RuntimeError(
            f"{name} has no permissions boundary for the roles the host makes (no output "
            f"{ROLE_BOUNDARY_OUTPUT}). This checkout's host may create a role only under "
            "that boundary, so add it first, in place — "
            "scripts/host_stack_update.py apply --stack state --current-template "
            "(docs/cn/interfaces/deploy.md §14) — then run this again"
        )
    known = stack["StackId"] == state.get("state_stack_id")
    if not known and not cfg.get("host_rebuild") and not _is_recovering(stack, state):
        raise RuntimeError(
            f"{name} already exists and holds this environment's data. To create a host on "
            "that data set host_rebuild: true in the config (docs/cn/interfaces/deploy.md §12); "
            "a first deployment needs a name whose state stack does not exist"
        )
    volume = _volume(ec2, outputs["DataVolumeId"])
    if volume is None:
        raise RuntimeError(f"The data volume {outputs['DataVolumeId']} of {name} does not exist")
    tags = {tag["Key"]: tag["Value"] for tag in volume.get("Tags") or []}
    problems = []
    if volume.get("Encrypted") is not True:
        problems.append("is not encrypted")
    if tags.get("launchpad:env") != cfg["environment"]:
        problems.append(f"is tagged for environment {tags.get('launchpad:env')!r}")
    if volume.get("AvailabilityZone") != outputs["DataVolumeAvailabilityZone"]:
        problems.append("is not in the zone the stack reports")
    elif volume.get("AvailabilityZone") != zone:
        problems.append(
            f"is in {volume.get('AvailabilityZone')} and the host's subnet "
            f"(parameters.PublicSubnetId) is in {zone}: a volume attaches only within its "
            "own zone. Name a public subnet of the volume's zone"
        )
    attached = [a["InstanceId"] for a in volume.get("Attachments") or []
                if a.get("State") in ("attaching", "attached", "busy")]
    if attached and attached != [host_instance]:
        problems.append(
            f"is attached to {', '.join(attached)}, which is not this deployment's host: "
            "delete that host stack first (its volume stays)"
        )
    if problems:
        raise RuntimeError(f"The data volume {outputs['DataVolumeId']} " + "; ".join(problems))
    return {
        "stack": name,
        "stack_id": stack["StackId"],
        "outputs": {key: outputs[key] for key in STATE_OUTPUTS},
        "role_boundary": outputs[ROLE_BOUNDARY_OUTPUT],
        "termination_protection": bool(stack.get("EnableTerminationProtection")),
        "data_volume": {
            "encrypted": True, "size_gib": volume.get("Size"),
            "attached_to": attached[0] if attached else None,
        },
    }


def _is_recovering(stack: dict, state: dict) -> bool:
    """This run created the stack and lost the response (the same rule as the host stack)."""
    tags = {tag["Key"]: tag["Value"] for tag in stack.get("Tags") or []}
    token = state.get("state_create_token")
    return bool(token) and tags.get("launchpad:deployment") == token


def enable_stack_protection(cfn, stack_id: str) -> bool:
    """Turn the stack's termination protection on if it is off, then read it back."""
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    if not stack.get("EnableTerminationProtection"):
        cfn.update_termination_protection(StackName=stack_id, EnableTerminationProtection=True)
        stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    if not stack.get("EnableTerminationProtection"):
        raise RuntimeError(f"Termination protection of {stack_id} is still off after enabling it")
    return True


def ensure_state_stack(cfn, ec2, cfg: dict, state: dict, path: Path, *, zone: str, save,
                       wait_stack) -> dict:
    """Create the host state stack when it does not exist — its volume in `zone`, where
    the host's subnet is — protect it, and return what `inspect_state` says about it. An
    existing one is only read (and protected)."""
    found = inspect_state(cfn, ec2, cfg, state, state.get("host_instance_id"), zone=zone)
    if found is None:
        state.setdefault("state_create_token", str(uuid.uuid4()))
        save(path, state)
        # no OnFailure=DO_NOTHING: a failed first creation rolls back and removes what it
        # made (RetainExceptOnCreate), so nothing half-made is left to be mistaken for data
        response = cfn.create_stack(
            StackName=state_stack_name(cfg),
            TemplateBody=STATE_TEMPLATE.read_text(),
            Parameters=[
                {"ParameterKey": k, "ParameterValue": v}
                for k, v in state_parameters(cfg, zone).items()
            ],
            ClientRequestToken=state["state_create_token"],
            # the permissions boundary is a named IAM policy
            Capabilities=["CAPABILITY_NAMED_IAM"],
            Tags=[
                {"Key": "launchpad:deployment", "Value": state["state_create_token"]},
                {"Key": "launchpad:component", "Value": "host-state"},
            ],
        )
        state["state_stack_id"] = response["StackId"]
        save(path, state)
        wait_stack(cfn, response["StackId"])
    else:
        state["state_stack_id"] = found["stack_id"]
        save(path, state)
    enable_stack_protection(cfn, state["state_stack_id"])
    found = inspect_state(cfn, ec2, cfg, state, state.get("host_instance_id"), zone=zone)
    assert found is not None and found["termination_protection"]
    state["host_state"] = found
    save(path, state)
    return found


def host_parameters(state: dict) -> dict[str, str]:
    """The host template's parameters that come from the state stack and the image pin."""
    outputs = (state.get("host_state") or {}).get("outputs") or {}
    values = {parameter: outputs[output] for output, parameter in HOST_PARAMETERS.items()
              if outputs.get(output)}
    if state.get("ami_id"):
        values["AmiId"] = state["ami_id"]
    return values


def resolve_ami(ssm, cfg: dict, state: dict, host_stack: dict | None) -> str:
    """The image the host is created from — decided ONCE. In order: what this run already
    recorded; what an existing host stack was created with; the config's AmiId; the newest
    Canonical image, looked up now. The host stack always gets the id itself, so an update
    that keeps the previous value can never move the instance to another image."""
    if state.get("ami_id"):
        return state["ami_id"]
    if host_stack:
        current = {p["ParameterKey"]: p["ParameterValue"] for p in host_stack.get("Parameters", [])}
        if re.fullmatch(AMI_ID, current.get("AmiId", "")):
            return current["AmiId"]
    configured = cfg["parameters"].get("AmiId")
    if configured:
        return str(configured)
    value = ssm.get_parameter(Name=LATEST_AMI_PARAMETER)["Parameter"]["Value"]
    if not re.fullmatch(AMI_ID, value):
        raise RuntimeError("The public Ubuntu image parameter did not return an image id")
    return value


def protect_host(cfn, ec2, stack_id: str, instance_id: str) -> dict:
    """Termination protection of the host stack and of its instance: on, and read back."""
    enable_stack_protection(cfn, stack_id)

    def protected() -> bool:
        attribute = ec2.describe_instance_attribute(
            InstanceId=instance_id, Attribute="disableApiTermination",
        )
        return bool(attribute.get("DisableApiTermination", {}).get("Value"))

    if not protected():
        ec2.modify_instance_attribute(InstanceId=instance_id, DisableApiTermination={"Value": True})
        if not protected():
            raise RuntimeError(
                f"Termination protection of instance {instance_id} is still off after enabling it"
            )
    return {"stack": True, "instance": instance_id}


def verify_data_volume(ec2, volume_id: str, instance_id: str) -> dict:
    """The data volume is attached to THIS host and will not be deleted with it."""
    volume = _volume(ec2, volume_id)
    attachments = (volume or {}).get("Attachments") or []
    mine = [a for a in attachments if a.get("InstanceId") == instance_id
            and a.get("State") == "attached"]
    if volume is None or len(attachments) != 1 or not mine:
        raise RuntimeError(
            f"The data volume {volume_id} is not attached to the host {instance_id}"
        )
    if volume.get("Encrypted") is not True:
        raise RuntimeError(f"The data volume {volume_id} is not encrypted")
    if mine[0].get("DeleteOnTermination"):
        raise RuntimeError(
            f"The data volume {volume_id} is marked delete-on-termination: it would go with "
            "the instance"
        )
    return {"volume_id": volume_id, "instance_id": instance_id, "encrypted": True,
            "delete_on_termination": False}

