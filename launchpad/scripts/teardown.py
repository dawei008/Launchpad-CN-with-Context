#!/usr/bin/env python3
"""Launchpad teardown CLI — removal of everything bootstrap created.

Every step is attempted, in order, whatever an earlier one did; a step that fails is
named again at the end and the run exits 1. Run it again: what is gone is skipped.

Scope (reverse creation order, dependents before the shared substrate):
  1. Gateway targets of launchpad-gw / launchpad-kb-gw, then the two gateways
     themselves (matched by gateway name; they reference the gateway/KB IAM
     roles that go with the stack)
  2. Credential provider launchpad-gw-m2m (OAuth2), matched by exact name
  2.2. This environment's model credentials — and only this environment's: the
     Identity API-key providers named launchpad-*-<env> (every administrator's and
     member's provider) and
     the SSM SecureString parameters launchpad-*-<env>-api-key the console wrote (tagged
     launchpad:managed). A parameter without that tag was created by the operator
     (deploy.md §1) and is listed as kept. Another environment's names — the
     unsuffixed launchpad-<provider>[-api-key] of the default one, another suffix —
     are never matched, and nothing is matched at all without an environment name
  2.3. This environment's Connections: the Identity credential providers (API key and
     OAuth2) named lpconn-<env>-* that members created for tool auth and gateway
     targets. The prefix is the rule; another environment's Connections and anything a
     member did not create through this environment are never matched
  2.5. The evaluation worker Runtime: the system preset launchpad-eval-worker
     deployed by the `evaluation` bootstrap stage, matched by the exact Runtime name
     shape `<runtime_name_base(env-suffixed preset name)>_<6 hex>` — never by prefix,
     since the default environment's base is a strict prefix of a suffixed one's;
     its per-agent role is swept in step 3, its S3 artefacts
     (evaluations/, eval-datasets/) with the bucket
  2.6. The runtime log groups of every runtime deleted here (step 2.5):
     /aws/bedrock-agentcore/runtimes/<runtime_id>-* — once the runtime is gone, then
     the same settle re-check the agent delete runs (re-list at +10/30/60 s,
     delete what the trailing container flush re-created, stop after two empty checks)
  2.7. The policy interceptor: the Lambda function launchpad-policy-interceptor-<env>,
     its role of the same name and its log group /aws/lambda/<function> — by exact
     name, and for the function and the role only when tagged launchpad:managed (what
     the `policy-interceptor` bootstrap stage puts on them). The gateway it was
     attached to is gone by then (step 1). The function sits in two private subnets of
     the environment's VPC, behind a security group of the host stack, and Lambda removes
     the function's network interfaces with the function's own role: the role is kept
     until they are gone. The run waits for that before the host stack, up to 20 minutes
     — the stack cannot delete that security group before, nor can whoever owns the
     subnets delete them — and deletes an interface Lambda has let go of and left behind
     (unattached, described as this function's, in the interceptor's security group). If the wait
     runs out, the role and the host stack are left for the next run
  2.8. Code-evaluator Lambda functions, their roles and their log groups
     (launchpad-evalfn-*; only created when eval_code_evaluators_enabled is on). The
     names carry no environment, so each resource is matched by its own tags:
     launchpad:managed AND launchpad:env = this environment. One without both tags — the
     frozen environment's are such — is never matched
  3. Per-agent IAM roles: launchpad-agent-* carrying the launchpad:agent-id
     tag. Every per-agent role is tagged at creation, so this matches the roles
     of agents you have not deleted yet as well as the orphans a failed agent
     deletion leaves behind — delete demo agents first. The stack-owned
     launchpad-agent-execution-role is never matched
  4. The CN control-plane EC2 CloudFormation stack
     (infra/ec2/launchpad-cn-ec2.yaml), if the LAUNCHPAD_EC2_STACK_NAME
     environment variable names it and it exists — optional, since this script
     has no other record of that stack's name. The deletion is waited on, and a stack
     that ends in DELETE_FAILED fails the run with the resources that held it. The stack
     keeps its token-signing KMS key on purpose (DeletionPolicy: Retain) and deletes the
     alias: the run prints the key id while the alias still resolves it, and never
     deletes the key
  4.5. CDK stack launchpad-memory[-env] (this environment's SQS queue + DLQ
     and memory-extractor Lambda) — deleted and waited on before
     launchpad-base, since it imports the base stack's artifacts-bucket
     exports and CloudFormation refuses to delete an export still in use
  5. CDK stack launchpad-base (S3 bucket auto-empties, ECR force-deletes), then the
     log groups Lambda created for the functions of this environment's three CDK stacks
     (`/aws/lambda/<stack name>-…`: the stacks' custom-resource handlers), which no
     stack owns
  6. CDK stack launchpad-memory-domain-<env> — this environment's own OpenSearch
     domain, last. The unsuffixed launchpad-memory-domain belongs to the frozen
     default environment and is never a target

Registry has no AWS footprint in the CN build; Memory/KB ride the memory
stacks torn down at steps 4.5 and 6.

Out of scope: X-Ray Transaction Search (account-wide, shared observability), the
console NLB stack (scripts/delete_console_nlb.py, run first) and deployed agent
runtimes — delete demo agents from the console/API first. The policy engines
themselves are ledger rows and objects under the artifacts bucket; they go with the
host and the base stack. The host state stack (the data volume and the permissions
boundary) is never deleted here; the run says so at its end when it exists. What is
left for the operator after a run is listed in docs/teardown.md ("After the script").

The environment is named twice and both must agree: `--env <name>` on the command
line and LAUNCHPAD_ENV_NAME (Settings.env_name) of the process. There is no default:
an empty name is the frozen default environment, which this script refuses, as it
refuses to delete any of that environment's unsuffixed stacks (scripts/env_guard.py).

Usage:
    cd backend && uv run python ../scripts/teardown.py --env <name> --dry-run
    cd backend && uv run python ../scripts/teardown.py --env <name> --yes
"""

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))
sys.path.insert(0, str(REPO_ROOT))

from scripts.env_guard import (  # noqa: E402
    FROZEN_STACK_NAMES,
    FrozenEnvironmentError,
    require_env_name,
    require_stack_name,
)

from app.core import connection_names, model_credential_names, naming  # noqa: E402
from app.core.naming import ENV_TAG_KEY, resource_name  # noqa: E402
from app.services import (  # noqa: E402
    agent_iam,
    policy_audit,
    policy_interceptor,
    role_boundary,
)
from app.services import bootstrap as bs  # noqa: E402
from app.services import memory_bootstrap as mb  # noqa: E402
from app.services.agentcore import gateway as gateway_api  # noqa: E402
from app.services.agentcore import runtime as runtime_api  # noqa: E402
from app.services.gateway_bootstrap import (  # noqa: E402
    GATEWAY_M2M_PROVIDER_NAME,
    GATEWAY_NAME,
    gateway_m2m_provider_name,
)
from app.services.workspace_iam import EXECUTION_ROLE_BASE  # noqa: E402
from app.system_agents.presets import EVAL_WORKER, EVAL_WORKER_BASE_NAME  # noqa: E402

# every name below is a *base* name; `resource_name()` applies `Settings.env_name`
# (LAUNCHPAD_ENV_NAME) at use, so a teardown run with LAUNCHPAD_ENV_NAME=t1 discovers
# only `launchpad-*-t1` resources / stacks and leaves the default environment alone
# (and vice versa). Per-agent roles are told apart by their `launchpad:env` tag.

# The AgentCore KB connector gateway: nothing in the CN build creates one, but
# teardown removes one that exists, by name.
KB_GATEWAY_NAME = "launchpad-kb-gw"

# The CN control-plane EC2 CloudFormation stack (infra/ec2/launchpad-cn-ec2.yaml)
# is independent of the CDK launchpad-base stack but is the thing *using* its
# resources, so it is torn down first — mirrors creation order in reverse
# (gateway targets → gateways → credential providers → agent roles → EC2 stack →
# memory stack → base stack).
EC2_STACK_NAME_ENV = "LAUNCHPAD_EC2_STACK_NAME"

# The self-hosted Memory/KB substrate stack (per environment). It imports
# launchpad-base's artifacts bucket and exec-role ARNs (infra/stacks/memory_stack.py),
# so CloudFormation will refuse to delete launchpad-base's exports while this
# stack still imports them — it must be fully deleted (not just delete_stack
# issued) before launchpad-base's own deletion is attempted.
MEMORY_STACK_DELETE_WAITER_CONFIG = {"Delay": 30, "MaxAttempts": 60}
HOST_STACK_DELETE_WAITER_CONFIG = {"Delay": 15, "MaxAttempts": 160}  # 40 minutes
# The base name of the OpenSearch domain stack. Each environment owns
# `launchpad-memory-domain-<env>`; the unsuffixed name is the frozen default
# environment's domain and is never built here (see `memory_domain_stack_name`).
MEMORY_DOMAIN_STACK_NAME = mb.MEMORY_DOMAIN_STACK_NAME
STACK_KINDS = ("cdk-stack", "ec2-stack")


def require_environment(env_arg: object) -> str:
    """The environment this run may touch: `--env`, which must be a named, non-frozen
    environment AND the one the process is configured for (LAUNCHPAD_ENV_NAME). Every
    selector below resolves names from the configured value, so a disagreement would
    tear down a different environment than the operator typed. No AWS call is made."""
    env_name = require_env_name(env_arg, source="--env")
    configured = naming.current_env_name()
    if configured != env_name:
        raise FrozenEnvironmentError(
            f"--env is {env_name!r} but LAUNCHPAD_ENV_NAME is {configured!r}: run with the "
            "target environment's settings (on its host: the values of /etc/launchpad/env)"
        )
    return env_name


def memory_domain_stack_name(env_name: str) -> str:
    """`launchpad-memory-domain-<env>` — never the unsuffixed (frozen) stack."""
    return f"{MEMORY_DOMAIN_STACK_NAME}-{require_env_name(env_name, source='env_name')}"


# Gateways bootstrap creates, in deletion order. Matched by *name* — the ids in
# config/launchpad.yaml may be stale or absent on the box running teardown.
GATEWAY_NAMES = (GATEWAY_NAME, KB_GATEWAY_NAME)
# Base name of the credential provider this script removes (resolved per env below).
PROVIDER_NAMES = (GATEWAY_M2M_PROVIDER_NAME,)

STACK_FUNCTION_LOG_GROUP_KIND = "stack-function-log-group"


def stack_function_log_group_prefixes(env_name: str) -> tuple[str, ...]:
    """`/aws/lambda/<stack name>-` for this environment's three CDK stacks. CloudFormation
    names a function without a name of its own `<stack name>-<logical id>-<suffix>`, and an
    environment name holds no dash, so nothing of another environment begins like this."""
    stacks = (bs.base_stack_name(), mb.memory_stack_name(), memory_domain_stack_name(env_name))
    return tuple(f"/aws/lambda/{stack}-" for stack in stacks)


def _stack_function_log_group_targets(logs, env_name: str) -> list[tuple[str, str, str]]:
    """The log groups Lambda created for the stacks' own functions (the custom-resource
    handlers CDK adds). They are in no stack, so deleting the stacks leaves them."""
    return [
        (STACK_FUNCTION_LOG_GROUP_KIND, group["logGroupName"],
         "log group of a function of this environment's CDK stacks (no stack owns it)")
        for prefix in stack_function_log_group_prefixes(env_name)
        for group in _log_groups(logs, prefix)
    ]


def gateway_names() -> tuple[str, ...]:
    return tuple(resource_name(name) for name in GATEWAY_NAMES)

# How long a gateway delete waits for its (already-deleted) targets to drop out
# of the listing before trying anyway, and how many ConflictException retries.
GATEWAY_TARGETS_GONE_TIMEOUT_S = 90
GATEWAY_DELETE_ATTEMPTS = 5


def _list_credential_providers(control, list_op: str) -> list[dict]:
    """All credential providers across pages for `list_op`
    (list_oauth2_credential_providers)."""
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        page = getattr(control, list_op)(**kwargs)
        items.extend(page.get("credentialProviders", []))
        token = page.get("nextToken")
        if not token:
            return items
        kwargs = {"nextToken": token}


def _gateway_targets(control) -> list[tuple[str, str, str]]:
    """Gateway targets first (dependents), then the gateways they belong to."""
    by_name = {gw.get("name"): gw for gw in gateway_api.list_gateways(control)}
    gateways = [by_name[name] for name in gateway_names() if name in by_name]
    targets: list[tuple[str, str, str]] = []
    for gw in gateways:
        for target in gateway_api.list_gateway_targets(control, gw["gatewayId"]):
            targets.append(
                (
                    "gateway-target",
                    f"{gw['gatewayId']}/{target['targetId']}",
                    f"{gw['name']}/{target.get('name', '?')}",
                )
            )
    for gw in gateways:
        targets.append(("gateway", gw["gatewayId"], f"gateway {gw['name']}"))
    return targets


def _credential_provider_targets(control) -> list[tuple[str, str, str]]:
    targets: list[tuple[str, str, str]] = []
    m2m_provider = gateway_m2m_provider_name()
    for provider in _list_credential_providers(control, "list_oauth2_credential_providers"):
        if provider.get("name") == m2m_provider:
            targets.append(
                (
                    "oauth2-provider",
                    m2m_provider,
                    provider.get("credentialProviderArn", ""),
                )
            )
    return targets


MODEL_CREDENTIAL_KIND = "model-credential"
MODEL_KEY_PARAMETER_KIND = "model-key-parameter"
# what the console puts on a key parameter it creates (`model_probe.SSM_PARAMETER_TAGS`)
CONSOLE_PARAMETER_TAG = ("launchpad:managed", "true")


def _own_key_parameters(ssm) -> list[str]:
    """The names of this environment's model-provider key parameters
    (`launchpad-*-<env>-api-key`), across pages."""
    names: list[str] = []
    kwargs: dict = {
        "ParameterFilters": [
            {"Key": "Name", "Option": "BeginsWith", "Values": [model_credential_names.PREFIX]}
        ],
        "MaxResults": 50,
    }
    while True:
        page = ssm.describe_parameters(**kwargs)
        names.extend(
            str(p.get("Name") or "") for p in page.get("Parameters", [])
            if model_credential_names.owns_ssm_parameter(p.get("Name"))
        )
        token = page.get("NextToken")
        if not token:
            return names
        kwargs["NextToken"] = token


def _written_by_the_console(ssm, name: str) -> bool:
    tags = ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name)
    return any((t.get("Key"), t.get("Value")) == CONSOLE_PARAMETER_TAG
               for t in tags.get("TagList", []))


def _model_credential_targets(control, region: str) -> list[tuple[str, str, str]]:
    """Step 2.2: the model credentials of THIS environment.

    Model credentials carry the environment name (`app/core/model_credential_names.py`),
    which is what makes them this script's to delete: every Identity API-key provider
    `launchpad-*-<env>` and every console-written SSM parameter `launchpad-*-<env>-api-key`.
    Deleting a provider removes its vault secret with it. Nothing here is matched by a
    looser rule — an environment without a name owns no model credential, so there is
    nothing to list — and `delete_target` checks the name again before it deletes.
    Discovery is best-effort like the stacks: what cannot be listed is kept."""
    try:
        model_credential_names.credential_env()
    except model_credential_names.EnvNameRequiredError:
        return []
    targets: list[tuple[str, str, str]] = []
    try:
        providers = _list_credential_providers(control, "list_api_key_credential_providers")
    except Exception:
        providers = []
    for provider in providers:
        name = str(provider.get("name") or "")
        if model_credential_names.owns_credential_provider(name):
            targets.append(
                (MODEL_CREDENTIAL_KIND, name, provider.get("credentialProviderArn", ""))
            )
    try:
        ssm = bs._client("ssm", region)
        parameters = _own_key_parameters(ssm)
    except Exception:
        return targets
    for name in parameters:
        try:
            written = _written_by_the_console(ssm, name)
        except Exception:
            written = False
        if written:
            targets.append(
                (MODEL_KEY_PARAMETER_KIND, name, "model-provider key the console wrote (SSM)")
            )
        else:
            print(
                f"  note: keeping SSM parameter {name} — not tagged "
                f"{CONSOLE_PARAMETER_TAG[0]} (created by the operator); delete it by hand "
                "once it is no longer needed"
            )
    return targets


def eval_worker_runtime_pattern() -> re.Pattern[str]:
    """Exact shape of this environment's evaluation worker Runtime name:
    ``^<base>_[0-9a-f]{6}$`` where the base is derived from the preset's EnvName-suffixed
    agent name exactly as ``zip_runtime.sanitize_runtime_name`` does
    (``agent_iam.runtime_name_pattern``). The env name is resolved at call time
    (``resource_name``), like every other selector here.

    A ``startswith(base + "_")`` test is not enough — the default environment's
    base ``launchpad_eval_worker`` is a strict prefix of the ``ab`` environment's
    ``launchpad_eval_worker_ab``, so a default-env teardown would select
    ``launchpad_eval_worker_ab_12cdef``. The shape pins the
    name to base + one 6-hex segment and nothing else; the suffixed direction is safe
    either way (``launchpad_eval_worker_ab_`` never prefixes a default-env name)."""
    return agent_iam.runtime_name_pattern(resource_name(EVAL_WORKER_BASE_NAME))


# How long to wait for a deleted runtime to be gone before its log groups go,
# and the settle re-check offsets (seconds after the first delete) — the agent delete's.
RUNTIME_GONE_TIMEOUT_S = 120
LOG_GROUP_SETTLE_S: tuple[float, ...] = (10.0, 30.0, 60.0)
LOG_GROUPS_KIND = "runtime-log-groups"
_RUNTIME_KINDS = ("agent-runtime",)


def log_group_target(runtime_id: str) -> tuple[str, str, str]:
    """The log-group follow-up of one runtime target: deleted right after the runtime,
    with the settle re-check (step 2.6 of the module docstring)."""
    from app.deployer.teardown import format_schedule, runtime_log_group_prefix

    return (
        LOG_GROUPS_KIND, runtime_id,
        f"runtime log groups {runtime_log_group_prefix(runtime_id)}* "
        f"(settle re-check at {format_schedule(LOG_GROUP_SETTLE_S)})",
    )


def with_log_groups(targets: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Interleave a ``runtime-log-groups`` target after every runtime target."""
    out: list[tuple[str, str, str]] = []
    for target in targets:
        out.append(target)
        if target[0] in _RUNTIME_KINDS:
            out.append(log_group_target(target[1]))
    return out


def _eval_worker_targets(control) -> list[tuple[str, str, str]]:
    pattern = eval_worker_runtime_pattern()
    targets: list[tuple[str, str, str]] = []
    for runtime in runtime_api.list_runtimes(control):
        name = str(runtime.get("agentRuntimeName") or "")
        if pattern.match(name):
            targets.append((
                "agent-runtime", runtime["agentRuntimeId"],
                f"evaluation worker runtime {name} (system preset {EVAL_WORKER.key})",
            ))
    return with_log_groups(targets)


POLICY_LOG_GROUP_KIND = "policy-log-group"


def _policy_log_group_targets(logs) -> list[tuple[str, str, str]]:
    """This environment's CloudWatch decisions log group
    (`/launchpad/policy/decisions[-env]`), when it exists. The `policy/` S3 prefix goes
    with the artifacts bucket (base stack)."""
    from app.services import policy_audit

    name = policy_audit.log_group_name()
    if policy_audit.probe_log_group(logs, name) != "ready":
        return []
    return [(POLICY_LOG_GROUP_KIND, name, "policy decisions log group (audit sink)")]


# What bootstrap and the console put on everything they create outside a stack.
MANAGED_TAG = CONSOLE_PARAMETER_TAG
_NOT_FOUND_MARKS = ("ResourceNotFound", "NoSuchEntity", "NotFoundException")


def _note(message: str) -> None:
    print(f"  note: {message}")


def _named_environment() -> str | None:
    """This run's environment name; None when the process has none (or a frozen one).
    Every selector below lists nothing then: there is no "unnamed environment's"
    function, role or Connection to tear down."""
    try:
        return naming.validate_env_name(naming.current_env_name())
    except ValueError:
        return None


def _missing(exc: Exception) -> bool:
    """Whether an AWS error says the resource does not exist (as opposed to: unreadable)."""
    code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
    text = f"{type(exc).__name__} {code} {exc}"
    return any(mark in text for mark in _NOT_FOUND_MARKS)


def _is_managed(tags: dict) -> bool:
    return tags.get(MANAGED_TAG[0]) == MANAGED_TAG[1]


def _role_tags(iam, name: str) -> dict[str, str]:
    return {t.get("Key", ""): t.get("Value", "")
            for t in iam.list_role_tags(RoleName=name).get("Tags", [])}


def _log_groups(logs, prefix: str) -> list[dict]:
    """Every log group under ``prefix``, across pages."""
    groups: list[dict] = []
    kwargs: dict = {"logGroupNamePrefix": prefix, "limit": 50}
    while True:
        page = logs.describe_log_groups(**kwargs)
        groups.extend(page.get("logGroups", []) or [])
        token = page.get("nextToken")
        if not token:
            return groups
        kwargs["nextToken"] = token


def _log_group_tags(logs, group: dict) -> dict[str, str]:
    arn = str(group.get("logGroupArn") or str(group.get("arn") or "").removesuffix(":*"))
    return dict(logs.list_tags_for_resource(resourceArn=arn).get("tags") or {})


# ── step 2.3: this environment's Connections ─────────────────────────────────────────
CONNECTION_KINDS = {
    "connection-api-key": (
        "list_api_key_credential_providers", "delete_api_key_credential_provider"),
    "connection-oauth2": (
        "list_oauth2_credential_providers", "delete_oauth2_credential_provider"),
}


def _connection_targets(control) -> list[tuple[str, str, str]]:
    """The Connections members created in this environment: Identity credential providers
    named `lpconn-<env>-…` (`app/core/connection_names.py`). Deleting a provider removes
    its vault secret with it. The vault is the account's, shared by every environment:
    only the prefix makes a provider this run's, and `delete_target` checks it again."""
    if _named_environment() is None:
        return []
    targets: list[tuple[str, str, str]] = []
    for kind, (list_op, _delete_op) in CONNECTION_KINDS.items():
        try:
            providers = _list_credential_providers(control, list_op)
        except Exception as exc:
            _note(f"could not list {kind} providers ({type(exc).__name__}); none is deleted")
            continue
        for provider in providers:
            name = str(provider.get("name") or "")
            if connection_names.owns_connection(name):
                arn = provider.get("credentialProviderArn", "")
                targets.append((kind, name, f"Connection of this environment {arn}".rstrip()))
    return targets


# ── step 2.7: the policy interceptor ─────────────────────────────────────────────────
INTERCEPTOR_FUNCTION_KIND = "interceptor-function"
INTERCEPTOR_ROLE_KIND = "interceptor-role"
INTERCEPTOR_LOG_GROUP_KIND = "interceptor-log-group"
INTERCEPTOR_NETWORK_KIND = "interceptor-network"
# What a failed wait for the interceptor's interfaces leaves untouched.
HELD_BY_INTERCEPTOR_NETWORK = (INTERCEPTOR_ROLE_KIND, "ec2-stack")
# Lambda releases a VPC function's network interfaces some minutes after the function is
# deleted; until then the host stack cannot delete the interceptor's security group (and
# the subnets they are in cannot be deleted by whoever owns them).
# It deletes them with the function's execution role, so the role outlives the wait: with
# the role gone the interfaces stay, unattached, and nothing ever removes them: the host
# stack then ends in DELETE_FAILED on that security group.
INTERCEPTOR_NETWORK_TIMEOUT_S = 1200
INTERCEPTOR_NETWORK_POLL_S = 30
# The host template's logical id of the interceptor's security group: how a later run
# finds the interfaces once the function that named its network is gone.
INTERCEPTOR_SECURITY_GROUP_LOGICAL_ID = "PolicyInterceptorSecurityGroup"


def _interceptor_targets(lam, iam, logs) -> tuple[list[tuple[str, str, str]], str]:
    """`(targets, network)` for the `policy-interceptor` bootstrap stage's resources.

    Exact names only — `launchpad-policy-interceptor-<env>` for the function and the role,
    `/aws/lambda/<function>` for the log group — and the function and the role must carry
    `launchpad:managed`, or they are reported as kept. `network` is the function's VPC
    attachment (`sg-…|subnet-…`), empty when it has none: what `interceptor_network_target`
    waits on before the host stack."""
    if _named_environment() is None:
        return [], ""
    function, role = policy_interceptor.function_name(), policy_interceptor.role_name()
    targets: list[tuple[str, str, str]] = []
    network = ""
    try:
        found = lam.get_function(FunctionName=function)
    except Exception as exc:
        found = None
        if not _missing(exc):
            _note(f"could not read Lambda function {function} ({type(exc).__name__}); kept")
    if found is not None:
        if _is_managed(found.get("Tags") or {}):
            vpc = (found.get("Configuration") or {}).get("VpcConfig") or {}
            groups = sorted(vpc.get("SecurityGroupIds") or [])
            subnets = sorted(vpc.get("SubnetIds") or [])
            if groups and subnets:
                network = f"{','.join(groups)}|{','.join(subnets)}"
            targets.append((INTERCEPTOR_FUNCTION_KIND, function,
                            "policy interceptor Lambda"
                            + (f" (in the VPC: {', '.join(subnets)})" if network else "")))
        else:
            _note(f"keeping Lambda function {function} — not tagged {MANAGED_TAG[0]} "
                  "(not created by bootstrap); delete it by hand")
    try:
        tags = _role_tags(iam, role)
    except Exception as exc:
        tags = None
        if not _missing(exc):
            _note(f"could not read role {role} ({type(exc).__name__}); kept")
    if tags is not None:
        if _is_managed(tags):
            targets.append((INTERCEPTOR_ROLE_KIND, role, "policy interceptor Lambda role"))
        else:
            _note(f"keeping role {role} — not tagged {MANAGED_TAG[0]} "
                  "(not created by bootstrap); delete it by hand")
    group = policy_audit.gateway_log_group()
    try:
        if policy_audit.probe_log_group(logs, group) == "ready":
            targets.append((INTERCEPTOR_LOG_GROUP_KIND, group,
                            "policy interceptor log group"))
    except Exception as exc:
        _note(f"could not look up log group {group} ({type(exc).__name__}); kept")
    return targets, network


def interceptor_network_target(network: str) -> tuple[str, str, str]:
    """The wait placed right before the interceptor's role and the host stack."""
    groups, subnets = network.split("|", 1)
    return (
        INTERCEPTOR_NETWORK_KIND, network,
        f"wait (up to {INTERCEPTOR_NETWORK_TIMEOUT_S // 60} min) until Lambda has released "
        f"the interceptor's network interfaces in {' / '.join(filter(None, (groups, subnets)))}"
        " — the host stack cannot delete them before; an interface Lambda left behind "
        "unattached is deleted",
    )


def host_stack_interceptor_network(cloudformation, stack_name: str) -> str:
    """The interceptor's network as the host stack knows it (`sg-…|`, no subnets), or "".
    For a run that finds the function already gone and its interfaces still there."""
    try:
        detail = cloudformation.describe_stack_resource(
            StackName=stack_name, LogicalResourceId=INTERCEPTOR_SECURITY_GROUP_LOGICAL_ID
        )["StackResourceDetail"]
    except Exception:
        return ""
    group = str(detail.get("PhysicalResourceId") or "")
    return f"{group}|" if group.startswith("sg-") else ""


def interceptor_network_interfaces(ec2, network: str) -> list[dict]:
    """The network interfaces still in the interceptor's security group(s) (and subnet(s),
    when the function named them): `describe_network_interfaces` rows. Read only."""
    groups, subnets = network.split("|", 1)
    filters = [{"Name": "group-id", "Values": groups.split(",")}]
    if subnets:
        filters.append({"Name": "subnet-id", "Values": subnets.split(",")})
    found: list[dict] = []
    kwargs: dict = {"Filters": filters}
    while True:
        page = ec2.describe_network_interfaces(**kwargs)
        found.extend(page.get("NetworkInterfaces", []))
        token = page.get("NextToken")
        if not token:
            return found
        kwargs["NextToken"] = token


def left_behind_by_lambda(interface: dict) -> bool:
    """Whether Lambda has let go of this interface and nobody will delete it: it is
    unattached and described as this environment's interceptor's. Lambda names an
    interface `AWS Lambda VPC ENI-<function name>-<id>`; the function is deleted by now,
    and AWS's own answer for an interface in this state is to delete it by hand."""
    described = f"AWS Lambda VPC ENI-{policy_interceptor.function_name()}-"
    return (interface.get("Status") == "available"
            and str(interface.get("Description") or "").startswith(described))


def _delete_left_behind(ec2, interfaces: list[dict]) -> None:
    for interface in interfaces:
        identifier = interface["NetworkInterfaceId"]
        try:
            ec2.delete_network_interface(NetworkInterfaceId=identifier)
        except Exception as exc:
            if "InvalidNetworkInterfaceID.NotFound" not in str(exc):
                raise
        print(f"  deleted network interface {identifier} (unattached, "
              f"{interface.get('Description')})")


def wait_interceptor_network_released(ec2, network: str) -> None:
    deadline = time.monotonic() + INTERCEPTOR_NETWORK_TIMEOUT_S
    sweeps = 0
    while True:
        left = interceptor_network_interfaces(ec2, network)
        if not left:
            return
        if sweeps < 3 and all(left_behind_by_lambda(interface) for interface in left):
            _delete_left_behind(ec2, left)
            sweeps += 1
        elif time.monotonic() >= deadline or sweeps >= 3:
            shown = ", ".join(f"{i['NetworkInterfaceId']} {i.get('Status', '?')}" for i in left)
            raise RuntimeError(
                f"{len(left)} network interface(s) of the policy interceptor are still "
                f"there ({shown}). The interceptor's role and the host stack are left as "
                "they are — run the teardown again"
            )
        time.sleep(INTERCEPTOR_NETWORK_POLL_S)


# ── step 2.8: code-evaluator functions ───────────────────────────────────────────────
EVAL_FUNCTION_KIND = "eval-function"
EVAL_FUNCTION_ROLE_KIND = "eval-function-role"
EVAL_FUNCTION_LOG_GROUP_KIND = "eval-function-log-group"
EVAL_FUNCTION_PREFIX = agent_iam.CODE_EVALUATOR_FUNCTION_PREFIX
EVAL_FUNCTION_LOG_GROUP_PREFIX = f"/aws/lambda/{EVAL_FUNCTION_PREFIX}"


def owns_eval_resource(name: str, tags: dict, prefix: str = EVAL_FUNCTION_PREFIX) -> bool:
    """A code evaluator's function, role or log group of THIS environment: the name shape
    AND `launchpad:managed` AND `launchpad:env` equal to this run's environment. The name
    alone says nothing about the environment (`launchpad-evalfn-<operation>`)."""
    env_name = _named_environment()
    return bool(
        env_name and name.startswith(prefix) and len(name) > len(prefix)
        and _is_managed(tags) and tags.get(ENV_TAG_KEY) == env_name
    )


def _eval_function_targets(lam, iam, logs) -> list[tuple[str, str, str]]:
    """Functions first, then their roles, then the log groups (a function's last flush
    cannot re-create a group that is deleted after it). Each resource is matched on its
    own tags, so an orphan of a half-finished operation is found too."""
    if _named_environment() is None:
        return []
    targets: list[tuple[str, str, str]] = []
    try:
        for page in lam.get_paginator("list_functions").paginate():
            for function in page.get("Functions", []):
                name = str(function.get("FunctionName") or "")
                if not name.startswith(EVAL_FUNCTION_PREFIX):
                    continue
                tags = lam.list_tags(Resource=function["FunctionArn"]).get("Tags") or {}
                if owns_eval_resource(name, tags):
                    targets.append((EVAL_FUNCTION_KIND, name, "code-evaluator Lambda"))
    except Exception as exc:
        _note(f"could not list code-evaluator functions ({type(exc).__name__}); kept")
    try:
        for page in iam.get_paginator("list_roles").paginate():
            for role in page.get("Roles", []):
                name = role["RoleName"]
                if name.startswith(EVAL_FUNCTION_PREFIX) and owns_eval_resource(
                        name, _role_tags(iam, name)):
                    targets.append((EVAL_FUNCTION_ROLE_KIND, name,
                                    "code-evaluator Lambda role"))
    except Exception as exc:
        _note(f"could not list code-evaluator roles ({type(exc).__name__}); kept")
    try:
        for group in _log_groups(logs, EVAL_FUNCTION_LOG_GROUP_PREFIX):
            name = str(group.get("logGroupName") or "")
            if owns_eval_resource(name, _log_group_tags(logs, group),
                                  EVAL_FUNCTION_LOG_GROUP_PREFIX):
                targets.append((EVAL_FUNCTION_LOG_GROUP_KIND, name,
                                "code-evaluator log group"))
    except Exception as exc:
        _note(f"could not list code-evaluator log groups ({type(exc).__name__}); kept")
    return targets


# ── step 4: the key the host stack keeps ─────────────────────────────────────────────
PRINCIPAL_KEY_ALIAS_BASE = "alias/launchpad-principal"


def note_retained_principal_key(kms, region: str) -> None:
    """The host template keeps its token-signing key (`PolicyPrincipalKey`,
    `DeletionPolicy: Retain`) and deletes the alias that names it. Printed while the alias
    still resolves, because afterwards nothing but the key id finds it. Never deleted here."""
    if _named_environment() is None:
        return
    alias = resource_name(PRINCIPAL_KEY_ALIAS_BASE)
    try:
        key = kms.describe_key(KeyId=alias)["KeyMetadata"]
    except Exception as exc:
        if not _missing(exc):
            _note(f"could not look up KMS {alias} ({type(exc).__name__}); if the host stack "
                  "created a signing key, it is kept when the stack is deleted")
        return
    _note(
        f"keeping KMS key {key['KeyId']} ({alias}, {key.get('KeyState', '?')}) — the host "
        "stack retains it on purpose and deletes only the alias. To remove it afterwards: "
        f"aws kms schedule-key-deletion --key-id {key['KeyId']} "
        f"--pending-window-in-days 30 --region {region}"
    )


def host_stack_failure(cloudformation, stack_name: str) -> str:
    """What stands in the way of the host stack's deletion, in one line: its status and the
    resources CloudFormation could not delete, each with CloudFormation's reason."""
    try:
        status = cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]["StackStatus"]
        rows = cloudformation.describe_stack_resources(StackName=stack_name)["StackResources"]
    except Exception as exc:
        return f"its state could not be read ({type(exc).__name__})"
    failed = [
        f"{row.get('LogicalResourceId')} ({row.get('ResourceStatusReason') or 'no reason given'})"
        for row in rows if row.get("ResourceStatus") == "DELETE_FAILED"
    ]
    return f"it is {status}" + (f"; not deleted: {'; '.join(failed)}" if failed else "")


def _agent_role_targets(iam) -> list[tuple[str, str, str]]:
    """Per-agent execution roles: `launchpad-agent-*` **and** tagged
    `launchpad:agent-id`. Both are required — the tag alone is what separates
    them from the stack-owned shared execution role, which is skipped by name
    as well (its name is regional: `launchpad-agent-execution-role[-<region>]`).
    agent_iam tags every role it creates, so live agents' roles match too; the
    orphans of failed agent deletions are the ones nothing else will ever sweep.
    A role's `launchpad:env` tag (absent = the default environment) must equal
    this run's env name — another environment's agents are never this run's orphans.
    """
    targets: list[tuple[str, str, str]] = []
    env_name = naming.current_env_name()
    # `PathPrefix` does not filter by name, so walk every page and filter here.
    for page in iam.get_paginator("list_roles").paginate():
        for role in page.get("Roles", []):
            name = role["RoleName"]
            if not name.startswith(agent_iam._ROLE_PREFIX):
                continue
            if name.startswith(EXECUTION_ROLE_BASE):
                continue  # stack-owned shared role — goes with the CDK stack
            tags = iam.list_role_tags(RoleName=name).get("Tags", [])
            agent_id = next(
                (t.get("Value", "") for t in tags if t.get("Key") == agent_iam.MANAGED_TAG_KEY),
                None,
            )
            if agent_id is None:
                continue
            role_env = next(
                (t.get("Value", "") for t in tags if t.get("Key") == ENV_TAG_KEY), ""
            )
            if role_env != env_name:
                continue  # belongs to another environment in this account
            desc = f"per-agent execution role ({agent_iam.MANAGED_TAG_KEY}={agent_id})"
            targets.append(("agent-role", name, desc))
    return targets


HOST_STATE_STACK_BASE = "launchpad-cn-host-state"


def note_host_state_stack(region: str, env_name: str) -> None:
    """Say that the host state stack exists: no run of this script deletes it, and deleting
    it by hand leaves its data volume and the roles' permissions boundary policy behind."""
    name = f"{HOST_STATE_STACK_BASE}-{env_name}"
    try:
        bs._client("cloudformation", region).describe_stacks(StackName=name)
    except Exception:
        return
    _note(
        f"not a target: the host state stack {name} (the console's data volume and the "
        f"permissions boundary {role_boundary.BOUNDARY_BASE}-{env_name}). Both are retained "
        "when the stack is deleted: delete the stack, then the volume and the policy, by hand — "
        "docs/teardown.md, \"After the script\""
    )


def memory_domain_target(region: str, env_name: str) -> tuple[str, str, str] | None:
    """This environment's own domain stack as the last teardown target, or None when it
    is not deployed."""
    name = memory_domain_stack_name(env_name)
    try:
        bs.get_stack_outputs(region, name)
    except Exception:
        return None
    return ("cdk-stack", name, "this environment's OpenSearch domain — last")


def collect_targets(region: str) -> list[tuple[str, str, str]]:
    """(kind, identifier, description) for every resource we would delete, in order.
    The environment's domain stack is appended by `main` (`memory_domain_target`)."""
    control = bs._client("bedrock-agentcore-control", region)
    iam = bs._client("iam", region)
    targets: list[tuple[str, str, str]] = []

    # Gateway layer first: targets, then the gateways (they reference the
    # gateway/KB roles that belong to the stack), then the credential
    # providers the gateway targets and harnesses used, then per-agent roles.
    targets.extend(_gateway_targets(control))
    targets.extend(_credential_provider_targets(control))
    # the evaluation worker Runtime before the per-agent roles (its own is one of them)
    targets.extend(_eval_worker_targets(control))
    # The policy interceptor, once the gateway that called it is listed for deletion, and
    # the code-evaluator functions the worker invoked. Both are created outside any stack
    # and discovered best-effort: what cannot be read is reported and kept.
    interceptor_network = ""
    interceptor_role: list[tuple[str, str, str]] = []
    try:
        lam, logs = bs._client("lambda", region), bs._client("logs", region)
        found, interceptor_network = _interceptor_targets(lam, iam, logs)
        if interceptor_network:
            # Lambda removes the function's network interfaces with this role: it goes
            # after the wait for them, further down
            interceptor_role = [t for t in found if t[0] == INTERCEPTOR_ROLE_KIND]
            found = [t for t in found if t[0] != INTERCEPTOR_ROLE_KIND]
        targets.extend(found)
        targets.extend(_eval_function_targets(lam, iam, logs))
    except Exception as exc:
        _note(f"could not look for the policy interceptor and the code evaluators "
              f"({type(exc).__name__}); kept")
    targets.extend(_agent_role_targets(iam))
    # this environment's model credentials, after the runtimes and roles that read them
    targets.extend(_model_credential_targets(control, region))
    # … and its Connections, after the gateway targets and agents that used them
    targets.extend(_connection_targets(control))
    # the policy decisions log group — created by the `policy` bootstrap stage,
    # owned by no stack. Discovery is best-effort like the stacks below.
    try:
        targets.extend(_policy_log_group_targets(bs._client("logs", region)))
    except Exception:
        pass

    ec2_stack_name = os.environ.get(EC2_STACK_NAME_ENV)
    host_stack: list[tuple[str, str, str]] = []
    if ec2_stack_name:
        if ec2_stack_name in FROZEN_STACK_NAMES:
            raise FrozenEnvironmentError(
                f"{EC2_STACK_NAME_ENV} {ec2_stack_name!r} is a stack name without an "
                "environment name; no named environment owns it"
            )
        cfn = bs._client("cloudformation", region)
        try:
            cfn.describe_stacks(StackName=ec2_stack_name)
        except Exception:
            pass
        else:
            host_stack = [("ec2-stack", ec2_stack_name, "control-plane EC2 CloudFormation stack")]
            if not interceptor_network and _named_environment() is not None:
                # the function is gone (an earlier run): its interfaces may not be
                interceptor_network = host_stack_interceptor_network(cfn, ec2_stack_name)
    if interceptor_network:
        # the interceptor sits behind the host stack's security group: wait for Lambda
        # to let go, then its role, then the stack
        targets.append(interceptor_network_target(interceptor_network))
        targets.extend(interceptor_role)
    if host_stack:
        targets.extend(host_stack)
        try:
            note_retained_principal_key(bs._client("kms", region), region)
        except Exception as exc:
            _note(f"could not look up the host stack's signing key "
                  f"({type(exc).__name__}); it is kept when the stack is deleted")

    # The memory stack imports launchpad-base's exports, so it must be deleted
    # (and waited on — see delete_target) before the base stack is even
    # attempted: discovered first, deleted first.
    try:
        bs.get_stack_outputs(region, mb.memory_stack_name())
        targets.append(
            (
                "cdk-stack",
                mb.memory_stack_name(),
                "memory substrate stack (OpenSearch domain, queue, Lambda)",
            )
        )
    except Exception:
        pass

    try:
        bs.get_stack_outputs(region)
        targets.append(
            ("cdk-stack", bs.base_stack_name(), "cloudformation stack + all resources")
        )
    except Exception:
        pass

    # The log groups of the stacks' own functions: found now, deleted once the stacks
    # that run those functions are gone (`main` moves them behind the domain stack).
    env_name = _named_environment()
    if env_name is not None:
        try:
            targets.extend(_stack_function_log_group_targets(bs._client("logs", region), env_name))
        except Exception as exc:
            _note(f"could not look for the log groups of the stacks' functions "
                  f"({type(exc).__name__}); kept")

    return targets


def _delete_role(iam, role_name: str) -> None:
    """Inline policies and managed-policy attachments first — IAM refuses to delete a role
    that still has either (the per-agent roles are inline-only today)."""
    for policy in iam.list_role_policies(RoleName=role_name)["PolicyNames"]:
        iam.delete_role_policy(RoleName=role_name, PolicyName=policy)
    attached = iam.list_attached_role_policies(RoleName=role_name).get("AttachedPolicies", [])
    for policy in attached:
        iam.detach_role_policy(RoleName=role_name, PolicyArn=policy["PolicyArn"])
    iam.delete_role(RoleName=role_name)


def _wait_targets_gone(control, gateway_id: str, timeout_s: int) -> None:
    """Targets were deleted just before the gateway; they linger as DELETING for
    a while and the gateway delete conflicts until they are gone. Bounded wait."""
    deadline = time.time() + timeout_s
    while gateway_api.list_gateway_targets(control, gateway_id):
        if time.time() >= deadline:
            print(f"  warning: gateway {gateway_id} still lists targets; deleting anyway")
            return
        # Deliberate polling interval; the deadline above bounds the loop.
        time.sleep(3)  # nosemgrep: arbitrary-sleep


def _delete_gateway(control, gateway_id: str) -> None:
    _wait_targets_gone(control, gateway_id, GATEWAY_TARGETS_GONE_TIMEOUT_S)
    for attempt in range(1, GATEWAY_DELETE_ATTEMPTS + 1):
        try:
            control.delete_gateway(gatewayIdentifier=gateway_id)
            return
        except Exception as exc:
            conflict = "ConflictException" in f"{type(exc).__name__}{exc}"
            if not conflict or attempt == GATEWAY_DELETE_ATTEMPTS:
                raise
            print(f"  gateway {gateway_id} busy ({attempt}/{GATEWAY_DELETE_ATTEMPTS}), retrying…")
            time.sleep(5)  # nosemgrep: arbitrary-sleep


def delete_runtime_log_groups(control, logs, runtime_id: str) -> None:
    """Wait for the runtime to be gone, delete its log groups, then settle —
    synchronously: this is a CLI, and the settle is bounded by ``LOG_GROUP_SETTLE_S``."""
    from app.deployer import teardown as agent_teardown

    def say(msg: str) -> None:
        print(f"  {msg}", flush=True)

    gone = runtime_api.wait_runtime_gone(
        control, runtime_id, timeout_s=RUNTIME_GONE_TIMEOUT_S, interval_s=3, sleeper=time.sleep
    )
    if not gone:
        say(f"runtime {runtime_id} still present after {RUNTIME_GONE_TIMEOUT_S}s — deleting "
            "its log groups anyway (the settle re-check catches a trailing flush)")
    deleted, errors = agent_teardown.delete_runtime_log_groups(logs, runtime_id, say)
    outcome = agent_teardown.settle_log_groups(
        logs, agent_teardown.runtime_log_group_prefix(runtime_id),
        schedule=LOG_GROUP_SETTLE_S, log=say, sleeper=time.sleep,
    )
    say(f"{len(deleted)} log group(s) deleted · settle: {outcome.summary()}")
    for error in errors:
        say(f"warning: {error}")


class NotThisEnvironmentsResource(ValueError):
    """A function, role or log group that is not provably this environment's was about to
    be deleted."""


def _require_own_lambda_resource(kind: str, identifier: str, tags: dict) -> None:
    """The check `delete_target` repeats right before it deletes, on the name and tags as
    they are NOW — the list it was handed is not trusted, and neither is the time since."""
    if kind == INTERCEPTOR_FUNCTION_KIND:
        own = identifier == policy_interceptor.function_name() and _is_managed(tags)
    elif kind == INTERCEPTOR_ROLE_KIND:
        own = identifier == policy_interceptor.role_name() and _is_managed(tags)
    elif kind == INTERCEPTOR_LOG_GROUP_KIND:
        own = identifier == policy_audit.gateway_log_group()
    elif kind == EVAL_FUNCTION_LOG_GROUP_KIND:
        own = owns_eval_resource(identifier, tags, EVAL_FUNCTION_LOG_GROUP_PREFIX)
    else:
        own = owns_eval_resource(identifier, tags)
    if _named_environment() is None or not own:
        raise NotThisEnvironmentsResource(
            f"{kind} {identifier} is not this environment's (its name or tags do not say "
            "so); not deleted"
        )


def delete_target(kind: str, identifier: str, region: str) -> None:
    if kind in STACK_KINDS and identifier in FROZEN_STACK_NAMES:
        raise FrozenEnvironmentError(
            f"{identifier} is a stack name without an environment name; no named "
            "environment owns it; not deleted"
        )
    control = bs._client("bedrock-agentcore-control", region)
    if kind == "gateway-target":
        gateway_id, target_id = identifier.split("/", 1)
        control.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
    elif kind == "gateway":
        _delete_gateway(control, identifier)
    elif kind == "oauth2-provider":
        control.delete_oauth2_credential_provider(name=identifier)
    elif kind == MODEL_CREDENTIAL_KIND:
        # checked again here: this branch never deletes a name that is not this
        # environment's, whatever list it was handed
        model_credential_names.require_own_credential_provider(identifier)
        try:
            control.delete_api_key_credential_provider(name=identifier)
        except control.exceptions.ResourceNotFoundException:
            pass
    elif kind == MODEL_KEY_PARAMETER_KIND:
        model_credential_names.require_own_ssm_parameter(identifier)
        ssm = bs._client("ssm", region)
        try:
            ssm.delete_parameter(Name=identifier)
        except ssm.exceptions.ParameterNotFound:
            pass
    elif kind in CONNECTION_KINDS:
        # the same second lock as the model credentials: never a name without this
        # environment's prefix, whatever list this was handed
        if not connection_names.owns_connection(identifier):
            raise model_credential_names.ForeignCredentialError(
                "Connection", identifier, connection_names.connection_glob())
        try:
            getattr(control, CONNECTION_KINDS[kind][1])(name=identifier)
        except control.exceptions.ResourceNotFoundException:
            pass
    elif kind in (INTERCEPTOR_FUNCTION_KIND, EVAL_FUNCTION_KIND):
        lam = bs._client("lambda", region)
        try:
            tags = lam.get_function(FunctionName=identifier).get("Tags") or {}
        except Exception as exc:
            if _missing(exc):
                return
            raise
        _require_own_lambda_resource(kind, identifier, tags)
        lam.delete_function(FunctionName=identifier)
    elif kind in (INTERCEPTOR_ROLE_KIND, EVAL_FUNCTION_ROLE_KIND):
        iam = bs._client("iam", region)
        try:
            tags = _role_tags(iam, identifier)
        except Exception as exc:
            if _missing(exc):
                return
            raise
        _require_own_lambda_resource(kind, identifier, tags)
        _delete_role(iam, identifier)
    elif kind in (INTERCEPTOR_LOG_GROUP_KIND, EVAL_FUNCTION_LOG_GROUP_KIND):
        logs = bs._client("logs", region)
        tags: dict = {}
        if kind == EVAL_FUNCTION_LOG_GROUP_KIND:
            group = next((g for g in _log_groups(logs, identifier)
                          if g.get("logGroupName") == identifier), None)
            if group is None:
                return
            tags = _log_group_tags(logs, group)
        _require_own_lambda_resource(kind, identifier, tags)
        try:
            logs.delete_log_group(logGroupName=identifier)
        except logs.exceptions.ResourceNotFoundException:
            pass
    elif kind == INTERCEPTOR_NETWORK_KIND:
        wait_interceptor_network_released(bs._client("ec2", region), identifier)
    elif kind == "agent-runtime":
        try:
            runtime_api.delete_runtime(control, identifier)
        except control.exceptions.ResourceNotFoundException:
            pass
    elif kind == LOG_GROUPS_KIND:
        delete_runtime_log_groups(control, bs._client("logs", region), identifier)
    elif kind == POLICY_LOG_GROUP_KIND:
        logs = bs._client("logs", region)
        try:
            logs.delete_log_group(logGroupName=identifier)
        except logs.exceptions.ResourceNotFoundException:
            pass
    elif kind == "agent-role":
        _delete_role(bs._client("iam", region), identifier)
    elif kind == STACK_FUNCTION_LOG_GROUP_KIND:
        # the second lock: only a name under one of this environment's stack names
        env_name = _named_environment()
        if env_name is None or not identifier.startswith(
                stack_function_log_group_prefixes(env_name)):
            raise NotThisEnvironmentsResource(
                f"{identifier} is not a log group of this environment's stack functions")
        logs = bs._client("logs", region)
        try:
            logs.delete_log_group(logGroupName=identifier)
        except logs.exceptions.ResourceNotFoundException:
            pass
    elif kind == "ec2-stack":
        cloudformation = bs._client("cloudformation", region)
        try:
            cloudformation.delete_stack(StackName=identifier)
        except Exception as exc:
            # scripts/deploy_cn.py turns termination protection on for the host stack and
            # its instance once they are complete. Teardown never turns it off: say what
            # stands in the way instead of passing CloudFormation's bare refusal on.
            if "TerminationProtection" not in str(exc):
                raise
            raise RuntimeError(
                f"{identifier} has termination protection on: the host holds the console's "
                "state. Teardown does not turn it off. To delete the host, first disable "
                "protection for the stack AND for its instance, explicitly "
                "(docs/cn/interfaces/deploy.md §12), then run teardown again. The host state "
                "stack (the data volume) is never deleted here."
            ) from None
        # Waited on: the stacks deleted next hold what the host used, and a host stack that
        # ends in DELETE_FAILED has to fail this run, not be found by the operator later.
        try:
            cloudformation.get_waiter("stack_delete_complete").wait(
                StackName=identifier, WaiterConfig=HOST_STACK_DELETE_WAITER_CONFIG
            )
        except Exception as exc:
            raise RuntimeError(
                f"{identifier} was not deleted: {host_stack_failure(cloudformation, identifier)}"
                f" ({type(exc).__name__})"
            ) from None
    elif kind == "cdk-stack" and (
        identifier == mb.memory_stack_name()
        or identifier.startswith(f"{MEMORY_DOMAIN_STACK_NAME}-")
    ):
        # Deleted (and waited on) via the raw CloudFormation API, not `cdk
        # destroy` — the base stack's deletion a moment later must not race a
        # memory-stack delete that CloudFormation itself still considers
        # in-flight (launchpad-base's exports are imported by this stack).
        # The environment's domain stack takes the same path: a waited raw delete
        # reports the ~10-minute domain deletion's outcome instead of returning early.
        cloudformation = bs._client("cloudformation", region)
        cloudformation.delete_stack(StackName=identifier)
        cloudformation.get_waiter("stack_delete_complete").wait(
            StackName=identifier, WaiterConfig=MEMORY_STACK_DELETE_WAITER_CONFIG
        )
    elif kind == "cdk-stack":
        # the same `--context env_name=<x>` as deploy, or the CDK app would
        # synthesize the *default* stack ids and not find `identifier` to destroy.
        subprocess.run(
            ["uv", "run", "cdk", "destroy", identifier, "--force", *bs.cdk_context_args()],
            cwd=REPO_ROOT / "infra",
            check=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--region", default=None, help="AWS region (default: settings)")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="list the resources that would be removed, delete nothing",
    )
    parser.add_argument(
        "--yes", action="store_true", help="confirm deletion (required to delete)"
    )
    parser.add_argument(
        "--env", required=True,
        help=(
            "the environment to tear down (required, no default; must equal "
            "LAUNCHPAD_ENV_NAME). An empty name is refused"
        ),
    )
    args = parser.parse_args()

    try:
        env_name = require_environment(args.env)
        ec2_stack_name = os.environ.get(EC2_STACK_NAME_ENV)
        if ec2_stack_name:
            require_stack_name(ec2_stack_name, env_name, source=EC2_STACK_NAME_ENV)
    except FrozenEnvironmentError as exc:
        print(f"teardown refused: {exc}", file=sys.stderr)
        return 2

    region = args.region or bs.get_settings().region
    targets = collect_targets(region)
    domain = memory_domain_target(region, env_name)
    if domain:
        targets.append(domain)
    # the log groups of the stacks' functions last: a handler logs while its stack is deleted
    targets.sort(key=lambda target: target[0] == STACK_FUNCTION_LOG_GROUP_KIND)
    note_host_state_stack(region, env_name)
    if not targets:
        print("nothing to tear down")
        return 0

    print(f"══ teardown targets of environment {env_name} (reverse creation order) ══")
    for kind, identifier, desc in targets:
        print(f"  [{kind}] {identifier} — {desc}")

    if args.dry_run or not args.yes:
        print("\ndry-run — nothing deleted (pass --yes to delete)")
        return 0

    failed: list[tuple[str, str, str]] = []
    network_held = False
    for kind, identifier, _ in targets:
        if network_held and kind in HELD_BY_INTERCEPTOR_NETWORK:
            # deleting the role would strand the interfaces; the stack cannot delete its
            # security group under them
            failed.append((kind, identifier, "not attempted: the policy interceptor's "
                           "network interfaces are still there"))
            print(f"skipping [{kind}] {identifier} — {failed[-1][2]}", flush=True)
            continue
        print(f"deleting [{kind}] {identifier}…", flush=True)
        try:
            delete_target(kind, identifier, region)
        except Exception as exc:  # keep going: the rest does not depend on this one
            print(f"  failed: {exc}")
            failed.append((kind, identifier, str(exc)))
            network_held = network_held or kind == INTERCEPTOR_NETWORK_KIND
    if failed:
        print(f"\nteardown NOT complete: {len(failed)} of {len(targets)} step(s) failed. "
              "Run it again once the cause is gone; what is deleted is skipped.",
              file=sys.stderr)
        for kind, identifier, why in failed:
            print(f"  [{kind}] {identifier}: {why}", file=sys.stderr)
        return 1
    print("teardown complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
