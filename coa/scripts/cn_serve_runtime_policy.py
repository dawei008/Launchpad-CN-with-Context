#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Put, verify, show or remove the resource policy of the *serve runtime* (the Context Manager).

Why: inbound to the serve runtime is IAM, and without a resource policy every role of the
account whose identity policy allows ``bedrock-agentcore:InvokeAgentRuntime`` on it - or on
every runtime - can send it a request. What stands between such a role and a person's data
is then only that it holds no token of that person. This policy takes the role away
instead: the runtime admits the roles the deployment itself gave the invocation to, and
refuses everybody else, whatever their identity policy says
(docs/cn/interfaces/serve-runtime-callers.md).

Why a script: the CloudFormation type for a runtime's resource policy is not registered in
``aws-cn`` (as for a service runtime, ``cn_service_runtime_policy.py``). The stacks create
the runtime and record its callers; an operator runs this, with their own credentials,
after every deployment that created or replaced the runtime or changed who calls it.

    cn_serve_runtime_policy.py put    --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_serve_runtime_policy.py verify --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_serve_runtime_policy.py show   --region cn-northwest-1 --resource-prefix <prefix> --env <env>
    cn_serve_runtime_policy.py remove --region cn-northwest-1 --resource-prefix <prefix> --env <env>

Every command names its deployment: ``--resource-prefix`` and ``--env`` have no default,
and a frozen live environment is refused (``platform/guard/frozen-environments.json``).

Who is admitted is read from the SSM parameters the stacks write, never from the command
line: ``/<prefix>/<env>/serve/callers/entry`` (the entry's task role), ``…/data-layer`` (the
data-layer API function's role), ``…/mcp`` (the MCP runtime's role) and, where a service
identity is configured, ``…/mcp-service`` (every service runtime's role). The first three
must be there - a policy that leaves a caller out makes that caller's every query fail, so
a deployment that has not recorded all of them (one of an earlier release) gets no policy
from this script. The fourth is written by the same stack as the third: where it is
missing, the deployment has no service runtime. The runtime is read from
``/<prefix>/serve/runtime-arn`` and must be this deployment's serve runtime by name.

``put``     writes the policy on the runtime and on its DEFAULT endpoint: Allow for the
            recorded roles, for ``InvokeAgentRuntime`` only (each already has it by
            identity policy: nothing is handed out); Deny for everyone else on the invoke
            actions; Deny for everyone, those roles included, on running commands in the
            runtime, on WebSocket invocations and on invoking for a user - by name, and
            by pattern for invoke actions AWS may add.
``verify``  checks that both policies are that document for the roles recorded NOW, as
            IAM reads it (lists in any order; a caller a later deployment added is found,
            and every difference is named), then proves the Deny: it
            invokes the runtime as a principal that is not a recorded caller and requires
            a refusal that names the explicit deny of the resource policy, several times
            in a row. The probe principal must itself be allowed to invoke by identity
            policy (an administrator is). It proves that others are refused; that the
            recorded callers still reach the runtime is what the deployment's smoke
            tests show, and they must be run after it. ``--check-only`` compares the
            documents and does nothing else (for a periodic run).
``show``    prints the recorded callers and what is on the runtime and the endpoint.
``remove``  deletes both policies: the runtime is as open as before 1.0.11.

Nothing of the runtime's behaviour changes for its callers, and nothing is restarted. No
secret is read, written or printed.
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import cn_service_runtime_policy as service  # noqa: E402 - the invoke actions and what a refusal by policy says
from deploy_target import target_refusal  # noqa: E402

PolicyError = service.PolicyError
#: The groups of callers the stacks record (infra/lib/utils/serve-callers.ts). All required.
CALLER_GROUPS = ("entry", "data-layer", "mcp")
#: Recorded only where a service identity is configured, by the stack that records ``mcp``:
#: missing means there is no service runtime. Unreadable for any other reason is a refusal.
OPTIONAL_CALLER_GROUPS = ("mcp-service",)
_NOT_FOUND = "ParameterNotFound"
#: More recorded roles than this is not a deployment this script knows: refuse, do not guess.
MAX_CALLERS = 20
_ROLE_ARN = re.compile(r"arn:([a-z-]+):iam::(\d{12}):role/(?:[\w+=,.@-]+/)*[\w+=,.@-]+")
_RUNTIME_ARN = re.compile(r"arn:([a-z-]+):bedrock-agentcore:[a-z0-9-]+:(\d{12}):runtime/([A-Za-z0-9_]+)-[A-Za-z0-9]+")


@dataclass(frozen=True)
class Target:
    """The serve runtime of one deployment and the roles its stacks let invoke it."""

    runtime_arn: str
    #: role ARN -> the group that recorded it; sorted by ARN
    callers: tuple[tuple[str, str], ...]
    pattern_deny: bool = True

    @property
    def caller_arns(self) -> list[str]:
        return [arn for arn, _group in self.callers]

    def document(self, resource_arn: str) -> dict[str, Any]:
        """The policy this target's ``resource_arn`` must carry."""
        return policy_document(resource_arn, self.caller_arns, pattern_deny=self.pattern_deny)

    @property
    def resources(self) -> tuple[str, str]:
        """The two ARNs that carry the policy: the runtime and its DEFAULT endpoint."""
        return (self.runtime_arn, f"{self.runtime_arn}{service.ENDPOINT_SUFFIX}")


def policy_document(resource_arn: str, caller_role_arns: list[str], *, pattern_deny: bool = True) -> dict[str, Any]:
    """The policy of the serve runtime: the service runtime's four statements, for several callers.

    1. Allow: the recorded caller roles, ``InvokeAgentRuntime`` and nothing else. Each of
       them holds that permission by identity policy already (the stack that recorded it
       granted it), so this statement hands out nothing; it is here because it is the
       shape the service was measured to accept.
    2. Deny for everyone who is none of those roles, on all invoke actions: this is what
       closes the runtime to an identity policy with ``bedrock-agentcore:*`` or with
       ``runtime/*`` elsewhere in the account. (A negated condition with several values is
       true only when the principal matches none of them.)
    3. Deny for everyone, the callers and administrators included, on every invoke action
       that is not a plain invoke: no caller of this runtime uses one.
    4. The same Deny by pattern (``InvokeAgentRuntime?*``), for invoke actions that do not
       exist yet. Left out with ``pattern_deny=False``.

    Only invoke actions are denied: updating and deleting the runtime, and replacing this
    policy, stay with whoever deploys.
    """
    if not caller_role_arns:
        raise PolicyError("no caller role: a policy without one would refuse every query")
    callers = sorted(set(caller_role_arns))
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowTheRecordedCallers",
                "Effect": "Allow",
                "Principal": {"AWS": callers},
                "Action": service.ALLOWED_ACTION,
                "Resource": resource_arn,
            },
            {
                "Sid": "DenyEveryoneElse",
                "Effect": "Deny",
                "Principal": "*",
                "Action": list(service.INVOKE_ACTIONS),
                "Resource": resource_arn,
                "Condition": {"ArnNotEquals": {"aws:PrincipalArn": callers}},
            },
            {
                "Sid": "DenyCommandsAndUserInvokeForEveryone",
                "Effect": "Deny",
                "Principal": "*",
                "Action": list(service.FORBIDDEN_ACTIONS),
                "Resource": resource_arn,
            },
            *(
                [
                    {
                        "Sid": "DenyAnyOtherInvokeActionForEveryone",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": service.PATTERN_DENY,
                        "Resource": resource_arn,
                    }
                ]
                if pattern_deny
                else []
            ),
        ],
    }


#: The members of a statement whose list IAM reads as a set; a single value is the same as a list of one.
_UNORDERED = ("Action", "NotAction", "Resource", "NotResource")


def _as_set(value: Any) -> frozenset[str]:
    # anything but a string (a malformed document) is kept by its JSON text, apart from every string
    items = value if isinstance(value, list) else [value]
    return frozenset(
        item if isinstance(item, str) else f"(not a string) {json.dumps(item, sort_keys=True)}" for item in items
    )


def _statement_form(statement: Any) -> dict[str, Any]:
    """One statement as IAM reads it: the lists of principals, actions, resources and condition values as sets.

    Nothing else is loosened: ``Effect``, ``Sid``, the principal types, the condition operators
    and keys, and every value are compared exactly; ``Principal: "*"`` stays a string.
    """
    if not isinstance(statement, dict):
        return {"(not a statement)": statement}
    form: dict[str, Any] = {}
    for key, value in statement.items():
        if key in _UNORDERED:
            form[key] = _as_set(value)
        elif key in ("Principal", "NotPrincipal") and isinstance(value, dict):
            form[key] = {kind: _as_set(names) for kind, names in value.items()}
        elif key == "Condition" and isinstance(value, dict):
            form[key] = {
                operator: {name: _as_set(values) for name, values in keys.items()} if isinstance(keys, dict) else keys
                for operator, keys in value.items()
            }
        else:
            form[key] = value
    return form


def _named(names: frozenset[str]) -> str:
    return ", ".join(sorted(names))


def _member_differences(where: str, found: Any, wanted: Any) -> list[str]:
    """What differs in one member of a statement, by name: which values are extra and which are missing."""
    if isinstance(found, frozenset) and isinstance(wanted, frozenset):
        said = [f"{where}: extra {_named(found - wanted)}"] if found - wanted else []
        return said + ([f"{where}: missing {_named(wanted - found)}"] if wanted - found else [])
    if isinstance(found, dict) and isinstance(wanted, dict):
        said = []
        for key in sorted(set(found) | set(wanted), key=str):
            if key not in found:
                said.append(f"{where}.{key}: missing")
            elif key not in wanted:
                said.append(f"{where}.{key}: extra")
            else:
                said += _member_differences(f"{where}.{key}", found[key], wanted[key])
        return said
    return [] if found == wanted else [f"{where}: {json.dumps(_plain(found))} instead of {json.dumps(_plain(wanted))}"]


def _plain(value: Any) -> Any:
    if isinstance(value, frozenset):
        return sorted(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def document_differences(found: Any, wanted: dict[str, Any]) -> list[str]:
    """How the policy read back differs from ``wanted``, as IAM reads both; empty when they are the same.

    The service may return the lists of a statement in another order (it does, for the
    principals, and differently on the runtime and on its endpoint) and a list of one as a
    single value: that is no difference. Statements are paired by ``Sid``: every statement of
    this script has one, unique, and IAM does not read their order either. A statement
    without a ``Sid``, or with one that is not unique, is a difference of its own.
    """
    if not isinstance(found, dict):
        return ["not a policy document"]
    said = [
        f"{key}: {json.dumps(found.get(key))} instead of {json.dumps(wanted.get(key))}"
        for key in sorted(set(found) | set(wanted))
        if key != "Statement" and found.get(key) != wanted.get(key)
    ]
    statements = found.get("Statement")
    statements = statements if isinstance(statements, list) else [statements]
    by_sid: dict[str, dict[str, Any]] = {}
    for index, statement in enumerate(statements):
        sid = statement.get("Sid") if isinstance(statement, dict) else None
        if not isinstance(sid, str) or sid in by_sid:
            said.append(f"statement {index + 1}: {'no Sid' if not isinstance(sid, str) else f'a second {sid}'}")
            continue
        by_sid[sid] = _statement_form(statement)
    expected = {statement["Sid"]: _statement_form(statement) for statement in wanted["Statement"]}
    for sid in [sid for sid in by_sid if sid not in expected]:
        said.append(f"statement {sid}: extra")
    for sid, statement in expected.items():
        if sid not in by_sid:
            said.append(f"statement {sid}: missing")
        else:
            said += _member_differences(f"{sid}", by_sid[sid], statement)
    return said


def _parameter(ssm: Any, name: str, what: str) -> str:
    try:
        return str(ssm.get_parameter(Name=name)["Parameter"]["Value"]).strip()
    except Exception as exc:  # missing or unreadable: nothing to work on
        raise PolicyError(f"cannot read {name} ({type(exc).__name__}): {what}") from exc


def resolve_target(ssm: Any, *, resource_prefix: str, env: str, pattern_deny: bool = True) -> Target:
    """Read the runtime and its callers from the stacks' parameters; refuse anything that is not this deployment's."""
    runtime_parameter = f"/{resource_prefix}/serve/runtime-arn"
    runtime_arn = _parameter(ssm, runtime_parameter, "is the serve stack deployed?")
    # infra/lib/stacks/services/serve-stack.ts: <prefix>-<env>-context-manager, with underscores.
    runtime_name = f"{resource_prefix}_{env}_context_manager".replace("-", "_")
    match = _RUNTIME_ARN.fullmatch(runtime_arn)
    if not match or match[3] != runtime_name:
        raise PolicyError(
            f"{runtime_parameter} does not name the serve runtime {runtime_name}: refusing to touch it "
            "(the parameter is shared by the environments of one prefix: was another one deployed last?)"
        )
    partition, account = match[1], match[2]
    callers: dict[str, str] = {}
    for group in (*CALLER_GROUPS, *OPTIONAL_CALLER_GROUPS):
        name = f"/{resource_prefix}/{env}/serve/callers/{group}"
        try:
            value = _parameter(
                ssm,
                name,
                "the callers of the serve runtime are recorded from 1.0.11 on - deploy that release's stacks "
                "first; no policy is written without all of them",
            )
        except PolicyError as refused:
            cause = getattr(refused.__cause__, "response", {}).get("Error", {}).get("Code", "")
            if group in OPTIONAL_CALLER_GROUPS and cause == _NOT_FOUND:
                continue  # no service identity is configured: no service runtime calls serve
            raise
        listed = [entry.strip() for entry in value.split(",")]
        if not value or not all(listed):
            raise PolicyError(f"{name} is empty or has an empty entry: refusing")
        for arn in listed:
            found = _ROLE_ARN.fullmatch(arn)
            if not found:
                raise PolicyError(f"{name} holds something that is not one IAM role ARN: refusing")
            if (found[1], found[2]) != (partition, account):
                raise PolicyError(f"{name} names a role of another account or partition than the runtime's: refusing")
            callers.setdefault(arn, group)
    if len(callers) > MAX_CALLERS:
        raise PolicyError(f"{len(callers)} caller roles are recorded, more than {MAX_CALLERS}: refusing")
    return Target(runtime_arn=runtime_arn, callers=tuple(sorted(callers.items())), pattern_deny=pattern_deny)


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


def _is_denied(runtime: Any, runtime_arn: str) -> tuple[bool, str]:
    """Invoke once as the given client's principal. ``(True, …)`` only when the resource policy's Deny refused it.

    A principal without its own permission to invoke gets the same error code from an
    implicit deny, which proves nothing about the policy; the service's message tells the
    two apart (as for a service runtime). The request is refused before it reaches the
    runtime; should it be served, it is one that names no tool and carries no token.
    """
    try:
        runtime.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            qualifier="DEFAULT",
            # AgentCore wants at least 33 characters; a fresh one per probe.
            runtimeSessionId=f"coa-serve-deny-test-{uuid.uuid4().hex}",
            payload=service._PROBE,  # noqa: SLF001
            contentType="application/json",
            accept="application/json, text/event-stream",
        )
    except Exception as exc:
        error = getattr(exc, "response", {}).get("Error", {})
        code = str(error.get("Code", ""))
        if code != service._DENIED:  # noqa: SLF001
            return (False, code or type(exc).__name__)
        if service._EXPLICIT_DENY not in str(error.get("Message", "")):  # noqa: SLF001
            return (
                False,
                "refused, but not by the resource policy: the probe principal lacks its own permission - "
                "use a principal that is allowed by identity policy",
            )
        return (True, "refused by the resource policy's explicit deny")
    return (False, "served")


def _say_callers(target: Target, say: Callable[[str], None]) -> None:
    for arn, group in target.callers:
        say(f"recorded caller ({group}): {arn}")


def put(target: Target, control: Any, say: Callable[[str], None]) -> None:
    """Write the policy on the runtime and on the endpoint."""
    _say_callers(target, say)
    for resource in target.resources:
        control.put_resource_policy(resourceArn=resource, policy=json.dumps(target.document(resource)))
        say(f"policy put on {resource}")
    say(
        "wait at least one minute, then run `verify` - and then the deployment's smoke tests: "
        "they show that the recorded callers still reach the runtime."
    )


def check_documents(target: Target, control: Any, say: Callable[[str], None]) -> None:
    """Both policies are the expected document for the callers recorded now, or :class:`PolicyError`.

    As IAM reads them: ``document_differences``."""
    for resource in target.resources:
        current = _current_policy(control, resource)
        if current is None:
            raise PolicyError(f"no policy on {resource}: run `put` first")
        differences = document_differences(current, target.document(resource))
        if differences:
            raise PolicyError(
                f"the policy on {resource} is not the expected document for the {len(target.callers)} "
                f"recorded callers ({'; '.join(differences)}): run `show`, then `put`"
            )
        say(f"policy on {resource}: as expected")


def verify(  # noqa: PLR0913 - the collaborators of one operator action
    target: Target,
    control: Any,
    probes: dict[str, Any],
    say: Callable[[str], None],
    *,
    consecutive: int = 3,
    interval_s: float = 10.0,
    timeout_s: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Check both documents, then prove the Deny with every probe principal.

    ``probes`` maps a principal's ARN to a data-plane client acting as it. None of them
    may be a recorded caller, and there must be at least one.
    """
    check_documents(target, control, say)
    if not probes:
        raise PolicyError("no principal to prove the Deny with")
    names = {arn.rsplit("/", 1)[-1] for arn in target.caller_arns}
    for arn in probes:
        if service.role_arn_of(arn).rsplit("/", 1)[-1] in names:
            raise PolicyError(
                f"{arn} is a recorded caller itself: the Deny must be proved with a different principal "
                "(use other credentials, or --deny-test-role-arn)"
            )
    for arn, runtime in probes.items():
        deadline = clock() + timeout_s
        streak = 0
        while streak < consecutive:
            denied, last = _is_denied(runtime, target.runtime_arn)
            streak = streak + 1 if denied else 0
            say(f"invoke as {arn}: {last}")
            if streak >= consecutive:
                break
            if clock() >= deadline:
                raise PolicyError(
                    f"{arn} was not refused {consecutive} times in a row within {int(timeout_s)} s "
                    f"(last result: {last}). The Deny is NOT proved."
                )
            sleep(interval_s)
        say(f"{arn} is refused ({consecutive} times in a row)")
    say(f"verified: {target.runtime_arn} refuses whoever is not a recorded caller")
    say("next: the deployment's smoke tests (the data pages, an agent's query, the MCP endpoint).")


def show(target: Target, control: Any, say: Callable[[str], None]) -> None:
    """Print the recorded callers and the policies (which hold no secret)."""
    say(f"runtime: {target.runtime_arn}")
    _say_callers(target, say)
    for resource in target.resources:
        current = _current_policy(control, resource)
        state = (
            "none (every role with the IAM permission can invoke the runtime)"
            if current is None
            else "as expected"
            if not (differences := document_differences(current, target.document(resource)))
            else f"DIFFERENT from the expected document ({'; '.join(differences)})"
        )
        say(f"policy on {resource}: {state}")
        if current is not None:
            say(json.dumps(current, indent=2, sort_keys=True))


def remove(target: Target, control: Any, say: Callable[[str], None]) -> None:
    """Delete both policies."""
    for resource in reversed(target.resources):
        try:
            control.delete_resource_policy(resourceArn=resource)
            say(f"policy deleted from {resource}")
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            if code != "ResourceNotFoundException":
                raise PolicyError(f"cannot delete the policy of {resource}: {code or type(exc).__name__}") from exc
            say(f"no policy on {resource}")
    say("the serve runtime has no resource policy: every role with the IAM permission can invoke it")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("put", "verify", "show", "remove"))
    parser.add_argument("--region", required=True)
    parser.add_argument("--resource-prefix", help="the deployment's resource prefix (required, no default)")
    parser.add_argument("--env", help="the deployment's environment name (required, no default)")
    parser.add_argument(
        "--deny-test-role-arn",
        help="verify: also prove the Deny as this role (assumed with the current credentials). "
        "Required when the current credentials are a recorded caller.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="verify: only compare both policies with the expected document; no probe is sent. "
        "For a periodic run: exit status 1 means a policy is missing, was changed, or a caller was added.",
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
        print(f"cn_serve_runtime_policy: refusing to run: {refusal}.", file=sys.stderr)
        return 2
    if session_factory is None:
        import boto3  # noqa: PLC0415 - only the command line needs it; the tests pass fakes

        session_factory = boto3.Session
    try:
        session = session_factory(region_name=args.region)
        target = resolve_target(
            session.client("ssm"),
            resource_prefix=args.resource_prefix,
            env=args.env,
            pattern_deny=not args.without_pattern_deny,
        )
        control = session.client("bedrock-agentcore-control")
        if args.command == "put":
            put(target, control, say)
        elif args.command == "verify" and args.check_only:
            check_documents(target, control, say)
            say("check only: documents as expected; no probe was sent")
        elif args.command == "show":
            show(target, control, say)
        elif args.command == "remove":
            remove(target, control, say)
        else:
            sts = session.client("sts")
            probes: dict[str, Any] = {}
            own = str(sts.get_caller_identity()["Arn"])
            names = {arn.rsplit("/", 1)[-1] for arn in target.caller_arns}
            if service.role_arn_of(own).rsplit("/", 1)[-1] not in names:
                probes[own] = session.client("bedrock-agentcore")
            if args.deny_test_role_arn:
                credentials = sts.assume_role(
                    RoleArn=args.deny_test_role_arn, RoleSessionName="coa-serve-runtime-deny-test"
                )["Credentials"]
                probes[args.deny_test_role_arn] = session_factory(
                    region_name=args.region,
                    aws_access_key_id=credentials["AccessKeyId"],
                    aws_secret_access_key=credentials["SecretAccessKey"],
                    aws_session_token=credentials["SessionToken"],
                ).client("bedrock-agentcore")
            if not probes:
                raise PolicyError(
                    "the current credentials are a recorded caller: give --deny-test-role-arn, "
                    "a role that is not one, to prove the Deny with"
                )
            verify(target, control, probes, say, timeout_s=args.timeout, sleep=time.sleep, clock=time.monotonic)
    except PolicyError as exc:
        print(f"cn_serve_runtime_policy: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
