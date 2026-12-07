#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""Build the deployment config a deployment with the self-hosted identity provider needs.

The CDK app reads SSM ``/<prefix>/config`` at synth. With ``self_hosted_idp`` it needs
``oidcSettings`` there, taken from the identity stack as deployed (the issuer is on the
entry's Elastic IP, the key address is inside the VPC). So the deployment has two phases:

    scripts/deploy.sh <env> --phase 1                       # network, eni-warm, identity
    scripts/cn_deploy_config.py --prefix <prefix> --env <env> --models models.json --write
    scripts/deploy.sh <env> --phase 2                       # everything

The deployment is named explicitly: ``--env``, and ``--prefix`` or ``SCL_PREFIX``. Neither
has a default, and a frozen live environment is refused (``platform/guard/frozen-environments.json``):
``/<prefix>/config`` is named by the prefix alone, so a wrong prefix overwrites another
deployment's config.

This script reads the identity stack's outputs, builds ``idpType`` / ``oidcSettings`` /
``claimsMappings`` (docs/cn/interfaces/idp.md §3), adds the model names from ``--models``
(a JSON object with the keys of docs/cn/interfaces/model-provider.md §4; the names are
the gateway's and are not kept in this repository), keeps every other key the parameter
already holds, and prints the result. ``--write`` stores it; without it nothing is written.

``--check`` writes and prints no config. It compares the stored ``oidcSettings`` with the
identity stack as deployed, and the addresses this deploy is given with the ones that stack
is deployed with. The parameter belongs to no stack and survives ``destroy.sh``; a
redeployment on another address would otherwise deploy every token verifier with the old
issuer, and every login would fail without any error at synth or deploy. ``deploy.sh``
runs it before any phase other than 1.

``--check-addresses`` is the second half alone, for phase 1, which deploys the identity
stack itself. The stack allocates no address: the entry's Elastic IP and the Launchpad
console's origin come from the addresses stack (``platform/addresses``) as
``SCL_ENTRY_EIP_ALLOCATION_ID`` / ``SCL_ENTRY_IP_ADDRESS`` / ``SCL_LAUNCHPAD_ORIGIN``, and
they never change for an environment. Given other values than the deployed stack has (the
variables file of another environment, say), a deploy would silently move the entry, and
with it the issuer, both certificates and the registered redirect URI; this refuses it.
Both checks only read. A variable that is not set is not compared: the app itself refuses
to synthesize without all three.

Both checks also compare the generation of the entry's certificate authority this deploy
asks for (``SCL_ENTRY_CA_GENERATION``, ``1`` when unset) with the one the identity stack is
deployed with (its output ``EntryCaGeneration``; ``1`` for a stack that has no such output).
Another generation replaces the authority, and every client has imported its certificate:
that is refused unless ``SCL_ENTRY_CA_REPLACE_CONFIRM`` names the generation asked for.
Renewing the server certificates (``SCL_ENTRY_CERTIFICATE_GENERATION``) is not compared:
clients keep the CA they have.

A deployment that signs in at an OpenID Connect provider somebody else runs
(``SCL_IDENTITY_PROVIDER=external``; docs/cn/interfaces/external-idp.md) has no identity
provider of its own to read the settings from. They are given, and stored before phase 1:

    scripts/cn_deploy_config.py --env <env> --external-provider provider.json --models models.json --write

The provider file holds the issuer and the names (``scripts/lib/cn_external_idp.py``); the
key address and the address that answers for a token are read from the provider's discovery
document. The checks then compare what is stored with that shape instead of with the
identity stack, and both refuse a deploy that would change which of the two kinds of
provider a deployed environment has. Without the variable everything is as described above.

Both checks first compare how this deploy gets its VPC with how the environment was deployed.
An environment is deployed into a VPC it is handed by ID (``SCL_VPC_ID`` and the variables that
describe the VPC); one whose network stack owns its VPC is deployed without ``SCL_VPC_ID``.
Which of the two a deployed environment is, is read from its network stack: whether its
resources include an ``AWS::EC2::VPC``. A deploy of the other kind is refused: without the
variable CloudFormation would create a second VPC and replace every security group, with it
it would delete the VPC the environment runs in. No network stack yet, nothing to compare.

It holds no secret: the model gateway's address and key secret are CDK context
(``SCL_LLM_BASE_URL``, ``SCL_LLM_API_KEY_SECRET_ARN``), not part of this parameter.

Exit status: 0 printed (and written with ``--write``), or ``--check`` found no mismatch;
1 something is missing or wrong (nothing is written); 2 usage error, or no deployment
was named, or a frozen one.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

import cn_bundled_idp  # noqa: E402
import cn_external_idp  # noqa: E402
from deploy_target import target_refusal  # noqa: E402

# What the identity stack is handed and publishes back: (variable, stack output, what it is).
ADDRESS_INPUTS = (
    ("SCL_ENTRY_IP_ADDRESS", "EntryIpAddress", "the entry's address"),
    ("SCL_ENTRY_EIP_ALLOCATION_ID", "EntryAllocationId", "the entry's allocation"),
    ("SCL_LAUNCHPAD_ORIGIN", "LaunchpadOrigin", "the Launchpad console's origin"),
)

# The generation of the entry's certificate authority: the variable a deploy is given, the
# output the identity stack publishes it under, the variable that confirms a replacement,
# and the generation of a deployment that never named one (infra: entry-certificate.ts).
CA_GENERATION_VARIABLE = "SCL_ENTRY_CA_GENERATION"
CA_GENERATION_OUTPUT = "EntryCaGeneration"
CA_REPLACE_CONFIRM_VARIABLE = "SCL_ENTRY_CA_REPLACE_CONFIRM"
FIRST_GENERATION = "1"
# The identity provider a deployment signs in at: the one deployed with the product (the default), or an
# OpenID Connect provider somebody else runs. The variable a deploy is given, and the output by which a
# deployed identity stack says which of the two it was deployed with (infra: identity-stack.ts).
PROVIDER_VARIABLE = "SCL_IDENTITY_PROVIDER"
BUNDLED, EXTERNAL = "bundled", "external"
EXTERNAL_OUTPUT = "IdentityProvider"
BUNDLED_OUTPUT = "InitializerFunctionName"
# Whose VPC a deployment is in: the variable that names a VPC to deploy into, and the resource by which a
# deployed network stack shows that it owns its VPC instead (infra: network-stack.ts). A resource in one of
# these states is not there: its stack never created it, or has deleted it.
VPC_VARIABLE = "SCL_VPC_ID"
VPC_RESOURCE = "AWS::EC2::VPC"
ABSENT_STATES = ("CREATE_FAILED", "DELETE_COMPLETE")
# The variables that describe the VPC named by VPC_VARIABLE (scripts/lib/cdk-context.sh).
VPC_DESCRIPTION_VARIABLES = (
    "SCL_VPC_CIDR_BLOCK",
    "SCL_VPC_AZS",
    "SCL_VPC_PUBLIC_SUBNET_IDS",
    "SCL_VPC_PRIVATE_SUBNET_IDS",
    "SCL_EXECUTE_API_VPC_ENDPOINT_ID",
)
# The role an administrators' group is mapped to, whichever provider the group is of.
ADMIN_ROLE = "platform-admin"
# The bundled provider's names, kept under the names tests and callers know them by.
CLIENT_ID = cn_bundled_idp.CLIENT_ID
MCP_CLIENT_ID = cn_bundled_idp.MCP_CLIENT_ID
GROUP_CLAIM = cn_bundled_idp.GROUP_CLAIM
ADMIN_MAPPING = {"groupValue": cn_bundled_idp.ADMIN_GROUP, "mappedRoles": [ADMIN_ROLE]}

# Keys a models file may hold; the first five are required for a provider other than Bedrock.
REQUIRED_MODEL_KEYS = (
    "bedrockLlmModelId",
    "bedrockInductionLlmModelId",
    "bedrockChatModelId",
    "bedrockGroundingLlmModelId",
    "bedrockEmbedModelId",
)
OPTIONAL_MODEL_KEYS = ("bedrockEmbedDimensions", "allowedOverrideModels")


def validate_models(models: dict[str, Any]) -> dict[str, Any]:
    """A models file holds model keys only, each with a value."""
    allowed = set(REQUIRED_MODEL_KEYS) | set(OPTIONAL_MODEL_KEYS)
    unknown = sorted(set(models) - allowed)
    if unknown:
        raise ValueError(f"the models file may only hold {sorted(allowed)}; it also has {unknown}")
    empty = [key for key in REQUIRED_MODEL_KEYS if key in models and not str(models[key]).strip()]
    if empty:
        raise ValueError(f"the models file has an empty value for {empty}")
    # The app joins this list into one runtime variable; anything but a list of
    # model names would fail, or mislead, at synth.
    overrides = models.get("allowedOverrideModels")
    if overrides is not None and not (
        isinstance(overrides, list) and all(isinstance(m, str) and m.strip() and "," not in m for m in overrides)
    ):
        raise ValueError("allowedOverrideModels must be a list of model names (non-empty strings without a comma)")
    dimensions = models.get("bedrockEmbedDimensions")
    if dimensions is not None and not (
        isinstance(dimensions, int) and not isinstance(dimensions, bool) and dimensions > 0
    ):
        raise ValueError("bedrockEmbedDimensions must be a positive whole number")
    return models


def _with_admin_mapping(existing: dict[str, Any], admin_group: str) -> list[dict[str, Any]]:
    """``claimsMappings``: the administrators' group always maps to platform-admin.

    Roles an operator added to that mapping are kept, and so is every other mapping.
    """
    existing_mappings = existing.get("claimsMappings") or []
    mappings = [m for m in existing_mappings if m.get("groupValue") != admin_group]
    admin_roles = [ADMIN_ROLE]
    for mapping in existing_mappings:
        if mapping.get("groupValue") == admin_group:
            admin_roles += [role for role in mapping.get("mappedRoles") or [] if role not in admin_roles]
    return [*mappings, {"groupValue": admin_group, "mappedRoles": admin_roles}]


def build_config(outputs: dict[str, str], *, existing: dict[str, Any], models: dict[str, Any]) -> dict[str, Any]:
    """The parameter value: what is there, the model names, and the bundled identity provider's settings."""
    settings = cn_bundled_idp.oidc_settings(outputs)
    built = dict(existing)
    built.update(validate_models(models))
    built["idpType"] = "OIDC"
    built["oidcSettings"] = settings
    built["claimsMappings"] = _with_admin_mapping(existing, cn_bundled_idp.ADMIN_GROUP)
    return built


def build_external_config(
    provider: dict[str, Any], discovery: dict[str, Any], *, existing: dict[str, Any], models: dict[str, Any]
) -> dict[str, Any]:
    """The parameter value for an external provider: what is there, the model names, and that provider's settings.

    ``provider`` is the provider file, ``discovery`` the provider's discovery document. No stack is read:
    nothing of these settings is this deployment's to derive.
    """
    settings = cn_external_idp.oidc_settings(provider, discovery)
    built = dict(existing)
    built.update(validate_models(models))
    built["idpType"] = "OIDC"
    built["oidcSettings"] = settings
    # A mapping left from the bundled provider's group would make a group of that name an administrator here.
    kept = {
        **existing,
        "claimsMappings": [
            m
            for m in existing.get("claimsMappings") or []
            if m.get("groupValue") != cn_bundled_idp.ADMIN_GROUP or provider["adminGroup"] == cn_bundled_idp.ADMIN_GROUP
        ],
    }
    built["claimsMappings"] = _with_admin_mapping(kept, provider["adminGroup"].strip())
    return built


def missing_model_keys(built: dict[str, Any]) -> list[str]:
    return [key for key in REQUIRED_MODEL_KEYS if not str(built.get(key) or "").strip()]


def check_config(
    stored: dict[str, Any], outputs: dict[str, str] | None, *, entry_address: str = "", provider: str = BUNDLED
) -> list[str]:
    """Why the stored ``oidcSettings`` must not be deployed with; empty when they may.

    ``outputs`` are the deployed identity stack's outputs, ``None`` when there is no such
    stack. ``entry_address`` is the entry's address this deploy is given, empty when it is
    given none. ``provider`` is the identity provider this deploy is for.
    """
    oidc = stored.get("oidcSettings")
    if oidc is not None and not isinstance(oidc, dict):
        return ["oidcSettings is not an object; the app cannot read an issuer from it"]
    if provider == EXTERNAL:
        if not oidc:
            # Unlike the bundled provider's, these are nobody's to derive: without them nothing synthesizes.
            return [
                f"there are no oidcSettings, and this deploy says the identity provider is external "
                f"({PROVIDER_VARIABLE}={EXTERNAL}): its issuer and names must be stored first"
            ]
        return cn_external_idp.stored_problems(oidc, entry_address=entry_address)
    if not oidc:
        # Nothing stored: the app synthesizes stand-ins and blocks the stacks itself.
        return []
    return cn_bundled_idp.stored_problems(oidc, outputs, entry_address=entry_address)


def provider_switch_problem(outputs: dict[str, str] | None, provider: str) -> str | None:
    """Why this deploy would change which identity provider a deployed environment has; ``None`` when not.

    ``outputs`` are the deployed identity stack's outputs, ``None`` when there is no such stack (a first
    deployment chooses freely). The bundled provider holds every account of the environment: a deploy
    that says ``external`` would remove it. The other way round a deploy would create an empty provider
    beside the one everybody signs in at.
    """
    if outputs is None:
        return None
    deployed = EXTERNAL if outputs.get(EXTERNAL_OUTPUT) == EXTERNAL else BUNDLED if outputs.get(BUNDLED_OUTPUT) else ""
    if not deployed or deployed == provider:
        return None
    return (
        f"this deploy says the identity provider is {provider} ({PROVIDER_VARIABLE}), "
        f"but the identity stack is deployed with the {deployed} one"
    )


def vpc_ownership_problem(resources: list[tuple[str, str]] | None, vpc_id: str) -> str | None:
    """Why this deploy would move a deployed environment between a VPC of its own and one it is handed.

    ``resources`` are the deployed network stack's resources as (type, status), ``None`` when there is no
    such stack; ``vpc_id`` is the VPC this deploy names (``SCL_VPC_ID``), empty when it names none. A stack
    none of whose resources is there (a first deployment that failed and was rolled back) decides nothing:
    the next deploy creates it anew.
    """
    present = [kind for kind, status in resources or [] if status not in ABSENT_STATES]
    if not present:
        return None
    owns = VPC_RESOURCE in present
    if owns and vpc_id:
        return (
            f"this deploy names a VPC to deploy into ({VPC_VARIABLE}={vpc_id}), "
            "but the network stack owns the VPC this environment runs in"
        )
    if not owns and not vpc_id:
        return (
            f"this deploy names no VPC ({VPC_VARIABLE} is not set), "
            "but the network stack is deployed into a VPC it does not own"
        )
    return None


def address_problems(outputs: dict[str, str] | None, given: dict[str, str]) -> list[str]:
    """Why this deploy would move the identity stack to other addresses; empty when it would not.

    ``outputs`` are the deployed identity stack's outputs, ``None`` when there is no such
    stack (a first deployment: nothing to move). ``given`` holds this deploy's values by
    variable name. A value that is not given, or that the stack does not publish, is not
    compared: the app refuses to synthesize without the three, and a stack can lack the
    Launchpad origin's output.
    """
    problems: list[str] = []
    for variable, output, what in ADDRESS_INPUTS:
        wanted = (given.get(variable) or "").strip()
        deployed = ((outputs or {}).get(output) or "").strip()
        if wanted and deployed and wanted != deployed:
            problems.append(
                f"this deploy is told {what} is {wanted} ({variable}), "
                f"but the identity stack is deployed with {deployed}"
            )
    return problems


def authority_generations(outputs: dict[str, str] | None, given: dict[str, str]) -> tuple[str, str]:
    """(the CA generation the identity stack is deployed with, the one this deploy asks for).

    A stack that publishes no generation has the first one. A deploy that is given none
    asks for the first one - which is how
    a variables file that lost its line would silently take a replaced authority back.
    """
    deployed = ((outputs or {}).get(CA_GENERATION_OUTPUT) or "").strip() or FIRST_GENERATION
    wanted = (given.get(CA_GENERATION_VARIABLE) or "").strip() or FIRST_GENERATION
    return deployed, wanted


def authority_problem(outputs: dict[str, str] | None, given: dict[str, str]) -> str | None:
    """Why this deploy would replace the entry's certificate authority unasked; ``None`` when it would not.

    ``outputs`` are the deployed identity stack's outputs, ``None`` when there is no such
    stack (a first deployment creates the authority; nothing is replaced). A deploy whose
    generation is the deployed one keeps the authority. Any other generation replaces it -
    or, for the generation it replaced, puts the old one back - and is refused unless
    ``SCL_ENTRY_CA_REPLACE_CONFIRM`` names exactly the generation asked for: a confirmation
    left over from an earlier replacement confirms nothing.
    """
    if outputs is None:
        return None
    deployed, wanted = authority_generations(outputs, given)
    if wanted == deployed:
        return None
    if (given.get(CA_REPLACE_CONFIRM_VARIABLE) or "").strip() == wanted:
        return None
    asked = (
        f"{CA_GENERATION_VARIABLE}={wanted}"
        if (given.get(CA_GENERATION_VARIABLE) or "").strip()
        else f"no {CA_GENERATION_VARIABLE}, which means generation {wanted}"
    )
    return (
        f"this deploy asks for generation {wanted} of the entry's certificate authority ({asked}), "
        f"but the identity stack is deployed with generation {deployed}"
    )


def _deployed_addresses(outputs: dict[str, str] | None) -> str:
    """The deployed stack's addresses as the variables to deploy with."""
    deployed = outputs or {}
    return " ".join(f"{variable}={deployed[output]}" for variable, output, _ in ADDRESS_INPUTS if deployed.get(output))


def _aws(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["aws", *arguments], capture_output=True, text=True, check=False)


def _stack_outputs(stack: str, region: str) -> dict[str, str]:
    result = _aws(
        "cloudformation", "describe-stacks", "--stack-name", stack, "--region", region,
        "--query", "Stacks[0].Outputs", "--output", "json",
    )  # fmt: skip
    if result.returncode != 0:
        raise RuntimeError(f"cannot read the outputs of {stack} in {region}: {result.stderr.strip()}")
    return {item["OutputKey"]: item["OutputValue"] for item in json.loads(result.stdout.strip() or "[]") or []}


def _stack_outputs_or_none(stack: str, region: str) -> dict[str, str] | None:
    """The stack's outputs, or ``None`` when CloudFormation says there is no such stack."""
    try:
        return _stack_outputs(stack, region)
    except RuntimeError as error:
        if "does not exist" in str(error):
            return None
        raise


def _stack_resources_or_none(network_stack: str, region: str) -> list[tuple[str, str]] | None:
    """The stack's resources as (type, status), or ``None`` when CloudFormation says there is no such stack."""
    result = _aws(
        "cloudformation", "list-stack-resources", "--stack-name", network_stack, "--region", region,
        "--query", "StackResourceSummaries[].[ResourceType,ResourceStatus]", "--output", "json",
    )  # fmt: skip
    if result.returncode != 0:
        if "does not exist" in result.stderr:
            return None
        raise RuntimeError(f"cannot read the resources of {network_stack} in {region}: {result.stderr.strip()}")
    listed = json.loads(result.stdout.strip() or "[]")
    return [(str(row[0]), str(row[1])) for row in listed if isinstance(row, list) and len(row) == 2]


def _refuses_vpc_ownership_change(args: argparse.Namespace, network_stack: str) -> bool:
    """Whether this deploy is refused for the VPC it would give the environment; the reason is printed."""
    try:
        problem = vpc_ownership_problem(_stack_resources_or_none(network_stack, args.region), args.vpc_id.strip())
    except (ValueError, RuntimeError) as error:
        print(f"cn-deploy-config: {error}", file=sys.stderr)
        return True
    if not problem:
        return False
    print(f"cn-deploy-config: {network_stack} would get another VPC: {problem}", file=sys.stderr)
    print(
        "cn-deploy-config: an environment stays in the VPC it was deployed into, and gets it the same way on "
        f"every deploy. One whose network stack owns its VPC is deployed without {VPC_VARIABLE} (and with the "
        f"SCL_VPC_CIDR it was created with, if any): given {VPC_VARIABLE}, CloudFormation would delete that VPC "
        "with its subnets and endpoints and replace every security group. One that was deployed into a VPC it "
        f"was handed is deployed with {VPC_VARIABLE} and the variables that describe that VPC "
        f"({', '.join(VPC_DESCRIPTION_VARIABLES)}): without them CloudFormation would create a second VPC and "
        "replace every security group. Either change fails halfway, against everything that runs in the old "
        "subnets and groups. Deploy with the variables this environment was deployed with.",
        file=sys.stderr,
    )
    return True


def _given_addresses(args: argparse.Namespace) -> dict[str, str]:
    return {
        "SCL_ENTRY_IP_ADDRESS": args.entry_address or "",
        "SCL_ENTRY_EIP_ALLOCATION_ID": args.entry_allocation_id or "",
        "SCL_LAUNCHPAD_ORIGIN": args.launchpad_origin or "",
    }


def _report_moved_addresses(problems: list[str], outputs: dict[str, str] | None, stack: str) -> None:
    for problem in problems:
        print(f"cn-deploy-config: {stack} would be moved: {problem}", file=sys.stderr)
    print(
        "cn-deploy-config: the entry's address is part of the token issuer and of the certificates, and the "
        "Launchpad origin is a registered redirect URI: deploying now would break every login. An environment's "
        "addresses never change; they are the addresses stack's (platform/addresses). Deploy with the variables "
        f"`addresses.py vars` wrote for this environment: {_deployed_addresses(outputs)}",
        file=sys.stderr,
    )


def _given_authority(args: argparse.Namespace) -> dict[str, str]:
    return {
        CA_GENERATION_VARIABLE: args.entry_ca_generation or "",
        CA_REPLACE_CONFIRM_VARIABLE: args.entry_ca_replace_confirm or "",
    }


def _report_replaced_authority(problem: str, outputs: dict[str, str] | None, given: dict[str, str], stack: str) -> None:
    deployed, wanted = authority_generations(outputs, given)
    print(f"cn-deploy-config: {stack} would get another certificate authority: {problem}", file=sys.stderr)
    print(
        "cn-deploy-config: the authority's certificate is what every client imported. Deployed with another one, "
        "from that moment: every browser warns at the entry and at the Launchpad console until its user imports "
        "the new CA certificate; MCP clients and scripts that were given the CA file fail to connect until they are "
        "given the new one; the Launchpad host can neither sign anybody in nor reach COA's pages until the new CA "
        "certificate is written to it by hand and it has fetched its new server certificate. Renewing the server "
        f"certificates needs none of this: change SCL_ENTRY_CERTIFICATE_GENERATION and leave the authority alone. "
        f"To keep the authority, deploy with {CA_GENERATION_VARIABLE}={deployed}. To replace it deliberately, "
        f"deploy with {CA_GENERATION_VARIABLE}={wanted} and {CA_REPLACE_CONFIRM_VARIABLE}={wanted} "
        "(docs/cn/interfaces/entry.md §3 has the steps that follow).",
        file=sys.stderr,
    )


def _report_switched_provider(problem: str, stack: str) -> None:
    print(f"cn-deploy-config: {stack} would get another identity provider: {problem}", file=sys.stderr)
    print(
        "cn-deploy-config: an environment keeps the identity provider it was first deployed with. The one deployed "
        "with the product holds every account, client and session of the environment; deploying as external would "
        "remove it, and deploying as bundled over an external one would put an empty provider beside the one "
        f"everybody signs in at. Deploy with the {PROVIDER_VARIABLE} this environment was deployed with (unset "
        f"means {BUNDLED}).",
        file=sys.stderr,
    )


def _check_addresses(args: argparse.Namespace, stack: str) -> int:
    """Phase 1: the addresses this deploy is given against the identity stack it is about to update."""
    try:
        outputs = _stack_outputs_or_none(stack, args.region)
    except RuntimeError as error:
        print(f"cn-deploy-config: {error}", file=sys.stderr)
        return 1
    if outputs is None:
        print(f"cn-deploy-config: there is no identity stack {stack} yet; no address to compare")
        return 0
    switched = provider_switch_problem(outputs, args.identity_provider)
    if switched:
        _report_switched_provider(switched, stack)
        return 1
    problems = address_problems(outputs, _given_addresses(args))
    if problems:
        _report_moved_addresses(problems, outputs, stack)
        return 1
    replaced = authority_problem(outputs, _given_authority(args))
    if replaced:
        _report_replaced_authority(replaced, outputs, _given_authority(args), stack)
        return 1
    print(f"cn-deploy-config: the addresses this deploy is given are the identity stack {stack}'s")
    return 0


def _check(args: argparse.Namespace, parameter: str, stack: str) -> int:
    try:
        stored = _existing_config(parameter, args.region)
        outputs = _stack_outputs_or_none(stack, args.region)
        problems = check_config(
            stored, outputs, entry_address=(args.entry_address or "").strip(), provider=args.identity_provider
        )
    except (ValueError, RuntimeError) as error:
        print(f"cn-deploy-config: {error}", file=sys.stderr)
        return 1
    switched = provider_switch_problem(outputs, args.identity_provider)
    if switched:
        _report_switched_provider(switched, stack)
        return 1
    if problems and args.identity_provider == EXTERNAL:
        for problem in problems:
            print(f"cn-deploy-config: {parameter} is not an external provider's: {problem}", file=sys.stderr)
        print(
            "cn-deploy-config: store the provider's settings first: scripts/cn_deploy_config.py "
            f"--env {args.env} --external-provider <file> --models <file> --write "
            "(docs/cn/interfaces/external-idp.md).",
            file=sys.stderr,
        )
        return 1
    if problems:
        for problem in problems:
            print(f"cn-deploy-config: {parameter} does not fit {stack}: {problem}", file=sys.stderr)
        print(
            "cn-deploy-config: deploying now would give every token verifier an issuer nobody serves. "
            f"Deploy phase 1 (scripts/deploy.sh {args.env} --phase 1) with this environment's addresses "
            "(SCL_ENTRY_EIP_ALLOCATION_ID, SCL_ENTRY_IP_ADDRESS, SCL_LAUNCHPAD_ORIGIN, from the addresses stack), "
            f"then store the settings with scripts/cn_deploy_config.py --env {args.env} --models <file> --write.",
            file=sys.stderr,
        )
        return 1
    moved = address_problems(outputs, _given_addresses(args))
    if moved:
        _report_moved_addresses(moved, outputs, stack)
        return 1
    replaced = authority_problem(outputs, _given_authority(args))
    if replaced:
        _report_replaced_authority(replaced, outputs, _given_authority(args), stack)
        return 1
    if stored.get("oidcSettings") in (None, {}):
        print(f"cn-deploy-config: {parameter} holds no oidcSettings; nothing to compare")
    elif args.identity_provider == EXTERNAL:
        print(f"cn-deploy-config: {parameter} holds an external identity provider's settings")
    else:
        print(f"cn-deploy-config: the issuer in {parameter} matches the identity stack {stack}")
    return 0


def _existing_config(parameter: str, region: str) -> dict[str, Any]:
    result = _aws(
        "ssm", "get-parameter", "--name", parameter, "--with-decryption", "--region", region,
        "--query", "Parameter.Value", "--output", "text",
    )  # fmt: skip
    if result.returncode != 0:
        if "ParameterNotFound" in result.stderr:
            return {}
        raise RuntimeError(f"cannot read {parameter} in {region}: {result.stderr.strip()}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{parameter} does not hold JSON ({error}); it is left as it is") from error
    if not isinstance(value, dict):
        raise RuntimeError(f"{parameter} does not hold a JSON object; it is left as it is")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", help="deployment environment (required, no default)")
    parser.add_argument(
        "--prefix", default=os.environ.get("SCL_PREFIX"), help="resource prefix (required: this or SCL_PREFIX)"
    )
    parser.add_argument("--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"))
    parser.add_argument("--models", type=Path, help="JSON file with the model names (model-provider.md §4)")
    parser.add_argument("--write", action="store_true", help="store the value in SSM (default: print only)")
    parser.add_argument(
        "--identity-provider",
        default=(os.environ.get(PROVIDER_VARIABLE) or "").strip() or BUNDLED,
        help=f"the identity provider this deployment signs in at: {BUNDLED} (default) or {EXTERNAL} "
        f"(default {PROVIDER_VARIABLE})",
    )
    parser.add_argument(
        "--external-provider",
        type=Path,
        help=f"with {PROVIDER_VARIABLE}={EXTERNAL}: JSON file with the provider's issuer and names "
        "(docs/cn/interfaces/external-idp.md); the settings are built from it and the provider's discovery "
        "document, and no stack is read",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare the stored oidcSettings with the identity stack; print and write no config",
    )
    parser.add_argument(
        "--check-addresses",
        action="store_true",
        help="compare only the addresses this deploy is given with the identity stack's (phase 1); read-only",
    )
    parser.add_argument(
        "--entry-address",
        default=os.environ.get("SCL_ENTRY_IP_ADDRESS") or "",
        help="with a check: the entry's Elastic IP address this deploy is given (default SCL_ENTRY_IP_ADDRESS)",
    )
    parser.add_argument(
        "--entry-allocation-id",
        default=os.environ.get("SCL_ENTRY_EIP_ALLOCATION_ID") or "",
        help="with a check: the allocation of that address (default SCL_ENTRY_EIP_ALLOCATION_ID)",
    )
    parser.add_argument(
        "--launchpad-origin",
        default=os.environ.get("SCL_LAUNCHPAD_ORIGIN") or "",
        help="with a check: the Launchpad console's origin this deploy is given (default SCL_LAUNCHPAD_ORIGIN)",
    )
    parser.add_argument(
        "--entry-ca-generation",
        default=os.environ.get(CA_GENERATION_VARIABLE) or "",
        help=f"with a check: the generation of the entry's certificate authority (default {CA_GENERATION_VARIABLE})",
    )
    parser.add_argument(
        "--entry-ca-replace-confirm",
        default=os.environ.get(CA_REPLACE_CONFIRM_VARIABLE) or "",
        help="with a check: the generation whose authority may replace the deployed one "
        f"(default {CA_REPLACE_CONFIRM_VARIABLE}); without it a deploy that would replace the authority is refused",
    )
    parser.add_argument(
        "--vpc-id",
        default=os.environ.get(VPC_VARIABLE) or "",
        help=f"with a check: the VPC this deploy names to deploy into (default {VPC_VARIABLE}); empty when it "
        "names none and the network stack is to own its VPC",
    )
    args = parser.parse_args(argv)
    refusal = target_refusal(args.prefix, args.env)
    if refusal:
        print(f"cn-deploy-config: refusing to run: {refusal}.", file=sys.stderr)
        return 2
    if args.check and args.check_addresses:
        print("cn-deploy-config: --check already compares the addresses; give one of the two", file=sys.stderr)
        return 2
    if (args.check or args.check_addresses) and (args.write or args.models):
        print("cn-deploy-config: a check takes neither --write nor --models", file=sys.stderr)
        return 2
    if args.identity_provider not in (BUNDLED, EXTERNAL):
        print(
            f"cn-deploy-config: {PROVIDER_VARIABLE} must be '{BUNDLED}' or '{EXTERNAL}', got "
            f"'{args.identity_provider}'",
            file=sys.stderr,
        )
        return 2
    checking = args.check or args.check_addresses
    if args.external_provider and (checking or args.identity_provider != EXTERNAL):
        print(
            f"cn-deploy-config: --external-provider builds the config of a deployment with {PROVIDER_VARIABLE}="
            f"{EXTERNAL}; it goes with neither a check nor the bundled provider",
            file=sys.stderr,
        )
        return 2
    if args.identity_provider == EXTERNAL and not checking and not args.external_provider:
        print(
            f"cn-deploy-config: with {PROVIDER_VARIABLE}={EXTERNAL} the settings come from the provider's "
            "administrator: give them with --external-provider <file> (docs/cn/interfaces/external-idp.md)",
            file=sys.stderr,
        )
        return 2
    if not args.region:
        print("cn-deploy-config: no region: pass --region or set AWS_REGION", file=sys.stderr)
        return 2

    parameter = f"/{args.prefix}/config"
    stack = f"{args.prefix}-{args.env}-identity"
    network_stack = f"{args.prefix}-{args.env}-network"
    if checking and _refuses_vpc_ownership_change(args, network_stack):
        return 1
    if args.check_addresses:
        return _check_addresses(args, stack)
    if args.check:
        return _check(args, parameter, stack)
    try:
        models = json.loads(args.models.read_text(encoding="utf-8")) if args.models else {}
        if not isinstance(models, dict):
            raise ValueError("the models file must hold a JSON object")
        if args.external_provider:
            provider = cn_external_idp.validate_provider(json.loads(args.external_provider.read_text(encoding="utf-8")))
            built = build_external_config(
                provider,
                cn_external_idp.fetch_discovery(provider["issuerUrl"]),
                existing=_existing_config(parameter, args.region),
                models=models,
            )
        else:
            built = build_config(
                _stack_outputs(stack, args.region), existing=_existing_config(parameter, args.region), models=models
            )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"cn-deploy-config: {error}", file=sys.stderr)
        return 1

    value = json.dumps(built, indent=2, sort_keys=True)
    print(value)
    missing = missing_model_keys(built)
    if missing:
        print(
            f"cn-deploy-config: model name(s) missing: {', '.join(missing)}. "
            "Give them in a JSON file with --models; the stacks that call a model stay blocked without them.",
            file=sys.stderr,
        )
        if args.write:
            print(f"cn-deploy-config: {parameter} not written", file=sys.stderr)
            return 1
    if not args.write:
        print(f"cn-deploy-config: {parameter} not written (pass --write to store it)", file=sys.stderr)
        return 0
    put = _aws(
        "ssm", "put-parameter", "--name", parameter, "--type", "String", "--overwrite",
        "--value", json.dumps(built, separators=(",", ":"), sort_keys=True), "--region", args.region,
    )  # fmt: skip
    if put.returncode != 0:
        print(f"cn-deploy-config: cannot write {parameter}: {put.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"cn-deploy-config: wrote {parameter} in {args.region}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
