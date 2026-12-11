#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Put, verify, show or remove the resource policy of an MCP *service runtime*, and say
which form of a user's token it takes.

Why a script: who may invoke a service runtime is decided by an AgentCore resource
policy, and the CloudFormation type for it (``AWS::BedrockAgentCore::ResourcePolicy``) is
not registered in ``aws-cn`` (measured). So the stack creates the runtime and
an operator runs this, with their own credentials, after every deployment that created or
replaced the runtime (docs/cn/interfaces/mcp-service-identity.md, section 4).

    cn_service_runtime_policy.py put    --name launchpad --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_service_runtime_policy.py verify --name launchpad --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_service_runtime_policy.py show   --name launchpad --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_service_runtime_policy.py remove --name launchpad --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_service_runtime_policy.py token-form --form sealed --name launchpad --region cn-northwest-1 \
        --resource-prefix <prefix> --env <env>

Every command names its deployment: ``--resource-prefix`` and ``--env`` have no default,
and a frozen live environment is refused (``platform/guard/frozen-environments.json``). A
``put`` or ``remove`` that reached another deployment would make its service runtime
refuse every call.

``put``     withdraws any earlier verification, then writes the policy on the runtime and
            on its DEFAULT endpoint: Allow for the one configured caller role, for
            ``InvokeAgentRuntime`` only; Deny for everyone else on the invoke actions; Deny
            for everyone, that role included, on running commands in the runtime, on
            WebSocket invocations and on invoking for a user - by name, and by pattern for
            invoke actions AWS may add.
``verify``  checks that both policies are exactly that document, then proves the Deny: it
            invokes the runtime as a principal that is not the caller role and requires a
            refusal that names the explicit deny of the resource policy, several times in a
            row (the Deny takes up to about 40 s to apply). The probe principal must itself
            be allowed to invoke by identity policy (an administrator is): a refusal for
            lack of permission proves nothing and does not count. Only then does it record
            the runtime as verified in the control item. It does not enable anything:
            ``enable-service-identity`` is the next step. ``--check-only`` compares the
            documents and does nothing else (for a periodic run).
``show``    prints what is on the runtime and the endpoint, and the control item: the switch,
            the verified runtime, and the namespaces the runtime serves (its pin) with who set
            them and when. This script does not write the pin: that is the initializer's
            ``set-service-identity-namespaces`` action.
``remove``  withdraws the verification first (the runtime then refuses every tool call),
            then deletes both policies.
``token-form``  writes ``userTokenForm`` of the control item and reads it back. ``--form
            sealed``: from the next call on the runtime takes a user's token only sealed for
            it (``coa_mcp.sealed_token``) and refuses a clear one - the last step of an
            upgrade, once the calling console seals. ``--form either``: it verifies a
            clear token as well, as every release before 1.0.11 did - the step BEFORE the
            calling console is taken back to such a release. The runtime reads the item
            at every call: nothing is deployed, nothing restarts. ``--check-only`` writes
            nothing and fails unless the item says exactly ``--form``.

The runtime, the caller role and the principal are read from the SSM parameters the MCP
stack writes (``/<resource prefix>/mcp/service/<name>/…``), never from the command line, so the
role that is allowed is the one in the deployment's configuration. The script refuses any
ARN that is not a service runtime of that name: it cannot touch the serve runtime, the
existing MCP runtime or another product's runtime.

No secret is read, written or printed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from deploy_target import target_refusal  # noqa: E402

# The one thing the caller may do: send a request to the MCP server in the runtime.
ALLOWED_ACTION = "bedrock-agentcore:InvokeAgentRuntime"
# What nobody may do on a service runtime, the caller included. The two Command actions
# run a command or a shell inside the runtime's container - with the runtime role's
# credentials, past the namespace pin, the option allow-list and the limits. ForUser
# invokes on behalf of a user id the caller names; a service runtime has no users.
#
# WHERE THIS LIST COMES FROM: the Service Authorization Reference for Amazon Bedrock
# AgentCore, the actions whose resource types are `runtime` and `runtime-endpoint` and whose
# name starts with InvokeAgentRuntime - read: InvokeAgentRuntime, ...ForUser,
# ...Command, ...CommandShell, ...WithWebSocketStream, ...WithWebSocketStreamForUser.
# It must be read again whenever AWS adds an action: one that is missing here is open to
# every role of the account with a wildcard permission. PATTERN_DENY below is the net
# under this list, not a replacement for keeping it current.
FORBIDDEN_ACTIONS = (
    "bedrock-agentcore:InvokeAgentRuntimeForUser",
    "bedrock-agentcore:InvokeAgentRuntimeCommand",
    "bedrock-agentcore:InvokeAgentRuntimeCommandShell",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStream",
    "bedrock-agentcore:InvokeAgentRuntimeWithWebSocketStreamForUser",
)
# Anything that starts with InvokeAgentRuntime and is longer: `?` is exactly one character,
# so the plain invoke itself does not match. Denied for everyone, so an invoke action AWS
# adds later is closed on this runtime before anyone has read about it.
PATTERN_DENY = "bedrock-agentcore:InvokeAgentRuntime?*"
INVOKE_ACTIONS = (ALLOWED_ACTION, *FORBIDDEN_ACTIONS)
ENDPOINT_SUFFIX = "/runtime-endpoint/DEFAULT"
_NAME = re.compile(r"[a-z][a-z0-9]{1,15}")
_ROLE_ARN = re.compile(r"arn:[a-z-]+:iam::\d{12}:role/(?:[\w+=,.@-]+/)*[\w+=,.@-]+")
_ASSUMED_ROLE = re.compile(r"arn:([a-z-]+):sts::(\d{12}):assumed-role/([\w+=,.@-]+)/.+")
_DENIED = "AccessDeniedException"
_EXPLICIT_DENY = "with an explicit deny in a resource-based policy"
# One JSON-RPC request that needs no tool, no token and no namespace.
_PROBE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()


class PolicyError(Exception):
    """The operation was not carried out or the verification did not pass; the message says why."""


@dataclass(frozen=True)
class Target:
    """One service identity's runtime as the stack recorded it."""

    name: str
    runtime_arn: str
    caller_role_arn: str
    principal: str
    table: str
    pattern_deny: bool = True

    def document(self, resource_arn: str) -> dict[str, Any]:
        """The policy this target's ``resource_arn`` must carry."""
        return policy_document(resource_arn, self.caller_role_arn, pattern_deny=self.pattern_deny)

    @property
    def resources(self) -> tuple[str, str]:
        """The two ARNs that carry the policy: the runtime and its DEFAULT endpoint."""
        return (self.runtime_arn, f"{self.runtime_arn}{ENDPOINT_SUFFIX}")


def policy_document(resource_arn: str, caller_role_arn: str, *, pattern_deny: bool = True) -> dict[str, Any]:
    """The policy of a service runtime: three statements, and a fourth unless ``pattern_deny`` is off.

    1. Allow: the one caller role, ``InvokeAgentRuntime`` and nothing else. Within one
       account an Allow in a resource policy is enough by itself, so every action listed
       here is a permission handed to the caller.
    2. Deny for everyone but that role, on all four invoke actions: this is what closes
       the runtime to an identity policy with ``bedrock-agentcore:*`` elsewhere in the
       account.
    3. Deny for everyone, the caller role and administrators included, on every invoke
       action that is not a plain invoke: nobody runs a command or a shell in this
       runtime, opens a WebSocket invocation or invokes for a user, whatever their own
       permissions are.
    4. The same Deny by pattern (``InvokeAgentRuntime?*``), for invoke actions that do not
       exist yet. Left out with ``pattern_deny=False``, for a region whose service refuses
       a wildcard in a resource policy's action.

    Only invoke actions are denied, so updating and deleting the runtime, and replacing
    this policy, stay with whoever deploys.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowTheServiceCaller",
                "Effect": "Allow",
                "Principal": {"AWS": caller_role_arn},
                "Action": ALLOWED_ACTION,
                "Resource": resource_arn,
            },
            {
                "Sid": "DenyEveryoneElse",
                "Effect": "Deny",
                "Principal": "*",
                "Action": list(INVOKE_ACTIONS),
                "Resource": resource_arn,
                "Condition": {"ArnNotEquals": {"aws:PrincipalArn": caller_role_arn}},
            },
            {
                "Sid": "DenyCommandsAndUserInvokeForEveryone",
                "Effect": "Deny",
                "Principal": "*",
                "Action": list(FORBIDDEN_ACTIONS),
                "Resource": resource_arn,
            },
            *(
                [
                    {
                        "Sid": "DenyAnyOtherInvokeActionForEveryone",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": PATTERN_DENY,
                        "Resource": resource_arn,
                    }
                ]
                if pattern_deny
                else []
            ),
        ],
    }


def resolve_target(ssm: Any, *, name: str, resource_prefix: str, env: str, pattern_deny: bool = True) -> Target:
    """Read the target from the stack's SSM parameters and refuse anything that is not a service runtime."""
    if not _NAME.fullmatch(name):
        raise PolicyError("--name must be 2 to 16 characters: a lower-case letter, then a-z or 0-9")
    # The MCP stack writes under /<resource prefix> and nowhere else (infra/lib/context.ts).
    base = f"/{resource_prefix}/mcp/service/{name}"
    values: dict[str, str] = {}
    for key in ("runtime-arn", "caller-role-arn", "principal"):
        try:
            values[key] = str(ssm.get_parameter(Name=f"{base}/{key}")["Parameter"]["Value"]).strip()
        except Exception as exc:  # the parameter is missing or unreadable: nothing to work on
            raise PolicyError(
                f"cannot read {base}/{key} ({type(exc).__name__}): is a service runtime deployed for {name!r}?"
            ) from exc
    runtime_name = f"{resource_prefix}_{env}_mcp_svc_{name}".replace("-", "_")
    expected = re.compile(
        rf"arn:[a-z-]+:bedrock-agentcore:[a-z0-9-]+:\d{{12}}:runtime/{re.escape(runtime_name)}-[A-Za-z0-9]+"
    )
    if not expected.fullmatch(values["runtime-arn"]):
        raise PolicyError(f"{base}/runtime-arn does not name the service runtime {runtime_name}: refusing to touch it")
    if not _ROLE_ARN.fullmatch(values["caller-role-arn"]):
        raise PolicyError(f"{base}/caller-role-arn is not one IAM role ARN: refusing")
    if not values["principal"]:
        raise PolicyError(f"{base}/principal is empty")
    return Target(
        name=name,
        runtime_arn=values["runtime-arn"],
        caller_role_arn=values["caller-role-arn"],
        principal=values["principal"],
        table=f"{resource_prefix}-{env}-mcp-service-calls",
        pattern_deny=pattern_deny,
    )


def _control_key(target: Target) -> dict[str, Any]:
    return {"pk": {"S": f"SERVICE#{target.principal}"}, "sk": {"S": "CONTROL"}}


def _withdraw_verification(target: Target, dynamodb: Any, *, disable: bool) -> None:
    arguments: dict[str, Any] = {
        "TableName": target.table,
        "Key": _control_key(target),
        "UpdateExpression": "REMOVE #arn, #role, #at",
        "ExpressionAttributeNames": {
            "#arn": "verifiedRuntimeArn",
            "#role": "verifiedCallerRoleArn",
            "#at": "verifiedAt",
        },
    }
    if disable:
        arguments["UpdateExpression"] += " SET #enabled = :false"
        arguments["ExpressionAttributeNames"]["#enabled"] = "enabled"
        arguments["ExpressionAttributeValues"] = {":false": {"BOOL": False}}
    dynamodb.update_item(**arguments)


def put(target: Target, control: Any, dynamodb: Any, say: Callable[[str], None]) -> None:
    """Withdraw any earlier verification, then write the policy on the runtime and on the endpoint.

    What serves must be what was verified: a policy that is written again — for a new
    caller role, say — has not been verified, so the runtime refuses until `verify` passes.
    """
    _withdraw_verification(target, dynamodb, disable=False)
    say("earlier verification withdrawn: the runtime refuses every tool call until `verify` has passed")
    for resource in target.resources:
        control.put_resource_policy(resourceArn=resource, policy=json.dumps(target.document(resource)))
        say(f"policy put on {resource}")
    say(f"allowed role: {target.caller_role_arn}")
    say("wait at least one minute, then run `verify`. Nothing is enabled yet.")


def _current_policy(control: Any, resource: str) -> dict[str, Any] | None:
    try:
        raw = control.get_resource_policy(resourceArn=resource).get("policy")
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            return None
        raise PolicyError(f"cannot read the policy of {resource}: {code or type(exc).__name__}") from exc
    if not raw:
        return None
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else None


def role_arn_of(caller_arn: str) -> str:
    """The IAM role ARN behind a caller identity (a session ARN is turned into its role's ARN, without a path)."""
    match = _ASSUMED_ROLE.fullmatch(caller_arn)
    return f"arn:{match[1]}:iam::{match[2]}:role/{match[3]}" if match else caller_arn


def _is_denied(runtime: Any, runtime_arn: str) -> tuple[bool, str]:
    """Invoke once as the given client's principal. ``(True, …)`` only when the resource policy's Deny refused it.

    A principal without its own permission to invoke gets the same error code from an
    implicit deny, with no resource policy involved; that proves nothing about the Deny.
    The service says which it was (measured in cn-northwest-1): the message of
    a refusal by the policy ends "with an explicit deny in a resource-based policy".
    """
    try:
        runtime.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            qualifier="DEFAULT",
            # AgentCore wants at least 33 characters; a fresh one per probe.
            runtimeSessionId=f"coa-policy-deny-test-{uuid.uuid4().hex}",
            payload=_PROBE,
            contentType="application/json",
            accept="application/json, text/event-stream",
        )
    except Exception as exc:
        error = getattr(exc, "response", {}).get("Error", {})
        code = str(error.get("Code", ""))
        if code != _DENIED:
            return (False, code or type(exc).__name__)
        if _EXPLICIT_DENY not in str(error.get("Message", "")):
            return (
                False,
                "refused, but not by the resource policy: the probe principal lacks its own permission - "
                "use a principal that is allowed by identity policy",
            )
        return (True, "refused by the resource policy's explicit deny")
    return (False, "served")


def check_documents(target: Target, control: Any, say: Callable[[str], None]) -> None:
    """Both policies are exactly the expected document, or :class:`PolicyError`. Reads only."""
    for resource in target.resources:
        current = _current_policy(control, resource)
        if current is None:
            raise PolicyError(f"no policy on {resource}: run `put` first")
        if current != target.document(resource):
            raise PolicyError(
                f"the policy on {resource} is not the expected document for {target.caller_role_arn}: "
                "run `show`, then `put`"
            )
        say(f"policy on {resource}: as expected")


def verify(  # noqa: PLR0913 - the collaborators of one operator action
    target: Target,
    control: Any,
    dynamodb: Any,
    probes: dict[str, Any],
    say: Callable[[str], None],
    *,
    consecutive: int = 3,
    interval_s: float = 10.0,
    timeout_s: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], float] = time.time,
) -> None:
    """Check both policy documents, prove the Deny with every probe principal, then record the verification.

    ``probes`` maps a principal's role ARN to a data-plane client acting as it. None of
    them may be the allowed role, and there must be at least one.
    """
    check_documents(target, control, say)
    if not probes:
        raise PolicyError("no principal to prove the Deny with")
    for arn in probes:
        if role_arn_of(arn).rsplit("/", 1)[-1] == target.caller_role_arn.rsplit("/", 1)[-1]:
            raise PolicyError(
                f"{arn} is the allowed role itself: the Deny must be proved with a different principal "
                "(use other credentials, or --deny-test-role-arn)"
            )
    for arn, runtime in probes.items():
        deadline = clock() + timeout_s
        streak = 0
        last = ""
        while streak < consecutive:
            denied, last = _is_denied(runtime, target.runtime_arn)
            streak = streak + 1 if denied else 0
            say(f"invoke as {arn}: {last}")
            if streak >= consecutive:
                break
            if clock() >= deadline:
                raise PolicyError(
                    f"{arn} was not refused {consecutive} times in a row within {int(timeout_s)} s "
                    f"(last result: {last}). The runtime is NOT verified; do not enable it."
                )
            sleep(interval_s)
        say(f"{arn} is refused ({consecutive} times in a row)")

    dynamodb.update_item(
        TableName=target.table,
        Key=_control_key(target),
        UpdateExpression="SET #arn = :arn, #role = :role, #at = :at",
        ExpressionAttributeNames={
            "#arn": "verifiedRuntimeArn",
            "#role": "verifiedCallerRoleArn",
            "#at": "verifiedAt",
        },
        ExpressionAttributeValues={
            ":arn": {"S": target.runtime_arn},
            ":role": {"S": target.caller_role_arn},
            ":at": {"N": str(int(now()))},
        },
    )
    say(f"verified: {target.runtime_arn}")
    say(
        "next: invoke the initializer with "
        f'{{"action":"enable-service-identity","name":"{target.name}"}}'
        " - the runtime refuses every tool call until then."
    )


def show(target: Target, control: Any, dynamodb: Any, say: Callable[[str], None]) -> None:
    """Print the policies and the control item (which holds no secret)."""
    say(f"runtime: {target.runtime_arn}")
    say(f"configured caller role: {target.caller_role_arn}")
    for resource in target.resources:
        current = _current_policy(control, resource)
        state = (
            "none"
            if current is None
            else "as expected"
            if current == target.document(resource)
            else "DIFFERENT from the expected document"
        )
        say(f"policy on {resource}: {state}")
        if current is not None:
            say(json.dumps(current, indent=2, sort_keys=True))
    item = dynamodb.get_item(TableName=target.table, Key=_control_key(target), ConsistentRead=True).get("Item")
    if item is None:
        say("control item: none (the runtime refuses every tool call)")
        return
    verified = (item.get("verifiedRuntimeArn") or {}).get("S")
    say(f"control item: enabled={item.get('enabled', {}).get('BOOL')} verifiedRuntimeArn={verified}")
    if verified != target.runtime_arn:
        say("the verified runtime is not the deployed one: the runtime refuses every tool call until `verify` passes")
    say(f"user token form: {_token_form_text(item)}")
    pin = item.get("namespaces")
    if pin is None:
        say(
            "namespaces: none (the runtime refuses every tool call until the initializer's "
            "set-service-identity-namespaces action has set them)"
        )
        return
    listed = pin.get("SS") if isinstance(pin, dict) and set(pin) == {"SS"} else None
    if not isinstance(listed, list) or not listed:
        say("namespaces: NOT a set of namespace ids (the runtime refuses every tool call); the attribute was edited")
        return
    set_at = (item.get("namespacesSetAt") or {}).get("N")
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(set_at))) if set_at and set_at.isdigit() else "unknown"
    say(f"namespaces: {', '.join(sorted(str(entry) for entry in listed))}")
    say(f"namespaces set at {when} by {(item.get('namespacesSetBy') or {}).get('S') or 'unknown'} (as stated)")


def remove(target: Target, control: Any, dynamodb: Any, say: Callable[[str], None]) -> None:
    """Withdraw the verification, then delete both policies."""
    _withdraw_verification(target, dynamodb, disable=True)
    say("verification withdrawn and identity disabled: the runtime refuses every tool call")
    for resource in reversed(target.resources):
        try:
            control.delete_resource_policy(resourceArn=resource)
            say(f"policy deleted from {resource}")
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code != "ResourceNotFoundException":
                raise PolicyError(f"cannot delete the policy of {resource}: {code or type(exc).__name__}") from exc
            say(f"no policy on {resource}")


# ``userTokenForm`` of the control item (coa_mcp.service_mode): the runtime verifies a clear
# token only when the attribute is absent or is exactly this word; anything else is sealed only.
TOKEN_FORM_ATTRIBUTE = "userTokenForm"
TOKEN_FORM_AT_ATTRIBUTE = "userTokenFormSetAt"
TOKEN_FORMS = ("sealed", "either")


def _token_form_text(item: dict[str, Any]) -> str:
    """What the runtime makes of the item's ``userTokenForm``, in words."""
    if TOKEN_FORM_ATTRIBUTE not in item:
        return "not set: a clear user token is still verified (as before 1.0.11), a sealed one is opened"
    value = item[TOKEN_FORM_ATTRIBUTE]
    if value == {"S": "either"}:
        return "either: a clear user token is still verified, a sealed one is opened"
    if value == {"S": "sealed"}:
        return "sealed: only a user token sealed for this runtime is taken"
    return "NOT one of the two words (the attribute was edited): the runtime reads it as sealed only"


def token_form(target: Target, dynamodb: Any, say: Callable[[str], None], *, form: str, check_only: bool) -> None:
    """Write which form of a user's token the runtime takes, and read it back; or only compare."""
    if form not in TOKEN_FORMS:
        raise PolicyError(f"--form must be one of: {', '.join(TOKEN_FORMS)}")

    def read() -> dict[str, Any]:
        item = dynamodb.get_item(TableName=target.table, Key=_control_key(target), ConsistentRead=True).get("Item")
        if item is None:
            raise PolicyError(
                "the service identity has no control item (the runtime refuses every tool call): "
                "verify and enable it first"
            )
        return dict(item)

    before = read()
    say(f"user token form before: {_token_form_text(before)}")
    wanted = {"S": form}
    if check_only:
        if before.get(TOKEN_FORM_ATTRIBUTE) != wanted:
            raise PolicyError(f"the control item does not say userTokenForm = {form}")
        say(f"check only: the control item says userTokenForm = {form}; nothing was written")
        return
    if before.get(TOKEN_FORM_ATTRIBUTE) != wanted:
        dynamodb.update_item(
            TableName=target.table,
            Key=_control_key(target),
            # the item, and nothing but these two attributes of it: the switch, the
            # verification, the pin and the limits stay as they are
            ConditionExpression="attribute_exists(#pk)",
            UpdateExpression="SET #form = :form, #at = :at",
            ExpressionAttributeNames={"#pk": "pk", "#form": TOKEN_FORM_ATTRIBUTE, "#at": TOKEN_FORM_AT_ATTRIBUTE},
            ExpressionAttributeValues={":form": wanted, ":at": {"N": str(int(time.time()))}},
        )
    after = read()
    if after.get(TOKEN_FORM_ATTRIBUTE) != wanted:
        raise PolicyError(f"userTokenForm was written but the control item does not read back as {form}")
    say(f"user token form now: {_token_form_text(after)}")
    if form == "sealed":
        say(
            "from the next call on, a call whose user token is not sealed for this runtime is refused "
            "(user_token_not_sealed): the calling console must be sealing."
        )
    else:
        say("a clear user token is verified again: where AgentCore records requests, it records that token.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("put", "verify", "show", "remove", "token-form"))
    parser.add_argument(
        "--form", choices=TOKEN_FORMS, help="token-form: which form of a user's token the runtime takes"
    )
    parser.add_argument("--name", required=True, help="the service identity's name")
    parser.add_argument("--region", required=True)
    parser.add_argument("--resource-prefix", help="the deployment's resource prefix (required, no default)")
    parser.add_argument("--env", help="the deployment's environment name (required, no default)")
    parser.add_argument(
        "--deny-test-role-arn",
        help="verify: also prove the Deny as this role (assumed with the current credentials). "
        "Required when the current credentials are the allowed role.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="verify: only compare both policies with the expected document; no probe, nothing written. "
        "For a periodic run: exit status 1 means a policy is missing or was changed.",
    )
    parser.add_argument(
        "--without-pattern-deny",
        action="store_true",
        help="leave out the fourth statement (Deny on InvokeAgentRuntime?*). Only if the service refuses the "
        "pattern at `put`; then give it to `verify` and `show` as well, or they report the policy as different.",
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="verify: seconds to wait for the Deny to apply")
    return parser


def main(argv: list[str] | None = None, *, session_factory: Callable[..., Any] | None = None) -> int:
    """Run one command. Returns 0 on success, 1 when refused or not verified, 2 when no deployment may be acted on."""
    args = _parser().parse_args(argv)
    say: Callable[[str], None] = print
    refusal = target_refusal(args.resource_prefix, args.env)
    if refusal:
        print(f"cn_service_runtime_policy: refusing to run: {refusal}.", file=sys.stderr)
        return 2
    if session_factory is None:
        import boto3  # noqa: PLC0415 - only the command line needs it; the tests pass fakes

        session_factory = boto3.Session
    try:
        session = session_factory(region_name=args.region)
        target = resolve_target(
            session.client("ssm"),
            name=args.name,
            resource_prefix=args.resource_prefix,
            env=args.env,
            pattern_deny=not args.without_pattern_deny,
        )
        control = session.client("bedrock-agentcore-control")
        if args.command == "put":
            put(target, control, session.client("dynamodb"), say)
        elif args.command == "verify" and args.check_only:
            check_documents(target, control, say)
            say("check only: documents as expected; no probe was sent and nothing was recorded")
        elif args.command == "show":
            show(target, control, session.client("dynamodb"), say)
        elif args.command == "remove":
            remove(target, control, session.client("dynamodb"), say)
        elif args.command == "token-form":
            if args.form is None:
                raise PolicyError("token-form needs --form sealed or --form either")
            token_form(target, session.client("dynamodb"), say, form=args.form, check_only=args.check_only)
        else:
            sts = session.client("sts")
            probes: dict[str, Any] = {}
            own = str(sts.get_caller_identity()["Arn"])
            own_is_allowed = role_arn_of(own).rsplit("/", 1)[-1] == target.caller_role_arn.rsplit("/", 1)[-1]
            if not own_is_allowed:
                probes[own] = session.client("bedrock-agentcore")
            if args.deny_test_role_arn:
                credentials = sts.assume_role(
                    RoleArn=args.deny_test_role_arn, RoleSessionName="coa-service-runtime-deny-test"
                )["Credentials"]
                probes[args.deny_test_role_arn] = session_factory(
                    region_name=args.region,
                    aws_access_key_id=credentials["AccessKeyId"],
                    aws_secret_access_key=credentials["SecretAccessKey"],
                    aws_session_token=credentials["SessionToken"],
                ).client("bedrock-agentcore")
            if not probes:
                raise PolicyError(
                    "the current credentials are the allowed role: give --deny-test-role-arn, "
                    "a role other than the allowed one, to prove the Deny with"
                )
            verify(
                target,
                control,
                session.client("dynamodb"),
                probes,
                say,
                timeout_s=args.timeout,
                sleep=time.sleep,
                clock=time.monotonic,
            )
    except PolicyError as exc:
        print(f"cn_service_runtime_policy: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
