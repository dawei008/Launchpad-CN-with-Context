"""Shared pieces of the command-based items (1, 10, 11), the data tools and the runner (run.py)."""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
# The rule every script of the repository asks before it acts on a deployment: a prefix
# and an environment must be given, and neither may name a frozen live environment.
DEPLOY_TARGET = ROOT.parent / "scripts" / "lib" / "deploy_target.py"


def _deploy_target():
    spec = importlib.util.spec_from_file_location("deploy_target", DEPLOY_TARGET)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REFUSED = 2  # the exit status of a refusal in every script of the repository


def refuse(tool: str, reason: str) -> NoReturn:
    """Says why and stops with the status every script uses for a refusal."""
    print(f"ERROR: {tool}: refusing to run: {reason}.", file=sys.stderr)
    raise SystemExit(REFUSED)


def add_target_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prefix", required=True, help="resource prefix of the deployment (no default on purpose)")
    parser.add_argument("--env", required=True, help="environment name of the deployment (no default on purpose)")


def target_problem(prefix: str | None, env: str | None) -> str | None:
    """Why the deployment ``<prefix>-<env>`` must not be acted on (not named, frozen, not a name); None when it may."""
    return _deploy_target().target_refusal(prefix, env)


def console_parameter_problem(name: str | None, launchpad_env: str | None) -> str | None:
    """Why the SSM parameter ``name`` must not be read as the console administrator's password of
    the Launchpad environment ``launchpad_env``; None when it may.

    The frozen default environment's parameter carries no environment suffix, and nothing but
    the name tells the two apart: the name must end with ``-<launchpad_env>``, and the
    environment must not be a frozen one (the empty name is the default environment).
    """
    guard = _deploy_target().frozen_guard()
    try:
        frozen = guard.load()
    except (OSError, ValueError) as error:
        return f"the list of frozen environments cannot be read ({error})"
    if not launchpad_env or guard.launchpad_env_frozen(launchpad_env, frozen):
        return f"the Launchpad environment {launchpad_env!r} is not given or is a frozen live environment"
    if not re.fullmatch(r"[a-z][a-z0-9]{0,2}", launchpad_env):
        return (
            f"'{launchpad_env}' is not a Launchpad environment name"
            " (1 to 3 lower-case letters or digits, the first a letter)"
        )
    if not name or not name.endswith(f"-{launchpad_env}"):
        return (
            f"the parameter {name!r} does not end with '-{launchpad_env}': a name without the environment's "
            "suffix is the frozen default environment's"
        )
    return None


def require_target(args) -> None:
    """Stops a run that was pointed at no deployment, or at a frozen one, before its first call."""
    reason = target_problem(getattr(args, "prefix", None), getattr(args, "env", None))
    if reason:
        refuse("e2e-cn", reason)


def _runtime_name(arn: object) -> str | None:
    """The runtime name of an AgentCore runtime ARN (``…:runtime/<name>-<suffix>``), else None."""
    match = re.fullmatch(
        r"arn:[a-z-]+:bedrock-agentcore:[a-z0-9-]+:\d{12}:runtime/([A-Za-z][A-Za-z0-9_]*)-[A-Za-z0-9]+", str(arn)
    )
    return match.group(1) if match else None


def deployment_mismatch(runtime_config: object, prefix: str, env: str, region: str | None = None) -> str | None:
    """Why the web app that served ``runtime_config`` is not the deployment ``<prefix>-<env>``; None when it is.

    The runner is aimed by a URL and nothing else, and it creates and deletes namespaces and
    sources there. ``runtime-config.json`` is what the target says about itself: ``stage`` is
    its environment name, and the runtime ARNs carry ``<prefix>_<env>_`` in the runtime's
    name. A target that does not say both is not known to be the named deployment. With
    ``region`` (the runner is told it), the target must also say it is in that region: the
    AWS calls of the run go there.
    """
    if not isinstance(runtime_config, dict):
        return "its runtime-config.json is not a JSON object"
    stage = runtime_config.get("stage")
    if stage != env:
        return f"its runtime-config.json names the environment {stage!r}, not '{env}'"
    if region is not None and runtime_config.get("region") != region:
        return f"its runtime-config.json names the region {runtime_config.get('region')!r}, not '{region}'"
    names = {
        key: _runtime_name(runtime_config[key])
        for key in ("serveRuntimeArn", "mcpRuntimeArn")
        if runtime_config.get(key)
    }
    if not names:
        return "its runtime-config.json names no runtime, so the resource prefix of the deployment cannot be told"
    wanted = f"{prefix}_{env}_"
    for key, name in names.items():
        if name is None or not name.startswith(wanted):
            shown = name or "in an ARN that cannot be read"
            return f"its runtime-config.json names the runtime {shown} ({key}), not one of '{wanted}…'"
    return None


def origin_mismatch(base_url: str, overrides: dict[str, str | None]) -> str | None:
    """Why an endpoint override points away from the target that was checked; None when none does."""
    base = urlsplit(base_url)
    for name, value in overrides.items():
        if not value:
            continue
        other = urlsplit(value)
        if (other.scheme, other.netloc) != (base.scheme, base.netloc):
            return f"{name} is not on the target's origin ({base.scheme}://{base.netloc}), so it was not checked"
    return None


def teardown_namespace_problem(recorded: dict, listed: list[dict]) -> str | None:
    """Why the namespace a run recorded (``{"name", "id"}``) must not be archived and deleted,
    given every namespace the deployment lists (``{"name", "id"}`` each); None when it may.

    The pages find a namespace by its name, and the confirmation they ask for is that name. So
    the name alone must lead to the namespace the run made, and to no other:

    - exactly one listed namespace carries the name, and its id is the recorded one;
    - no other listed name contains it (a row is found by the text it contains).

    A recorded namespace that is not listed under its name or its id is gone already, which is
    not a problem: the caller has nothing to delete (``teardown_namespace_gone``).
    """
    name, ident = recorded.get("name"), recorded.get("id")
    if not name or not ident:
        return "the run's record names no namespace (name and id are both needed)"
    same_name = [r for r in listed if r.get("name") == name]
    if len(same_name) > 1:
        return f"{len(same_name)} namespaces are named '{name}'"
    if same_name and same_name[0].get("id") != ident:
        return f"the namespace named '{name}' is {same_name[0].get('id')}, not the {ident} this run created"
    elsewhere = [r for r in listed if r.get("id") == ident and r.get("name") != name]
    if elsewhere:
        return f"the namespace {ident} this run created is now named '{elsewhere[0].get('name')}', not '{name}'"
    containing = sorted(str(r.get("name")) for r in listed if r.get("name") != name and name in str(r.get("name")))
    if same_name and containing:
        return (
            f"other namespaces' names contain '{name}' ({', '.join(containing)}): the pages could not tell them apart"
        )
    return None


def teardown_namespace_gone(recorded: dict, listed: list[dict]) -> bool:
    """Whether the deployment lists neither the recorded name nor the recorded id any more."""
    return not any(r.get("name") == recorded.get("name") or r.get("id") == recorded.get("id") for r in listed)


def not_local(base_url: str) -> str | None:
    """Why ``base_url`` is not a realm on this host; None when it is a loopback address."""
    host = urlsplit(base_url).hostname or ""
    if host == "localhost":
        return None
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        pass  # a name: 127.example.com is not this host
    return f"E2E_BASE_URL is '{host}', not this host: the tool is for a throwaway local realm only"


def require_same_deployment(cfg, args, fetch) -> None:
    """Stops the runner unless the target at ``cfg.base_url`` says it is ``<prefix>-<env>``.

    ``fetch(cfg)`` returns the target's runtime-config.json. Called before the browser opens:
    nothing has been created, changed or deleted yet. A target that cannot be asked is refused.
    """
    overrides = {
        "E2E_API_URL": getattr(cfg, "api_url", None),
        "E2E_MCP_URL": getattr(cfg, "mcp_url", None),
        "E2E_OIDC_ISSUER": getattr(cfg, "oidc_issuer", None),
    }
    reason = origin_mismatch(cfg.base_url, overrides)
    if reason is None:
        try:
            runtime_config = fetch(cfg)
        except Exception as error:  # noqa: BLE001 - whatever stopped the question, the answer is unknown
            reason = (
                f"the target could not be asked which deployment it is ({type(error).__name__}: {str(error)[:200]})"
            )
        else:
            reason = deployment_mismatch(runtime_config, args.prefix, args.env, getattr(args, "region", None))
            if reason:
                reason = f"{cfg.base_url} is not the deployment '{args.prefix}-{args.env}': {reason}"
    if reason:
        refuse("e2e-cn", reason)


def data_target_problem(prefix: str | None, database: str | None = None, bucket: str | None = None) -> str | None:
    """Why a data tool must not touch `database` / `bucket` for the deployment `prefix`; None when it may.

    The account holds the fixtures of more than one deployment and nothing but their
    names tells them apart. So a tool that creates, tags or deletes fixtures is told the
    deployment's prefix, a prefix of a frozen live environment or of its family is refused,
    and the fixtures must carry the prefix: the Glue database `<prefix>_...`, the bucket
    `<prefix>-...`.
    """
    reason = _deploy_target().prefix_refusal(prefix)
    if reason:
        return reason
    stem = f"{prefix}_"  # a deployable prefix has no '-' or '_' of its own
    if database is not None and not database.startswith(stem):
        return (
            f"the Glue database '{database}' is not one of the deployment '{prefix}' "
            f"(its name does not start with '{stem}'), so it may be another deployment's"
        )
    if bucket is not None and not bucket.startswith(f"{prefix}-"):
        return (
            f"the bucket '{bucket}' is not one of the deployment '{prefix}' "
            f"(its name does not start with '{prefix}-'), so it may be another deployment's"
        )
    return None


def base_parser(description: str, aws: bool = True) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=description)
    if aws:
        p.add_argument("--profile", required=True, help="AWS CLI profile to use (no default on purpose)")
        p.add_argument("--region", required=True, help="AWS region, e.g. cn-northwest-1")
        add_target_arguments(p)
    p.add_argument("--run-id", default=os.environ.get("E2E_RUN_ID") or time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    return p


def cfg_for(args, target: str) -> SimpleNamespace:
    if hasattr(args, "prefix"):  # an item on a deployment (base_parser with aws=True)
        require_target(args)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", args.run_id):
        raise SystemExit("--run-id: lower-case letters, digits and '-' only")
    from . import config  # the one rule for where evidence goes: given, and outside every checkout

    evidence = config.evidence_base() / args.run_id
    return SimpleNamespace(
        run_id=args.run_id, evidence_dir=evidence, base_url=target, login="n/a", tls="n/a", ns_language="n/a"
    )


def session(args):
    require_target(args)
    import boto3

    return boto3.Session(profile_name=args.profile, region_name=args.region)


def partition_of(region: str) -> str:
    return "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"
