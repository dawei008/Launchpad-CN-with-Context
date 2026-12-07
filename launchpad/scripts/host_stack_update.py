"""Update a deployed host stack, its console NLB stack or its state stack in place —
never by replacing the instance, never by touching what holds the data.

    host_stack_update.py plan  --config C --state S --stack host --set AllowedCidr=198.51.100.0/24
    host_stack_update.py apply --config C --state S --stack nlb \\
        --set AccessMode=AllowedCidrs --set AllowedCidrs=198.51.100.0/24,203.0.113.7/32
    host_stack_update.py apply --config C --state S --stack host --current-template
    host_stack_update.py apply --config C --state S --stack state --current-template

Run with the backend uv environment, with the config and state file the environment was
deployed with (scripts/deploy_cn.py). What it does, for either stack:

1. Every parameter keeps its previous value, except the ones named by --set. That
   includes AmiId: the image a host was created from is never re-resolved, so an update
   cannot move the instance to a newer image by itself. Only a short list of parameters
   may be changed this way (CHANGEABLE); the ones that say where the data is, which
   image runs and which environment this is are refused.
2. The update is first made as a CloudFormation change set and READ before anything is
   executed. A change set that replaces or removes the Instance is refused, always: a
   replacement instance cannot attach the data volume its predecessor holds. A new host
   is a new host stack on the same data (docs/cn/interfaces/deploy.md §12). So is one
   that changes what is attached to the Instance (Volumes: the data volume), which
   CloudFormation does without calling it a replacement. A change that
   modifies the Instance without replacing it needs --allow-instance-change; replacing
   or removing any other resource needs --allow-replace <LogicalId>, by name.
   One change CloudFormation lists as a "Conditional" replacement is not one: the
   Instance's UserData alone, on a host whose root volume is on EBS (asked of EC2). The
   instance is then STOPPED and STARTED — the same instance and volumes, the first-boot
   script is not run again — and what refers to the instance (the association of its
   address) is listed as conditional with it and left alone. That restart needs
   --allow-instance-change too, and is announced in so many words. It is the property
   that decides, not why its text changes: a first-boot script that names a parameter the
   stack is only now given is listed once per parameter beside the template's own edit,
   and is the same restart.
3. An inline role policy the change set adds (AWS::IAM::Policy) is looked up on the role
   first. CloudFormation does not take over one that is already there under the same
   name — put on the role outside the stack: the create fails and the whole update
   rolls back. Found, the update is refused; when the one on the
   role is word for word the template's, --replace-role-policy <LogicalId> lets `apply`
   keep its document in the state file, delete it right before the change set is
   executed and put it back if the update fails. One that says something else is never
   deleted here.
4. `plan` prints the changes and deletes the change set. `apply` executes it only when
   nothing was refused, waits — a rollback is waited out, not raised — and reads back,
   whatever the outcome: the instance is the same one, and termination protection of the
   stack and the instance is (still) on. Exit status: 0 done (or nothing to change), 1 the
   change set was refused, 2 refused before any change set, 3 executed and not completed
   (rolled back: the stack is what it was, and takes the next update — a stack in
   UPDATE_ROLLBACK_COMPLETE is updated like a complete one).
5. A change set without one resource change is one of two things, and is told which.
   The template and every parameter value are word for word the stack's: `no changes`,
   the change set is deleted and nothing is executed. Or what differs is only what the
   stack keeps beside its resources — the template's text (a description, an output's
   wording), a value no resource reads: `0 resource changes`, with what the update
   replaces, and `apply` executes it, so that the stack carries the template it was
   given. `plan` says the same. Neither is ever read as a refusal.

--current-template applies this checkout's template (a new release's IAM statement, for
example); without it the stack keeps the template it has. --template-file PATH (host stack
only) applies the template in that file instead — the way BACK to an earlier release's
template, with this release's script and all of its refusals: take the file out of the
earlier release (`git show v<release>:launchpad/infra/ec2/launchpad-cn-ec2.yaml > PATH`).
Every resource the way back removes is named with --allow-replace, as always.

A parameter the new template requires and the stack does not have is named with --set,
whatever it is, with either template. Forward, it is what the template added: a stack
that has no CodeBucket parameter gets CodeBucket and GitCommit this way
(docs/cn/interfaces/deploy.md §8.1). Back, it is whatever the template in the file
requires and the stack lacks.

The state stack (the data volume, the permissions boundary of the roles the host makes) is
updated with --current-template only, takes no --set, and only ever GAINS a resource this
way: a change set that modifies, replaces or removes anything it keeps is refused,
whatever was allowed by name. The one parameter such a stack may lack — the availability
zone of the data volume — is read from the stack itself (the zone the volume is in; a
volume cannot move), never given. That is how a state stack without the permissions
boundary gets one (docs/cn/interfaces/deploy.md §14). CloudFormation's ordinary reading
of the change set that value makes lists the volume all the same (Modify, replacement
False: the zone is the same value, written as a parameter instead of by the template),
and the rule stands: a state stack whose own template wrote the zone itself is not
brought onto this checkout's template by this script. Nothing needs it there
(docs/cn/interfaces/deploy.md §12.5).

A host stack that owns its network (a VPC and twelve more network resources) is moved onto
this checkout's template, which takes the VPC and the subnets by id, in two updates of its
own:

    host_stack_update.py apply --config C --state S --stack host --owned-network retain
    host_stack_update.py apply --config C --state S --stack host --owned-network release \\
        --s3-prefix-list-id pl-…

`retain` applies the stack's OWN template with `DeletionPolicy: Retain` added to those
thirteen resources and nothing else. `release` applies this checkout's template with
VpcId, PublicSubnetId and PrivateSubnetIds READ from the stack's own resources — never
passed — so that the two security groups and the instance, which named those resources
and now name parameters, resolve to exactly what they had. The thirteen leave the stack,
retained, and stay in the account. The change set is read twice: the property-level
reading (IncludePropertyValues) compares values and is what CloudFormation executes — it
may hold the thirteen retained removals and the in-place change of the interceptor's
HTTPS rule, nothing else; the plain reading lists the rewritten properties as
replacements, which is let through only on a fixed list of resources and properties. A
stack policy that denies replacing or deleting the instance, the security groups and
the address is set before the change set is executed, so a real replacement is refused
by CloudFormation itself; afterwards the instance (id, launch time, network interface),
the groups, the address and the thirteen resources are read back. No flag relaxes any of
it, and the rule above — a change set that replaces the Instance is never executed —
holds for every other update. `plan` prints both readings and deletes the
change set. docs/cn/interfaces/deploy.md §8.2, "A stack that owns its network".

Who may reach the console: the host's own address admits `AllowedCidr` (host stack); the
NLB admits everyone (AccessMode=OpenToInternet) or `AllowedCidrs` (NLB stack). An NLB
access change is recorded in the state file, so a later `deploy_cn.py apply` agrees
with it; put it into the config's console_access as well, for the next host.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import unquote

import boto3
from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from scripts import deploy_cn, stack_template  # noqa: E402
from scripts import deploy_cn_host_state as host_state  # noqa: E402

TEMPLATES = {
    "host": REPO / "infra/ec2/launchpad-cn-ec2.yaml",
    "nlb": REPO / "infra/ec2/launchpad-console-nlb.yaml",
    "state": host_state.STATE_TEMPLATE,
}
#: where the state file records each stack
STACK_IDS = {"host": "stack_id", "nlb": "nlb_stack_id", "state": "state_stack_id"}
#: the parameters --set may change in place. Everything else keeps its value.
CHANGEABLE = {
    # HostEipAllocationId + HostIpAddress: only to move a host stack that owns its address
    # (its HostEipAllocationId is empty) onto an address of the addresses stack — the
    # change set then removes ElasticIp and ElasticIpAssociation, which needs
    # --allow-replace for each by name, and the old address is released for good. COA's
    # entry must be told the new address around it (docs/cn/interfaces/deploy.md §8.2).
    "host": ("AllowedCidr", "IdentityProviderCidr", "CoaEntryOrigin", "DataPagesClientId",
             "HostEipAllocationId", "HostIpAddress"),
    "nlb": ("AccessMode", "AllowedCidrs", "IdentityProviderCidr"),
    # nothing: the sizes of what holds the data are not changed on the way to something else
    "state": (),
}
INSTANCE = "Instance"


#: The state template's parameter for the zone of the data volume. A state stack that
#: does not have it is given the zone its volume IS in — read, never typed.
STATE_ZONE_PARAMETER = "AvailabilityZone"


class Refused(Exception):  # noqa: N818
    """The update is not one this script carries out; nothing was executed."""


def state_zone(ec2, stack: dict, current: dict[str, str], declared: list[dict]) -> dict[str, str]:
    """(state stack, new template) the zone parameter for a stack that does not have it yet:
    where its data volume is, by the stack's own output and by EC2. Empty when the template
    has no such parameter or the stack already holds a value (kept as it is). A volume
    cannot move to another zone, so there is no other value — and whatever CloudFormation
    makes of the parameter, `state_refusals` refuses every change of the volume. It makes
    a row of it: the ordinary reading lists `Modify DataVolume`, replacement False, for
    the property AvailabilityZone (the property-level reading lists nothing), so the
    change set this value makes possible is read, shown and refused."""
    if STATE_ZONE_PARAMETER in current or STATE_ZONE_PARAMETER not in {
            p["ParameterKey"] for p in declared}:
        return {}
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs") or []}
    zone, volume_id = outputs.get("DataVolumeAvailabilityZone"), outputs.get("DataVolumeId")
    if not zone or not volume_id:
        raise Refused(
            f"{stack['StackName']} does not say which zone its data volume is in (outputs "
            "DataVolumeAvailabilityZone, DataVolumeId): this release's template takes that "
            "zone as a parameter, and it is only ever the zone the volume is already in"
        )
    volume = host_state._volume(ec2, volume_id)
    if volume is None or volume.get("AvailabilityZone") != zone:
        where = "does not exist" if volume is None else f"is in {volume.get('AvailabilityZone')}"
        raise Refused(
            f"The data volume {volume_id} {where}, not in {zone} as {stack['StackName']} "
            "reports: inspect the stack and the volume before anything else"
        )
    print(f"{stack['StackName']}: {STATE_ZONE_PARAMETER}={zone} (where the data volume is; "
          "read from the stack and from EC2)")
    return {STATE_ZONE_PARAMETER: zone}


def parse_overrides(stack: str, pairs: list[str], *, also: frozenset[str] | None = None,
                    ) -> dict[str, str]:
    """--set as a dict. Only CHANGEABLE names — and, for the host stack with a new
    template, the parameters that template requires and the stack does not have (`also`;
    None = no new template)."""
    values: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not key:
            raise Refused(f"--set takes Key=Value, got {pair!r}")
        if key not in CHANGEABLE[stack] and (also is None or key not in also):
            raise Refused(
                f"{key} is not changed in place by this script. The {stack} stack's changeable "
                f"parameters are {', '.join(CHANGEABLE[stack]) or 'none'}; where the data is, "
                "the image and the environment are fixed for the life of the stack"
                + ("" if also is None else
                   "; with a new template, also the parameters that template requires and "
                   f"the stack does not have ({', '.join(sorted(also)) or 'none'})")
            )
        values[key] = value
    return values


def change_set_parameters(current: dict[str, str], overrides: dict[str, str],
                          template: list[dict] | None) -> list[dict]:
    """Previous values everywhere, the overrides where named. With a new template: the
    parameters IT declares — a new one has a default or is named, a removed one is
    dropped."""
    unknown = set(overrides) - (set(current) if template is None else
                                {p["ParameterKey"] for p in template})
    if unknown:
        raise Refused(f"the template has no parameter {', '.join(sorted(unknown))}")
    if template is None:
        keys = list(current)
    else:
        keys = []
        for declared in template:
            key = declared["ParameterKey"]
            if key in current or key in overrides:
                keys.append(key)
            elif "DefaultValue" not in declared:
                raise Refused(
                    f"the new template requires a parameter the stack does not have ({key}): "
                    f"name it. Forward, to this release's template: --set {key}=<what "
                    "docs/cn/interfaces/deploy.md §8.1 says for it>. Back, to an earlier "
                    f"release's template: --set {key}=<the value the stack had>"
                )
    return [
        {"ParameterKey": key, "ParameterValue": overrides[key]} if key in overrides
        else {"ParameterKey": key, "UsePreviousValue": True}
        for key in keys
    ]


def read_change_set(cfn, stack_id: str, name: str, *, timeout: float = 600) -> list[dict] | None:
    """The change set's resource changes once it is ready; None when it changes nothing."""
    deadline = time.monotonic() + timeout
    while True:
        described = cfn.describe_change_set(StackName=stack_id, ChangeSetName=name)
        status = described["Status"]
        if status == "CREATE_COMPLETE":
            break
        if status == "FAILED":
            reason = described.get("StatusReason", "")
            if "didn't contain changes" in reason or "No updates are to be performed" in reason:
                return None
            raise Refused(f"CloudFormation could not make the change set: {reason}")
        if time.monotonic() >= deadline:
            raise TimeoutError("The change set is still being created; nothing was executed")
        time.sleep(5)
    changes = list(described.get("Changes") or [])
    token = described.get("NextToken")
    while token:
        page = cfn.describe_change_set(StackName=stack_id, ChangeSetName=name, NextToken=token)
        changes.extend(page.get("Changes") or [])
        token = page.get("NextToken")
    return [change["ResourceChange"] for change in changes if "ResourceChange" in change]


def stored_changes(cfn, stack_id: str, current: dict[str, str], parameters: list[dict],
                   template: str | None) -> list[str]:
    """What a change set without one resource change still replaces on the stack: the
    template text it keeps, parameter values — nothing when the template and every value
    are word for word the stack's. `template` is the text that was sent; None when the
    stack keeps the one it has. CloudFormation gives a template back with every character
    outside ASCII as `?`, so a text that differs from the stack's only there reads as the
    same."""
    replaced = []
    if template is not None:
        kept = cfn.get_template(StackName=stack_id, TemplateStage="Original")["TemplateBody"]
        if kept not in (template, re.sub(r"[^\x00-\x7f]", "?", template)):
            replaced.append("the template text kept on the stack")
    values = sorted(p["ParameterKey"] for p in parameters
                    if "ParameterValue" in p
                    and current.get(p["ParameterKey"]) != p["ParameterValue"])
    if values:
        replaced.append(f"the value of {', '.join(values)}")
    return replaced


def _says_only_stored(label: str, replaced: list[str]) -> str:
    return (f"{label}: 0 resource changes — the update replaces only "
            f"{' and '.join(replaced)}; no resource is created, modified or removed")


def _recreating(change: dict) -> list[dict]:
    """The details of a change that could recreate its resource. One that does not say is
    counted: what this script cannot read it does not wave through."""
    return [d for d in change.get("Details") or []
            if (d.get("Target") or {}).get("RequiresRecreation") != "Never"]


def is_instance(change: dict) -> bool:
    return (change["LogicalResourceId"] == INSTANCE
            or change.get("ResourceType") == "AWS::EC2::Instance")


#: Why the value of UserData changes, as far as this script reads a restart from it: the
#: template's own text, and a parameter that text names. For a property that reads a
#: changed parameter CloudFormation lists two details with the same target: the
#: parameter's (ParameterReference, Static) and a DirectModification it calls Dynamic
#: (User Guide, "Example change sets for CloudFormation stacks", "Modifying an input
#: parameter value"). It lists
#: the same for parameters the stack is only then given, named inside Fn::Sub: one
#: ParameterReference detail per parameter. A value that hangs on another resource
#: (ResourceReference, ResourceAttribute), or a source this script does not know, is not
#: read: this template's UserData names parameters only.
USER_DATA_SOURCES = ("DirectModification", "ParameterReference")


def _target(detail: dict) -> dict:
    return detail.get("Target") or {}


def _policy_replaces(change: dict) -> bool:
    """CloudFormation itself says the physical resource is replaced (PolicyAction
    ReplaceAndDelete / ReplaceAndRetain / ReplaceAndSnapshot — API reference,
    ResourceChange)."""
    return str(change.get("PolicyAction") or "").startswith("Replace")


def touches_volumes(change: dict) -> bool:
    """The row changes what is attached to the instance: `Volumes` is how the host holds
    its data volume. CloudFormation updates that property without interruption (template
    reference, AWS::EC2::Instance), so no "replacement" marks it."""
    return any(_target(d).get("Name") == "Volumes" for d in change.get("Details") or [])


def restarts_instance(change: dict) -> bool:
    """The Instance's row is a change of its UserData and of nothing else that could
    recreate it. CloudFormation calls that replacement "Conditional": "If the root volume
    is an EBS volume and you update user data, CloudFormation restarts the instance. If the
    root volume is an instance store volume and you update user data, the instance is
    replaced" (template reference, AWS::EC2::Instance, UserData). Which of the two this
    host is, the caller reads from EC2 (`root_device`). That the restart is a stop and a
    start, and that user data is run at the first boot only, is EC2's (User Guide, "Run
    commands when you launch an EC2 instance with user data input").

    What decides is each detail's TARGET: the property, and what the resource type says a
    change of it does (RequiresRecreation — API reference, ResourceTargetDefinition).
    ChangeSource only says why the value changes (USER_DATA_SOURCES), and the row is read
    only when it is the stack's one host (`INSTANCE`: the instance EC2 was asked about).
    A row that touches `Volumes`, or that CloudFormation says it replaces, is never one."""
    details = _recreating(change)
    return (change["LogicalResourceId"] == INSTANCE and is_instance(change)
            and change["Action"] == "Modify"
            and change.get("Replacement") == "Conditional" and bool(details)
            and not _policy_replaces(change) and not touches_volumes(change)
            and all(_target(d).get("Attribute") == "Properties"
                    and _target(d).get("Name") == "UserData"
                    and _target(d).get("RequiresRecreation") == "Conditionally"
                    and d.get("ChangeSource") in USER_DATA_SOURCES
                    for d in details))


def beside_user_data(change: dict) -> list[str]:
    """What else a restart's row modifies in place, by name — said with the restart."""
    return sorted({str(_target(d).get("Name") or _target(d).get("Attribute") or "?")
                   for d in change.get("Details") or []
                   if _target(d).get("Name") != "UserData"})


def follows_instance(change: dict) -> bool:
    """A row that is "Conditional" only because the resource names the Instance (the
    association of the host's address): every detail that could recreate it is a value
    CloudFormation cannot know before the update (Dynamic — API reference, ResourceChange,
    Replacement) and is the `Ref` of the Instance. It is replaced if the instance is, and
    not otherwise: `Ref` gives the instance's id, which a stop and start keeps. An
    ATTRIBUTE of the instance (its public address, its DNS name) can change with a stop
    and start, so a row that hangs on one does not follow it: it is named like any other."""
    details = _recreating(change)
    return (not is_instance(change) and change["Action"] == "Modify"
            and change.get("Replacement") == "Conditional" and bool(details)
            and not _policy_replaces(change)
            and all(d.get("Evaluation") == "Dynamic"
                    and d.get("ChangeSource") == "ResourceReference"
                    and d.get("CausingEntity") == INSTANCE
                    for d in details))


def _listed(change: dict) -> str:
    """The row's details in a few words, for a refusal: property (recreation, source)."""
    found = []
    for detail in change.get("Details") or []:
        target = detail.get("Target") or {}
        why = " ".join(str(part) for part in (
            detail.get("ChangeSource"), detail.get("CausingEntity")) if part)
        found.append(f"{target.get('Name') or target.get('Attribute') or '?'} "
                     f"({target.get('RequiresRecreation') or 'recreation not said'}, "
                     f"{why or 'source not said'})")
    return ", ".join(found) or "no detail"


def refusals(changes: list[dict], *, allow_replace: set[str], allow_instance_change: bool,
             root_device: str | None = None) -> list[str]:
    """Why this change set must not be executed; empty when it may be. `root_device` is
    the host's root device type as EC2 names it ("ebs"), needed only to tell a restart
    from a replacement."""
    problems = []
    restart = root_device == "ebs" and any(restarts_instance(c) for c in changes)
    for change in changes:
        logical, action = change["LogicalResourceId"], change["Action"]
        # a Modify that does not say whether it replaces is not read as one that does not
        replacement = change.get("Replacement") or ("not said" if action == "Modify" else "False")
        replaced = replacement != "False" or _policy_replaces(change)
        if is_instance(change) and touches_volumes(change):
            problems.append(
                f"{logical}: this update would change what is ATTACHED to the instance "
                "(Volumes): the data volume. It is never executed, whatever is passed: this "
                "script does not touch what holds the data. What the change set lists for "
                f"it: {_listed(change)}"
            )
        elif restart and restarts_instance(change):
            if not allow_instance_change:
                beside = beside_user_data(change)
                problems.append(
                    f"{logical}: its UserData changes, and nothing else that could recreate "
                    "it. The root volume is on EBS, so CloudFormation STOPS the host, stores "
                    "the new text and STARTS it again: the same instance and volumes, the "
                    "first-boot script is not run again, the console is down for those "
                    "minutes. Pass --allow-instance-change to accept that"
                    + (f". Modified in place with it: {', '.join(beside)}" if beside else "")
                )
        elif restart and follows_instance(change):
            # replaced only if the instance were, and it is not: nothing to allow by name
            continue
        elif is_instance(change):
            if action != "Modify" or replaced:
                problems.append(
                    f"{logical}: this update would REPLACE the instance ({action}, replacement "
                    f"{replacement}). It is never executed: the new instance could not attach "
                    "the data volume. A new host is a new host stack on the same data "
                    "(docs/cn/interfaces/deploy.md §12). What the change set lists for it: "
                    f"{_listed(change)}"
                )
            elif not allow_instance_change:
                names = sorted({str(_target(d).get("Name") or "?")
                                for d in change.get("Details") or []})
                problems.append(
                    f"{logical}: modified in place ({', '.join(names) or 'no detail'}) — this "
                    "can stop and start the host. Pass --allow-instance-change to accept that"
                )
        elif (action not in ("Add", "Modify") or replaced) and logical not in allow_replace:
            # an action that is not a change in place (CloudFormation's "Dynamic": it
            # cannot tell what it will do) carries no Replacement, and is named too
            policy = f", policy {change['PolicyAction']}" if _policy_replaces(change) else ""
            what = ("removed" if action == "Remove" else
                    f"replaced (replacement {replacement}{policy})" if action == "Modify" else
                    f"changed in a way the change set does not settle (action {action})")
            problems.append(
                f"{logical} ({change.get('ResourceType')}) would be {what}. "
                f"Pass --allow-replace {logical} to accept exactly that"
            )
    return problems


def state_refusals(changes: list[dict]) -> list[str]:
    """The state stack holds the data: through this script it only gains a resource."""
    problems = []
    for c in changes:
        logical = c["LogicalResourceId"]
        if c["Action"] == "Add":
            continue
        problems.append(
            f"{logical} ({c.get('ResourceType')}) would be changed ({c['Action']}, "
            f"replacement {c.get('Replacement', 'False')}). The state stack holds the host's "
            "data: this script only adds to it, and no flag allows more"
        )
    return problems


ROLE_POLICY = "AWS::IAM::Policy"


def new_role_policies(changes: list[dict], scope: stack_template.Scope) -> list[dict]:
    """The inline role policies this change set ADDS, as the template makes them: one
    entry per role with `logical`, `role`, `name` and `document` — or `unresolved` (why)
    when this script cannot tell."""
    added = {c["LogicalResourceId"] for c in changes if c["Action"] == "Add"}
    found = []
    for change in changes:
        if change["Action"] != "Add" or change.get("ResourceType") != ROLE_POLICY:
            continue
        logical = change["LogicalResourceId"]
        properties = ((scope.template.get("Resources") or {}).get(logical) or {}).get(
            "Properties") or {}
        try:
            name = stack_template.resolve(properties["PolicyName"], scope)
            document = stack_template.resolve(properties["PolicyDocument"], scope)
            # a role the same change set makes cannot hold anything yet
            roles = [stack_template.resolve(role, scope) for role in properties.get("Roles") or []
                     if not (isinstance(role, dict) and role.get("Ref") in added)]
            json.dumps([name, document, roles])
        except (stack_template.Unresolved, KeyError, TypeError, ValueError, IndexError) as why:
            found.append({"logical": logical, "unresolved": str(why) or type(why).__name__})
            continue
        found.extend({"logical": logical, "role": role, "name": name, "document": document}
                     for role in roles)
    return found


def _same_document(left, right) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def existing_role_policy(iam, role: str, name: str):
    """The inline policy `name` on `role` as IAM holds it, or None."""
    try:
        document = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "NoSuchEntity":
            return None
        raise
    return json.loads(unquote(document)) if isinstance(document, str) else document


def role_policy_collisions(iam, wanted: list[dict]) -> list[dict]:
    """The entries of `new_role_policies` whose role ALREADY has an inline policy of that
    name — made outside the stack, since the stack is only now adding its own. With
    `existing` (the document on the role) and `same` (it is the template's, word for word).
    CloudFormation does not take such a policy over: creating the resource fails with
    "already exists" and the whole update rolls back."""
    found = []
    for entry in wanted:
        if "unresolved" in entry:
            continue
        existing = existing_role_policy(iam, entry["role"], entry["name"])
        if existing is not None:
            found.append({**entry, "existing": existing,
                          "same": _same_document(existing, entry["document"])})
    return found


def role_policy_refusals(collisions: list[dict], allowed: set[str]) -> list[str]:
    problems = []
    for hit in collisions:
        where = (f"{hit['logical']}: the role {hit['role']} already has an inline policy "
                 f"named {hit['name']}, made outside this stack")
        if not hit["same"]:
            problems.append(
                f"{where}, and it is NOT the one this template makes. CloudFormation does not "
                "take it over — the update would fail on it and roll back — and this script "
                "does not delete a policy that says something else. On the role now: "
                f"{json.dumps(hit['existing'], sort_keys=True)} — this template: "
                f"{json.dumps(hit['document'], sort_keys=True)}. Decide which one is right "
                "(docs/cn/interfaces/deploy.md §8.2, \"An inline policy the role already "
                "has\")"
            )
        elif hit["logical"] not in allowed:
            problems.append(
                f"{where}; it is word for word the one this template makes. CloudFormation "
                "does not take it over: the update would fail on it and roll back. Pass "
                f"--replace-role-policy {hit['logical']}: `apply` then keeps the document in "
                "the state file, deletes the policy right before it executes the change set "
                "and the stack makes it again — in between (a minute or two) the role is "
                "without that permission — and puts the kept one back if the update fails"
            )
    stale = allowed - {hit["logical"] for hit in collisions}
    problems.extend(
        f"--replace-role-policy {logical}: this change set adds no policy of that name that "
        "the role already has. Nothing is deleted on a guess; drop the flag"
        for logical in sorted(stale)
    )
    return problems


def restore_role_policies(iam, kept: list[dict]) -> list[str]:
    """Put back what `apply` deleted, where the role does not have it (again). What could
    not be put back, with the command that does it by hand."""
    failed = []
    for entry in kept:
        try:
            if existing_role_policy(iam, entry["role"], entry["name"]) is None:
                iam.put_role_policy(RoleName=entry["role"], PolicyName=entry["name"],
                                    PolicyDocument=json.dumps(entry["document"]))
            print(f"put back: the inline policy {entry['name']} is on the role "
                  f"{entry['role']} as it was before this update")
        except ClientError as error:
            failed.append(
                f"the inline policy {entry['name']} could NOT be put back on the role "
                f"{entry['role']} ({error.response['Error']['Code']}). Its document is in the "
                "state file (stack_updates, replaced_role_policies): write it to a file and "
                f"run `aws iam put-role-policy --role-name {entry['role']} --policy-name "
                f"{entry['name']} --policy-document file://<that file>`"
            )
    return failed


def stack_resources(cfn, stack_id: str) -> dict[str, str]:
    """logical id → physical id of what the stack has."""
    found: dict[str, str] = {}
    request: dict = {"StackName": stack_id}
    while True:
        page = cfn.list_stack_resources(**request)
        found.update({row["LogicalResourceId"]: row["PhysicalResourceId"]
                      for row in page.get("StackResourceSummaries") or []
                      if row.get("PhysicalResourceId")})
        if not page.get("NextToken"):
            return found
        request["NextToken"] = page["NextToken"]


def describe_changes(changes: list[dict]) -> list[str]:
    return [
        f"{c['Action']:<7} {c['LogicalResourceId']} ({c.get('ResourceType')}) "
        f"replacement={c.get('Replacement', 'False')}"
        + (f" policy={c['PolicyAction']}" if c.get("PolicyAction") else "")
        for c in changes
    ]


#: how the state file records the outcome of an executed change set
OUTCOMES = {"UPDATE_COMPLETE": "complete", "UPDATE_ROLLBACK_COMPLETE": "rolled_back"}


def _events(cfn, stack_id: str, token: str) -> list[dict]:
    """This update's events, newest first: every event of one operation carries the token
    the operation was started with, its rollback included."""
    found: list[dict] = []
    request: dict = {"StackName": stack_id}
    while True:
        page = cfn.describe_stack_events(**request)
        rows = page.get("StackEvents") or []
        found.extend(row for row in rows if row.get("ClientRequestToken") == token)
        # newest first: a page with nothing of this update is older history, and so is
        # everything after it
        if not page.get("NextToken") or not any(
                row.get("ClientRequestToken") == token for row in rows):
            return found
        request["NextToken"] = page["NextToken"]


def wait_update(cfn, stack_id: str, token: str, *, label: str = "", updated_before=None,
                timeout: float = 5400) -> str:
    """The state the stack settles in after the change set was executed. A rollback is
    waited out, not raised: the caller reads the stack back either way. A settled state
    counts only once this update was seen — in progress, by the stack's time of last
    update having moved on from `updated_before`, or as an event with its token — because
    a stack that starts from UPDATE_ROLLBACK_COMPLETE reads as that until the update
    begins."""
    deadline = time.monotonic() + timeout
    seen, previous = False, None
    while True:
        stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
        status = stack["StackStatus"]
        if status != previous:
            print(f"{label or stack_id}: {status}", flush=True)
            previous = status
        if status.endswith("_IN_PROGRESS") or stack.get("LastUpdatedTime") != updated_before:
            seen = True
        if status.endswith("_IN_PROGRESS"):
            pass
        elif seen or any(
            row.get("ResourceType") == "AWS::CloudFormation::Stack"
            and row.get("PhysicalResourceId") == row.get("StackId")
            and not str(row.get("ResourceStatus", "")).endswith("_IN_PROGRESS")
            for row in _events(cfn, stack_id, token)
        ):
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"The stack is still {status}; the update goes on in CloudFormation. Read the "
                "stack before running anything else"
            )
        time.sleep(15)


def failures(cfn, stack_id: str, token: str) -> list[str]:
    """What failed in this update, oldest first, in CloudFormation's words."""
    return [
        f"{row.get('LogicalResourceId')} ({row.get('ResourceType')}) {row['ResourceStatus']}: "
        f"{row.get('ResourceStatusReason', 'no reason given')}"
        for row in reversed(_events(cfn, stack_id, token))
        if str(row.get("ResourceStatus", "")).endswith("_FAILED")
    ]


def _instance(ec2, instance_id: str) -> dict:
    return ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]


def root_device_of(ec2, instance_id: str) -> str:
    """"ebs" or "instance-store", as EC2 says of this instance."""
    return _instance(ec2, instance_id).get("RootDeviceType", "")


def instance_state(ec2, instance_id: str) -> str:
    return _instance(ec2, instance_id).get("State", {}).get("Name", "")


def instance_of(cfn, stack_id: str) -> str:
    return cfn.describe_stack_resource(
        StackName=stack_id, LogicalResourceId=INSTANCE,
    )["StackResourceDetail"]["PhysicalResourceId"]


# ─── a host stack that owns its network hands it over ─────────────────────────────────
# A host stack that owns its network has a VPC among its resources: thirteen in all.
# This checkout's template has none — the VPC and the subnets are given by id — so such a
# stack is moved onto it once, with ITS OWN VPC and subnets as the parameter values, in two
# updates (`--owned-network retain`, then `--owned-network release`). Nothing of the network
# is deleted or changed: the thirteen leave the stack and stay in the account, and the two
# security groups and the instance stay where they are.

#: what such a stack owns: logical id → type. Nothing else ever leaves a stack this way.
OWNED_NETWORK = {
    "Vpc": "AWS::EC2::VPC",
    "InternetGateway": "AWS::EC2::InternetGateway",
    "InternetGatewayAttachment": "AWS::EC2::VPCGatewayAttachment",
    "PublicSubnet": "AWS::EC2::Subnet",
    "PublicRouteTable": "AWS::EC2::RouteTable",
    "DefaultRoute": "AWS::EC2::Route",
    "PublicSubnetRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetA": "AWS::EC2::Subnet",
    "PolicyPrivateSubnetB": "AWS::EC2::Subnet",
    "PolicyPrivateRouteTable": "AWS::EC2::RouteTable",
    "PolicyPrivateSubnetARouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyPrivateSubnetBRouteTableAssociation": "AWS::EC2::SubnetRouteTableAssociation",
    "PolicyS3GatewayEndpoint": "AWS::EC2::VPCEndpoint",
}
OWNED_NETWORK_STEPS = ("retain", "release")
#: the host template's network parameter ← the stack's own resource(s) it is filled from.
#: The value is READ, never passed: that it is the same as before is what the whole
#: conversion rests on.
NETWORK_FROM_RESOURCES = {
    "VpcId": ("Vpc",),
    "PublicSubnetId": ("PublicSubnet",),
    "PrivateSubnetIds": ("PolicyPrivateSubnetA", "PolicyPrivateSubnetB"),
}
S3_PREFIX_LIST_PARAMETER = "S3PrefixListId"
CONSOLE_GROUP, INTERCEPTOR_GROUP = "ConsoleSecurityGroup", "PolicyInterceptorSecurityGroup"
#: The resources that named one of the thirteen and now name a parameter — the same value,
#: written another way — each with the properties that carry it. For the interceptor's
#: group the HTTPS rule is listed too: it is the one value the template really
#: changes (from every address to the S3 prefix list), in place.
REWRITTEN = {
    CONSOLE_GROUP: {"VpcId"},
    INTERCEPTOR_GROUP: {"VpcId", "SecurityGroupEgress"},
    INSTANCE: {"NetworkInterfaces"},
    "HostRoleRunsCode": {"PolicyDocument"},
}
#: ... and the resources that name one of THOSE by `Ref`. The plain reading of a change set
#: lists them as replaced whenever it lists what they name as replaced.
FOLLOWING = {
    "ElasticIpAssociation": {"InstanceId"},
    "HostAddressAssociation": {"InstanceId"},
    "PolicyInterceptorToEngineEgress": {"GroupId", "DestinationSecurityGroupId"},
    "PolicyEngineFromInterceptorIngress": {"GroupId", "SourceSecurityGroupId"},
    "IdentityProviderIngress": {"GroupId"},
}
#: what the release step may really change, in place, by resource and property: the
#: interceptor group's HTTPS rule, and the text of the role's denial by subnet id (the
#: same document; a change of it is never a replacement)
CHANGED_IN_PLACE = {
    INTERCEPTOR_GROUP: {"SecurityGroupEgress"},
    "HostRoleRunsCode": {"PolicyDocument"},
}
#: Stack policies. While the network leaves: nothing that the plain reading may call
#: replaced is replaced or deleted — CloudFormation refuses such an update before it
#: touches anything and rolls back. Afterwards: the one rule that holds for the life of a
#: host stack, the instance is never replaced. (A stack policy cannot be removed again.)
#: No stack has all of these: a host has its own Elastic IP and that association, or the
#: association of an address handed in, and the rule for the identity provider only when
#: it was given the provider's range. See `releasing_policy`.
PROTECTED_WHILE_RELEASING = (
    INSTANCE, CONSOLE_GROUP, INTERCEPTOR_GROUP, "ElasticIp", *sorted(FOLLOWING),
)


def _stack_policy(logical_ids) -> dict:
    return {"Statement": [
        {"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"},
        {"Effect": "Deny", "Action": ["Update:Replace", "Update:Delete"], "Principal": "*",
         "Resource": [f"LogicalResourceId/{logical}" for logical in logical_ids]},
    ]}


STANDING_POLICY = _stack_policy((INSTANCE,))


def protected_of(held) -> tuple[str, ...]:
    """What a stack that has the resources `held` has of `PROTECTED_WHILE_RELEASING`."""
    return tuple(logical for logical in PROTECTED_WHILE_RELEASING if logical in held)


def releasing_policy(held) -> dict:
    """The stack policy while the network leaves, for a stack that has the resources
    `held`: every protected resource the stack has, and none it lacks. CloudFormation
    refuses a stack policy that names a logical id the stack does not have
    (ValidationError, "Unknown logical id … stack policies can only be applied to logical
    ids referenced in the template") — and a resource the stack's template declares
    behind a condition that is false is one it does not have."""
    return _stack_policy(protected_of(held))


def _is_this_scripts(policy: dict) -> bool:
    """The standing policy, or the releasing one of a stack with whichever of the
    protected resources — what an attempt that was rolled back left there."""
    try:
        named = policy["Statement"][-1]["Resource"]
    except (KeyError, IndexError, TypeError):
        return False
    named = named if isinstance(named, list) else [named]
    if not all(isinstance(resource, str) for resource in named):
        return False
    held = {resource.removeprefix("LogicalResourceId/") for resource in named}
    return INSTANCE in held and _policy_text(policy) == _policy_text(releasing_policy(held))


def _policy_text(policy: dict) -> str:
    """A stack policy in one spelling: an action or resource given alone or as a list of
    one is the same policy."""
    def listed(value):
        return sorted(value) if isinstance(value, list) else [value]

    return json.dumps([
        {key: listed(value) if key in ("Action", "Resource", "NotAction", "NotResource")
         else value for key, value in statement.items()}
        for statement in policy.get("Statement") or []], sort_keys=True)


def stack_policy_of(cfn, stack_id: str) -> dict | None:
    body = cfn.get_stack_policy(StackName=stack_id).get("StackPolicyBody")
    return json.loads(body) if body else None


def set_stack_policy(cfn, stack_id: str, policy: dict) -> None:
    """Set the stack policy and read it back. Raises unless the stack then holds it."""
    cfn.set_stack_policy(StackName=stack_id, StackPolicyBody=json.dumps(policy))
    held = stack_policy_of(cfn, stack_id)
    if held is None or _policy_text(held) != _policy_text(policy):
        raise RuntimeError(
            "The stack policy was set and the stack does not hold it: "
            f"{json.dumps(held, sort_keys=True)}"
        )


def stack_resource_types(cfn, stack_id: str) -> dict[str, str]:
    """logical id → resource type of what the stack has."""
    found: dict[str, str] = {}
    request: dict = {"StackName": stack_id}
    while True:
        page = cfn.list_stack_resources(**request)
        found.update({row["LogicalResourceId"]: row.get("ResourceType", "")
                      for row in page.get("StackResourceSummaries") or []})
        if not page.get("NextToken"):
            return found
        request["NextToken"] = page["NextToken"]


def owned_network_of(cfn, stack_id: str) -> dict[str, str]:
    """The physical ids of the thirteen, read from the stack. Refused unless the stack owns
    a VPC and holds every one of them, each of its type."""
    types, physical = stack_resource_types(cfn, stack_id), stack_resources(cfn, stack_id)
    if "AWS::EC2::VPC" not in types.values():
        raise Refused(
            "This stack owns no VPC (it has no AWS::EC2::VPC resource): it was created "
            "from a template that takes its network by id, and has no network to hand over"
        )
    wrong = sorted(logical for logical, kind in OWNED_NETWORK.items()
                   if types.get(logical) != kind or not physical.get(logical))
    if wrong:
        raise Refused(
            "The stack owns a VPC but not all thirteen network resources this conversion "
            f"hands over — missing, or of another type: {', '.join(wrong)}. This is not a "
            "stack this conversion was written for"
        )
    return {logical: physical[logical] for logical in OWNED_NETWORK}


def network_parameters(owned: dict[str, str]) -> dict[str, str]:
    """The host template's VpcId, PublicSubnetId and PrivateSubnetIds for this stack: the
    ids of its own VPC and subnets (the interceptor's two in the order A, B — the order
    the role's denial lists them in)."""
    return {parameter: ",".join(owned[logical] for logical in logicals)
            for parameter, logicals in NETWORK_FROM_RESOURCES.items()}


_SECTION = re.compile(r"[A-Za-z]+:\s*(#.*)?")


def retained(template: str | dict) -> str:
    """The stack's own template with `DeletionPolicy: Retain` on the thirteen network
    resources and not one other difference. A YAML template is edited as text, one line
    added per resource, so that every other character stays; the result is then parsed and
    compared with the original, and anything but those thirteen additions is refused."""
    before = stack_template.load(template)
    resources = before.get("Resources") or {}
    absent = sorted(set(OWNED_NETWORK) - set(resources))
    if absent:
        raise Refused(f"The stack's template has no resource {', '.join(absent)}")
    kept = {name: resources[name].get("DeletionPolicy") for name in OWNED_NETWORK}
    other = sorted(name for name, policy in kept.items() if policy not in (None, "Retain"))
    if other:
        raise Refused(
            f"{', '.join(other)} already carries a DeletionPolicy that is not Retain: this "
            "script does not rewrite one"
        )
    todo = {name for name, policy in kept.items() if policy is None}
    if isinstance(template, dict) or template.lstrip().startswith("{"):
        after = copy.deepcopy(before)
        for name in todo:
            after["Resources"][name]["DeletionPolicy"] = "Retain"
        text = json.dumps(after, indent=1)
    else:
        lines, out, inside, indent = template.split("\n"), [], False, None
        for index, line in enumerate(lines):
            out.append(line)
            if _SECTION.fullmatch(line):
                inside = line.startswith("Resources:")
                continue
            found = re.fullmatch(r"( +)([A-Za-z0-9]+):\s*(#.*)?", line) if inside else None
            if not found:
                continue
            indent = len(found.group(1)) if indent is None else indent
            if len(found.group(1)) != indent or found.group(2) not in todo:
                continue
            # the resource's own keys are indented like the first of them
            below = next((row for row in lines[index + 1:]
                          if row.strip() and not row.lstrip().startswith("#")), "")
            deeper = len(below) - len(below.lstrip())
            if deeper <= indent:
                raise Refused(f"Could not read the template text around {found.group(2)}")
            out.append(" " * deeper + "DeletionPolicy: Retain")
        text = "\n".join(out)
    expected = copy.deepcopy(before)
    for name in todo:
        expected["Resources"][name]["DeletionPolicy"] = "Retain"
    if stack_template.load(text) != expected:
        raise Refused(
            "Marking the thirteen network resources in the stack's template text did not "
            "give exactly that template plus thirteen DeletionPolicy lines; nothing was sent"
        )
    return text


def _is_owned(change: dict) -> bool:
    return OWNED_NETWORK.get(change["LogicalResourceId"]) == change.get("ResourceType")


def retain_refusals(changes: list[dict]) -> list[str]:
    """The first step changes one attribute of the thirteen and nothing else."""
    problems = []
    for change in changes:
        logical = change["LogicalResourceId"]
        details = change.get("Details") or []
        only_policy = (
            _is_owned(change) and change["Action"] == "Modify"
            and change.get("Replacement") == "False" and not _policy_replaces(change)
            and change.get("Scope") == ["DeletionPolicy"] and bool(details)
            and all(_target(d).get("Attribute") == "DeletionPolicy"
                    and _target(d).get("RequiresRecreation") == "Never" for d in details))
        if not only_policy:
            problems.append(
                f"{logical} ({change.get('ResourceType')}): {change['Action']}, replacement "
                f"{change.get('Replacement')}, scope {change.get('Scope')} — this step only "
                "adds DeletionPolicy: Retain to the stack's thirteen network resources, in "
                f"place. What the change set lists for it: {_listed(change)}"
            )
    return problems


#: said with every refusal of the release step: what it means and that nothing happened
NOT_AS_WRITTEN = (
    "The conversion rests on CloudFormation leaving a resource alone when a property is "
    "only WRITTEN another way (a reference to a parameter instead of to the stack's own "
    "resource) and resolves to the value it had. This change set says otherwise for this "
    "row, or changes something the conversion does not. Nothing was executed; the stack is "
    "untouched"
)


def _leaves_retained(change: dict) -> str | None:
    """None when the row takes one of the thirteen out of the stack as RETAINED; else why
    not."""
    logical = change["LogicalResourceId"]
    if not _is_owned(change):
        return (f"{logical} ({change.get('ResourceType')}) would be removed, and it is not "
                "one of the thirteen network resources")
    if change.get("PolicyAction") != "Retain":
        return (f"{logical} ({change.get('ResourceType')}) would leave the stack and the "
                f"change set does not say it is retained (PolicyAction "
                f"{change.get('PolicyAction')!r}): it would be DELETED. Run "
                "`--owned-network retain` first and read the stack's template")
    return None


def _named_properties(change: dict) -> set[str]:
    return {str(_target(d).get("Name") or _target(d).get("Attribute") or "?")
            for d in change.get("Details") or []}


def _rewrite_source(logical: str, detail: dict) -> bool:
    """Why the plain reading lists a property of a `REWRITTEN` / `FOLLOWING` resource: the
    template's own text, one of the four network parameters (a resource that named the
    network), or a `Ref` to a resource that named it."""
    source, entity = detail.get("ChangeSource"), detail.get("CausingEntity")
    if source == "DirectModification":
        return entity is None
    if source == "ParameterReference":
        return logical in REWRITTEN and entity in (
            *NETWORK_FROM_RESOURCES, S3_PREFIX_LIST_PARAMETER)
    return source == "ResourceReference" and entity in REWRITTEN


def release_refusals(valued: list[dict], plain: list[dict]) -> list[str]:
    """Why the release step's change set must not be executed; empty when it may be.

    One change set is read twice. `valued` (DescribeChangeSet with IncludePropertyValues)
    compares the values of properties and is what CloudFormation then does: it may hold
    the thirteen removals, each RETAINED, and the in-place changes of `CHANGED_IN_PLACE` —
    nothing else, and never the instance or a replacement. `plain` (the ordinary reading)
    does not compare values: it lists a property that now names a parameter as changed,
    and what follows such a resource as replaced. Those rows are let through only on the
    resources and properties of `REWRITTEN` and `FOLLOWING`; one more resource, or one
    more property, is a change this script did not expect."""
    problems = []
    removed: dict[str, set[str]] = {}
    for reading, changes in (("property-level", valued), ("plain", plain)):
        left = removed.setdefault(reading, set())
        for change in changes:
            logical, action = change["LogicalResourceId"], change["Action"]
            if action == "Remove":
                why = _leaves_retained(change)
                if why:
                    problems.append(f"{why} ({reading} reading)")
                else:
                    left.add(logical)
            elif action != "Modify":
                problems.append(
                    f"{logical} ({change.get('ResourceType')}): {action} in the {reading} "
                    "reading — the conversion adds nothing and leaves nothing unsettled")
    for reading, left in removed.items():
        missing = sorted(set(OWNED_NETWORK) - left)
        if missing:
            problems.append(
                f"the {reading} reading does not take {', '.join(missing)} out of the stack "
                "as retained: all thirteen leave together, or none")
    for change in valued:
        if change["Action"] != "Modify":
            continue
        logical = change["LogicalResourceId"]
        details = change.get("Details") or []
        in_place = (
            logical in CHANGED_IN_PLACE and change.get("Replacement") == "False"
            and not _policy_replaces(change) and bool(details)
            and all(_target(d).get("Attribute") == "Properties"
                    and _target(d).get("Name") in CHANGED_IN_PLACE[logical]
                    and _target(d).get("RequiresRecreation") == "Never" for d in details))
        if not in_place:
            problems.append(
                f"{logical} ({change.get('ResourceType')}) is listed by the property-level "
                f"reading: Modify, replacement {change.get('Replacement')}"
                + (f", policy {change['PolicyAction']}" if change.get("PolicyAction") else "")
                + f" — {_listed(change)}. That reading compares values, so this is a real "
                "change" + (": the instance is never replaced or modified by this step"
                            if is_instance(change) else "") + f". {NOT_AS_WRITTEN}")
    for change in plain:
        if change["Action"] != "Modify":
            continue
        logical = change["LogicalResourceId"]
        allowed = REWRITTEN.get(logical) or FOLLOWING.get(logical)
        if allowed is None:
            problems.append(
                f"{logical} ({change.get('ResourceType')}) is listed by the plain reading "
                f"(replacement {change.get('Replacement')}; {_listed(change)}) and is not a "
                "resource that names the network or follows one that does. "
                f"{NOT_AS_WRITTEN}")
            continue
        beyond = sorted(_named_properties(change) - allowed)
        if beyond or any(_target(d).get("Attribute") != "Properties"
                         for d in change.get("Details") or []) or not change.get("Details"):
            problems.append(
                f"{logical} ({change.get('ResourceType')}): the plain reading names "
                f"{', '.join(beyond) or 'no property'} beyond {', '.join(sorted(allowed))} "
                f"({_listed(change)}). {NOT_AS_WRITTEN}")
            continue
        if not all(_rewrite_source(logical, d) for d in change.get("Details") or []):
            problems.append(
                f"{logical} ({change.get('ResourceType')}): the plain reading gives a reason "
                "that is neither one of the four network parameters nor a resource that "
                f"names the network ({_listed(change)}). {NOT_AS_WRITTEN}")
    return problems


def read_both(cfn, stack_id: str, name: str) -> tuple[list[dict], list[dict], str] | None:
    """(plain reading, property-level reading, what CloudFormation says about the second)
    of one change set; None when it changes nothing."""
    plain = read_change_set(cfn, stack_id, name)
    if plain is None:
        return None
    request = {"StackName": stack_id, "ChangeSetName": name, "IncludePropertyValues": True}
    described = cfn.describe_change_set(**request)
    changes = list(described.get("Changes") or [])
    token = described.get("NextToken")
    while token:
        page = cfn.describe_change_set(**request, NextToken=token)
        changes.extend(page.get("Changes") or [])
        token = page.get("NextToken")
    valued = [change["ResourceChange"] for change in changes if "ResourceChange" in change]
    return plain, valued, str(described.get("StatusReason") or "")


def host_facts(cfn, ec2, stack_id: str) -> dict:
    """What must be the same after the network left the stack: the instance (id, launch
    time, network interfaces, subnet, VPC, security groups), the two security groups of
    the stack, and the address associated with the instance."""
    resources = stack_resources(cfn, stack_id)
    instance = _instance(ec2, resources[INSTANCE])
    addresses = ec2.describe_addresses(Filters=[
        {"Name": "instance-id", "Values": [resources[INSTANCE]]}]).get("Addresses") or []
    return {
        "instance": resources[INSTANCE],
        "launch_time": str(instance.get("LaunchTime")),
        "network_interfaces": sorted(
            i["NetworkInterfaceId"] for i in instance.get("NetworkInterfaces") or []),
        "subnet": instance.get("SubnetId"), "vpc": instance.get("VpcId"),
        "instance_groups": sorted(g["GroupId"] for g in instance.get("SecurityGroups") or []),
        "groups": {logical: resources.get(logical)
                   for logical in (CONSOLE_GROUP, INTERCEPTOR_GROUP)},
        "addresses": sorted([a.get("AllocationId"), a.get("AssociationId"), a.get("PublicIp")]
                            for a in addresses),
    }


def network_problems(ec2, owned: dict[str, str]) -> list[str]:
    """The thirteen as EC2 has them: every one there and usable. The route, the
    attachment and the three associations have no id of their own to ask for; they are
    read off the route tables and the gateway."""
    problems = []
    vpc = owned["Vpc"]

    def rows(key, read):
        try:
            return read().get(key) or []
        except ClientError as error:
            problems.append(f"{key}: {error.response['Error']['Code']}")
            return []

    states = {v["VpcId"]: v.get("State")
              for v in rows("Vpcs", lambda: ec2.describe_vpcs(VpcIds=[vpc]))}
    if states.get(vpc) != "available":
        problems.append(f"the VPC {vpc} is {states.get(vpc) or 'not there'}")
    subnet_ids = [owned[n] for n in ("PublicSubnet", "PolicyPrivateSubnetA",
                                     "PolicyPrivateSubnetB")]
    subnets = {s["SubnetId"]: s for s in rows(
        "Subnets", lambda: ec2.describe_subnets(SubnetIds=subnet_ids))}
    for logical in ("PublicSubnet", "PolicyPrivateSubnetA", "PolicyPrivateSubnetB"):
        found = subnets.get(owned[logical]) or {}
        if found.get("State") != "available" or found.get("VpcId") != vpc:
            problems.append(f"{logical} {owned[logical]} is {found.get('State') or 'not there'}"
                            + ("" if found.get("VpcId") in (None, vpc) else " in another VPC"))
    gateway = owned["InternetGateway"]
    attached = [a for g in rows("InternetGateways", lambda: ec2.describe_internet_gateways(
                    InternetGatewayIds=[gateway]))
                for a in g.get("Attachments") or []
                if a.get("VpcId") == vpc and a.get("State") in ("available", "attached")]
    if not attached:
        problems.append(f"the internet gateway {gateway} is not attached to {vpc}")
    table_ids = [owned["PublicRouteTable"], owned["PolicyPrivateRouteTable"]]
    tables = {r["RouteTableId"]: r for r in rows(
        "RouteTables", lambda: ec2.describe_route_tables(RouteTableIds=table_ids))}
    public = tables.get(owned["PublicRouteTable"]) or {}
    private = tables.get(owned["PolicyPrivateRouteTable"]) or {}
    if not any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("GatewayId") == gateway
               and r.get("State") == "active" for r in public.get("Routes") or []):
        problems.append(f"the public route table {owned['PublicRouteTable']} has no active "
                        f"default route to {gateway}")
    for table, name, members in (
            (public, "PublicRouteTable", ("PublicSubnet",)),
            (private, "PolicyPrivateRouteTable", ("PolicyPrivateSubnetA",
                                                  "PolicyPrivateSubnetB"))):
        associated = {a.get("SubnetId") for a in table.get("Associations") or []}
        for logical in members:
            if owned[logical] not in associated:
                problems.append(f"{logical} {owned[logical]} is not associated with "
                                f"{name} {owned[name]}")
    endpoint = owned["PolicyS3GatewayEndpoint"]
    found = next(iter(rows("VpcEndpoints", lambda: ec2.describe_vpc_endpoints(
        VpcEndpointIds=[endpoint]))), {})
    if str(found.get("State", "")).lower() != "available" or (
            owned["PolicyPrivateRouteTable"] not in (found.get("RouteTableIds") or [])):
        problems.append(f"the S3 gateway endpoint {endpoint} is "
                        f"{found.get('State') or 'not there'}, or not on "
                        f"{owned['PolicyPrivateRouteTable']}")
    return problems


def s3_prefix_list(ec2, region: str, given: str | None) -> str:
    """The id the operator gave, once EC2 says it is the S3 prefix list of this region."""
    if not given or not re.fullmatch(r"pl-[0-9a-f]{8,17}", given):
        raise Refused(
            "--owned-network release needs --s3-prefix-list-id pl-…: the S3 prefix list of "
            "the region (`aws ec2 describe-prefix-lists`, the one named "
            f"com.amazonaws.{region}.s3). The interceptor's security group lets HTTPS out "
            "to it and to nothing else"
        )
    try:
        rows = ec2.describe_prefix_lists(PrefixListIds=[given]).get("PrefixLists") or []
    except ClientError as error:
        raise Refused(f"{given} cannot be read as a prefix list "
                      f"({error.response['Error']['Code']})") from None
    names = [row.get("PrefixListName") for row in rows]
    if names != [f"com.amazonaws.{region}.s3"]:
        raise Refused(
            f"{given} is {', '.join(str(n) for n in names) or 'not a prefix list'}, not "
            f"com.amazonaws.{region}.s3: the interceptor reads its policy bundle from S3"
        )
    return given


def _print_readings(plain: list[dict], valued: list[dict] | None, note: str = "") -> None:
    print("  the plain reading of the change set:")
    for line in describe_changes(plain):
        print(f"    {line}")
    if valued is not None:
        print("  the property-level reading (it compares values; this is what is executed):")
        for line in describe_changes(valued):
            print(f"    {line}")
        if note and note != "None":
            print(f"  CloudFormation says about it: {note}")


def run_owned_network(args: argparse.Namespace, cfg: dict, state: dict, cfn, ec2, s3, *,
                      save) -> int:
    """`--owned-network retain` / `release`: the two updates that take a host stack's own
    network out of it."""
    step = args.owned_network
    if args.stack != "host":
        raise Refused("--owned-network is about the host stack")
    if (args.set or args.current_template or getattr(args, "template_file", None)
            or args.allow_replace or args.allow_instance_change
            or getattr(args, "replace_role_policy", None)):
        raise Refused(
            "--owned-network takes no --set, no template and no --allow-* flag: the values "
            "are read from the stack, the template is the stack's own (retain) or this "
            "checkout's (release), and nothing this step refuses can be allowed by name"
        )
    if step != "release" and getattr(args, "s3_prefix_list_id", None):
        raise Refused("--s3-prefix-list-id belongs to --owned-network release")
    stack_id = state.get(STACK_IDS["host"])
    if not stack_id:
        raise Refused("The state file records no host stack")
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    if stack["StackStatus"] not in host_state.READY:
        raise Refused(
            f"The stack is {stack['StackStatus']}; it is updated only when it is settled "
            f"({', '.join(host_state.READY)})"
        )
    label = stack["StackName"]
    owned = owned_network_of(cfn, stack_id)
    if (step == "release" and args.operation == "apply"
            and _puts_right_what_was_not_executed(state, label, owned)):
        # whatever becomes of this attempt: the stack holds them, the file must not say
        # they are gone
        save(args.state, state)
        print(f"{label}: the state file said the thirteen network resources had left the "
              "stack (network_left_behind); the stack holds them — an earlier attempt "
              "wrote that before it executed anything, and did not execute. The record "
              "is taken back")
    current = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}
    updated_before = stack.get("LastUpdatedTime")
    template_now = cfn.get_template(StackName=stack_id, TemplateStage="Original")["TemplateBody"]
    not_retained = sorted(
        name for name in OWNED_NETWORK
        if (stack_template.load(template_now)["Resources"].get(name) or {}).get(
            "DeletionPolicy") != "Retain")
    overrides: dict[str, str] = {}
    if step == "retain":
        sent = body = retained(template_now)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", encoding="utf-8") as scratch:
            scratch.write(body)
            scratch.flush()
            url = _upload_template(s3, cfg, Path(scratch.name))
        parameters = change_set_parameters(current, {}, None)
    else:
        if not_retained:
            raise Refused(
                f"{', '.join(not_retained)} would be DELETED with the stack's network: the "
                "stack's template does not retain them. Run `--owned-network retain` first"
            )
        overrides = {**network_parameters(owned),
                     S3_PREFIX_LIST_PARAMETER: s3_prefix_list(
                         ec2, cfg["region"], getattr(args, "s3_prefix_list_id", None))}
        sent = TEMPLATES["host"].read_text(encoding="utf-8")
        url = _upload_template(s3, cfg, TEMPLATES["host"])
        declared = cfn.get_template_summary(TemplateURL=url)["Parameters"]
        try:
            parameters = change_set_parameters(current, overrides, declared)
        except Refused as missing:
            raise Refused(
                f"{missing}. This step gives a stack the four network parameters and nothing "
                "else: the stack has to have every other parameter this template requires "
                "before it (docs/cn/interfaces/deploy.md §8.2)"
            ) from None
        for parameter, value in overrides.items():
            print(f"{label}: {parameter}={value}"
                  + (" (given; EC2 names it the region's S3 prefix list)"
                     if parameter == S3_PREFIX_LIST_PARAMETER else
                     f" (read from the stack: {', '.join(NETWORK_FROM_RESOURCES[parameter])})"))
        broken = network_problems(ec2, owned)
        if broken:
            raise Refused("The stack's network is not whole before anything was changed: "
                          + "; ".join(broken))
    facts_before = host_facts(cfn, ec2, stack_id)
    name = f"launchpad-network-{step}-{uuid.uuid4().hex[:12]}"
    cfn.create_change_set(
        StackName=stack_id, ChangeSetName=name, ChangeSetType="UPDATE", Parameters=parameters,
        Capabilities=["CAPABILITY_NAMED_IAM"], TemplateURL=url,
    )
    executed = False
    try:
        read = read_both(cfn, stack_id, name)
        empty = read is not None and not (read[0] or read[1])
        only_stored = stored_changes(cfn, stack_id, current, parameters, sent) if empty else []
        if read is None or (empty and not only_stored):
            print(f"{label}: no changes — "
                  + ("its thirteen network resources are already retained" if step == "retain"
                     else "the stack already is what was asked for"))
            return 0
        plain, valued, note = read
        if empty:
            print(_says_only_stored(label, only_stored))
        else:
            _print_readings(plain, valued, note)
        problems = (retain_refusals(plain) if step == "retain"
                    else release_refusals(valued, plain))
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        if problems:
            return 1
        policy_now = stack_policy_of(cfn, stack_id) if step == "release" else None
        if policy_now is not None and not _is_this_scripts(policy_now):
            print("REFUSED: the stack already has a stack policy, and it is not one this "
                  f"script sets: {json.dumps(policy_now, sort_keys=True)}. A stack policy "
                  "cannot be removed, only replaced: decide what becomes of this one first. "
                  "Nothing was executed", file=sys.stderr)
            return 1
        # the policy names what the stack HAS of the protected resources — and has to name
        # every one of them this change set lists
        protected = protected_of(stack_resource_types(cfn, stack_id)) if step == "release" else ()
        unprotected = sorted(
            {change["LogicalResourceId"] for change in (*plain, *valued)}
            & (set(PROTECTED_WHILE_RELEASING) - set(protected))) if step == "release" else []
        if unprotected:
            print(f"REFUSED: {', '.join(unprotected)} is in the change set and not among the "
                  "stack's resources as they were read, so the stack policy could not name "
                  "it: it would be left unprotected. Nothing was executed", file=sys.stderr)
            return 1
        if args.operation == "plan":
            print(f"{label}: "
                  + ("`apply` executes it, so that the stack carries what was asked for"
                     if empty else
                     f"{len(plain)} change(s) in the plain reading, {len(valued)} in the "
                     "property-level one; nothing this step refuses. `apply` executes them")
                  + ("" if step == "retain" else
                     ", under a stack policy that denies replacing or deleting "
                     + ", ".join(protected)))
            return 0
        if step == "release":
            # before anything is executed: a real replacement is then refused by
            # CloudFormation itself, and the update rolls back
            set_stack_policy(cfn, stack_id, releasing_policy(protected))
            print(f"{label}: stack policy set — no replacement or deletion of "
                  + ", ".join(protected))
        token = f"launchpad-network-{uuid.uuid4()}"
        cfn.execute_change_set(StackName=stack_id, ChangeSetName=name, ClientRequestToken=token)
        executed = True
        # recorded once it IS under way, and its outcome when it has one: an attempt that
        # stopped before this line changed nothing and leaves nothing in the state file
        attempt = {"stack": "host", "change_set": name, "owned_network": step,
                   "set": overrides, "template": "previous" if step == "retain" else "current",
                   "changes": describe_changes(plain),
                   "property_level_changes": describe_changes(valued), "token": token}
        state.setdefault("stack_updates", []).append(attempt)
        save(args.state, state)
        outcome = wait_update(cfn, stack_id, token, label=label, updated_before=updated_before)
        attempt["status"] = OUTCOMES.get(outcome, outcome)
        save(args.state, state)
    finally:
        if not executed:
            cfn.delete_change_set(StackName=stack_id, ChangeSetName=name)
    # where the thirteen are once the stack does not hold them, kept for the day they are
    # deleted: recorded when they HAVE left — before anything below can stop on what it
    # reads back
    still_held = set(OWNED_NETWORK) & set(stack_resource_types(cfn, stack_id))
    if step == "release" and len(still_held) < len(OWNED_NETWORK):
        state["network_left_behind"] = {"stack": label, "resources": {
            logical: physical for logical, physical in owned.items()
            if logical not in still_held}}
        save(args.state, state)
    # read back, whatever the outcome
    facts_after = host_facts(cfn, ec2, stack_id)
    state["termination_protection"] = host_state.protect_host(
        cfn, ec2, stack_id, facts_after["instance"])
    save(args.state, state)
    moved = sorted(key for key in facts_before if facts_before[key] != facts_after[key])
    broken = network_problems(ec2, owned)
    if moved or broken:
        raise RuntimeError(
            f"After the update ({outcome}) the host is not what it was — "
            + "; ".join([*(f"{key}: {facts_before[key]} → {facts_after[key]}" for key in moved),
                         *broken])
            + ". Inspect the stack, the instance and the network before anything else"
        )
    if outcome != "UPDATE_COMPLETE":
        for line in failures(cfn, stack_id, token):
            print(f"FAILED: {line}", file=sys.stderr)
        print(f"{label}: the update ended as {outcome}"
              + (" — CloudFormation rolled it back; the stack is what it was before"
                 if outcome == "UPDATE_ROLLBACK_COMPLETE" else
                 ", which is not a state this script continues from")
              + f". Instance {facts_after['instance']} (launched {facts_after['launch_time']}), "
              "its network interface, both security groups and its address are unchanged; "
              "the thirteen network resources are there", file=sys.stderr)
        return 3
    if step == "retain":
        marked = stack_template.load(
            cfn.get_template(StackName=stack_id, TemplateStage="Original")["TemplateBody"])
        still = sorted(name for name in OWNED_NETWORK
                       if marked["Resources"][name].get("DeletionPolicy") != "Retain")
        if still:
            raise RuntimeError(f"The stack's template still does not retain {', '.join(still)}")
        print(f"{label}: its thirteen network resources are retained; nothing else changed. "
              "Next: --owned-network release --s3-prefix-list-id pl-…")
        return 0
    if still_held:
        raise RuntimeError(
            f"The stack still holds {', '.join(sorted(still_held))} after the update")
    # the one rule that holds for the life of the stack stays as its policy
    set_stack_policy(cfn, stack_id, STANDING_POLICY)
    print(f"{label}: the network left the stack and is where it was — VPC {owned['Vpc']}, "
          f"thirteen resources, recorded in the state file (network_left_behind). Instance "
          f"{facts_after['instance']} (launched {facts_after['launch_time']}), its network "
          "interface, both security groups and its address are unchanged; termination "
          f"protection on; the stack policy now denies replacing or deleting {INSTANCE}")
    return 0


def _puts_right_what_was_not_executed(state: dict, label: str, owned: dict[str, str]) -> bool:
    """What an attempt of the release step left in the state file when it wrote before it
    executed anything and then did not execute: the thirteen recorded as left behind while
    the stack holds them. Taken back only when the record names this stack and exactly the
    thirteen it holds now; the attempt beside it, which has no token because none was ever
    sent, is then marked as not executed. True when the state was changed."""
    if state.get("network_left_behind") != {"stack": label, "resources": owned}:
        return False
    del state["network_left_behind"]
    for attempt in state.get("stack_updates") or []:
        if (attempt.get("owned_network") == "release" and "token" not in attempt
                and "status" not in attempt):
            attempt["status"] = "not_executed"
    return True


def _upload_template(s3, cfg: dict, source: Path) -> str:
    """The host template is too large for an inline body: the release bucket, like the
    creation. Returns its URL."""
    key = f"releases/updates/{cfg['environment']}/{uuid.uuid4()}/launchpad-cn-ec2.yaml"
    s3.upload_file(str(source), cfg["release_bucket"], key,
                   ExtraArgs={"ServerSideEncryption": "AES256"})
    return f"https://{cfg['release_bucket']}.s3.{cfg['region']}.amazonaws.com.cn/{key}"



def run(args: argparse.Namespace, cfn, ec2, s3, iam, *, save=deploy_cn.save) -> int:
    cfg = deploy_cn.read_config(args.config.resolve(), deployed=True)
    if not args.state.exists():
        raise Refused(f"{args.state} does not exist: this updates a deployed environment only")
    state = json.loads(args.state.read_text())
    signature = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    if state.get("config_sha256") != signature:
        raise Refused("The state file belongs to a different config; use the pair that deployed")
    if getattr(args, "owned_network", None):
        return run_owned_network(args, cfg, state, cfn, ec2, s3, save=save)
    if getattr(args, "s3_prefix_list_id", None):
        raise Refused("--s3-prefix-list-id belongs to --owned-network release")
    stack_id = state.get(STACK_IDS[args.stack])
    if not stack_id:
        raise Refused(f"The state file records no {args.stack} stack")
    template_file = getattr(args, "template_file", None)
    if template_file is not None:
        if args.stack != "host":
            raise Refused("--template-file is the way back for the host stack's template only")
        if args.current_template:
            raise Refused("--template-file and --current-template name two templates: pick one")
        if not template_file.is_file():
            raise Refused(f"{template_file} is not a file")
    # (host stack, new template) which names --set may carry beyond the changeable ones is
    # known once the template's parameters were read: asked again below
    new_host_template = args.stack == "host" and (
        args.current_template or template_file is not None)
    overrides = parse_overrides(args.stack, args.set, also=frozenset(
        pair.partition("=")[0] for pair in args.set) if new_host_template else None)
    if not overrides and not args.current_template and template_file is None:
        raise Refused("Nothing to change: name --set Key=Value or --current-template")
    if args.stack == "state" and (args.allow_replace or args.allow_instance_change):
        raise Refused("The state stack only gains resources; it takes no --allow-* flag")
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    if stack["StackStatus"] not in host_state.READY:
        raise Refused(
            f"The stack is {stack['StackStatus']}; it is updated only when it is settled "
            f"({', '.join(host_state.READY)})"
        )
    if stack["StackStatus"] == "UPDATE_ROLLBACK_COMPLETE":
        print(f"{stack['StackName']}: its last update failed and was rolled back; the stack "
              "is what it was before that update, and this one starts from there")
    current = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}
    updated_before = stack.get("LastUpdatedTime")   # moves when the next update begins
    host_stack_id = state["stack_id"]
    instance_before = instance_of(cfn, host_stack_id)
    # (state stack) the volume it names now: read back after the update
    volume = next((o["OutputValue"] for o in stack.get("Outputs") or []
                   if o["OutputKey"] == "DataVolumeId"), None)

    request: dict = {}
    declared = None
    source = None
    if args.current_template or template_file is not None:
        source = template_file if template_file is not None else TEMPLATES[args.stack]
        if args.stack == "host":
            url = _upload_template(s3, cfg, source)
            request["TemplateURL"] = url
            declared = cfn.get_template_summary(TemplateURL=url)["Parameters"]
        else:
            body = source.read_text()
            request["TemplateBody"] = body
            declared = cfn.get_template_summary(TemplateBody=body)["Parameters"]
    else:
        request["UsePreviousTemplate"] = True
    if new_host_template:
        unplaced = sorted(
            p["ParameterKey"] for p in declared
            if p["ParameterKey"] in (*NETWORK_FROM_RESOURCES, S3_PREFIX_LIST_PARAMETER)
            and p["ParameterKey"] not in current)
        if unplaced:
            # not a value to name with --set: the stack owns the network it is in
            raise Refused(
                f"this template takes its network by id ({', '.join(unplaced)}) and the stack "
                "has no such parameter: it owns its network. Applied as an ordinary update "
                "this template would take that network from under the host. "
                "Such a stack is moved onto it once, with "
                "--owned-network retain and then --owned-network release, which read the "
                "values from the stack itself (docs/cn/interfaces/deploy.md §8.2, \"A stack "
                "that owns its network\")"
            )
        # --set beyond the changeable names: only what this template requires and the
        # stack does not have. Asked again now that both are known; nothing was created
        overrides = parse_overrides(args.stack, args.set, also=frozenset(
            p["ParameterKey"] for p in declared
            if "DefaultValue" not in p and p["ParameterKey"] not in current))
    if args.stack == "state" and declared is not None:
        overrides = {**overrides, **state_zone(ec2, stack, current, declared)}
    name = f"launchpad-update-{uuid.uuid4().hex[:12]}"
    parameters = change_set_parameters(current, overrides, declared)
    cfn.create_change_set(
        StackName=stack_id, ChangeSetName=name, ChangeSetType="UPDATE",
        Parameters=parameters, Capabilities=["CAPABILITY_NAMED_IAM"], **request,
    )
    executed = False
    try:
        changes = read_change_set(cfn, stack_id, name)
        # no resource row: either nothing was asked that the stack does not have, or the
        # template's text (a description) or a value no resource reads is all that differs
        only_stored = [] if changes else stored_changes(
            cfn, stack_id, current, parameters,
            source.read_text(encoding="utf-8") if source is not None else None)
        if changes is None or not (changes or only_stored):
            print(f"{stack['StackName']}: no changes — the stack already is what was asked for")
            return 0
        if not changes:
            print(_says_only_stored(stack["StackName"], only_stored))
        for line in describe_changes(changes):
            print(f"  {line}")
        # a UserData change: a restart on an EBS root, a replacement otherwise — ask EC2
        root_device = (root_device_of(ec2, instance_before)
                       if args.stack != "state" and any(restarts_instance(c) for c in changes)
                       else None)
        problems = state_refusals(changes) if args.stack == "state" else refusals(
            changes, allow_replace=set(args.allow_replace),
            allow_instance_change=args.allow_instance_change, root_device=root_device,
        )
        # an inline policy the stack is about to make and the role already has
        allowed = set(getattr(args, "replace_role_policy", None) or [])
        collisions: list[dict] = []
        if any(c["Action"] == "Add" and c.get("ResourceType") == ROLE_POLICY for c in changes):
            template = stack_template.load(
                source.read_text() if source is not None else
                cfn.get_template(StackName=stack_id, TemplateStage="Original")["TemplateBody"])
            values = {name: str(spec["Default"])
                      for name, spec in (template.get("Parameters") or {}).items()
                      if "Default" in spec}
            scope = stack_template.Scope(
                template=template, parameters={**values, **current, **overrides},
                pseudo=stack_template.pseudo_parameters(stack),
                resources=stack_resources(cfn, stack_id))
            wanted = new_role_policies(changes, scope)
            for entry in wanted:
                if "unresolved" in entry:
                    print(f"NOT CHECKED: {entry['logical']} is an inline role policy this "
                          f"update adds, and this script cannot work out its name or its "
                          f"role ({entry['unresolved']}). If the role already has a policy of "
                          "that name the update fails and rolls back", file=sys.stderr)
            collisions = role_policy_collisions(iam, wanted)
        problems.extend(role_policy_refusals(collisions, allowed))
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        if problems:
            return 1
        restart = root_device == "ebs"
        if restart:
            beside = [name for c in changes if restarts_instance(c)
                      for name in beside_user_data(c)]
            print(f"{stack['StackName']}: this update STOPS and STARTS the host (its UserData "
                  "changes; the root volume is on EBS). The same instance and volumes; the "
                  "console is down meanwhile"
                  + (f". Modified in place with it: {', '.join(beside)}" if beside else ""))
        if args.operation == "plan":
            print(f"{stack['StackName']}: "
                  + (f"{len(changes)} change(s), none replaces the instance. `apply` executes "
                     "them" if changes else
                     "`apply` executes it, so that the stack carries what was asked for"))
            return 0
        attempt = {"stack": args.stack, "change_set": name, "set": overrides,
                   "template": ("current" if args.current_template else "previous"
                                if template_file is None else f"file:{template_file.name}"),
                   "changes": describe_changes(changes)}
        state.setdefault("stack_updates", []).append(attempt)
        save(args.state, state)
        token = f"launchpad-update-{uuid.uuid4()}"
        attempt["token"] = token
        # kept in the state file BEFORE anything is deleted: an interrupted run can still
        # put them back by hand
        kept = [{key: hit[key] for key in ("logical", "role", "name")}
                | {"document": hit["existing"]} for hit in collisions]
        if kept:
            attempt["replaced_role_policies"] = kept
        save(args.state, state)
        try:
            for entry in kept:
                iam.delete_role_policy(RoleName=entry["role"], PolicyName=entry["name"])
                print(f"deleted the inline policy {entry['name']} from the role "
                      f"{entry['role']} (kept in the state file); the stack makes it again")
            cfn.execute_change_set(StackName=stack_id, ChangeSetName=name,
                                   ClientRequestToken=token)
            executed = True
            outcome = wait_update(cfn, stack_id, token, label=stack["StackName"],
                                  updated_before=updated_before)
        except BaseException:
            # not executed, or its end not seen: what was deleted must not stay away
            if not executed:
                for line in restore_role_policies(iam, kept):
                    print(f"FAILED: {line}", file=sys.stderr)
            elif kept:
                print("The update's end was not seen. If it rolls back, the role is left "
                      "without: " + ", ".join(entry["name"] for entry in kept) + " — their "
                      "documents are in the state file (stack_updates, "
                      "replaced_role_policies); put them back with `aws iam put-role-policy`",
                      file=sys.stderr)
            raise
        attempt["status"] = OUTCOMES.get(outcome, outcome)
    finally:
        if not executed:
            cfn.delete_change_set(StackName=stack_id, ChangeSetName=name)
    # read back, whatever the outcome: the same instance, and protection on (turned on if
    # an update — or its rollback — dropped it)
    instance_after = instance_of(cfn, host_stack_id)
    if instance_after != instance_before:
        raise RuntimeError(
            f"The host's instance changed from {instance_before} to {instance_after}: inspect "
            "the stack before anything else"
        )
    state["termination_protection"] = host_state.protect_host(
        cfn, ec2, host_stack_id, instance_after,
    )
    if outcome != "UPDATE_COMPLETE":
        save(args.state, state)
        for line in [*failures(cfn, stack_id, token), *restore_role_policies(iam, kept)]:
            print(f"FAILED: {line}", file=sys.stderr)
        if restart:
            print(f"the update had stopped the host: instance {instance_after} is now "
                  f"{instance_state(ec2, instance_after)!r}", file=sys.stderr)
        if outcome == "UPDATE_ROLLBACK_COMPLETE":
            print(f"{stack['StackName']}: the update FAILED and CloudFormation rolled it back. "
                  f"The stack is what it was before; instance {instance_after} unchanged, "
                  "termination protection on. Nothing is left to undo; the stack takes the "
                  "next `plan` as it is", file=sys.stderr)
        else:
            print(f"{stack['StackName']}: the update ended as {outcome}, which is not a state "
                  "this script continues from. Inspect the stack's events before anything "
                  f"else; instance {instance_after} unchanged, termination protection on",
                  file=sys.stderr)
        return 3
    for entry in kept:
        made = existing_role_policy(iam, entry["role"], entry["name"])
        if made is None or not _same_document(made, entry["document"]):
            raise RuntimeError(
                f"The inline policy {entry['name']} on the role {entry['role']} is not what "
                "it was before the update (its document is in the state file, stack_updates, "
                "replaced_role_policies): compare the two before anything else"
            )
        print(f"the inline policy {entry['name']} on the role {entry['role']} is the "
              "stack's now, word for word what it was")
    if restart:
        # CloudFormation started it again before it called the update complete
        running = instance_state(ec2, instance_after)
        if running != "running":
            raise RuntimeError(
                f"The host {instance_after} is {running!r} after the update that stopped and "
                "started it: inspect the instance before anything else"
            )
        print(f"the host was stopped and started: instance {instance_after} is running. Its "
              "services come up by themselves; check the console's health before going on")
    if args.stack == "state":
        # read back: still protected, and what the host and the back end derive by name
        # is there (inspect_state refuses a state stack without it)
        host_state.enable_stack_protection(cfn, stack_id)
        after = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
        outputs = {o["OutputKey"]: o["OutputValue"] for o in after.get("Outputs") or []}
        boundary = outputs.get(host_state.ROLE_BOUNDARY_OUTPUT)
        if not boundary:
            raise RuntimeError(
                f"{after['StackName']} still has no {host_state.ROLE_BOUNDARY_OUTPUT} output "
                "after the update: inspect the stack before anything else"
            )
        if outputs.get("DataVolumeId") != volume:
            raise RuntimeError(
                f"{after['StackName']} names the data volume {outputs.get('DataVolumeId')!r} "
                f"after the update and named {volume!r} before: inspect the stack before "
                "anything else"
            )
        if isinstance(state.get("host_state"), dict):
            state["host_state"]["role_boundary"] = boundary
        print(f"the roles the host makes are bounded by {boundary.rsplit('/', 1)[-1]}")
    if args.stack == "nlb":
        after = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
        values = {p["ParameterKey"]: p["ParameterValue"] for p in after["Parameters"]}
        access = {"AccessMode": values["AccessMode"]}
        if values["AccessMode"] == "AllowedCidrs":
            access["AllowedCidrs"] = values["AllowedCidrs"]
        state["nlb_access"] = access
        print(f"console NLB access is now {access} (recorded in the state file; put it into "
              "the config's console_access too, for the next host)")
    save(args.state, state)
    print(f"{stack['StackName']}: updated; instance {instance_after} unchanged, "
          "termination protection on")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--stack", choices=tuple(TEMPLATES), required=True)
    parser.add_argument("--set", action="append", default=[], metavar="Key=Value")
    parser.add_argument("--current-template", action="store_true")
    parser.add_argument("--template-file", type=Path, metavar="PATH")
    parser.add_argument("--allow-instance-change", action="store_true")
    parser.add_argument("--allow-replace", action="append", default=[], metavar="LogicalId")
    parser.add_argument("--replace-role-policy", action="append", default=[],
                        metavar="LogicalId")
    parser.add_argument("--owned-network", choices=OWNED_NETWORK_STEPS)
    parser.add_argument("--s3-prefix-list-id", metavar="pl-…")
    args = parser.parse_args(argv)
    try:
        cfg = deploy_cn.read_config(args.config.resolve(), deployed=True)
        session = boto3.Session(profile_name=cfg.get("profile"), region_name=cfg["region"])
        if session.client("sts").get_caller_identity()["Account"] != cfg["account_id"]:
            raise Refused("AWS credential account does not match account_id")
        return run(args, session.client("cloudformation"), session.client("ec2"),
                   session.client("s3"), session.client("iam"))
    except (Refused, ValueError) as refusal:
        print(f"host stack update refused: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
